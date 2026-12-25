# Upgrade notes

What a fork needs to know when it merges a newer upstream. Newest first. After each merge, run `tremor config check` on the fork's config: it names any key that has become unknown or invalid.

## Steps for Harness, Chaos Mesh and LitmusChaos

**New**

- `tremor request` takes `--platform chaos-mesh` or `--platform litmus`, and `examples/steps` has the files to run it as a step of either. The step is the runner image. See [Steps](platform-steps.md). Nothing changes without them.

## Tremor experiments as steps in Steadybit

**New**

- `tremor steadybit` serves an extension that lets Steadybit start experiments approved for runs on demand. The chart runs it with `steadybit.enabled`, off by default. It needs a certificate for the extension and one for Steadybit's agent. See [Steadybit](steadybit.md).

## The runner outlives an API server outage

**Changed behaviour**

- When the API server cannot be reached, the Python runner logs the error and tries again at the next poll. It used to exit, and Kubernetes restarted it. If you alert on restarts of the runner, alert on the metric `tremor_runner_leader` instead: it is 0 on every replica while none can lead.

## A runner in Go

**New**

- `runner.implementation: go` in the Helm values runs the scheduler from a second, smaller image, `tremor-runner-go`. It is off by default and nothing changes without it. See [The Go runner](go-runner.md).
- The image workflow now builds and publishes both images. On GitHub, a new package in an organisation may need its visibility set once.

## Network faults, pod stress and container kill through LitmusChaos

**New**

- A new engine, `litmus`, injects `network-latency`, `network-loss`, `network-bandwidth`, `pod-stress` and `container-kill`, from the same files as Chaos Mesh. See [Faults through LitmusChaos](litmus.md). Name it with `--engine`, in `fault.engine` or in `engines.default`. If you set `engines.allowed`, add it there.
- The tool config takes a `litmus` section: the namespace Litmus is in, and the account its pods run as.
- The chart takes `faults.litmus.namespaces`, empty by default, and has two new admission policies that limit what Tremor's accounts can do with Litmus's resources.

**Changed behaviour**

- `litmus` is now a built-in engine name. An engine of your own with that name is ignored if it comes from a package, and refused in `engines.load`.
- Every network fault now also refuses pods labelled as LitmusChaos.

## TCP faults through Toxiproxy

**New**

