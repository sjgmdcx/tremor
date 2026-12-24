// Package controller is the runner's reconcile pass: tremor.controller in Go. The phases,
// the messages and the order in which things are written are that module's, whose
// docstring describes them. The unit tests run both side by side.
package controller

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"maps"
	"math"
	"reflect"
	"slices"
	"strings"
	"time"

	"tremor/runner-go/internal/cluster"
	"tremor/runner-go/internal/pyjson"
	"tremor/runner-go/internal/signed"
	"tremor/runner-go/internal/spec"
	"tremor/runner-go/internal/when"
)

const (
	// runsKept is how many past runs a standing approval lists in its status.
	runsKept = 10
	// requestStart is how long after a request its Job may still be created. Later,
	// nobody may be waiting.
	requestStart     = 120 * time.Second
	requestStartText = "120s"

	maxMessage    = 1000
	maxRunMessage = 500
	maxInvalid    = 2000
)

// runKeys is what each past run keeps from the status it had while it ran.
var runKeys = []string{
	"scheduledAt", "request", "phase", "job", "startedAt", "finishedAt", "verdict", "runStatus",
	"runId", "restoreOk", "message", "refusal", "reports",
}

var (
	// Verdicts and AbortCauses are the values that count, the ones of tremor.runner.
	Verdicts    = []string{"held", "refuted", "inconclusive"}
	AbortCauses = []string{"probe", "kill-switch", "cancelled", "interrupted"}
)

func terminal(phase any) bool {
	return phase == "Completed" || phase == "Failed" || phase == "Refused"
}

func inFlight(phase any) bool { return phase == "Starting" || phase == "Running" }

// API is what a pass asks of the cluster.
type API interface {
	ReadHalt(ctx context.Context) (*cluster.Halt, error)
	List(ctx context.Context, plural string) ([]pyjson.Object, error)
	Jobs(ctx context.Context, selector string) ([]pyjson.Object, error)
	CreateJob(ctx context.Context, body pyjson.Object) (bool, error)
	JobMessage(ctx context.Context, job string) (string, error)
	PatchStatus(ctx context.Context, plural, name string, patch pyjson.Object) error
	DeleteRunRequest(ctx context.Context, name, uid string) error
	ReadLease(ctx context.Context, name string) (pyjson.Object, error)
}

// FinishedRun is one run that ended, as the metrics count it.
type FinishedRun struct {
	// Experiment is empty when the approval names no valid Experiment here.
	Experiment string `json:"experiment"`
	// Phase is Completed, Failed or Refused, or Missed for a scheduled time that passed.
	Phase          string   `json:"phase"`
	Fault          string   `json:"fault"`
	Verdict        *string  `json:"verdict"`
	AbortCause     *string  `json:"abort_cause"`
	RestoreOK      *bool    `json:"restore_ok"`
	RestoreSeconds *float64 `json:"restore_seconds"`
}

// Result is what a pass did.
type Result struct {
	JobsCreated []string `json:"jobs_created"`
	// NeedsRecover says a Job ended without a result, so a fault may still be open.
	NeedsRecover bool `json:"needs_recover"`
	// Finished is the runs whose final status was written in this pass, so each appears once.
	Finished []FinishedRun `json:"finished"`
	// Experiments is the valid Experiments here, by name, with their fault type.
	Experiments map[string]string `json:"experiments"`
	// Running is the approvals whose Job was started and has not finished.
	Running int `json:"running"`
}

type parsed struct {
	name   string
	obj    object
	exp    *spec.Experiment // nil if it is invalid, and then err says why
	err    error
	digest string // empty if it is invalid
}

type pass struct {
	api      API
	settings *Settings
	now      time.Time
	result   *Result

	experiments map[string]*parsed
	order       []string
	approvals   []object
	requests    []object
	jobs        map[string]object
	busy        map[string]bool
	// halted is why no Job may start now, empty if one may. The kill switch being
	// unreadable counts.
	halted string
	// current is what a standing approval carries on from, where that changed.
	current map[string]object
	desired map[string]object
	// ready is each experiment's on-demand approvals that allow a run now, oldest first.
	ready   map[string][]object
	answers map[string]object
	// bodies is what a Job said when it finished in this pass, by approval.
	bodies map[string]object
}

// Reconcile is one pass over the runner's namespace.
func Reconcile(ctx context.Context, api API, settings *Settings, now time.Time) (*Result, error) {
	p, err := newPass(ctx, api, settings, now)
	if err != nil {
		return nil, err
	}
	if err := p.approvalsPass(ctx); err != nil {
		return nil, err
	}
	if err := p.requestsPass(ctx); err != nil {
		return nil, err
	}
	p.writeAll(ctx)
	for _, status := range p.desired {
		if inFlight(status["phase"]) {
			p.result.Running++
		}
	}
	return p.result, nil
}

func nameOf(obj object) string { return pyjson.Str(obj, "metadata", "name") }
func uidOf(obj object) string  { return pyjson.Str(obj, "metadata", "uid") }

