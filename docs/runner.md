# In-cluster runner

The runner is a Deployment that starts one Job for each approved experiment run.
Experiments and approvals are Kubernetes resources, so a GitOps tool can deliver them.

It is written in Python. There is a second one in Go that does the same and needs less memory: see [The Go runner](go-runner.md).

## Flow

1. An `Experiment` is applied to the `tremor-system` namespace.
2. A person on the approvers list approves its exact spec by creating a signed `ExperimentApproval`, with `tremor approve --as-resource --sign-with KEY` or in the [console](console.md#approving). The approval stores the spec hash. See [Approvals](approvals.md).
3. The runner checks the approval and its signatures against the Experiment, the approvers list and the blast-radius Lease. It records the Job name on the approval, then creates the Job.
4. The Job runs `tremor run-resource`. It checks the approval and its signatures again, takes the blast-radius Lease, injects the fault, restores and releases the Lease.
5. The Job hands its full report to the stores you configure (see [Reports](#reports)).
6. The Job writes its outcome to its termination message. The runner copies it to the approval status and the Experiment's `lastRun`.

Each approval runs once, and a new run needs a new approval, unless the experiment has a [schedule](#schedules) or the approval is for [runs on demand](#runs-on-demand).

## Schedules

A `schedule` in the Experiment's spec runs it again and again:

```yaml
spec:
  schedule:
    cron: "0 10 * * tue"            # minute, hour, day of month, month, day of week
    timeZone: Europe/Dublin         # an IANA name; the default is UTC
    until: "2027-03-31"             # optional last day, included; keep the quotes
    startingDeadlineSeconds: 300    # the default; 60 to 86400
```

The schedule is part of the spec, so its hash is too. **One approval covers every run on the schedule.** `tremor plan` shows the next three times, and `tremor approve --as-resource` says what it commits to. Without `until`, the approval has no end date.

At each time the runner starts one Job, as it does for a single run, and every check happens again. The approval then goes back to `Scheduled`. Its `runs` lists the last 10 with their verdicts, and the Experiment's `lastRun` shows the latest.

A time that does not run is recorded in `runs`, and as the Experiment's `lastRefusal`:

- `Refused`: it was outside the [change windows](../README.md#change-windows). It is not moved to the next opening. While the next time is known to fall outside them, the status says so.
- `Missed`: it could not start within `startingDeadlineSeconds`, because the kill switch was on, the blast radius was busy, an earlier run was still going or the runner was down. If several times passed, only the newest is listed.

The schedule stops when:

- the approval is deleted (see [its limits](approvals.md#limits)), or someone who signed it is taken off `approvals.approvers`
- the Experiment's spec changes, which makes the approval `Stale`
- the last day in `until` has passed
- a Job ends without a result or its restore fails. The approval becomes `Failed`, so the next run does not start on top of possible damage. Approve again once the target is healthy.

A refuted run does not stop it. A second approval of the same spec waits, and takes over if the first is deleted. Times that the clocks skip in spring do not run, and ones that happen twice in autumn run once. `tremor run` ignores the schedule and runs once.

### Random times

`random` takes the place of `cron` when nobody should know the time beforehand:

```yaml
spec:
  blastRadius:
    namespace: shop
    workloadRef: {kind: Deployment, name: checkout}
    optInLabel: example.com/chaos=allowed   # required with random
    maxPods: 1
  schedule:
    timeZone: Europe/Dublin
    random:
      days: [mon, tue, wed, thu, fri]       # the default
      start: "10:00"
      end: "16:00"                          # every run starts before this
      oneDayIn: 3                           # one listed day in 3, on average; default 1, every one
      runsPerDay: 1                         # the default; up to 24
```

- **At most `runsPerDay` × `maxPods` pods are hit in a day.** With several runs, the window is cut into equal parts and each part gets one. A part must be long enough for the `duration` and `restore.timeoutSeconds` of its run.
- **Pods have to opt in.** The owner of a workload puts `optInLabel` in its pod template, and takes it out to opt out, without touching the experiment. A run that finds no pod with the label is recorded as `failed` and inconclusive, changes nothing and does not stop the schedule.
- **Every run is a normal run.** It checks the steady state first, respects PodDisruptionBudgets and the kill switch, and leaves a report. `injection.details.kills` lists each pod deleted, with its UID, owner, node and time.
- **The times are drawn from the date and the Experiment's UID.** They stay the same when the runner restarts or the experiment is approved again, and differ between experiments. `nextRunAt` in the status shows the next one, so whoever can read the Experiment can know it.
- **Change windows still apply.** A random time outside them is `Refused`, not moved, so keep `start` and `end` inside them. A run started just before `end` finishes after it.

`random` works with every fault that picks pods, not only `pod-delete`. Coming from kube-monkey, see [Moving from kube-monkey](kube-monkey.md).

## Runs on demand

An approval can allow a number of runs until a date, and start none itself. A chaos platform, a pipeline or a person then asks for each run with an `ExperimentRunRequest`, and gets its verdict back. The request cannot approve or change anything, and the run stops and restores if whoever asked cancels or goes silent. See [Run requests](run-requests.md).

## Watch-only runs

An Experiment with an `external` fault injects nothing. Another tool does, and Tremor runs the probes and judges:

```yaml
spec:
  fault:
    type: external
    tool: Gremlin
    description: Blackhole attack from the demo pods to the cache on port 6379 for 5 minutes
```

`tool` and `description` are required. They tell the approver and the report what is planned. Tremor cannot check them.

- **Approval.** A watch needs the same signed approval as any run, because its verdict tells another tool to carry on. The approval covers the exact spec, so it can never start a fault: changing `fault` makes it `Stale`.
- **What else still applies.** Change windows, the kill switch, schedules, reports and sinks. The watch also holds its namespace's blast-radius Lease, so none of Tremor's own faults start there meanwhile.
- **What does not.** No engine is used, no fault ledger entry is written, and the namespace needs no chaos label or fault permissions. `restore` is refused, because Tremor could not do it. `blastRadius` records what the other tool aims at and is not enforced, so `percent`, `excludeLabels` and `podDisruptionBudgets: ignore` are refused.
- **Verdict.** A probe that fails more than its `toleratedFailures` or a tripped abort condition refutes the hypothesis at once. Tremor watches to the end of `duration` all the same, so the report shows whether the service came back. `held` does not prove that the other tool injected anything.

Outside the cluster, `tremor observe` watches the same file. `tremor run` refuses it. For the other tool's side, see [Gremlin Health Checks](gremlin.md), [Azure Chaos Studio](azure-chaos-studio.md), [Krkn-AI](krkn-ai.md) and the [verdict endpoint](verdict-endpoint.md#polling-from-each-platform).

## Safety

- The runner never injects. Jobs run as `tremor-job` with only the permissions their fault needs.
- No run starts on an approval that nobody on the approvers list signed. One waiting for its second signature is `Pending`.
- No run starts outside the [change windows](../README.md#change-windows) in the tool config. An approval picked up outside one is `Refused` and spent, so it does not start hours later when nobody is watching. Approve again inside a window.
- A run that was asked for starts only within the number and date that the approvers signed. It is refused, not kept waiting, when it cannot start at once.
- One run per blast radius, enforced by a Lease. Node faults share one cluster-wide key.
- The API server refuses a pod delete or eviction in a namespace not labelled for chaos, and any Job from the runner that is not a run Job. See the [chart README](../deploy/helm/tremor/README.md#guard-rails-the-cluster-enforces).
- While the [kill switch](../README.md#kill-switch) is on, running Jobs stop and restore, and approvals wait with the reason in their status. They start when it is turned off.
- `tremor recover` runs on start-up, so a fault left open by a killed pod is undone before new runs.
- Replicas elect a leader with a Lease. Only the leader starts Jobs.
- If the API server cannot be reached, the runner logs the error, keeps running and tries again at the next poll. It looks for faults that a dead run left behind before it starts another run.
- Job pods are checked statically against Pod Security `restricted` (non-root, no capabilities, RuntimeDefault seccomp, read-only root filesystem). CI also installs the chart on kind in a namespace enforcing `restricted` and runs experiments there.

## Sinks

Each run Job sends its result to the `sinks` in the tool config, as `tremor run` does. See [Webhook sink](../README.md#webhook-sink) and [Platform sinks](../README.md#platform-sinks) for what is sent.

- **Credentials** come from the Secret named in `runner.credentialsSecret`. If a configured sink's variable is missing from it, the run is `Refused` with the variable's name, and nothing is injected. The approval is spent, so approve again once the Secret is fixed.
- **Network.** The chart's network policy blocks sinks until you add their hosts to `networkPolicy.job.extraEgress`.
- **Failed sends** do not change the verdict. They are printed in the Job's log and recorded in `report.json` under `sink` and `platformSinks`.

## Reports

A Job writes `report.json` and `report.md` to its pod's own disk, which goes with the pod. [Sinks](../README.md#webhook-sink) send only a sanitised event. Set `reports` in the tool config to keep the whole report in a volume, a bucket or both:

```yaml
reports:
  volume:
    claim: tremor-reports
    retentionDays: 90          # unset keeps every report
  bucket:
    name: acme-chaos
    region: eu-west-1
    prefix: tremor-reports     # the default; give each cluster its own in a shared bucket
```

- **Checked before the fault.** The Job writes and removes a small file on the volume, and overwrites `<prefix>/.tremor-write-check` in the bucket. If either fails, the run is `Refused` and nothing is injected. The approval is spent, so approve again once the store works.
- **Layout.** `<experiment>/<run>/report.json` and `report.md`, as `tremor run` writes locally. `tremor findings --report-dir DIR` reads a mounted volume or a synced copy of the bucket's prefix. The [console](console.md) reads either store.
- **Status.** `reports` on the approval and on the Experiment's `lastRun` lists each store with `delivered` and a `location` or an `error`. A hand-off that fails after the run does not change the verdict.
- **Not redacted.** The report can hold probe URLs, error text and the context name. Keep the volume and the bucket private.
- **Without `reports`**, a report is lost when its pod goes, at most `runner.jobTtlSeconds` after the run.

A Job killed outright (a lost node, an out-of-memory kill) stores no report. Its fault ledger entry still lets `tremor recover` undo the fault.

### Volume

Create the claim in the runner's namespace, sized for your retention. The chart does not create it, because a claim that waits for its first Job would hold up `helm --wait`, Flux and Argo CD.

```yaml
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: tremor-reports
  namespace: tremor-system
spec:
  accessModes: [ReadWriteMany]
  resources:
    requests:
      storage: 5Gi
```

Use `ReadWriteMany` where your storage offers it. With `ReadWriteOnce`, two Jobs on different nodes cannot run at once: the second waits for the volume, and its deadline keeps running. If the claim does not exist, the Job's pod stays `Pending` until its deadline and nothing is injected.

With `retentionDays` set, each Job removes older runs before it starts. Nothing is removed while no experiments run. Only directories named as Tremor names a run, holding only its two files, are touched.

### Bucket

The store must accept S3 requests signed with Signature Version 4, over HTTPS with a publicly trusted certificate: Amazon S3, or MinIO, Ceph, Cloudflare R2 and Google Cloud Storage (with HMAC keys) by setting `endpoint`. Azure Blob Storage has no S3 endpoint, so use a volume there.

The Job's identity needs `s3:PutObject` on `<bucket>/<prefix>/*` and nothing else. It gets credentials from, in order:

1. `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` in the Secret named by the chart's `credentials.existingSecret`.
2. IAM roles for service accounts on EKS, with the role in `serviceAccounts.job.annotations`.
3. EKS Pod Identity, associated with the `tremor-job` service account. Its agent listens on `169.254.170.23` port 80, which needs a rule in `networkPolicy.job.extraEgress`.

The node's own instance role is never used.

The bucket's lifecycle rule sets how long reports are kept, so a Job never needs permission to list or delete them. For 90 days on Amazon S3, add this to the bucket's lifecycle rules:

```json
{"ID": "tremor-reports", "Status": "Enabled", "Filter": {"Prefix": "tremor-reports/"}, "Expiration": {"Days": 90}}
```

## Telemetry

Set `telemetry` in the tool config to serve Prometheus metrics from the runner and to send each run's trace to a collector. Events on targets are on by default. See [Telemetry](telemetry.md).

## Verdict endpoint

Set `verdictEndpoint` in the tool config to let Gremlin, Steadybit, Harness, LitmusChaos or Chaos Mesh poll the verdict of a run while it happens. See [Verdict endpoint](verdict-endpoint.md).

## Install

The API group comes from `owner` or `apiGroup` in the tool config; set it before installing, see [Choosing the API group](fork-guide.md#choosing-the-api-group). Use the Helm chart in `deploy/helm/tremor/`. Its README explains the values a fork sets, the RBAC each fault type gets and the network policy defaults:

    kubectl create namespace tremor-system
    kubectl label namespace tremor-system pod-security.kubernetes.io/enforce=restricted
    helm upgrade --install tremor deploy/helm/tremor --namespace tremor-system \
      -f config/helm-values.yaml --set-file config.toolConfig=config/tremor.yaml

For plain manifests, run `helm template` with the same arguments. The CRDs alone are in `deploy/crds/`.

## Status fields

Experiment: `phase` (AwaitingApproval, Ready, Scheduled, Running, Waiting, Completed, Failed, Invalid), `lastRun`, `lastRefusal`, `nextRunAt`, `observedSpecHash`.
ExperimentApproval: `phase` (Pending, Stale, Ready, Scheduled, Waiting, Starting, Running, Completed, Failed, Refused), `job`, `verdict`, `runId`, `reports`, `refusal`. With a schedule, also `scheduledAt`, `schedule.nextRunAt`, `schedule.lastScheduledAt` and `runs`. With `onDemand`, also `onDemand.runsUsed`, `request` and `runs`.
ExperimentRunRequest: see [Run requests](run-requests.md#status).

## Limits

- Control-plane faults and node faults run only where the tool config allows them. The runner does not change that.
- The cluster is reached through the service account. Whether node faults on managed node groups are allowed is still an open decision.
- Schedules and change windows are tested against a fake API server with a moved clock. On kind, CI waits for one random time and checks the run. No CI job waits for a `cron` time.
- CI hands a report to a volume on kind. The bucket path is tested against a fake, with Amazon's published signing example, and has not been run against Amazon S3.
- CI runs the real image in kind for pod-delete, scale-down, rollout-restart, tcp-latency and watch-only runs. The other faults from the runner, such as those through Chaos Mesh and on nodes, are covered by the chart's rendering tests, not by a kind run.
