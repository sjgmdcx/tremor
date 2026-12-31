# Runbook

How to run, test and use everything Tremor can do. Each section gives the commands and links to the page with the detail. [What has been tested](../README.md#what-has-been-tested) says which parts have only met a fake.

> Run Tremor only against clusters you own or are authorised to test. It deletes real pods, drains real nodes and can stop real virtual machines.

Commands are written as `tremor …`. From a checkout, run them as `uv run tremor …`. `tremor <command> --help` lists every option.

- [Set up](#set-up)
- [Write an experiment](#write-an-experiment)
- [Run an experiment](#run-an-experiment)
- [Approve before running](#approve-before-running)
- [Faults](#faults)
- [Watch another tool's fault](#watch-another-tools-fault)
- [Stop and recover](#stop-and-recover)
- [Run inside the cluster](#run-inside-the-cluster)
- [Results, findings and follow-up](#results-findings-and-follow-up)
- [Console](#console)
- [Agents, GitHub and other platforms](#agents-github-and-other-platforms)
- [Attack-as-Code](#attack-as-code)
- [Tool config and environment](#tool-config-and-environment)
- [Develop and test](#develop-and-test)

## Set up

Needs Python 3.10 or later, [uv](https://docs.astral.sh/uv/), Docker, [kind](https://kind.sigs.k8s.io/) v0.33 or later and kubectl, on a host with cgroup v2.

```sh
git clone https://github.com/sjgmdcx/tremor && cd tremor
uv sync
make kind-up            # kind cluster "tremor"
make experiment         # a three-replica app loses a pod and should hold
make abort-demo         # a one-replica app loses its pod, so the run aborts and restores
make kind-down
```

An organisation does not install a package. It forks the repository and keeps its settings in `config/`. See the [fork guide](fork-guide.md), and set your own API group before the first install.

## Write an experiment

```sh
tremor init web checkout --namespace shop --replicas 4 --url http://checkout.shop.svc.cluster.local/healthz
tremor kube-monkey deployments.yaml          # from existing kube-monkey labels
tremor validate experiment.yaml
tremor plan experiment.yaml                  # what a run would do, no cluster needed
tremor convert experiment.yaml               # short form to Kubernetes resource
tremor engines                               # which engine can inject which fault
```

`init` takes `web`, `worker` or `stateful`. See [Starter experiments](starters.md), [Moving from kube-monkey](kube-monkey.md) and the ready-made ones in [tremor-experiments](https://github.com/sjgmdcx/tremor-experiments).

An experiment states a hypothesis, probes, a fault, a blast radius, abort conditions, a duration and a restore timeout. The [example file](../README.md#experiment-file) is annotated. Then:

- **Which pods, how many:** `labelSelector` or `workloadRef`, `percent`, `maxPods` (up to 10), `excludeLabels`, `optInLabel`, `podDisruptionBudgets`. See [Targeting](../README.md#targeting).
- **What healthy means:** `http`, `prometheus` (instant or range) and `kubernetes` probes. See [Probes](../README.md#probes).

## Run an experiment

```sh
tremor run experiment.yaml --context kind-tremor --dry-run    # pick targets, change nothing
tremor run experiment.yaml --context kind-tremor              # asks for confirmation
tremor run experiment.yaml --context kind-tremor --yes        # no prompt, for CI
tremor run experiment.yaml --expect aborted --yes             # test the abort path
tremor run experiment.yaml --engine chaos-mesh                # pick the engine
```

The verdict is `held`, `refuted` or `inconclusive`, and the exit code is 0 when `held`. Reports land in `tremor-reports/<experiment>/<timestamp>/` as `report.md` and `report.json`. `tremor schema` prints the JSON Schema of the latter. See [How a run works](../README.md#how-a-run-works) and [Run record](../README.md#run-record).

Runs outside a [change window](../README.md#change-windows) in the tool config are refused.

## Approve before running

```sh
tremor approve experiment.yaml --by "Ada Lovelace" --note "reviewed in PR 42"
tremor run experiment.yaml --approved         # refuses if the file changed by one byte
```

On your own machine `--by` is only a name. In the cluster the approval must be signed with the approver's SSH key or made in the signed-in console:

```sh
tremor approve experiment.yaml --as-resource --by alice --namespace tremor-system \
  --sign-with ~/.ssh/id_ed25519 > approval.yaml
kubectl apply -f approval.yaml
```

Two-person approval and limited on-demand approvals are in [Approvals](approvals.md). The states a file moves through are in [Lifecycle states](../README.md#lifecycle-states).

## Faults

| Fault | Engine | Detail |
| --- | --- | --- |
| `pod-delete` | native or `chaos-mesh` | [Experiment file](../README.md#experiment-file) |
| `scale-down`, `rollout-restart` | native | [Workload faults](../README.md#workload-faults) |
| `network-latency`, `network-loss`, `network-bandwidth` | `chaos-mesh` or `litmus` | [Network faults](../README.md#network-faults), [API server loss](api-server-loss.md) |
| `network-partition` | `chaos-mesh` | [Network faults](../README.md#network-faults) |
| `pod-stress`, `container-kill` | `chaos-mesh` or `litmus` | [Pod stress and container kill](../README.md#pod-stress-and-container-kill), [LitmusChaos](litmus.md) |
| `http-delay`, `http-abort` | `envoy-gateway` or `istio` | [HTTP faults](../README.md#http-faults) |
| `tcp-latency`, `tcp-bandwidth`, `tcp-timeout`, `tcp-reset` | `toxiproxy` | [TCP faults](../README.md#tcp-faults) |
| `node-cordon`, `node-drain`, `node-stop` | native (`node-stop` is AWS EC2 only) | [Node faults](../README.md#node-faults) |
| `host-stress`, `runtime-outage` | native, through chaosd | [Node faults](../README.md#node-faults) |
| `control-plane-stop` | native, kind only, off by default | [Control-plane faults](../README.md#control-plane-faults) |
| `attack-step` | native | [Attack-as-Code](#attack-as-code) |
| `external` | none, another tool injects | [Watch another tool's fault](#watch-another-tools-fault) |

Node and control-plane faults are refused until the cluster is listed in `allowedContexts`. Each engine needs its tool already installed. On kind, `make chaos-mesh-up`, `litmus-up`, `envoy-gateway-up`, `istio-up` or `toxiproxy-up` does that. Node faults need the two-worker cluster from `make kind-nodes-up nodes-demo-up`. Ready-to-run files are in [examples/kind](../examples/kind).

## Watch another tool's fault

Tremor runs the probes and gives a verdict while something else injects. It cannot enforce the blast radius or restore.

```sh
tremor observe experiment.yaml --verdict-port 8090      # GET /verdict: 200 while held
tremor fis experiment.yaml --event event.json --fis-experiment-id EXT123 --stop-on-refute
tremor chaos-studio experiment.yaml --resource-id "$RESOURCE_ID" --cancel-on-abort
tremor krkn-ai RESULTS_DIR --watch report.json          # one report per Krkn-AI scenario
```

See [watch-only runs](runner.md#watch-only-runs), [AWS FIS](../README.md#aws-fis-integration), [Azure Chaos Studio](azure-chaos-studio.md), [Gremlin](gremlin.md) and [Krkn-AI](krkn-ai.md).

## Stop and recover

```sh
tremor halt --reason "checkout is down" --by alice --ledger-namespace tremor-system
tremor halt --status --ledger-namespace tremor-system
tremor resume --ledger-namespace tremor-system
tremor recover --context kind-tremor --list
tremor recover --context kind-tremor --dry-run
tremor recover --context kind-tremor                    # undo what dead runs left behind
```

Ctrl-C and SIGTERM abort and restore by themselves. `recover` is for runs that were killed outright. Without Tremor to hand, `kubectl -n tremor-system create configmap tremor-halt` stops everything. See [Kill switch](../README.md#kill-switch) and [Fault ledger and recovery](../README.md#fault-ledger-and-recovery).

## Run inside the cluster

```sh
cp config/helm-values.example.yaml config/helm-values.yaml
cp config/tremor.example.yaml config/tremor.yaml
tremor config check config/tremor.yaml
kubectl create namespace tremor-system
kubectl label namespace tremor-system pod-security.kubernetes.io/enforce=restricted
helm upgrade --install tremor deploy/helm/tremor --namespace tremor-system \
  -f config/helm-values.yaml --set-file config.toolConfig=config/tremor.yaml
```

Set `image.repository` and `image.digest` to your own build first. No fault permission is granted until you list namespaces under `faults`, and each namespace also needs the label `<API group>/chaos=allowed`. The [chart README](../deploy/helm/tremor/README.md) has the values and RBAC.

Apply an `Experiment` and a signed `ExperimentApproval`, and the runner starts one Job. It can also:

- **Run on a schedule**, fixed or at random times: [Schedules](runner.md#schedules).
- **Run when another tool asks**, within limits approvers signed: `tremor request checkout-survives-pod-loss --namespace tremor-system`. See [Run requests](run-requests.md), and [steps in Chaos Mesh, LitmusChaos and Harness](platform-steps.md). `tremor steadybit --cluster-name NAME` serves the [Steadybit extension](steadybit.md).
- **Keep reports** on a volume or S3-compatible bucket: [Reports](runner.md#reports).
- **Serve verdicts** to other tools: [Verdict endpoint](verdict-endpoint.md).
- **Send metrics, Events and traces**: [Telemetry](telemetry.md).
- **Schedule from Go** instead of Python: [The Go runner](go-runner.md). Python is the default.

`runner`, `run-resource` and `toxic-timer` are what the pods run. You do not normally type them. The image is built without a container daemon and runs under Pod Security `restricted`: [Runner image](../README.md#runner-image).

## Results, findings and follow-up

```sh
tremor findings                                          # from tremor-reports/ to tremor-findings/
tremor track --repo acme/reliability --dry-run           # GitHub issues, one per finding
tremor track --jira-site https://example.atlassian.net --jira-project OPS
tremor status --repo acme/reliability
tremor verify tremor-reports/NAME/TIMESTAMP --repo acme/reliability
```

`run` can also send each result out: `--sink URL` (signed webhook or CloudEvents), `--incident-io URL`, `--pagerduty`, `--komodor URL`. Credentials come from the environment. See [Trackers](../README.md#trackers) and [Platform sinks](../README.md#platform-sinks).

To propose a fix as a draft pull request, which needs a second person to sign it off:

```sh
export TREMOR_REMEDIATION=1
tremor remediate propose --finding FINDING_ID --repo acme/checkout \
  --file deploy/checkout.yaml --source-dir ../checkout --by dana
tremor remediate show PROPOSAL_ID
tremor remediate approve PROPOSAL_ID --by sam
tremor remediate open-pr PROPOSAL_ID
tremor remediate status PROPOSAL_ID
```

`remediate` also has `edit`, `reject`, `list` and `schema`. See [Remediation](../README.md#remediation-proposals-and-draft-prs).

## Console

```sh
make console          # once, needs Node 22
tremor console        # runs, findings, insights and PDF reports, on localhost:8080
```

It cannot start or stop a run. With `--sign-in` it can be published, and with `--approvals` as well, approvers can approve experiments. See [The console](console.md).

## Agents, GitHub and other platforms

```sh
tremor mcp                                               # MCP over stdio
TREMOR_MCP_TOKEN=... tremor mcp --http                   # read tools only, over HTTP
tremor confirm experiment.yaml --context kind-tremor     # one-time token for run_approved
```

An agent can read, plan and ask. It can run only an approved file, with a token a person made, on an allowed context. See [MCP server](../README.md#mcp-server-read-tools), [Gated run tool](../README.md#gated-run-tool) and [Resolve AI](resolve-ai.md).

[GitHub-hosted runs](../README.md#github-hosted-runs) let the agent open a request that a named person approves in GitHub before a workflow runs it. `tremor github-run start`, `finish` and `show` are the workflow's steps.

## Attack-as-Code

Runs one built-in attack step as a decoy account and checks whether your detection notices. In progress. No free text or commands are accepted. The step names are `AttackStepName` in [schema.py](../src/tremor/schema.py).

Change windows, cluster UID pins and the kill switch apply, and turning the switch on mid-run stops the step and removes the decoy range. `--dry-run` creates and sends nothing, and unlike other dry runs it is also refused outside a window or with the switch on.

```yaml
apiVersion: tremor/v1alpha1
kind: Experiment
metadata: {name: list-secrets-is-noticed}
hypothesis: A decoy account listing secrets is noticed
steadyState:
  allowedHosts: [127.0.0.1]
  probes: [{name: demo, type: http, url: "http://127.0.0.1:30080/"}]
fault: {type: attack-step, step: list-secrets}
blastRadius: {namespace: tremor-decoy}
abortConditions: [{probe: demo, consecutiveFailures: 3}]
duration: 30s
restore: {timeoutSeconds: 90}
```

It needs an approval by someone in `approvals.approvers`, and these variables:

| Variable | Value |
| --- | --- |
| `TREMOR_PROBE_IMAGE` | An image with `python3` |
| `TREMOR_ATTACK_PROBES` | Targets the decoy must not reach, as `name=host:port`, comma separated |
| `TREMOR_ATTACK_CONTROL_NAMESPACE` | A namespace that can reach them |
| `TREMOR_DECOY_WEB_IMAGE` | An image with Python and Tremor. Web, AI and network steps only |
| `TREMOR_DECOY_FIREWALL_IMAGE` | An image with `lewaf` installed. `web-firewall-bypass` and `web-request-handling` only: these two run through a LeWAF reverse proxy in front of the decoy site, not the site directly |

```sh
tremor approve attack.yaml --by alice
tremor run attack.yaml --approved
tremor attack-judge tremor-reports/attack-NAME.json      # on the machine ARTEX runs on
tremor attack-install-sensor DECOY_NAMESPACE --approved  # prints manifests, applies nothing
```

The break-in steps are reported as `not judged`, so check their alerts in ARTEXXETRA by hand. The decoy namespace must not exist beforehand. Tremor creates it and removes it. `hack/attack-trial/attack-trial.sh` runs every step on a disposable k3s virtual machine: `check`, `setup`, `run`, `stop`, `remove`. See [Attack-as-Code](../README.md#attack-as-code-in-progress).

## Tool config and environment

The tool config holds everything an operator decides: allowed clusters, approvers, change windows, sinks, trackers, reports and telemetry. It is read from `$TREMOR_CONFIG`, else `~/.config/tremor/config.yaml`. A missing file allows nothing risky.

```sh
tremor config check config/tremor.yaml --strict
```

See [Tool config](../README.md#tool-config) and [config/tremor.example.yaml](../config/tremor.example.yaml). After merging upstream into a fork, read the [upgrade notes](upgrade-notes.md).

| Variable | Used for |
| --- | --- |
| `TREMOR_CONFIG`, `TREMOR_OWNER`, `TREMOR_API_GROUP` | Config file, owner and API group |
| `TREMOR_LEDGER_NAMESPACE`, `TREMOR_STARTED_BY` | Fault ledger namespace, who started a run |
| `TREMOR_SINK_SECRET`, `TREMOR_INCIDENT_IO_TOKEN`, `TREMOR_PAGERDUTY_ROUTING_KEY`, `TREMOR_KOMODOR_API_KEY` | Sinks |
| `GITHUB_TOKEN`, `JIRA_EMAIL`, `JIRA_API_TOKEN` | Trackers |
| `TREMOR_REMEDIATION`, `TREMOR_REMEDIATION_TOKEN` | Remediation pull requests |
| `TREMOR_MCP_TOKEN`, `TREMOR_GITHUB_TOKEN`, `TREMOR_VERDICT_TOKEN` | MCP over HTTP, GitHub-hosted runs, verdict endpoint |
| `TREMOR_CONSOLE_CLIENT_SECRET`, `TREMOR_CONSOLE_SIGNING_KEY` | Console sign-in |
| `TREMOR_RUNNER_IMAGE` | Clean-up Job for TCP faults outside the cluster |

## Develop and test

```sh
make check                      # ruff, format, mypy, generated files, unit tests
make go-check && make go-parity # Go runner, then the unit tests against both runners
make console-check              # console types and tests
make helm-lint                  # chart
make kind-up && make e2e        # end to end on kind
```

End-to-end targets for the rest: `e2e-chaos-mesh`, `e2e-litmus`, `e2e-envoy-gateway`, `e2e-istio`, `e2e-toxiproxy`, `e2e-nodes`, `e2e-runtime`, `e2e-control-plane`, `e2e-helm`, `e2e-steps`, and `psa-check`. See [Testing](../README.md#testing).

After changing the experiment file or a CRD run `tremor manifests`. After changing dependencies run `uv run python -m image.recipes --write`.

Suites against real GitHub, clouds and vendors are opt-in and never run in CI: [live tests](live-tests.md). Workspace rules are in [AGENTS.md](../AGENTS.md).