func statusOf(obj object) object {
	if status := pyjson.Obj(obj, "status"); status != nil {
		return status
	}
	return object{}
}

func byAge(a, b object) int {
	age := func(o object) string { return pyjson.Str(o, "metadata", "creationTimestamp") + "/" + nameOf(o) }
	return strings.Compare(age(a), age(b))
}

func newPass(ctx context.Context, api API, settings *Settings, now time.Time) (*pass, error) {
	p := &pass{
		api: api, settings: settings, now: now,
		result:      &Result{JobsCreated: []string{}, Finished: []FinishedRun{}, Experiments: map[string]string{}},
		experiments: map[string]*parsed{},
		jobs:        map[string]object{},
		busy:        map[string]bool{},
		current:     map[string]object{},
		desired:     map[string]object{},
		ready:       map[string][]object{},
		answers:     map[string]object{},
		bodies:      map[string]object{},
	}
	found, err := api.List(ctx, cluster.Experiments)
	if err != nil {
		return nil, fmt.Errorf("cannot list Experiments: %w", err)
	}
	for _, obj := range found {
		exp := parse(obj, settings.APIGroup)
		p.experiments[exp.name] = exp
		p.order = append(p.order, exp.name)
		if exp.exp != nil {
			p.result.Experiments[exp.name] = exp.exp.FaultType
		}
	}
	if p.approvals, err = api.List(ctx, cluster.Approvals); err != nil {
		return nil, fmt.Errorf("cannot list approvals: %w", err)
	}
	if p.requests, err = api.List(ctx, cluster.RunRequests); err != nil {
		return nil, fmt.Errorf("cannot list run requests: %w", err)
	}
	slices.SortStableFunc(p.approvals, byAge)
	slices.SortStableFunc(p.requests, byAge)
	jobs, err := api.Jobs(ctx, RunSelector)
	if err != nil {
		return nil, fmt.Errorf("cannot list Jobs: %w", err)
	}
	for _, job := range jobs {
		p.jobs[nameOf(job)] = job
		key := pyjson.Str(job, "metadata", "annotations", settings.APIGroup+"/blast-radius")
		if key != "" && !Finished(job) {
			p.busy[key] = true
		}
	}
	if halt, err := api.ReadHalt(ctx); err != nil {
		p.halted = "no run starts while the kill switch cannot be read: " + err.Error()
	} else if halt != nil {
		p.halted = "the kill switch is on: " + halt.Describe()
	}
	return p, nil
}

func parse(obj object, group string) *parsed {
	found := &parsed{name: nameOf(obj), obj: obj}
	if found.exp, found.err = spec.ParseExperiment(obj, group); found.err == nil {
		found.digest = spec.Hash(found.name, pyjson.Obj(obj, "spec"))
	}
	return found
}

// with is a copy of a status with some fields replaced.
func with(status object, changes object) object {
	out := maps.Clone(status)
	if out == nil {
		out = object{}
	}
	maps.Copy(out, changes)
	return out
}

// carried is what a standing approval keeps from one phase to the next.
func carried(status object) object {
	kept := object{}
	for _, key := range []string{"runs", "onDemand"} {
		if pyjson.Truthy(status[key]) {
			kept[key] = status[key]
		}
	}
	if last := pyjson.Str(status, "schedule", "lastScheduledAt"); last != "" {
		kept["schedule"] = object{"lastScheduledAt": last}
	}
	return kept
}

func withRun(status, run object) list {
	record := object{}
	for _, key := range runKeys {
		if run[key] != nil {
			record[key] = run[key]
		}
	}
	if message, ok := record["message"].(string); ok {
		record["message"] = pyjson.First(message, maxRunMessage)
	}
	runs := append(list{record}, pyjson.List(status, "runs")...)
	return runs[:min(len(runs), runsKept)]
}

// afterRepeatedRun is a standing approval's status once one of its runs is over. A run
// that ended without a result, or whose restore failed, may have left damage. It stops the
// approval, so the next run never starts on top of it.
func afterRepeatedRun(status object) object {
	runs := withRun(status, status)
	if status["phase"] == "Failed" || status["restoreOk"] == false {
		what := "On-demand runs have"
		if pyjson.Truthy(status["scheduledAt"]) {
			what = "The schedule has"
		}
		return with(status, object{
			"phase":   "Failed",
			"message": fmt.Sprintf("%v. %s stopped; approve the experiment again once its target is healthy", status["message"], what),
			"runs":    runs,
		})
	}
	return with(carried(status), object{"runs": runs})
}

func runsUsed(status object) int { return pyjson.Int(status, "onDemand", "runsUsed") }

// newlyEnded is the runs a change of an approval's status says are over, oldest first. A
// standing approval lists each of its runs, and its own phase is not one. Any other
// approval is one run.
func newlyEnded(old, status object) []object {
	known := pyjson.List(old, "runs")
	var ended []object
	for _, run := range slices.Backward(pyjson.List(status, "runs")) {
		if !slices.ContainsFunc(known, func(k any) bool { return reflect.DeepEqual(k, run) }) {
			ended = append(ended, run.(object))
		}
	}
	if len(ended) > 0 {
		return ended
	}
	phase := status["phase"]
	if !terminal(phase) || terminal(old["phase"]) {
		return nil
	}
	if phase == "Completed" && !pyjson.Truthy(status["job"]) {
		return nil // a schedule or an on-demand approval that reached its end
	}
	return []object{status}
}