- Four fault types, `tcp-latency`, `tcp-bandwidth`, `tcp-timeout` and `tcp-reset`, and an engine, `toxiproxy`, that injects them into connections through a Toxiproxy you already run, version 2.13 or later. See [TCP faults](../README.md#tcp-faults). Name the engine in `fault.engine`, with `--engine`, or in `engines.prefer`. If you set `engines.allowed`, add it there.
- These faults start a clean-up Job from the runner image. Outside the cluster, set `runner.jobImage` in the tool config or `TREMOR_RUNNER_IMAGE`.
- The chart takes `faults.toxiproxy.namespaces`, empty by default. With a namespace set, run Jobs can call pods there through the API server and create that clean-up Job in the release namespace, and the runner can delete Jobs. Two new admission policies limit the calls to toxics and the Jobs to clean-up Jobs, so keep `guardRails.enabled` on.
- The `Experiment` CRD accepts the new fault types, so apply the CRDs again if you do not install them with the chart.

**Changed behaviour**

- Tremor now needs version 37 or later of the `kubernetes` Python client. The runner image already had it.
- `toxiproxy` is now a built-in engine name. An engine of your own with that name is ignored if it comes from a package, and refused in `engines.load`.
- Run Jobs get `TREMOR_RUNNER_IMAGE`, set to the image they run.
- `examples/kind/cluster.yaml` maps one more port, 30084. A kind cluster made earlier has to be created again to run the Toxiproxy examples.

## Run requests from other tools

**New**

- Another tool can ask the runner for a run with `tremor request` or an `ExperimentRunRequest`, and gets the verdict back. It needs an approval signed for runs on demand (`tremor approve --as-resource --on-demand-runs N --until DATE`). See [Run requests](run-requests.md). Approvals signed before stay valid and mean what they did.
- There is a new CRD, `ExperimentRunRequest`, and `ExperimentApproval` accepts `spec.onDemand`. Apply the CRDs again if you do not install them with the chart. Without the new one the runner works as before and answers no requests.
- The chart takes `runRequests.requesters`, empty by default. The runner may now read and delete run requests and patch their status, and run Jobs may read them. If you manage RBAC yourself, add those rules.

**Changed behaviour**

- `abortCause` in the run record and `cause` in `tremor_aborts_total` can be `cancelled`. Update anything that lists the known values.
- An approval can be in the phase `Ready`.

## HTTP faults through Istio

**New**

- A new engine, `istio`, injects `http-delay` and `http-abort` for a Service, with a `VirtualService` of its own. See [HTTP faults](../README.md#through-istio). `fault.patchExisting` lets an experiment add the fault to one that is already there. Name the engine in `fault.engine`, with `--engine`, or in `engines.prefer`. If you set `engines.allowed`, add it there.
- The chart takes `faults.istio.namespaces` and `faults.istio.patchExisting`, both off by default, and has a new admission policy that limits what Tremor's accounts can do with a `VirtualService`. With a namespace set, run Jobs can also list the VirtualServices of the whole cluster.
- The `Experiment` CRD accepts `fault.service` and `fault.patchExisting`, so apply the CRDs again if you do not install them with the chart.

**Changed behaviour**

- `istio` is now a built-in engine name. An engine of your own with that name is ignored if it comes from a package, and refused in `engines.load`.
- `examples/kind/cluster.yaml` maps one more port, 30083. A kind cluster made earlier has to be created again to run the Istio examples.

## HTTP faults through Envoy Gateway

**New**

- Two fault types, `http-delay` and `http-abort`, hit a share of the requests to a route. They need no privileged pod. See [HTTP faults](../README.md#http-faults).
- A new engine, `envoy-gateway`, injects them. Name it in `fault.engine`, with `--engine`, or in `engines.prefer`. If you set `engines.allowed`, add it there.
- The chart takes `faults.envoyGateway.namespaces`, empty by default, and has a new admission policy that limits what Tremor's accounts can do with Envoy Gateway's resources.
- The `Experiment` CRD accepts the new fault types, so apply the CRDs again if you do not install them with the chart.

**Changed behaviour**

- `envoy-gateway` is now a built-in engine name. An engine of your own with that name is ignored if it comes from a package, and refused in `engines.load`.
- `examples/kind/cluster.yaml` maps one more port, 30082. A kind cluster made earlier has to be created again to run the Envoy Gateway examples.

## Random schedules

**New**

- `schedule.random` runs an experiment at random times inside a daily window, instead of on a `cron`. See [Random times](runner.md#random-times).
- `blastRadius.optInLabel` limits a fault that picks pods to pods with that label. A random schedule needs it.
- `tremor kube-monkey` writes such experiments from kube-monkey's labels. See [Moving from kube-monkey](kube-monkey.md).
- `injection.details.kills` in `report.json` lists each pod that `pod-delete` deleted, with its UID, owner, node and time.

**Changed behaviour**

- If a pod deletion fails or is interrupted part-way, the report now names the pods already deleted. It used to say that no fault was injected.
- `tremor plan --json` has `schedule.nextRuns: null` for a random schedule.

**Do**

- Apply the new `experiments` CRD, in which `schedule` no longer requires `cron`. `helm upgrade` does it unless `crds.install` is false.
- Upgrade the runner before using any of the new fields. An older image calls such an Experiment `Invalid`.

## Engine choice per fault

**New**

- The engine is chosen for each experiment: `fault.engine`, then `--engine`, then `engines.prefer`, `engines.default` and Tremor's own. See [Engines](../README.md#engines).
- `engines.allowed` limits which engines may inject, and `engines.load` or a `tremor.engines` entry point adds engines from outside Tremor.
- `tremor engines` lists each engine's faults, fields, halt support and undo method. `tremor validate` and `tremor plan` take `--engine`.
- `report.json` has a new field, `engineChosenBy`, and `tremor plan --json` has `engine`. The schema versions stay the same.

**Changed behaviour**

- With `runner.engine: chaos-mesh`, run Jobs used to refuse workload, node and control-plane faults. They now run them on Tremor's own engine, if the Job's service account has the rights.
- `tremor validate` and `tremor plan` now read the tool config, and exit 2 if the experiment's engine cannot run it as written or if the config is invalid.
- `runner.engine` still works, but applies in the cluster only. `engines.default` covers `validate`, `plan` and local runs too, so prefer it.
- An older image refuses an experiment that sets `fault.engine`. Upgrade the runner before using it.

## Losing the API server

**New**

- Network faults take `peer: {apiServer: true}`, to cut chosen pods off from the Kubernetes API server or slow their calls to it. It is meant for managed clusters, but has only been run on kind. See [Losing the API server](api-server-loss.md).
- The chart's `faults.network.apiServer` gives run Jobs the extra rights it needs. It is off by default.

**Changed behaviour**

- Every network fault now refuses pods labelled as Chaos Mesh, Tremor or a konnectivity agent, because the fault is undone through them.
- The JSON Schema of `report.json` marks `injection.details` as `internal`. It can now hold the API server's addresses.

## Krkn-AI

**New**

- The verdict endpoint and `tremor observe --verdict-port` take `require=steady`: does every probe pass right now? During an upgrade, a run Job still on the old image gets a 503 for it.
- `tremor krkn-ai` writes one record for each scenario of a Krkn-AI run that Tremor watched. See [Krkn-AI](krkn-ai.md).
- `report.json` has a new field, `scenario`. It is null in every other record. The schema version stays 1.

**Changed behaviour**

- `tremor observe --verdict-port` answers 400 to any `require` other than `steady`. It used to ignore the query.

## Azure Chaos Studio

**New**

- `tremor chaos-studio` watches the next execution of an Azure Chaos Studio experiment or scenario, and can cancel it when an abort condition trips. It needs the `azure-identity` package. See [Azure Chaos Studio](azure-chaos-studio.md).
- `report.json` has a new field, `externalRun`, null for every other kind of run. `schemaVersion` is unchanged.

## Reports for incident tools over MCP

**New**

- The chart's `mcp.enabled` runs a pod that serves stored runs and findings over MCP, read-only, with TLS and a bearer token. It is off by default. See [Resolve AI](resolve-ai.md).
- `tremor mcp` has a `list_runs` tool, and takes `--bucket`, `--reports-only` and, with `--http`, `--health-port`. `--host ::` listens on every address, IPv4 too.
- `tremor mcp --http` loads a renewed certificate without a restart.

**Changed behaviour**

- `list_findings` works the findings out from the stored reports if there is no findings file. It used to return none.
- `list_findings` no longer returns the kubeconfig `context` of a finding, as the documentation already said.
- When all 64 HTTP sessions are open, a new client replaces a session that has been unused for a minute or more, instead of getting a 503. The replaced client gets a 404 and has to initialise again.

## Starter experiments

**New**

- `tremor init` writes starter experiments for a web, worker or stateful workload into `experiments/`. It changes nothing that is there. See [Starter experiments](starters.md).

## Targeting

**Do this before you upgrade a cluster**

- Upgrade the chart together with the image. Run Jobs now list PodDisruptionBudgets before a fault that takes pods down, and refuse to run if they may not. If you manage the RBAC yourself, add `list` on `poddisruptionbudgets` in the `policy` group.
- Look for experiments that take down more pods than a budget allows. They used to run and are now refused. If breaking the budget is the point, add `podDisruptionBudgets: ignore` to `blastRadius` and approve the file again. `tremor run FILE --dry-run` shows which ones are affected.

**New**

- `blastRadius` takes `percent`, `workloadRef` (instead of `labelSelector`), `excludeLabels` and `podDisruptionBudgets`. See [Targeting](../README.md#targeting).
- `report.json` and `tremor plan --json` have the new fields under `blastRadius`. `labelSelector` there is null when the experiment names a workload. The selector that was used is in `before.labelSelector`.

**Unchanged**

- Experiments with `labelSelector` and `maxPods` pick pods as before.

## Watch-only runs and Gremlin Health Checks

**Check this**

- Apply the new `experiments` CRD, which accepts the `external` fault type, if you install the CRDs yourself. `helm upgrade` does it unless `crds.install` is false.
- A tripped abort condition now refutes a `tremor observe` or `tremor fis` run, as it does any other. Those runs used to ignore `abortConditions` and count only `toleratedFailures`. They still never abort.

**New**

- An Experiment with `fault.type: external` makes the in-cluster runner watch while another tool injects. See [Watch-only runs](runner.md#watch-only-runs).
- The verdict endpoint takes `require=running`. See [Gremlin Health Checks](gremlin.md).

## Kubernetes probes

**New**

- Probes of type `kubernetes` check available replicas, PodDisruptionBudgets and container restarts. In the cluster, list the namespaces they may read in `probes.kubernetes.namespaces`. See [Probes](../README.md#probes).
- `range` on a Prometheus probe judges a window instead of one moment, for SLO burn rates.
- `report.json` has a new symptom, `kubernetes_threshold`. Consumers that know the fixed list need to add it.

**Changed behaviour**

- The probes of a round run at the same time instead of one after another. Targets see the requests together, and `elapsedSeconds` within a round can be out of order.
- A run stops for an abort condition or the kill switch without waiting for probes that have not answered. The report leaves those checks out.

## Verdict endpoint

**New**

- `verdictEndpoint` in the tool config makes the runner serve the verdict of each run to other chaos tools that send a bearer token, and the chart adds a Service for it. It is off by default. See [Verdict endpoint](verdict-endpoint.md).

**Unchanged**

- `tremor observe --verdict-port`, which has no authentication and is for tools on the same host.

## Authenticated approvals

**Do this before you upgrade a cluster**

- Give at least one approver `sshKeys` or `signIn` in `approvals.approvers`. The runner and run Jobs now refuse every approval that a listed approver has not signed, whatever `--by` says. There is no switch for the old behaviour. See [Approvals](approvals.md).
- Add `--sign-with KEY` to every `tremor approve --as-resource`, in scripts too.
- Approve again anything that is waiting, and every schedule. Their unsigned approvals become `Refused`.
- Apply the new `experimentapprovals` CRD, which adds `spec.signatures`, if you install the CRDs yourself. `helm upgrade` does it unless `crds.install` is false.

**New**

- `approvals.fourEyes` asks for two signers, and `approvals.validHours` (168 by default) limits how old a signature may be.
- `console.signIn` in the tool config publishes the console behind your OpenID Connect provider, and the chart's `console.approvals.enabled` lets approvers approve there. Both are off by default. See [The console](console.md#sign-in).
- `report.json` has `approvalSignatures`.
- Tremor now depends on `cryptography` and PyJWT, and the image build compiles the first against Wolfi's OpenSSL.

**Unchanged**

- `tremor approve --by` without `--as-resource`, and `tremor run --approved`. A list of bare names still works for them.

## Sinks from run Jobs

**Do this if your tool config has `sinks` and you use the in-cluster runner**

- Put each sink's credential in the Secret named by `runner.credentialsSecret`. A run Job without one is now `Refused` before the fault.
- Allow the sinks' hosts in `networkPolicy.job.extraEgress`, or nothing is delivered.

**Fixed**

- Run Jobs send their results to the `sinks` in the tool config. They used to ignore them, so only `tremor run` sent anything.

**Changed behaviour**

- Runs in a pod use the cluster's UID in the incident.io and PagerDuty deduplication key, so two clusters no longer share one alert. An incident.io alert opened by an earlier `tremor run` in a pod is not resolved by the next one that holds. Resolve it by hand.

## Pod stress and container kill through Chaos Mesh

**New**

- Two fault types, `pod-stress` (CPU or memory) and `container-kill`. They need Chaos Mesh and `--engine chaos-mesh`, or `runner.engine: chaos-mesh` in the tool config. See [Pod stress and container kill](../README.md#pod-stress-and-container-kill).
- The chart takes `faults.podStress.namespaces`, empty by default.
- The `Experiment` CRD accepts the new fault types, so apply the CRDs again if you do not install them with the chart.

**Check this**

- `faults.podDeleteChaosMesh` already lets run Jobs create any `PodChaos`, so it now allows `container-kill` in the same namespaces.

## Console

**New**

- `tremor console` serves stored runs, findings and PDF reports, read-only, on localhost. The chart's `console.enabled: true` runs it as a pod, reached with `kubectl port-forward`. It is off by default. See [The console](console.md).
- The console opens on **Experiments** and adds **Insights**, a page for each experiment and finding, and which tools each run was sent to. Links to the old by-experiment view of the runs still work. If the store holds runs from more than one cluster, runs and findings are now kept apart by cluster UID.
- The image build now needs `make console` before `melange build`. The image workflow does this. If your fork builds the image another way, add the step: the build stops without it.

## Telemetry

**New**

- `telemetry` in the tool config: `metrics` makes the runner serve Prometheus metrics, and `otlp` sends each run's spans and logs to an OpenTelemetry collector. Both are off until you set them. See [Telemetry](telemetry.md).
- `metrics` in the chart values names who may scrape, and can add a PodMonitor.
- `report.json` has `abortCause`.

**Changed behaviour**

- Every real run writes Kubernetes Events on the pods, workloads or nodes it targets. The chart grants `create` on `events` with each fault you enable. A run without that right carries on and says so on stderr. `telemetry.events: false` turns both off.

## Workload faults

**New**

- Two fault types, `scale-down` and `rollout-restart`, act on one Deployment or StatefulSet. See [Workload faults](../README.md#workload-faults). The chart grants neither until you list namespaces under `faults.scaleDown.namespaces` or `faults.rolloutRestart.namespaces`.
- Two admission policies, the scale guard and the restart guard, limit what Tremor's accounts may change on a workload.
- The Experiment CRD accepts the new types. If you manage CRDs outside the chart, apply `deploy/crds/` before using them.

## Schedules and change windows

**Do this if you install the CRDs yourself**

- Apply the new `experiments` CRD, which adds the `schedule` field and a `Next run` column. `helm upgrade` does it unless `crds.install` is false.

**New**

- `schedule` in an Experiment's spec runs it on a cron schedule, on one standing approval. See [Schedules](runner.md#schedules).
- `changeWindows` in the tool config sets allowed times and freeze dates. See [Change windows](../README.md#change-windows).
- Run records can have status `refused`, and the runner writes `lastRefusal` on Experiments and `refusal` on approvals.

**Changed behaviour**

- None until you set `changeWindows` or a `schedule`, except that the runner now removes status fields that no longer apply. Before, an old `message` could stay on a running Experiment.

## Network faults through Chaos Mesh

**New**

- Four fault types, `network-latency`, `network-loss`, `network-partition` and `network-bandwidth`. They need Chaos Mesh and `--engine chaos-mesh`, or `runner.engine: chaos-mesh` in the tool config. See [Network faults](../README.md#network-faults).
- The chart takes `faults.network.namespaces`, empty by default. The Chaos Mesh admission policy also holds the other end of a network fault to its own namespace.
- The `Experiment` CRD accepts the new fault types, so apply the CRDs again if you do not install them with the chart.

**Changed behaviour**

- If creating a Chaos Mesh object fails without a clear refusal, such as a timeout, restore now deletes it in case the API server stored it.

## Cluster identity

**Do this when you upgrade the chart**

- The chart adds a ClusterRole and ClusterRoleBinding, `<release>-cluster-identity`, that let run Jobs `get` the `kube-system` Namespace object. Whoever installs the chart must be able to create a ClusterRoleBinding.

**New**

- `report.json` has `clusterUid`, the UID of the cluster's `kube-system` namespace, and `report.md` and the confirmation prompt show it.
- An `allowedContexts` entry can name a cluster by that UID, alone or with a context name. See [Naming a cluster by its UID](../README.md#naming-a-cluster-by-its-uid). Existing entries work as before.

**Changed behaviour**

- Every `tremor run` reads the `kube-system` namespace once. Outside the chart, an account without that permission still runs, records a null `clusterUid` and prints why.

## AWS FIS events

**Fixed**

- `tremor fis` reads the experiment's state from `detail.new-state`, the field AWS documents. It used to read `detail.state`, so it ignored every event in the documented shape and never started an observe run. If you reshaped events to work around that, for example with an EventBridge input transformer, pass them through unchanged now.

## Cluster guard rails and kill switch

**Do this when you upgrade the chart**

- Label every namespace listed under `faults`, and for node drains every namespace with pods on the node, or runs there fail without changing anything: `kubectl label namespace NAME <API group>/chaos=allowed`. See [Guard rails the cluster enforces](../deploy/helm/tremor/README.md#guard-rails-the-cluster-enforces).

**New**

- Admission policies in the chart limit where Tremor's accounts may delete or evict pods and which Jobs the runner may create. `guardRails.enabled: false` removes them.
- `tremor halt` and `tremor resume` turn a cluster's kill switch on and off. See [Kill switch](../README.md#kill-switch).

**Changed behaviour**

- Every real `tremor run` reads the ConfigMap `tremor-halt` in the ledger namespace, and refuses to start if it exists or cannot be read. The ledger's `get` on `configmaps` covers it.
- `tremor run --expect aborted` exits 0 only when an abort condition tripped. A run stopped by Ctrl-C, SIGTERM or the kill switch now exits 1.
- A node drain first asks the API server about each eviction as a dry run, and is refused before the cordon if any is forbidden.

## Report handoff from run Jobs

**New**

- `reports` in the tool config names a volume, an S3-compatible bucket or both. Each run Job hands its full, unredacted report to them before its pod goes. `reports.volume.retentionDays` removes old runs from the volume; a lifecycle rule does that for a bucket. See [Reports](runner.md#reports).
- `status.reports` on an ExperimentApproval, and on the Experiment's `lastRun`, says where the report is.
- `tremor config check` prints where reports go, and warns when a bucket has no credentials.

**Changed behaviour**

- None until you set `reports`. Once set, a run is refused before its fault starts if a store cannot take a report.

## Owner and API group in the Helm chart

**New**

- The chart takes `owner` and `apiGroup` values, or reads them from `config.toolConfig`. It renders the CRDs and RBAC in the resolved group, sets `TREMOR_API_GROUP` and `TREMOR_OWNER` on the runner and writes both into the tool config for the Jobs.

**Changed behaviour**

- A values file and a tool config that set `owner` or `apiGroup` to different things are refused. Set it in one place.
- An invalid owner or group (not lower-case, no dot, a Kubernetes-reserved suffix, too long) fails the install.

## Configurable API group and owner

**New**

- `owner` in the tool config, or `$TREMOR_OWNER`, names the GitHub owner of your copy. The API group defaults from it, as `tremor.<owner>.github.io`. Upstream's owner is written once, as `DEFAULT_OWNER` in `src/tremor/project.py`. See [Setting the owner](fork-guide.md#setting-the-owner).
- The API group of `Experiment` and `ExperimentApproval` is a setting. `$TREMOR_API_GROUP` wins, else `apiGroup` in the tool config, else the group derived from the owner. Set it once, before installing the CRDs. See [Choosing the API group](fork-guide.md#choosing-the-api-group).
- `tremor manifests` regenerates every file that names the group: `deploy/crds/`, the chart's `files/crds/` and the examples. `--experiments DIR` also moves the fork's own experiment files. `--check` changes nothing and exits 1 if a file is stale. `make crds` runs it.
- The run workflow templates in `examples/github/` install Tremor from the `TREMOR_SOURCE` repository variable, else from `tremor` under the running repository's owner. Copy the new lines into your run repository's workflow.
- `tremor config check` prints the effective owner and group and where each came from, and warns when `$TREMOR_API_GROUP` overrides a different `apiGroup`.
- `tremor convert FILE` also moves a resource from another group to the configured one, keeping comments.
- The runner checks at start-up that the cluster serves its group, and stops with a clear message if not. It passes its group to each run Job as `TREMOR_API_GROUP`.

**Changed behaviour**

- A fork no longer edits `src/tremor/resources.py` to change the group. Set `owner` or `apiGroup` in `config/tremor.yaml`, run `tremor manifests`, and drop the commit that changed `GROUP`.
- A resource whose `apiVersion` names another group is refused with a message naming both groups, rather than as an unknown `apiVersion`.
- `GROUP`, `API_VERSION` and `LABEL_PREFIX` in `tremor.resources` are gone. Use `api_group()`, `api_version()` and `label_prefix()`.
- A test fails if the group or the owner is written literally anywhere outside its default and the generated files.

## Helm chart

**New**

- `deploy/helm/tremor/` installs the runner, the CRDs, both service accounts, their Roles, one ClusterRole per fault type, NetworkPolicies and a policy guarding the tool config. See its README.
- `config/helm-values.example.yaml` is the template for the fork's `config/helm-values.yaml`.
- `make crds` regenerates the CRDs in `deploy/crds/` and in the chart, now through `tremor manifests`.

**Changed behaviour**

- `deploy/runner/` is removed. Install with the chart, or `helm template` it for plain manifests. If you applied `deploy/runner/` by hand, uninstall those objects first: the chart creates objects with the same names.
- No fault is granted by default. List the namespaces for pod faults and enable node faults one by one in the values. The old example RoleBinding for `tremor-demo` is gone.
- Run Jobs may reach only DNS and the Kubernetes API until you add egress rules for their probes, sinks and trackers (`networkPolicy.job.extraEgress`).
- The chart has no default image. Set `image.repository` and `image.digest` to the image your fork's workflow published.

## Experiments as resources and the in-cluster runner

**New**

- Experiments can be Kubernetes resources: `apiVersion: <group>/v1alpha1`, `kind: Experiment`, the experiment body under `spec`. Flux or Argo CD can deliver them. Approvals are `ExperimentApproval` resources. CRDs are in `deploy/crds/`. Upstream's default group belongs to the upstream project, so anyone who reuses Tremor sets their own; see [Configurable API group and owner](#configurable-api-group-and-owner).
- `tremor convert FILE` rewrites an old `tremor/v1alpha1` file as a resource. `--in-place` overwrites it. YAML comments are not kept.
- `tremor approve --as-resource` prints an `ExperimentApproval` for a resource, to commit where reviewers merge.
- `tremor crds` prints the CRDs. `--write DIR` writes them. `tremor manifests` now refreshes them with every other group-dependent file.
- `tremor runner` runs the in-cluster runner. It starts one Job per approved run. `tremor run-resource` is the Job's entrypoint. It checks the approval again before injecting. Manifests were in `deploy/runner/` (replaced by the Helm chart).
- Pods authenticate with their service account. The kubeconfig is not read in a pod. `in-cluster` is the context name for that cluster.
- `runner:` section in the tool config. See `config/tremor.example.yaml`.

**Changed behaviour**

- Old `tremor/v1alpha1` files still validate and run. `tremor validate` prints how to convert them.
- `metadata.description` moves to `spec.description` in resources, because Kubernetes drops unknown metadata fields.
- The runner needs a Role, the leader Lease and the ledger ConfigMaps. The Helm chart now creates these.

## Runner image

**New**

- `.github/workflows/image.yml` builds a distroless runner image with melange and apko on Wolfi on every push and pull request, and publishes it from the default branch and `v*` tags to `ghcr.io/<owner>/tremor-runner`, signed keyless with cosign and with SPDX SBOMs attached. Enable GitHub Actions in the fork to get it. See [Runner image](../README.md#runner-image).
- `python -m tremor` runs the CLI. The image uses it as its entrypoint.
- `image/` holds the apko config, the melange recipes generated from `uv.lock`, the image checks and the size budget. It is upstream-owned.

**Changed behaviour**

- After changing `uv.lock`, run `uv run python -m image.recipes --write` and commit the result. CI fails while the recipes are stale.

## Fault ledger and `tremor recover`

**New**

- Before a real injection, `tremor run` writes a fault ledger entry (a ConfigMap named `tremor-fault-<run id>`) in the target cluster, and deletes it after a successful restore. See [Fault ledger and recovery](../README.md#fault-ledger-and-recovery).
- `tremor recover` undoes faults left by runs that were killed before they could restore.
- `ledger.namespace` in the tool config sets the ledger's namespace. `$TREMOR_LEDGER_NAMESPACE` and `--ledger-namespace` override it. Unset, it is the runner pod's namespace, else `default`.
- `report.json` has two new fields, `runId` and `ledger`.

**Changed behaviour**

- Every real `tremor run` now needs `get`, `list`, `create`, `patch` and `delete` on `configmaps` in the ledger namespace. Without them the run stops before it touches the cluster. Dry runs do not need them.
- `tremor run` refuses to start while the ledger holds a fault from an earlier run that was never undone. Run `tremor recover` first.
- Nodes cordoned by Tremor carry a new `tremor/run-id` annotation, and Chaos Mesh objects a `tremor.dev/run-id` label.

## Fork config model and `tremor config check`

**New**

- The tool config holds every organisation setting. New sections: `sinks` (webhook, incident.io, PagerDuty, Komodor), `trackers` (GitHub or Jira) and `approvals.approvers`. See `config/tremor.example.yaml` and the [fork guide](fork-guide.md).
- `tremor config check [PATH] [--json] [--strict]` validates the config offline and lists the credential variables it needs, without printing their values.
- `tremor run --no-config-sinks` skips the configured sinks for one run.

**Changed behaviour**

- `tremor run` now reads the tool config on every run, not only for node and control-plane faults. A config file that is invalid or writable by other users now stops every run, with a pointer to `tremor config check`. Before, it stopped only node and control-plane runs.
- Sinks in the config are used by every `tremor run` that does not override them with a flag. A configured sink whose credential variable is unset stops the run before it touches the cluster, as the matching flag always did.
- `tremor track`, `tremor status` and `tremor verify` no longer require `--repo` or `--jira-project` when `trackers` is set. Without either, they exit 2 with a message instead of an argument error.
- When `approvals.approvers` is set, `tremor approve --by NAME` refuses a name not on the list, and `tremor run --approved` refuses an approval record by someone no longer on it. Names match without regard to case. An empty list allows anyone, as before. This limits who an approval may name. It does not prove who ran the command.
- `tremor github-run start` falls back to `allowedContexts` and `approvals.approvers` in the tool config when neither the flag nor the environment variable is set.
- A config file that is group- or world-writable is accepted when it sits on a read-only mount, such as a ConfigMap volume.

**Stricter than the flags**

- URLs in `sinks` must be https with no user name, password or token parameter in them. The `--sink` flag does not refuse token parameters; the config does, because the file is kept in git.
