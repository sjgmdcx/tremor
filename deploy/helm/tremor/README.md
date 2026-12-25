<h1><img src="../../../docs/brand/tremor-banner.svg" alt="Tremor: Chaos-as-Code for Kubernetes" width="100%"></h1>

# Tremor Helm chart

Installs Tremor's in-cluster runner into one namespace, with:

- the `Experiment`, `ExperimentApproval` and `ExperimentRunRequest` CRDs, kept on uninstall,
- the runner Deployment (two replicas, leader election, a PodDisruptionBudget),
- the `tremor-runner` and `tremor-job` service accounts, with a Role each in the release namespace,
- one ClusterRole per fault type, bound only where you opt in,
- NetworkPolicies for the runner and its Jobs,
- ValidatingAdmissionPolicies that limit where Tremor's own accounts may delete or evict pods and which Jobs they may create, and keep them off the tool config and the kill switch.

Everything passes Pod Security `restricted`: non-root, no capabilities, no privilege escalation, `RuntimeDefault` seccomp and a read-only root filesystem. It needs Kubernetes 1.30 or later and is tested on kind with 1.35 and 1.37. It does not need SSH, host access or a privileged pod, so it suits Talos and other API-only clusters as well as EKS, GKE and AKS. It has not been installed on any of them yet. OpenShift's default `restricted-v2` constraint should refuse the fixed user ID, so there grant `nonroot-v2` to `tremor-runner` and `tremor-job` (from OpenShift's documentation, not yet tried).

`console.enabled` adds a pod that serves stored runs, findings and PDF reports. Without `console.signIn` in the tool config it has no Service: reach it with `kubectl port-forward`. With it, the chart adds a Service for your ingress, and `console.approvals.enabled` lets approvers approve there. See [The console](../../../docs/console.md).

`mcp.enabled` adds a pod that serves stored runs and findings to incident and SRE tools over MCP, read-only, with TLS and a bearer token. It needs `mcp.credentials.existingSecret`, `mcp.tls.existingSecret` and, for anyone to reach it, `mcp.allowFrom`. See [Resolve AI](../../../docs/resolve-ai.md).

`steadybit.enabled` adds a pod through which Steadybit's agent can start experiments that are approved for runs on demand. It needs `steadybit.clusterName`, `steadybit.tls.existingSecret`, `steadybit.tls.clientCASecret` and, for the agent to reach it, `steadybit.allowFrom`. See [Steadybit](../../../docs/steadybit.md).

**Nothing runs until an approver can sign.** Give at least one person in `approvals.approvers` an SSH public key, or sign-in. See [Approvals](../../../docs/approvals.md).

## Install from a fork

Forks own `config/`, so their values and tool config live there and merging upstream never conflicts with them. Do not edit `deploy/helm/tremor/values.yaml`.

```sh
cp config/helm-values.example.yaml config/helm-values.yaml
cp config/tremor.example.yaml config/tremor.yaml     # if you have not already
$EDITOR config/helm-values.yaml config/tremor.yaml
uv run tremor config check config/tremor.yaml

kubectl create namespace tremor-system
kubectl label namespace tremor-system pod-security.kubernetes.io/enforce=restricted
helm upgrade --install tremor deploy/helm/tremor --namespace tremor-system \
  -f config/helm-values.yaml --set-file config.toolConfig=config/tremor.yaml
```

The chart fills in `runner.jobServiceAccount`, `runner.configMap`, `runner.credentialsSecret` and `ledger.namespace` in the tool config. A file that sets one of them to something else is refused. Unknown values are refused too, so a typo fails the install instead of being ignored.

Flux and Argo CD can install the chart from the fork's Git repository with the same two files. For plain manifests, use `helm template` with the same arguments.

### Your own image

The chart has no default image. A fork builds and signs its own with the image workflow (`.github/workflows/image.yml`), which publishes to `ghcr.io/<your-owner>/tremor-runner` from the fork's default branch, and sets `image.repository` and `image.digest` to what that run printed. Nothing in the chart or its defaults points at the upstream project's registry or any other service it runs, so a fork's install never depends on upstream infrastructure.

