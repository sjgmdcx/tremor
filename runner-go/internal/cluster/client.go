// Package cluster is the runner's side of the Kubernetes API.
package cluster

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"strings"
	"time"

	"k8s.io/client-go/rest"

	"tremor/runner-go/internal/pyjson"
	"tremor/runner-go/internal/spec"
)

// The custom resources, by their plural name.
const (
	Experiments = "experiments"
	Approvals   = "experimentapprovals"
	RunRequests = "experimentrunrequests"
)

const (
	requestTimeout = 10 * time.Second
	namespaceFile  = "/var/run/secrets/kubernetes.io/serviceaccount/namespace"
	// killSwitch is the ConfigMap whose existence stops every run.
	killSwitch = "tremor-halt"
	mergePatch = "application/merge-patch+json"
	jsonType   = "application/json"
	maxError   = 64 << 10
)

// StatusError is an answer from the API server other than success.
type StatusError struct {
	Code    int
	Message string
}

func (e *StatusError) Error() string { return fmt.Sprintf("(%d) %s", e.Code, e.Message) }

// HasStatus says whether an error is this answer from the API server.
func HasStatus(err error, code int) bool {
	var status *StatusError
	return errors.As(err, &status) && status.Code == code
}

// Client talks to the API server as the pod's service account, about one namespace.
type Client struct {
	http      *http.Client
	base      string
	namespace string
	group     string
}

// InCluster is a client for the cluster this pod runs in.
func InCluster(namespace, group string) (*Client, error) {
	config, err := rest.InClusterConfig()
	if err != nil {
		return nil, fmt.Errorf("cannot use the pod's service account: %w", err)
	}
	return New(config, namespace, group)
}

// New is a client with a configuration of its own.
func New(config *rest.Config, namespace, group string) (*Client, error) {
	config = rest.CopyConfig(config)
	config.Timeout = requestTimeout
	config.UserAgent = "tremor-runner"
	// client-go gives the transport its credentials and reads a rotated token again.
	client, err := rest.HTTPClientFor(config)
	if err != nil {
		return nil, err
	}
	base, _, err := rest.DefaultServerUrlFor(config)
	if err != nil {
		return nil, err
	}
	return &Client{client, strings.TrimSuffix(base.String(), "/"), namespace, group}, nil
}

// PodNamespace is the namespace of the pod this runs in, empty outside a pod.
func PodNamespace() string {
	text, err := os.ReadFile(namespaceFile)
	if err != nil {
		return ""
	}
	return strings.TrimSpace(string(text))
}

func (c *Client) do(ctx context.Context, method, path string, query url.Values, contentType string, body any) (pyjson.Object, error) {
	var payload io.Reader
	if body != nil {
		data, err := json.Marshal(body)
		if err != nil {
			return nil, err
		}
		payload = bytes.NewReader(data)
	}
	address := c.base + path
	if len(query) > 0 {
		address += "?" + query.Encode()
	}
	request, err := http.NewRequestWithContext(ctx, method, address, payload)
	if err != nil {
		return nil, err
	}
	request.Header.Set("Accept", jsonType)
	if body != nil {
		request.Header.Set("Content-Type", contentType)
	}
	response, err := c.http.Do(request)
	if err != nil {
		return nil, err
	}
	defer response.Body.Close()
	if response.StatusCode >= 300 {
		data, _ := io.ReadAll(io.LimitReader(response.Body, maxError))
		text := strings.TrimSpace(string(data))
		if status, err := pyjson.DecodeObject(data); err == nil && pyjson.Str(status, "message") != "" {
			text = pyjson.Str(status, "message")
		}
		return nil, &StatusError{response.StatusCode, text}
	}
	data, err := io.ReadAll(response.Body)
	if err != nil {
		return nil, err
	}
	return pyjson.DecodeObject(data)
}

func (c *Client) core(resource string) string {
	return "/api/v1/namespaces/" + c.namespace + "/" + resource
}

func (c *Client) named(group, version, resource string) string {
	return "/apis/" + group + "/" + version + "/namespaces/" + c.namespace + "/" + resource
}

func (c *Client) custom(plural string) string { return c.named(c.group, spec.Version, plural) }
func (c *Client) jobs() string                { return c.named("batch", "v1", "jobs") }
func (c *Client) leases() string              { return c.named("coordination.k8s.io", "v1", "leases") }

// find is a GET whose 404 is nil and no error.
func (c *Client) find(ctx context.Context, path string) (pyjson.Object, error) {
	obj, err := c.do(ctx, http.MethodGet, path, nil, "", nil)
	if HasStatus(err, http.StatusNotFound) {
		return nil, nil
	}
	return obj, err
}

