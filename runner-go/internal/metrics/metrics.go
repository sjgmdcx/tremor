// Package metrics is the runner's Prometheus metrics: the names, labels and rules of
// tremor.metrics, so a dashboard or an alert works with either runner.
package metrics

import (
	"fmt"
	"io"
	"maps"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"

	"tremor/runner-go/internal/controller"
	"tremor/runner-go/internal/ledger"
	"tremor/runner-go/internal/pyjson"
)

const contentType = "text/plain; version=0.0.4; charset=utf-8"

// buckets is seconds. The top one is the longest restore timeout a run usually has.
var buckets = []float64{1, 2, 5, 10, 20, 30, 60, 120, 300, 600}

var results = []string{"completed", "failed", "refused", "missed"}

const (
	runs            = "tremor_runs_total"
	verdicts        = "tremor_verdicts_total"
	aborts          = "tremor_aborts_total"
	restoreFailures = "tremor_restore_failures_total"
	restores        = "tremor_restore_duration_seconds"
	inProgress      = "tremor_runs_in_progress"
	openFaults      = "tremor_open_faults"
	orphanedFaults  = "tremor_orphaned_faults"
	ledgerReadable  = "tremor_ledger_readable"
	leader          = "tremor_runner_leader"
)

// families is in the order they are served.
var families = []struct{ name, kind, help string }{
	{runs, "counter", "Approved runs that ended: completed with a verdict, failed without one, " +
		"refused, or missed their scheduled time."},
	{verdicts, "counter", "Completed runs by verdict."},
	{aborts, "counter", "Runs stopped early, by what stopped them."},
	{restoreFailures, "counter", "Runs whose blast radius did not return to its baseline in time."},
	{restores, "histogram", "Time successful restores waited for the blast radius to return to its baseline."},
	{inProgress, "gauge", "Run Jobs started and not finished."},
	{openFaults, "gauge", "Faults in the ledger that are not undone yet."},
	{orphanedFaults, "gauge", "Open faults whose run is gone or gave up restoring them. Alert on any above 0."},
	{ledgerReadable, "gauge", "1 if the last read of the fault ledger worked."},
	{leader, "gauge", "1 on the replica that starts Jobs."},
}

type histogram struct {
	counts []int
	sum    float64
	count  int
}

// Runner is what one runner replica has counted. It is safe to render while updated.
type Runner struct {
	mu sync.Mutex
	// values is each family's samples, by their labels as they are written.
	values   map[string]map[string]float64
	restores map[string]*histogram // by fault type
}

// New is a replica's metrics before it has counted anything.
func New() *Runner {
	m := &Runner{values: map[string]map[string]float64{}, restores: map[string]*histogram{}}
	for _, family := range families {
		m.values[family.name] = map[string]float64{}
	}
	m.set(leader, 0)
	return m
}

