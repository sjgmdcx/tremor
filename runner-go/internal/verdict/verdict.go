// Package verdict answers GET /verdict/<experiment>, which other chaos tools poll. The
// rules are those of tremor.verdict: 200 only while a run is watched and not refuted, or
// for a while after one that held.
package verdict

import (
	"context"
	"time"

	"tremor/runner-go/internal/cluster"
	"tremor/runner-go/internal/pyjson"
)

const (
	running  = "running"
	held     = "held"
	refuted  = "refuted"
	steady   = "steady"
	starting = "starting"
	unknown  = "unknown"
	none     = "none"

	// staleAfter is how long a silent Job is still believed to be watching.
	staleAfter = 30 * time.Second
	// DefaultMaxAge is how long a finished run's verdict answers, unless the caller says.
	DefaultMaxAge = time.Hour
)

// Live is what a run Job last said about its own run.
type Live struct {
	Job     string
	Verdict string
	At      time.Time
	// Steady is whether every probe passed its latest check, nil once nobody is watching.
	Steady *bool
}

// Store is where the answers come from. Each gives nil for something that does not exist.
type Store interface {
	Get(ctx context.Context, plural, name string) (pyjson.Object, error)
	Live(ctx context.Context, experiment string) (*Live, error)
}

// Cluster is the store in the cluster.
type Cluster struct{ *cluster.Client }

// Live reads the ConfigMap in which a run Job publishes its verdict.
func (c Cluster) Live(ctx context.Context, experiment string) (*Live, error) {
	obj, err := c.ConfigMap(ctx, "tremor-verdict-"+experiment)
	if err != nil {
		return nil, err
	}
	data := pyjson.Obj(obj, "data")
	at, ok := pyjson.Time(data["at"])
	if !ok {
		return nil, nil
	}
	live := &Live{Job: pyjson.Str(data, "job"), Verdict: pyjson.Str(data, "verdict"), At: at}
	if text := pyjson.Str(data, "steady"); text == "true" || text == "false" {
		is := text == "true"
		live.Steady = &is
	}
	return live, nil
}

// Options is what a caller may ask besides the experiment.
type Options struct {
	// Approval asks about the run this approval stands for, not the experiment's latest.
	Approval string
	// Require is the only verdict that passes: held, running or steady. Empty for either
	// of the first two.
	Require string
	MaxAge  time.Duration
}

// Answer is an HTTP answer.
type Answer struct {
	Code int
	Body pyjson.Object
}

func notFound(what string) *Answer {
	return &Answer{404, pyjson.Object{"error": "no such " + what}}
}

func inFlight(run pyjson.Object) bool {
	return run["phase"] == "Starting" || run["phase"] == "Running"
}

// latestRun is the Experiment's last run, or a refusal to run it if that came after.
func latestRun(status pyjson.Object) pyjson.Object {
	run, refusal := pyjson.Obj(status, "lastRun"), pyjson.Obj(status, "lastRefusal")
	refusedAt, ok := pyjson.Time(refusal["at"])
	if !ok || (run != nil && inFlight(run)) {
		return run
	}
	if ended, ok := pyjson.Time(run["finishedAt"]); ok && !ended.Before(refusedAt) {
		return run
	}
	return pyjson.Object{
		"approval": refusal["approval"], "phase": "Refused", "finishedAt": refusal["at"],
	}
}

// runOf is the run an approval stands for: the latest, if it has a schedule. Nil before one.
func runOf(approval string, status pyjson.Object) pyjson.Object {
	of := func(run pyjson.Object) pyjson.Object {
		out := pyjson.Object{}
		for key, value := range run {
			out[key] = value
		}
		out["approval"] = approval
		return out
	}
	if runs := pyjson.List(status, "runs"); len(runs) > 0 && !inFlight(status) {
		return of(pyjson.Obj(runs[0]))
	}
	if inFlight(status) || pyjson.Truthy(status["finishedAt"]) {
		return of(status)
	}
	if status["phase"] == "Refused" {
		// Refused before a Job was started, for example an approval nobody signed.
		return pyjson.Object{"approval": approval, "phase": "Refused"}
	}
	return nil
}

func final(verdict string) bool {
	return verdict == held || verdict == refuted || verdict == "inconclusive"
}

// verdictOf is a run's verdict. live is nil unless the run is in flight.
func verdictOf(run pyjson.Object, live *Live, now time.Time, maxAge time.Duration) string {
	if inFlight(run) {
		switch {
		case live == nil || live.Job != pyjson.Str(run, "job") || live.Verdict == starting:
			return starting
		case live.Verdict == running && now.Sub(live.At) <= staleAfter:
			return running
		case live.Verdict == running:
			return unknown
		case now.Sub(live.At) > maxAge:
			return none
		case final(live.Verdict):
			return live.Verdict
		}
		return unknown
	}
	ended, ok := pyjson.Time(run["finishedAt"])
	if ok && now.Sub(ended) > maxAge {
		return none
	}
	switch run["phase"] {
	case "Completed":
		// A verdict of unknown age must not pass.
		if verdict := pyjson.Str(run, "verdict"); ok && final(verdict) {
			return verdict
		}
	case "Failed":
		return "failed"
	case "Refused", "Missed":
		return "refused"
	}
	return unknown
}

// steadyOf is whether the app is steady at this moment, nil if no Job is watching it.
func steadyOf(run pyjson.Object, live *Live, now time.Time) *bool {
	if live == nil || live.Job != pyjson.Str(run, "job") || now.Sub(live.At) > staleAfter {
		return nil
	}
	if live.Verdict != running && live.Verdict != refuted {
		return nil
	}
	return live.Steady
}

// Judge gives the verdict of an experiment's latest run, or of the run an approval stands for.
func Judge(ctx context.Context, store Store, experiment string, options Options, now time.Time) (*Answer, error) {
	var run pyjson.Object
	if options.Approval == "" {
		obj, err := store.Get(ctx, cluster.Experiments, experiment)
		if err != nil {
			return nil, err
		}
		if obj == nil {
			return notFound("experiment"), nil
		}
		run = latestRun(pyjson.Obj(obj, "status"))
	} else {
		obj, err := store.Get(ctx, cluster.Approvals, options.Approval)
		if err != nil {
			return nil, err
		}
		if obj == nil || pyjson.Str(obj, "spec", "experiment") != experiment {
			return notFound("approval of this experiment"), nil
		}
		run = runOf(options.Approval, pyjson.Obj(obj, "status"))
	}
	if run == nil {
		return &Answer{503, pyjson.Object{"verdict": none, "experiment": experiment}}, nil
	}
	var live *Live
	if inFlight(run) {
		var err error
		if live, err = store.Live(ctx, experiment); err != nil {
			return nil, err
		}
	}
	verdict := verdictOf(run, live, now, options.MaxAge)
	body := pyjson.Object{"verdict": verdict, "experiment": experiment}
	passes := verdict == options.Require
	switch options.Require {
	case "":
		passes = verdict == running || verdict == held
	case steady:
		is := steadyOf(run, live, now)
		passes = is != nil && *is
		if is != nil {
			body["steady"] = *is
		}
	}
	for _, key := range []string{"approval", "runId", "startedAt", "finishedAt"} {
		if pyjson.Truthy(run[key]) {
			body[key] = run[key]
		}
	}
	if passes {
		return &Answer{200, body}, nil
	}
	return &Answer{503, body}, nil
}