### The Go runner

`runner.implementation: go` runs the runner Deployment from `runner.goImage` instead. Set `runner.goImage.digest`. Its repository defaults to `image.repository` with `-go` added, which is what the image workflow publishes. Run Jobs, the console and the MCP pod keep using `image`. See [The Go runner](../../../docs/go-runner.md).

### The API group must be yours

The API group that upstream ships belongs to the upstream project. **If you are anyone else, set your own before your first install.** Set `owner` (giving `tremor.<owner>.github.io`) or `apiGroup`, in `config/tremor.yaml` or as chart values. Either place works. If both set one, they must agree, or the install is refused.

The chart resolves the group as Tremor does: `apiGroup`, else `tremor.<owner>.github.io`, else the group in the generated CRDs in `files/crds/`. It renders the CRDs and every RBAC rule in that group. It also gives the runner `TREMOR_API_GROUP` and `TREMOR_OWNER`, and writes both into the tool config, so the runner and every Job it starts agree. No template names a group or an owner.

Run `TREMOR_CONFIG=config/tremor.yaml uv run tremor manifests` as well, so `deploy/crds/` and your example files carry the same group for anyone who applies them without the chart. Changing the group after Experiments exist means migrating them; see [Changing the API group](../../../docs/fork-guide.md#changing-the-api-group).

## What each account can do

| Account | Where | Can | Cannot |
| --- | --- | --- | --- |
| `tremor-runner` | Release namespace | Read Experiments, approvals and run requests, patch their status, delete finished run requests, create Jobs, read pods (Job results), Leases, ledger ConfigMaps | Delete or create pods, read Secrets, touch any other namespace |
| `tremor-job` | Release namespace | Read Experiments, approvals and run requests, Leases, ledger ConfigMaps | Change Experiments, approvals or run requests, read Secrets |
| Accounts in `runRequests.requesters` | Release namespace | Create and read run requests, send their heartbeat, cancel them | Approve, change or read an Experiment, write a request's status, start a Job, touch a workload |
| `tremor-steadybit`, with `steadybit.enabled` | Release namespace | The same as a requester, and read Experiments | Approve or change an Experiment, write a request's status, start a Job, touch a workload |
| `tremor-console`, by default | Nowhere | Read the report volume or bucket. It gets no token | Anything in the cluster |
| `tremor-console`, with `console.approvals.enabled` | Release namespace | Read Experiments, list approvals, create them and add signatures | Change an Experiment, an approval's status or a stored signature, create Jobs, read Secrets |
| `tremor-mcp` | Nowhere | Read the report volume or bucket. It gets no token | Anything in the cluster |
| `tremor-job` | Cluster | Read the `kube-system` Namespace object, whose UID identifies the cluster in reports and `allowedContexts` | Read any other namespace, or anything inside `kube-system` |
| `tremor-job` | Namespaces you list | What the fault type's ClusterRole allows | Anything in a namespace you did not list |

Check it on a live cluster:

```sh
kubectl auth can-i delete pods -n shop --as=system:serviceaccount:tremor-system:tremor-job
kubectl auth can-i delete pods -n default --as=system:serviceaccount:tremor-system:tremor-job
```

The runner starts Jobs that run as `tremor-job`, so on RBAC alone whoever controls the runner could reach the Job account's rights through a Job of their own. The job guard below closes that.

## Guard rails the cluster enforces

RBAC says which verbs an account has. These ValidatingAdmissionPolicies say where and in what shape it may use them. The API server applies them, so they hold even if Tremor has a bug or its pod is compromised. They match requests from `tremor-runner` and `tremor-job` only. Nobody else's deletes are affected, which also means they do not cover `tremor run` from a laptop or CI under another identity.

| Policy | Refuses |
| --- | --- |
| Fault guard | Deleting or evicting a pod in a namespace not labelled for chaos, and always in `kube-system`, `kube-public`, `kube-node-lease` and the release namespace |
| Scale guard | Lowering a replica count under the same rule, and any lowering by the runner. Raising one is always allowed, as that undoes the fault |
| Restart guard | Restarting a workload under the same rule, any restart by the runner, and any other change to a Deployment or StatefulSet. Undoing a restart is always allowed |
| Chaos Mesh guard | Creating or changing a Chaos Mesh object under the same rule, or one that selects pods outside its own namespace, at either end of a network fault. Deleting one is always allowed, as that undoes the fault |
| Envoy Gateway guard | Creating a `BackendTrafficPolicy` under the same rule, one that does anything but inject a fault into one route, and deleting a policy that is not Tremor's own. Deleting its own is always allowed, as that undoes the fault |
| Istio guard | Creating a VirtualService under the same rule, or one that sends a Service's requests anywhere but to that Service. Changing anything but the fault blocks of an existing one, and adding a fault by the runner. Deleting one that Tremor did not create. Taking a fault out is always allowed, as that undoes it |
| Litmus guard | Creating a ChaosEngine that does anything but run one of six known experiments on named pods in a namespace under `faults.litmus.namespaces`, with settings of the expected shape. Changing one, creating one from the runner, and deleting one that is not Tremor's own. Deleting its own is always allowed, as that undoes the fault |
| Litmus consent | Creating a ChaosEngine that hits a namespace not labelled for chaos |
| Toxiproxy guard | Any call to a pod under the same rule, and any to a path other than Toxiproxy's version, a proxy's list of toxics and Tremor's own toxics. The runner may only delete those. Deleting one is always allowed, as that undoes the fault. The API server does not show a policy the body of a call, so the guard cannot check the name of a toxic that a run adds |
| Timer guard | Any Job from a run other than the one that clears its TCP fault: this chart's image, the `toxic-timer` command, no token, value, Secret or volume. Deleting any other Job, by a run or the runner |
| Job guard | Any Job from the runner other than a run Job: this chart's image (or `runner.jobImage`), the `run-resource` command, the `tremor-job` account, and no volume or Secret beyond the tool config, scratch space, the configured credentials and the claim in `reports.volume.claim` |
| Config guard | Changing the tool config ConfigMap or the kill switch |

**Label every namespace you experiment in**, as well as listing it under `faults`. The values file says what Tremor may do. The label is the namespace owner's consent, and removing it withdraws that consent at once:

```sh
kubectl label namespace shop tremor.<owner>.github.io/chaos=allowed
```

The key is your API group followed by `/chaos`. Tremor's accounts cannot label namespaces. Whoever can label them in your cluster can allow chaos there, so check who that is.

A node drain evicts pods from every namespace on the node, so each of those namespaces needs the label. Tremor asks the API server about every eviction as a dry run first and refuses the drain before it cordons anything.

Cordoning, stopping and stressing a node, and a runtime outage, are not pod deletes, so no namespace label limits them and these policies do not see them. They stay off until enabled under `faults`. A runtime outage also needs the same label on the node, but Tremor checks that one, not the API server: the outage is a chaosd call, and the client certificate chaosd accepts is what limits who can make it. Whoever can patch nodes can add the label, and that includes `tremor-job` when `node-cordon` or `node-drain` is enabled.

Run Jobs do not mount chaosd's certificate files yet, and the job guard refuses a Secret volume, so run `host-stress` and `runtime-outage` from outside the cluster for now. The kill switch stops them there too.

`guardRails.enabled: false` removes every policy above except the config guard, for clusters where Kyverno, Gatekeeper or similar enforces the same. `configGuard.enabled: false` removes that one.

### Kill switch

`kubectl -n tremor-system create configmap tremor-halt`, or `tremor halt --ledger-namespace tremor-system`, stops every run within one probe interval and starts no more until it is deleted. See [Kill switch](../../../README.md#kill-switch). Whoever needs to use it needs `create` and `delete` on ConfigMaps in the release namespace.

## Fault types

Every fault ClusterRole is rendered whether or not it is used, so a cluster owner can read exactly what each one allows with `kubectl describe clusterrole tremor-fault-<type>`. None is bound by default.

| Values key | ClusterRole | Bound by | Allows |
| --- | --- | --- | --- |
| `faults.podDelete.namespaces` | `tremor-fault-pod-delete` | RoleBinding per namespace | get, list, delete pods; get Deployments and StatefulSets; list PodDisruptionBudgets; create events |
| `faults.podDeleteChaosMesh.namespaces` | `tremor-fault-pod-delete-chaos-mesh` | RoleBinding per namespace | get, list pods; get, create, delete PodChaos; get Deployments and StatefulSets; list PodDisruptionBudgets; create events. Covers `container-kill` too, because RBAC cannot tell the two apart |
| `faults.scaleDown.namespaces` | `tremor-fault-scale-down` | RoleBinding per namespace | get, list pods; get Deployments and StatefulSets; get, patch their scale; list HorizontalPodAutoscalers; list PodDisruptionBudgets; create events |
| `faults.rolloutRestart.namespaces` | `tremor-fault-rollout-restart` | RoleBinding per namespace | get, list pods; get, patch Deployments and StatefulSets; list PodDisruptionBudgets; create events. The restart guard limits the patch to the restart annotation, so keep `guardRails.enabled` on |
| `faults.network.namespaces` | `tremor-fault-network` | RoleBinding per namespace | get, list pods; get, create, delete NetworkChaos; get Deployments and StatefulSets; list PodDisruptionBudgets; create events. Covers latency, loss, partition and bandwidth |
| `faults.network.apiServer` | `tremor-read-webhooks`, `tremor-api-server-address` | ClusterRoleBinding, and a RoleBinding in `default` | list admission webhook configurations; get the `kubernetes` Service and list EndpointSlices in `default`; get Services in the network fault namespaces. For [faults between pods and the API server](../../../docs/api-server-loss.md) |
| `faults.podStress.namespaces` | `tremor-fault-pod-stress` | RoleBinding per namespace | get, list pods; get, create, delete StressChaos; get Deployments and StatefulSets; create events |
| `faults.envoyGateway.namespaces` | `tremor-fault-envoy-gateway` | RoleBinding per namespace | get, list pods; get Services, Deployments and StatefulSets; get HTTPRoutes and GRPCRoutes; get, list, create, delete BackendTrafficPolicies; create events. For `http-delay` and `http-abort` on a route. The Envoy Gateway guard limits what a policy may say, so keep `guardRails.enabled` on |
| `faults.istio.namespaces` | `tremor-fault-istio`, `tremor-read-virtual-services` | RoleBinding per namespace; ClusterRoleBinding to list VirtualServices | get, create, delete VirtualServices; get, list pods; get Services, Deployments, StatefulSets and the namespace; list HTTPRoutes and GRPCRoutes; create events. Cluster-wide: list VirtualServices only, because one in any namespace can route the same host. The Istio guard allows only a VirtualService that sends one Service's requests to that same Service |
| `faults.istio.patchExisting` | `tremor-fault-istio-patch` | RoleBinding per namespace, to the Job and the runner | get, update VirtualServices. RBAC cannot grant less than the whole object, so the Istio guard limits the change to the fault blocks. Keep `guardRails.enabled` on |
| `faults.litmus.namespaces` | `tremor-fault-litmus`, and the Role `tremor-inject-litmus` in Litmus's namespace | RoleBinding per namespace, and one in Litmus's | get, list pods; get Deployments and StatefulSets; list PodDisruptionBudgets; create events. In Litmus's namespace: get, create, delete ChaosEngines; get, delete ChaosResults; get ChaosExperiments. Needs `guardRails.enabled`. For [network faults, pod stress and container-kill through LitmusChaos](../../../docs/litmus.md) |
| `faults.litmus.apiServer` | As `faults.network.apiServer` | As `faults.network.apiServer` | The same rights, for faults through LitmusChaos |
| `faults.litmus.createServiceAccount` | Roles `tremor-litmus-experiments` and `tremor-litmus-target` | RoleBinding in Litmus's namespace, and per namespace | To `tremor-litmus`, the account Litmus's pods run as: manage pods, Jobs and Litmus's own objects in Litmus's namespace; get, list pods in the namespaces listed. On by default, and used only with `faults.litmus.namespaces` |
| `faults.toxiproxy.namespaces` | `tremor-fault-toxiproxy`, and the Roles `tremor-job-toxic-timer` and `tremor-runner-toxic-timer` | RoleBinding per namespace; RoleBinding in the release namespace | get, create, delete `pods/proxy`, which calls pods through the API server; get, list pods; get Services, Deployments and StatefulSets; create events. In the release namespace: create, get, delete Jobs, and delete Jobs for the runner. RBAC cannot limit the calls to Toxiproxy's API or the Jobs to the clean-up Job, but the Toxiproxy and timer guards do, so keep `guardRails.enabled` on |
| `faults.nodeCordon.enabled` | `tremor-fault-node-cordon` | ClusterRoleBinding | get, list, patch nodes; get, list pods; get Deployments and StatefulSets |
| `faults.nodeDrain.enabled` | `tremor-fault-node-drain` | ClusterRoleBinding | node-cordon plus create pod evictions |
| `faults.nodeStop.enabled` | `tremor-fault-node-stop` | ClusterRoleBinding | get, list nodes and pods; get Deployments and StatefulSets. The stop itself uses cloud credentials |
| `faults.hostStress.enabled` | `tremor-fault-host-stress` | ClusterRoleBinding | get, list nodes and pods; get Deployments and StatefulSets. The stress itself is a chaosd call |
| `faults.runtimeOutage.enabled` | `tremor-fault-runtime-outage` | ClusterRoleBinding | get, list nodes and pods; get Deployments and StatefulSets. The outage itself is a chaosd call |

Reading workloads is for `blastRadius.workloadRef`. Listing PodDisruptionBudgets is for refusing a run that would break one. See [Targeting](../../../README.md#targeting).

`kube-system`, `kube-public`, `kube-node-lease` and the release namespace are refused as fault namespaces. Control-plane faults cannot be enabled: they stop components through `docker exec` on a kind node, which no pod can do.

`tremor recover` runs inside the runner, so some faults give the runner an undo right as well: `tremor-recover-chaos-mesh` (delete PodChaos, in the Chaos Mesh namespaces), `tremor-recover-network` (delete NetworkChaos, in the network fault namespaces), `tremor-recover-pod-stress` (delete StressChaos, in the pod stress namespaces), `tremor-recover-envoy-gateway` (delete BackendTrafficPolicies), `tremor-recover-istio` (get and delete VirtualServices), `tremor-recover-litmus` (get pods, with the Role `tremor-undo-litmus` to get and delete ChaosEngines and ChaosResults in Litmus's namespace), `tremor-recover-toxiproxy` (delete through `pods/proxy`), `tremor-recover-scale-down` (get and patch scale) and `tremor-recover-rollout-restart` (get and patch workloads), each in that fault's namespaces, and `tremor-recover-nodes` (get and patch nodes, to uncordon, when node-cordon or node-drain is on).

Any node fault also gives the Job account `create` on events in the `default` namespace, through the Role `tremor-node-events`: that is where Events on nodes go. `telemetry.events: false` in the tool config removes every right to create events.

Node faults also need `allowedContexts: [in-cluster]` in the tool config, or an entry with the cluster's UID (see [Naming a cluster by its UID](../../../README.md#naming-a-cluster-by-its-uid)). For `node-stop`, give the Job account workload identity through `serviceAccounts.job.annotations` (EKS IRSA or Pod Identity, GKE Workload Identity, AKS Workload Identity). Recovering a stopped VM runs in the runner, so it needs the same identity on `serviceAccounts.runner.annotations`. `host-stress` and `runtime-outage` need chaosd on the nodes, which Talos does not allow.

## Probes

Probes of type `kubernetes` read a workload, a PodDisruptionBudget or pods. `probes.kubernetes.namespaces` lists where run Jobs may do that, and nowhere by default. A fault's own rights are not enough, so list the blast radius's namespace too if an experiment there uses one.

Each listed namespace gets a RoleBinding to the ClusterRole `tremor-probe-kubernetes`: get Deployments, StatefulSets and PodDisruptionBudgets, and list pods. It only reads, so it needs no chaos label and no namespace is refused. Listing pods shows their whole spec, environment variables included, so list only what you need.

## Run requests

`runRequests.requesters` lists the accounts of other tools that may ask for a run of an Experiment whose approval allows it. Nobody is listed by default. The Role `tremor-requester` is always rendered, so you can bind it yourself instead. See [Run requests](../../../docs/run-requests.md).

## Reports

A run Job's report goes with its pod unless `reports` in the tool config names a volume, a bucket or both. The chart passes that section through and does not create the PersistentVolumeClaim. See [Reports](../../../docs/runner.md#reports) for the claim, the bucket permissions and retention.

## Metrics

`telemetry.metrics` in the tool config makes the runner serve Prometheus metrics. `metrics.scrapeFrom` names the NetworkPolicy peers that may reach them, nobody by default, and `metrics.podMonitor.enabled` adds a PodMonitor for the Prometheus Operator. See [Telemetry](../../../docs/telemetry.md).

## Verdict endpoint

`verdictEndpoint` in the tool config makes the runner serve run verdicts to other chaos tools, and the chart adds a Service on port 80, `tremor-verdict` for a release called `tremor`. `verdictEndpoint.credentials.existingSecret` must name a Secret with `TREMOR_VERDICT_TOKEN`, and `verdictEndpoint.allowFrom` names the NetworkPolicy peers that may reach it, nobody by default. See [Verdict endpoint](../../../docs/verdict-endpoint.md).

## Network policy

No pod accepts any ingress, except the runner's metrics port from the peers in `metrics.scrapeFrom`, its verdict port from those in `verdictEndpoint.allowFrom`, a published console from those in `console.allowFrom`, the MCP pod from those in `mcp.allowFrom` and the Steadybit extension from those in `steadybit.allowFrom`. The console may reach nothing, or DNS and port 443 if it reads a bucket or has sign-in, and the Kubernetes API if it takes approvals. The MCP pod may reach nothing, or DNS and port 443 if it reads a bucket. The runner, run Jobs and the Steadybit extension may reach DNS on port 53 and the Kubernetes API on ports 443 and 6443 (`networkPolicy.apiServer`). Run Jobs need more: the hosts their probes call, sinks, trackers, a reports bucket, an OpenTelemetry collector and chaosd. Add one rule per destination in `networkPolicy.job.extraEgress`. The Job that clears a TCP fault may reach only the namespaces in `faults.toxiproxy.namespaces`, on any TCP port. Nothing else is allowed by default, so a probe that times out after install usually means a missing rule.

Policies only work where the CNI enforces them. kind's default CNI, Calico, Cilium and the managed CNIs on EKS (with network policy enabled), GKE Dataplane V2 and AKS do.

## Values

See `values.yaml` for every key, and `values.schema.json` for what is accepted.

## Tests

- `make helm-lint` lints the chart.
- `uv run pytest tests/unit/test_helm_chart.py` renders it and checks Pod Security, RBAC (who can do what, where), network policy and the tool config.
- `make kind-up helm-image helm-up e2e-helm` installs it on kind with a local image, runs `kubectl auth can-i` checks for both accounts, tries requests each policy must refuse, runs real experiments that delete a demo pod, scale the demo down and restart it with only the chart's permissions, and stops another with the kill switch. Add `RUNNER=go` to test the Go runner, whose image must be loaded too. CI does both in the image workflow with the images built for the commit.