var escaper = strings.NewReplacer(`\`, `\\`, "\n", `\n`, `"`, `\"`)

// labels writes name and value pairs, which are given in the order of their names.
func labels(pairs ...string) string {
	var out []string
	for i := 0; i < len(pairs); i += 2 {
		out = append(out, pairs[i]+`="`+escaper.Replace(pairs[i+1])+`"`)
	}
	return strings.Join(out, ",")
}

func (m *Runner) set(name string, value float64) { m.values[name] = map[string]float64{"": value} }

func (m *Runner) add(name string, amount float64, pairs ...string) {
	m.values[name][labels(pairs...)] += amount
}

// prepare makes every series of an experiment exist at zero, so that the first run after
// a restart is an increase and not a new series.
func (m *Runner) prepare(experiment string) {
	for _, result := range results {
		m.add(runs, 0, "experiment", experiment, "result", result)
	}
	for _, verdict := range controller.Verdicts {
		m.add(verdicts, 0, "experiment", experiment, "verdict", verdict)
	}
	for _, cause := range controller.AbortCauses {
		m.add(aborts, 0, "cause", cause, "experiment", experiment)
	}
	m.add(restoreFailures, 0, "experiment", experiment)
}

func (m *Runner) restoresOf(fault string) *histogram {
	if m.restores[fault] == nil {
		m.restores[fault] = &histogram{counts: make([]int, len(buckets))}
	}
	return m.restores[fault]
}

func (m *Runner) count(run *controller.FinishedRun) {
	name := run.Experiment
	m.add(runs, 1, "experiment", name, "result", strings.ToLower(run.Phase))
	if run.Verdict != nil {
		m.add(verdicts, 1, "experiment", name, "verdict", *run.Verdict)
	}
	if run.AbortCause != nil {
		m.add(aborts, 1, "cause", *run.AbortCause, "experiment", name)
	}
	if run.RestoreOK == nil {
		return
	}
	if !*run.RestoreOK {
		m.add(restoreFailures, 1, "experiment", name)
	} else if run.RestoreSeconds != nil && run.Fault != "" {
		h := m.restoresOf(run.Fault)
		for i, le := range buckets {
			if *run.RestoreSeconds <= le {
				h.counts[i]++
			}
		}
		h.sum += *run.RestoreSeconds
		h.count++
	}
}

// Observe counts what one reconcile pass finished.
func (m *Runner) Observe(result *controller.Result) {
	m.mu.Lock()
	defer m.mu.Unlock()
	for name, fault := range result.Experiments {
		m.prepare(name)
		m.restoresOf(fault)
	}
	for i := range result.Finished {
		m.prepare(result.Finished[i].Experiment)
		m.count(&result.Finished[i])
	}
	m.set(inProgress, float64(result.Running))
}

// Ledger counts open and orphaned faults. If the ledger could not be read, it reports neither.
func (m *Runner) Ledger(open []ledger.Entry, err error, now time.Time) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if err != nil {
		m.set(ledgerReadable, 0)
		clear(m.values[openFaults])
		clear(m.values[orphanedFaults])
		return
	}
	orphaned := 0
	for i := range open {
		if open[i].Unattended(now) {
			orphaned++
		}
	}
	m.set(ledgerReadable, 1)
	m.set(openFaults, float64(len(open)))
	m.set(orphanedFaults, float64(orphaned))
}

// SetLeading drops the gauges that describe the cluster when another replica leads, so
// that no two report the same fault.
func (m *Runner) SetLeading(leading bool) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if leading {
		m.set(leader, 1)
		return
	}
	m.set(leader, 0)
	for _, name := range []string{inProgress, openFaults, orphanedFaults, ledgerReadable} {
		clear(m.values[name])
	}
}

func number(value float64) string {
	if value == float64(int64(value)) {
		return strconv.FormatInt(int64(value), 10)
	}
	return pyjson.Float(value)
}

func sample(out *strings.Builder, name, labels string, value float64) {
	if labels != "" {
		labels = "{" + labels + "}"
	}
	fmt.Fprintf(out, "%s%s %s\n", name, labels, number(value))
}

func (h *histogram) write(out *strings.Builder, name, fault string) {
	for i, le := range buckets {
		sample(out, name+"_bucket", labels("fault", fault, "le", number(le)), float64(h.counts[i]))
	}
	sample(out, name+"_bucket", labels("fault", fault, "le", "+Inf"), float64(h.count))
	sample(out, name+"_sum", labels("fault", fault), h.sum)
	sample(out, name+"_count", labels("fault", fault), float64(h.count))
}

// Render is every metric in the Prometheus text format.
func (m *Runner) Render() string {
	m.mu.Lock()
	defer m.mu.Unlock()
	var out strings.Builder
	for _, family := range families {
		var samples strings.Builder
		if family.name == restores {
			for _, fault := range slices.Sorted(maps.Keys(m.restores)) {
				m.restores[fault].write(&samples, family.name, fault)
			}
		} else {
			series := m.values[family.name]
			for _, key := range slices.Sorted(maps.Keys(series)) {
				sample(&samples, family.name, key, series[key])
			}
		}
		if samples.Len() > 0 {
			fmt.Fprintf(&out, "# HELP %s %s\n# TYPE %s %s\n%s",
				family.name, family.help, family.name, family.kind, samples.String())
		}
	}
	return out.String()
}

// ServeHTTP answers GET /metrics.
func (m *Runner) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	switch {
	case r.URL.Path != "/metrics":
		http.NotFound(w, r)
	case r.Method != http.MethodGet && r.Method != http.MethodHead:
		http.Error(w, "use GET", http.StatusMethodNotAllowed)
	default:
		w.Header().Set("Content-Type", contentType)
		_, _ = io.WriteString(w, m.Render())
	}
}
