# Manifest

Every file that stays in this repository, with its purpose. Add, move or remove the row in the same change as the file ([rules](../AGENTS.md)). `tmp/` is ignored and never listed.

Start here: [scope](PRD.md), [architecture](ARCHITECTURE.md), [runbook](RUNBOOK.md), [status](STATUS.md).

## Root

| File | Purpose |
| --- | --- |
| [.gitignore](../.gitignore) | What git ignores, including the `tmp/` scratch folder |
| [AGENTS.md](../AGENTS.md) | Rules that coding agents load: workspace hygiene, documentation and code |
| [CONTRIBUTING.md](../CONTRIBUTING.md) | How to set up, test and propose a change |
| [LICENSE](../LICENSE) | Apache License 2.0 |
| [Makefile](../Makefile) | Checks, builds and kind end-to-end targets |
| [README.md](../README.md) | What Tremor is, and the reference for every feature |
| [SECURITY.md](../SECURITY.md) | How to report a vulnerability privately |
| [attack-backlog-scope.yaml](../attack-backlog-scope.yaml) | ARTEXXETRA issues reviewed out of the backlog sync |
| [pyproject.toml](../pyproject.toml) | Python package, dependencies and tool settings |
| [uv.lock](../uv.lock) | Locked Python dependencies |

## `.github/`

| File | Purpose |
| --- | --- |
| [.github/ISSUE_TEMPLATE/bug.yml](../.github/ISSUE_TEMPLATE/bug.yml) | Something did not work, or did not do what the documentation says |
| [.github/ISSUE_TEMPLATE/feedback.yml](../.github/ISSUE_TEMPLATE/feedback.yml) | First impressions, missing features, questions, or how it went on your cluster |
| [.github/workflows/attack-backlog-sync.yml](../.github/workflows/attack-backlog-sync.yml) | Logs new ARTEXXETRA backlog items as issues on a schedule |
| [.github/workflows/attack-kind.yml](../.github/workflows/attack-kind.yml) | Attack isolation tests on kind with an enforcing network plugin |
| [.github/workflows/chart-kind.yml](../.github/workflows/chart-kind.yml) | Installs the Helm chart on kind with the built images and runs experiments |
| [.github/workflows/ci.yml](../.github/workflows/ci.yml) | Lint, types, unit tests, console, Go runner and kind end-to-end tests |
| [.github/workflows/image.yml](../.github/workflows/image.yml) | Builds, checks, signs and publishes the runner images |

## `config/`

| File | Purpose |
| --- | --- |
| [config/helm-values.example.yaml](../config/helm-values.example.yaml) | Helm values for your fork's Tremor install |
| [config/tremor.example.yaml](../config/tremor.example.yaml) | Tremor tool config: every organisation setting in one file |

## `console/`

| File | Purpose |
| --- | --- |
| [console/README.md](../console/README.md) | Tremor console |

## `console/app/`

| File | Purpose |
| --- | --- |
| [console/app/.gitignore](../console/app/.gitignore) | Keeps dependencies out of git |
| [console/app/index.html](../console/app/index.html) | The page the console loads |
| [console/app/package-lock.json](../console/app/package-lock.json) | Locked console dependencies |
| [console/app/package.json](../console/app/package.json) | Console dependencies and scripts |
| [console/app/tsconfig.json](../console/app/tsconfig.json) | TypeScript settings |
| [console/app/vite.config.ts](../console/app/vite.config.ts) | Build and test settings |

## `console/app/src/`

| File | Purpose |
| --- | --- |
| [console/app/src/App.test.tsx](../console/app/src/App.test.tsx) | Tests of the pages |
| [console/app/src/App.tsx](../console/app/src/App.tsx) | Shell and routing of pages |
| [console/app/src/Approvals.test.tsx](../console/app/src/Approvals.test.tsx) | Tests of approving |
| [console/app/src/Approvals.tsx](../console/app/src/Approvals.tsx) | Approving experiments |
| [console/app/src/Events.tsx](../console/app/src/Events.tsx) | Event timeline of a run |
| [console/app/src/ExperimentPage.tsx](../console/app/src/ExperimentPage.tsx) | One experiment |
| [console/app/src/Experiments.tsx](../console/app/src/Experiments.tsx) | Experiment list |
| [console/app/src/FindingPage.tsx](../console/app/src/FindingPage.tsx) | One finding |
| [console/app/src/Findings.tsx](../console/app/src/Findings.tsx) | Finding list |
| [console/app/src/Insights.tsx](../console/app/src/Insights.tsx) | What to do next |
| [console/app/src/RunPage.tsx](../console/app/src/RunPage.tsx) | One run |
| [console/app/src/RunTable.tsx](../console/app/src/RunTable.tsx) | Table of runs |
| [console/app/src/Runs.tsx](../console/app/src/Runs.tsx) | Run list |
| [console/app/src/Seismograph.tsx](../console/app/src/Seismograph.tsx) | Probe results over time |
| [console/app/src/Settings.tsx](../console/app/src/Settings.tsx) | Display settings |
| [console/app/src/SignIn.tsx](../console/app/src/SignIn.tsx) | Sign-in page |
| [console/app/src/api.ts](../console/app/src/api.ts) | What the console server answers |
| [console/app/src/data.test.ts](../console/app/src/data.test.ts) | Tests of data handling |
| [console/app/src/fixtures.ts](../console/app/src/fixtures.ts) | Server answers used by the tests |
| [console/app/src/fonts.css](../console/app/src/fonts.css) | Font faces |
| [console/app/src/format.ts](../console/app/src/format.ts) | Formatting of times and values |
| [console/app/src/icon.svg](../console/app/src/icon.svg) | Console icon |
| [console/app/src/insights.ts](../console/app/src/insights.ts) | Fixed rules that suggest what to do next |
| [console/app/src/main.tsx](../console/app/src/main.tsx) | Entry point |
| [console/app/src/parts.tsx](../console/app/src/parts.tsx) | Shared components |
| [console/app/src/routes.ts](../console/app/src/routes.ts) | Page addresses |
| [console/app/src/theme.ts](../console/app/src/theme.ts) | Colours and type, light and dark |
| [console/app/src/useLoad.ts](../console/app/src/useLoad.ts) | Data loading hook |
| [console/app/src/useMe.ts](../console/app/src/useMe.ts) | Signed-in user hook |
| [console/app/src/useRuns.tsx](../console/app/src/useRuns.tsx) | Run data hook |

## `console/previews/`

| File | Purpose |
| --- | --- |
| [console/previews/experiment-dark.png](../console/previews/experiment-dark.png) | Screenshot of an experiment, demo data |
| [console/previews/experiments-light.png](../console/previews/experiments-light.png) | Screenshot of the experiment list, demo data |
| [console/previews/insights-light.png](../console/previews/insights-light.png) | Screenshot of insights, demo data |
| [console/previews/run-light.png](../console/previews/run-light.png) | Screenshot of a run, demo data |

## `console/previews/local-run/`

| File | Purpose |
| --- | --- |
| [console/previews/local-run/01-experiments.png](../console/previews/local-run/01-experiments.png) | Screenshot from a real kind run: experiments |
| [console/previews/local-run/02-run.png](../console/previews/local-run/02-run.png) | Screenshot from a real kind run: one run |
| [console/previews/local-run/03-findings.png](../console/previews/local-run/03-findings.png) | Screenshot from a real kind run: findings |
| [console/previews/local-run/04-insights.png](../console/previews/local-run/04-insights.png) | Screenshot from a real kind run: insights |
| [console/previews/local-run/05-finding.png](../console/previews/local-run/05-finding.png) | Screenshot from a real kind run: one finding |
| [console/previews/local-run/06-runs.png](../console/previews/local-run/06-runs.png) | Screenshot from a real kind run: runs |

## `deploy/crds/`

| File | Purpose |
| --- | --- |
| [deploy/crds/experimentapprovals.yaml](../deploy/crds/experimentapprovals.yaml) | Generated `ExperimentApproval` CRD for kubectl |
| [deploy/crds/experimentrunrequests.yaml](../deploy/crds/experimentrunrequests.yaml) | Generated `ExperimentRunRequest` CRD for kubectl |
| [deploy/crds/experiments.yaml](../deploy/crds/experiments.yaml) | Generated `Experiment` CRD for kubectl |

## `deploy/helm/tremor/`

| File | Purpose |
| --- | --- |
| [deploy/helm/tremor/.helmignore](../deploy/helm/tremor/.helmignore) | Files left out of the chart package |
| [deploy/helm/tremor/Chart.yaml](../deploy/helm/tremor/Chart.yaml) | Chart name and version |
| [deploy/helm/tremor/README.md](../deploy/helm/tremor/README.md) | Tremor Helm chart |
| [deploy/helm/tremor/values.schema.json](../deploy/helm/tremor/values.schema.json) | What chart values are accepted |
| [deploy/helm/tremor/values.yaml](../deploy/helm/tremor/values.yaml) | Tremor chart values |

## `deploy/helm/tremor/files/crds/`

| File | Purpose |
| --- | --- |
| [deploy/helm/tremor/files/crds/experimentapprovals.yaml](../deploy/helm/tremor/files/crds/experimentapprovals.yaml) | Generated `ExperimentApproval` CRD for the chart |
| [deploy/helm/tremor/files/crds/experimentrunrequests.yaml](../deploy/helm/tremor/files/crds/experimentrunrequests.yaml) | Generated `ExperimentRunRequest` CRD for the chart |
| [deploy/helm/tremor/files/crds/experiments.yaml](../deploy/helm/tremor/files/crds/experiments.yaml) | Generated `Experiment` CRD for the chart |

## `deploy/helm/tremor/templates/`

| File | Purpose |
| --- | --- |
| [deploy/helm/tremor/templates/_helpers.tpl](../deploy/helm/tremor/templates/_helpers.tpl) | Shared naming helpers |
| [deploy/helm/tremor/templates/configguard.yaml](../deploy/helm/tremor/templates/configguard.yaml) | Policy that protects the tool config and kill switch |
| [deploy/helm/tremor/templates/configmap.yaml](../deploy/helm/tremor/templates/configmap.yaml) | Tool config ConfigMap |
| [deploy/helm/tremor/templates/console.yaml](../deploy/helm/tremor/templates/console.yaml) | Optional console pod |
| [deploy/helm/tremor/templates/crds.yaml](../deploy/helm/tremor/templates/crds.yaml) | Installs the CRDs |
| [deploy/helm/tremor/templates/faults.yaml](../deploy/helm/tremor/templates/faults.yaml) | One ClusterRole per fault type and their bindings |
| [deploy/helm/tremor/templates/guardrails.yaml](../deploy/helm/tremor/templates/guardrails.yaml) | Admission policies that limit Tremor's own accounts |
| [deploy/helm/tremor/templates/mcp.yaml](../deploy/helm/tremor/templates/mcp.yaml) | Optional MCP pod |
| [deploy/helm/tremor/templates/networkpolicy.yaml](../deploy/helm/tremor/templates/networkpolicy.yaml) | NetworkPolicies for runner, Jobs and pods |
| [deploy/helm/tremor/templates/probes.yaml](../deploy/helm/tremor/templates/probes.yaml) | Read rights for Kubernetes probes |
| [deploy/helm/tremor/templates/rbac.yaml](../deploy/helm/tremor/templates/rbac.yaml) | Roles of the runner and Jobs |
| [deploy/helm/tremor/templates/runner.yaml](../deploy/helm/tremor/templates/runner.yaml) | Runner Deployment |
| [deploy/helm/tremor/templates/serviceaccounts.yaml](../deploy/helm/tremor/templates/serviceaccounts.yaml) | Service accounts |
| [deploy/helm/tremor/templates/steadybit.yaml](../deploy/helm/tremor/templates/steadybit.yaml) | Optional Steadybit extension |

