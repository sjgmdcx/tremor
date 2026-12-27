# The Go runner

Tremor's in-cluster [runner](runner.md) exists twice: in Python, which is the default, and in Go. Both do the same job with the same resources, and only one is meant to stay. This page says how to try the Go one, where the two differ and how they are kept alike.

The Go runner is only the scheduler. It checks approvals, keeps schedules, answers run requests, creates Jobs and writes statuses. Everything that touches a target, the engines, probes, reports and the undoing of faults, stays in Python and runs in Jobs that use the Python image. Porting the engines is not planned.

## Try it

Set this in the Helm values, with the digest the image workflow published:

```yaml
image:                       # the Python image, for run Jobs. Still required
  repository: ghcr.io/your-org/tremor-runner
  digest: sha256:...
runner:
  implementation: go
  goImage:
    digest: sha256:...       # of ghcr.io/your-org/tremor-runner-go
```

Set `implementation: python` to go back. You can switch in either direction while runs are in progress. Both runners compete for the same leader Lease, so only one schedules at a time, and each carries on from the statuses the other wrote.

Experiments, approvals, run requests, the tool config, the metrics, the verdict endpoint and the status fields are the same. A signed approval stays valid.

## Where they differ

| | Python | Go |
| --- | --- | --- |
| Image | The one run Jobs use. 41 MB compressed, 153 MB on disk | A second one, 5 MB compressed, 13 MB on disk. Nodes that run Jobs pull the Python image as well |
| Contents | Python, Tremor and 21 packages | One static binary and the certificate bundle |
| Memory, idle leader | About 100 MiB | About 20 MiB |
| Time to start serving | 1.2 s | 0.05 s |
| Undoing what a dead run left behind | In the runner's own process | In a Job that runs `tremor recover` on the Python image, under the runner's account |
| A fault whose run died less than 90 s ago | Undone at the next periodic recovery (`runner.recoverEverySeconds`, 5 minutes) | Undone as soon as its heartbeat is 90 s old |

Memory and start-up times were measured with one leader polling every 2 seconds on a real Kubernetes 1.35 API server with a handful of objects, outside a container. They are for comparison, not for sizing.

**The recovery Job** exists because undoing a fault needs the engine. The runner creates it only when the fault ledger has an entry nobody looks after, and starts no new run until it has finished, which takes 10 minutes at most. It is labelled `app.kubernetes.io/component: recover`, so it is never taken for a run. If it cannot finish, its log says what to undo by hand, and the runner tries again after `runner.recoverEverySeconds`. With `implementation: go` the chart's admission policy also allows the runner this one Job, with this exact command and no Secret, and there is a NetworkPolicy for it. The Go runner therefore cannot undo anything while the cluster cannot start pods. The Python runner can.

**Wording and strictness.** The Go runner has its own validator, so the message on an invalid Experiment, approval or run request reads differently. It is a little stricter about types in the tool config. It refuses a number written as text, for example, which Python converts. It checks the shape of the whole tool config, and the rules between fields only for the settings it uses. `tremor config check` checks everything.

## How they are kept alike

- **One schema.** `uv run tremor manifests` writes JSON Schemas from the Python models to `runner-go/internal/spec/schemas/`, and the Go runner validates against those. CI fails if they are stale. Rules that a schema cannot express are written by hand in `runner-go/internal/spec/rules.go`.
- **The same tests.** `make go-parity` runs the whole unit suite with both runners. Every reconcile pass in it happens twice, once in Python on a copy of the fake cluster, and fails if the two leave behind a different status, Job or order of writes. Spec hashes, schedules, change windows, signatures, metrics and verdicts are compared in the same way.
- **Random cases.** `tests/unit/test_go_parity.py` breaks every example experiment in 150 ways, and drives busy clusters through days of random events.
- **One kind test.** The chart's end-to-end test runs once with each runner (`make e2e-helm RUNNER=go`).

So a change to the Python scheduler, or a new fault type with rules of its own, needs the same change in Go, or CI fails. That is the price of having both.