func clean(status object) object {
	out := object{}
	for key, value := range status {
		if value != nil {
			out[key] = value
		}
	}
	return out
}

// mergePatch turns old into new: a key that went away becomes null.
func mergePatch(old, status object) object {
	patch := object{}
	for key := range old {
		if _, kept := status[key]; !kept {
			patch[key] = nil
		}
	}
	for key, value := range status {
		before, wasObject := old[key].(object)
		if after, isObject := value.(object); wasObject && isObject {
			value = mergePatch(before, after)
		}
		patch[key] = value
	}
	return patch
}

// --- a finished Job ---------------------------------------------------------------------

// reportsOf is where the Job stored its report, and a note for people if a store failed.
func reportsOf(body object) (any, string) {
	var reports list
	notes := ""
	for _, raw := range pyjson.List(body, "reports") {
		report, ok := raw.(object)
		if !ok {
			continue
		}
		reports = append(reports, report)
		if !pyjson.Truthy(report["delivered"]) {
			notes += fmt.Sprintf("; report not stored in %s: %s", shown(report["store"]), shown(report["error"]))
		}
	}
	if reports == nil {
		return nil, notes
	}
	return reports, notes
}

// shown is str() of a JSON value.
func shown(value any) string {
	switch v := value.(type) {
	case nil:
		return "None"
	case bool:
		if v {
			return "True"
		}
		return "False"
	}
	return fmt.Sprint(value)
}

// outcome is an approval's status fields from a finished Job's termination message.
func outcome(body object) object {
	if pyjson.Truthy(body["refused"]) {
		var refusal any
		if found := pyjson.Obj(body, "refusal"); found != nil {
			refusal = found
		}
		return object{
			"phase":   "Refused",
			"message": pyjson.First(shown(body["refused"]), maxMessage),
			"refusal": refusal,
		}
	}
	if pyjson.Truthy(body["verdict"]) {
		message := fmt.Sprintf("run %s, verdict %s", shown(body["status"]), shown(body["verdict"]))
		if detail := body["error"]; pyjson.Truthy(detail) {
			message += ": " + shown(detail)
		} else if detail := body["abortReason"]; pyjson.Truthy(detail) {
			message += ": " + shown(detail)
		}
		reports, note := reportsOf(body)
		return object{
			"phase":     "Completed",
			"verdict":   shown(body["verdict"]),
			"runStatus": body["status"],
			"runId":     body["runId"],
			"restoreOk": body["restoreOk"],
			"message":   message + note,
			"reports":   reports,
		}
	}
	return object{
		"phase": "Failed",
		"message": "the Job ended without a result; tremor recover will undo any fault it " +
			"left once its ledger entry is stale",
	}
}

// --- approvals --------------------------------------------------------------------------

func (p *pass) stamp() string { return pyjson.Stamp(p.now) }

func (p *pass) follow(ctx context.Context, approval, current object) (object, error) {
	name := pyjson.Str(current, "job")
	job := p.jobs[name]
	switch {
	case job == nil && current["phase"] == "Starting":
		return p.retryCreate(ctx, approval, current), nil
	case job == nil:
		p.result.NeedsRecover = true
		return with(current, object{
			"phase":      "Failed",
			"finishedAt": p.stamp(),
			"message":    fmt.Sprintf("Job %s no longer exists and left no result", name),
		}), nil
	case Finished(job):
		message, err := p.api.JobMessage(ctx, name)
		if err != nil {
			return nil, fmt.Errorf("cannot read the result of Job %s: %w", name, err)
		}
		body, err := pyjson.DecodeObject([]byte(message))
		if err == nil {
			p.bodies[nameOf(approval)] = body
		}
		result := outcome(body)
		if result["phase"] == "Failed" {
			p.result.NeedsRecover = true
		}
		result["finishedAt"] = p.stamp()
		return with(current, result), nil
	case active(job):
		return with(current, object{"phase": "Running", "message": fmt.Sprintf("Job %s is running", name)}), nil
	}
	return current, nil
}

func (p *pass) retryCreate(ctx context.Context, approval, current object) object {
	ended := func(phase, message string) object {
		return with(current, object{"phase": phase, "finishedAt": p.stamp(), "message": message})
	}
	exp := p.experiments[pyjson.Str(approval, "spec", "experiment")]
	due, scheduled := pyjson.Time(current["scheduledAt"])
	if exp == nil || exp.exp == nil || exp.digest != pyjson.Str(approval, "spec", "specHash") {
		phase := "Missed"
		if !scheduled && !pyjson.Truthy(current["request"]) {
			phase = "Failed"
		}
		return ended(phase, "the Experiment changed or was removed before its Job was created")
	}
	job := pyjson.Str(current, "job")
	if exp.exp.Schedule != nil && scheduled && p.isLate(exp.exp.Schedule, due) {
		return ended("Missed", fmt.Sprintf("Job %s could not be created in time", job))
	}
	if gone := p.requesterGone(current); gone != "" {
		return ended("Missed", gone)
	}
	image := p.settings.jobImage()
	if image == "" {
		return with(current, object{"message": "no image for run Jobs"})
	}
	if p.halted != "" {
		return with(current, object{"message": pyjson.First(p.halted, maxMessage)})
	}
	p.create(ctx, exp, approval, job, image)
	return current
}

