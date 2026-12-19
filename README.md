# Tremor

Chaos-as-Code (CaC) for Kubernetes: declare a hypothesis, inject a bounded fault, verify steady state, abort safely and keep the evidence.

> **Run Tremor only against clusters you own or are explicitly authorised to test.** It deletes real pods.

**Status: pre-alpha.** What works today: the experiment schema, a native pod-deletion engine using the official Kubernetes Python client, HTTP and Prometheus steady-state probes, automatic abort when a probe keeps failing, restore (waiting for the blast radius to return to its baseline), and a Markdown and JSON report with a verdict. An optional adapter that integrates with Gremlin is planned.

## Chaos-as-Code (CaC)

CaC means the experiment is a reviewable file in your repository, not a click-through in a console. Each experiment states its hypothesis, blast radius, abort conditions and restore expectations in YAML, so it can be reviewed in a pull request, run the same way locally and in CI, and leave a report that reads well in git. The name of the practice is CaC, in the same spirit as infrastructure as code.

## Quickstart (kind)

Needs Python 3.10+, [uv](https://docs.astral.sh/uv/), Docker, [kind](https://kind.sigs.k8s.io/) v0.33+ and kubectl, on a host with cgroup v2.

```sh
uv sync
make kind-up            # kind cluster "tremor", Kubernetes v1.37.0, NodePorts 30080/30081 on localhost
make experiment         # 3-replica app loses a pod; the hypothesis should hold
make abort-demo         # 1-replica app loses its pod; the probe fails, the run aborts and restores
```

Reports land in `tremor-reports/<experiment>/<timestamp>/report.md` and `report.json`. Tear down with `make kind-down`.

Other commands:

```sh
uv run tremor validate examples/kind/demo-pod-delete.tremor.yaml
uv run tremor run FILE --context kind-tremor --dry-run   # pick targets, change nothing
```

`tremor run` asks for confirmation and shows the namespace, selector and context first. `--yes` skips the prompt for CI.

## Experiment file

```yaml
apiVersion: tremor/v1alpha1
kind: Experiment
metadata:
  name: demo-survives-pod-loss
hypothesis: Deleting one demo pod leaves the Deployment back at three ready pods within 45 seconds.
steadyState:
  intervalSeconds: 2        # how often probes run during the fault
  probes:
    - name: demo-responds
      type: http            # or: prometheus (url, query, comparator, threshold)
      url: http://127.0.0.1:30080/
      expectStatus: 200
fault:
  type: pod-delete
  gracePeriodSeconds: 0
blastRadius:
  namespace: tremor-demo
  labelSelector: app=demo
  maxPods: 1
abortConditions:
  - probe: demo-responds
    consecutiveFailures: 3
duration: 30s
restore:
  timeoutSeconds: 90
```

## How a run works

1. Snapshot the blast radius and run every probe. If any fails, stop without injecting (`not-steady`).
2. Inject the fault.
3. Hold for `duration`, running probes every `intervalSeconds`. If a probe named in `abortConditions` fails `consecutiveFailures` times in a row, abort and halt the fault.
4. Restore: wait up to `restore.timeoutSeconds` for the ready pod count to return to the baseline.
5. Run every probe again and write the report.

The verdict is `held` only if the run completed, restore succeeded and the final probes passed. An abort, a failed final probe or a failed restore is `refuted`. Not steady, an engine error, an operator interrupt or a dry run is `inconclusive`. `tremor run` exits 0 when the verdict is `held`; with `--expect aborted` it exits 0 when the run aborted and restore succeeded, which suits a CI gate for abort paths.

Probe failures are data, not crashes: timeouts, refused connections, wrong status codes, empty or multi-series Prometheus results and NaN all count as a failed check with the reason recorded. Kubernetes API calls have a 10 second request timeout, and restore keeps polling through transient API errors.

Guard rails enforced by the schema: unknown fields are rejected, `kube-system`, `kube-public` and `kube-node-lease` cannot be targeted, a label selector is mandatory, `maxPods` is 1 to 10, duration is at most one hour, and abort conditions must name a declared probe.

## Design

- **Engine-neutral files.** The schema describes the fault, not the tool. Engines implement one small protocol (`snapshot`, `inject`, `halt`, `restore`) in `src/tremor/engines/base.py`, so the planned Gremlin adapter can run the same file.
- **Evidence first.** Every run, including failed and aborted ones, writes a report with the pods in the blast radius before and after, the targets chosen and any error.
- **Credentials stay outside the repo.** The Kubernetes engine uses your kubeconfig (or `KUBECONFIG`). Future adapters read credentials from environment variables only.

## Testing

```sh
make check                      # ruff, ruff format, mypy (strict), pytest
make kind-up && make e2e        # opt-in end-to-end tests against kind, including the abort path
```

Unit tests use a fake `CoreV1Api` and need no cluster. CI runs unit tests on Python 3.10 to 3.13 and the end-to-end test on kind with Kubernetes 1.35, 1.36 and 1.37.

## Limitations

- Pod deletion cannot be halted once issued. Restore waits for the owning controller to replace pods; Tremor does not recreate them, so a bare pod with no controller is never restored.
- Prometheus probes use instant queries that must return one series or a scalar.
- Probes run in sequence, so a slow probe delays the others in the same round.
- Single cluster, no UI, no custom fault agents.

## Licence

Not yet chosen. Until a licence is added, no rights to use, copy or modify this code are granted beyond those GitHub's terms provide.

## AI assistance

This project is written with substantial help from an AI coding assistant (Claude, by Anthropic). A human reviews and merges every change.
