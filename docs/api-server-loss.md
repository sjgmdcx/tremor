# Losing the API server

On EKS, AKS, GKE, ROSA and ARO the provider runs the control plane, so there is no API server for you to stop. What you can test is your side of it: how the controllers in your cluster cope when they cannot reach it.

```yaml
fault:
  type: network-partition       # or network-latency, network-loss, network-bandwidth
  peer:
    apiServer: true
blastRadius:
  namespace: ingress
  labelSelector: app=ingress-controller
  maxPods: 2
```

It needs Chaos Mesh (`--engine chaos-mesh`), or [LitmusChaos](litmus.md) for anything but a partition. What follows was tried with Chaos Mesh only. [An example](../examples/kind/network/api-server.tremor.yaml) runs on kind.

**Good questions for it.** Does the ingress controller keep routing on what it last knew? Does an operator that lost its leader lease come back cleanly, or crash-loop? Do two replicas both think they lead afterwards? What does a slow API server do, with `network-latency` at `2s`?

**What it is not.** Only the chosen pods lose the API server. The kubelets, the scheduler and every other pod keep it. Nodes stay Ready and nothing is rescheduled. A real outage takes it from everyone at once.

## Which addresses are cut

Tremor looks them up when the run starts, and the report lists them:

| Address | Why |
| --- | --- |
| The `kubernetes` Service in `default` | With kube-proxy, a pod's packets carry this address until they have left the pod |
| The addresses behind it, with their port | Cilium's socket load balancer swaps the real address in before the packet exists |
| `KUBERNETES_SERVICE_HOST`, if the pod's spec sets it | AKS [gives system pods a domain name](https://learn.microsoft.com/azure/aks/outbound-rules-control-egress), and any pod that asks for it with an annotation. Chaos Mesh resolves the name |

A pod that reaches the API server some other way is not cut off, for example through a proxy or with a kubeconfig that names a different endpoint. If the addresses change during the run, the new ones are not covered. Check that the fault did something: have a probe watch what the controller should be doing, not only that its pods are ready.

Calls the API server makes to the pods, such as admission webhooks, still arrive.

## Why it can always be undone

The fault lives in the target pods' own network. Tremor, the Chaos Mesh controller and its daemons keep their access to the API server, and restore uses only those. Before anything changes, and on a dry run, Tremor refuses:

- pods labelled as Chaos Mesh, LitmusChaos, Tremor or a konnectivity agent, which carries the API server's calls to webhooks on GKE and AKS;
- pods that answer for an admission webhook with `failurePolicy: Fail` that covers Chaos Mesh's objects, Leases or ConfigMaps. A controller that loses the API server often exits. Its webhook would then block the writes that take the fault off. Policy engines such as Kyverno and Gatekeeper are the usual case;
- pods on the host network, where the fault would hit the whole node;
- any run where it cannot read the addresses or the webhooks.

The labels are the ones the usual installs set. If you relabel Chaos Mesh, keep it out of the blast radius yourself.

If Tremor dies, `tremor recover` removes the fault. If that does not happen either, Chaos Mesh ends it at a time set when it was created.

**CRI-O, so OpenShift, ROSA and ARO.** Chaos Mesh 2.8 cannot reach the network of a pod on CRI-O while its container is down. If a controller is crash-looping when the run ends, the fault comes off the next time the container is running, which can take minutes. Set `restore.timeoutSeconds` to 600 there. Deleting the pod ends the fault at once. This comes from reading Chaos Mesh's source, not from a run.

## Platforms

None of these has been run. What is written here comes from vendor documentation and source code.

| Platform | What to expect |
| --- | --- |
| EKS | EC2 nodes only. [Fargate](https://docs.aws.amazon.com/eks/latest/userguide/fargate.html) takes no DaemonSets or privileged pods, so Chaos Mesh cannot run there |
| AKS | System pods use the domain name. They are covered |
| GKE | Standard clusters. Autopilot restricts privileged pods, so do not expect Chaos Mesh to run there |
| ROSA, ARO | Chaos Mesh needs its daemon allowed to run privileged, and its CRI-O settings. See the CRI-O note above |

Clusters with IPv6 Services need a Chaos Mesh release newer than 2.8, which only handles IPv4 here.

## In the cluster

```yaml
# Helm values
faults:
  network:
    namespaces: [ingress]
    apiServer: true
```

This lets run Jobs list admission webhooks and the EndpointSlices in `default`, and read Services in the namespaces listed. The chart refuses `kube-system`, where some platforms put their controllers. To test one there, run Tremor from your own machine with your own rights, or install the controller in its own namespace.

## Tested

CI runs this on kind with Kubernetes 1.35, 1.36 and 1.37 and Chaos Mesh 2.8.10. It checks that pods lose the API server through the Service and directly, stay ready and keep serving. It also checks that a slow API server is slow, that a crash-looping controller is restored, that `tremor recover` works after a SIGKILL, and that a webhook that could block the clean-up is refused. The AKS domain name, IPv6 and the chart's rights are covered by unit tests only.