func (p *pass) create(ctx context.Context, exp *parsed, approval object, job, image string) {
	key := exp.exp.BlastRadiusKey()
	body := p.settings.buildJob(exp, approval, job, image, key, pyjson.Str(approval, "status", "request", "name"))
	p.busy[key] = true
	created, err := p.api.CreateJob(ctx, body)
	if err != nil {
		slog.Warn("cannot create the Job yet", "job", job, "error", err)
		return
	}
	if created {
		p.result.JobsCreated = append(p.result.JobsCreated, job)
		slog.Info("started a Job", "job", job, "approval", nameOf(approval))
	}
}

// judge gives the status of an approval not yet started, or the experiment if it may run.
func (p *pass) judge(obj object) (object, *parsed) {
	refused := func(err error) object {
		return object{"phase": "Refused", "message": pyjson.First(err.Error(), maxMessage)}
	}
	approval, err := spec.ParseApproval(obj)
	if err != nil {
		return refused(err), nil
	}
	name := pyjson.Quote(approval.Experiment)
	exp := p.experiments[approval.Experiment]
	if exp == nil {
		return object{"phase": "Pending", "message": fmt.Sprintf("no Experiment named %s here", name)}, nil
	}
	if exp.exp == nil {
		return object{"phase": "Pending", "message": fmt.Sprintf("Experiment %s is invalid; see its status", name)}, nil
	}
	if exp.digest != approval.SpecHash {
		return object{"phase": "Stale", "message": fmt.Sprintf("Experiment %s has changed since it was approved", name)}, nil
	}
	if ended := p.onDemandEnded(approval); ended != "" {
		return object{"phase": "Completed", "message": ended}, nil
	}
	err = signed.Authenticate(approval, &p.settings.Config.Approvals, p.now, exp.exp.Schedule != nil)
	if err != nil {
		status := refused(err)
		if signed.IsIncomplete(err) {
			status["phase"] = "Pending"
		}
		return status, nil
	}
	return nil, exp
}

// onDemandEnded is why an approval for on-demand runs allows no more of them, or empty.
func (p *pass) onDemandEnded(approval *spec.Approval) string {
	limits := approval.OnDemand
	if limits == nil {
		return ""
	}
	if !p.now.Before(limits.Until) {
		return "on-demand runs ended on " + pyjson.Stamp(limits.Until)
	}
	if runsUsed(p.current[approval.Name]) >= limits.MaxRuns {
		if limits.MaxRuns == 1 {
			return "the only run of this approval has been used"
		}
		return fmt.Sprintf("all %d runs of this approval have been used", limits.MaxRuns)
	}
	return ""
}

func (p *pass) approvalsPass(ctx context.Context) error {
	candidates := map[string][]object{}
	var order []string
	flying := map[string]bool{}
	for _, approval := range p.approvals {
		name, current := nameOf(approval), statusOf(approval)
		if terminal(current["phase"]) {
			p.desired[name] = current
			continue
		}
		if pyjson.Truthy(current["job"]) && inFlight(current["phase"]) {
			followed, err := p.follow(ctx, approval, current)
			if err != nil {
				return err
			}
			current = followed
			over := !inFlight(current["phase"])
			if over && (pyjson.Truthy(current["scheduledAt"]) || pyjson.Truthy(current["request"])) {
				current = afterRepeatedRun(current)
			}
			if _, settled := current["phase"]; settled {
				p.desired[name] = current
				if !over {
					flying[pyjson.Str(approval, "spec", "experiment")] = true
				}
				continue
			}
		}
		p.current[name] = current
		status, exp := p.judge(approval)
		if status != nil {
			p.desired[name] = with(carried(current), status)
			continue
		}
		if pyjson.Get(approval, "spec", "onDemand") != nil {
			p.standReady(exp.name, approval)
			continue
		}
		if candidates[exp.name] == nil {
			order = append(order, exp.name)
		}
		candidates[exp.name] = append(candidates[exp.name], approval)
	}
	for _, name := range order {
		if err := p.startOne(ctx, p.experiments[name], candidates[name], flying[name]); err != nil {
			return err
		}
	}
	return nil
}

