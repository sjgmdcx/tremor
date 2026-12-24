package cluster

import (
	"context"
	"net/http"
	"net/url"
	"time"

	"tremor/runner-go/internal/pyjson"
)

// ReadLease is a Lease, nil if there is none.
func (c *Client) ReadLease(ctx context.Context, name string) (pyjson.Object, error) {
	return c.find(ctx, c.leases()+"/"+url.PathEscape(name))
}

func expired(lease pyjson.Object, now time.Time) bool {
	if pyjson.Str(lease, "spec", "holderIdentity") == "" {
		return true
	}
	renewed, ok := pyjson.Time(pyjson.Get(lease, "spec", "renewTime"))
	if !ok {
		renewed, ok = pyjson.Time(pyjson.Get(lease, "spec", "acquireTime"))
	}
	if !ok || pyjson.Get(lease, "spec", "leaseDurationSeconds") == nil {
		return true
	}
	seconds := pyjson.Int(lease, "spec", "leaseDurationSeconds")
	return !now.Before(renewed.Add(time.Duration(seconds) * time.Second))
}

// HolderOf is who holds a Lease now, empty if it is free or expired.
func HolderOf(lease pyjson.Object, now time.Time) string {
	if lease == nil || expired(lease, now) {
		return ""
	}
	return pyjson.Str(lease, "spec", "holderIdentity")
}

func microTime(at time.Time) string { return at.UTC().Format("2006-01-02T15:04:05.000000Z") }

// TryAcquire takes or renews a Lease. It gives the holder, which is somebody else if the
// Lease was not free. The Python runner uses the same Lease in the same way, so the two
// never lead at once.
func (c *Client) TryAcquire(ctx context.Context, name, holder string, duration time.Duration, now time.Time) (string, error) {
	current, err := c.ReadLease(ctx, name)
	if err != nil {
		return "", err
	}
	if held := HolderOf(current, now); held != "" && held != holder {
		return held, nil
	}
	acquired := now
	if pyjson.Str(current, "spec", "holderIdentity") == holder {
		if at, ok := pyjson.Time(pyjson.Get(current, "spec", "acquireTime")); ok {
			acquired = at
		}
	}
	meta := pyjson.Object{"name": name}
	body := pyjson.Object{
		"apiVersion": "coordination.k8s.io/v1",
		"kind":       "Lease",
		"metadata":   meta,
		"spec": pyjson.Object{
			"holderIdentity":       holder,
			"leaseDurationSeconds": int(duration.Seconds()),
			"acquireTime":          microTime(acquired),
			"renewTime":            microTime(now),
		},
	}
	if current == nil {
		_, err = c.do(ctx, http.MethodPost, c.leases(), nil, jsonType, body)
	} else {
		// The API server refuses the write if somebody else wrote first.
		meta["resourceVersion"] = pyjson.Str(current, "metadata", "resourceVersion")
		_, err = c.do(ctx, http.MethodPut, c.leases()+"/"+url.PathEscape(name), nil, jsonType, body)
	}
	if HasStatus(err, http.StatusConflict) || HasStatus(err, http.StatusNotFound) {
		latest, err := c.ReadLease(ctx, name)
		if held := pyjson.Str(latest, "spec", "holderIdentity"); held != holder {
			return held, err
		}
		return "", err // changed under this very holder: not this time
	}
	if err != nil {
		return "", err
	}
	return holder, nil
}

// Release gives a Lease up if this holder still has it.
func (c *Client) Release(ctx context.Context, name, holder string) error {
	current, err := c.ReadLease(ctx, name)
	if err != nil || pyjson.Str(current, "spec", "holderIdentity") != holder {
		return err
	}
	options := pyjson.Object{"preconditions": pyjson.Object{
		"resourceVersion": pyjson.Str(current, "metadata", "resourceVersion"),
	}}
	_, err = c.do(ctx, http.MethodDelete, c.leases()+"/"+url.PathEscape(name), nil, jsonType, options)
	if HasStatus(err, http.StatusConflict) || HasStatus(err, http.StatusNotFound) {
		return nil
	}
	return err
}
