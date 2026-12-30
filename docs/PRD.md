# Product scope and features

This page describes Tremor as it is built. It was written from the code and the [README](../README.md), not from an original requirements document. Targets, users beyond those named here, and success measures are not recorded in this repository.

## Problem

Before a release, answer one question: does this service survive a given failure, and can you prove it?

## Who it is for

A platform engineer or SRE on a small team that wants repeatable resilience checks. Organisations fork the repository and keep their own settings in it, rather than installing a package.

## Position

Tremor is Chaos-as-Code. It owns what surrounds a fault: the experiment definition, safety limits, steady-state checks, abort, restore and evidence. It can inject faults itself or through another tool, and works with tools it does not drive by watching them. It does not try to replace Chaos Mesh, LitmusChaos, Gremlin or the cloud providers' fault injection services.

Whether this gap matters to enough teams is an open question.

## Principles

- Experiments are reviewable files, and an approval is bound to their exact bytes.
- A bounded blast radius, hard caps and refused system namespaces.
- Every run that can change something tries to restore, and leaves a report.
- A file describes the fault, not the tool that injects it. Tremor never swaps in another tool for one that cannot do the job.
- Nothing owner-specific is written into the code. A fork sets its own owner and API group.
- An AI agent may read, plan and ask, but cannot approve a run through Tremor's tools.

## Features

Commands for each are in the [runbook](RUNBOOK.md).

| Area | Built |
| --- | --- |
| Experiments | YAML or Kubernetes resources, starter files, kube-monkey import, plan and validate |
| Faults | Pods, workloads, network, stress, HTTP, TCP, nodes, host, container runtime, kind control plane, watch-only |
| Engines | Native Kubernetes, Chaos Mesh, LitmusChaos, Envoy Gateway, Istio, Toxiproxy, and engines of your own |
| Probes | HTTP, Prometheus, Kubernetes |
| Safety | Abort conditions, restore, kill switch, fault ledger and recovery, change windows, PodDisruptionBudgets, cluster UID pins |
| Approval | Named and SSH-signed approvals, two people, console sign-in, on-demand limits |
| In cluster | Runner (Python, or Go scheduler), Helm chart, per-fault RBAC, admission policies, distroless image |
| Automation | Schedules, random times, run requests, steps in Chaos Mesh, LitmusChaos, Harness and Steadybit |
| Evidence | Markdown and JSON reports, PDF, console, volume or bucket storage, metrics, Events, OpenTelemetry |
| Follow-up | Findings, webhook, incident.io, PagerDuty, Komodor, GitHub Issues, Jira, remediation pull requests |
| Agents | MCP read tools, gated run tool, GitHub-hosted runs, verdict endpoint |
| Watched tools | AWS FIS, Azure Chaos Studio, Gremlin, Krkn-AI |
| Attack-as-Code | Fixed attack steps run as a decoy account, judged against ARTEX detections. In progress |

"Built" does not mean tried against the real product. [What has been tested](../README.md#what-has-been-tested) says which have only met a fake.

## Not done

Open work is tracked in the project feature list. [Issues](https://github.com/sjgmdcx/tremor/issues) are intake only: reports and requests from outside, and items from forked repositories and industry feeds, until they are reviewed and turned into features. The README lists [where it is going](../README.md#where-it-is-going) and the [current limitations](../README.md#limitations): no starting or stopping runs from the console, one cluster per run, no custom fault agents, and `node-stop` on AWS only.