func (p *pass) startOne(ctx context.Context, exp *parsed, waiting []object, busy bool) error {
	if exp.exp.Schedule != nil {
		return p.startScheduled(ctx, exp, waiting, busy)
	}
	if refusal := p.settings.Config.ChangeWindows.Refuse(p.now, exp.exp.SecondsNeeded()); refusal != nil {
		for _, approval := range waiting {
			p.desired[nameOf(approval)] = object{
				"phase":      "Refused",
				"finishedAt": p.stamp(),
				"message":    pyjson.First(refusal.Message, maxMessage),
				"refusal":    refusal.Status,
			}
		}
		return nil
	}
	for _, approval := range waiting[1:] {
		p.desired[nameOf(approval)] = object{
			"phase": "Waiting", "message": "an earlier approval of this experiment runs first",
		}
	}
	first := waiting[0]
	reason := "another run of this experiment is in progress"
	if !busy {
		var err error
		if reason, err = p.heldBack(ctx, exp.exp); err != nil {
			return err
		}
	}
	if reason != "" {
		p.desired[nameOf(first)] = object{"phase": "Waiting", "message": reason}
		return nil
	}
	return p.launch(ctx, exp, first, jobName(exp.name, uidOr(first)), nil)
}

func uidOr(approval object) string {
	if uid := uidOf(approval); uid != "" {
		return uid
	}
	return nameOf(approval)
}

// heldBack is why a run that is otherwise ready must wait: the kill switch or another run.
func (p *pass) heldBack(ctx context.Context, exp *spec.Experiment) (string, error) {
	if p.halted != "" {
		return pyjson.First(p.halted, maxMessage), nil
	}
	key := exp.BlastRadiusKey()
	if p.busy[key] {
		return fmt.Sprintf("blast radius %s is busy with another Tremor run", key), nil
	}
	lease, err := p.api.ReadLease(ctx, leaseName(key))
	if err != nil {
		return "", fmt.Errorf("cannot read the Lease on blast radius %s: %w", key, err)
	}
	if holder := cluster.HolderOf(lease, p.now); holder != "" {
		return fmt.Sprintf("blast radius %s is held by %s", key, holder), nil
	}
	return "", nil
}

func (p *pass) launch(ctx context.Context, exp *parsed, approval object, job string, extra object) error {
	name, image := nameOf(approval), p.settings.jobImage()
	if image == "" {
		p.desired[name] = with(carried(p.current[name]), object{
			"phase": "Pending",
			"message": "no image for run Jobs: set runner.jobImage in the tool config or " +
				"TREMOR_RUNNER_IMAGE on the runner",
		})
		return nil
	}
	status := with(object{
		"phase":     "Starting",
		"job":       job,
		"specHash":  exp.digest,
		"startedAt": p.stamp(),
		"message":   "starting Job " + job,
	}, extra)
	// Record the Job's name before creating it, so the Job can check it was meant.
	if err := p.writeApproval(ctx, approval, status); err != nil {
		return fmt.Errorf("cannot record Job %s on approval %s: %w", job, name, err)
	}
	p.desired[name] = status
	p.create(ctx, exp, approval, job, image)
	return nil
}

// --- schedules --------------------------------------------------------------------------

func (p *pass) isLate(schedule *when.Schedule, due time.Time) bool {
	return p.now.Sub(due) > time.Duration(schedule.StartingDeadlineSeconds)*time.Second
}

// due is the newest scheduled time this approval has not dealt with yet. Times from before
// the approval was created are not its business.
func (p *pass) due(exp *parsed, approval object) (time.Time, bool) {
	since, ok := pyjson.Time(pyjson.Get(p.current[nameOf(approval)], "schedule", "lastScheduledAt"))
	if !ok {
		if since, ok = pyjson.Time(pyjson.Get(approval, "metadata", "creationTimestamp")); !ok {
			return time.Time{}, false
		}
	}
	// The times of a random schedule are drawn from the Experiment's UID and not the
	// approval's, so approving again never adds a run.
	return exp.exp.Schedule.LatestDue(since, p.now, uidOf(exp.obj))
}

// startScheduled starts the run that is due on the oldest approval; the others stand by.
func (p *pass) startScheduled(ctx context.Context, exp *parsed, waiting []object, busy bool) error {
	standby := waiting
	if !busy {
		standby = waiting[1:]
	}
	for _, approval := range standby {
		name := nameOf(approval)
		kept := carried(p.current[name])
		if passed, ok := p.due(exp, approval); ok {
			// Left to the approval in force, so taking over later catches up on nothing.
			kept["schedule"] = object{"lastScheduledAt": pyjson.Stamp(passed)}
		}
		p.desired[name] = with(kept, object{
			"phase": "Waiting", "message": "an earlier approval of this schedule is in force",
		})
	}
	if busy {
		return nil
	}
	return p.advance(ctx, exp, waiting[0])
}

