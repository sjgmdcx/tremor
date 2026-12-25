# Run requests

A chaos platform, a pipeline or any other tool can ask the [runner](runner.md) to start an Experiment that people have already approved for it. The tool gets the verdict back. It cannot approve a run, change the experiment or exceed the limits that the approvers signed.

## How it works

1. Approvers sign an `ExperimentApproval` with `onDemand`: how many runs, and until when. It starts nothing by itself. It waits in the phase `Ready`.
2. The tool creates an `ExperimentRunRequest` that names the Experiment, with `tremor request` or through the Kubernetes API.
3. The runner starts a Job at once or refuses the request for good. It never queues one, because whoever asked may have moved on by the time it could start.
4. The Job makes every check of a normal run again, waits for a sign of life from the tool, injects, watches and restores.
5. The request's status carries the verdict. `passed` is true only if the hypothesis held.

If the tool cancels, deletes the request or goes silent, the run stops, restores and ends as `aborted` and inconclusive.

## Approve runs on demand

```sh
tremor approve experiment.yaml --as-resource --by alice --namespace tremor-system \
  --sign-with ~/.ssh/id_ed25519 --on-demand-runs 10 --until 2027-03-31 > approval.yaml
kubectl apply -f approval.yaml
```

- `--on-demand-runs` is 1 to 1000. `--until` is a date, which includes the whole day in UTC, or a time with an offset such as `2027-03-31T18:00:00+01:00`.
- Both are part of what is signed. `approvals.validHours` does not apply, as `until` takes its place. With `fourEyes`, the second person [countersigns](approvals.md#two-people) as usual.
- The approval is for one exact spec. If the Experiment changes, it becomes `Stale` and requests are refused.
- An Experiment with a `schedule` cannot be approved for runs on demand. Make a second Experiment without one.
- To stop further runs early, delete the approval, or take a signer off `approvals.approvers`. To stop everything now, use the [kill switch](../README.md#kill-switch).

A run counts from the moment the runner starts its Job, even if the Job then refuses. A request that the runner refuses does not count. The approval becomes `Completed` when its runs are used up or its date has passed. It becomes `Failed`, and allows no more runs, if a Job ends without a result or a restore fails. Check the target, then approve again.

The [console](console.md) does not create or countersign these approvals.

## Let a tool ask

Name the tool's account in the chart's values, `config/helm-values.yaml`:

```yaml
runRequests:
  requesters:
    - kind: ServiceAccount        # or User, or Group, without a namespace
      name: chaos-step
      namespace: chaos-mesh
```

It gets the Role `tremor-requester` in the release namespace: create, get, list, watch and patch run requests, and nothing else.

**This account can ask for every Experiment there that has an approval for runs on demand.** Kubernetes permissions cannot tell one Experiment from another, so the approval is the limit. If two tools must be kept apart, use a release for each.

## `tremor request`

```sh
tremor request checkout-survives-pod-loss --namespace tremor-system --requested-by "release 42"
```

It creates the request, keeps in touch while the run lasts, and prints the outcome. The runner image has it, so it can be the container of another tool's step: see [Steps for Harness, Chaos Mesh and LitmusChaos](platform-steps.md). It uses the pod's service account, or your kubeconfig with `--context`. `--json` prints the outcome as JSON.

| Exit code | Meaning |
| --- | --- |
| 0 | The hypothesis held |
| 1 | It did not, or the outcome is not known. A run may have injected its fault |
| 2 | Nothing was started: refused, not permitted, or no runner answered within 3 minutes |

Ctrl-C or SIGTERM cancels the request and waits up to 20 seconds for the run to end. Give the step a termination grace period of 30 seconds or more. If the step is killed outright, the run notices the silence and stops by itself.

`--platform chaos-mesh` and `--platform litmus` add what those two need besides an exit code. With `litmus` the exit code is 0 once the verdict is in the `ChaosResult`.

## The resource

For a tool that uses the Kubernetes API itself. The API group is [your own](fork-guide.md#choosing-the-api-group).

```yaml
apiVersion: tremor.your-org.github.io/v1alpha1
kind: ExperimentRunRequest
metadata:
  generateName: checkout-
  namespace: tremor-system
spec:
  experiment: checkout-survives-pod-loss
  requestedBy: release 42                  # optional
  heartbeatSeconds: 60                     # the default; 15 to 300
```

| Field | Use |
| --- | --- |
| `experiment` | The Experiment to run |
| `requestedBy` | A label for people to read in the report and the status. Nobody checks it |
| `heartbeatSeconds` | How long the run goes on without a new heartbeat |
| `heartbeatAt` | Patch it to the current time every few seconds, at least three times in each `heartbeatSeconds` |
| `cancel` | Set it to `true` to stop the run |

Only `heartbeatAt` and `cancel` can change, and a cancelled request stays cancelled.

- **Send heartbeats from the start.** The Job injects only after it has seen `heartbeatAt` change once while it was looking. If that does not happen within `heartbeatSeconds`, it ends without a fault.
- **Only the change counts, not the time in it.** The two clocks do not have to agree.
- **Keep sending until `status.finishedAt` is set.** Then read `status.passed`.
- **If the runner has not answered, cancel.** A request that is 2 minutes old before the runner first sees it is refused, so a runner that comes back later does not surprise anyone.

### Status

| Field | Meaning |
| --- | --- |
| `phase` | `Starting`, `Running`, `Completed`, `Failed` or `Refused` |
| `passed` | Set once the request is finished. True only for the verdict `held` |
| `verdict`, `runStatus`, `runId`, `restoreOk` | As in the [run record](../README.md#run-record) |
| `message` | What happened, or why the request was refused |
| `approval`, `job`, `reports` | The approval used, the Job, and where the full report went |
| `startedAt`, `finishedAt` | When the Job was started and when the request was finished |

`Completed` means that the run finished, not that it passed. A request can be `Refused` because no approval allows it, its runs are used up, the [kill switch](../README.md#kill-switch) is on, a [change window](../README.md#change-windows) is closed or another run holds the blast radius. Ask again later with a new request.

The runner deletes a finished request after `runner.jobTtlSeconds`, a day by default. The approval's `runs` keeps the last 10, each with its request.

## Limits

- **`requestedBy` is only a claim.** The API server's audit log has the account that created the request.
- **One requester can cancel another's run**, or keep it alive, because the Role covers every request in the namespace.
- **Deleting and creating an approval again resets its count.** The count is in the status, not in the signature. Give few people the right to delete approvals. See [Approvals](approvals.md#limits).
- **The Job notices silence, not the cause.** If it cannot read the request for `heartbeatSeconds`, because the API server is away, it stops as well.
- **Stopping takes a moment.** The Job reads the request every 5 seconds during the fault, then restores. If the Job itself dies, `tremor recover` undoes its fault, as for any run.
- **Few chaos platforms have been tried with it.** CI runs it as a step of Chaos Mesh and of LitmusChaos on kind, and kills one step without warning. The [Steadybit extension](steadybit.md) is tested with Steadybit's own test kit, not with its agent. See [what has been tested](platform-steps.md#what-has-been-tested).
