# Architecture

![Tremor architecture: inputs, core, engines, targets and outputs](diagrams/tremor-architecture.svg)

## Tech stack

| Part | Built with |
| --- | --- |
| Core, command line, runner | Python 3.10 or later: Pydantic, PyYAML, the Kubernetes client, cryptography, PyJWT. Built with hatchling, locked with uv |
| Checks | pytest, ruff, mypy (strict) |
| Go runner | Go (`runner-go/`), client-go. Schedules only, and run Jobs stay in Python |
| Console | React, Material UI, TypeScript and Vite (`console/app/`, Node 22), served by Python's standard library |
| Deployment | Helm chart, CRDs, ValidatingAdmissionPolicies (Kubernetes 1.30 or later) |
| Images | melange and apko on Wolfi, signed with cosign. No container daemon |
| CI | GitHub Actions, with kind for end-to-end tests |

## How it fits together

A run goes through `cli.py` (or a run Job through `run_resource.py`) to `runner.py`, which checks steady state, asks an engine to inject, watches the probes, aborts if told to, restores and writes the report. Engines implement one protocol in `engines/base.py`, so the runner never knows which tool injected.

| Component | Modules in `src/tremor/` |
| --- | --- |
| Experiment model | `schema.py`, `resources.py`, `targeting.py`, `schedule.py` |
| Run loop and probes | `runner.py`, `probes.py`, `kubeprobes.py`, `observe.py`, `symptoms.py` |
| Engines | `engines/` (`registry.py` declares what each can do) |
| Safety | `killswitch.py`, `ledger.py`, `lease.py`, `changewindow.py`, `cluster.py` |
| Approval | `approval.py`, `signed_approval.py`, `sshsig.py`, `confirm.py`, `lifecycle.py` |
| In-cluster runner | `runner_loop.py`, `controller.py`, `run_resource.py`, `run_request.py`, `verdict.py` |
| Evidence and follow-up | `report.py`, `handoff.py`, `s3.py`, `findings.py`, `sink.py`, `platforms.py`, `tracker.py`, `jira.py`, `remediation*.py` |
| Telemetry | `metrics.py`, `events.py`, `otlp.py`, `telemetry.py` |
| Console | `console/` |
| Agents and other tools | `mcp_server.py`, `mcp_http.py`, `github_runs*.py`, `steadybit.py`, `fis.py`, `chaos_studio.py`, `krkn_ai.py` |
| Attack-as-Code | `attack_*.py`, `decoy_*.py`, `ai_probes.py`, `net_probes.py`, `web_probes.py` |
| Config | `toolconfig.py`, `configcheck.py`, `project.py`, `apigroup.py` |

Every file is listed in the [manifest](MANIFEST.md).

## Trust boundaries

- The runner never injects. Each run Job gets only the permissions its fault needs.
- The tool config belongs to the operator, apart from experiment files.
- Admission policies limit Tremor's own accounts, so they hold even if Tremor has a bug.

The [chart README](../deploy/helm/tremor/README.md) sets out what each account can do, and [SECURITY.md](../SECURITY.md) what counts as a flaw.

## Data models

| Model | Where it lives | Defined in |
| --- | --- | --- |
| `Experiment` (hypothesis, probes, fault, blast radius, abort, duration, restore, schedule) | A YAML file or a custom resource | `schema.py`, `resources.py` |
| `ExperimentApproval` (spec hash, signatures, on-demand limits) | A custom resource | `resources.py` |
| `ExperimentRunRequest` | A custom resource | `resources.py`, `run_request.py` |
| Local approval (file hash, name, time) | `tremor-approvals/<experiment>.json` | `approval.py` |
| Run record | `report.json` and `report.md` under `tremor-reports/` | `runner.py`, `report.py`, [JSON Schema](../schemas/report.schema.json) |
| Fault ledger entry (undo steps, heartbeat) | ConfigMap `tremor-fault-<run id>` | `ledger.py` |
| Kill switch | ConfigMap `tremor-halt` | `killswitch.py` |
| Finding | `tremor-findings/findings.json` | `findings.py` |
| Remediation proposal | `tremor-proposals/<id>.json` | `remediation.py`, [JSON Schema](../schemas/proposal.schema.json) |
| Tool config | `$TREMOR_CONFIG` or `~/.config/tremor/config.yaml` | `toolconfig.py` |

The CRDs in `deploy/crds/` and the chart are generated from the Python models by `tremor manifests`, as are the JSON Schemas the Go runner reads. The Go runner must behave as the Python one does, and `make go-parity` checks it.