func (p *pass) advance(ctx context.Context, exp *parsed, approval object) error {
	name, schedule := nameOf(approval), exp.exp.Schedule
	current := p.current[name]
	kept := carried(current)
	windows, needed := &p.settings.Config.ChangeWindows, exp.exp.SecondsNeeded()
	if due, ok := p.due(exp, approval); ok {
		run := object{"scheduledAt": pyjson.Stamp(due), "finishedAt": p.stamp()}
		dealtWith := object{"lastScheduledAt": pyjson.Stamp(due)}
		heldBack, err := p.heldBack(ctx, exp.exp)
		if err != nil {
			return err
		}
		refusal := windows.Refuse(p.now, needed)
		switch {
		case p.isLate(schedule, due):
			run["phase"] = "Missed"
			message := fmt.Sprintf("not started within %ds of its time", schedule.StartingDeadlineSeconds)
			waited := current["phase"] == "Waiting" || current["phase"] == "Pending"
			if why := pyjson.Str(current, "message"); waited && why != "" {
				message += ": " + why
			}
			run["message"] = message
		case refusal != nil:
			run["phase"], run["message"], run["refusal"] = "Refused", refusal.Message, refusal.Status
		case heldBack != "":
			p.desired[name] = with(kept, object{"phase": "Waiting", "message": heldBack})
			return nil
		default:
			job := jobName(exp.name, uidOr(approval)+"/"+pyjson.Stamp(due))
			return p.launch(ctx, exp, approval, job,
				with(kept, object{"scheduledAt": pyjson.Stamp(due), "schedule": dealtWith}))
		}
		slog.Info("a scheduled run did not start", "approval", name, "phase", run["phase"], "why", run["message"])
		kept = object{"runs": withRun(kept, run), "schedule": dealtWith}
	}
	following, ok := schedule.NextAfter(p.now, uidOf(exp.obj))
	if !ok {
		p.desired[name] = with(kept, object{
			"phase": "Completed", "message": "the schedule ended on " + schedule.LastDay(),
		})
		return nil
	}
	status := object{
		"phase":    "Scheduled",
		"schedule": with(pyjson.Obj(kept, "schedule"), object{"nextRunAt": pyjson.Stamp(following)}),
		"message":  nil,
	}
	if blocked := windows.Blocked(following, needed); blocked != "" {
		status["message"] = "the next run will be refused: " + blocked
	}
	p.desired[name] = with(kept, status)
	return nil
}

// --- run requests -----------------------------------------------------------------------

func (p *pass) standReady(experiment string, obj object) {
	approval, err := spec.ParseApproval(obj)
	if err != nil || approval.OnDemand == nil {
		return
	}
	limits, kept := approval.OnDemand, carried(p.current[approval.Name])
	p.desired[approval.Name] = with(kept, object{
		"phase": "Ready",
		"message": fmt.Sprintf("%d of %d runs left, until %s",
			limits.MaxRuns-runsUsed(kept), limits.MaxRuns, pyjson.Stamp(limits.Until)),
	})
	p.ready[experiment] = append(p.ready[experiment], obj)
}

// requesterGone is why a Job named for a request and not created yet must not be, or empty.
func (p *pass) requesterGone(current object) string {
	wanted := pyjson.Obj(current, "request")
	if len(wanted) == 0 {
		return ""
	}
	if named, ok := pyjson.Time(current["startedAt"]); ok && p.now.Sub(named) > requestStart {
		return fmt.Sprintf("Job %s could not be created in time", pyjson.Str(current, "job"))
	}
	for _, request := range p.requests {
		if uidOf(request) == pyjson.Str(wanted, "uid") {
			if pyjson.Truthy(pyjson.Get(request, "spec", "cancel")) {
				return "cancelled before it started"
			}
			return ""
		}
	}
	return "the run request was deleted before its run started"
}

func (p *pass) requestsPass(ctx context.Context) error {
	for _, request := range p.requests {
		current := statusOf(request)
		if terminal(current["phase"]) {
			p.tidy(ctx, request, current)
			continue
		}
		answer, err := p.answer(ctx, request, current)
		if err != nil {
			return err
		}
		p.answers[nameOf(request)] = answer
	}
	return nil
}

// tidy removes an answered request once its Job would be gone too.
func (p *pass) tidy(ctx context.Context, request, status object) {
	ended, ok := pyjson.Time(status["finishedAt"])
	keep := time.Duration(p.settings.Config.Runner.JobTTLSeconds) * time.Second
	if !ok || p.now.Sub(ended) <= keep {
		return
	}
	if err := p.api.DeleteRunRequest(ctx, nameOf(request), uidOf(request)); err != nil {
		slog.Warn("cannot remove a run request", "request", nameOf(request), "error", err)
	}
}

func (p *pass) answer(ctx context.Context, request, current object) (object, error) {
	experiment := pyjson.Str(request, "spec", "experiment")
	job := pyjson.Str(current, "job")
	known := job != ""
	if !known {
		// Known from the request alone, so a run is found again even if the runner died
		// before it wrote the request's status.
		job = jobName(experiment, uidOf(request))
	}
	if run := p.runOf(job); run != nil {
		return run, nil
	}
	if known {
		return with(current, object{
			"phase":      "Failed",
			"finishedAt": p.stamp(),
			"passed":     false,
			"message": fmt.Sprintf("approval %s was deleted during the run, so how Job %s ended is not known here",
				shown(current["approval"]), job),
		}), nil
	}
	refusal, err := p.startRequested(ctx, request, experiment, job)
	if err != nil {
		return nil, err
	}
	if run := p.runOf(job); run != nil {
		return run, nil
	}
	if refusal == nil {
		refusal = object{"message": "the run could not be started"}
	}
	return with(object{"phase": "Refused", "finishedAt": p.stamp(), "passed": false}, refusal), nil
}

