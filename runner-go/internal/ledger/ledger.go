// Package ledger reads the fault ledger: one ConfigMap for each fault that is not undone.
// Only the Python image writes to it, because undoing a fault is the engine's work.
package ledger

import (
	"context"
	"fmt"
	"time"

	"tremor/runner-go/internal/pyjson"
)

const (
	selector  = "app.kubernetes.io/managed-by=tremor,tremor.dev/ledger=fault"
	dataKey   = "entry.json"
	heartbeat = "tremor.dev/heartbeat"
	// staleAfter is how old a heartbeat may be before its run counts as gone.
	staleAfter = 90 * time.Second
)

// Entry is one fault that is not undone yet.
type Entry struct {
	RunID       string
	ExpiresAt   time.Time
	HeartbeatAt time.Time
	// GaveUp says a restore or a recovery was tried and did not finish.
	GaveUp bool
}

// Source is where the ledger's ConfigMaps are read from.
type Source interface {
	ConfigMaps(ctx context.Context, selector string) ([]pyjson.Object, error)
}

// Open is every fault not undone yet.
func Open(ctx context.Context, source Source) ([]Entry, error) {
	found, err := source.ConfigMaps(ctx, selector)
	if err != nil {
		return nil, fmt.Errorf("cannot list the fault ledger: %w", err)
	}
	var open []Entry
	for _, obj := range found {
		name := pyjson.Str(obj, "metadata", "name")
		beat, _ := pyjson.Time(pyjson.Get(obj, "metadata", "annotations", heartbeat))
		entry, err := Parse(pyjson.Str(obj, "data", dataKey), beat)
		if err != nil {
			return nil, fmt.Errorf("ledger entry %s: %w", name, err)
		}
		if entry != nil {
			open = append(open, *entry)
		}
	}
	return open, nil
}

// Parse reads one entry. It is nil if the fault has been recovered.
func Parse(text string, beat time.Time) (*Entry, error) {
	data, err := pyjson.DecodeObject([]byte(text))
	if err != nil {
		return nil, err
	}
	state := pyjson.Str(data, "state")
	if state == "recovered" {
		return nil, nil
	}
	expires, ok := pyjson.Time(data["expiresAt"])
	if !ok {
		return nil, fmt.Errorf("expiresAt is not a time")
	}
	if beat.IsZero() {
		// A missing heartbeat must not make a fault look abandoned from the start.
		if beat, ok = pyjson.Time(data["openedAt"]); !ok {
			return nil, fmt.Errorf("openedAt is not a time")
		}
	}
	return &Entry{
		RunID:       pyjson.Str(data, "runId"),
		ExpiresAt:   expires,
		HeartbeatAt: beat,
		GaveUp: state == "recovering" || data["restoreDetail"] != nil ||
			len(pyjson.List(data, "outcomes")) > 0,
	}, nil
}

// Orphaned says that no run looks after this fault any more, so it can be recovered.
func (e *Entry) Orphaned(now time.Time) bool {
	return now.Sub(e.HeartbeatAt) > staleAfter || now.After(e.ExpiresAt)
}

// Unattended is Orphaned, or that what looked after the fault gave up. A failed recovery
// renews the heartbeat, so the entry stops looking stale although the fault is still there.
func (e *Entry) Unattended(now time.Time) bool { return e.GaveUp || e.Orphaned(now) }
