# Faults through LitmusChaos

`--engine litmus` injects network faults, pod stress and container kills through [LitmusChaos](https://litmuschaos.io/), for clusters where Chaos Mesh is not wanted. The experiment files are the same for both.

Tremor uses only Litmus's operator and its `ChaosExperiment` definitions. It needs no ChaosCenter, workflow or Litmus probe. For each fault it creates a `ChaosEngine` that names the pods it chose, waits until Litmus reports every one of them hit, and deletes it afterwards.

To have Litmus start Tremor instead, see [Steps](platform-steps.md#litmuschaos).

## Faults

| Fault | Litmus experiment | Differences from Chaos Mesh |
| --- | --- | --- |
| `network-latency` | `pod-network-latency` | IPv4 only, at the other end too |
| `network-loss` | `pod-network-loss` | As above |
| `network-bandwidth` | `pod-network-rate-limit` | As above, and Litmus's Helm chart leaves the definition out, so [install it](#install) yourself |
| `pod-stress` | `pod-cpu-hog`, `pod-memory-hog` | Memory is counted in whole MiB |
| `container-kill` | `container-kill` | None |
| `network-partition` | Refused | Litmus can drop only what a pod sends. Use `network-loss` with `percent: 100`, which cuts connections as well, since nothing can answer |

`pod-delete` stays with Tremor's own engine, which needs nothing installed.

## Install

Litmus and Tremor's `ChaosEngine` objects share one namespace, `litmus` by default. On a laptop with kind:

```sh
make kind-up litmus-up
uv run tremor run examples/kind/network/latency.tremor.yaml --engine litmus --context kind-tremor
```

`make litmus-up` runs these two installs and applies `examples/kind/litmus/`:

```sh
helm install litmus litmus-core --repo https://litmuschaos.github.io/litmus-helm \
  --namespace litmus --create-namespace --set policies.monitoring.disabled=true
helm install litmus-experiments kubernetes-chaos --repo https://litmuschaos.github.io/litmus-helm \
  --namespace litmus
```

- **For `network-bandwidth`, also apply `examples/kind/litmus/bandwidth.yaml`.** Litmus's image can cap bandwidth, but its Helm chart (3.31) does not install the definition. Without it, Tremor refuses the run before anything happens.
- `examples/kind/litmus/account.yaml` is the account Litmus's pods run as. The Helm chart below makes it for you in a cluster.
- `policies.monitoring.disabled` turns off the usage analytics that Litmus's operator otherwise sends.
- On CRI-O, set `environment.runtime` and `environment.socketPath` on the second chart. CI uses containerd only.
- **Litmus's namespace must allow privileged pods.** Litmus starts a helper pod there on each target's node, with the host's process namespace and the container runtime's socket. The namespaces of the targets need no exception.

The tool config says where Litmus is. These are the defaults:

```yaml
engines:
  default: litmus                 # faults Litmus does not have go to Tremor's own engine
litmus:
  namespace: litmus
  serviceAccount: tremor-litmus   # what the pods Litmus starts run as
```

## In the cluster

With the [Helm chart](../deploy/helm/tremor/README.md), list the namespaces that may be hit, and label each one `<API group>/chaos=allowed` as for any fault:

```yaml
faults:
  litmus:
    namespaces: [shop]
```

The chart then grants Tremor the right to create a `ChaosEngine` in Litmus's namespace and to read pods in `shop`. It also makes the `tremor-litmus` account, which can look up pods in the listed namespaces only. Litmus finds its targets with that account, so it cannot find any elsewhere. Install Litmus first, because the chart puts these in its namespace.

A `ChaosEngine` can name any image to run with that privilege, and Litmus puts its settings into a shell command that runs as root. So an admission policy, the Litmus guard, lets Tremor's accounts create only the six experiments above, on named pods in the listed namespaces, with settings that can be nothing but numbers, addresses and a container name. The chart refuses `faults.litmus` with `guardRails.enabled: false` for that reason.

## What ends the fault

- **Restore, an abort and `tremor recover`** delete the `ChaosEngine`. Litmus stops its helper pods, which take the fault out as they stop.
- **Tremor checks that they did.** Litmus lets go of a `ChaosEngine` whether or not its helpers managed to clean up. Tremor reads the state Litmus noted for each pod, and restore or recovery fails, naming the pod, if one is not marked as reverted. A network fault or stress lives in the pod, so deleting that pod ends it.
- **If Tremor dies** and nobody recovers, Litmus ends the fault itself, about five minutes after the run should have finished.
- **A fault that ends early**, for example because its helper pod was evicted, makes the run `inconclusive`.

## Limits

- Injection takes longer than with Chaos Mesh, because Litmus starts three pods one after another. Tremor waits up to three minutes. The run's duration counts from when the fault is on.
- IPv6 pods and addresses are refused.
- Pods in Litmus's own namespace are refused, and so are pods with names over 63 characters, whose state Litmus cannot note.
- Each run writes to a `ChaosResult`, which Tremor deletes once every pod is confirmed clean.

## Tested

CI installs Litmus 3.31 on kind with Kubernetes 1.35, 1.36 and 1.37 and runs latency, loss, a bandwidth cap, latency and full loss towards a peer behind a Service, CPU and memory stress, an out-of-memory kill, a container kill, and `tremor recover` after a SIGKILL for a network fault and for stress. Each test measures the effect on the traffic or in the container. The admission policy is tested on kind too, against stand-ins for Litmus's resources. `cidrs` and `peer: {apiServer: true}` are covered by unit tests only, and no managed platform has been tried.