## `docs/`

| File | Purpose |
| --- | --- |
| [docs/ARCHITECTURE.md](ARCHITECTURE.md) | Tech stack, components and data models |
| [docs/MANIFEST.md](MANIFEST.md) | This registry of every file |
| [docs/PRD.md](PRD.md) | Product scope and features |
| [docs/RUNBOOK.md](RUNBOOK.md) | How to run, test and use the tool |
| [docs/STATUS.md](STATUS.md) | Session changelog and next steps |
| [docs/api-server-loss.md](api-server-loss.md) | Losing the API server |
| [docs/approvals.md](approvals.md) | Approvals |
| [docs/azure-chaos-studio.md](azure-chaos-studio.md) | Azure Chaos Studio |
| [docs/console.md](console.md) | The console |
| [docs/fork-guide.md](fork-guide.md) | Running Tremor from a fork |
| [docs/go-runner.md](go-runner.md) | The Go runner |
| [docs/gremlin.md](gremlin.md) | Gremlin Health Checks |
| [docs/krkn-ai.md](krkn-ai.md) | Krkn-AI |
| [docs/kube-monkey.md](kube-monkey.md) | Moving from kube-monkey |
| [docs/litmus.md](litmus.md) | Faults through LitmusChaos |
| [docs/live-tests.md](live-tests.md) | Live platform and vendor tests |
| [docs/platform-steps.md](platform-steps.md) | Steps for Harness, Chaos Mesh and LitmusChaos |
| [docs/resolve-ai.md](resolve-ai.md) | Resolve AI |
| [docs/run-requests.md](run-requests.md) | Run requests |
| [docs/runner.md](runner.md) | In-cluster runner |
| [docs/starters.md](starters.md) | Starter experiments |
| [docs/steadybit.md](steadybit.md) | Steadybit |
| [docs/telemetry.md](telemetry.md) | Telemetry |
| [docs/upgrade-notes.md](upgrade-notes.md) | Upgrade notes |
| [docs/verdict-endpoint.md](verdict-endpoint.md) | Verdict endpoint |

## `docs/brand/`

| File | Purpose |
| --- | --- |
| [docs/brand/tremor-banner.svg](brand/tremor-banner.svg) | Banner for the README files |

## `docs/diagrams/`

| File | Purpose |
| --- | --- |
| [docs/diagrams/findings-loop.svg](diagrams/findings-loop.svg) | Diagram of the findings loop |
| [docs/diagrams/tremor-architecture.svg](diagrams/tremor-architecture.svg) | Architecture diagram |

## `examples/azure/`

| File | Purpose |
| --- | --- |
| [examples/azure/zone-outage.tremor.yaml](../examples/azure/zone-outage.tremor.yaml) | Azure Chaos Studio injects the fault |

## `examples/github/`

| File | Purpose |
| --- | --- |
| [examples/github/tremor-run-on-label.yml](../examples/github/tremor-run-on-label.yml) | Tremor GitHub-hosted run, label gate |
| [examples/github/tremor-run.yml](../examples/github/tremor-run.yml) | Tremor GitHub-hosted run |

## `examples/gremlin/`

| File | Purpose |
| --- | --- |
| [examples/gremlin/watch-cache-outage.tremor.yaml](../examples/gremlin/watch-cache-outage.tremor.yaml) | Gremlin cuts the app off from its cache and Tremor only watches |

## `examples/kind/`

| File | Purpose |
| --- | --- |
| [examples/kind/cluster.yaml](../examples/kind/cluster.yaml) | Kind cluster for the examples |
| [examples/kind/demo-app.yaml](../examples/kind/demo-app.yaml) | Demo workloads for the examples |
| [examples/kind/demo-kubernetes-probes.tremor.yaml](../examples/kind/demo-kubernetes-probes.tremor.yaml) | Delete one of three demo pods and judge the result by what Kubernetes reports |
| [examples/kind/demo-percent.tremor.yaml](../examples/kind/demo-percent.tremor.yaml) | Delete a third of the demo Deployment's pods, but never one labelled chaos=never |
| [examples/kind/demo-pod-delete.tremor.yaml](../examples/kind/demo-pod-delete.tremor.yaml) | Delete one of three demo pods and check the service keeps answering |
| [examples/kind/demo-rollout-restart.tremor.yaml](../examples/kind/demo-rollout-restart.tremor.yaml) | Restart the demo Deployment's rollout and check it keeps answering throughout |
| [examples/kind/demo-scale-down.tremor.yaml](../examples/kind/demo-scale-down.tremor.yaml) | Scale the demo Deployment from three replicas to one and check it keeps answering |
| [examples/kind/fragile-pod-delete.tremor.yaml](../examples/kind/fragile-pod-delete.tremor.yaml) | Delete the only pod of a single-replica app |

## `examples/kind/control-plane/`

| File | Purpose |
| --- | --- |
| [examples/kind/control-plane/stop-controller-manager.tremor.yaml](../examples/kind/control-plane/stop-controller-manager.tremor.yaml) | Stop kube-controller-manager on the kind control plane and check the demo keeps answering |
| [examples/kind/control-plane/stop-scheduler.tremor.yaml](../examples/kind/control-plane/stop-scheduler.tremor.yaml) | Stop kube-scheduler on the kind control plane and check the demo keeps answering |
| [examples/kind/control-plane/tool-config.yaml](../examples/kind/control-plane/tool-config.yaml) | Example tool config for the kind control-plane fault examples |

## `examples/kind/envoy-gateway/`

| File | Purpose |
| --- | --- |
| [examples/kind/envoy-gateway/abort.tremor.yaml](../examples/kind/envoy-gateway/abort.tremor.yaml) | Answer one request in five with a 503 in the gateway |
| [examples/kind/envoy-gateway/app.yaml](../examples/kind/envoy-gateway/app.yaml) | A shop behind Envoy Gateway, for the http-delay and http-abort examples |
| [examples/kind/envoy-gateway/delay.tremor.yaml](../examples/kind/envoy-gateway/delay.tremor.yaml) | Hold every request to the shop back for 500ms in the gateway |

## `examples/kind/istio/`

| File | Purpose |
| --- | --- |
| [examples/kind/istio/abort.tremor.yaml](../examples/kind/istio/abort.tremor.yaml) | Answer one request to checkout in five with a 503 in the mesh |
| [examples/kind/istio/app.yaml](../examples/kind/istio/app.yaml) | Two services in an Istio mesh, for the http-delay and http-abort examples |
| [examples/kind/istio/delay.tremor.yaml](../examples/kind/istio/delay.tremor.yaml) | Hold every request to checkout back for 500ms in the mesh |

## `examples/kind/litmus/`

| File | Purpose |
| --- | --- |
| [examples/kind/litmus/account.yaml](../examples/kind/litmus/account.yaml) | What LitmusChaos's own pods run as when Tremor starts them (litmus.serviceAccount in the tool config), for a laptop |
| [examples/kind/litmus/bandwidth.yaml](../examples/kind/litmus/bandwidth.yaml) | The ChaosExperiment behind network-bandwidth |

## `examples/kind/network/`

| File | Purpose |
| --- | --- |
| [examples/kind/network/api-server.tremor.yaml](../examples/kind/network/api-server.tremor.yaml) | Cut the demo pods off from the Kubernetes API server |
| [examples/kind/network/bandwidth.tremor.yaml](../examples/kind/network/bandwidth.tremor.yaml) | Cap what the single-replica app can send at 1 megabit per second |
| [examples/kind/network/latency.tremor.yaml](../examples/kind/network/latency.tremor.yaml) | Add 300ms to every packet the single-replica app sends |
| [examples/kind/network/loss.tremor.yaml](../examples/kind/network/loss.tremor.yaml) | Drop one packet in ten of those the single-replica app sends |
| [examples/kind/network/partition.tremor.yaml](../examples/kind/network/partition.tremor.yaml) | Cut all traffic between the demo app and the app it could depend on |

## `examples/kind/nodes/`

| File | Purpose |
| --- | --- |
| [examples/kind/nodes/app.yaml](../examples/kind/nodes/app.yaml) | Workload for the node fault examples |
| [examples/kind/nodes/cluster.yaml](../examples/kind/nodes/cluster.yaml) | Kind cluster for node faults: one control plane and two workers |
| [examples/kind/nodes/cordon-worker.tremor.yaml](../examples/kind/nodes/cordon-worker.tremor.yaml) | Cordon one worker; running pods stay put |
| [examples/kind/nodes/drain-worker.tremor.yaml](../examples/kind/nodes/drain-worker.tremor.yaml) | Drain one worker and check the service keeps answering |
| [examples/kind/nodes/runtime-outage-worker.tremor.yaml](../examples/kind/nodes/runtime-outage-worker.tremor.yaml) | Stop containerd on one worker; its running containers keep serving |
| [examples/kind/nodes/tool-config.yaml](../examples/kind/nodes/tool-config.yaml) | Example tool config for the kind node fault examples |

## `examples/kind/pods/`

| File | Purpose |
| --- | --- |
| [examples/kind/pods/container-kill.tremor.yaml](../examples/kind/pods/container-kill.tremor.yaml) | Kill the web container in one of the demo app's three pods |
| [examples/kind/pods/cpu-stress.tremor.yaml](../examples/kind/pods/cpu-stress.tremor.yaml) | Keep one core 80% busy inside the single-replica app's container |
| [examples/kind/pods/memory-stress.tremor.yaml](../examples/kind/pods/memory-stress.tremor.yaml) | Hold 24MiB of the single-replica app's 64MiB memory limit |

## `examples/kind/toxiproxy/`

| File | Purpose |
| --- | --- |
| [examples/kind/toxiproxy/app.yaml](../examples/kind/toxiproxy/app.yaml) | A shop that is reached only through Toxiproxy, for the TCP fault examples |
| [examples/kind/toxiproxy/latency.tremor.yaml](../examples/kind/toxiproxy/latency.tremor.yaml) | Hold everything the shop sends back for 500ms on the way through Toxiproxy |
| [examples/kind/toxiproxy/reset.tremor.yaml](../examples/kind/toxiproxy/reset.tremor.yaml) | Reset one connection in five to the shop, in Toxiproxy |

## `examples/krkn-ai/`

| File | Purpose |
| --- | --- |
| [examples/krkn-ai/krkn-ai.yaml](../examples/krkn-ai/krkn-ai.yaml) | The parts of a Krkn-AI config that concern Tremor |
| [examples/krkn-ai/watch-search.tremor.yaml](../examples/krkn-ai/watch-search.tremor.yaml) | Krkn-AI searches for the faults that hurt the demo app most, and Tremor only watches |

## `examples/runner/`

| File | Purpose |
| --- | --- |
| [examples/runner/namespace.yaml](../examples/runner/namespace.yaml) | A namespace that enforces Pod Security "restricted" for the runner |
| [examples/runner/pod.yaml](../examples/runner/pod.yaml) | The security context the runner image is built for |

## `examples/steps/chaos-mesh/`

| File | Purpose |
| --- | --- |
| [examples/steps/chaos-mesh/account.yaml](../examples/steps/chaos-mesh/account.yaml) | What the step in workflow.yaml runs as |
| [examples/steps/chaos-mesh/workflow.yaml](../examples/steps/chaos-mesh/workflow.yaml) | A Chaos Mesh Workflow with a Tremor run as one of its steps |

## `examples/steps/litmus/`

