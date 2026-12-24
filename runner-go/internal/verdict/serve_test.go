package verdict

import (
	"context"
	"errors"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"tremor/runner-go/internal/pyjson"
)

const token = "0123456789abcdef0123456789abcdef"

var now = time.Date(2026, 12, 21, 12, 0, 0, 0, time.UTC)

type fakeStore struct{ broken bool }

func (s fakeStore) Get(_ context.Context, _, name string) (pyjson.Object, error) {
	if s.broken {
		return nil, errors.New("no API server")
	}
	if name != "demo" {
		return nil, nil
	}
	return pyjson.Object{"status": pyjson.Object{"lastRun": pyjson.Object{
		"phase": "Completed", "verdict": "held", "finishedAt": "2026-12-21T11:59:00Z",
	}}}, nil
}

func (fakeStore) Live(context.Context, string) (*Live, error) { return nil, nil }

// The rules of Judge itself are compared with the Python endpoint's by the unit tests there.
func TestTheEndpoint(t *testing.T) {
	good := "Bearer " + token
	for _, c := range []struct {
		name, method, path, auth string
		broken                   bool
		code                     int
		says                     string
	}{
		{"held", "GET", "/verdict/demo", good, false, 200,
			`{"verdict": "held", "experiment": "demo", "finishedAt": "2026-12-21T11:59:00Z"}`},
		{"second token", "GET", "/verdict/demo", "Bearer " + strings.Repeat("z", 32), false, 200, "held"},
		{"no token", "GET", "/verdict/demo", "", false, 401, "unauthorized"},
		{"wrong token", "GET", "/verdict/demo", good + "x", false, 401, "unauthorized"},
		{"ready without a token", "GET", "/readyz", "", false, 200, "ready"},
		{"not held long enough ago", "GET", "/verdict/demo?maxAge=30", good, false, 503, "none"},
		{"unknown option", "GET", "/verdict/demo?requires=held", good, false, 400, "options are"},
		{"option given twice", "GET", "/verdict/demo?require=held&require=running", good, false, 400, "twice"},
		{"broken query", "GET", "/verdict/demo?a=%zz", good, false, 400, "error"},
		{"no such experiment", "GET", "/verdict/other", good, false, 404, "no such experiment"},
		{"a path that climbs", "GET", "/verdict/..%2fdemo", good, false, 404, "use /verdict/"},
		{"somewhere else", "GET", "/", good, false, 404, "use /verdict/"},
		{"a POST", "POST", "/verdict/demo", good, false, 405, "use GET"},
		{"no API server", "GET", "/verdict/demo", good, true, 503, "unknown"},
	} {
		t.Run(c.name, func(t *testing.T) {
			handler := Handler(fakeStore{c.broken}, []string{token, strings.Repeat("z", 32)},
				func() time.Time { return now })
			request := httptest.NewRequest(c.method, c.path, nil)
			if c.auth != "" {
				request.Header.Set("Authorization", c.auth)
			}
			reply := httptest.NewRecorder()
			handler.ServeHTTP(reply, request)
			if reply.Code != c.code || !strings.Contains(reply.Body.String(), c.says) {
				t.Errorf("got %d %s, want %d and %q", reply.Code, reply.Body, c.code, c.says)
			}
			if reply.Header().Get("Cache-Control") != "no-store" {
				t.Error("an answer may be cached")
			}
		})
	}
}

func TestThereIsNoEndpointWithoutAGoodToken(t *testing.T) {
	for _, text := range []string{"", "  ", "short", token + " short", strings.Repeat("é", 32)} {
		if _, err := Tokens(text); err == nil {
			t.Errorf("%q was accepted", text)
		}
	}
	if tokens, err := Tokens(token + "\n" + token); err != nil || len(tokens) != 2 {
		t.Errorf("got %v, %v", tokens, err)
	}
}
