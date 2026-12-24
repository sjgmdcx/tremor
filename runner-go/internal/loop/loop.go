// Package loop is the runner's life: hold the leader Lease, have the faults that dead runs
// left behind undone, and reconcile every few seconds.
package loop

import (
	"context"
	"fmt"
	"log/slog"
	"time"

	"tremor/runner-go/internal/controller"
	"tremor/runner-go/internal/ledger"
	"tremor/runner-go/internal/metrics"
	"tremor/runner-go/internal/pyjson"
)

const (
	// leaderLease is the Python runner's too, so the two never lead at the same time.
	leaderLease   = "tremor-runner"
	leaseDuration = 30 * time.Second
	// passTimeout ends a pass before the Lease that allows it could expire.
	passTimeout    = 25 * time.Second
	releaseTimeout = 5 * time.Second
)

// Cluster is what the loop needs of the API server.
type Cluster interface {
	controller.API
	ledger.Source
	TryAcquire(ctx context.Context, name, holder string, duration time.Duration, now time.Time) (string, error)
	Release(ctx context.Context, name, holder string) error
}

// Runner is one replica.
type Runner struct {
	Cluster  Cluster
	Settings *controller.Settings
	Holder   string
	// ServiceAccount is the runner's own, which recovery Jobs use.
	ServiceAccount string
	Metrics        *metrics.Runner // nil if they are off
	Clock          func() time.Time

	leading      bool
	recoverDue   bool
	recovering   string // the recovery Job being waited for
	nextRecovery time.Time
}

// Serve runs until ctx is done, finishes the pass it is in and gives up the leader Lease.
func (r *Runner) Serve(ctx context.Context) {
	work := context.WithoutCancel(ctx)
	r.recoverDue = true
	r.scheduleRecovery(r.Clock())
	poll := time.Duration(r.Settings.Config.Runner.PollSeconds) * time.Second
	for ctx.Err() == nil {
		pass, cancel := context.WithTimeout(work, passTimeout)
		if err := r.Pass(pass); err != nil {
			slog.Error("this pass failed; trying again", "error", err)
		}
		cancel()
		select {
		case <-ctx.Done():
		case <-time.After(poll):
		}
	}
	release, cancel := context.WithTimeout(work, releaseTimeout)
	defer cancel()
	if err := r.Cluster.Release(release, leaderLease, r.Holder); err != nil {
		slog.Warn("cannot give up the leader Lease; it expires on its own", "error", err)
	}
}

func (r *Runner) scheduleRecovery(now time.Time) {
	if every := r.Settings.Config.Runner.RecoverEverySeconds; every > 0 {
		r.nextRecovery = now.Add(time.Duration(every) * time.Second)
	}
}

// Pass does everything that is due now, if this replica leads.
func (r *Runner) Pass(ctx context.Context) error {
	now := r.Clock()
	holder, err := r.Cluster.TryAcquire(ctx, leaderLease, r.Holder, leaseDuration, now)
	r.lead(err == nil && holder == r.Holder, holder)
	if err != nil {
		return fmt.Errorf("cannot take the leader Lease: %w", err)
	}
	if !r.leading {
		return nil
	}
	if !r.nextRecovery.IsZero() && !now.Before(r.nextRecovery) {
		r.recoverDue = true
		r.scheduleRecovery(now)
	}
	waiting, err := r.recover(ctx, now)
	if err != nil {
		return err
	}
	if waiting {
		return nil // no run starts while an old fault is being undone
	}
	result, err := controller.Reconcile(ctx, r.Cluster, r.Settings, now)
	if err != nil {
		return err
	}
	if result.NeedsRecover {
		r.recoverDue = true
	}
	if r.Metrics != nil {
		r.Metrics.Observe(result)
	}
	return nil
}

func (r *Runner) lead(leading bool, holder string) {
	if r.Metrics != nil {
		r.Metrics.SetLeading(leading)
	}
	if leading && !r.leading {
		slog.Info("leading", "as", r.Holder)
		// Whoever led before may have died in the middle of anything.
		r.recoverDue = true
	}
	if !leading && r.leading {
		slog.Warn("lost the leader Lease", "to", holder)
		r.recovering = ""
	}
	r.leading = leading
}

// recover keeps at most one recovery Job going, and says whether one is.
func (r *Runner) recover(ctx context.Context, now time.Time) (bool, error) {
	if !r.recoverDue && r.recovering == "" && r.Metrics == nil {
		return false, nil
	}
	open, err := ledger.Open(ctx, r.Cluster)
	if r.Metrics != nil {
		r.Metrics.Ledger(open, err, now)
	}
	if !r.recoverDue && r.recovering == "" {
		return false, nil
	}
	if err != nil {
		// As with the Python runner, an unreadable ledger is reported and stops nothing.
		slog.Error("cannot tell whether a fault was left behind", "error", err)
		return false, nil
	}
	jobs, err := r.Cluster.Jobs(ctx, controller.RecoverSelector)
	if err != nil {
		return false, fmt.Errorf("cannot list the recovery Jobs: %w", err)
	}
	for _, job := range jobs {
		name := pyjson.Str(job, "metadata", "name")
		if !controller.Finished(job) {
			r.recovering = name
			return true, nil
		}
		if name == r.recovering {
			report(job, name)
		}
	}
	r.recovering = ""
	if !r.recoverDue {
		return false, nil
	}
	orphaned := 0
	for i := range open {
		if open[i].Orphaned(now) {
			orphaned++
		}
	}
	if orphaned == 0 {
		// A run that died a moment ago still looks alive, so stay due while any fault is open.
		r.recoverDue = len(open) > 0
		return false, nil
	}
	if !r.Settings.HasImage() {
		slog.Error("no image for a recovery Job: set runner.jobImage in the tool config or " +
			"TREMOR_RUNNER_IMAGE on the runner")
		return false, nil
	}
	body := r.Settings.RecoverJob(r.ServiceAccount, now)
	name := pyjson.Str(body, "metadata", "name")
	if _, err := r.Cluster.CreateJob(ctx, body); err != nil {
		return false, fmt.Errorf("%d faults were left behind and recovery Job %s cannot be created: %w",
			orphaned, name, err)
	}
	slog.Warn("undoing faults that were left behind", "faults", orphaned, "job", name)
	r.recoverDue, r.recovering = false, name
	return true, nil
}

func report(job pyjson.Object, name string) {
	if pyjson.Truthy(pyjson.Get(job, "status", "succeeded")) {
		slog.Info("recovery finished", "job", name)
		return
	}
	slog.Error("recovery did not finish; its log says what to undo by hand", "job", name)
}