| File | Purpose |
| --- | --- |
| [examples/steps/litmus/account.yaml](../examples/steps/litmus/account.yaml) | What the ChaosEngine in engine.yaml runs as: LitmusChaos's own runner pod and the step it starts |
| [examples/steps/litmus/engine.yaml](../examples/steps/litmus/engine.yaml) | Runs one Experiment |
| [examples/steps/litmus/experiment.yaml](../examples/steps/litmus/experiment.yaml) | A LitmusChaos fault that is a Tremor run |

## `hack/`

| File | Purpose |
| --- | --- |
| [hack/attack-trial/attack-trial.sh](../hack/attack-trial/attack-trial.sh) | Runs every built-in Tremor attack step on a real Kubernetes with ARTEXXETRA watching, and marks each one noticed or missed |
| [hack/kind-attack.yaml](../hack/kind-attack.yaml) | A kind cluster whose network plugin enforces NetworkPolicy. kindnet does not, so the default cluster would pass a deny-all policy for the … |

## `image/`

| File | Purpose |
| --- | --- |
| [image/__init__.py](../image/__init__.py) | Build tooling for the runner image |
| [image/apko.yaml](../image/apko.yaml) | The Tremor runner image: the Wolfi Python runtime and Tremor, nothing else |
| [image/budget.json](../image/budget.json) | Size budget of the runner image |
| [image/inspect_image.py](../image/inspect_image.py) | Check a built runner image before it is published |
| [image/recipes.py](../image/recipes.py) | Generate melange recipes for the runner image from uv.lock |

## `image/melange/`

| File | Purpose |
| --- | --- |
| [image/melange/tremor.yaml](../image/melange/tremor.yaml) | Generated build recipe for Tremor itself |

## `image/melange/deps/`

| File | Purpose |
| --- | --- |
| [image/melange/deps/tremor-py-annotated-types.yaml](../image/melange/deps/tremor-py-annotated-types.yaml) | Generated build recipe for annotated-types |
| [image/melange/deps/tremor-py-certifi.yaml](../image/melange/deps/tremor-py-certifi.yaml) | Generated build recipe for certifi |
| [image/melange/deps/tremor-py-cffi.yaml](../image/melange/deps/tremor-py-cffi.yaml) | Generated build recipe for cffi |
| [image/melange/deps/tremor-py-charset-normalizer.yaml](../image/melange/deps/tremor-py-charset-normalizer.yaml) | Generated build recipe for charset-normalizer |
| [image/melange/deps/tremor-py-cryptography.yaml](../image/melange/deps/tremor-py-cryptography.yaml) | Generated build recipe for cryptography |
| [image/melange/deps/tremor-py-durationpy.yaml](../image/melange/deps/tremor-py-durationpy.yaml) | Generated build recipe for durationpy |
| [image/melange/deps/tremor-py-idna.yaml](../image/melange/deps/tremor-py-idna.yaml) | Generated build recipe for idna |
| [image/melange/deps/tremor-py-kubernetes.yaml](../image/melange/deps/tremor-py-kubernetes.yaml) | Generated build recipe for kubernetes |
| [image/melange/deps/tremor-py-oauthlib.yaml](../image/melange/deps/tremor-py-oauthlib.yaml) | Generated build recipe for oauthlib |
| [image/melange/deps/tremor-py-pydantic-core.yaml](../image/melange/deps/tremor-py-pydantic-core.yaml) | Generated build recipe for pydantic-core |
| [image/melange/deps/tremor-py-pydantic.yaml](../image/melange/deps/tremor-py-pydantic.yaml) | Generated build recipe for pydantic |
| [image/melange/deps/tremor-py-pyjwt.yaml](../image/melange/deps/tremor-py-pyjwt.yaml) | Generated build recipe for pyjwt |
| [image/melange/deps/tremor-py-python-dateutil.yaml](../image/melange/deps/tremor-py-python-dateutil.yaml) | Generated build recipe for python-dateutil |
| [image/melange/deps/tremor-py-pyyaml.yaml](../image/melange/deps/tremor-py-pyyaml.yaml) | Generated build recipe for pyyaml |
| [image/melange/deps/tremor-py-requests-oauthlib.yaml](../image/melange/deps/tremor-py-requests-oauthlib.yaml) | Generated build recipe for requests-oauthlib |
| [image/melange/deps/tremor-py-requests.yaml](../image/melange/deps/tremor-py-requests.yaml) | Generated build recipe for requests |
| [image/melange/deps/tremor-py-typing-extensions.yaml](../image/melange/deps/tremor-py-typing-extensions.yaml) | Generated build recipe for typing-extensions |
| [image/melange/deps/tremor-py-typing-inspection.yaml](../image/melange/deps/tremor-py-typing-inspection.yaml) | Generated build recipe for typing-inspection |
| [image/melange/deps/tremor-py-tzdata.yaml](../image/melange/deps/tremor-py-tzdata.yaml) | Generated build recipe for tzdata |
| [image/melange/deps/tremor-py-urllib3.yaml](../image/melange/deps/tremor-py-urllib3.yaml) | Generated build recipe for urllib3 |
| [image/melange/deps/tremor-py-websocket-client.yaml](../image/melange/deps/tremor-py-websocket-client.yaml) | Generated build recipe for websocket-client |

## `image/runner-go/`

| File | Purpose |
| --- | --- |
| [image/runner-go/apko.yaml](../image/runner-go/apko.yaml) | The Go runner image: one static binary and the certificate bundle |
| [image/runner-go/budget.json](../image/runner-go/budget.json) | Size budget of the Go runner image |
| [image/runner-go/melange.yaml](../image/runner-go/melange.yaml) | The Go runner's one binary, built from runner-go/ in this repository: melange build image/runner-go/melange.yaml --source-dir runner-go ... … |

## `runner-go/`

| File | Purpose |
| --- | --- |
| [runner-go/go.mod](../runner-go/go.mod) | Go module and dependencies |
| [runner-go/go.sum](../runner-go/go.sum) | Checksums of the Go dependencies |

## `runner-go/cmd/parity/`

| File | Purpose |
| --- | --- |
| [runner-go/cmd/parity/main.go](../runner-go/cmd/parity/main.go) | Command parity lets the Python unit tests call this module |

## `runner-go/cmd/tremor-runner/`

| File | Purpose |
| --- | --- |
| [runner-go/cmd/tremor-runner/main.go](../runner-go/cmd/tremor-runner/main.go) | Command tremor-runner is the in-cluster runner in Go |

## `runner-go/internal/cluster/`

| File | Purpose |
| --- | --- |
| [runner-go/internal/cluster/client.go](../runner-go/internal/cluster/client.go) | Package cluster is the runner's side of the Kubernetes API |
| [runner-go/internal/cluster/lease.go](../runner-go/internal/cluster/lease.go) | Reads and writes Leases |

## `runner-go/internal/config/`

| File | Purpose |
| --- | --- |
| [runner-go/internal/config/config.go](../runner-go/internal/config/config.go) | Package config reads the tool config, the part of it that the runner uses |

## `runner-go/internal/controller/`

| File | Purpose |
| --- | --- |
| [runner-go/internal/controller/controller.go](../runner-go/internal/controller/controller.go) | Package controller is the runner's reconcile pass: tremor.controller in Go |
| [runner-go/internal/controller/job.go](../runner-go/internal/controller/job.go) | Run and recovery Jobs and their pod template |
| [runner-go/internal/controller/recover.go](../runner-go/internal/controller/recover.go) | RecoverJob undoes the faults that dead runs left open |

## `runner-go/internal/ledger/`

| File | Purpose |
| --- | --- |
| [runner-go/internal/ledger/ledger.go](../runner-go/internal/ledger/ledger.go) | Package ledger reads the fault ledger: one ConfigMap for each fault that is not undone |

## `runner-go/internal/listen/`

| File | Purpose |
| --- | --- |
| [runner-go/internal/listen/listen.go](../runner-go/internal/listen/listen.go) | Package listen serves HTTP beside the runner's main work |

## `runner-go/internal/loop/`

| File | Purpose |
| --- | --- |
| [runner-go/internal/loop/loop.go](../runner-go/internal/loop/loop.go) | Package loop is the runner's life: hold the leader Lease, have the faults that dead runs left behind undone, and reconcile every few seconds |
| [runner-go/internal/loop/loop_test.go](../runner-go/internal/loop/loop_test.go) | Tests of the runner loop |

## `runner-go/internal/metrics/`

| File | Purpose |
| --- | --- |
| [runner-go/internal/metrics/metrics.go](../runner-go/internal/metrics/metrics.go) | Package metrics is the runner's Prometheus metrics: the names, labels and rules of tremor.metrics, so a dashboard or an alert works with … |

## `runner-go/internal/pyjson/`

| File | Purpose |
| --- | --- |
| [runner-go/internal/pyjson/pyjson.go](../runner-go/internal/pyjson/pyjson.go) | Package pyjson handles JSON the way the Python side of Tremor does, where the two have to produce the same bytes: spec hashes, signed … |
| [runner-go/internal/pyjson/pyjson_test.go](../runner-go/internal/pyjson/pyjson_test.go) | Tests of the Python-compatible JSON |

## `runner-go/internal/signed/`

| File | Purpose |
| --- | --- |
| [runner-go/internal/signed/approval.go](../runner-go/internal/signed/approval.go) | The bytes an approver signs |
| [runner-go/internal/signed/sshsig.go](../runner-go/internal/signed/sshsig.go) | Package signed says who really approved an experiment |

## `runner-go/internal/spec/`

| File | Purpose |
| --- | --- |
| [runner-go/internal/spec/approval.go](../runner-go/internal/spec/approval.go) | Approval shape and times |
| [runner-go/internal/spec/experiment.go](../runner-go/internal/spec/experiment.go) | Experiment shape and timing |
| [runner-go/internal/spec/rules.go](../runner-go/internal/spec/rules.go) | Rules between fields |
| [runner-go/internal/spec/schema.go](../runner-go/internal/spec/schema.go) | Package spec reads what the runner is given: Experiments, approvals and run requests |

## `runner-go/internal/spec/schemas/`

| File | Purpose |
| --- | --- |
| [runner-go/internal/spec/schemas/approval.json](../runner-go/internal/spec/schemas/approval.json) | Generated JSON Schema of an approval |
| [runner-go/internal/spec/schemas/experiment.json](../runner-go/internal/spec/schemas/experiment.json) | Generated JSON Schema of an experiment |
| [runner-go/internal/spec/schemas/run-request.json](../runner-go/internal/spec/schemas/run-request.json) | Generated JSON Schema of a run request |
| [runner-go/internal/spec/schemas/tool-config.json](../runner-go/internal/spec/schemas/tool-config.json) | Generated JSON Schema of the tool config |

## `runner-go/internal/verdict/`

| File | Purpose |
| --- | --- |
| [runner-go/internal/verdict/serve.go](../runner-go/internal/verdict/serve.go) | Serves the verdict endpoint to token holders |
| [runner-go/internal/verdict/serve_test.go](../runner-go/internal/verdict/serve_test.go) | Tests of the verdict server |
| [runner-go/internal/verdict/verdict.go](../runner-go/internal/verdict/verdict.go) | Package verdict answers GET /verdict/<experiment>, which other chaos tools poll |

## `runner-go/internal/when/`

| File | Purpose |
| --- | --- |
| [runner-go/internal/when/changewindow.go](../runner-go/internal/when/changewindow.go) | Change windows |
| [runner-go/internal/when/localtime.go](../runner-go/internal/when/localtime.go) | Package when works out times: schedules, random times and change windows |
| [runner-go/internal/when/schedule.go](../runner-go/internal/when/schedule.go) | Schedules and random times |

