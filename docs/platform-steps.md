# Steps for Harness, Chaos Mesh and LitmusChaos

A chaos platform can run a Tremor experiment as one of its own steps. The step asks for a [run](run-requests.md) that people have already approved, waits, and passes only if the hypothesis held. Stopping the step stops the run and restores the target.

The step is the [runner image](../README.md#runner-image), so there is no second image to build, scan or mirror. It has no shell. The fault is injected by Tremor's own Job in Tremor's namespace, so the platform's pod needs no right to touch a workload.

## What has been tested

| Platform | Tested | Not tested |
| --- | --- | --- |
| Chaos Mesh 2.8.10 | On kind in CI, with the files in [examples/steps/chaos-mesh](../examples/steps/chaos-mesh): held, refuted, and stopped by an abort, a deadline and a delete | Starting it from the Chaos Mesh dashboard, or from a Schedule |
| LitmusChaos 3.31 | On kind in CI, with the files in [examples/steps/litmus](../examples/steps/litmus): held, refuted, refused, and stopped | ChaosCenter, which starts the same `ChaosEngine` from a workflow of its own |
| Harness | Only the command, in a plain pod on kind, and the probe's URL | **Harness itself.** The set-up below follows its documentation as of December 2026 |

CI runs all of these with the Python runner and with the [Go runner](go-runner.md).

## Before you start

1. Approve the Experiment for [runs on demand](run-requests.md#approve-runs-on-demand). Each step uses up one run.
2. Add the account that the step runs as to `runRequests.requesters` in the chart's values. It may then ask for every Experiment that has such an approval, and do nothing else in Tremor's namespace.
3. If you changed the [owner or the API group](fork-guide.md#setting-the-owner), set `TREMOR_OWNER` or `TREMOR_API_GROUP` on the step, as the examples do.

## Chaos Mesh

A `Task` in a Workflow. Change the names in [workflow.yaml](../examples/steps/chaos-mesh/workflow.yaml), then:

```sh
kubectl apply -f examples/steps/chaos-mesh/account.yaml
kubectl apply -f examples/steps/chaos-mesh/workflow.yaml
```

```yaml
runRequests:
  requesters:
    - {kind: ServiceAccount, name: tremor-step, namespace: chaos-steps}
```

- **A failed Task does not fail the Workflow.** Chaos Mesh goes on with the next step of a `Serial` whatever the exit code. Put what depends on the verdict in the Task's `conditionalBranches`, with `exitCode == 0`.
- **Keep `--platform=chaos-mesh`.** When a Workflow is aborted or a Task's deadline passes, Chaos Mesh leaves the Task's pod running. With this option the step reads its own `WorkflowNode` every few seconds and stops the run. It needs `WORKFLOW_NODE` and the right to get `workflownodes`, both in the example, and asks for nothing if either is missing.
- **Set `deadline` longer than the run**, with its checks beforehand and its restore. A deadline that passes stops the run.

## LitmusChaos

A `ChaosExperiment` that you install once, and a `ChaosEngine` for each run. Change the names in [experiment.yaml](../examples/steps/litmus/experiment.yaml) and [engine.yaml](../examples/steps/litmus/engine.yaml), then:

```sh
kubectl apply -f examples/steps/litmus/account.yaml -f examples/steps/litmus/experiment.yaml
kubectl apply -f examples/steps/litmus/engine.yaml
```

```yaml
runRequests:
  requesters:
    - {kind: ServiceAccount, name: tremor-step, namespace: litmus}
```

Litmus ignores exit codes and reads a `ChaosResult` that the step has to write. `--platform=litmus` does that:

| Tremor | `ChaosResult` verdict |
| --- | --- |
| Held | `Pass` |
| Refuted | `Fail` |
| Inconclusive, refused, or not known | `Error`, with the reason in `errorOutput` |
| Stopped by Litmus | `Stopped` |

- **An old `Pass` cannot be mistaken for a new one.** A `ChaosResult` outlives its run, so the step sets it to `Awaited` before it asks for anything, and does not ask if it cannot.
- **The exit code is 0 once the result is written**, whatever the verdict. Litmus runs the step in a Job, and a Job starts a failed pod again. A pod that was started again asks for no second run.
- **Keep `terminationGracePeriodSeconds: 30`** in the `ChaosEngine`. It is the time the step has to stop the run and write `Stopped`. If it is cut short, the run still notices the silence and stops.
- **Litmus's own probes do not run in this step.** They are part of the images Litmus ships. Put the checks in the Tremor Experiment.

## Harness

**Not tried on Harness.** Its [BYOC fault](https://developer.harness.io/resilience-testing/chaos-testing/chaos-faults/custom-faults/byoc-injector) runs a command in an image of your choice. Set:

| Tunable | Value |
| --- | --- |
| `BYOC_HELPER_IMAGE` | `ghcr.io/your-owner/tremor-runner:main` |
| `COMMAND` | `/usr/bin/python3.13` |
| `ARGS` | `-m,tremor,request,checkout-survives-pod-loss,--namespace,tremor-system,--requested-by,harness` |
| `TREMOR_OWNER` | `your-owner` |

`ARGS` is split at commas, so no value may contain one. The documentation says that the pod runs with the chaos runner's permissions, in its namespace. Name that service account in `runRequests.requesters`, and check on the pod itself that it is the one used.

**Add a probe, because Harness does not document that a failed command fails the fault.** It leaves pass or fail to probes. Switch on the [verdict endpoint](verdict-endpoint.md#switch-it-on) and add an HTTP probe that runs once, at the end of the test:

```text
http://tremor-verdict.tremor-system.svc/verdict/checkout-survives-pod-loss?require=held&maxAge=120
```

with the bearer token and the criterion: response code `== 200`.

- **`maxAge=120` is what ties the probe to this step.** The endpoint answers for the latest run of the Experiment, whoever asked for it. Without it, a step that was refused could pass on the strength of a run from up to an hour ago. Set no ramp time after the fault, and do not start the same Experiment from two places within two minutes.
- **Stopping the experiment stops the helper pod**, says the documentation, and the pod then cancels the run. If Harness kills it without warning, the run notices the silence within a minute.

## Any other platform

`tremor request` needs nothing from a platform that reads exit codes and stops its pods: 0 is a pass, and [anything else is not](run-requests.md#tremor-request). Give the pod a termination grace period of 30 seconds.

## Limits

- **A killed step does not stop the run at once.** The run waits `--heartbeat-seconds`, 60 by default, before it takes silence for an answer. 15 is the least.
- **The platform's own report shows no fault details.** Only the verdict crosses over. The evidence is in Tremor's report, which names the request.
- **Chaos Mesh and LitmusChaos behaviour was read from their source** at the versions above. A later version may stop its pods or read its results differently.