// runOf is a request's status, from the approval that its run is recorded on.
func (p *pass) runOf(job string) object {
	for _, approval := range p.approvals {
		name := nameOf(approval)
		status, ok := p.desired[name]
		if !ok {
			status = statusOf(approval)
		}
		for _, raw := range append(slices.Clone(pyjson.List(status, "runs")), any(status)) {
			run := raw.(object)
			if pyjson.Str(run, "job") != job {
				continue
			}
			answer := object{"approval": name}
			for _, key := range runKeys {
				if value, found := run[key]; found && key != "request" {
					answer[key] = value
				}
			}
			if !inFlight(answer["phase"]) {
				if answer["phase"] == "Missed" {
					answer["phase"] = "Refused"
				}
				answer["passed"] = answer["verdict"] == "held"
			}
			return answer
		}
	}
	return nil
}

// startRequested starts the run a new request asks for, or says why not.
func (p *pass) startRequested(ctx context.Context, obj object, name, job string) (object, error) {
	no := func(format string, args ...any) (object, error) {
		return object{"message": pyjson.First(fmt.Sprintf(format, args...), maxMessage)}, nil
	}
	request, err := spec.ParseRunRequest(obj)
	if err != nil {
		return no("%s", err)
	}
	if request.Cancel {
		return no("cancelled before it started")
	}
	created, ok := pyjson.Time(pyjson.Get(obj, "metadata", "creationTimestamp"))
	if !ok || p.now.Sub(created) > requestStart {
		return no("the runner did not see it within %s", requestStartText)
	}
	exp := p.experiments[name]
	if exp == nil {
		return no("no Experiment named %s here", pyjson.Quote(name))
	}
	if exp.exp == nil {
		return no("Experiment %s is invalid; see its status", pyjson.Quote(name))
	}
	ready := p.ready[name]
	if len(ready) == 0 {
		return no("%s", p.whyNotReady(name))
	}
	if refusal := p.settings.Config.ChangeWindows.Refuse(p.now, exp.exp.SecondsNeeded()); refusal != nil {
		return object{"message": pyjson.First(refusal.Message, maxMessage), "refusal": refusal.Status}, nil
	}
	heldBack, err := p.heldBack(ctx, exp.exp)
	if err != nil {
		return nil, err
	}
	if heldBack != "" {
		return no("%s", heldBack)
	}
	if p.settings.jobImage() == "" {
		return no("no image for run Jobs: see the runner's configuration")
	}
	approval := ready[0]
	p.ready[name] = ready[1:]
	kept := carried(p.current[nameOf(approval)])
	askedBy := object{"name": request.Name}
	if request.UID != "" {
		askedBy["uid"] = request.UID
	}
	if request.RequestedBy != "" {
		askedBy["requestedBy"] = request.RequestedBy
	}
	return nil, p.launch(ctx, exp, approval, job, with(kept, object{
		"request": askedBy,
		// Counted before the Job exists, so no crash can give a run away for free.
		"onDemand": object{"runsUsed": runsUsed(kept) + 1},
	}))
}

func (p *pass) whyNotReady(experiment string) string {
	last, lastStatus, found := "", object{}, false
	for _, approval := range p.approvals {
		if pyjson.Str(approval, "spec", "experiment") != experiment || pyjson.Get(approval, "spec", "onDemand") == nil {
			continue
		}
		last, lastStatus, found = nameOf(approval), p.desired[nameOf(approval)], true
		if inFlight(lastStatus["phase"]) {
			return fmt.Sprintf("another requested run of %s is in progress", pyjson.Quote(experiment))
		}
	}
	if !found {
		return fmt.Sprintf("nobody has approved %s for on-demand runs", pyjson.Quote(experiment))
	}
	return fmt.Sprintf("approval %s is %s: %s", last, shown(lastStatus["phase"]), shown(lastStatus["message"]))
}

// --- experiments ------------------------------------------------------------------------