## `schemas/`

| File | Purpose |
| --- | --- |
| [schemas/proposal.schema.json](../schemas/proposal.schema.json) | JSON Schema of a remediation proposal |
| [schemas/report.schema.json](../schemas/report.schema.json) | JSON Schema of `report.json` |

## `scripts/`

| File | Purpose |
| --- | --- |
| [scripts/sync_attack_backlog.py](../scripts/sync_attack_backlog.py) | Log every new open ARTEXXETRA issue as a raw Tremor issue, once |

## `src/tremor/`

| File | Purpose |
| --- | --- |
| [src/tremor/__init__.py](../src/tremor/__init__.py) | Tremor: chaos experiments as code for Kubernetes |
| [src/tremor/__main__.py](../src/tremor/__main__.py) | `python -m tremor` runs the CLI |
| [src/tremor/ai_probes.py](../src/tremor/ai_probes.py) | Fixed requests for the AI app and MCP attack steps |
| [src/tremor/apigroup.py](../src/tremor/apigroup.py) | The API group of Tremor's custom resources, resolved in one place |
| [src/tremor/approval.py](../src/tremor/approval.py) | Hash-bound approval records |
| [src/tremor/attack_backlog.py](../src/tremor/attack_backlog.py) | Turn ARTEXXETRA's open issues into raw backlog entries that are safe to publish |
| [src/tremor/attack_executor.py](../src/tremor/attack_executor.py) | Runs the built-in attack steps against a decoy namespace, and records what the API said |
| [src/tremor/attack_guard.py](../src/tremor/attack_guard.py) | Checks that must pass before an attack-step experiment may run |
| [src/tremor/attack_judge.py](../src/tremor/attack_judge.py) | Reads which ARTEX detection rules noticed each attack step |
| [src/tremor/attack_probe_pod.py](../src/tremor/attack_probe_pod.py) | Runs the isolation probes as pods, so each one tries the network from where it counts |
| [src/tremor/attack_report.py](../src/tremor/attack_report.py) | Writes an attack run's record into the report directory |
| [src/tremor/attack_run.py](../src/tremor/attack_run.py) | Runs one attack experiment end to end: reads the namespace, checks the guards, writes the report |
| [src/tremor/attack_sensor.py](../src/tremor/attack_sensor.py) | Writes, but never applies, the manifests for a Tetragon sensor |
| [src/tremor/attack_setup.py](../src/tremor/attack_setup.py) | Setup for attack-step runs: the egress policy, the three identities and the network log |
| [src/tremor/background.py](../src/tremor/background.py) | Work a run must not wait for, such as telling another system what it is doing |
| [src/tremor/changewindow.py](../src/tremor/changewindow.py) | Change windows: when the tool config lets a run start |
| [src/tremor/chaos_studio.py](../src/tremor/chaos_studio.py) | Azure Chaos Studio: watch an execution, and cancel it when an abort condition trips |
| [src/tremor/cli.py](../src/tremor/cli.py) | The `tremor` command line |
| [src/tremor/cluster.py](../src/tremor/cluster.py) | Which cluster this is, whatever its kubeconfig context is called |
| [src/tremor/configcheck.py](../src/tremor/configcheck.py) | `tremor config check`: validate a tool config offline and say what is wrong |
| [src/tremor/confirm.py](../src/tremor/confirm.py) | Single-use confirmations for runs started by an agent |
| [src/tremor/controller.py](../src/tremor/controller.py) | The in-cluster runner's reconcile loop |
| [src/tremor/crds.py](../src/tremor/crds.py) | CustomResourceDefinitions for Experiment, ExperimentApproval and ExperimentRunRequest |
| [src/tremor/decoy_ai.py](../src/tremor/decoy_ai.py) | A mock AI app and mock MCP server for the AI attack steps to aim at |
| [src/tremor/decoy_firewall.py](../src/tremor/decoy_firewall.py) | A LeWAF reverse proxy in front of the decoy web target, for the firewall bypass and request handling steps |
| [src/tremor/decoy_net.py](../src/tremor/decoy_net.py) | An in-cluster listener for the network attack steps to aim at |
| [src/tremor/decoy_setup.py](../src/tremor/decoy_setup.py) | The decoy range: create it, attack inside it, and take it away again |
| [src/tremor/decoy_web.py](../src/tremor/decoy_web.py) | A harmless stand-in website for web and identity attack steps to aim at |
| [src/tremor/drafting.py](../src/tremor/drafting.py) | Agent drafting: an optional writer for the words of a tracker item |
| [src/tremor/events.py](../src/tremor/events.py) | Kubernetes Events on the objects a run targets |
| [src/tremor/external.py](../src/tremor/external.py) | What the runner asks of a tool that injects the fault itself, when it can be watched |
| [src/tremor/findings.py](../src/tremor/findings.py) | Findings: what run history shows that a person may want to act on |
| [src/tremor/fis.py](../src/tremor/fis.py) | AWS Fault Injection Service integration |
| [src/tremor/github_runs.py](../src/tremor/github_runs.py) | GitHub-hosted runs: an agent asks, a person approves in GitHub, a workflow runs |
| [src/tremor/github_runs_cli.py](../src/tremor/github_runs_cli.py) | `tremor github-run`: the steps the run workflow calls, and a read-back |
| [src/tremor/go_schemas.py](../src/tremor/go_schemas.py) | JSON Schemas of what the Go runner reads, generated from the Pydantic models |
| [src/tremor/handoff.py](../src/tremor/handoff.py) | Hand a run's full report to somewhere that outlives the run Job's pod |
| [src/tremor/https.py](../src/tremor/https.py) | HTTP servers that speak TLS and pick up a renewed certificate without a restart |
| [src/tremor/jira.py](../src/tremor/jira.py) | Jira Cloud tracker: proposed issues for findings, through the REST API v3 |
| [src/tremor/killswitch.py](../src/tremor/killswitch.py) | The kill switch: one flag that stops every Tremor run in a cluster |
| [src/tremor/krkn_ai.py](../src/tremor/krkn_ai.py) | Record each scenario of a Krkn-AI run as an observe run of its own |
| [src/tremor/kube.py](../src/tremor/kube.py) | How Tremor reaches the Kubernetes API |
| [src/tremor/kube_monkey.py](../src/tremor/kube_monkey.py) | `tremor kube-monkey`: turn kube-monkey's labels into experiments on a random schedule |
| [src/tremor/kubeprobes.py](../src/tremor/kubeprobes.py) | Kubernetes probes: one number from the API server, compared with a threshold |
| [src/tremor/lease.py](../src/tremor/lease.py) | Kubernetes Leases that keep runs apart |
| [src/tremor/ledger.py](../src/tremor/ledger.py) | The fault ledger: a durable record of every fault in progress, kept in the cluster |
| [src/tremor/lifecycle.py](../src/tremor/lifecycle.py) | Experiment lifecycle as contract states |
| [src/tremor/listen.py](../src/tremor/listen.py) | HTTP servers a pod runs beside its main work, such as the runner's endpoints |
| [src/tremor/localtime.py](../src/tremor/localtime.py) | Time zones, whole dates and wall-clock times, as config files write them |
| [src/tremor/manifests.py](../src/tremor/manifests.py) | Every checked-in file that names the API group, generated from it |
| [src/tremor/mcp_http.py](../src/tremor/mcp_http.py) | MCP over Streamable HTTP, for the read tools only |
| [src/tremor/mcp_server.py](../src/tremor/mcp_server.py) | An MCP server over stdio, written by hand with no extra dependency |
| [src/tremor/metrics.py](../src/tremor/metrics.py) | Prometheus metrics from the in-cluster runner |
| [src/tremor/net_probes.py](../src/tremor/net_probes.py) | Fixed actions for the network attack steps |
| [src/tremor/observe.py](../src/tremor/observe.py) | Observe mode: watch probes while an external tool injects a fault |
| [src/tremor/otlp.py](../src/tremor/otlp.py) | OpenTelemetry export of one run: a trace with a span per phase, and log records |
| [src/tremor/patches.py](../src/tremor/patches.py) | Unified diffs for remediation proposals: make them, check them, apply them exactly |
| [src/tremor/platform_step.py](../src/tremor/platform_step.py) | What `tremor request` does besides, when it is a step of one particular chaos platform |
| [src/tremor/platforms.py](../src/tremor/platforms.py) | Platform sinks: incident.io, PagerDuty and Komodor |
| [src/tremor/probes.py](../src/tremor/probes.py) | Steady-state probes: HTTP checks, Prometheus queries and Kubernetes API reads |
| [src/tremor/project.py](../src/tremor/project.py) | Who owns this copy of Tremor, written down once |
| [src/tremor/py.typed](../src/tremor/py.typed) | Marks the package as typed |
| [src/tremor/readback.py](../src/tremor/readback.py) | Status read-back and verification |
| [src/tremor/remediation.py](../src/tremor/remediation.py) | Remediation proposals: a finding, a diff for the workload's repository, and a sign-off |
| [src/tremor/remediation_cli.py](../src/tremor/remediation_cli.py) | `tremor remediate`: proposals, sign-off and draft PRs from the command line |
| [src/tremor/remediation_github.py](../src/tremor/remediation_github.py) | Open approved remediation proposals as draft pull requests on GitHub |
| [src/tremor/report.py](../src/tremor/report.py) | Write a run's evidence as JSON (for machines) and Markdown (for git and humans) |
| [src/tremor/request_cli.py](../src/tremor/request_cli.py) | `tremor request`: ask the in-cluster runner for a run and wait for its verdict |
| [src/tremor/resources.py](../src/tremor/resources.py) | Experiments and approvals as Kubernetes resources |
| [src/tremor/resources_cli.py](../src/tremor/resources_cli.py) | `tremor convert`, `tremor crds` and `tremor approve --as-resource` |
| [src/tremor/run_request.py](../src/tremor/run_request.py) | Runs that another tool asks for: the `ExperimentRunRequest` |
| [src/tremor/run_resource.py](../src/tremor/run_resource.py) | `tremor run-resource`: the entrypoint of a run Job |
| [src/tremor/runner.py](../src/tremor/runner.py) | Run one experiment against one engine and collect the evidence |
| [src/tremor/runner_loop.py](../src/tremor/runner_loop.py) | `tremor runner`: the long-lived Deployment that schedules approved runs |
| [src/tremor/s3.py](../src/tremor/s3.py) | Store run reports in an S3-compatible bucket, using only the standard library |
| [src/tremor/schedule.py](../src/tremor/schedule.py) | The `schedule` block: run an experiment again and again |
| [src/tremor/schema.py](../src/tremor/schema.py) | Experiment schema |
| [src/tremor/sensitivity.py](../src/tremor/sensitivity.py) | Field sensitivity annotations for the run record's JSON Schema |
| [src/tremor/signed_approval.py](../src/tremor/signed_approval.py) | Who really approved an experiment: the signatures on an `ExperimentApproval` |
| [src/tremor/sink.py](../src/tremor/sink.py) | Webhook sink: send one sanitised, signed event when a run finishes |
| [src/tremor/sshsig.py](../src/tremor/sshsig.py) | SSH signatures, as `ssh-keygen -Y sign` writes them |
| [src/tremor/starters.py](../src/tremor/starters.py) | `tremor init`: starter experiments for one workload, as Experiment resources |
| [src/tremor/steadybit.py](../src/tremor/steadybit.py) | `tremor steadybit`: lets Steadybit run approved experiments as a step of its own |
| [src/tremor/symptoms.py](../src/tremor/symptoms.py) | Symptom tags: what a run observed, never why |
| [src/tremor/targeting.py](../src/tremor/targeting.py) | Which pods a blast radius means, as a selector the API server and Chaos Mesh understand |
| [src/tremor/telemetry.py](../src/tremor/telemetry.py) | What one run tells the systems watching the cluster, as the tool config asks |
| [src/tremor/toolconfig.py](../src/tremor/toolconfig.py) | Tremor's own tool config, kept apart from experiment files |
| [src/tremor/toxic_timer.py](../src/tremor/toxic_timer.py) | The timer Job that takes a run's toxic away if the run did not |
| [src/tremor/tracker.py](../src/tremor/tracker.py) | Trackers: turn findings into items on a team's board, without deciding anything |
| [src/tremor/verdict.py](../src/tremor/verdict.py) | The verdict endpoint: what other chaos tools poll to learn how an in-cluster run is going |
| [src/tremor/web_probes.py](../src/tremor/web_probes.py) | Fixed requests for the web and identity attack steps |

