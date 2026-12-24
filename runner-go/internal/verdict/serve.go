package verdict

import (
	"crypto/subtle"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"time"

	"tremor/runner-go/internal/pyjson"
)

const (
	// TokenEnv holds the accepted tokens, separated by white space so that one can be replaced.
	TokenEnv       = "TREMOR_VERDICT_TOKEN"
	minTokenLength = 32
	path           = "/verdict/"
	readyPath      = "/readyz"
)

var (
	namePattern   = regexp.MustCompile(`^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$`)
	maxAgePattern = regexp.MustCompile(`^[1-9][0-9]{0,8}$`)
)

// Tokens reads the accepted tokens. There is no unauthenticated mode.
func Tokens(text string) ([]string, error) {
	tokens := strings.Fields(text)
	if len(tokens) == 0 {
		return nil, fmt.Errorf("verdictEndpoint needs a bearer token in %s; there is no unauthenticated mode", TokenEnv)
	}
	for _, token := range tokens {
		ascii := !strings.ContainsFunc(token, func(r rune) bool { return r > 127 })
		if len(token) < minTokenLength || !ascii {
			return nil, fmt.Errorf("each token in %s must be at least %d ASCII characters, "+
				"for example from `openssl rand -hex 32`", TokenEnv, minTokenLength)
		}
	}
	return tokens, nil
}

// options reads the query. Anything not understood is refused: a check with a mistyped
// option would otherwise pass where it was meant to fail.
func options(query string) (Options, error) {
	found := Options{MaxAge: DefaultMaxAge}
	values, err := url.ParseQuery(query)
	if err != nil {
		return found, err
	}
	for key, given := range values {
		if len(given) > 1 {
			return found, fmt.Errorf("%s is given twice", key)
		}
		value := given[0]
		switch {
		case key == "approval" && namePattern.MatchString(value):
			found.Approval = value
		case key == "require" && (value == held || value == running || value == steady):
			found.Require = value
		case key == "maxAge" && maxAgePattern.MatchString(value):
			seconds, _ := strconv.Atoi(value)
			found.MaxAge = time.Duration(seconds) * time.Second
		default:
			return found, errors.New("options are approval=NAME, require=held, require=running or " +
				"require=steady, and maxAge=SECONDS, each at most once")
		}
	}
	return found, nil
}

// fields is every key an answer can have, in the order they are written.
var fields = []string{
	"verdict", "experiment", "steady", "approval", "runId", "startedAt", "finishedAt", "error", "ready",
}

// written is an answer with the spacing and order of the Python endpoint, because callers
// may search the text and not parse it.
func written(body pyjson.Object) ([]byte, error) {
	var parts []string
	for _, key := range fields {
		if value, ok := body[key]; ok {
			data, err := json.Marshal(value)
			if err != nil {
				return nil, err
			}
			parts = append(parts, fmt.Sprintf("%q: %s", key, data))
		}
	}
	return []byte("{" + strings.Join(parts, ", ") + "}"), nil
}

// Handler answers GET /verdict/<experiment> to whoever has one of the tokens.
func Handler(store Store, tokens []string, clock func() time.Time) http.Handler {
	authorized := func(r *http.Request) bool {
		sent, found := []byte(r.Header.Get("Authorization")), 0
		// Every token is compared, so the time taken does not say which came close.
		for _, token := range tokens {
			found |= subtle.ConstantTimeCompare(sent, []byte("Bearer "+token))
		}
		return found == 1
	}
	answer := func(r *http.Request) *Answer {
		asked, err := options(r.URL.RawQuery)
		if err != nil {
			return &Answer{400, pyjson.Object{"error": err.Error()}}
		}
		experiment, ok := strings.CutPrefix(r.URL.EscapedPath(), path)
		if !ok || !namePattern.MatchString(experiment) {
			return &Answer{404, pyjson.Object{"error": "use " + path + "<experiment>"}}
		}
		found, err := Judge(r.Context(), store, experiment, asked, clock())
		if err != nil {
			slog.Warn("cannot tell a verdict", "experiment", experiment, "error", err)
			return &Answer{503, pyjson.Object{"verdict": unknown, "experiment": experiment}}
		}
		return found
	}
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var reply *Answer
		switch {
		case r.Method != http.MethodGet:
			reply = &Answer{405, pyjson.Object{"error": "use GET"}}
		case r.URL.Path == readyPath:
			reply = &Answer{200, pyjson.Object{"ready": true}}
		case !authorized(r):
			w.Header().Set("WWW-Authenticate", "Bearer")
			reply = &Answer{401, pyjson.Object{"error": "unauthorized"}}
		default:
			reply = answer(r)
		}
		data, err := written(reply.Body)
		if err != nil {
			http.Error(w, "", http.StatusInternalServerError)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("Cache-Control", "no-store")
		w.WriteHeader(reply.Code)
		_, _ = w.Write(data)
	})
}
