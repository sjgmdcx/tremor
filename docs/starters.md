# Starter experiments

`tremor init` writes a first set of experiments for one workload. They are complete `Experiment` resources with comments, so a GitOps tool can deliver them and `tremor run` can run them. It contacts no cluster and never overwrites a file.

For cert-manager, Argo CD or NATS, look in [tremor-experiments](https://github.com/sjgmdcx/tremor-experiments) first: their experiments are already written.

```sh
tremor init web checkout --namespace shop --replicas 4 \
  --url http://checkout.shop.svc.cluster.local/healthz
```

That writes `loses-a-pod.yaml`, `loses-half-its-pods.yaml` and `restarts.yaml` to `experiments/shop/checkout/`, then prints the Helm values and the namespace label the in-cluster runner needs before it can run them.

## What each type gets

| Type | Workload | With Tremor's own engine | With `--engine chaos-mesh` |
| --- | --- | --- | --- |
| `web` | A Deployment that answers HTTP | `loses-a-pod`, `loses-half-its-pods`, `restarts` | `loses-a-pod`, `loses-half-its-pods`, `has-a-slow-pod`, `has-a-busy-cpu` |
| `worker` | A Deployment that takes work from a queue | `loses-a-pod`, `loses-half-its-pods`, `restarts` | `loses-a-pod`, `loses-half-its-pods`, `has-a-pod-cut-off`, `has-a-busy-cpu` |
| `stateful` | A StatefulSet | `loses-a-pod`, `restarts` | `loses-a-pod`, `has-a-pod-cut-off`, `has-a-busy-cpu` |

The engine is the in-cluster runner's default, `engines.default` in the [tool config](../README.md#tool-config), unless you pass `--engine`. A rollout restart does not run on Chaos Mesh and stress does not run on Tremor's own engine, so the sets differ. To use both sets, write the second to another `--dir` and set `engines.default: chaos-mesh`: faults Chaos Mesh does not have go to Tremor's own engine.

DaemonSets have no starters, because `workloadRef` does not cover them.

## Options

| Option | Meaning |
| --- | --- |
| `--namespace` | The workload's namespace. Required |
| `--replicas` | How many replicas it runs, at least 2. Required, because it sets how many must stay available and how many pods a run may hit |
| `--url` | An address that must keep answering 200. Required for `web`, optional for the others. It must resolve from where the run happens, so a Service name works in the cluster but not from a laptop |
| `--container` | The container to stress, if the pods have more than one |
| `--runner-namespace` | Where the runner is, and so where the Experiments go. Default `tremor-system` |
| `--dir` | Default `experiments`, the directory a [fork](fork-guide.md) owns |

An experiment that could not run is left out, and the output says why. Half of three pods is one, which `loses-a-pod` already covers, and a restart of more than 10 pods is over Tremor's limit.

## Before you commit them

The files are safe defaults, not a verdict on your service. Read each one and check:

- **The probes.** Without `--url`, they only see whether pods are up. That cannot tell you that a queue is backing up or that a replica is behind, so add a [Prometheus probe](../README.md#probes) for the work itself.
- **`toleratedFailures`.** Two failed HTTP checks are allowed, for the moment it takes endpoints to update. Lower it if your service promises better.
- **`restore.timeoutSeconds`.** 2 minutes for a Deployment and 5 for a StatefulSet. Raise it if a pod takes longer to start.
- **`gracePeriodSeconds`** on a StatefulSet. It is 30, the Kubernetes default. Match it to the pods' own `terminationGracePeriodSeconds`. Do not remove it with Chaos Mesh, which then uses 0 and force-deletes the pod.
- **An autoscaler.** `threshold` and `maxPods` follow `--replicas`. If the workload has grown, a restart or the loss of half the pods is refused rather than hitting more pods than you reviewed.

[PodDisruptionBudgets](../README.md#targeting) are respected, so a budget that allows one pod refuses `loses-half-its-pods`. `tremor run FILE --context CONTEXT --dry-run` shows that without changing anything.

## Delivering them with GitOps

Point Flux or Argo CD at the `experiments` directory. Both read its subdirectories, and Argo CD needs to be told to:

```yaml
apiVersion: kustomize.toolkit.fluxcd.io/v1
kind: Kustomization
metadata:
  name: tremor-experiments
  namespace: flux-system
spec:
  interval: 10m
  path: ./experiments
  prune: true
  sourceRef:
    kind: GitRepository
    name: YOUR-FORK
```

```yaml
apiVersion: argoproj.io/v1alpha1
kind: Application
metadata:
  name: tremor-experiments
  namespace: argocd
spec:
  project: default
  source:
    repoURL: https://github.com/YOUR-ORG/tremor.git
    targetRevision: main
    path: experiments
    directory:
      recurse: true
  destination:
    server: https://kubernetes.default.svc
    namespace: tremor-system
  syncPolicy:
    automated:
      prune: true
```

A delivered experiment waits as `AwaitingApproval`. To run it, commit a signed approval beside it:

```sh
tremor approve experiments/shop/checkout/loses-a-pod.yaml --by alice --as-resource \
  --sign-with ~/.ssh/id_ed25519 > experiments/shop/checkout/loses-a-pod.approval.yaml
```

An approval covers one run of that exact spec. To repeat it, add a [`schedule`](runner.md#schedules) before you approve. See [Approvals](approvals.md).

## Tested

CI runs the generated `web` and `stateful` files on kind with both engines, with only the fault window shortened. The Flux and Argo CD manifests above are not run in CI.
