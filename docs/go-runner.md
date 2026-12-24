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
| API server unreachable | The process exits with an error and Kubernetes restarts it | Logs the error and tries again at the next poll |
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
