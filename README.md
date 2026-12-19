# Tremor

Chaos experiments as code for Kubernetes: declare a hypothesis, inject a bounded fault, verify steady state, abort safely and keep the evidence.

> **Run Tremor only against clusters you own or are explicitly authorised to test.** It deletes real pods.

**Status: pre-alpha (Week 1 of 4).** What works today is the experiment schema, a native pod-deletion engine using the official Kubernetes Python client, a runner that holds the fault for its duration and halts on interrupt, and a Markdown and JSON report. Steady-state probes are declared and validated but **not yet evaluated**; reports list them as `not-evaluated`. Probe evaluation and probe-driven abort arrive in Week 2, and an optional adapter that integrates with Gremlin in Week 3.

## Quickstart (kind)

Needs Python 3.10+, [uv](https://docs.astral.sh/uv/), Docker, [kind](https://kind.sigs.k8s.io/) v0.33+ and kubectl, on a host with cgroup v2.

```sh
uv sync
make kind-up            # kind cluster "tremor", Kubernetes v1.37.0 by default
make experiment         # deploys the demo app, then runs the first experiment
```

The report lands in `tremor-reports/demo-survives-pod-loss/<timestamp>/report.md` and `report.json`. Tear down with `make kind-down`.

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
  probes:
    - name: demo-responds
      type: http            # or: prometheus (url, query, comparator, threshold)
      url: http://127.0.0.1:8080/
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
duration: 45s
```

Guard rails enforced by the schema: unknown fields are rejected, `kube-system`, `kube-public` and `kube-node-lease` cannot be targeted, a label selector is mandatory, `maxPods` is 1 to 10, duration is at most one hour, and abort conditions must name a declared probe.

## Design

- **Engine-neutral files.** The schema describes the fault, not the tool. Engines implement one small protocol (`snapshot`, `inject`, `halt`) in `src/tremor/engines/base.py`, so the planned Gremlin adapter can run the same file.
- **Evidence first.** Every run, including failed and aborted ones, writes a report with the pods in the blast radius before and after, the targets chosen and any error.
- **Credentials stay outside the repo.** The Kubernetes engine uses your kubeconfig (or `KUBECONFIG`). Future adapters read credentials from environment variables only.

## Testing

```sh
make check                      # ruff, ruff format, mypy (strict), pytest
make kind-up && make e2e        # opt-in end-to-end test against kind
```

Unit tests use a fake `CoreV1Api` and need no cluster. CI runs unit tests on Python 3.10 to 3.13 and the end-to-end test on kind with Kubernetes 1.35, 1.36 and 1.37.

## Limitations

- Probes are not evaluated yet, so a run cannot yet prove or disprove its hypothesis. It records what was done and what the blast radius looked like.
- Pod deletion cannot be halted once issued. Recovery is left to the owning controller.
- Single cluster, no UI, no custom fault agents.

## Licence

Not yet chosen. Until a licence is added, no rights to use, copy or modify this code are granted beyond those GitHub's terms provide.

## AI assistance

This project is written with substantial help from an AI coding assistant (Claude, by Anthropic). A human reviews and merges every change.
