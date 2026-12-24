# Telemetry

Tremor tells the systems that already watch your cluster what it is doing, in three ways. Each is set under `telemetry` in the [tool config](../README.md#tool-config):

```yaml
telemetry:
  metrics:
    port: 9464                 # the default; off unless metrics is present
  events: true                 # the default; false turns them off
  otlp:                        # off unless present
    endpoint: http://otel-collector.monitoring:4318
    resourceAttributes:
      k8s.cluster.name: staging
```

None of it can change a run. Events and exports leave from background threads, a finished run waits at most 5 seconds for them, and whatever could not be sent is one line on stderr. All three carry only what the [sinks](../README.md#webhook-sink) may send: probe URLs and detail, abort reasons and error text stay in the report.

## Metrics

A run Job is gone before Prometheus would scrape it, so the runner counts for it and serves `/metrics`. Runs started with `tremor run` outside the runner are not counted.

| Metric | Type | Labels | Counts |
| --- | --- | --- | --- |
| `tremor_runs_total` | counter | `experiment`, `result` | Approved runs that ended: `completed` with a verdict, `failed` without one, `refused`, or `missed` their [scheduled](runner.md#schedules) time |
| `tremor_verdicts_total` | counter | `experiment`, `verdict` | Completed runs: `held`, `refuted`, `inconclusive` |
| `tremor_aborts_total` | counter | `experiment`, `cause` | Runs stopped early by a `probe`, the `kill-switch`, `interrupted` by SIGTERM, or `cancelled` because whoever [asked for the run](run-requests.md) cancelled or went silent |
| `tremor_restore_duration_seconds` | histogram | `fault` | How long successful restores took |
| `tremor_restore_failures_total` | counter | `experiment` | Runs whose blast radius did not return to its baseline |
| `tremor_runs_in_progress` | gauge | | Run Jobs started and not finished |
| `tremor_open_faults` | gauge | | Faults in the [ledger](../README.md#fault-ledger-and-recovery) that are not undone yet |
| `tremor_orphaned_faults` | gauge | | Open faults whose run is gone or gave up restoring them |
| `tremor_ledger_readable` | gauge | | 1 if the last read of the ledger worked |
| `tremor_runner_leader` | gauge | | 1 on the replica that starts Jobs |

Scrape every replica. Each counts the runs it saw finish as leader, so `sum` over replicas. Only the leader reports the other gauges, and it leaves out the two fault gauges when it cannot read the ledger, rather than reporting zero. Counters restart at zero with the pod. A run that finishes at the moment the runner is killed can be missed.

`experiment` is empty for a refused approval that names no valid Experiment.

These are the alerts worth having:

```yaml
groups:
  - name: tremor
    rules:
      - alert: TremorOrphanedFault
        expr: max(tremor_orphaned_faults) > 0
        for: 10m               # tremor recover runs every 5 minutes by default
        annotations:
          summary: A fault is still in place and nothing is undoing it. Run tremor recover.
      - alert: TremorCannotSeeFaults
        expr: max(tremor_ledger_readable) < 1 or absent(tremor_ledger_readable)
        for: 5m
        annotations:
          summary: No runner is leading, or it cannot read the fault ledger.
      - alert: TremorRestoreFailed
        expr: sum by (experiment) (increase(tremor_restore_failures_total[15m])) > 0
        annotations:
          summary: "{{ $labels.experiment }} did not return to its baseline."
```

### Letting Prometheus in

The endpoint has no authentication, and shows experiment names and results to whoever can reach it. The chart's NetworkPolicy lets nobody in until you name them:

```yaml
# config/helm-values.yaml
metrics:
  scrapeFrom:
    - namespaceSelector:
        matchLabels:
          kubernetes.io/metadata.name: monitoring
  podMonitor:
    enabled: true              # with the Prometheus Operator
    labels: {release: prometheus}
```

Without the operator, scrape the pods labelled `app.kubernetes.io/component: runner` on the port named `metrics`.

## Kubernetes Events

Each pod, workload or node a run targets gets an Event when its fault is injected and another when the restore ends, so whoever is looking at it finds the run to ask about:

```console
$ kubectl -n shop get events --field-selector source=tremor
LAST SEEN   TYPE     REASON          OBJECT         MESSAGE
40s         Normal   ChaosInjected   pod/web-7d9f   Tremor run 3f2a9c1e5b7d of experiment web-survives-pod-loss injected pod-delete (engine kubernetes)
12s         Normal   ChaosRestored   pod/web-7d9f   Tremor run 3f2a9c1e5b7d of experiment web-survives-pod-loss ended: the blast radius was restored after 9.1s
```

A restore that did not finish is a `Warning` with reason `ChaosNotRestored`. Events on nodes are in the `default` namespace, the only one the API server accepts them in. Kubernetes deletes Events after an hour by default. If an injection fails part-way there is no Event, as the engine does not say which targets it reached; the report and the ledger do.

`tremor run` writes them too. It needs `create` on `events` in the target's namespace, and carries on without it. The chart grants that with each fault you enable, unless `events` is false.

## OpenTelemetry

With `otlp` set, each run is one trace: a `tremor.run` span with a child for each phase it reached, `tremor.steady-state`, `tremor.inject`, `tremor.hold`, `tremor.halt` (only if stopped early), `tremor.restore` and `tremor.verify`. The phase that went wrong has error status. So does the whole run if its verdict is `refuted` or it failed. Attributes include `tremor.experiment`, `tremor.run.id`, `tremor.fault.type` and `tremor.verdict`.

Log records mark each phase as it starts, what was injected, every failed probe and the outcome, under the span they belong to. They are sent as they happen, so a run that is killed has said how far it got. Its spans are sent at the end and are lost.

`endpoint` is the base URL of an OTLP/HTTP receiver that accepts JSON, which the OpenTelemetry Collector does on port 4318. gRPC is not supported. If it needs an API key, set `OTEL_EXPORTER_OTLP_HEADERS` (`api-key=...`) in the credentials Secret. Tremor then insists on `https`, and refuses the run before its fault if the endpoint is not.

Run Jobs need a rule in the chart's `networkPolicy.job.extraEgress` to reach the collector.

The runner's own log and `tremor observe` are not exported.
