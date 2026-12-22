# In-cluster runner

The runner is a Deployment that starts one Job for each approved experiment run.
Experiments and approvals are Kubernetes resources, so a GitOps tool can deliver them.

## Flow

1. An `Experiment` is applied to the `tremor-system` namespace.
2. A person approves its exact spec, by creating an `ExperimentApproval`. `tremor approve --as-resource` prints one. The approval stores the spec hash.
3. The runner checks the approval against the Experiment, the approvers list and the blast-radius Lease. It records the Job name on the approval, then creates the Job.
4. The Job runs `tremor run-resource`. It checks the approval again, takes the blast-radius Lease, injects the fault, restores and releases the Lease.
5. The Job hands its full report to the stores you configure (see [Reports](#reports)).
6. The Job writes its outcome to its termination message. The runner copies it to the approval status and the Experiment's `lastRun`.

Each approval runs once. A new run needs a new approval.

## Safety

- The runner never injects. Jobs run as `tremor-job` with only the permissions their fault needs.
- One run per blast radius, enforced by a Lease. Node faults share one cluster-wide key.
- The API server refuses a pod delete or eviction in a namespace not labelled for chaos, and any Job from the runner that is not a run Job. See the [chart README](../deploy/helm/tremor/README.md#guard-rails-the-cluster-enforces).
- While the [kill switch](../README.md#kill-switch) is on, running Jobs stop and restore, and approvals wait with the reason in their status. They start when it is turned off.
- `tremor recover` runs on start-up, so a fault left open by a killed pod is undone before new runs.
- Replicas elect a leader with a Lease. Only the leader starts Jobs.
- Job pods are checked statically against Pod Security `restricted` (non-root, no capabilities, RuntimeDefault seccomp, read-only root filesystem). CI also installs the chart on kind in a namespace enforcing `restricted` and runs experiments there.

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
- **Layout.** `<experiment>/<run>/report.json` and `report.md`, as `tremor run` writes locally. `tremor findings --report-dir DIR` reads a mounted volume or a synced copy of the bucket's prefix.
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

## Install

The API group comes from `owner` or `apiGroup` in the tool config; set it before installing, see [Choosing the API group](fork-guide.md#choosing-the-api-group). Use the Helm chart in `deploy/helm/tremor/`. Its README explains the values a fork sets, the RBAC each fault type gets and the network policy defaults:

    kubectl create namespace tremor-system
    kubectl label namespace tremor-system pod-security.kubernetes.io/enforce=restricted
    helm upgrade --install tremor deploy/helm/tremor --namespace tremor-system \
      -f config/helm-values.yaml --set-file config.toolConfig=config/tremor.yaml

For plain manifests, run `helm template` with the same arguments. The CRDs alone are in `deploy/crds/`.

## Status fields

Experiment: `phase` (AwaitingApproval, Running, Waiting, Completed, Failed, Invalid), `lastRun`, `observedSpecHash`.
ExperimentApproval: `phase` (Pending, Stale, Waiting, Starting, Running, Completed, Failed, Refused), `job`, `verdict`, `runId`, `reports`.

## Limits

- Control-plane faults and node faults run only where the tool config allows them. The runner does not change that.
- The cluster is reached through the service account. Whether node faults on managed node groups are allowed is still an open decision.
- CI hands a report to a volume on kind. The bucket path is tested against a fake, with Amazon's published signing example, and has not been run against Amazon S3.
- CI runs the real image in kind for pod-delete only. Chaos Mesh and node faults from the runner are covered by the chart's rendering tests, not by a kind run.