## `src/tremor/console/`

| File | Purpose |
| --- | --- |
| [src/tremor/console/__init__.py](../src/tremor/console/__init__.py) | The web console: stored run reports and, with sign-in, approvals |
| [src/tremor/console/approvals.py](../src/tremor/console/approvals.py) | Approving experiments in the console |
| [src/tremor/console/describe.py](../src/tremor/console/describe.py) | An experiment, its fault and where its result went, in words |
| [src/tremor/console/index.py](../src/tremor/console/index.py) | What the console knows about every run: a summary each, and findings from them all |
| [src/tremor/console/pdf.py](../src/tremor/console/pdf.py) | The PDF report of one run, drawn from its record alone |
| [src/tremor/console/pdfwriter.py](../src/tremor/console/pdfwriter.py) | Write a small PDF: text, lines and boxes on A4 pages |
| [src/tremor/console/server.py](../src/tremor/console/server.py) | Serve the console: one page and a small JSON API, on the standard library's server |
| [src/tremor/console/signin.py](../src/tremor/console/signin.py) | Signing in to a published console with the organisation's own identity provider |
| [src/tremor/console/sources.py](../src/tremor/console/sources.py) | Where the console reads reports from |
| [src/tremor/console/story.py](../src/tremor/console/story.py) | What happened in a run, told from its record: a headline, events and phases |

## `src/tremor/engines/`

| File | Purpose |
| --- | --- |
| [src/tremor/engines/__init__.py](../src/tremor/engines/__init__.py) | Fault engines |
| [src/tremor/engines/api_server.py](../src/tremor/engines/api_server.py) | What a network fault between pods and the Kubernetes API server needs to know first |
| [src/tremor/engines/base.py](../src/tremor/engines/base.py) | The engine interface |
| [src/tremor/engines/budgets.py](../src/tremor/engines/budgets.py) | Refuse a run that would take down more pods than a PodDisruptionBudget allows |
| [src/tremor/engines/builtin.py](../src/tremor/engines/builtin.py) | The engines that ship with Tremor, and what each can do |
| [src/tremor/engines/chaos_mesh.py](../src/tremor/engines/chaos_mesh.py) | Engine that triggers faults through Chaos Mesh |
| [src/tremor/engines/chaos_mesh_network.py](../src/tremor/engines/chaos_mesh_network.py) | Network faults as Chaos Mesh `NetworkChaos` specs |
| [src/tremor/engines/chaos_mesh_pods.py](../src/tremor/engines/chaos_mesh_pods.py) | Pod stress as a Chaos Mesh `StressChaos` spec |
| [src/tremor/engines/chaosd.py](../src/tremor/engines/chaosd.py) | A small client for chaosd's HTTPS attack API, used by host-stress and runtime-outage |
| [src/tremor/engines/cloud.py](../src/tremor/engines/cloud.py) | Cloud VM adapters for the node-stop fault |
| [src/tremor/engines/control_plane.py](../src/tremor/engines/control_plane.py) | Control-plane faults on kind: stop the scheduler or controller manager, then start it |
| [src/tremor/engines/envoy_gateway.py](../src/tremor/engines/envoy_gateway.py) | Engine that delays or aborts HTTP requests through Envoy Gateway |
| [src/tremor/engines/istio.py](../src/tremor/engines/istio.py) | HTTP faults through an Istio `VirtualService` |
| [src/tremor/engines/kubernetes.py](../src/tremor/engines/kubernetes.py) | Native engine using the official Kubernetes Python client |
| [src/tremor/engines/litmus.py](../src/tremor/engines/litmus.py) | Engine that triggers faults through LitmusChaos |
| [src/tremor/engines/litmus_faults.py](../src/tremor/engines/litmus_faults.py) | Tremor's faults as LitmusChaos experiments and their settings |
| [src/tremor/engines/nodes.py](../src/tremor/engines/nodes.py) | Node faults: cordon, drain, cloud VM stop and chaosd host stress |
| [src/tremor/engines/pod_checks.py](../src/tremor/engines/pod_checks.py) | Checks on the pods a fault would act on, shared by every engine that works inside pods |
| [src/tremor/engines/registry.py](../src/tremor/engines/registry.py) | What each engine can do, where engines come from, and which one a fault gets |
| [src/tremor/engines/runtime.py](../src/tremor/engines/runtime.py) | The shell commands a runtime outage runs on a node, through chaosd |
| [src/tremor/engines/toxiproxy.py](../src/tremor/engines/toxiproxy.py) | Engine that breaks TCP connections through an installed Toxiproxy |
| [src/tremor/engines/workloads.py](../src/tremor/engines/workloads.py) | Workload faults: scale a Deployment or StatefulSet down, or restart its rollout |

## `tests/`

| File | Purpose |
| --- | --- |
| [tests/__init__.py](../tests/__init__.py) | Test package marker |
| [tests/conftest.py](../tests/conftest.py) | Shared pytest fixtures |

## `tests/actionkit/`

| File | Purpose |
| --- | --- |
| [tests/actionkit/go.mod](../tests/actionkit/go.mod) | Go module of the Steadybit test client |
| [tests/actionkit/go.sum](../tests/actionkit/go.sum) | Checksums for the Steadybit test client |
| [tests/actionkit/main.go](../tests/actionkit/main.go) | Command actionkit drives a Steadybit extension with the client and the schema checks that Steadybit publishes for extension authors, in … |

## `tests/fixtures/github/`

| File | Purpose |
| --- | --- |
| [tests/fixtures/github/README.md](../tests/fixtures/github/README.md) | What the GitHub fixtures are |
| [tests/fixtures/github/issue-accepted.json](../tests/fixtures/github/issue-accepted.json) | Recorded GitHub issue: accepted |
| [tests/fixtures/github/issue-done.json](../tests/fixtures/github/issue-done.json) | Recorded GitHub issue: done |
| [tests/fixtures/github/issue-duplicate.json](../tests/fixtures/github/issue-duplicate.json) | Recorded GitHub issue: duplicate |
| [tests/fixtures/github/issue-proposed.json](../tests/fixtures/github/issue-proposed.json) | Recorded GitHub issue: proposed |
| [tests/fixtures/github/issue-rejected.json](../tests/fixtures/github/issue-rejected.json) | Recorded GitHub issue: rejected |

## `tests/fixtures/krkn_ai/`

| File | Purpose |
| --- | --- |
| [tests/fixtures/krkn_ai/results.json](../tests/fixtures/krkn_ai/results.json) | Sample Krkn-AI results |

## `tests/fixtures/krkn_ai/yaml/generation_1/`

| File | Purpose |
| --- | --- |
| [tests/fixtures/krkn_ai/yaml/generation_1/scenario_2.yaml](../tests/fixtures/krkn_ai/yaml/generation_1/scenario_2.yaml) | Sample Krkn-AI scenario |

## `tests/integration/`

| File | Purpose |
| --- | --- |
| [tests/integration/__init__.py](../tests/integration/__init__.py) | Test package marker |
| [tests/integration/chaos_mesh_helpers.py](../tests/integration/chaos_mesh_helpers.py) | Shared steps for the kind tests that measure a Chaos Mesh fault while it is on |
| [tests/integration/fault_measures.py](../tests/integration/fault_measures.py) | Measures what a fault does to the kind demo apps, whichever engine injected it |
| [tests/integration/ledger_helpers.py](../tests/integration/ledger_helpers.py) | Shared steps for the kind tests that kill Tremor outright and then run `tremor recover` |
| [tests/integration/stateful-app.yaml](../tests/integration/stateful-app.yaml) | A StatefulSet for the starter experiments' kind test, applied and removed by it |
| [tests/integration/test_chaos_mesh.py](../tests/integration/test_chaos_mesh.py) | End-to-end runs through Chaos Mesh on a real kind cluster |
| [tests/integration/test_chaos_mesh_api_server.py](../tests/integration/test_chaos_mesh_api_server.py) | Cutting pods off from the API server on a real kind cluster, and undoing it |
| [tests/integration/test_chaos_mesh_network.py](../tests/integration/test_chaos_mesh_network.py) | Network faults through Chaos Mesh on a real kind cluster |
| [tests/integration/test_chaos_mesh_pods.py](../tests/integration/test_chaos_mesh_pods.py) | Pod stress and container kill through Chaos Mesh on a real kind cluster |
| [tests/integration/test_envoy_gateway.py](../tests/integration/test_envoy_gateway.py) | HTTP faults through a real Envoy Gateway on kind: `make e2e-envoy-gateway` |
| [tests/integration/test_istio.py](../tests/integration/test_istio.py) | HTTP faults through a real Istio mesh on kind: `make e2e-istio` |
| [tests/integration/test_kind.py](../tests/integration/test_kind.py) | End-to-end runs against a real kind cluster |
| [tests/integration/test_kind_attack_isolation.py](../tests/integration/test_kind_attack_isolation.py) | The deny-all policy is enforced and stops a decoy probe |
| [tests/integration/test_kind_attack_run.py](../tests/integration/test_kind_attack_run.py) | A decoy run is refused by the cluster, and its report says so |
| [tests/integration/test_kind_control_plane.py](../tests/integration/test_kind_control_plane.py) | End-to-end control-plane faults against the single-node kind cluster |
| [tests/integration/test_kind_decoy_setup.py](../tests/integration/test_kind_decoy_setup.py) | The applied setup gives each identity only its own rights |
| [tests/integration/test_kind_decoy_web.py](../tests/integration/test_kind_decoy_web.py) | Kind proof for the decoy web target: only the attacker pod reaches it, and it reaches only it |
| [tests/integration/test_kind_helm.py](../tests/integration/test_kind_helm.py) | The Helm chart installed on kind: what its accounts may do, and one real run |
| [tests/integration/test_kind_live_checks.py](../tests/integration/test_kind_live_checks.py) | The live suites' cluster checks, run on kind |
| [tests/integration/test_kind_nodes.py](../tests/integration/test_kind_nodes.py) | End-to-end node faults against a real kind cluster with two workers |
| [tests/integration/test_kind_runtime.py](../tests/integration/test_kind_runtime.py) | Real chaosd faults on a kind worker: containerd outages and host stress |
| [tests/integration/test_kind_starters.py](../tests/integration/test_kind_starters.py) | The files `tremor init` writes, run as written on a real kind cluster |
| [tests/integration/test_kind_targeting.py](../tests/integration/test_kind_targeting.py) | Percent, workloadRef, excludeLabels and PodDisruptionBudgets on a real kind cluster |
| [tests/integration/test_kind_workloads.py](../tests/integration/test_kind_workloads.py) | Scale-down and rollout restart against a real kind cluster, and their recovery |
| [tests/integration/test_litmus.py](../tests/integration/test_litmus.py) | Faults through LitmusChaos on a real kind cluster |
| [tests/integration/test_platform_steps.py](../tests/integration/test_platform_steps.py) | Tremor runs as steps of real chaos platforms, on kind |
| [tests/integration/test_toxiproxy.py](../tests/integration/test_toxiproxy.py) | TCP faults through a real Toxiproxy on kind: `make e2e-toxiproxy` |

