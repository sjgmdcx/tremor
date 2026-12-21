# In-cluster runner

The runner is a Deployment that starts one Job for each approved experiment run.
Experiments and approvals are Kubernetes resources, so a GitOps tool can deliver them.

## Flow

1. An `Experiment` is applied to the `tremor-system` namespace.
2. A person approves its exact spec, by creating an `ExperimentApproval`. `tremor approve --as-resource` prints one. The approval stores the spec hash.
3. The runner checks the approval against the Experiment, the approvers list and the blast-radius Lease. It records the Job name on the approval, then creates the Job.
4. The Job runs `tremor run-resource`. It checks the approval again, takes the blast-radius Lease, injects the fault, restores and releases the Lease.
5. The Job writes its outcome to its termination message. The runner copies it to the approval status and the Experiment's `lastRun`.

Each approval runs once. A new run needs a new approval.

## Safety

- The runner never injects. Jobs run as `tremor-job` with only the permissions their fault needs.
- One run per blast radius, enforced by a Lease. Node faults share one cluster-wide key.
- The API server refuses a pod delete or eviction in a namespace not labelled for chaos, and any Job from the runner that is not a run Job. See the [chart README](../deploy/helm/tremor/README.md#guard-rails-the-cluster-enforces).
- While the [kill switch](../README.md#kill-switch) is on, running Jobs stop and restore, and approvals wait with the reason in their status. They start when it is turned off.
- `tremor recover` runs on start-up, so a fault left open by a killed pod is undone before new runs.
- Replicas elect a leader with a Lease. Only the leader starts Jobs.
- Job pods are checked statically against Pod Security `restricted` (non-root, no capabilities, RuntimeDefault seccomp, read-only root filesystem). CI also installs the chart on kind in a namespace enforcing `restricted` and runs experiments there.

## Install

The API group comes from `owner` or `apiGroup` in the tool config; set it before installing, see [Choosing the API group](fork-guide.md#choosing-the-api-group). Use the Helm chart in `deploy/helm/tremor/`. Its README explains the values a fork sets, the RBAC each fault type gets and the network policy defaults:

    kubectl create namespace tremor-system
    kubectl label namespace tremor-system pod-security.kubernetes.io/enforce=restricted
    helm upgrade --install tremor deploy/helm/tremor --namespace tremor-system \
      -f config/helm-values.yaml --set-file config.toolConfig=config/tremor.yaml

For plain manifests, run `helm template` with the same arguments. The CRDs alone are in `deploy/crds/`.

## Status fields

Experiment: `phase` (AwaitingApproval, Running, Waiting, Completed, Failed, Invalid), `lastRun`, `observedSpecHash`.
ExperimentApproval: `phase` (Pending, Stale, Waiting, Starting, Running, Completed, Failed, Refused), `job`, `verdict`, `runId`.

## Limits

- Control-plane faults and node faults run only where the tool config allows them. The runner does not change that.
- The cluster is reached through the service account. Whether node faults on managed node groups are allowed is still an open decision.
- CI runs the real image in kind for pod-delete only. Chaos Mesh and node faults from the runner are covered by the chart's rendering tests, not by a kind run.