func (p *pass) experimentStatus(exp *parsed) object {
	type record struct {
		approval string
		run      object
	}
	var mine []object
	var history []record
	for _, approval := range p.approvals {
		if pyjson.Str(approval, "spec", "experiment") != exp.name {
			continue
		}
		status, ok := p.desired[nameOf(approval)]
		if !ok {
			status = statusOf(approval)
		}
		mine = append(mine, status)
		// A standing approval's past runs count like those of approvals used once.
		history = append(history, record{nameOf(approval), status})
		for _, run := range pyjson.List(status, "runs") {
			history = append(history, record{nameOf(approval), run.(object)})
		}
	}
	base := object{"observedGeneration": pyjson.Get(exp.obj, "metadata", "generation")}
	if exp.digest != "" {
		base["observedSpecHash"] = exp.digest
	}
	var last, refusal *record
	for i := range history {
		r := &history[i]
		if pyjson.Truthy(r.run["job"]) &&
			(last == nil || pyjson.Str(r.run, "startedAt") > pyjson.Str(last.run, "startedAt")) {
			last = r
		}
		if (pyjson.Truthy(r.run["refusal"]) || r.run["phase"] == "Missed") &&
			(refusal == nil || pyjson.Str(r.run, "finishedAt") > pyjson.Str(refusal.run, "finishedAt")) {
			refusal = r
		}
	}
	if last != nil {
		run := object{"approval": last.approval}
		for _, key := range []string{"job", "phase", "runId", "verdict", "reports", "startedAt", "finishedAt"} {
			run[key] = last.run[key]
		}
		base["lastRun"] = clean(run)
	}
	if refusal != nil {
		base["lastRefusal"] = object{
			"approval": refusal.approval, "at": refusal.run["finishedAt"], "message": refusal.run["message"],
		}
	}
	if exp.exp == nil {
		return with(base, object{"phase": "Invalid", "message": pyjson.First(exp.err.Error(), maxInvalid)})
	}
	first := func(phase string) object {
		for _, status := range mine {
			if status["phase"] == phase {
				return status
			}
		}
		return nil
	}
	if slices.ContainsFunc(mine, func(s object) bool { return inFlight(s["phase"]) }) {
		return with(base, object{"phase": "Running"})
	}
	if status := first("Scheduled"); status != nil {
		return with(base, object{
			"phase":     "Scheduled",
			"nextRunAt": pyjson.Get(status, "schedule", "nextRunAt"),
			"message":   status["message"],
		})
	}
	for _, phase := range []string{"Waiting", "Ready"} {
		if status := first(phase); status != nil {
			return with(base, object{"phase": phase, "message": status["message"]})
		}
	}
	if last != nil {
		phase := "Failed"
		if last.run["phase"] == "Completed" {
			phase = "Completed"
		}
		return with(base, object{"phase": phase, "message": last.run["message"]})
	}
	return with(base, object{"phase": "AwaitingApproval"})
}

// --- writes -----------------------------------------------------------------------------

func same(a, b object) bool { return reflect.DeepEqual(pyjson.Normal(a), pyjson.Normal(b)) }

func (p *pass) writeApproval(ctx context.Context, approval, status object) error {
	status = pyjson.Copy(clean(status))
	old := statusOf(approval)
	if same(old, status) {
		return nil
	}
	if err := p.api.PatchStatus(ctx, cluster.Approvals, nameOf(approval), mergePatch(old, status)); err != nil {
		return err
	}
	for _, run := range newlyEnded(old, status) {
		p.result.Finished = append(p.result.Finished, p.finished(approval, run))
	}
	approval["status"] = status
	return nil
}

func oneOf(value any, allowed []string) *string {
	if text, ok := value.(string); ok && slices.Contains(allowed, text) {
		return &text
	}
	return nil
}

func (p *pass) finished(approval, status object) FinishedRun {
	run := FinishedRun{Phase: pyjson.Str(status, "phase")}
	// Only known names become labels: anyone who can create approvals can invent one.
	if exp := p.experiments[pyjson.Str(approval, "spec", "experiment")]; exp != nil && exp.exp != nil {
		run.Experiment, run.Fault = exp.name, exp.exp.FaultType
	}
	if run.Phase != "Completed" {
		return run
	}
	body := p.bodies[nameOf(approval)]
	run.Verdict, run.AbortCause = oneOf(body["verdict"], Verdicts), oneOf(body["abortCause"], AbortCauses)
	if ok, isBool := body["restoreOk"].(bool); isBool {
		run.RestoreOK = &ok
	}
	if n, isNumber := body["restoreSeconds"].(json.Number); isNumber {
		if seconds, err := n.Float64(); err == nil && !math.IsInf(seconds, 0) && seconds >= 0 {
			run.RestoreSeconds = &seconds
		}
	}
	return run
}

func (p *pass) writeAll(ctx context.Context) {
	for _, approval := range p.approvals {
		name := nameOf(approval)
		if status, ok := p.desired[name]; ok {
			if err := p.writeApproval(ctx, approval, status); err != nil {
				slog.Warn("cannot update the status of an approval", "approval", name, "error", err)
			}
		}
	}
	patch := func(plural string, obj, status object) {
		old, status := statusOf(obj), pyjson.Copy(clean(status))
		if same(old, status) {
			return
		}
		if err := p.api.PatchStatus(ctx, plural, nameOf(obj), mergePatch(old, status)); err != nil {
			slog.Warn("cannot update a status", "resource", plural, "name", nameOf(obj), "error", err)
		}
	}
	for _, request := range p.requests {
		if answer, ok := p.answers[nameOf(request)]; ok {
			patch(cluster.RunRequests, request, answer)
		}
	}
	for _, name := range p.order {
		exp := p.experiments[name]
		patch(cluster.Experiments, exp.obj, p.experimentStatus(exp))
	}
}