## Trial on a real cluster

Both runners were run side by side on a kind cluster with Kubernetes 1.37, using the images CI built and published for commit `76e8bbc`. The steps are in `tests/trial/runner-trial.sh`, and run in CI and by hand on one Alpine Linux machine.

| | Python | Go |
| --- | --- | --- |
| Pod delete and scale-down | Held, and restored by the run | Held, and restored by the run |
| Fault undone after the run's Job was killed | 193 to 195 s (GitHub Actions) and 194 s (Alpine machine) | 93 to 94 s (GitHub Actions) and 95 s (Alpine machine) |
| Memory of the active runner, idle for 2 minutes | 77 MiB | 10 to 11 MiB (GitHub Actions), 17 MiB (Alpine machine) |
| Restarts and error lines in the runner's log | 0 and 0 | 0 and 0 |

Each figure is from one run, not an average. The Python undo time depends on when its 5-minute recovery check falls, so it can take anywhere from about 90 seconds to 6.5 minutes. The idle figures cover 2 minutes, not a day.

The trial found that a killed run keeps its blast radius locked until the run's deadline passes, which is about 14 minutes here, with either runner. The fault is undone sooner, but nothing else can use the target meanwhile. The trial script clears the lock once the fault is undone. This is not yet a change to the runners.

### What the trial did not settle

- **The killed-run lock.** A run that dies keeps its blast radius's Lease for its duration plus its restore timeout plus 10 minutes, which is about 14 minutes here. Both runners behave the same, so this is a shared gap, not a Go one. The trial script releases the Lease once the fault is undone. A fix in the runners would need the Lease released when the fault is undone, which is their job, not the Job's. Not yet done.
- **Undo timing for Python.** It depends on when its periodic recovery check falls. Go undoes as soon as the heartbeat is 90 s old. A shorter Python check would narrow the gap, at the cost of more API calls.
- **Load.** Nothing here measured CPU under load, many experiments at once, or a day of idle running. Those would decide whether the memory gap matters in practice.
- **Faults themselves.** The trial did not time pod deletes or scale-downs under either runner, so any delay the runner adds to them is unknown.
- **Real-world use.** Go has only CI runs and these two trials. Python has been used longer.

### Why both are kept for now

Both runners stay, with Python as the default, while they are compared in use. Every scheduler change must go into both, and CI checks that they match. This is the cost of keeping both. The decision can be revisited once there is more evidence from people who run Tremor.

### Reproducing the trial

`tests/trial/runner-trial.sh` runs the trial on a kind cluster. Run `check` first, then `up`, then `python` and `go`, and `results` to compare. It uses the images named by the commit at the top of the script, and it does not change the runners. `down` deletes the cluster. Please post your figures on [issue 94](https://github.com/sjgmdcx/tremor/issues/94) with your cluster's Kubernetes version and platform.

## Working on it

It needs Go 1.27. The code is in `runner-go/`:

| Path | What it is |
| --- | --- |
| `cmd/tremor-runner` | The command |
| `cmd/parity` | A test tool that lets the Python tests call the Go code. In no image |
| `internal/controller` | The reconcile pass, and the Jobs it creates |
| `internal/loop` | Leader Lease, recovery and polling |
| `internal/spec` | Validation, the spec hash and what an Experiment, approval or request says |
| `internal/when` | Schedules and change windows |
| `internal/signed` | SSH signatures on approvals |
| `internal/cluster` | The Kubernetes API |
| `internal/config`, `ledger`, `metrics`, `verdict` | As their Python namesakes |

```sh
make go-check       # gofmt, go vet and the Go tests
make go-parity      # the unit suite with both runners side by side
make go-runner      # runner-go/bin/tremor-runner
```

The image is built from `image/runner-go/` by the same workflow as the [Python one](../README.md#runner-image), with the same checks, signature and SBOM, and published as `ghcr.io/<owner>/tremor-runner-go`.