## `tests/integration/helm/`

| File | Purpose |
| --- | --- |
| [tests/integration/helm/demo-in-cluster.yaml](../tests/integration/helm/demo-in-cluster.yaml) | The demo pod-delete experiment as the in-cluster runner sees it: applied to the runner's namespace, probing the demo Service by its cluster … |
| [tests/integration/helm/reports-claim.yaml](../tests/integration/helm/reports-claim.yaml) | The volume run Jobs hand their reports to and the console reads |
| [tests/integration/helm/reports.yaml](../tests/integration/helm/reports.yaml) | A pod that reads the reports volume back once the Job has gone |
| [tests/integration/helm/tool-config.yaml](../tests/integration/helm/tool-config.yaml) | The tool config for the chart's kind test. make helm-up makes an SSH key pair in .kind/ and puts its public half here, so no key is ever in … |
| [tests/integration/helm/values-kind.yaml](../tests/integration/helm/values-kind.yaml) | Values for the chart's kind test (make e2e-helm) |

## `tests/live/`

| File | Purpose |
| --- | --- |
| [tests/live/__init__.py](../tests/live/__init__.py) | Test package marker |
| [tests/live/aws.py](../tests/live/aws.py) | AWS guards and helpers for the live suites |
| [tests/live/clusters.py](../tests/live/clusters.py) | Checks that run Tremor against a real cluster, and the guards around them |
| [tests/live/gate.py](../tests/live/gate.py) | The opt-in gate for the live platform and vendor suites |
| [tests/live/github_live.py](../tests/live/github_live.py) | Helpers for running the tracker contract suite against a real GitHub repository |
| [tests/live/test_aws_vm.py](../tests/live/test_aws_vm.py) | Stopping and starting a real EC2 instance |
| [tests/live/test_chaosd.py](../tests/live/test_chaosd.py) | Host stress through a real chaosd on a node you own |
| [tests/live/test_fis.py](../tests/live/test_fis.py) | `tremor fis` against a real AWS FIS experiment |
| [tests/live/test_komodor.py](../tests/live/test_komodor.py) | The Komodor custom events endpoint |
| [tests/live/test_managed_platforms.py](../tests/live/test_managed_platforms.py) | Tremor against real EKS, GKE, AKS and OpenShift clusters |

## `tests/trial/`

| File | Purpose |
| --- | --- |
| [tests/trial/runner-trial.sh](../tests/trial/runner-trial.sh) | Tries the Python and the Go runner on a kind cluster of its own, with the images the image workflow published and signed |

## `tests/unit/`

