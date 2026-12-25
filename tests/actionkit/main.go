// Command actionkit drives a Steadybit extension with the client and the schema checks that
// Steadybit publishes for extension authors, in place of its agent, which needs an account.
//
//	actionkit check                          every definition against the published schemas
//	actionkit run TARGET [DURATION [CANCEL]] one step on the target with this label, cancelled
//	                                         after CANCEL if it is given
//
// It prints one JSON object. The extension is at $EXTENSION_URL. $EXTENSION_CA, $CLIENT_CERT
// and $CLIENT_KEY are PEM files for mutual TLS. $EXTENSION_NAME is the name its certificate
// has to carry, for when the address is a forwarded port.
package main

import (
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"time"

	"github.com/go-resty/resty/v2"
	"github.com/rs/zerolog"
	"github.com/steadybit/action-kit/go/action_kit_api/v2"
	actions "github.com/steadybit/action-kit/go/action_kit_test/client"
	validateactions "github.com/steadybit/action-kit/go/action_kit_test/validate"
	discoveries "github.com/steadybit/discovery-kit/go/discovery_kit_test/client"
	validatediscoveries "github.com/steadybit/discovery-kit/go/discovery_kit_test/validate"
)

type result struct {
	Targets  map[string]map[string][]string `json:"targets,omitempty"`
	Prepared bool                           `json:"prepared"`
	Passed   bool                           `json:"passed"`
	Error    string                         `json:"error,omitempty"`
	Messages []string                       `json:"messages,omitempty"`
}

func httpClient() (*resty.Client, error) {
	client := resty.New().SetBaseURL(os.Getenv("EXTENSION_URL")).SetTimeout(30 * time.Second)
	ca := os.Getenv("EXTENSION_CA")
	if ca == "" {
		return client, nil
	}
	pem, err := os.ReadFile(ca)
	if err != nil {
		return nil, err
	}
	pool := x509.NewCertPool()
	if !pool.AppendCertsFromPEM(pem) {
		return nil, fmt.Errorf("%s has no certificate", ca)
	}
	own, err := tls.LoadX509KeyPair(os.Getenv("CLIENT_CERT"), os.Getenv("CLIENT_KEY"))
	if err != nil {
		return nil, err
	}
	return client.SetTLSClientConfig(&tls.Config{
		MinVersion:   tls.VersionTLS12,
		RootCAs:      pool,
		ServerName:   os.Getenv("EXTENSION_NAME"),
		Certificates: []tls.Certificate{own},
	}), nil
}

func targets(client *resty.Client) (map[string]action_kit_api.Target, error) {
	found := map[string]action_kit_api.Target{}
	api := discoveries.NewDiscoveryClient("/", client)
	list, err := api.ListDiscoveries()
	if err != nil {
		return nil, err
	}
	for _, ref := range list.Discoveries {
		discovery, err := api.DescribeDiscovery(ref)
		if err != nil {
			return nil, err
		}
		data, err := api.Discover(discovery.Discover)
		if err != nil {
			return nil, err
		}
		if data.Targets == nil {
			continue
		}
		for _, target := range *data.Targets {
			found[target.Label] = action_kit_api.Target{Name: target.Label, Attributes: target.Attributes}
		}
	}
	return found, nil
}

func run(client *resty.Client, label, duration, cancel string) (result, error) {
	found, err := targets(client)
	if err != nil {
		return result{}, err
	}
	target, ok := found[label]
	if !ok {
		return result{Error: "no such target"}, nil
	}
	longest, err := time.ParseDuration(duration)
	if err != nil {
		return result{}, err
	}
	api := actions.NewActionClient("/", client)
	list, err := api.ListActions()
	if err != nil {
		return result{}, err
	}
	if len(list.Actions) != 1 {
		return result{}, fmt.Errorf("expected one action, got %d", len(list.Actions))
	}
	action, err := api.DescribeAction(list.Actions[0])
	if err != nil {
		return result{}, err
	}
	key, id := "ADM-1", 7
	step, err := api.RunAction(action.Id, &target,
		map[string]any{"duration": longest.Milliseconds()},
		&action_kit_api.ExecutionContext{ExperimentKey: &key, ExecutionId: &id})
	if err != nil {
		return result{Error: err.Error()}, nil
	}
	if cancel == "" {
		err = step.Wait()
	} else {
		after, parseErr := time.ParseDuration(cancel)
		if parseErr != nil {
			return result{}, parseErr
		}
		time.Sleep(after)
		err = step.Cancel()
	}
	out := result{Prepared: true, Passed: err == nil}
	if err != nil {
		out.Error = err.Error()
	}
	for _, message := range step.Messages() {
		out.Messages = append(out.Messages, message.Message)
	}
	return out, nil
}

func check(client *resty.Client) (result, error) {
	err := errors.Join(
		validateactions.ValidateEndpointReferences("/", client),
		validatediscoveries.ValidateEndpointReferences("/", client),
	)
	if err != nil {
		return result{Error: err.Error()}, nil
	}
	found, err := targets(client)
	if err != nil {
		return result{}, err
	}
	out := result{Passed: true, Targets: map[string]map[string][]string{}}
	for label, target := range found {
		out.Targets[label] = target.Attributes
	}
	return out, nil
}

func main() {
	zerolog.SetGlobalLevel(zerolog.Disabled)
	client, err := httpClient()
	args := append(os.Args[1:], "", "", "", "")
	var out result
	switch {
	case err != nil:
	case args[0] == "check":
		out, err = check(client)
	case args[0] == "run" && args[1] != "":
		if args[2] == "" {
			args[2] = "10m"
		}
		out, err = run(client, args[1], args[2], args[3])
	default:
		err = errors.New("usage: actionkit check | run TARGET [DURATION [CANCEL]]")
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(2)
	}
	if err := json.NewEncoder(os.Stdout).Encode(out); err != nil {
		os.Exit(2)
	}
}