func (c *Client) list(ctx context.Context, path, selector string) ([]pyjson.Object, error) {
	query := url.Values{}
	if selector != "" {
		query.Set("labelSelector", selector)
	}
	answer, err := c.do(ctx, http.MethodGet, path, query, "", nil)
	if err != nil {
		return nil, err
	}
	var items []pyjson.Object
	for _, item := range pyjson.List(answer, "items") {
		if obj, ok := item.(pyjson.Object); ok {
			items = append(items, obj)
		}
	}
	return items, nil
}

// Halt is who turned the kill switch on and why, where that was recorded.
type Halt struct{ Reason, By, At string }

// Describe is the flag for people.
func (h *Halt) Describe() string {
	reason := h.Reason
	if reason == "" {
		reason = "no reason given"
	}
	var notes []string
	if h.By != "" {
		notes = append(notes, "by "+h.By)
	}
	if at, ok := pyjson.Time(h.At); ok {
		notes = append(notes, pyjson.ISO(at))
	}
	if len(notes) > 0 {
		reason += " (" + strings.Join(notes, ", ") + ")"
	}
	return reason
}

// ReadHalt is nil while the kill switch is off.
func (c *Client) ReadHalt(ctx context.Context) (*Halt, error) {
	obj, err := c.find(ctx, c.core("configmaps/"+killSwitch))
	if err != nil {
		return nil, fmt.Errorf("cannot read ConfigMap %s/%s: %w", c.namespace, killSwitch, err)
	}
	if obj == nil {
		return nil, nil
	}
	data := pyjson.Obj(obj, "data")
	return &Halt{pyjson.Str(data, "reason"), pyjson.Str(data, "by"), pyjson.Str(data, "at")}, nil
}

// List is every custom resource of a kind in the namespace.
func (c *Client) List(ctx context.Context, plural string) ([]pyjson.Object, error) {
	items, err := c.list(ctx, c.custom(plural), "")
	if plural == RunRequests && HasStatus(err, http.StatusNotFound) {
		// CRDs from before run requests: nobody can have made one.
		return nil, nil
	}
	return items, err
}

// Get is one custom resource, nil if there is none.
func (c *Client) Get(ctx context.Context, plural, name string) (pyjson.Object, error) {
	return c.find(ctx, c.custom(plural)+"/"+url.PathEscape(name))
}

// PatchStatus applies a merge patch to a custom resource's status.
func (c *Client) PatchStatus(ctx context.Context, plural, name string, patch pyjson.Object) error {
	path := c.custom(plural) + "/" + url.PathEscape(name) + "/status"
	_, err := c.do(ctx, http.MethodPatch, path, nil, mergePatch, pyjson.Object{"status": patch})
	return err
}

// DeleteRunRequest removes the request with this UID, not one made since under its name.
func (c *Client) DeleteRunRequest(ctx context.Context, name, uid string) error {
	options := pyjson.Object{"preconditions": pyjson.Object{"uid": uid}}
	_, err := c.do(ctx, http.MethodDelete, c.custom(RunRequests)+"/"+url.PathEscape(name), nil, jsonType, options)
	return err
}

// Jobs is the Jobs with these labels, as a label selector.
func (c *Client) Jobs(ctx context.Context, selector string) ([]pyjson.Object, error) {
	return c.list(ctx, c.jobs(), selector)
}

// CreateJob is false if a Job of that name exists already.
func (c *Client) CreateJob(ctx context.Context, body pyjson.Object) (bool, error) {
	_, err := c.do(ctx, http.MethodPost, c.jobs(), nil, jsonType, body)
	if HasStatus(err, http.StatusConflict) {
		return false, nil
	}
	return err == nil, err
}

// JobMessage is the termination message of a Job's pod, empty if there is none.
func (c *Client) JobMessage(ctx context.Context, job string) (string, error) {
	pods, err := c.list(ctx, c.core("pods"), "job-name="+job)
	if err != nil {
		return "", err
	}
	for _, pod := range pods {
		for _, container := range pyjson.List(pod, "status", "containerStatuses") {
			if message := pyjson.Str(container, "state", "terminated", "message"); message != "" {
				return message, nil
			}
		}
	}
	return "", nil
}

// ConfigMap is one ConfigMap, nil if there is none.
func (c *Client) ConfigMap(ctx context.Context, name string) (pyjson.Object, error) {
	return c.find(ctx, c.core("configmaps/"+url.PathEscape(name)))
}

// ConfigMaps is the ConfigMaps a label selector matches.
func (c *Client) ConfigMaps(ctx context.Context, selector string) ([]pyjson.Object, error) {
	return c.list(ctx, c.core("configmaps"), selector)
}
