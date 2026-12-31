<h1><img src="docs/brand/tremor-banner.svg" alt="Tremor: Chaos-as-Code for Kubernetes" width="100%"></h1>

**Chaos-as-Code (CaC) for Kubernetes.** Write a chaos experiment once as a YAML file, run it against pods, nodes or a kind control plane, and get a verdict with the evidence to back it.

> **Run Tremor only against clusters you own or are explicitly authorised to test.** It deletes real pods, drains real nodes and can stop real virtual machines.

**Status: early release, for feedback.** Tremor is pre-alpha and not ready for production. Every fault but VM stop and TCP bandwidth runs end to end in CI on [kind](https://kind.sigs.k8s.io/), and the maintainer has run some of them once on their own machine. No managed cluster, cloud account or outside service has been tried yet. See [What has been tested](#what-has-been-tested). File formats, settings and the API group can still change, and the [upgrade notes](docs/upgrade-notes.md) say when they do. [Tell us how it went](https://github.com/sjgmdcx/tremor/issues/new/choose), good or bad.

## What Tremor is

Tremor answers one question before a release: **does this service survive a given failure, and can I prove it?** The failure can be a lost pod, a drained node, a stopped virtual machine, a host under CPU or memory pressure, a container runtime that is down or hung, or a scheduler that is down.

An experiment is a reviewable file in your repository, in the same spirit as infrastructure as code. It states:

- a **hypothesis** in plain words, such as "losing one pod does not interrupt the service";
- **steady-state probes**, HTTP checks, Prometheus queries and Kubernetes status that define "healthy";
- a bounded **fault** and its **blast radius**: the workload being judged, by namespace and label selector, with a hard cap on pods deleted, or on named nodes for node faults;
- **abort conditions**: stop the moment a probe fails too many times in a row;
- how long to hold the fault, and how long to wait for **restore**.

Tremor then checks the system is healthy, injects the fault, watches the probes, aborts and halts if an abort condition trips, restores, waits for recovery, and writes a Markdown and JSON report with a verdict: `held`, `refuted` or `inconclusive`. The report is plain text, so it diffs and reviews well in git and can be attached to a pull request.

### Faults

| Fault | What it does | Injected by | Tested |
| --- | --- | --- | --- |
| `pod-delete` | Deletes pods in the blast radius | Tremor, or Chaos Mesh with `--engine chaos-mesh` | On kind |
| `scale-down` | Lowers a Deployment's or StatefulSet's replica count, then puts it back | Tremor | Deployment on kind |
| `rollout-restart` | Replaces every pod of a Deployment or StatefulSet at its own rollout pace | Tremor | On kind |
| `network-latency`, `network-loss`, `network-bandwidth` | Delays, drops or caps pods' traffic, or only their traffic with [the API server](docs/api-server-loss.md) | Chaos Mesh or [LitmusChaos](docs/litmus.md) | On kind |
| `network-partition` | Cuts pods' traffic, in both directions | Chaos Mesh only | On kind |
| `pod-stress` | Uses up CPU or memory inside one container of a pod | Chaos Mesh or [LitmusChaos](docs/litmus.md) | On kind |
| `container-kill` | Kills one container and leaves the pod in place | Chaos Mesh or [LitmusChaos](docs/litmus.md) | On kind |
| `http-delay`, `http-abort` | Holds back, or answers with an error, a share of the HTTP requests to a route or a Service | [Envoy Gateway](#through-envoy-gateway) or [Istio](#through-istio) | On kind |
| `tcp-latency`, `tcp-bandwidth`, `tcp-timeout`, `tcp-reset` | Slows, caps, hangs or resets a share of the TCP connections to something the application calls, such as Redis | [Toxiproxy](#tcp-faults) | On kind. `tcp-bandwidth` by hand only |
| `node-cordon` | Marks nodes unschedulable | Tremor | On kind |
| `node-drain` | Cordons nodes and evicts their pods | Tremor | On kind |
| `node-stop` | Stops the VM behind a node (AWS EC2 only) | Tremor, through the EC2 API | Against a fake only |
| `host-stress` | CPU or memory stress on a node's host | chaosd | On kind |
| `runtime-outage` | Stops or freezes containerd or CRI-O on a node | chaosd | containerd on kind. CRI-O not run |
| `control-plane-stop` | Stops the scheduler or controller manager (kind only) | Tremor | On kind |
| `external` | Nothing. Another tool injects, and Tremor [watches and judges](docs/runner.md#watch-only-runs) | Any other tool | On kind, with `kubectl` as the other tool |

Network faults, pod stress and container kill need `--engine chaos-mesh` or `--engine litmus`. See [Network faults](#network-faults) and [Pod stress and container kill](#pod-stress-and-container-kill). HTTP faults need an engine that carries the requests, and work where no privileged pod may run. See [HTTP faults](#http-faults). TCP faults need the application to connect through Toxiproxy. See [TCP faults](#tcp-faults). Node faults are refused until an operator allows the cluster, and control-plane faults also have to be switched on. See [Node faults](#node-faults) and [Control-plane faults](#control-plane-faults). For any other fault, an external tool can inject while Tremor watches and judges. See [Observe mode](#observe-mode).

### Who it is for

A platform engineer or SRE on a small team that wants repeatable resilience checks. Organisations [fork the repository](docs/fork-guide.md) and keep their own settings in it, rather than installing a package. From a laptop or CI, Tremor is a command line tool that uses your kubeconfig and needs nothing of its own installed in the cluster. It can also run [inside the cluster](#in-cluster-runner), where approved experiments arrive as Kubernetes resources. If you already use a fault injection tool, Tremor works with it rather than replacing it.

### What makes it different

Tremor does not try to out-feature Chaos Mesh, LitmusChaos, Gremlin or the cloud providers' fault injection services. Those tools are good at injecting faults. Tremor owns the part around the fault: the experiment definition, the safety limits, the steady-state checks, abort and restore, and the evidence.

- **Bring your own fault injection tool.** The experiment file describes the fault, not the tool that injects it. Tremor injects through its own engines, Chaos Mesh, LitmusChaos, Envoy Gateway, Istio or chaosd. For tools it does not drive, such as Gremlin, AWS Fault Injection Service or Azure Chaos Studio, observe mode applies the same probes and verdict while the tool injects, but Tremor then cannot enforce the blast radius or restore.
- **Safe by construction.** System namespaces are refused, a label selector or a named workload is mandatory, pod counts, node counts and durations are capped, and the run always tries to restore before it reports. If the run itself is killed, `tremor recover` undoes what it left behind. One [kill switch](#kill-switch) stops every run in a cluster, and in a cluster the API server itself refuses the runner's deletes outside namespaces labelled for chaos.
- **A named person signs off.** An approval is bound to the exact bytes of the experiment, and `--approved` refuses to run anything else. In the cluster the approval must be [signed](docs/approvals.md) with the approver's SSH key or after signing in to the console, and can need two people. An AI agent can read, plan and request a run, but cannot approve one through Tremor's tools.
- **Evidence as a first-class output.** Every run, including aborted and failed ones, leaves a report. Findings from those reports can become tracked work.
- **Testable abort paths.** `--expect aborted` passes only if an abort condition tripped and the cluster recovered, which suits a CI gate.

Whether this gap matters to enough teams is an open question we are testing, not a settled fact.

### What works today

- **Getting started:** `tremor init` writes [starter experiments](docs/starters.md) for a workload, as Kubernetes resources that Flux or Argo CD can deliver. [tremor-experiments](https://github.com/sjgmdcx/tremor-experiments) has ready-made ones for common components.
- **Running experiments:** the faults above, [HTTP, Prometheus and Kubernetes probes](#probes), abort, restore, and the [fault ledger](#fault-ledger-and-recovery) that lets `tremor recover` clean up after a killed run.
- **Control:** [plan, approve and run](#staged-commands-and-approval) as separate steps, lifecycle states, [change windows and freeze dates](#change-windows), and one [tool config](#tool-config) for an organisation's settings.
- **In the cluster:** a [runner](#in-cluster-runner) that starts a Job for each approved `Experiment` resource, a [distroless image](#runner-image) and a Helm chart with separate permissions for each fault type and [admission policies](deploy/helm/tremor/README.md#guard-rails-the-cluster-enforces) that limit where they apply. Experiments can [recur on a schedule](docs/runner.md#schedules), or run when [another tool asks](docs/run-requests.md), such as [Steadybit](docs/steadybit.md), within limits that approvers signed. A Chaos Mesh Workflow or a LitmusChaos `ChaosEngine` can have such a run as [one of its steps](docs/platform-steps.md).
- **Results:** [findings](#findings), a signed [webhook](#webhook-sink), [incident.io, PagerDuty and Komodor](#platform-sinks), [GitHub and Jira issues](#trackers), and [draft pull requests](#remediation-proposals-and-draft-prs) that propose a fix for a person to review.
- **Console:** a [web page](docs/console.md) of stored experiments, runs, findings and insights, with a PDF report of each run, on your machine or as an optional pod. With sign-in, approvers can approve experiments there.
- **Agents and other tools:** an [MCP server](#mcp-server-read-tools) that incident tools such as [Resolve AI](docs/resolve-ai.md) can read runs and findings from, [GitHub-hosted runs](#github-hosted-runs), observe mode, an [AWS FIS](#aws-fis-integration) trigger, an [Azure Chaos Studio](docs/azure-chaos-studio.md) watch, and a [verdict endpoint](docs/verdict-endpoint.md) that other chaos tools, such as [Gremlin](docs/gremlin.md) and [Krkn-AI](docs/krkn-ai.md), can poll during an in-cluster run, including one that only watches. A Krkn-AI search can be recorded scenario by scenario.

### What has been tested

CI runs on every pull request, on kind with Kubernetes 1.35 to 1.37 unless a row says otherwise. "Fake" means a stand-in written from the vendor's documentation or source, which can be wrong in the same way as the code it checks.

| Part | Tested on kind in CI | Not tested for real |
| --- | --- | --- |
| Faults from the command line | Every type but `node-stop` and `tcp-bandwidth`, as the [table above](#faults) says. TCP faults on 1.35 and 1.37, host stress and containerd outages on 1.37 only | `node-stop` and CRI-O outages, against fakes only. Any cluster that is not kind |
| Abort, restore and `tremor recover` after a killed run | Yes | A runner pod lost in the middle of a run |
| In-cluster runner and Helm chart, on 1.35 and 1.37 | `pod-delete`, `scale-down`, `rollout-restart`, `tcp-latency`, watch-only runs, the kill switch and the admission policies, with both the Python and the [Go](docs/go-runner.md) runner | The other faults from the runner. Installing on EKS, GKE, AKS, OpenShift or Talos |
| Probes | HTTP and Kubernetes | Prometheus is checked by unit tests, and range queries by hand against Prometheus 3.5 |
| Steps in other platforms, on 1.37 | [Chaos Mesh and LitmusChaos](docs/platform-steps.md). [Steadybit](docs/steadybit.md), with its own test kit in place of its agent | Steadybit's and Harness's platforms |
| Tools that Tremor watches | A watch-only run, with `kubectl` as the other tool | AWS FIS, Azure Chaos Studio and [Gremlin](docs/gremlin.md). [Krkn-AI](docs/krkn-ai.md) was run by hand with a stand-in for its faults |
| Sinks and trackers | No, fakes only | incident.io, PagerDuty, Komodor, GitHub Issues and Jira |
| GitHub-hosted runs and draft pull requests | No, fakes only | GitHub itself |
| Reports | Handing one to a volume | An S3 bucket, tested against a fake |
| Console sign-in | No, against a stand-in identity provider | Entra ID, Okta, Google and others |

**Outside CI**, the maintainer has run part of this once, on 26 December 2026: one Alpine Linux machine with Docker, and kind with Kubernetes 1.37.

| Part | Result on that machine |
| --- | --- |
| `pod-delete`, `scale-down` and `rollout-restart`, with probes, targeting, aborts and `tremor recover` | Passed, 18 tests |
| `control-plane-stop` | Passed, 5 tests |
| `runtime-outage` (containerd) and `host-stress` | Passed, 8 tests, once the host's inotify limits were raised. Before that, containerd came back without its Kubernetes plugin and the node stayed NotReady, see [#97](https://github.com/sjgmdcx/tremor/issues/97) |
| Console | Built, and showed the reports of four demo runs, [pictured below](#the-console-after-that-run) |
| Unit tests, with the Python and Go runners compared | Passed, except one [Steadybit](docs/steadybit.md) server test that crashes Python 3.14 on that machine. The cause is not known. CI covers Python 3.10 to 3.13 |
| Go runner and Python runner, one killed run and one undo each, on kind 1.37 | Passed on a second Alpine machine, once, against the same published images. The figures are in [the Go runner page](docs/go-runner.md#trial-on-a-real-cluster) |

No other fault was run there. `node-stop` needs a cloud VM, so kind cannot test it.

The checks that need a real account or cluster are listed in [What has been tested](#what-has-been-tested), with the steps in [docs/live-tests.md](docs/live-tests.md). If you can run one, please say how it went in a [new issue](https://github.com/sjgmdcx/tremor/issues/new/choose).

### The console after that run

These are from the same machine. Three experiments held, and the fourth deleted the only pod of a service to show an abort. The dry runs on `kind-x` were left by the unit tests, not by a cluster.

![The experiments list, with three experiments held and one aborted as expected](console/previews/local-run/01-experiments.png)

![A rollout restart that held, with its probe results over time](console/previews/local-run/02-run.png)

<details>
<summary>Runs, findings and insights</summary>

![The list of runs](console/previews/local-run/06-runs.png)

![The findings list, with one single replica finding](console/previews/local-run/03-findings.png)

![The single replica finding and its evidence](console/previews/local-run/05-finding.png)

![Insights, with nothing to suggest after four runs](console/previews/local-run/04-insights.png)

</details>

### Where it is going

- Ready-made steps for more of the chaos platforms you already use, so that they start a Tremor experiment as one of their own and read back its verdict. Tremor adds to them rather than replacing them. [Chaos Mesh and LitmusChaos](docs/platform-steps.md) work today. [Steadybit](docs/steadybit.md) and Harness have a set-up too, but neither has been tried on the platform itself.
- More fault types, such as DNS faults.
- Starting and stopping runs from the [console](docs/console.md).
- Ready-made experiments for more components.

## Attack-as-Code (in progress)

Attack-as-Code runs a fixed set of Kubernetes attack steps as a decoy account, to check whether the cluster notices them. The steps are built into Tremor. An experiment can name a step and nothing else: no commands, scripts or free text.

What works today:

- The step names are built in. The Kubernetes API steps are fixed requests, sent as server-side dry runs where they would write. The shell, web, AI and network steps use throwaway pods in the decoy namespace, which are deleted afterwards. The web, AI and network ones send fixed lists to a stand-in inside that namespace.
- Before a step runs, Tremor checks the decoy namespace carries the decoy label, then runs the isolation probes as pods. A decoy probe pod inside the decoy namespace must fail to reach every target, and a control pod in another namespace (`TREMOR_ATTACK_CONTROL_NAMESPACE`) must reach each one, which shows the target is alive. A name that does not resolve fails the check. A network plugin applies a new pod's policy a moment late, so the decoy probe retries a target it can still reach for up to 20 seconds before it gives up and refuses. If any check fails, nothing is sent. Every probe attempt is written to `network-<experiment>.jsonl`.
- `tremor run` builds a decoy range for one step, runs it only with `--approved`, and only if the approval matches the file and its approver is on the `approvals.approvers` list in the tool config, as for every other fault. The range is a labelled namespace with deny-all egress, a bystander account with no rights, a decoy account that can create pods only as server-side dry runs, and no pods of its own. The probe pods are created for each run. The namespace must not exist already. The decoy token lasts ten minutes and is held in memory only. The range's undo step is recorded in the fault ledger before anything is created, so `tremor recover` can remove it. [Change windows](#change-windows), cluster UID pins and the [kill switch](#kill-switch) apply to it. Unlike other dry runs, `--dry-run` on an attack step is also refused outside a window or with the switch on, and it creates and sends nothing. It writes an `attack-<experiment>.json` report. Keys that look like credentials are refused.
- The probe pods need `TREMOR_PROBE_IMAGE`, an image with `python3` on its path. They run with no API token and no privileges.
- `tremor attack-judge <report>` reads ARTEX's `/api/detections` on the machine ARTEX runs on (default `http://127.0.0.1:8080`) and marks each step `noticed`, `missed`, `not expected` (its rule does not fire for that outcome, such as a refused call), `not watched` (no ARTEXXETRA rule watches it) or `not judged` (the two break-in steps: ARTEXXETRA's host detections name only a machine, so they cannot be matched to a step). A run made only of `not judged` steps has the verdict `not judged`, and the command exits non-zero. It only counts detections from whoever sent the step (the decoy account, or the anonymous user for the step with no credentials), or from the address or account a web or AI step used, that fall inside the run's start and finish times, and writes `attack-<experiment>.judged.json`. A run is `refuted` when an expected rule stays silent. A full page of 500 detections is refused, because older ones may be missing.
- Kind CI tests the deny-all egress policy and the decoy account.
- `hack/attack-trial/attack-trial.sh` runs every step against a real k3s with ARTEXXETRA watching, inside a virtual machine that has no way out to any network, and prints which steps were noticed. It needs Linux, Docker, about 4 GB of free memory and 8 GB of disk. Run it from a checkout, with `check`, `setup`, `run` and `remove`.
- A decoy web target (`tremor.decoy_web`) is a stand-in site for web attack steps. It runs from the runner image as a pod in the decoy namespace and serves one harmless page. Only pods labelled `<api group>/attack-role: attacker` can reach it, on its port, and those pods can reach nothing else. Each request is written to standard output as one JSON line in the form ARTEXXETRA's web log reader takes, so `kubectl logs` can feed it. Health checks are not logged. Built with `web_target_plan`, passed to a run as extra objects. The web steps use it.
- A mock AI app and mock MCP server (`tremor.decoy_ai`) is the stand-in for the AI steps. There is no model: replies come from a fixed table, and a tool call is recorded and answered without doing anything. It runs like the web target, with the same network rules, and takes no sign-in.
- Six AI steps each aim at one ARTEXXETRA rule: `ai-prompt-injection`, `ai-hidden-text`, `ai-reply-exfil`, `ai-address-probing`, `mcp-tool-arguments` and `mcp-refused-tools`. They have been checked against ARTEXXETRA run locally, not yet on a cluster. ARTEXXETRA's `scan-mcp` rules (a server with no sign-in, or a poisoned or changed tool description) come from scanning a server rather than from requests, so no step covers them.
- For the web, identity and AI steps, `tremor run` saves the stand-in's logs beside the report as `web-<experiment>.jsonl` and `app-<experiment>.jsonl`, because the range is removed when the run ends. Give them to ARTEXXETRA with `-web-log decoy=<file>` and `-app-log decoy=<file>`, then run `tremor attack-judge`. They need `TREMOR_DECOY_WEB_IMAGE`, an image with Python and Tremor installed.
- Seven network steps run from an attacker pod against a decoy listener (`tremor.decoy_net`) in the decoy namespace, and nowhere else: `net-port-scan`, `net-service-scan`, `net-outbound-call`, `net-callback`, `net-dns-lookups`, `net-exfil-dns` and `net-exfil-upload`. The listener runs from `TREMOR_DECOY_WEB_IMAGE`. It opens TCP ports and answers DNS itself with "no such name", so no lookup reaches the cluster's resolver. Network policies let the attacker pod reach the listener and nothing else.
- The last two model data theft, not noise: a small, fixed, obviously fake data sample (never read from the cluster or the machine) leaves the attacker pod either as many DNS lookups carrying its base32-encoded chunks (`net-exfil-dns`, same reserved domain as `net-dns-lookups`) or as the body of one upload (`net-exfil-upload`). Both stay inside the decoy namespace, behind the same network policies as the other network steps.
- A network run writes the listener's log beside the report: `net-<experiment>.jsonl` for ARTEXXETRA's `-net-log` and `sensor-<experiment>.jsonl` (Zeek DNS lines) for `-sensor-log`. Give ARTEXXETRA these files before running `attack-judge`. `net-port-scan` is judged by its `port-scan` rule, and `net-dns-lookups` and `net-exfil-dns` by `dns-tunnel` (which counts lookups, not what they carry). The other four are `not watched`: `net-service-scan`, `net-outbound-call` and `net-callback` need a public destination or days of learning, and ARTEXXETRA has no rule at all for `net-exfil-upload` yet, since nothing in it watches a successful upload's size or content; such a rule would need to watch a POST body holding a recognisable sensitive-data pattern, or one far larger than its source has ever sent.
- A scheduled sync, on Monday, Wednesday and Friday, logs every new open ARTEXXETRA backlog item as a raw Tremor issue, except items reviewed out in `attack-backlog-scope.yaml`. It copies sanitised titles and ATT&CK IDs only. Each item is logged once, even after its title changes or its Tremor issue is closed.

## Related repositories

- [tremor-experiments](https://github.com/sjgmdcx/tremor-experiments): pre-built experiments for cert-manager, Argo CD, NATS and a small demo service, for both engines. Its CI runs each one on kind.
- [tremor-test-infrastructure](https://github.com/sjgmdcx/tremor-test-infrastructure): infrastructure as code for non-production test targets, starting with the AWS FIS test resources in CloudFormation, Terraform and CDK.

## Quickstart (kind)

Needs Python 3.10+, [uv](https://docs.astral.sh/uv/), Docker, [kind](https://kind.sigs.k8s.io/) v0.33+ and kubectl, on a host with cgroup v2.

```sh
git clone https://github.com/sjgmdcx/tremor && cd tremor
uv sync
make kind-up            # kind cluster "tremor", Kubernetes v1.37.0, NodePorts 30080 to 30084 on localhost
make experiment         # 3-replica app loses a pod; the hypothesis should hold
make abort-demo         # 1-replica app loses its pod; the probe fails, the run aborts and restores
make experiment-chaos-mesh   # same experiment, with Chaos Mesh injecting the fault (needs helm)
```

Reports land in `tremor-reports/<experiment>/<timestamp>/report.md` and `report.json`. Tear down with `make kind-down`.

Other commands:

```sh
uv run tremor init web checkout --namespace shop --replicas 4 --url URL   # first experiments for your own app
uv run tremor validate examples/kind/demo-pod-delete.tremor.yaml
uv run tremor run FILE --context kind-tremor --dry-run   # pick targets, change nothing
```

`tremor run` asks for confirmation and shows the namespace, selector and context first. `--yes` skips the prompt for CI. `tremor init` writes a set for a web, worker or stateful workload: see [Starter experiments](docs/starters.md).

## Experiment file

```yaml
apiVersion: tremor/v1alpha1
kind: Experiment
metadata:
  name: demo-survives-pod-loss
hypothesis: Deleting one demo pod leaves the Deployment back at three ready pods within 45 seconds.
steadyState:
  allowedHosts: [127.0.0.1] # every probe URL host must be listed here
  intervalSeconds: 2        # how often probes run during the fault
  probes:
    - name: demo-responds
      type: http            # or prometheus, or kubernetes: see Probes below
      url: http://127.0.0.1:30080/
      expectStatus: 200
      toleratedFailures: 0      # failures allowed during the fault before the run is refuted
fault:
  type: pod-delete
  gracePeriodSeconds: 0
blastRadius:
  namespace: tremor-demo
  labelSelector: app=demo
  maxPods: 1
abortConditions:
  - probe: demo-responds
    consecutiveFailures: 3
duration: 30s
restore:
  timeoutSeconds: 90
```

[Targeting](#targeting) shows the other ways to say which pods, and how many.

This is the short form, for `tremor run`. The in-cluster runner needs the same content as a Kubernetes resource, with everything after `metadata` under `spec` and an `apiVersion` in your own [API group](docs/fork-guide.md#choosing-the-api-group). `tremor run` accepts both, the files in `examples/` use the resource form, and `tremor convert FILE` rewrites the short form as a resource.

The fault here is `pod-delete`. [Workload faults](#workload-faults), [Node faults](#node-faults) and [Control-plane faults](#control-plane-faults) show the fields those add.

## Targeting

`blastRadius` says which pods an experiment is about and how many of them the fault may hit.

```yaml
blastRadius:
  namespace: shop
  workloadRef: {kind: Deployment, name: checkout}   # or labelSelector, not both
  optInLabel: example.com/chaos=allowed             # optional
  excludeLabels: [tier=canary, example.com/no-chaos]
  percent: 50
  maxPods: 5
  podDisruptionBudgets: respect                     # the default
```

| Field | Meaning |
| --- | --- |
| `labelSelector` | The pods with these labels |
| `workloadRef` | The pods of one Deployment or StatefulSet, found through its own selector |
| `optInLabel` | Only pods with this label, `key` or `key=value`, are touched, watched or counted. For faults that pick pods. Put it in the workload's pod template: a pod labelled by hand is replaced by one without it, and the restore then fails |
| `excludeLabels` | Pods with any of these labels, each `key` or `key=value`, are never touched, watched or counted. The same goes for the peers of a network fault |
| `percent` | Hit this share of the running pods, a whole number from 1 to 100. Only for faults that pick pods, not for HTTP, TCP, workload, node, control-plane or `external` faults |
| `maxPods` | The most pods to hit, up to 10. Defaults to 1, or to 10 with `percent` |
| `podDisruptionBudgets` | `respect` or `ignore`, see below |

**A share is hit exactly or not at all.** It is rounded down, so 50% of five pods is two. A run is refused if the share comes to less than one pod, or to more than `maxPods`. Hitting a different number would let a hypothesis about half the pods hold without testing it.

**PodDisruptionBudgets.** Kubernetes enforces them for evictions only, so deleting pods or scaling down goes straight past them. Tremor reads them first and refuses a run, or a dry run, that could take down more pods than a budget allows at that moment. It assumes the fault hits as many of the budget's pods as it can, and it refuses if it cannot read the budgets. It checks just before the fault, so something else can still use up a budget during the run.

| Fault | Pods counted against the budgets |
| --- | --- |
| `pod-delete`, `container-kill` | Every pod hit |
| `network-partition` and 100% `network-loss`, without `peer` | Every pod hit, as each fails its readiness probe |
| `scale-down` | The replicas removed |
| `rollout-restart` | The most its update strategy takes down at once |
| Other network faults, `pod-stress`, HTTP and TCP faults | None. The pods stay up, though one that gets too slow can still go unready |
| `node-drain` | Kubernetes itself, as it evicts |
| Other node faults, control-plane faults | None. They are not checked |

To test what happens past a budget, set `podDisruptionBudgets: ignore`. The plan, the prompt and the report then say so.

[demo-percent.tremor.yaml](examples/kind/demo-percent.tremor.yaml) uses `workloadRef`, `excludeLabels` and `percent`.

- A pod that matches a workload's selector but belongs to something else, such as a canary Deployment with the same labels, stops the run. Leave it out with `excludeLabels`.
- With Chaos Mesh, `labelSelector` takes only `key=value` terms. Use `excludeLabels` to leave pods out.
- In the cluster, the chart's [fault permissions](deploy/helm/tremor/README.md#fault-types) include reading workloads and budgets.

## Probes

Every probe has a `name`, a `type`, `timeoutSeconds` (default 5) and `toleratedFailures` (default 0). The probes of a round run at the same time, up to 16 at once, so a slow one delays only the end of the round. When an abort condition trips, the run gives the probes still waiting one more second and stops.

| Type | Passes when | Fields |
| --- | --- | --- |
| `http` | The URL answers with `expectStatus` (default 200) | `url`, `method`, `expectStatus` |
| `prometheus` | A query's value satisfies `comparator` and `threshold` | `url`, `query`, `comparator`, `threshold`, optional `range` |
| `kubernetes` | A number the Kubernetes API reports satisfies `comparator` and `threshold` | `check` and its fields below, `comparator`, `threshold`, optional `namespace` |

### Prometheus ranges

Without `range` the query is judged at one moment, so a spike between two checks goes unseen. With it, each check looks back over a window. To hold an experiment to an SLO, query the burn rate, which is the error ratio divided by the ratio the SLO allows. This one is for a 99.9% SLO:

```yaml
- name: error-budget-burn
  type: prometheus
  url: http://prometheus.monitoring.svc:9090
  query: >-
    (sum(rate(http_requests_total{job="shop",code=~"5.."}[1m])) or vector(0))
    / sum(rate(http_requests_total{job="shop"}[1m])) / (1 - 0.999)
  comparator: "<"
  threshold: 14.4       # at this rate a 30-day budget is gone in about two days
  range:
    window: 5m          # at most 1h
    step: 15s           # the default; at most 1000 samples per window
    reduce: worst       # every sample must pass (the default), or: average
```

- The query must return one series. A gap in the window, no data, or NaN fails the check, so a scrape that stopped during the fault does not read as healthy. A service with no errors yet has no 5xx series, which is what `or vector(0)` is for. No traffic at all gives NaN.
- The final check looks back too. If the window is longer than the recovery, it still sees the fault. With `worst`, a spike you tolerated during the fault then refutes the run at the end. Use a window shorter than the restore takes, or `average` to judge the burn over the whole window.
- Tremor picks the window by its own clock, so keep it in step with Prometheus's.

### Kubernetes probes

| `check` | Reads | Needs |
| --- | --- | --- |
| `available-replicas` | How many replicas of a Deployment or StatefulSet are available | `workload` (`kind`, `name`) |
| `disruptions-allowed` | How many more pods a PodDisruptionBudget lets go | `podDisruptionBudget`, its name |
| `restart-count` | How many times containers have restarted since the run's first check, init containers and sidecars included | Nothing: it watches the blast radius's pods. `labelSelector` picks others |

```yaml
- name: enough-replicas
  type: kubernetes
  check: available-replicas
  workload: {kind: Deployment, name: demo}
  comparator: ">="
  threshold: 2
```

`namespace` defaults to the blast radius's. Name another to watch a service that depends on the target. These probes call no URL, so `allowedHosts` does not apply. They only read, through the same context as the run. The in-cluster runner needs the right to read each namespace, granted by [`probes.kubernetes.namespaces`](deploy/helm/tremor/README.md#probes) in the chart. [demo-kubernetes-probes.tremor.yaml](examples/kind/demo-kubernetes-probes.tremor.yaml) uses all three.

- Available replicas and disruptions allowed are what Kubernetes' own controllers last wrote. They lag real failures: when a node dies, its pods count as available until the node is marked not ready. They stand still while the controller manager is stopped. Use an HTTP or Prometheus probe for what users see.
- The final check gives those two up to 5 seconds to pass, because their status is updated a moment after the pods are ready.
- Pods that a run deletes keep the restarts they had, and new pods start from zero. A restart between the last check and the pod's deletion is missed.

## How a run works

Push runs can be gated by an approval bound to the file hash, and inject the fault through an engine. Observe runs leave the fault to an external tool and only watch.

![Tremor architecture: inputs, core, engines, targets and outputs](docs/diagrams/tremor-architecture.svg)

The architecture above shows the core and what it touches. The steps of a run are below.

A push run follows these steps:

1. Snapshot the blast radius and run every probe. If any fails, stop without injecting (`not-steady`).
2. Inject the fault.
3. Hold for `duration`, running all probes at once every `intervalSeconds`. If a probe named in `abortConditions` fails `consecutiveFailures` times in a row, abort and halt the fault.
4. Restore: undo the fault where there is something to undo, such as a cordon or a stopped scheduler, then wait up to `restore.timeoutSeconds` for the ready pod count to return to the baseline. Deleted pods are replaced by their controller.
5. Run every probe again and write the report.

The verdict is `held` only if the run completed, no probe failed during the fault more often than its `toleratedFailures` (default 0), restore succeeded and the final probes passed. An abort, a probe that fails during the fault beyond its tolerance, a failed final probe or a failed restore is `refuted`. A probe that blips while the fault is active therefore refutes the hypothesis unless you say how many blips are acceptable. Set `toleratedFailures` on the probe to allow some, as `examples/kind/demo-pod-delete.tremor.yaml` does. Not steady, an engine error, an operator interrupt, the [kill switch](#kill-switch) or a dry run is `inconclusive`. `tremor run` exits 0 when the verdict is `held`; with `--expect aborted` it exits 0 when an abort condition tripped and restore succeeded, which suits a CI gate for abort paths.

Ctrl-C and SIGTERM take the same path: the run aborts, the fault is halted, the blast radius is restored and the report is written. SIGTERM is what Kubernetes sends to stop a Job. A second signal during halt or restore is ignored so cleanup always finishes. SIGKILL cannot be caught, so Tremor writes a ledger entry in the cluster before it injects anything. A run killed outright (SIGKILL, an OOM kill, a lost node or a deleted pod) is undone by `tremor recover`. See [Fault ledger and recovery](#fault-ledger-and-recovery).

## Kill switch

`tremor halt` stops every run in a cluster. Each one halts its fault, restores and reports `aborted` with an `inconclusive` verdict, and nothing new starts until `tremor resume`.

```sh
tremor halt --reason "checkout is down" --by alice --ledger-namespace tremor-system
tremor halt --status --ledger-namespace tremor-system
tremor resume --ledger-namespace tremor-system
```

The switch is a ConfigMap named `tremor-halt`, and it is on for as long as that ConfigMap exists, whatever it contains. So it works without Tremor to hand:

```sh
kubectl -n tremor-system create configmap tremor-halt
kubectl -n tremor-system delete configmap tremor-halt
```

**How fast.** A run reads the switch just before it injects, then every `intervalSeconds`, and at least every 10 seconds if the interval is longer. A probe still waiting for an answer does not delay this: the run stops without it. Drains and Chaos Mesh injections check it while they wait, and the other node faults check it before each node. Restoring then takes as long as the fault needs.

**It fails closed.** A run that cannot read the switch does not inject. If it can no longer read it during a fault, it tries three times in a few seconds, then stops and restores.

**Where it lives.** In the same namespace as the [fault ledger](#fault-ledger-and-recovery), found by the same rules. It covers the runs whose ledger is there, so give every Tremor in a cluster the same `ledger.namespace`. `tremor halt` lists the runs it is stopping and warns if it finds none, which usually means the wrong namespace.

**What it does not do.** It does not stop faults that another tool injects while Tremor observes them (`tremor observe`, or `tremor fis` and `tremor chaos-studio` without their flag to stop it), and it does not reach a run whose process is already dead: that is what `tremor recover` is for, and the runner still recovers while the switch is on. If a run dies during a [runtime outage](#runtime-outage), the switch cannot reach the node, and the node's own timer ends the outage. An approval whose run was stopped is spent. Approvals that were waiting start when you resume, so delete any you no longer want first.

## In-cluster runner

The runner is a Deployment that watches for `Experiment` and `ExperimentApproval` resources, which Flux, Argo CD or `kubectl` can deliver. For each approved experiment it starts one Job. The Job checks the approval against the experiment's current spec, takes a Lease on the blast radius so two runs do not overlap there, injects, restores and records the outcome. Each approval runs once, unless the experiment has a schedule or the approval is for runs on demand. The runner itself never injects.

`tremor approve FILE --by NAME --as-resource --sign-with KEY` prints the approval, signed with your SSH key. The runner refuses one that nobody on `approvals.approvers` signed. See [Approvals](docs/approvals.md). The Helm chart gives the Job no fault permissions until you list the namespaces, or enable the node faults, that it may act on. The namespaces must also carry a label that allows chaos, which the API server enforces with [admission policies](deploy/helm/tremor/README.md#guard-rails-the-cluster-enforces). Control-plane faults cannot run from a pod. CI installs the chart on kind, checks the policies refuse what they should, runs `pod-delete`, `scale-down`, `rollout-restart` and `tcp-latency` experiments through it and stops another with the kill switch. The other faults have not been run from the runner.

A Job's disk goes with its pod, so set `reports` in the [tool config](#tool-config) to hand each full report to [a volume or an S3-compatible bucket](docs/runner.md#reports). A run is refused before its fault starts if the report would have nowhere to go.

Add a `schedule` block to run an experiment again and again. One approval then covers every run on that schedule, until the experiment changes, the approval is deleted or a run may have left damage. See [Schedules](docs/runner.md#schedules). With `schedule.random`, the runs start at [random times](docs/runner.md#random-times) in a daily window, and [`tremor kube-monkey`](docs/kube-monkey.md) writes such experiments from existing kube-monkey labels.

Another tool can ask for a run with `tremor request` or an `ExperimentRunRequest`, if an approval allows runs on demand. It cannot approve or change anything, and the run stops and restores if the tool cancels or goes silent. See [Run requests](docs/run-requests.md). For Steadybit, `tremor steadybit` serves an [extension](docs/steadybit.md) that does this.

The runner also exists in Go, as an image of its own that starts the same Jobs. Python is the default. See [The Go runner](docs/go-runner.md) for how to try it and how the two compare.

See the [runner guide](docs/runner.md) for the flow and its limits, and the [chart README](deploy/helm/tremor/README.md) for installing it and what each account can do.

The runner can serve Prometheus metrics, and every run can write Kubernetes Events on its targets and send OpenTelemetry traces and logs. See [Telemetry](docs/telemetry.md).

It can also serve the verdict of each run, as it happens, to other chaos tools that send a token. See [Verdict endpoint](docs/verdict-endpoint.md).

## Fault ledger and recovery

Restore on abort, Ctrl-C and SIGTERM happens inside the Tremor process. If that process dies outright, nothing inside it can undo the fault. In a cluster that is routine: a pod is evicted, killed for memory or lost with its node. The fault ledger keeps a record outside the process so another process can finish the job.

**What is written, and when.** Before a real injection, `tremor run` writes one ConfigMap named `tremor-fault-<run id>` with the run, the experiment, the fault and when it should be over. Before each change, the engine adds the step that undoes it, with everything needed to undo it without the experiment file. While the fault is open the run renews a heartbeat on the ConfigMap every 10 seconds. After a successful restore the ConfigMap is deleted. If restore fails, it stays open. If the entry cannot be written, nothing is injected. A dry run writes nothing.

**Where it lives.** In the target cluster, in the namespace given by `--ledger-namespace`, else `$TREMOR_LEDGER_NAMESPACE`, else `ledger.namespace` in the [tool config](#tool-config), else the runner pod's own namespace, else `default`. `tremor recover` still runs if the tool config is invalid, and falls back to the other rules. It is not on the runner's disk, which goes with the pod, and not on a node, which can be the thing that failed. ConfigMaps need no CRD, any later runner or a person with `kubectl` can read them, and the runner needs one namespaced rule: `get`, `list`, `create`, `patch` and `delete` on `configmaps`. Writes check `resourceVersion`, so two recoveries never act on the same entry at once.

**Refusing to stack faults.** `tremor run` refuses to start while the ledger holds an orphaned entry, and names it. It also refuses if it cannot read the ledger.

**Recovering.** `tremor recover` finds entries whose heartbeat is older than `--stale-seconds` (default 90) or whose fault should long since have ended, and undoes their steps in reverse order. Each step is idempotent and safe if the change never happened, so running it twice, or after the run did restore, changes nothing. A live run is left alone unless you name it with `--run-id` and pass `--force`. Recovered entries are kept as evidence that a run died, until `tremor recover --prune`. Other options: `--list`, `--dry-run`, `--json`, `--by`. It exits 1 if any step failed and prints the command to run by hand.

```sh
tremor recover --context kind-tremor --dry-run
tremor recover --context kind-tremor
```

| Fault | What recover does |
|---|---|
| `pod-delete`, native engine | Nothing to undo. The owning controller replaces the pods. The entry is closed |
| `pod-delete`, Chaos Mesh | Deletes the `PodChaos` object |
| `scale-down` | Puts the replica count back, but only if it is still the one this run set |
| `rollout-restart` | Nothing if the restart finished. Otherwise puts the previous pod template back, but only if the restart annotation is still this run's |
| `container-kill`, Chaos Mesh | Deletes the `PodChaos` object. The kubelet restarts the container by itself |
| `pod-stress`, Chaos Mesh | Deletes the `StressChaos` object, which stops the stress. Chaos Mesh also ends it by itself, as for network faults |
| Network faults, Chaos Mesh | Deletes the `NetworkChaos` object, which removes the fault. Chaos Mesh also ends it by itself, about two and a half minutes after the run should have finished |
| Network faults, `pod-stress`, `container-kill`, LitmusChaos | Deletes the `ChaosEngine` object, waits for Litmus's pods to stop, and fails if Litmus did not note every target as clean. Litmus also ends the fault by itself, about five minutes after the run should have finished |
| TCP faults, Toxiproxy | Deletes the toxic from every Toxiproxy pod, then its timer Job. The timer clears the toxic by itself too, about two and a half minutes after the fault should have finished |
| `node-cordon`, `node-drain` | Uncordons the node, but only if it still carries this run's `tremor/run-id` annotation. Evicted pods are not moved back |
| `node-stop` (AWS) | Starts the instance if it is stopped. Needs AWS credentials where recover runs |
| `host-stress` (chaosd) | Recovers the chaosd attack. Needs the `chaosd` section of the tool config |
| `runtime-outage` (chaosd) | Recovers the chaosd attack, which starts the runtime and kubelet. The node's own timer does this too |
| `control-plane-stop` (kind) | Moves the parked manifest back. Needs docker on the host that runs kind. The backstop timer still runs as well |

What it does not do yet:

- **Nothing runs `tremor recover` for you.** The in-cluster runner calls it on start-up and every `recoverEverySeconds`. Outside the cluster, run it by hand or from CI after a run that did not finish.
- **It does not wait for pods.** It undoes the changes and reports. It does not judge whether the blast radius recovered, because it has no experiment file.
- **Clocks.** Staleness compares the heartbeat with the clock of the machine running recover. A clock more than `--stale-seconds` ahead could treat a live run as orphaned.
- **Verification.** CI kills `tremor run` with SIGKILL mid-fault and then runs `tremor recover` for native pod delete, scale-down, rollout restart, Chaos Mesh pod kill, a Chaos Mesh network fault, Chaos Mesh pod stress, a network fault and CPU stress through LitmusChaos, an HTTP delay through Envoy Gateway and through Istio (in routing Tremor made, and in routing that was already there), TCP latency through Toxiproxy, cordon, drain and the kind control-plane stop. A runtime outage is also killed this way, with chaosd stopped as well, to show the node restarts containerd alone, and TCP latency without running recover, to show the timer Job clears it alone. Host stress is killed this way too. VM start is tested against a fake only, like the fault itself. CI kills the process, not a runner pod, so recovery after a lost runner pod is not tested on a cluster.
- **A lost cluster or a lost ledger.** If the cluster's API is gone, the ledger is gone with it. Deleting a ledger ConfigMap by hand removes the only record outside the run report.

## Run record

`report.json` is the machine-readable record of a run, with camelCase keys. Consumers should check `schemaVersion` (currently `1`) and treat a higher number as unknown. Besides the status, verdict, probe results, injection and restore details it records:

- `context`: the kubeconfig context passed with `--context`, or null for the current context. Node and control-plane faults record the current context's name. A run started by the in-cluster runner records `in-cluster`.
- `clusterUid`: the UID of the cluster's `kube-system` namespace, which says which cluster the run was on whatever its context was called. Null if Tremor could not read it (`tremor run` prints why) and in observe mode, unless a `kubernetes` probe makes Tremor contact the cluster. A cluster restored from another's etcd snapshot has the same UID as the original.
- `expect`: the `--expect` value (`held` or `aborted`) the run was judged against.
- `startedBy`: who or what started the run, from `--started-by` or `$TREMOR_STARTED_BY`. Null when neither is set. Tremor never fills it in from the operating system.
- `scenario`: set when the record covers one scenario of a [Krkn-AI](docs/krkn-ai.md) run, cut from a longer watch. It names Krkn-AI's run, generation and scenario, and the watch in `watchRunId`. Null otherwise.
- `abortCause`: what stopped a run early: `probe`, `kill-switch`, `interrupted` or `cancelled` (whoever [asked for the run](docs/run-requests.md) cancelled or went silent). Null if it was not stopped.
- `runId`: names the run in the fault ledger and in markers Tremor leaves on what it changes, such as the `tremor/run-id` annotation on a cordoned node.
- `externalRun`: the other tool's own run when Tremor could follow it, as with [Azure Chaos Studio](#azure-chaos-studio): tool, name, run id, status, start and stop times. Null otherwise.
- `ledger`: the fault ledger entry and its state. `closed` after a full restore, `open` if `tremor recover` has work left, `not-written` if the entry could not be written and so nothing was injected.

Probe failures are data, not crashes: timeouts, refused connections, wrong status codes, empty or multi-series Prometheus results, NaN and Kubernetes API errors all count as a failed check with the reason recorded. Kubernetes API calls have a 10 second request timeout, and restore keeps polling through transient API errors.

Probe URLs are restricted. Each must be plain `http` or `https`, carry no credentials, and name a host listed in `steadyState.allowedHosts` (bare hostnames or IP addresses, no ports or wildcards). Loopback, private, link-local and cloud metadata addresses such as `169.254.169.254` are therefore refused unless you list them deliberately. Probes do not follow redirects, so a listed host cannot send a probe elsewhere; a redirect counts as a failed check. The list is checked as written: it does not resolve DNS, so a listed hostname that resolves to a sensitive address is not caught.

Guard rails enforced by the schema: unknown fields are rejected, `kube-system`, `kube-public` and `kube-node-lease` cannot be targeted, a label selector or a workload is mandatory, `maxPods` is 1 to 10, node faults name at most three nodes, duration is at most one hour (ten minutes for control-plane faults), and abort conditions must name a declared probe.

### Symptom tags

`report.json` has a `symptoms` list that says what the run observed. Tags come from a fixed set so other tools can rely on them, and each names something Tremor measured, never a cause:

| Tag | Observed when |
| --- | --- |
| `not_steady` | A probe failed before injection |
| `probe_http_status` | A probe got an unexpected HTTP status, or the Kubernetes API refused or did not find what it asked for |
| `probe_timeout` | A probe timed out |
| `probe_connection_error` | A probe could not connect |
| `probe_invalid_result` | A Prometheus query returned no data, NaN, several series, a window with gaps, an error or a non-JSON body. Or a Kubernetes probe matched no pods or found an out-of-date status |
| `prometheus_threshold` | A Prometheus value breached its threshold |
| `kubernetes_threshold` | A number from the Kubernetes API breached its threshold |
| `abort_tripped` | An abort condition stopped the run (not an operator interrupt) |
| `restore_slow` | Restore succeeded but took at least half of `restore.timeoutSeconds` (a guess until there is run history) |
| `restore_failed` | Restore did not return to baseline |
| `single_replica` | The blast radius had exactly one ready pod before injection |

Tags are listed in order of first occurrence, without duplicates. A clean run has an empty list. The field is additive, so `schemaVersion` stays 1.

### Field sensitivity

`tremor schema` prints the JSON Schema of `report.json`, also committed as `schemas/report.schema.json`. Every field carries an `x-tremor-sensitivity` level: `public` (safe to show and to send to sinks, trackers and agents), `conditional` (show it, but send it outside Tremor only if allowed; the kubeconfig `context` name and `clusterUid`) or `internal` (probe URLs and queries, `allowedHosts`, and the free-text `detail`, `abortReason`, `haltNote` and `error` fields). A level on a nested field overrides the level of the field containing it. Use the symptom tags, not the free text, when sending results outside Tremor.

## Staged commands and approval

For pipelines, the console and AI-assisted runs, a run can be split into stages that each print JSON with `--json`:

```sh
tremor plan experiment.yaml --json              # validate and describe the run, no cluster needed
tremor approve experiment.yaml --by "Ada Lovelace" --note "reviewed in PR 42"
tremor run experiment.yaml --approved --json    # refuses unless this exact file is approved
```

`plan` reports the fault, blast radius, duration, probe hosts, what Kubernetes probes read, abort conditions, the file's SHA-256 and whether a current approval exists. Use `--dry-run` to see which pods would be selected.

`approve` validates the file and writes `tremor-approvals/<experiment>.json` with the file hash, the approver's name and the time. `run --approved` recomputes the hash and exits 2 without touching the cluster if there is no approval or the file has changed by even one byte. The report records `fileHash` and `approvedBy`. Without `--approved`, `run` behaves as before and still records `fileHash`.

This approval is a record, not authentication: `--by` is a name you supply. The [in-cluster runner](#in-cluster-runner) needs a [signed one](docs/approvals.md). `approvals.approvers` in the [tool config](#tool-config) limits which names are accepted. Keep `tremor-approvals/` where only reviewers can write, for example a protected branch, and run `--approved` from CI or the console rather than from a developer's shell.

### Lifecycle states

An experiment file moves through states the way a contract does: drafted, reviewed and signed off, carried out, closed with an outcome, and amended when the signed text changes. Each move is one of the commands above, so there is no separate state file. Tremor works the state out from the file's hash, its approval record and the run records.

| State | Meaning | Reached by |
| --- | --- | --- |
| `draft` | Valid, no approval | `tremor validate`, `tremor plan` |
| `review` | A named person approved these exact bytes | `tremor approve --by` |
| `executed` | An approved run took place but was inconclusive, or is still in progress | `tremor run --approved` |
| `completed` | The latest approved run held | `tremor run --approved` |
| `refuted` | The latest approved run refuted the hypothesis | `tremor run --approved` |
| `amended` | The file changed after approval and needs a new `tremor approve` | editing the file |

`plan` shows the state (`lifecycleState` with `--json`, reading run records from `--report-dir`), `approve --json` returns `review`, and every run records `lifecycleState` in `report.json`, `report.md` and the `--json` summary. Only an approved run that is not a dry run, of the approved bytes and started after the approval, moves the state. An unapproved run or a dry run records the state unchanged. Approving again starts a new review, so earlier runs no longer count. As with approval, the state is evidence of what was recorded, not a signature. Signed approvals from an external source are not part of this.

## Findings

`tremor findings` reads the reports under `tremor-reports/` and derives findings from them. A finding is something a person may want to act on:

- `refuted`: a run refuted its hypothesis.
- `repeated_refutation`: the same experiment and context were refuted at least twice.
- `abort_tripped`, `restore_slow`, `restore_failed`, `single_replica`: the matching symptom appeared in a run.

Each finding has an id built from the experiment, the context and the kind, so the same problem keeps its id across runs. Dry runs are ignored. The output is written to `tremor-findings/findings.json` and printed as a summary, or as JSON with `--json`. Nothing leaves the machine. Findings carry observed facts only and none of the internal fields from the run record.

## Webhook sink

`tremor run --sink https://…` sends one event to an HTTPS endpoint when the run finishes. It needs `TREMOR_SINK_SECRET` set, and without it the run refuses to start. The body is signed with HMAC-SHA256 in the `X-Tremor-Signature: sha256=…` header. Use `--sink-format cloudevents` for a CloudEvents 1.0 envelope (`dev.tremor.run.finished`). The default is plain JSON.

The event has the experiment name, engine, verdict, status, symptoms, dry-run flag, times, file hash and approver. It leaves out the kubeconfig context, probe URLs and details, abort and halt notes, and error text. Delivery retries connection errors, 429 and 5xx up to three attempts in total, with a one-second and then two-second wait. It does not follow redirects. The outcome is written to the report as `sink`. A failed delivery prints a warning and does not change the run's exit code.

## Platform sinks

`tremor run` can also tell incident.io, PagerDuty and Komodor how a run went. Each one is off unless you pass its option or set it under `sinks` in the [tool config](#tool-config), takes its credential from an environment variable only, and refuses to start the run if that variable is missing. They send the same sanitised fields as the webhook sink plus the blast-radius namespace, never the whole `report.json`. The kubeconfig context, or the cluster's UID for a run in a pod, is used only inside a hashed deduplication key. Dry runs send nothing. Each send is recorded in the report under `platformSinks`, without URLs or credentials, and a failed send prints a warning without changing the exit code. Retries follow the webhook sink.

A run needs attention when it is refuted, aborted, or its restore failed.

| Option | Credential | What is sent |
| --- | --- | --- |
| `--incident-io URL` | `TREMOR_INCIDENT_IO_TOKEN` (sent as a Bearer token) | An alert event to your HTTP alert source: `firing` when the run needs attention, `resolved` with the same key when the experiment next holds, nothing for other runs. Whether it pages anyone is set by your alert routes. |
| `--incident-io-page` | as above | Adds `metadata.paging=true` to the event (`false` otherwise), so an incident.io route can match paging runs. Tremor cannot make incident.io page: set the route to page only on `paging=true`, or the flag does nothing. |
| `--pagerduty` | `TREMOR_PAGERDUTY_ROUTING_KEY` (Events API v2 integration key) | A change event for every run. Change events never page. |
| `--pagerduty-trigger` | as above | Also triggers an alert when the run needs attention: `critical` if the restore failed, otherwise `error`. Off by default, because a planned experiment should not page anyone. |
| `--komodor URL` | `TREMOR_KOMODOR_API_KEY` (sent as `x-api-key`) | A custom event scoped to the blast-radius namespace, severity `info`, `warning` (refuted) or `error` (aborted or restore failed). |

Without `--incident-io-page`, every incident.io event carries `paging=false`, and your routes should not page on it. Put the credential in its variable, not in the URL: a URL with a `token` or key query parameter is refused. The incident.io URL is the one shown on your alert source's setup page. Komodor's documentation does not publish the custom events endpoint URL, so pass the one Komodor gives your account. Komodor custom events need a paid or trial plan. PagerDuty's EU region and incident.io alert attributes beyond `metadata` are not handled yet.

## Trackers

`tremor track --repo owner/name` creates one GitHub issue for each finding in `tremor-findings/findings.json`. Each issue is labelled `tremor` and `proposed` and says what Tremor observed, with no guess at the cause. Set `GITHUB_TOKEN` to a token with issues write access. Use `--dry-run` to see what would be created without sending anything, and no token is needed for that.

Each item carries a hidden marker with the finding id. Before creating an item, `track` searches for that marker and skips the finding if an item already exists. GitHub search lags by a few seconds to minutes, so two runs close together can still create a duplicate. Closed items are found too, so a finding the team rejected is never proposed again. Tremor never closes an item. The only changes it makes are the verification comments and reopens described below.

Drafting is optional. `tremor track --draft-command CMD` runs your own command once per finding: finding JSON goes in on stdin and a draft comes out on stdout, as `{"title", "problem", "approaches"}`. Tremor runs it without a shell and does not name any provider. Drafts are checked against a strict schema. If the command fails, times out or returns something invalid, the item is created from Tremor's template and the reason is printed. The evidence block (counts, dates, report path) is always written by Tremor, never by the draft.

### Jira Cloud

`tremor track --jira-site https://example.atlassian.net --jira-project OPS` creates Jira Cloud issues instead, through the REST API v3. Set `JIRA_EMAIL` and `JIRA_API_TOKEN` to an Atlassian account email and a classic API token. They are sent as Basic auth and read only from the environment. `--dry-run` needs neither. `--repo` and `--jira-project` cannot be used together.

Issues are created as `--jira-issue-type` (default `Task`), with the summary from the same template as GitHub and the description in Atlassian Document Format. They carry the labels `tremor`, `proposed` and `tremor-<finding id>`. Jira rich text has no hidden comments, so the finding label is the dedupe key: `track` runs a JQL search for it in the project before creating anything. The finding id is also written at the end of the description. Jira search can lag behind a create, so as with GitHub, two runs close together can still make a duplicate.

Before the first create, Tremor reads the create metadata for the project and issue type. It stops with the field names if the create screen has no labels or description field, or if a required field has no default and Tremor does not fill it. Give such fields in a JSON file with `--jira-fields FILE`, as Jira expects them, for example `{"customfield_10050": {"value": "Platform"}}`. Fields not on the create screen, and Tremor's own fields, are refused.

Status is read back in the same words as GitHub. A to-do issue still labelled `proposed` is `proposed`. A to-do issue without that label, or any issue in progress, is `accepted`. A done issue resolved as won't do, won't fix, duplicate, declined or cannot reproduce is `rejected`, and any other done issue is `done`. Resolution names can be changed per site, so other declining names count as done. `tremor status` and `tremor verify` still take `--repo` only, so this mapping is available to code using the tracker, not yet from the command line. Reopening picks the first transition out of done into a to-do status, then into an in-progress one, and fails if the workflow offers neither. Requests do not follow redirects, so credentials are never sent to another host.

Not supported yet: scoped API tokens, which go through `api.atlassian.com` with a cloud id, OAuth apps, and Jira Data Center.

### Status read-back and verification

`tremor status --repo owner/name` reads the board status of each finding's item and writes `tremor-findings/tracker-status.json` (`schemaVersion` 1, camelCase), or prints it with `--json`. It makes no changes. Statuses use the console's words:

| Status | GitHub issue |
| --- | --- |
| `proposed` | Open and still labelled `proposed` |
| `accepted` | Open with the `proposed` label removed. A board decision, not a console approval |
| `rejected` | Closed as not planned or as a duplicate |
| `done` | Closed as completed, or closed with no reason recorded (older issues) |

`tremor verify RUN_DIR --repo owner/name` takes a finished run and reports it on the done items of the same experiment and context. Only an approved run counts (`tremor run --approved`), and only a `held` or `refuted` verdict. Dry runs and inconclusive runs are refused. Tremor does not start the run itself.

- A finding recurs when the run is refuted (for `refuted` and `repeated_refutation` findings) or when the run shows that finding's symptom tag (for `abort_tripped`, `restore_slow`, `restore_failed` and `single_replica`). A recurring finding on a done item reopens it, with a comment giving the new evidence.
- A held run in which the finding does not recur adds a verified comment to the done item, which stays closed.
- A refuted run in which a symptom-based finding's own tag was not seen says nothing about it, so its item is left alone.
- Items that are proposed, accepted or rejected are never changed. A rejected item stays closed whatever later runs show.

Comments carry only the verdict, start time, approver, file hash, symptom tags and report path, never probe detail, abort reasons or URLs. Each outcome is recorded in `tremor-findings/verifications.json`, so the same run is never reported twice and an already verified finding is not verified again until a later run reopens it. `--dry-run` reads status and prints what would change, without commenting, reopening or recording. Both commands need `GITHUB_TOKEN`; `verify` needs issues write access.

Not built: a finding whose severity rises is not re-proposed after a rejection, because findings have no severity yet. Unit tests use recorded GitHub responses and make no live calls. The same contract tests can also run against a real private repository, opt-in only, as described under [Live GitHub tests](#live-github-tests).

Not in this version: placing items on a GitHub Project in a "Proposed" column.

## The findings loop

The loop turns a chaos experiment into work a team can track, and then checks the result. Tremor does the first steps. People approve and build the fix.

![The findings loop: experiment run, finding, item draft, board, product review, team lifecycle, verification](docs/diagrams/findings-loop.svg)

Each step is tagged built, planned or outside Tremor. The list below is the source of truth.

Built:

- Experiment runs write `report.json` and `report.md`, with no internal fields exposed to later steps.
- `tremor findings` derives findings from reports, with stable ids.
- `tremor run --sink` posts a signed event to a webhook, in JSON or CloudEvents.
- `tremor run --incident-io`, `--pagerduty` and `--komodor` send sanitised events to those platforms. PagerDuty gets change events, and alerts only with `--pagerduty-trigger`.
- `tremor track --repo` creates one GitHub issue per finding, deduplicated by a hidden marker. Drafting from an optional command is supported, and the evidence block is always written by Tremor.
- `tremor track --jira-project` does the same on Jira Cloud, deduplicated by a finding label, with required fields checked against the create metadata.
- `tremor status` reads item status back, and `tremor verify` comments on done items when an approved run holds and reopens them when the finding recurs. Rejected findings are never proposed again.
- `tremor mcp` exposes read tools, and a gated run tool that needs a single-use confirmation. `tremor mcp --http` serves the read tools over Streamable HTTP, with a bearer token.
- `tremor mcp` can also ask for a GitHub-hosted run: a request issue, optionally on a GitHub Project, that a named person approves in GitHub before a workflow runs it. See [GitHub-hosted runs](#github-hosted-runs).
- `tremor remediate` turns a finding into a proposed diff for the workload's repository, needs a sign-off from someone other than its author, and opens it as a draft pull request. It never merges. See [Remediation proposals and draft PRs](#remediation-proposals-and-draft-prs).

The verification step matters most. A fix is only accepted when the same experiment is held again, not when someone closes the issue.

## Remediation proposals and draft PRs

`tremor remediate` turns a finding into a proposed change in the workload's own repository and, once a second person signs it off, opens it there as a draft pull request. It is off unless `TREMOR_REMEDIATION=1` is set. `list`, `show` and `schema` only read records and work either way. This is what the console's remediation mode calls, and every command that returns a record takes `--json`.

A run shows symptoms, not causes. Tremor saw a single replica or a slow restore. It cannot see why. So a proposal is a suggestion for the team that owns the workload, and the fix lives in that team's repository, not in Tremor's.

```sh
export TREMOR_REMEDIATION=1
tremor remediate propose --finding f-1a2b3c4d5e6f --repo acme/checkout \
  --file deploy/checkout.yaml --source-dir ../checkout --by dana
tremor remediate show p-0123456789ab          # the diff, the finding, who wrote it
tremor remediate approve p-0123456789ab --by sam
TREMOR_REMEDIATION_TOKEN=... tremor remediate open-pr p-0123456789ab
tremor remediate status p-0123456789ab        # PR state, and whether it still matches
```

A proposal is a record in `tremor-proposals/<id>.json`, with a published [JSON Schema](schemas/proposal.schema.json). It holds the finding, the target repository and base branch, a unified diff, the Git blob id of each file before and after, the authors, and the title and problem text. Its content hash covers all of these.

Where the diff comes from:

- **Templates** for known, mechanical patterns. `replicas` changes an explicit `replicas: 1` to 2 (or `--replicas N`, up to 10) in a file holding exactly one Deployment or StatefulSet, and is the default for a `single_replica` finding. `pdb` adds a PodDisruptionBudget beside the manifest. A PDB covers drains and evictions, not a direct pod delete, so it will not change the result of a pod-delete experiment by itself. Other finding kinds have no default template.
- **Your own agent**, through the same contract as `--draft-command`: `--fix-command CMD` gets the finding (without report paths), the repository name and the files you named as JSON on stdin, and returns `{"title", "problem", "patch"}` on stdout. Tremor runs it without a shell and names no provider. The patch may change only the files it was given and add files only in the same directories. A file holding a Kubernetes `Secret` is never sent. If the command fails or returns something invalid, `propose` fails with the reason. It does not fall back to a template.

The two gates:

1. **Sign-off in Tremor.** `approve --by NAME` records a named approver against the content hash. The approver must not be an author. Authors are whoever proposed the change and anyone who edited the diff with `edit`. Editing clears the approval. Approval is checked by recomputing the hash, so a record changed by hand stops counting as approved. `reject --by NAME --reason TEXT` is final for that proposal.
2. **Review in the workload's repository.** The pull request is always a draft. Its review and CI happen there. Tremor has no merge call.

What `open-pr` checks, in order. It refuses before any request if the approval does not match, the proposal was rejected, or it already has a pull request. It refuses if an open pull request already carries the same finding. It reads each file on the base branch and blocks if any blob id differs from what the approver saw. It applies the approved diff, commits it to `tremor/remediate-<id>`, then reads the branch diff back from GitHub. If the changed files or their blob ids differ from the approved result in any way, it deletes the branch and opens nothing. If the repository will not accept a draft pull request, it deletes the branch and opens nothing. A blocked attempt is written to the proposal as `lastError`.

The pull request body keeps the proposed text separate from the evidence, which Tremor writes from the finding. It names the approver, the content hash and the experiment to run again to verify the fix. Hidden comment markers in proposed text are made inert, so they cannot fake a finding or proposal marker. `status` reports whether the pull request is open, draft or merged, and warns if its files no longer match the approved diff, for example after someone pushed to the branch.

Credentials come only from `TREMOR_REMEDIATION_TOKEN`. Use a fine-grained token for the one workload repository, with contents and pull requests write access. Requests go only to `api.github.com` and redirects are refused, so the token is not sent anywhere else.

What this does not guarantee:

- Names are records of a claim, not authentication, as for experiment approvals. Anyone who can write to `tremor-proposals/` can write a new approval. Keep proposals in a repository where changes need review, such as a protected branch.
- The diff check compares file paths and contents. It does not check file modes, so a change to an executable file would also make it non-executable. Workload manifests are normally not executable.
- The duplicate check uses GitHub search, which can lag by a few seconds to minutes.
- The secret check only recognises Kubernetes `Secret` manifests. Only name files you would show a reviewer.
- Changes under `.git/` and `.github/` are refused, as are deletes, renames, binary changes and any path that leaves the repository.
- Only GitHub is supported. Running the verification experiment after merge is a separate, existing step: `tremor run --approved`.

## MCP server (read tools)

`tremor mcp` serves read-only tools to an agent over stdio, using the Model Context Protocol. It has no dependency beyond Tremor itself. The tools are `validate`, `plan`, `list_experiments`, `list_runs`, `list_findings` and `get_report`, and each is annotated read-only. `list_runs` filters by time, namespace, experiment and outcome. `list_findings` returns the file `tremor findings` wrote, or works the findings out from the stored reports if there is none. `--bucket` reads reports from `reports.bucket` in the tool config, and `--reports-only` leaves just the last three tools. Running always needs a person outside the agent's session, through the [gated run tool](#gated-run-tool) or a [GitHub-hosted run](#github-hosted-runs).

Outputs leave out internal fields: abort and halt notes, errors, the kubeconfig context, the cluster UID, probe URLs, queries, allowed hosts and probe detail. `get_report` accepts plain names only, so it cannot read outside the report directory.

## Gated run tool

`tremor mcp` also offers `run_approved`, which runs an approved experiment on behalf of an agent. It refuses unless all four checks pass:

1. The context is on the allowlist. The allowlist is `allowedContexts` in Tremor's [tool config](#tool-config), shared with node faults. `--allow-context NAME` adds a context for this server only. An entry with a `clusterUid` is checked against the cluster the context reaches, and a [pin](#naming-a-cluster-by-its-uid) in the config still holds for a name given with the flag. The default is none, so the tool refuses everything.
2. The file has an approval whose hash matches its current bytes, as `run --approved` requires.
3. The caller presents a single-use token. A person creates it outside the agent's session with `tremor confirm FILE --context NAME`, which prints the token once and lasts ten minutes by default.
4. The token matches this file and context, has not expired, and has not been used.

Tremor stores only the token's SHA-256 digest, and deletes the record on use. The run goes through the same CLI path as `tremor run --approved`, with `TREMOR_STARTED_BY=mcp`. If it overruns its timeout, Tremor sends SIGTERM so the runner restores the target. Abort is never exposed over MCP.

This is a gate against an agent acting alone. It is not an identity check. Keep the confirmation directory (default `~/.tremor/confirmations`) outside any path the agent can write to.

## GitHub-hosted runs

For teams that want approval and tracking inside GitHub, `tremor mcp` can ask for a run instead of running. A workflow in a private repository runs the experiment once a named person approves it, and the request is visible as an issue and, optionally, as an item on a GitHub Project. The agent never holds the kubeconfig.

The two tools appear only when `githubRuns` is set in the [tool config](#tool-config) and `TREMOR_GITHUB_TOKEN` is set:

- `request_github_run(file, context)` checks the context allowlist, by name only, and that the file has an approval matching its current bytes, as `run_approved` does. It then opens a request issue with the experiment, the repository-relative file path, the context and the file hash, labelled `tremor-run` and `tremor-run/awaiting-approval`. With a Project configured, the issue goes on the Project with Status `Awaiting approval`.
- `get_github_run(request)` reads a request back: `awaiting-approval`, `running`, `held`, `refuted`, `aborted`, `failed`, `rejected` or `cancelled`, with who approved or rejected it.

There is no tool to approve, cancel or abort.

### Approval gates

Choose one with `gate` in the tool config.

**Label gate (default, any GitHub plan).** A person approves by adding the label `tremor-run/approve` to the request issue, which starts [tremor-run-on-label.yml](examples/github/tremor-run-on-label.yml). GitHub records who added the label. The workflow's first step, `tremor github-run start --gate label`, refuses unless:

1. that person is on the `TREMOR_APPROVERS` repository variable;
2. that person did not open the request, so the agent's identity cannot approve its own request;
3. the label event GitHub recorded on the issue names the same person;
4. the checked-out file still has the requested hash, and the context is on `TREMOR_ALLOWED_CONTEXTS`;
5. the request has not started before.

A label from anyone else is removed and the request keeps waiting. A changed file or a context off the list fails the request. Closing the issue rejects it.

**Environment gate (Enterprise, or public repositories).** `request_github_run` dispatches [tremor-run.yml](examples/github/tremor-run.yml) straight away. Its job uses the `tremor-chaos` environment, so GitHub holds the job, and withholds the environment's secrets, until a required reviewer approves the deployment. `tremor github-run start` then checks that the run is the one the request dispatched, the inputs and file hash match the request, the context is allowed, and there is an approving review and no rejection. GitHub only offers required reviewers in private repositories on GitHub Enterprise. On Free, Pro and Team they work in public repositories only, and Tremor refuses public request repositories because requests name contexts. So most teams want the label gate.

In both, `tremor run --approved` still checks the committed approval record, the last step records the outcome on the issue and Project with `if: always()`, and the report is kept as a workflow artifact for 30 days. The start step also checks the context by name only, because it runs before the kubeconfig is written. A [pinned](#naming-a-cluster-by-its-uid) context is checked by `tremor run`, if the job has your tool config through `$TREMOR_CONFIG`. The run summary posted on the issue holds only status, verdict and whether restore succeeded.

### Setting it up

1. Create a private repository with the experiment files and their `tremor-approvals/` records. Protect `main` so changes need review.
2. Copy one example workflow into `.github/workflows/`. Pin `TREMOR_SOURCE` to a reviewed commit.
3. Add the secret `KUBECONFIG_B64`, holding only the contexts you allow, and the variables `TREMOR_ALLOWED_CONTEXTS` and, for the label gate, `TREMOR_APPROVERS`. Create the label `tremor-run/approve`. For the environment gate, create the `tremor-chaos` environment with required reviewers, **Prevent self-review**, and deployments from `main` only, and keep the secret there.
4. For a Project view, give the Project's Status field the options `Awaiting approval`, `Running`, `Held`, `Refuted`, `Aborted`, `Failed`, `Rejected` and `Cancelled`, set `TREMOR_PROJECT_OWNER`, `TREMOR_PROJECT_NUMBER` and `TREMOR_PROJECT_OWNER_TYPE`, and add a `TREMOR_PROJECT_TOKEN` secret with Projects write and Issues write. The workflow's own token cannot write to Projects.
5. On the agent's machine, add `githubRuns` to the tool config and set `TREMOR_GITHUB_TOKEN`. Use a separate identity for the agent, such as a GitHub App or a machine account, that is not an approver and not an admin. It needs Issues write on the request repository, Actions write for the environment gate, and Projects write if you use a Project.

```yaml
githubRuns:
  repo: acme/chaos
  gate: label                      # or environment
  workflow: tremor-run.yml         # environment gate only
  ref: main
  project: {owner: acme, ownerType: org, number: 7}   # optional
```

### Using GitHub's own MCP server alongside

GitHub's [MCP server](https://github.com/github/github-mcp-server) gives the agent issues, Projects and workflow runs, so it can follow a request, read the run and track findings in the same place. Tremor's tools make the requests. Suggested settings for the GitHub server:

```sh
github-mcp-server stdio --toolsets issues,projects,actions --exclude-tools actions_run_trigger --lockdown-mode
```

`actions_run_trigger` is excluded because it can dispatch, re-run and cancel workflow runs. Dispatching around Tremor skips its approval check, and cancelling a running experiment can stop Tremor before it restores the target. Give that server a token for the agent's identity too, never an approver's. The agent can still move a Project item or close a request issue with it. Closing rejects the request, and Tremor rewrites the Status on its next change.

### What this does not guarantee

- It is a gate against an agent acting alone through its tools. An agent with a shell and the operator's own credentials can do anything those credentials allow.
- Anyone with admin on the request repository can change the approver list, the workflow or the secrets. Keep admins to the people who own the fault.
- Cancelling a running workflow stops Tremor within seconds. The request becomes `cancelled` with a note to check the target, because restore may not have finished.
- `get_github_run` settles requests whose run ended without recording a result as `failed`, so check the run log.
- Requests and Project placement are tested against an in-memory fake of the GitHub API only. They have not run against GitHub. The workflow examples are linted, not run.

## MCP over Streamable HTTP

`tremor mcp --http` serves the read tools over MCP's Streamable HTTP transport, for agents that cannot start a local process. The endpoint is `/mcp`. It needs nothing beyond the standard library.

```bash
export TREMOR_MCP_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
tremor mcp --http                 # http://127.0.0.1:8765/mcp
```

In a cluster, the Helm chart's `mcp.enabled` runs it as a pod with the three report tools, TLS and a Service. [Resolve AI](docs/resolve-ai.md) walks through the set-up.

The client sends `Authorization: Bearer <token>` on every request. Most MCP clients take this as a configured header.

The guard rails are enforced by Tremor, not left to deployment:

- There is no unauthenticated mode. Without `TREMOR_MCP_TOKEN`, or with a token under 32 characters, Tremor refuses to start. A wrong or missing token gets 401.
- The default bind is `127.0.0.1`. Any other address needs `--allow-remote`, and also `--tls-cert` and `--tls-key`, so the token never crosses a network in clear text. To use a TLS-terminating proxy instead, keep Tremor on loopback behind it. A renewed certificate is loaded within a minute of its files changing.
- The Host header must name the bind address, a loopback name, or a name given with `--allowed-host`. Requests with an Origin header are refused unless the origin is listed with `--allowed-origin`, so a web page cannot reach the server through DNS rebinding. Both checks run before the token check, and fail with 403.
- `run_approved` is not offered over HTTP. It is left out of `tools/list` and refused if called, and `--allow-context` is a usage error with `--http`. `request_github_run` is not offered over HTTP either. The gated run tool works over stdio exactly as before. Its confirmation design assumes a person and an agent on the same machine, which HTTP does not guarantee.

Protocol behaviour, following the [2025-11-25 transport spec](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports):

- POST carries one JSON-RPC message. Requests get one `application/json` reply. Notifications and client responses get 202 with no body. Batches are refused.
- `initialize` returns an `Mcp-Session-Id`. Later requests without it get 400, and with an unknown or expired one 404. DELETE ends a session. Sessions expire after an hour idle, and at most 64 are open at once. When all 64 are taken, a new one replaces the one unused longest, if that was for a minute or more.
- GET returns 405, because the server has nothing to push. There is no SSE stream and no resumption.
- The protocol version is negotiated at `initialize` (2025-11-25, 2025-06-18, 2025-03-26 or 2024-11-05). An unsupported `MCP-Protocol-Version` header gets 400. Stdio negotiates the same way.

Limits:

- The token is a shared secret, not an identity, and is not MCP's OAuth authorization flow. Clients that insist on OAuth discovery after a 401 will not connect.
- One token per server. Rotating it means restarting Tremor.
- There is no rate limit on failed tokens. The token's length is the defence.
- Checked by hand against the official Python SDK (2.4.0) and TypeScript SDK (1.32.3) clients. Not yet tried with desktop or IDE agents.

## Observe mode

`tremor observe FILE` watches the probes while an external tool injects the fault. Tremor does not inject, restore or abort. It applies the same verdict rule as a push run, so a probe failing during the fault beyond its `toleratedFailures`, or often enough in a row to trip an abort condition, refutes the hypothesis. The fault in the file can be any, or [`external`](docs/runner.md#watch-only-runs) to say which tool does what. The in-cluster runner can do the same for an `external` fault. The report has `engine: external` and `blastRadiusEnforced: false`, and its Markdown carries a banner saying so. Exit code is 0 when held and 1 otherwise. A `kubernetes` probe reads the cluster `--context` names, or the current one, and only then does Tremor contact a cluster at all. `tremor fis` takes `--context` for the same purpose.

`--verdict-port PORT` serves `GET /verdict` while the run goes on. It returns 200 with `{"verdict": "running" | "held"}` until a refutation, then 503 with `"refuted"`. `GET /verdict?require=steady` answers about this moment instead: 200 while every probe passed its latest check, even after a refutation. [Krkn-AI](docs/krkn-ai.md) needs that. Health checks in tools such as Gremlin, Steadybit and Chaos Mesh's StatusCheck can poll it to stop a fault. The endpoint has no authentication and binds `127.0.0.1` by default. Tools that poll from outside the host need a protecting proxy in front of it. For runs started by the in-cluster runner, the [verdict endpoint](docs/verdict-endpoint.md) is a Service with token authentication.

## AWS FIS integration

`tremor fis FILE --event EVENT.json --fis-experiment-id ID` reads one EventBridge event. When FIS reports the experiment as `running`, Tremor starts an observe run of `FILE`. With `--stop-on-refute`, a refuted run calls FIS `StopExperiment`. FIS injects the fault. Tremor never does. `boto3` is needed only for `--stop-on-refute`.

The AWS test resources for this (CloudFormation, Terraform and CDK builds of one tagged EC2 instance, an FIS experiment template, the FIS and runner roles, and an EventBridge rule into an SQS queue), their architecture diagram and how the event reaches Tremor are in [tremor-test-infrastructure](https://github.com/sjgmdcx/tremor-test-infrastructure).

Verification status: the fake FIS and GitHub clients in the unit tests check Tremor's own logic. The event's shape is taken from the [AWS documentation](https://docs.aws.amazon.com/fis/latest/userguide/monitoring-eventbridge.html). Neither it nor the `StopExperiment` response has been checked against a live account. The `fis` [live suite](docs/live-tests.md) does that when someone runs it.

## Azure Chaos Studio

`tremor chaos-studio FILE --resource-id ID` watches the next execution of a Chaos Studio experiment (classic) or workspace scenario. It checks steady state, polls Azure until the execution runs, then observes it. With `--cancel-on-abort`, a tripped abort condition cancels the execution. Chaos Studio injects the fault and cannot start a Tremor run, so start Tremor first. It needs the `azure-identity` package.

Verification status: tested against a fake built from Microsoft's documentation, never against Azure. See [Azure Chaos Studio](docs/azure-chaos-studio.md) for permissions, limits and what is untested.

## Workload faults

`scale-down` and `rollout-restart` act on one Deployment or StatefulSet, named in the experiment. They need no privileged pod, no daemon on the nodes and no cluster-wide permission, only rights on workloads in the target namespace, so they also suit clusters such as Talos where nothing can be installed on a node.

```yaml
fault:
  type: scale-down             # or: rollout-restart, which takes no replicas
  workload:
    kind: Deployment           # or: StatefulSet
    name: demo
  replicas: 1                  # how many to leave running; 0 takes the workload away
blastRadius:
  namespace: tremor-demo
  labelSelector: app=demo      # must cover every pod of the workload; or workloadRef
  maxPods: 2                   # the most pods it may lose; a restart replaces them all
```

`examples/kind/demo-scale-down.tremor.yaml` and `demo-rollout-restart.tremor.yaml` are complete files.

**Checked first, on dry runs too.** Every replica must be ready with no rollout in progress, the workload's pods must all be inside the blast radius, and the pods affected must fit in `maxPods` (at most 10) and in any [PodDisruptionBudget](#targeting). Beyond that:

- `scale-down` is refused if a HorizontalPodAutoscaler targets the workload, which would undo the fault, or if a StatefulSet deletes its volume claims when scaled down, which would lose data.
- `rollout-restart` is refused if the Deployment is paused, or if a StatefulSet uses `OnDelete` or an update partition, since the restart would not reach every pod.

**Restore.** A scale-down is put back and the run waits for the pods. A restart is left to finish, within `restore.timeoutSeconds` of the end of the fault window. If it does not, Tremor puts the previous pod template back, which keeps the old pods still running, and marks restore as failed: the verdict is `refuted` even if the service never blipped, because the workload could not complete a rollout. An abort or the kill switch rolls an unfinished restart back at once. If someone else changes the replica count or restarts the workload during the run, Tremor leaves their change alone and says so.

What to know before using them:

- **Other controllers.** An operator, or a GitOps tool that manages `replicas`, may put the count back during the run. The report's restore line says so if it did.
- **A stuck StatefulSet** can wait for a broken pod for ever, even with its old template back. Tremor cannot delete pods with these permissions, so it lists that as a manual step.
- **Permissions.** `scale-down` writes only the `scale` subresource. `rollout-restart` needs `patch` on the workload, which RBAC cannot narrow, so in a cluster the chart's [admission policies](deploy/helm/tremor/README.md#guard-rails-the-cluster-enforces) limit it to the restart annotation.
- **Tested.** Both run end to end on kind with a Deployment, including a restart that cannot finish and `tremor recover` after a SIGKILL. A StatefulSet restart that finishes runs on kind too. Scaling one down is covered by unit tests only.

## Network faults

Network faults change the traffic of the pods in the blast radius for the length of the run. They answer questions such as "does checkout still work when the database is 200ms further away?"

| Fault | Settings | What it does |
| --- | --- | --- |
| `network-latency` | `latency`, such as `200ms` or `1s`, at most 30s. Optional `jitter`, no larger than `latency` | Delays packets |
| `network-loss` | `percent`, 0.1 to 100 | Drops that share of packets at random |
| `network-partition` | None | Drops every packet, in both directions |
| `network-bandwidth` | `rate`, from `8kbit` to `10gbit` | Caps throughput |

```yaml
fault:
  type: network-latency
  latency: 200ms
  jitter: 50ms
  peer:                       # optional: only traffic with this other end
    labelSelector: app=db     # pods in the blast radius's namespace
    maxPods: 3                # refuse if more pods match (default and ceiling 10)
blastRadius:
  namespace: shop
  labelSelector: app=checkout
  maxPods: 2
```

For something outside the cluster, name addresses instead: `peer: {cidrs: [203.0.113.0/24]}`. For the Kubernetes API server, use `peer: {apiServer: true}` and Tremor finds the addresses. That is how to test the loss of a control plane you do not run, as on EKS, AKS, GKE, ROSA and ARO. See [Losing the API server](docs/api-server-loss.md). Rates are bits per second. `mbps` is refused because tools disagree on whether it means bits or bytes. Examples for each fault are in `examples/kind/network/`:

```sh
make demo-up chaos-mesh-up
uv run tremor run examples/kind/network/latency.tremor.yaml --engine chaos-mesh --context kind-tremor
```

**Which traffic is touched.**

| `peer` | Latency, loss, bandwidth | Partition |
| --- | --- | --- |
| Left out | Everything the pods send, including replies | Everything, both ways. The kubelet's probes fail too, so expect the pods to go unready and perhaps restart |
| `labelSelector` | Traffic between the two sets of pods, applied as it leaves either side | Traffic between the two sets of pods |
| `cidrs` | What the pods send to those addresses. Replies are untouched | Traffic to and from those addresses |
| `apiServer` | What the pods send to the API server. Replies are untouched | Every call the pods make to the API server. Calls it makes to them, such as webhooks, still arrive |

- **Peer pods are part of the fault.** With `labelSelector` the fault is applied on the peer pods as well, because a packet sent to a Service does not carry the pod's address when it leaves, and only the reply can be matched. The peers are checked before injection and listed in the report. They must be in the same namespace and must not overlap the target pods.
- **A round trip can be slowed once or twice.** Between two sets of pods, a call through a Service is usually delayed on the reply only. A call straight to a pod's address, or through a CNI that resolves Services inside the pod, is delayed both ways.
- **Pods created during the fault are not affected.** The pods are picked once, at the start.
- **Pods on the host network are refused**, because the fault would hit everything on their node.
- **Pods that undo the fault are refused**: Chaos Mesh's, Litmus's, Tremor's own, and the konnectivity agents.

**They need Chaos Mesh or LitmusChaos.** The native engine has no way to do this through the Kubernetes API, so it refuses the file before anything happens rather than approximating it. In the cluster, set `engines.default` to `chaos-mesh` or `litmus` in the tool config. LitmusChaos runs the same files as Chaos Mesh, except for partitions, and [its own page](docs/litmus.md) says how it injects and ends them.

Chaos Mesh works inside each pod's own network namespace with `tc`, `ipset` and `iptables`, so the fault does not depend on the CNI. It does need Chaos Mesh's privileged daemon on the nodes, and the kernel modules for those tools (`sch_netem`, `sch_tbf`, `ip_set`, `xt_set`). If a module is missing, injection fails and the error carries Chaos Mesh's reason.

**What ends the fault.** Restore deletes the `NetworkChaos` object and fails if Chaos Mesh does not confirm it is gone. Chaos Mesh keeps the object until it has cleaned up every pod. If Tremor is killed, `tremor recover` deletes it, and failing that Chaos Mesh ends the fault itself at a time set when it was created.

**Tested.** CI runs all four on kind with Kubernetes 1.35, 1.36 and 1.37 and measures the traffic while each fault is on, for a peer reached through a Service as well. `cidrs` is covered by unit tests only, and only kind's default CNI has been tried. `apiServer` runs in CI too, but not on any managed platform.

## Pod stress and container kill

These act on one container inside each target pod. They answer questions such as "does checkout stay up when its container is short of CPU?" and "what happens when only the sidecar dies?"

```yaml
fault:
  type: pod-stress
  stressor: cpu          # or memory
  workers: 1             # each worker loads one core
  load: 80               # percent of a core per worker. CPU only
  # size: 256MiB         # total across the workers. Memory only
  container: app         # needed only if the pods have more than one container
```

```yaml
fault:
  type: container-kill
  container: app         # always needed
```

Examples are in `examples/kind/pods/`:

```sh
make demo-up chaos-mesh-up
uv run tremor run examples/kind/pods/cpu-stress.tremor.yaml --engine chaos-mesh --context kind-tremor
```

**Stress counts against the container.** It runs in the container's own cgroup, so it is held to the container's limits and competes with the application for them. To load a whole node instead, see `host-stress` under [Node faults](#node-faults).

- **CPU.** With a CPU limit, the container is throttled at it. Without one, the stress can also slow other pods on the node.
- **Memory needs a limit.** Tremor refuses memory stress on a container with no memory limit, because the stress could use up the node's memory and hit other pods.
- **Memory beyond the limit kills the container.** On cgroup v2 nodes with the kubelet's default settings, the kernel kills everything in the container, the stress included, and the kubelet restarts it. The stress does not come back, so this is one out-of-memory kill rather than lasting pressure.
- **Percentages are refused** for `size`. Chaos Mesh and Litmus would read them as a share of the node's memory, not of the container's limit.

**Container kill sends SIGKILL and leaves the pod.** The pod keeps its name, address and other containers, and the kubelet restarts the killed one. Restore waits for its restart count to go up as well as for the pods to be ready, because a pod can still read as ready just after the kill. A container with `restartPolicy: Never` is refused. Killing the same container again within about ten minutes makes the kubelet wait longer before each restart.

**The container has to be certain.** If the pods have more than one container and the file does not name one, Tremor refuses to run and lists them. Chaos Mesh would take the first, which an injected sidecar may have become. Every pod that matches the selector must have the container. Init containers, including native sidecars, cannot be targeted.

As with network faults, these need Chaos Mesh or [LitmusChaos](docs/litmus.md), the native engine refuses them, and pods created during the fault are not affected.

**Tested.** CI runs CPU stress, memory stress, an out-of-memory kill and a container kill on kind with Kubernetes 1.35, 1.36 and 1.37. It reads CPU and memory use from the container's cgroup, and restart counts from the pods.

## HTTP faults

HTTP faults go wrong with requests, not pods. They answer questions such as "does the app cope when one checkout call in ten fails?"

| Fault | Settings | What it does |
| --- | --- | --- |
| `http-delay` | `delay`, such as `200ms` or `1s`, at most 30s | Holds requests back before passing them on |
| `http-abort` | `status`, 400 to 599 | Answers with that status, and the request never reaches a pod |

Both need `percent`, the share of requests to hit, from 0.1 to 100.

```yaml
fault:
  type: http-abort
  engine: envoy-gateway
  status: 503
  percent: 10
  route:                      # for Envoy Gateway, in the blast radius's namespace
    kind: HTTPRoute           # or GRPCRoute
    name: checkout
  # service: checkout         # for Istio, in place of route
blastRadius:
  namespace: shop
  labelSelector: app=checkout # every pod behind the route or Service
```

**They are not network faults.** `network-latency` delays packets on a pod's network, whoever sent them. `http-delay` delays requests in the proxy that carries them, so calls that reach the pods some other way are untouched. Tremor never swaps one for the other.

**No privileged pod is needed.** The proxy already carries the traffic and is told to misbehave through the Kubernetes API. So these faults work on clusters that enforce Pod Security `restricted` and refuse Chaos Mesh's daemon, such as a hardened Talos cluster. An Istio mesh has needs of its own, but Tremor adds none to them.

**The blast radius is watched, not picked.** `labelSelector` or `workloadRef` say which pods to judge. `maxPods`, `percent` (of pods), `excludeLabels` and `podDisruptionBudgets` do not apply, because no pod is chosen.

### Through Envoy Gateway

`--engine envoy-gateway` creates one `BackendTrafficPolicy` that targets the route, waits for Envoy Gateway to accept it, and deletes it on an abort, at restore or in `tremor recover`. It changes nobody else's object. Try it on kind:

```sh
make kind-up envoy-gateway-up
uv run tremor run examples/kind/envoy-gateway/delay.tremor.yaml --context kind-tremor
```

**Checked first, on dry runs too:**

- **Every running pod behind the route is in the blast radius.** Otherwise the approver was shown less than the fault can hurt. The route's backends must be Services in its own namespace.
- **The route has no `BackendTrafficPolicy` of its own**, nor one on a single rule. Envoy Gateway applies only one to a route, so the fault would be ignored or would displace yours. A policy on the Gateway is fine: Tremor's asks to be merged with it, so its timeouts, retries and limits stay in force.

What to know before using it:

- **Only requests through the Gateway are hit.** Pods that call the Service directly are not affected.
- **Every Gateway that serves the route is hit**, if Envoy Gateway manages it. The report lists them. Gateways run by anything else carry on as normal.
- **Nothing ends the fault by itself.** A `BackendTrafficPolicy` has no expiry. If Tremor is killed, the fault stays until `tremor recover` deletes it. The in-cluster runner does that for its own Jobs.
- **A fault set on the Gateway's own policy** is merged with Tremor's, so do not run both.
- **A GRPCRoute** gets an HTTP status from `http-abort`. gRPC status codes cannot be set.

**Tested.** CI runs delay, abort, an early stop and `tremor recover` after a SIGKILL on kind with Kubernetes 1.35, 1.36 and 1.37 and Envoy Gateway 1.10, and measures the answers while each fault is on. A GRPCRoute, and a route on several Gateways, are covered by unit tests only.

### Through Istio

`--engine istio` creates one `VirtualService` for the Service, which sends its requests where they went before and adds the fault. It is deleted on an abort, at restore or in `tremor recover`. Try it on kind:

```sh
make kind-up istio-up
uv run tremor run examples/kind/istio/delay.tremor.yaml --context kind-tremor
```

**Probe through a caller in the mesh.** The fault happens in the caller's sidecar or, in ambient mode, in the Service's waypoint. With sidecars, a probe that calls the Service from outside the mesh sees nothing wrong, and the run is `held` for the wrong reason. Point probes at something in the mesh that calls the Service, as the example does with its storefront. Run Jobs are normally outside the mesh too.

**Checked first, on dry runs too:**

- **Every running pod behind the Service is in the blast radius.** Otherwise the approver was shown less than the fault can hurt.
- **The Service speaks HTTP** on at least one port, as Istio reads its port names and `appProtocol`.
- **In ambient mode, the Service has a waypoint.** Without one nothing reads its requests.
- **No `VirtualService` in any namespace, `HTTPRoute` or `GRPCRoute` already routes the Service's calls inside the mesh.** Sidecars use only one `VirtualService` for a host, so a second would displace yours or be ignored.

#### Routing that is already there

If a `VirtualService` already routes the Service, Tremor refuses, unless the experiment says otherwise:

```yaml
fault:
  type: http-delay
  engine: istio
  delay: 500ms
  percent: 20
  service: checkout
  patchExisting: true
```

It then adds the fault to each HTTP route of that `VirtualService` and changes nothing else. The routes as they were go in the [fault ledger](#fault-ledger-and-recovery) before the change, so `tremor recover` can put them back after a crash.

- **Undo takes out only Tremor's fault.** If someone changed the routing during the run, their change stays.
- **Pause GitOps for that object during the run.** If Argo CD or Flux puts it back early, the fault ends with it. Tremor checks at the end that the fault was still there, and a run that lost it is `inconclusive`, not `held`.
- **Routing shared with a gateway is hit for both.** If the `VirtualService` also serves an ingress gateway, requests from outside get the fault too.
- **Still refused:** routing that also covers other hosts, has a fault already, delegates to another `VirtualService`, or lives in another namespace.
- **In the cluster it is a separate right**, `faults.istio.patchExisting` in the [chart](deploy/helm/tremor/README.md), off by default.

What else to know:

- **Istio switches off the retries and timeouts of a route while it has a fault.** A mesh that normally hides a failed call behind a retry will not do so during the run, so results can look worse than a real failure.
- **Nothing ends the fault by itself.** If Tremor is killed, the fault stays until `tremor recover` removes it. The in-cluster runner does that for its own Jobs.
- **Restore waits 10 seconds** after the change, for the proxies to hear of it.
- **Waypoints and `VirtualService`:** Istio calls this combination alpha.

**Tested.** CI runs delay, abort, an early stop, a fault in existing routing, and `tremor recover` after a SIGKILL on kind with Kubernetes 1.35, 1.36 and 1.37 and Istio 1.32 with sidecars, and measures the answers while each fault is on. It also runs a delay through a waypoint in ambient mode. Multi-cluster meshes are not tested.

## TCP faults

TCP faults go wrong with connections. They answer questions such as "what does the app do when Redis accepts a connection and then says nothing?" They need [Toxiproxy](https://github.com/Shopify/toxiproxy) 2.13 or later, already installed, with the application connecting to its dependency through it.

| Fault | Settings | What it does |
| --- | --- | --- |
| `tcp-latency` | `latency`, at most 30s, and optional `jitter` | Holds back everything sent |
| `tcp-bandwidth` | `rate`, a multiple of `8kbit`, such as `800kbit` | Caps the speed of each connection |
| `tcp-timeout` | optional `after`, at most 300s | Delivers nothing, and closes the connection after that long. Without `after` it hangs until the fault ends |
| `tcp-reset` | optional `after`, at most 5s | Resets the connection once data is sent, or that long after it |

All need `percent`, the share of connections to hit, from 0.1 to 100.

```yaml
fault:
  type: tcp-latency
  engine: toxiproxy
  latency: 500ms
  jitter: 50ms
  percent: 100
  direction: downstream       # what the dependency sends back, the default. upstream: what the app sends
  proxy:
    service: toxiproxy        # the Service in front of Toxiproxy, in the blast radius's namespace
    name: redis               # the proxy's name in Toxiproxy
    apiPort: 8474             # the default
blastRadius:
  namespace: shop
  labelSelector: app=checkout # the pods to watch
```

Try it on kind. The clean-up Job below needs a runner image, here one loaded with `make helm-image`:

```sh
make kind-up helm-image toxiproxy-up
export TREMOR_RUNNER_IMAGE=localhost/tremor-runner:ci
uv run tremor run examples/kind/toxiproxy/latency.tremor.yaml --context kind-tremor
```

Tremor adds one toxic, with a name of its own, to the proxy in every pod behind the Service. It deletes that toxic on an abort, at restore or in `tremor recover`. It never calls Toxiproxy's reset, which would clear everybody's. It reaches Toxiproxy's API through the Kubernetes API server, so nothing has to be exposed.

**A Job clears the fault if Tremor dies.** A toxic never expires, so Tremor first starts a small Job in the namespace of the [fault ledger](#fault-ledger-and-recovery) and waits until it has reached every Toxiproxy pod. If it cannot, nothing is injected. The Job is deleted with the fault. If the run dies, the Job deletes the toxic about two and a half minutes after the fault should have ended, even if the Kubernetes API is down. It has no Kubernetes credentials. It runs the runner image: in the cluster that is the one the chart installed, and elsewhere you set `runner.jobImage` in the [tool config](#tool-config) or `TREMOR_RUNNER_IMAGE`.

**The blast radius is watched, not picked.** Toxiproxy does not say who connects through it, so Tremor cannot check that `labelSelector` or `workloadRef` name every pod that does. Everything that uses the proxy is hit. `maxPods`, `percent` (of pods), `excludeLabels` and `podDisruptionBudgets` do not apply.

**Checked first, on dry runs too:**

- **Every pod behind the Service runs Toxiproxy 2.13 or later.** Older versions can hang for good when a toxic is removed. There can be at most 10 pods.
- **The proxy exists in each of them and has no toxics.** Yours and Tremor's would mix, and the result would be the work of both.

What to know before using it:

- **Only connections through the proxy are hit.** If the application has another way to its dependency, the hypothesis can hold for the wrong reason.
- **`percent` is decided once per connection.** An application that keeps a few connections open sees all or nothing on each, so use 100 unless it opens many.
- **`tcp-reset` resets connections opened during the fault.** Those already open are closed, not reset.
- **Ending a `tcp-timeout` closes the connections it held.** The application has to connect again.
- **Toxiproxy's API must listen on every address** (`-host=0.0.0.0`). A NetworkPolicy around it has to let in the namespace of the Job on that port.
- **`TOXIPROXY_AUTH_TOKEN` is not supported**, because the Kubernetes API server does not pass such a token on. Limit who reaches the API with a NetworkPolicy instead.
- **A Toxiproxy pod that restarts forgets its toxics.** Tremor checks at the end that every pod still had the fault, and that no new pod joined. If not, the run is `inconclusive`, not `held`.

**Tested.** CI runs latency, resets, a hang that trips an abort, `tremor recover` after a SIGKILL, and the Job alone after a SIGKILL, on kind with Kubernetes 1.35 and 1.37 and Toxiproxy 2.13, and measures the connections while each fault is on. It also runs latency from inside the cluster with only the chart's permissions. Bandwidth was measured by hand against a real Toxiproxy, and is covered by unit tests in CI.

## Node faults

Node faults act on whole nodes rather than pods. They are the riskiest thing Tremor does, so they only run when every guard rail below passes. What CI proves is stated per fault.

| Fault | What it does | Restore | Tested |
| --- | --- | --- | --- |
| `node-cordon` | Marks the nodes unschedulable. Running pods stay. | Uncordon. | End to end on kind |
| `node-drain` | Cordons, then evicts pods through the Eviction API, so PodDisruptionBudgets are respected. | Uncordon. Evicted pods are not moved back; their controllers have already rescheduled them. | End to end on kind |
| `node-stop` | Stops the cloud VM behind each node (`provider: aws`, EC2 only). | Start the VM, wait for the node to be Ready. | Unit tests against a fake EC2 client. **Not verified against a real AWS account.** An opt-in [live suite](docs/live-tests.md) exists. |
| `host-stress` | CPU or memory stress on the host through chaosd's HTTPS API. | Recover the chaosd attack. | End to end on kind, with a real chaosd. Not run on a cloud node image. |
| `runtime-outage` | Stops or freezes containerd or CRI-O on the host. See [Runtime outage](#runtime-outage). | A timer on the node, and Tremor's recover. | containerd end to end on kind in CI. Also run on one local machine. CRI-O by unit tests only. |

```yaml
fault:
  type: node-drain
  gracePeriodSeconds: 5
  evictionTimeoutSeconds: 90   # give up if a PodDisruptionBudget still blocks eviction
  maxEvictions: 10             # refuse a drain that would evict more pods than this
  deleteEmptyDirData: false    # refuse pods with emptyDir data unless true
nodes:
  names: [tremor-nodes-worker] # explicit names only, no selectors or wildcards
blastRadius:                   # the workload whose recovery is judged
  namespace: tremor-nodes
  labelSelector: app=web
```

`host-stress` takes `stressor: cpu` with `workers` and `load` (percent), or `stressor: memory` with `workers` and `size` (such as `256MiB`). `node-stop` takes `provider: aws`. The full examples are in `examples/kind/nodes/`.

### Runtime outage

```yaml
fault:
  type: runtime-outage
  runtime: containerd   # or cri-o; it must match what the node reports
  mode: stop            # or freeze, for a runtime that hangs
nodes:
  names: [tremor-nodes-worker]
duration: 90s           # at most 240s
```

Containers that are already running keep running. The kubelet cannot start, stop or check any, so the node goes NotReady and its pods drop out of Service endpoints.

**How the runtime comes back.** Once the runtime is down, no pod on the node can be relied on to restore it. So the node arms its own systemd timer first, then stops the runtime. The timer starts the runtime and kubelet 30 seconds after the fault window ends, whether or not Tremor, chaosd, the network or the cluster are still there. If the timer cannot be armed, nothing is stopped. Tremor normally restores sooner, through chaosd, and disarms the timer. A node reboot also ends the outage, because the runtime unit starts at boot.

It needs:

- chaosd running as a service on the host, not in a container, with `--CA` so that only your client certificate is accepted. These commands run as root, so Tremor refuses without `certFile` and `keyFile`. It cannot tell whether chaosd was started with `--CA`, and without it chaosd lets anyone who can reach the port run commands.
- A CA certificate with a key usage extension (`keyCertSign`). Python 3.13 verifies strictly and refuses one without it.
- A node with systemd, bash, and `containerd.service` or `crio.service` plus `kubelet.service`. k3s and other distributions that embed the runtime are refused when the node checks its units.
- The label `<API group>/chaos=allowed` on each node. The chart's admission policies cannot see this fault, because it makes no Kubernetes write, so the label is checked by Tremor itself, not by the API server. The [kill switch](#kill-switch) does stop it.

**Talos is not supported.** It has no systemd or shell, and its API can restart the kubelet and stop extension services but not the runtime (read from the Talos source, December 2026).

Limits:

- The 240 second cap keeps the outage under the 300 seconds after which Kubernetes by default evicts the pods of a NotReady node. Workloads with a shorter toleration are evicted sooner.
- CRI-O's unit has a 60 second systemd watchdog, so a freeze longer than that is ended by systemd restarting CRI-O.
- A node health agent that restarts a failed runtime will end the fault early.
- A timer that fires and fails to start the runtime leaves the node down. `report.json` then names the manual step.

### Guard rails

Each one is checked before anything changes, on dry runs too. A refusal changes nothing.

- **Context allowlist.** The kube context, or [its cluster](#naming-a-cluster-by-its-uid), must be listed in `allowedContexts` in the tool config. It is empty by default, so node faults are refused until an operator lists a context. With no `--context`, Tremor reads the kubeconfig's current context and checks that. If it cannot tell, it refuses. Nothing on the command line can widen the list for `tremor run`.
- **Explicit nodes and hard caps.** `nodes.names` lists each node by exact name, at most 3. The tool config's `nodeFaults.maxNodes` (default 1) caps it further. Drains are also capped by `maxEvictions`.
- **No control-plane nodes.** Nodes labelled `node-role.kubernetes.io/control-plane` or `master` are refused.
- **Not the runner's own node.** Inside a pod, Tremor needs `TREMOR_NODE_NAME` (set it from the downward API, `spec.nodeName`) or must be able to read its own pod. If it cannot tell its node, it refuses. Outside the cluster, it refuses a node whose name or addresses match this host's names or addresses. That outside check is best effort.
- **Not the last ready node.** Each target must be Ready and schedulable, and at least one other Ready, schedulable node without a `NoSchedule` or `NoExecute` taint must remain.
- **Protected namespaces.** A drain never evicts pods in `kube-system`, `kube-public`, `kube-node-lease` or the tool config's `protectedNamespaces`. It also skips DaemonSet pods, mirror pods and finished pods, and refuses to start if a pod has no controller (it would be lost).
- **Instances something else would replace.** `node-stop` refuses EC2 instances tagged by an Auto Scaling group, an EKS node group or Karpenter, because they would be replaced rather than started again.
- **chaosd over HTTPS only.** chaosd's plain HTTP mode has no authentication, so Tremor only talks to its HTTPS listener and checks the certificate.

### Restore and what happens when it fails

Tremor records how to undo each change before making it, so a change whose API response was lost is still undone. Restore retries each undo until `restore.timeoutSeconds`, then waits for the nodes to be Ready and schedulable and the blast radius pods to be back at their baseline. Restore also runs after an abort, an interrupt, SIGTERM or a failed injection.

If an undo still fails, for example because the API server, the cloud API or chaosd cannot be reached, restore is marked failed (a completed or aborted run is then `refuted`), `report.json` lists the steps under `restore.manualActions`, `report.md` has a "Manual restore needed" section, and `tremor run` prints them. The steps are concrete commands such as `kubectl --context kind-tremor-nodes uncordon tremor-nodes-worker`, `aws ec2 start-instances --region eu-west-1 --instance-ids i-…` or a `curl` call that recovers the chaosd attack.

What this cannot guarantee:

- **SIGKILL or a lost machine.** If the Tremor process is killed outright, nothing in it undoes the fault. Each undo step is in the [fault ledger](#fault-ledger-and-recovery) before the change is made, so `tremor recover` uncordons the node, starts the VM or recovers the chaosd attack. Cordoned nodes also carry `tremor/cordoned-by` and `tremor/run-id` annotations. chaosd's own `duration` only applies to scheduled attacks, so it is not a backstop.
- **Pods evicted by a drain** are only rescheduled if a controller owns them and there is room elsewhere.
- **Stopping an EC2 instance** loses anything on instance store volumes. EBS volumes are kept.
- **Out-of-cluster runner detection** compares names and addresses. A runner behind NAT on a node, or with an unusual hostname, may not be recognised.

### Verification status

- Cordon and drain run end to end on a two-worker kind cluster in CI, including the allowlist refusal, the last-ready-node refusal, the control-plane refusal and `tremor recover` after Tremor is killed with SIGKILL mid-fault.
- `node-stop` follows the EC2 `DescribeInstances`, `StopInstances` and `StartInstances` APIs and the `aws:///<zone>/<instance-id>` providerID format. It has only been run against a fake EC2 client; the `aws-vm` [live suite](docs/live-tests.md) has not been run. GCP and Azure have no adapter yet.
- `runtime-outage` runs end to end in CI (`kind-runtime`): a real chaosd 1.7.0 on a kind worker stops and freezes its containerd, and one test kills Tremor and chaosd and waits for the node's timer. It has also passed on one local machine, after the host's inotify limits were raised ([#97](https://github.com/sjgmdcx/tremor/issues/97)). It has not been run against CRI-O, a cloud node image or systemd outside a kind node.
- `host-stress` follows the chaosd HTTP API as written in the chaosd source (`POST /api/attack/stress`, `DELETE /api/attack/{uid}`, a caller-supplied `uid`) and Chaos Mesh's documented HTTPS setup (port 31768, certificates issued for `chaosd.chaos-mesh.org`). The API paths and the `uid` field were read from the source, not from published API docs. CI (`kind-runtime`) runs CPU and memory stress through a real chaosd 1.7.0 on a kind worker, checks that the kubelet sees the load arrive and go, and recovers the stress of a killed run. It has not been run on a cloud node image; the `chaosd` [live suite](docs/live-tests.md) is for that.

## Control-plane faults

Control-plane faults stop one control-plane component for the fault window and start it again. They answer questions such as "do running workloads keep serving while the controller manager is down?" They are off unless the operator turns them on, and they only run on kind for now. Nobody outside the provider can stop a managed control plane, but you can [cut chosen pods off from its API server](docs/api-server-loss.md).

| Fault | What it does | Restore | Tested |
| --- | --- | --- | --- |
| `control-plane-stop` with `component: kube-scheduler` | Stops the scheduler. New pods stay Pending. | Start it again. | End to end on kind |
| `control-plane-stop` with `component: kube-controller-manager` | Stops the controller manager. Deleted pods are not replaced, nodes are not marked unhealthy. | Start it again. | End to end on kind |

```yaml
fault:
  type: control-plane-stop
  component: kube-controller-manager   # or kube-scheduler
  node: tremor-control-plane           # only needed with more than one control-plane node
blastRadius:                           # the workload whose survival is judged
  namespace: tremor-demo
  labelSelector: app=demo
duration: 30s                          # at most 600s, and at most the tool config's cap
```

The examples are in `examples/kind/control-plane/`. To try them on kind:

```sh
make kind-up && make demo-up
mkdir -p ~/.config/tremor && cp examples/kind/control-plane/tool-config.yaml ~/.config/tremor/config.yaml
chmod 600 ~/.config/tremor/config.yaml
uv run tremor run examples/kind/control-plane/stop-controller-manager.tremor.yaml --context kind-tremor --yes
```

### How it works

kind runs each control-plane component as a static pod. Its manifest sits in `/etc/kubernetes/manifests` inside the node's docker container, and the kubelet runs whatever is there. Tremor moves the manifest to `/etc/kubernetes/tremor-parked/` with `docker exec`, waits until the kubelet has removed the component, holds for `duration`, then moves the manifest back and waits until the component and the blast radius pods are Ready again.

The undo goes through docker, not the Kubernetes API, so it does not depend on the control plane it has just disturbed. It is retried until `restore.timeoutSeconds`.

### Guard rails

Each one is checked before anything changes, on dry runs too. A refusal changes nothing.

- **Opt-in.** The tool config must set `controlPlaneFaults.enabled: true`, and the context must be in the shared `allowedContexts`. The fault window is capped by `controlPlaneFaults.maxDurationSeconds` (default 120, at most 600).
- **Not the API server or etcd.** Only `kube-scheduler` and `kube-controller-manager` can be stopped. The runner needs the API server to watch the run and confirm restore, and etcd sits behind it, so the schema refuses both.
- **kind only.** Every node must carry a `kind://docker/<cluster>/<node>` providerID, and the docker container with the node's name must carry kind's `io.x-k8s.kind.cluster` and `io.x-k8s.kind.role=control-plane` labels for that cluster. A cluster with no visible control-plane node, which is how EKS, GKE, AKS and other managed control planes look, is refused. So is any other cluster that is not kind, and kind on podman.
- **From outside the cluster.** The restore must come from the host that runs kind, so a run from inside a pod is refused.
- **A healthy start.** The component must be Ready and its manifest present. If an earlier run left a parked manifest behind, the run is refused until it is moved back.

### Restore when Tremor cannot

- **Backstop.** Before moving the manifest, Tremor starts a timer inside the node container that moves it back after `duration + restore.timeoutSeconds + 30` seconds. It is a dead man's switch: if Tremor is killed outright, the component still comes back. CI checks this by killing Tremor with SIGKILL mid-fault. If the timer cannot be started, nothing is stopped.
- **Report written first.** Before the fault starts, `tremor run` writes `report.json` and `report.md` with status `in-progress` and the manual undo command, such as `docker exec tremor-control-plane mv /etc/kubernetes/tremor-parked/kube-scheduler.<run>.yaml /etc/kubernetes/manifests/kube-scheduler.yaml`. The final record replaces it in the same directory. A record still `in-progress` means the run stopped before it could finish. If it cannot be written, nothing is injected. `tremor findings` ignores in-progress records.
- **Failed restore.** If docker stays unreachable, restore is marked failed and the same command is printed and listed under `restore.manualActions`.
- **Fault ledger.** The move back is also recorded in the [fault ledger](#fault-ledger-and-recovery) before the manifest moves, so `tremor recover`, run on the host that runs kind, puts it back without waiting for the backstop. CI checks this too.

What this cannot guarantee: if the host running kind restarts mid-fault, the backstop timer is lost with the container's processes. The parked manifest stays on the node and the next run refuses to start until it is moved back.

### Verification status

- Both components are stopped and restored end to end on kind 1.35, 1.36 and 1.37 in CI, along with the opt-in refusal, the SIGKILL backstop and `tremor recover` after a SIGKILL.
- The refusals for managed control planes, non-kind clusters, podman, several control planes, a mismatched container and in-cluster runners are tested against fakes only. **Not verified against EKS, GKE or AKS**; the [live suites](docs/live-tests.md) for them have not been run.

## Tool config

Tremor's own config is separate from experiment files. It belongs to whoever operates Tremor, not to whoever writes experiments, and it holds every organisation setting. It lives at `$TREMOR_CONFIG` or `~/.config/tremor/config.yaml`. A missing file means nothing is allowed. A fork keeps it at `config/tremor.yaml`, copied from [`config/tremor.example.yaml`](config/tremor.example.yaml), and mounts it from a ConfigMap in a cluster. The [fork guide](docs/fork-guide.md) explains the layout and how to merge upstream without conflicts, and the [upgrade notes](docs/upgrade-notes.md) list what changed.

```yaml
allowedContexts: [kind-tremor-nodes]   # exact names or cluster UIDs; node faults, control-plane faults, MCP run tool
protectedNamespaces: [monitoring]      # added to the built-in protected namespaces
nodeFaults:
  maxNodes: 1                          # 1 to 3
controlPlaneFaults:
  enabled: false                       # control-plane faults are refused unless true
  maxDurationSeconds: 120              # 10 to 600
chaosd:                                # host-stress and runtime-outage
  port: 31768
  caFile: /etc/tremor/chaosd-ca.pem
  certFile: /etc/tremor/client.pem     # for chaosd's mTLS mode; runtime-outage needs it
  keyFile: /etc/tremor/client-key.pem
  serverName: chaosd.chaos-mesh.org    # the default
githubRuns:                            # GitHub-hosted runs from tremor mcp, off unless set
  repo: acme/chaos
  gate: label
sinks:                                 # used by every run unless a flag overrides them
  webhook: {url: https://hooks.example.com/tremor, format: json}
  komodor: {url: https://api.komodor.com/mgmt/v1/events}
trackers:                              # default for track, status and verify; github or jira
  github: {repo: acme/reliability}
approvals:
  approvers:                           # empty: anyone locally, nobody in the cluster
    - {name: alice, sshKeys: [ssh-ed25519 AAAA...]}   # signs with their own key
    - {name: bob, signIn: bob@acme.example}           # approves in the console
    - carol                            # a name for tremor approve --by, outside the cluster only
  fourEyes: false                      # true: two of them must sign
changeWindows:                         # when runs may start; unset means any time
  timeZone: Europe/Dublin
  allowed:
    - {name: office-hours, days: [mon, tue, wed, thu], start: "10:00", end: "16:00"}
  freezes:
    - {name: year-end, from: 2026-12-18, to: 2027-01-04}
ledger:
  namespace: tremor-system             # fault ledger ConfigMaps; unset: runner pod's namespace, else default
reports:                               # where in-cluster run Jobs hand the full report; one or both
  volume: {claim: tremor-reports, retentionDays: 90}
  bucket: {name: acme-chaos, region: eu-west-1}
telemetry:                             # see docs/telemetry.md
  metrics: {port: 9464}                # the runner's /metrics; off unless set
  events: true                         # Kubernetes Events on targets; the default
  otlp: {endpoint: "http://otel-collector.monitoring:4318"}   # off unless set
```

Unknown keys and wildcards are rejected. Credentials never go in this file: each sink, tracker and reports bucket reads its credential from environment variables, so a `token:` key is an error. Tremor refuses a config file that other users can write to, because anyone who can edit it can widen the allowlist, unless it sits on a read-only mount such as a ConfigMap volume. Keep it outside any path an agent can write to.

`tremor config check` validates the file offline. It reports every problem with its key, lists the credential variables the file needs and whether each is set (never the values), and exits 1 on an error. `--strict` also fails on warnings such as an unset variable, for checking the config where Tremor runs. `--json` prints the result for a pipeline.

```sh
uv run tremor config check config/tremor.yaml
```

### Change windows

`changeWindows` limits when a run may start. `allowed` lists the times of day that are open, and `freezes` lists whole days on which nothing runs, which win over any allowed window. A run must have time for its fault window and its restore timeout before the window closes or a freeze begins, so a run that has started is never cut short by the clock.

Tremor refuses a run that does not fit, touches nothing and records it:

- `tremor run` exits 2 and writes a report with status `refused` and the reason. It is not sent to sinks, is not a finding and does not change the file's lifecycle state.
- In the cluster, the approval becomes `Refused` with the reason and the next opening, and the Experiment shows it as `lastRefusal`. The Job checks again before it injects.

Dry runs are not limited, except those of an [attack step](#attack-as-code-in-progress). Nor is `tremor observe`, an [AWS FIS](#aws-fis-integration) run or an [Azure Chaos Studio](#azure-chaos-studio) run, whose fault another tool injects. A [watch-only run](docs/runner.md#watch-only-runs) in the cluster is limited, so that a freeze also fails the health check of the tool it watches for. There is no flag to override a window, because whoever owns this file decides: change the file instead.

To try node faults on kind:

```sh
make kind-nodes-up                       # kind cluster "tremor-nodes": one control plane, two workers
mkdir -p ~/.config/tremor && cp examples/kind/nodes/tool-config.yaml ~/.config/tremor/config.yaml
chmod 600 ~/.config/tremor/config.yaml
make nodes-demo-up
uv run tremor run examples/kind/nodes/drain-worker.tremor.yaml --context kind-tremor-nodes --yes
make e2e-nodes                           # the end-to-end tests
make e2e-runtime                         # runtime outage; builds chaosd, needs Go
```

If a node stays NotReady and its containerd log says `too many open files`, the host may be out of inotify instances, which is more likely with two kind clusters up at once. kind's [known issues](https://kind.sigs.k8s.io/docs/user/known-issues/#pod-errors-due-to-too-many-open-files) say which limits to raise.

### Naming a cluster by its UID

A context name is a label in a local kubeconfig. Anyone can rename it, or point it at another cluster. The UID of the `kube-system` namespace belongs to the cluster itself, so an `allowedContexts` entry can use that instead of a name, or as well as one:

```yaml
allowedContexts:
  - kind-tremor                                          # this name, whatever it reaches
  - name: staging                                        # this name, only while it reaches this cluster
    clusterUid: 3f1c2a34-9b1d-4a53-8a70-0f6f3d1f6f10
  - clusterUid: 8d0e7c11-52c4-4b8e-9a53-6b1f0c9d2e77     # this cluster, whatever the context is called
```

Read a cluster's UID with `kubectl get namespace kube-system -o jsonpath='{.metadata.uid}'`, or copy `clusterUid` from a report.

- An entry with both is a pin, and it holds for every `tremor run`, dry runs and pod faults included, not only the faults that need the allowlist. If the name reaches another cluster, or Tremor cannot read the UID, nothing is run. A plain entry with the same name does not loosen it. To accept several clusters under one name, add an entry for each.
- A pin covers its own name only. The same cluster under another context name is not pinned, so an entry without a name is what allows a cluster however it is reached.
- `in-cluster` can be pinned too, which stops a tool config copied to another cluster from working there.
- The account needs `get` on the `kube-system` namespace object. The Helm chart grants run Jobs that and nothing else in `kube-system`.
- This guards against a mistaken or renamed context. It does not stop someone who can edit the tool config, or who controls the API server that answers.

## Runner image

Tremor runs in a cluster from a distroless container image: the Wolfi Python 3.13 runtime and Tremor, with no shell, no package manager and a numeric non-root user (65532). It is built with [melange](https://github.com/chainguard-dev/melange) and [apko](https://github.com/chainguard-dev/apko) on [Wolfi](https://github.com/wolfi-dev). No container daemon is involved at any step: melange builds packages in bubblewrap, apko assembles the image from them, skopeo pushes it and cosign signs it. Images are built for `linux/amd64` and `linux/arm64`, about 41 MB compressed and 154 MB on disk, more than a third of it the Kubernetes client.

| File | What it is |
| --- | --- |
| `image/apko.yaml` | The image: packages, user, entrypoint (`python3.13 -m tremor`), architectures |
| `image/melange/deps/*.yaml` | One package per runtime dependency, built from the sdist pinned in `uv.lock` |
| `image/melange/tremor.yaml` | Tremor itself; its build runs the unit tests against those packages |
| `image/recipes.py` | Generates the melange recipes from `uv.lock` |
| `image/inspect_image.py` | Fails the build on a shell, a package manager, a root user or an image over budget |
| `image/budget.json` | Size budget per architecture, compressed and uncompressed |
| `image/runner-go/` | The recipe, config and budget of the [Go runner](docs/go-runner.md)'s image: one static binary, published as `tremor-runner-go` |
| `.github/workflows/image.yml` | Builds, checks, signs and publishes both images |

**Dependencies are built from source, each as its own package** named `tremor-py-<name>`, so the SBOM lists every one with its version and source URL, and Wolfi's own Python packages, which may be at other versions, never mix in. Most are pure Python. Three publish compiled wheels, and each has a recorded decision in `image/recipes.py`: pydantic-core has no pure-Python fallback and is compiled with Rust; PyYAML and charset-normalizer use their pure-Python fallbacks, because Tremor does not need the speed-ups and the image then carries less native code. The Kubernetes client's async API (`kubernetes/aio`, more than half the client's size) is removed, because Tremor uses the synchronous client, and with it aiohttp and seven other packages it needs. A new dependency with compiled wheels, or one without a recorded licence, fails the build until someone decides.

After changing dependencies, regenerate the recipes and commit them. CI fails if they are stale:

```sh
uv lock
uv run python -m image.recipes --write
```

### Building it in your fork

The workflow builds the image on every push and pull request and checks it: no shell, non-root, within the size budget, and a Podman smoke test under the same limits as Pod Security `restricted` plus a read-only root filesystem. Pushes to your default branch and `v*` tags also publish it:

1. Enable GitHub Actions in your fork (forks start with workflows off).
2. Push to your default branch. The image goes to `ghcr.io/<your-owner>/tremor-runner`, tagged with the branch name and `sha-<commit>`. Packages start private; change the package's visibility in GitHub if your cluster pulls it without credentials.
3. Deploy by digest, not tag. The job summary shows the digest and the verify command:

```sh
cosign verify ghcr.io/<your-owner>/tremor-runner@sha256:... \
  --certificate-identity-regexp '^https://github.com/<your-owner>/tremor/' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

The signature is keyless: it is tied to your fork's workflow identity, so no signing key is stored anywhere. The SPDX SBOM for the index and for each architecture is attached as a cosign attestation (`cosign verify-attestation --type spdxjson ...`).

If the image grows past `image/budget.json`, the build fails. Raise the budget in the same pull request as the change that needs it, so the growth is reviewed.

### Running it

The image runs under Pod Security `restricted`. `examples/runner/pod.yaml` shows the security context it is built for, in the namespace from `examples/runner/namespace.yaml`, which enforces `restricted`: `runAsNonRoot`, no privilege escalation, all capabilities dropped, `RuntimeDefault` seccomp and a read-only root filesystem, with an `emptyDir` for reports. The Helm chart in `deploy/helm/tremor/` deploys the in-cluster runner with that security context. Locally, Podman works without a daemon:

```sh
podman run --rm --read-only --cap-drop=ALL --security-opt=no-new-privileges \
  -v "$PWD/examples:/examples:ro" ghcr.io/<your-owner>/tremor-runner:main \
  validate /examples/kind/demo-pod-delete.tremor.yaml
```

Mount the tool config from a ConfigMap and set `TREMOR_CONFIG`, as the [fork guide](docs/fork-guide.md#in-a-cluster) shows.

What the image cannot do, by design: control-plane faults (they call `docker` on the kind host), remediation and drafting commands that run an operator's own program (the program is not in the image), and anything that needs a shell. In a pod, Tremor signs in with the pod's service account and reads no kubeconfig.

## Engines

An engine is whatever injects the fault. It is chosen for each experiment, first match wins:

1. `fault.engine` in the experiment file. The file is what gets approved, so `--engine` cannot overrule it
2. `--engine NAME` on the command line
3. `engines.prefer` in the tool config, by fault type
4. `engines.default` in the tool config. Faults that engine does not have go to Tremor's own engine. `runner.engine` replaces it for runs in the cluster only
5. Tremor's own engine, `kubernetes`

```yaml
# Tool config
engines:
  default: chaos-mesh
  prefer: {pod-delete: kubernetes}
  allowed: [kubernetes, chaos-mesh]   # default: every engine
```

Each engine declares the faults it can inject, the fields it honours, whether an abort ends the fault early, and how the fault is undone. `tremor engines` lists all of it. `tremor validate`, `tremor plan` and `tremor run` refuse an experiment whose engine lacks the fault, or would ignore one of its fields, before they contact the cluster. Tremor never swaps in another tool for one that cannot do the job. If no engine was named and Tremor's own cannot run the fault, `validate` and `plan` say which can and still pass, because the file is sound. `run` refuses.

The report and the plan name the engine and the setting that chose it.

| Engine | Flag | What it does | Needs |
| --- | --- | --- | --- |
| Native | `--engine kubernetes` (default) | Deletes pods, scales and restarts workloads, and cordons and drains nodes, through the Kubernetes API. Uses the EC2 API for `node-stop`, chaosd for `host-stress` and `runtime-outage`, and docker for `control-plane-stop` | A kubeconfig, or a service account in a pod. AWS credentials, chaosd or docker for the faults that use them |
| Chaos Mesh | `--engine chaos-mesh` | Creates a `PodChaos`, `StressChaos` or `NetworkChaos` object, waits for the controller to report it injected, and deletes it afterwards | [Chaos Mesh](https://chaos-mesh.org/) 2.8 already installed in the cluster |
| LitmusChaos | `--engine litmus` | Creates a `ChaosEngine` for the [network faults](#network-faults) except partitions, `pod-stress` and `container-kill`, waits until Litmus notes every pod as hit, deletes it afterwards and checks that every pod is clean. See [Faults through LitmusChaos](docs/litmus.md) | The operator and Kubernetes experiments of [LitmusChaos](https://litmuschaos.io/). CI uses 3.31 |
| Envoy Gateway | `--engine envoy-gateway` | Creates a `BackendTrafficPolicy` on a route for the [HTTP faults](#through-envoy-gateway), waits until it is accepted, and deletes it afterwards | [Envoy Gateway](https://gateway.envoyproxy.io/) already serving the route. CI uses 1.10 |
| Istio | `--engine istio` | Creates a `VirtualService` for the [HTTP faults](#through-istio), or adds the fault to one that is there if the experiment allows it, and undoes it afterwards | [Istio](https://istio.io/) already carrying the calls to the Service. CI uses 1.32 |
| Toxiproxy | `--engine toxiproxy` | Adds a toxic to a proxy for the [TCP faults](#tcp-faults) and deletes it afterwards. A Job deletes it if Tremor dies | [Toxiproxy](https://github.com/Shopify/toxiproxy) 2.13 or later that the application connects through, and a runner image for the Job |

Chaos Mesh 2.8 lists Kubernetes 1.35 to 1.37 as supported, and CI installs it with helm on kind for each of those versions and runs the pod-kill, container-kill, stress and network experiments through it. Snapshots, dry-run target selection and the restore wait use the Kubernetes API for every engine, so the evidence is judged the same way whatever injected the fault.

Limits of the Chaos Mesh engine today:

- Only `pod-delete`, [`pod-stress` and `container-kill`](#pod-stress-and-container-kill), and the [network faults](#network-faults) are supported.
- Label selectors must be equality terms such as `app=demo,tier=web`. Set-based selectors (`in`, `notin`, `!=`) are refused rather than approximated.
- Restore waits for the Chaos Mesh object to finish deleting (Chaos Mesh removes it asynchronously) and fails if it does not go away.
- Tremor does not install or upgrade Chaos Mesh. `make chaos-mesh-up` shows a working helm install for kind.

### Adding an engine

Write an `EngineSpec` (`src/tremor/engines/registry.py`) that declares what the engine can do and builds an object with the `Engine` protocol (`src/tremor/engines/base.py`).

```python
ENGINE = EngineSpec(
    name="acme",
    needs="the acme agent",
    faults={
        "network-latency": FaultSupport(
            fields=frozenset({"fault.latency", "blastRadius.labelSelector", "blastRadius.maxPods"}),
            halt=True,
            undo="reverts",
        ),
    },
    build=lambda request: AcmeEngine(request.context),
    undoers={"remove-rule": acme_undoer},
)
```

- `fields` are the schema paths the engine honours. An experiment that relies on any other is refused, and defaults such as `maxPods: 1` count.
- `undo` is `reverts`, `heals` (Kubernetes replaces what was lost) or `none`. An engine that reverts must record each step before the change, as kind `<engine name>/<step>`, and give `undoers` for them so that `tremor recover` works after a crash.
- `check` can refuse a value the engine cannot express. It must not contact anything.

Tremor finds the engine through the `tremor.engines` entry point group of an installed package, or through the tool config:

```yaml
engines:
  load: {acme: "acme_chaos.engine:ENGINE"}
```

It is imported only when something names it, except by `tremor engines`, which imports them all. Its code runs with Tremor's rights, so install only what you trust. An engine can inject only the fault types in Tremor's schema. For runs in the cluster its code must also be in the runner image, which the image workflow does not do for you. See the [fork guide](docs/fork-guide.md#engines-of-your-own).

An engine that ships with Tremor goes in `src/tremor/engines/builtin.py` and, if it injects `pod-delete`, in `ENGINES` in `tests/unit/test_engine_contract.py`. Every engine must meet that contract, with tests of its own where the suite does not fit, as for LitmusChaos, Envoy Gateway, Istio and Toxiproxy: snapshot, respecting the blast radius, dry runs that change nothing, a repeatable halt, and a restore that returns a result instead of raising. Engines that need an external service should add an opt-in end-to-end test like `tests/integration/test_chaos_mesh.py`.

## Design

- **Engine-neutral files.** The schema describes the fault, not the tool. Engines implement one small protocol (`snapshot`, `inject`, `halt`, `restore`) in `src/tremor/engines/base.py`, so another fault injection tool can run the same file through an adapter.
- **Evidence first.** Every run, including failed and aborted ones, writes a report with the pods in the blast radius before and after, the targets chosen and any error.
- **Credentials stay outside the repo.** Tremor uses your kubeconfig (or `KUBECONFIG`), or the service account in a pod. Tokens for sinks, trackers and GitHub come from environment variables only.

## Testing

```sh
make check                      # ruff, ruff format, mypy (strict), pytest
make go-check && make go-parity # the Go runner's tests, then the unit suite with both runners
make kind-up && make e2e        # opt-in end-to-end tests against kind, including the abort path
make e2e-chaos-mesh             # installs Chaos Mesh with helm, then runs the Chaos Mesh tests
make e2e-litmus                 # installs LitmusChaos with helm, then runs the same faults through it
make e2e-envoy-gateway          # installs Envoy Gateway with helm, then runs the HTTP fault tests
make e2e-istio                  # installs Istio with istioctl, then runs the HTTP fault tests
make e2e-toxiproxy              # the TCP fault tests; needs the runner image (make helm-image)
make kind-nodes-up && make e2e-nodes   # node faults on a separate two-worker kind cluster
make e2e-control-plane                 # control-plane faults on the "tremor" cluster; needs docker
make psa-check                         # the example runner pod is admitted under Pod Security restricted
```

Unit tests use fake Kubernetes clients and need no cluster. CI runs unit tests on Python 3.10 to 3.13 and the end-to-end tests, for the native engine, Chaos Mesh, LitmusChaos, Envoy Gateway, Istio, node faults and control-plane faults, on kind with Kubernetes 1.35, 1.36 and 1.37. It also installs the Helm chart on kind with 1.35 and 1.37, and runs the Toxiproxy tests there.

### Live GitHub tests

The tracker contract tests run against an in-memory GitHub fake by default. The same tests can run against the real GitHub API, to check what the fake cannot: that search finds the hidden finding marker, that labels stick, and that read-back and reopen behave as the fake assumes. They cover create, dedupe by marker, read-back, comments, reopen and a refused token.

They run only when both `TREMOR_LIVE_GITHUB_TOKEN` and `TREMOR_LIVE_GITHUB_REPO` are set. They never run in GitHub Actions, even with both set, and they refuse a repository that is public or that the token cannot read. Use a private repository made for this and nothing else, and a fine-grained token limited to that repository with Issues read and write. Without both variables the tests show as skipped, which is what CI shows.

```sh
read -rs TREMOR_LIVE_GITHUB_TOKEN && export TREMOR_LIVE_GITHUB_TOKEN   # keeps the token out of shell history
export TREMOR_LIVE_GITHUB_REPO=you/tremor-live-scratch
uv run pytest -m live_github
```

Each test uses finding ids unique to that run, so earlier runs' issues do not interfere. Duplicate detection waits up to two minutes for GitHub search to index a new issue, so a full run takes a few minutes. Issues cannot be deleted through the REST API, so each test closes the issues it created as not planned; delete the repository when you are done with it. GitHub drops labels silently when a token may not set them, so a read-back failure showing `accepted` where `proposed` was expected points at the token's permissions. Nothing about the live run, the token or the repository is written to disk.

### Live platform and vendor tests

Opt-in suites run Tremor against EKS, GKE, AKS and OpenShift clusters, a real EC2 instance, AWS FIS, chaosd on your own node and Komodor. Each runs only when `TREMOR_LIVE_SUITES` names it, and never in CI. Some cost money. None has been run yet. See [Live platform and vendor tests](docs/live-tests.md).

## Limitations

- Pod deletion cannot be halted once issued. Restore waits for the owning controller to replace pods; Tremor does not recreate them, so a bare pod with no controller is never restored.
- Prometheus queries must return one series or a scalar. Tremor does not work out burn rates from an SLO: write the burn rate as the query.
- A round of probes that is slower than `intervalSeconds` delays the next one.
- Kubernetes probes do not read DaemonSets.
- The [console](docs/console.md) cannot start or stop runs. Its sign-in has been tested against a stand-in identity provider only.
- One cluster per run, and no custom fault agents.
- Node faults: cordon, drain, chaosd host stress and containerd outages are tested against a kind cluster. VM stop (AWS only) and CRI-O outages are tested against fakes. See [Node faults](#node-faults).
- Control-plane faults run on kind only, and only stop the scheduler or controller manager. See [Control-plane faults](#control-plane-faults). On a managed control plane, [cut chosen pods off from the API server](docs/api-server-loss.md) instead.
- GitHub-hosted runs are tested against a fake GitHub API only. See [GitHub-hosted runs](#github-hosted-runs).

## Feedback and contributing

Bug reports and first impressions are both welcome as [issues](https://github.com/sjgmdcx/tremor/issues/new/choose). [CONTRIBUTING.md](CONTRIBUTING.md) says how to set up, test and propose a change. Report security problems privately, as [SECURITY.md](SECURITY.md) describes.

## Licence

Tremor is released under the [Apache License 2.0](LICENSE).

## AI assistance

Tremor is human designed and AI assisted. The maintainer designs the architecture and is responsible for its security. AI tools help write the code, the tests and the documentation under that direction. The maintainer reviews the critical parts, which are the safety guard rails, fault injection, and the abort and restore paths, and approves every change before it is merged.