| File | Purpose |
| --- | --- |
| [tests/unit/__init__.py](../tests/unit/__init__.py) | Test package marker |
| [tests/unit/actionkit.py](../tests/unit/actionkit.py) | Run the client in tests/actionkit, which uses the vendor's own test kits |
| [tests/unit/api_server_fakes.py](../tests/unit/api_server_fakes.py) | Test doubles for what a fault on traffic to the API server reads first |
| [tests/unit/conftest.py](../tests/unit/conftest.py) | Unit test fixtures |
| [tests/unit/console_records.py](../tests/unit/console_records.py) | Real run records for the console tests, made by the runner's own model |
| [tests/unit/control_plane_fakes.py](../tests/unit/control_plane_fakes.py) | Test doubles for control-plane faults: a kind node shell and a matching CoreV1Api |
| [tests/unit/fake_chaos_studio.py](../tests/unit/fake_chaos_studio.py) | A fake of the two Chaos Studio APIs, on the shapes Microsoft documents |
| [tests/unit/fake_github_runs.py](../tests/unit/fake_github_runs.py) | An in-memory stand-in for the GitHub REST routes that GitHub-hosted runs use |
| [tests/unit/fake_idp.py](../tests/unit/fake_idp.py) | An OpenID Connect provider on localhost that signs in whoever the test says |
| [tests/unit/fake_jira.py](../tests/unit/fake_jira.py) | An in-memory stand-in for the Jira Cloud REST v3 routes the adapter uses |
| [tests/unit/fakes.py](../tests/unit/fakes.py) | Test doubles for the Kubernetes CoreV1Api, engines, probes and time |
| [tests/unit/freezes.py](../tests/unit/freezes.py) | Tool configs that close or open the change window right now, whatever the date |
| [tests/unit/gateway_fakes.py](../tests/unit/gateway_fakes.py) | A route behind Envoy Gateway, and an API server and controller that act like the real ones |
| [tests/unit/go_runner.py](../tests/unit/go_runner.py) | Runs these unit tests against the Go runner as well as the Python one |
| [tests/unit/helm_chart.py](../tests/unit/helm_chart.py) | Render the Helm chart in deploy/helm/tremor and answer RBAC questions about it |
| [tests/unit/istio_fakes.py](../tests/unit/istio_fakes.py) | An in-memory stand-in for the API server, holding Services, pods and VirtualServices |
| [tests/unit/killswitch_fakes.py](../tests/unit/killswitch_fakes.py) | An in-memory kill switch |
| [tests/unit/ledger_fakes.py](../tests/unit/ledger_fakes.py) | Test doubles for the fault ledger: an in-memory store and a ConfigMap API fake |
| [tests/unit/litmus_fakes.py](../tests/unit/litmus_fakes.py) | An in-memory LitmusChaos: ChaosEngines go in, and its operator writes ChaosResults |
| [tests/unit/node_fakes.py](../tests/unit/node_fakes.py) | Test doubles for node faults: a node-aware CoreV1Api, a VM adapter and chaosd |
| [tests/unit/plugin_engine.py](../tests/unit/plugin_engine.py) | An engine from outside Tremor, as an organisation would write one |
| [tests/unit/psa.py](../tests/unit/psa.py) | A static check of the Pod Security Standards "restricted" profile |
| [tests/unit/runner_fakes.py](../tests/unit/runner_fakes.py) | In-memory stand-ins for the Kubernetes calls the runner and its Jobs make |
| [tests/unit/signers.py](../tests/unit/signers.py) | People with SSH keys, and approvals they have signed |
| [tests/unit/steadybit_fakes.py](../tests/unit/steadybit_fakes.py) | The cluster behind the Steadybit extension: Experiments and run requests, in memory |
| [tests/unit/test_apigroup.py](../tests/unit/test_apigroup.py) | Tests of apigroup |
| [tests/unit/test_approval.py](../tests/unit/test_approval.py) | Tests of approval |
| [tests/unit/test_attack_ai_steps.py](../tests/unit/test_attack_ai_steps.py) | Fixed AI app and MCP steps, sent from an attacker pod to the mock decoy |
| [tests/unit/test_attack_backlog.py](../tests/unit/test_attack_backlog.py) | The ARTEXXETRA sync logs every new open item once, and publishes nothing sensitive |
| [tests/unit/test_attack_blast_radius.py](../tests/unit/test_attack_blast_radius.py) | An attack step's blast radius is its decoy namespace, and nothing selects pods |
| [tests/unit/test_attack_break_in_steps.py](../tests/unit/test_attack_break_in_steps.py) | The break-in steps: a program posing as a web server starts a shell, or writes a runnable file, inside a throwaway pod |
| [tests/unit/test_attack_exec_auth.py](../tests/unit/test_attack_exec_auth.py) | The decoy's exec carries the decoy's token into the websocket handshake |
| [tests/unit/test_attack_executor.py](../tests/unit/test_attack_executor.py) | The attack-step executor: built-in steps only, dry-run writes only, guards first |
| [tests/unit/test_attack_firewall.py](../tests/unit/test_attack_firewall.py) | The firewall steps route through LeWAF in front of the decoy site, cleaned up either way |
| [tests/unit/test_attack_guard.py](../tests/unit/test_attack_guard.py) | Checks that must pass before an attack-step experiment may run |
| [tests/unit/test_attack_hidden_param_step.py](../tests/unit/test_attack_hidden_param_step.py) | A fixed list of common parameter names tried against the decoy's sign-in, and its one genuine hidden field |
| [tests/unit/test_attack_identity_steps.py](../tests/unit/test_attack_identity_steps.py) | Identity steps sign in to the decoy app with forged or stolen credentials |
| [tests/unit/test_attack_judge.py](../tests/unit/test_attack_judge.py) | The audit judge reads which ARTEX rules noticed each attack step |
| [tests/unit/test_attack_password_spray_step.py](../tests/unit/test_attack_password_spray_step.py) | A short fixed password list tried across many decoy accounts, judged against ARTEX's password-spray rule |
| [tests/unit/test_attack_judge_artex.py](../tests/unit/test_attack_judge_artex.py) | The judge reads ARTEX detections and marks each step noticed, missed or unwatched |
| [tests/unit/test_attack_net_probes.py](../tests/unit/test_attack_net_probes.py) | Network steps, from an attacker pod to a listener inside the decoy namespace |
| [tests/unit/test_attack_oauth_step.py](../tests/unit/test_attack_oauth_step.py) | The decoy's OAuth authorize endpoint and `web-oauth-redirect-abuse`, judged against ARTEX's lack of an OAuth/consent-cache rule |
| [tests/unit/test_attack_probe_pod.py](../tests/unit/test_attack_probe_pod.py) | The probe pods run inside the namespace they probe from, and their output is parsed strictly |
| [tests/unit/test_attack_report.py](../tests/unit/test_attack_report.py) | The attack run writes its record into the report directory |
| [tests/unit/test_attack_run.py](../tests/unit/test_attack_run.py) | Reading probe targets and namespace labels, and running one attack experiment |
| [tests/unit/test_attack_run_order.py](../tests/unit/test_attack_run_order.py) | An attack run probes, logs and checks before any step is sent |
| [tests/unit/test_attack_runner_send.py](../tests/unit/test_attack_runner_send.py) | The runner's own requests go through the REST client, with the runner's credentials |
| [tests/unit/test_attack_sensor.py](../tests/unit/test_attack_sensor.py) | Tetragon is the process sensor the break-in steps need |
| [tests/unit/test_attack_setup.py](../tests/unit/test_attack_setup.py) | The deny-all policy, the three identities and the session network log |
| [tests/unit/test_attack_shell_step.py](../tests/unit/test_attack_shell_step.py) | The shell-in-pod step: a throwaway pod in the decoy namespace, one fixed exec, then a delete |
| [tests/unit/test_attack_step_engine.py](../tests/unit/test_attack_step_engine.py) | Until the executor exists, an attack-step experiment is refused, not run |
| [tests/unit/test_attack_step_schema.py](../tests/unit/test_attack_step_schema.py) | The attack-step fault: built-in steps only, nothing free-form |
| [tests/unit/test_attack_trial.py](../tests/unit/test_attack_trial.py) | The live trial script runs every built-in attack step, and is a valid shell script |
| [tests/unit/test_attack_web_bypass.py](../tests/unit/test_attack_web_bypass.py) | The firewall bypass and request handling steps: marked rewrites, races and smuggling pairs |
| [tests/unit/test_attack_web_probes.py](../tests/unit/test_attack_web_probes.py) | The web probing steps send fixed request sets from an attacker pod to the decoy |
| [tests/unit/test_budgets.py](../tests/unit/test_budgets.py) | Refusing a run that would take down more pods than a PodDisruptionBudget allows |
| [tests/unit/test_change_windows.py](../tests/unit/test_change_windows.py) | Change windows in the tool config: when a run may start |
| [tests/unit/test_chaos_studio.py](../tests/unit/test_chaos_studio.py) | Tests of chaos studio |
| [tests/unit/test_cli.py](../tests/unit/test_cli.py) | Tests of cli |
| [tests/unit/test_cli_attack.py](../tests/unit/test_cli_attack.py) | The attack-step branch of tremor run refuses before it touches a cluster |
| [tests/unit/test_cli_attack_guards.py](../tests/unit/test_cli_attack_guards.py) | Attack steps obey dry run, the kill switch, change windows and cluster pins |
| [tests/unit/test_cli_change_windows.py](../tests/unit/test_cli_change_windows.py) | `tremor run` outside a change window: refused, and the refusal is on record |
| [tests/unit/test_cli_cluster_identity.py](../tests/unit/test_cli_cluster_identity.py) | tremor run records which cluster it ran on and holds a context name to its pin |
| [tests/unit/test_cli_control_plane.py](../tests/unit/test_cli_control_plane.py) | Control-plane faults in the runner and CLI: opt-in, allowlist and the report written first |
| [tests/unit/test_cli_engines.py](../tests/unit/test_cli_engines.py) | Engine choice from the command line, the runner and the MCP server |
| [tests/unit/test_cli_github_runs.py](../tests/unit/test_cli_github_runs.py) | `tremor github-run`: the steps the example workflow calls |
| [tests/unit/test_cli_halt.py](../tests/unit/test_cli_halt.py) | `tremor halt`, `tremor resume` and what a run does while the switch is on |
| [tests/unit/test_cli_http.py](../tests/unit/test_cli_http.py) | What an approver and a reader are told about HTTP faults |
| [tests/unit/test_cli_kubernetes_probes.py](../tests/unit/test_cli_kubernetes_probes.py) | Kubernetes probes from the command line: the plan, and which cluster they read |
| [tests/unit/test_cli_network.py](../tests/unit/test_cli_network.py) | CLI behaviour for network faults: the engine they need, and what an approver is shown |
| [tests/unit/test_cli_nodes.py](../tests/unit/test_cli_nodes.py) | CLI behaviour for node faults: the shared allowlist, engine choice and manual restore |
| [tests/unit/test_cli_org_config.py](../tests/unit/test_cli_org_config.py) | Commands read organisation settings from the tool config when no flag is given |
| [tests/unit/test_cli_pod_faults.py](../tests/unit/test_cli_pod_faults.py) | CLI and report for pod stress and container kill |
| [tests/unit/test_cli_recover.py](../tests/unit/test_cli_recover.py) | `tremor run` with the fault ledger, and `tremor recover` |
| [tests/unit/test_cli_request.py](../tests/unit/test_cli_request.py) | tremor request: what a platform's step runs to ask for a run and wait for its verdict |
| [tests/unit/test_cli_resources.py](../tests/unit/test_cli_resources.py) | Validate, convert and approve for Experiment resources and old flat files |
| [tests/unit/test_cli_targeting.py](../tests/unit/test_cli_targeting.py) | What the plan, the prompt, the report and the run say about the blast radius |
| [tests/unit/test_cli_tcp.py](../tests/unit/test_cli_tcp.py) | What an approver and a reader are told about TCP faults |
| [tests/unit/test_cli_telemetry.py](../tests/unit/test_cli_telemetry.py) | `tremor run` writes Events and exports telemetry as the tool config says |
| [tests/unit/test_cli_workloads.py](../tests/unit/test_cli_workloads.py) | CLI behaviour for workload faults: engine choice, wording, the report and recover |
| [tests/unit/test_cluster.py](../tests/unit/test_cluster.py) | A cluster's identity is the UID of its kube-system namespace, not its context name |
| [tests/unit/test_cluster_allowlist.py](../tests/unit/test_cluster_allowlist.py) | allowedContexts entries may name a cluster by its kube-system UID |
| [tests/unit/test_config_check.py](../tests/unit/test_config_check.py) | `tremor config check`: validate a fork's tool config offline and say what is wrong |
| [tests/unit/test_config_check_approvals.py](../tests/unit/test_config_check_approvals.py) | `tremor config check` on approvers and the console's sign-in |
| [tests/unit/test_console_approvals.py](../tests/unit/test_console_approvals.py) | Approving in the console: what it offers, what it writes, and that a run Job accepts it |
| [tests/unit/test_console_describe.py](../tests/unit/test_console_describe.py) | An experiment and its fault in words, the same for the pages and the PDF |
| [tests/unit/test_console_index.py](../tests/unit/test_console_index.py) | The console's index of runs, and the findings it derives from them |
| [tests/unit/test_console_pdf.py](../tests/unit/test_console_pdf.py) | The PDF report: real text, valid structure, the same bytes every time |
| [tests/unit/test_console_server.py](../tests/unit/test_console_server.py) | The console's HTTP server: read-only, loopback only, refuses other hosts |
| [tests/unit/test_console_signin.py](../tests/unit/test_console_signin.py) | Signing in to a published console through an OpenID Connect provider |
| [tests/unit/test_console_sources.py](../tests/unit/test_console_sources.py) | Where the console reads reports from: a directory or volume, or a bucket |
| [tests/unit/test_console_story.py](../tests/unit/test_console_story.py) | What a run page and its PDF say happened, from the record alone |
| [tests/unit/test_control_plane_docker.py](../tests/unit/test_control_plane_docker.py) | The docker CLI shell used for control-plane faults: exact commands, quoting and errors |
| [tests/unit/test_controller.py](../tests/unit/test_controller.py) | The runner's reconcile loop: approvals become Jobs, Jobs become status |
| [tests/unit/test_controller_requests.py](../tests/unit/test_controller_requests.py) | Run requests: another tool asks, a signed approval allows, the runner starts one Job |
| [tests/unit/test_controller_schedule.py](../tests/unit/test_controller_schedule.py) | Recurring runs: one standing approval, one Job per scheduled time |
| [tests/unit/test_crds.py](../tests/unit/test_crds.py) | The CRD manifests are generated from tremor.resources and kept in deploy/crds |
| [tests/unit/test_decoy_ai.py](../tests/unit/test_decoy_ai.py) | The mock AI app and mock MCP server |
| [tests/unit/test_decoy_setup.py](../tests/unit/test_decoy_setup.py) | The decoy range's undo step and its in-memory token |
| [tests/unit/test_decoy_web.py](../tests/unit/test_decoy_web.py) | The decoy web target: its access log, its pages, and the two network policies around it |
| [tests/unit/test_drafting.py](../tests/unit/test_drafting.py) | Tests of drafting |
| [tests/unit/test_engine_api_server.py](../tests/unit/test_engine_api_server.py) | Network faults between chosen pods and the Kubernetes API server |
| [tests/unit/test_engine_builtin.py](../tests/unit/test_engine_builtin.py) | Which class the built-in engines hand each fault to, with no cluster |
| [tests/unit/test_engine_chaos_mesh.py](../tests/unit/test_engine_chaos_mesh.py) | Tests of engine chaos mesh |
| [tests/unit/test_engine_chaos_mesh_network.py](../tests/unit/test_engine_chaos_mesh_network.py) | Network faults through Chaos Mesh NetworkChaos, against a fake controller |
| [tests/unit/test_engine_chaos_mesh_pods.py](../tests/unit/test_engine_chaos_mesh_pods.py) | Pod stress and container kill through Chaos Mesh, against a fake controller |
| [tests/unit/test_engine_contract.py](../tests/unit/test_engine_contract.py) | Behaviour every engine must have, whatever tool injects the fault |
| [tests/unit/test_engine_control_plane.py](../tests/unit/test_engine_control_plane.py) | Control-plane faults on kind: guard rails, the out-of-band restore and its backstop |
| [tests/unit/test_engine_envoy_gateway.py](../tests/unit/test_engine_envoy_gateway.py) | HTTP faults through an Envoy Gateway BackendTrafficPolicy, against a fake controller |
| [tests/unit/test_engine_istio.py](../tests/unit/test_engine_istio.py) | HTTP faults through an Istio VirtualService, with no cluster |
| [tests/unit/test_engine_kubernetes.py](../tests/unit/test_engine_kubernetes.py) | Tests of engine kubernetes |
| [tests/unit/test_engine_litmus.py](../tests/unit/test_engine_litmus.py) | Faults through LitmusChaos, against a fake of its operator |
| [tests/unit/test_engine_nodes.py](../tests/unit/test_engine_nodes.py) | Node faults: guard rails, cordon, drain, VM stop and host stress, with restore |
| [tests/unit/test_engine_registry.py](../tests/unit/test_engine_registry.py) | What each engine declares, how engines load, and which one a fault gets |
| [tests/unit/test_engine_runtime.py](../tests/unit/test_engine_runtime.py) | Runtime outage: take down containerd or CRI-O on a node, and always get it back |
| [tests/unit/test_engine_toxiproxy.py](../tests/unit/test_engine_toxiproxy.py) | TCP faults through Toxiproxy, against fake pods and a fake API server |
| [tests/unit/test_engine_undo.py](../tests/unit/test_engine_undo.py) | Engines record each undo step in the fault ledger before the change, and can undo it later |
| [tests/unit/test_engine_workloads.py](../tests/unit/test_engine_workloads.py) | Scale-down and rollout restart: the checks before the change, the change and its undo |
| [tests/unit/test_events.py](../tests/unit/test_events.py) | Kubernetes Events on the objects a run targets |
| [tests/unit/test_example_demo_app.py](../tests/unit/test_example_demo_app.py) | The demo app the kind examples and the kind tests share |
| [tests/unit/test_findings.py](../tests/unit/test_findings.py) | Tests of findings |
| [tests/unit/test_fis.py](../tests/unit/test_fis.py) | Tests of fis |
| [tests/unit/test_github_label_gate.py](../tests/unit/test_github_label_gate.py) | The label gate: a named approver adds a label to the request issue |
| [tests/unit/test_github_label_workflow_template.py](../tests/unit/test_github_label_workflow_template.py) | The label-gate example workflow keeps its safety properties |
| [tests/unit/test_github_runs.py](../tests/unit/test_github_runs.py) | GitHub-hosted runs: a request issue, a dispatched workflow and a protected environment |
| [tests/unit/test_github_workflow_template.py](../tests/unit/test_github_workflow_template.py) | The example workflow keeps its safety properties |
| [tests/unit/test_go_parity.py](../tests/unit/test_go_parity.py) | Random cases for the two runners, on top of every hand-written test of the Python one |
| [tests/unit/test_handoff.py](../tests/unit/test_handoff.py) | Handing a run's full report to the organisation's volume |
| [tests/unit/test_helm_chart.py](../tests/unit/test_helm_chart.py) | The Helm chart in deploy/helm/tremor: least privilege, Pod Security restricted, fork-friendly |
| [tests/unit/test_helm_console.py](../tests/unit/test_helm_console.py) | The chart's optional console pod: reads reports, and can do nothing else |
| [tests/unit/test_helm_console_signin.py](../tests/unit/test_helm_console_signin.py) | The console pod with sign-in: published by a Service, and able to record approvals |
| [tests/unit/test_helm_go_runner.py](../tests/unit/test_helm_go_runner.py) | runner.implementation: go changes the runner's own pod and what it needs, nothing else |
| [tests/unit/test_helm_mcp.py](../tests/unit/test_helm_mcp.py) | The chart's optional MCP pod: gives incident tools the stored reports, over TLS |
| [tests/unit/test_helm_requests.py](../tests/unit/test_helm_requests.py) | Run requests in the chart: who may ask, and that asking is all they may do |
| [tests/unit/test_helm_steadybit.py](../tests/unit/test_helm_steadybit.py) | The chart's optional Steadybit extension: what it may do, and who may call it |
| [tests/unit/test_helm_verdict.py](../tests/unit/test_helm_verdict.py) | The verdict endpoint in the chart: a Service, its token, and who may reach it |
| [tests/unit/test_jira.py](../tests/unit/test_jira.py) | Tests of jira |
| [tests/unit/test_killswitch.py](../tests/unit/test_killswitch.py) | The kill switch: one ConfigMap that stops every run in a cluster |
| [tests/unit/test_krkn_ai.py](../tests/unit/test_krkn_ai.py) | Recording each Krkn-AI scenario as an observe run of its own |
| [tests/unit/test_kube.py](../tests/unit/test_kube.py) | In a pod Tremor authenticates with its service account, never a kubeconfig |
| [tests/unit/test_kube_monkey.py](../tests/unit/test_kube_monkey.py) | `tremor kube-monkey`: turn kube-monkey's labels into Tremor experiments |
| [tests/unit/test_kubernetes_probes.py](../tests/unit/test_kubernetes_probes.py) | Kubernetes probes: read one number from the API server and compare it |
| [tests/unit/test_lease.py](../tests/unit/test_lease.py) | Leases: one run per blast radius, and one active runner |
| [tests/unit/test_ledger.py](../tests/unit/test_ledger.py) | The fault ledger: durable entries before injection, and recovery of orphaned faults |
| [tests/unit/test_lifecycle.py](../tests/unit/test_lifecycle.py) | Experiment lifecycle as contract states: Draft, Review, Executed, Completed, Refuted and Amended, each reached through an existing command |
| [tests/unit/test_live_gate.py](../tests/unit/test_live_gate.py) | The opt-in gate shared by the live platform and vendor suites, checked offline |
| [tests/unit/test_live_github.py](../tests/unit/test_live_github.py) | Gating and helpers for the opt-in live GitHub suite, checked without a network |
| [tests/unit/test_live_helpers.py](../tests/unit/test_live_helpers.py) | The live suites' own guards and helpers, checked against fakes |
| [tests/unit/test_manifests.py](../tests/unit/test_manifests.py) | Every file that names the API group is generated from it, and nothing names the owner |
| [tests/unit/test_mcp_github.py](../tests/unit/test_mcp_github.py) | MCP tools for GitHub-hosted runs |
| [tests/unit/test_mcp_http.py](../tests/unit/test_mcp_http.py) | Streamable HTTP transport for the MCP server: guard rails, sessions and the spec's codes |
| [tests/unit/test_mcp_run.py](../tests/unit/test_mcp_run.py) | Tests of mcp run |
| [tests/unit/test_mcp_runs.py](../tests/unit/test_mcp_runs.py) | The report tools an incident tool uses: what ran, when, and what was found |
| [tests/unit/test_mcp_server.py](../tests/unit/test_mcp_server.py) | Tests of mcp server |
| [tests/unit/test_metrics.py](../tests/unit/test_metrics.py) | The runner's Prometheus metrics: what they count and how they are served |
| [tests/unit/test_node_adapters.py](../tests/unit/test_node_adapters.py) | The AWS EC2 adapter and the chaosd HTTPS client, against fakes only |
| [tests/unit/test_observe.py](../tests/unit/test_observe.py) | Tests of observe |
| [tests/unit/test_on_demand_approval.py](../tests/unit/test_on_demand_approval.py) | Approvals that let other platforms ask for runs: a signed number of them, until a signed date |
| [tests/unit/test_org_config.py](../tests/unit/test_org_config.py) | Organisation settings in the tool config: sinks, trackers and approvers |
| [tests/unit/test_otlp.py](../tests/unit/test_otlp.py) | OpenTelemetry export: spans and log records per run phase, over OTLP/HTTP JSON |
| [tests/unit/test_patches.py](../tests/unit/test_patches.py) | Tests of patches |
| [tests/unit/test_platform_step.py](../tests/unit/test_platform_step.py) | tremor request --platform: the parts of a step that only one chaos platform needs |
| [tests/unit/test_platforms.py](../tests/unit/test_platforms.py) | Tests of platforms |
| [tests/unit/test_probes.py](../tests/unit/test_probes.py) | Tests of probes |
| [tests/unit/test_project.py](../tests/unit/test_project.py) | The project owner: one value that the API group, image and source default from |
| [tests/unit/test_readback.py](../tests/unit/test_readback.py) | Status read-back and verification against recorded GitHub responses |
| [tests/unit/test_remediation.py](../tests/unit/test_remediation.py) | Tests of remediation |
| [tests/unit/test_remediation_cli.py](../tests/unit/test_remediation_cli.py) | Tests of remediation cli |
| [tests/unit/test_remediation_github.py](../tests/unit/test_remediation_github.py) | Draft PRs against a fixture repository behind a mocked GitHub API |
| [tests/unit/test_report.py](../tests/unit/test_report.py) | Tests of report |
| [tests/unit/test_reports_config.py](../tests/unit/test_reports_config.py) | `reports` in the tool config, and what `tremor config check` says about it |
| [tests/unit/test_resources.py](../tests/unit/test_resources.py) | Experiment manifests in the Kubernetes resource shape, and the old flat format |
| [tests/unit/test_run_request.py](../tests/unit/test_run_request.py) | The request resource, and the watch that stops a run nobody waits for any more |
| [tests/unit/test_run_resource.py](../tests/unit/test_run_resource.py) | tremor run-resource: what a run Job does, checking its approval again first |
| [tests/unit/test_run_resource_request.py](../tests/unit/test_run_resource_request.py) | What a run Job checks about the run request it answers, and what it does when that ends |
| [tests/unit/test_runner.py](../tests/unit/test_runner.py) | Tests of runner |
| [tests/unit/test_runner_concurrent_probes.py](../tests/unit/test_runner_concurrent_probes.py) | One round's probes run at the same time, and the run never waits on a stuck one to stop |
| [tests/unit/test_runner_image.py](../tests/unit/test_runner_image.py) | The runner image build: melange recipes from uv.lock, the apko config and the image checks |
| [tests/unit/test_runner_killswitch.py](../tests/unit/test_runner_killswitch.py) | Every run stops within one probe interval of the kill switch going on |
| [tests/unit/test_runner_ledger.py](../tests/unit/test_runner_ledger.py) | The runner writes a ledger entry before injecting and closes it after restore |
| [tests/unit/test_runner_loop.py](../tests/unit/test_runner_loop.py) | tremor runner: leader election, recovery on start-up and the poll loop |
| [tests/unit/test_s3.py](../tests/unit/test_s3.py) | The S3-compatible bucket store: signing, credentials, retries |
| [tests/unit/test_schedule.py](../tests/unit/test_schedule.py) | The schedule block: when a recurring experiment is due |
| [tests/unit/test_schedule_random.py](../tests/unit/test_schedule_random.py) | schedule.random: runs at random times inside a daily window |
| [tests/unit/test_schema.py](../tests/unit/test_schema.py) | Tests of schema |
| [tests/unit/test_schema_control_plane.py](../tests/unit/test_schema_control_plane.py) | Schema and tool config for control-plane faults |
| [tests/unit/test_schema_http.py](../tests/unit/test_schema_http.py) | HTTP faults in the experiment schema: delayed and aborted requests |
| [tests/unit/test_schema_kubernetes_probe.py](../tests/unit/test_schema_kubernetes_probe.py) | The kubernetes probe type: what each check needs, and what it refuses |
| [tests/unit/test_schema_network.py](../tests/unit/test_schema_network.py) | Network faults in the experiment schema: latency, loss, partition and bandwidth |
| [tests/unit/test_schema_nodes.py](../tests/unit/test_schema_nodes.py) | Schema rules for node faults: explicit node names, hard caps, one fault per file |
| [tests/unit/test_schema_pod_faults.py](../tests/unit/test_schema_pod_faults.py) | Pod stress and container kill in the experiment schema |
| [tests/unit/test_schema_prometheus_range.py](../tests/unit/test_schema_prometheus_range.py) | The range block of a Prometheus probe |
| [tests/unit/test_schema_targeting.py](../tests/unit/test_schema_targeting.py) | The blast radius's targeting fields: percent, workloadRef, excludeLabels and budgets |
| [tests/unit/test_schema_tcp.py](../tests/unit/test_schema_tcp.py) | TCP faults in the experiment schema: connections through a proxy in the path |
| [tests/unit/test_schema_workloads.py](../tests/unit/test_schema_workloads.py) | Schema rules for workload faults: one named workload, and an explicit replica count |
| [tests/unit/test_sensitivity.py](../tests/unit/test_sensitivity.py) | Tests of sensitivity |
| [tests/unit/test_signed_approval.py](../tests/unit/test_signed_approval.py) | Who really approved: signatures on an ExperimentApproval against the approvers list |
| [tests/unit/test_sink.py](../tests/unit/test_sink.py) | Tests of sink |
| [tests/unit/test_sshsig.py](../tests/unit/test_sshsig.py) | SSH signatures: read and check what `ssh-keygen -Y sign` writes |
| [tests/unit/test_starters.py](../tests/unit/test_starters.py) | `tremor init`: starter experiments for one workload |
| [tests/unit/test_steadybit.py](../tests/unit/test_steadybit.py) | The Steadybit extension: Tremor experiments as targets of one ActionKit action |
| [tests/unit/test_steadybit_kit.py](../tests/unit/test_steadybit_kit.py) | The extension against Steadybit's own test client and published schemas |
| [tests/unit/test_steadybit_server.py](../tests/unit/test_steadybit_server.py) | tremor steadybit as a server: who gets an answer, and what a bad call gets |
| [tests/unit/test_targeting.py](../tests/unit/test_targeting.py) | Finding the pods of a blast radius: selectors, workloads, exclusions and shares |
| [tests/unit/test_telemetry_config.py](../tests/unit/test_telemetry_config.py) | `telemetry` in the tool config, and what `tremor config check` says about it |
| [tests/unit/test_toolconfig.py](../tests/unit/test_toolconfig.py) | Tremor's own tool config: the shared kube context allowlist and node fault limits |
| [tests/unit/test_toxic_timer.py](../tests/unit/test_toxic_timer.py) | The clean-up timer: takes a run's toxic away if the run did not |
| [tests/unit/test_tracker.py](../tests/unit/test_tracker.py) | Tests of tracker |
| [tests/unit/test_tracker_contract.py](../tests/unit/test_tracker_contract.py) | Behaviour every tracker adapter must share, run against each adapter's fake |
| [tests/unit/test_verdict.py](../tests/unit/test_verdict.py) | The verdict of an in-cluster run: published by its Job, judged and served by the runner |
| [tests/unit/test_verdict_config.py](../tests/unit/test_verdict_config.py) | `verdictEndpoint` in the tool config, and who acts on it |
| [tests/unit/test_watch_only.py](../tests/unit/test_watch_only.py) | Watch-only experiments: another tool injects the fault, and Tremor judges and never touches |
| [tests/unit/toxiproxy_fakes.py](../tests/unit/toxiproxy_fakes.py) | Toxiproxy pods, and an API server that passes calls on to them and runs Jobs |
| [tests/unit/verdict_fakes.py](../tests/unit/verdict_fakes.py) | An in-memory stand-in for where live verdicts and run statuses are kept |
| [tests/unit/workload_fakes.py](../tests/unit/workload_fakes.py) | An apps/v1 API fake with a controller: it scales, rolls and reports status like the real one |
