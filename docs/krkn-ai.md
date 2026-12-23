# Krkn-AI

[Krkn-AI](https://github.com/krkn-chaos/krkn-ai) runs one chaos scenario after another and breeds new ones from those that hurt most. Tremor adds two things to it:

- **A signal to search by.** Krkn-AI polls Tremor as a health check while each scenario runs. The share of failed polls is part of the scenario's fitness score, so the search moves towards faults that break your steady state.
- **Evidence.** Afterwards, `tremor krkn-ai` writes one Tremor report for each scenario, with a verdict of its own.

Tremor starts nothing in Krkn-AI, stops nothing there and does not change its config.

## What has been tested

Checked with Krkn-AI's source at commit [`a4f1017`](https://github.com/krkn-chaos/krkn-ai/tree/a4f1017300531a87bcfe5795ff86cf2d5c660d3d) of December 2026. That version of Krkn-AI was run by hand against `tremor observe`, with its own health checks, scoring and result files. A stand-in for `krknctl` caused the outages, and Krkn-AI's Prometheus queries were mocked.

**Not run for real:** krkn's own scenarios on a cluster, the krknhub and operator runners, composite scenarios, and Krkn-AI polling the in-cluster endpoint. CI polls that endpoint on kind with `wget`. Krkn-AI describes itself as under active development, so a later version may write its files differently.

## 1. Start one watch for the whole search

Krkn-AI has no hook before or after a scenario, so one watch covers them all. It can last an hour at most.

**In the cluster**, with the evidence and sign-off of any run: switch the [verdict endpoint](verdict-endpoint.md#switch-it-on) on, apply a [watch-only Experiment](runner.md#watch-only-runs) such as [examples/krkn-ai/watch-search.tremor.yaml](../examples/krkn-ai/watch-search.tremor.yaml), and approve it. Set up [`reports`](runner.md#reports) too, because step 4 needs the watch's `report.json`. If Krkn-AI runs outside the cluster, a port-forward is enough to reach the endpoint:

```sh
kubectl -n tremor-system port-forward svc/tremor-verdict 9465:80
```

**On the machine that runs Krkn-AI**, with nothing installed in the cluster:

```sh
tremor observe watch.yaml --verdict-port 9465
```

Here the URL in step 2 is `http://localhost:9465/verdict?require=steady` and needs no header.

## 2. Point Krkn-AI at it

Merge this into the config that `krkn_ai discover` wrote. The whole of it, with comments, is [examples/krkn-ai/krkn-ai.yaml](../examples/krkn-ai/krkn-ai.yaml).

```yaml
genetic:
  duration: 2400
fitness_function:
  include_health_check_failure: true
  include_health_check_response_time: false
health_checks:
  applications:
    - name: tremor
      url: http://localhost:9465/verdict/demo-survives-a-krkn-ai-search?require=steady
      headers:
        Authorization: Bearer $__TREMOR_TOKEN
```

- **Use `require=steady`.** It answers 200 while a Job is watching and every probe passed its latest check. The plain verdict does not suit a search: once one scenario has refuted it, it stays refuted, and every later scenario would score the same.
- **Turn the response time score off** if Tremor is the only health check. It would measure how fast Tremor answers.
- **Keep the search inside the hour.** Krkn-AI checks `duration` only between generations, so allow for a whole generation on top. A generation takes `population_size` times the length of a scenario, including `wait_duration`, which is 120 seconds unless you set it.
- **`wait_duration` is your recovery time.** It is part of the scenario. An app that is not back by the end of it refutes the scenario, and leaves the next one inconclusive.

## 3. Run Krkn-AI

Wait until the endpoint answers 200, then:

```sh
krkn_ai run -c krkn-ai.yaml -o results/ -p __TREMOR_TOKEN="$TOKEN"
```

Krkn-AI masks parameters whose name starts with two underscores in the files it writes. Other users of the machine can still see the command line, so give Krkn-AI [a token of its own](verdict-endpoint.md#the-token).

**A failed health check does not stop Krkn-AI.** It only scores. To stop a search, stop Krkn-AI.

**Tremor out of reach looks like an outage.** If the watch ends or the port-forward drops, every poll fails and the scenarios score as the most harmful. Step 4 marks them inconclusive, so read its output before you trust a ranking.

## 4. Record each scenario

When the watch is over, give Tremor the directory Krkn-AI wrote for the run and the watch's report:

```sh
tremor krkn-ai results/<run uuid> --watch path/to/report.json
```

```text
scenario baseline (dummy-scenario): held
scenario 0 (container-scenarios): refuted
scenario 1 (pod-scenarios): held
scenario 4: reused the result of 0, so nothing ran
```

Each record is an ordinary `report.json` and `report.md` in `tremor-reports/<experiment>/`, so `tremor findings` and the [console](console.md) read it as they read an observe run. It has the checks of its own scenario only, and a `scenario` field with Krkn-AI's run, generation, scenario number, type and parameters. Running the command again replaces the same records. They are not sent to sinks.

| Verdict | When |
| --- | --- |
| `held` | Every probe passed before the scenario, stayed within `toleratedFailures` and the abort conditions during it, and passed the last check in it |
| `refuted` | A probe did not |
| `inconclusive` | The app was already unsteady when the scenario began, no watch covered all of it, a probe was checked fewer than twice during it, or Krkn-AI cancelled it or could not run it as configured |

The watch's own report counts the failures of every scenario together, so expect it to be refuted. That is what a successful search looks like.

For a search longer than an hour, run watches one after another and repeat `--watch`. A scenario that falls between two is inconclusive.

## Limits

- Tremor cannot tell whether krkn injected anything. `held` means the steady state held.
- Krkn-AI writes a scenario's times without a time zone. Tremor works it out from `results.json`. If the run was killed before that file was finished, give the zone with `--utc-offset`.
- The clocks of Krkn-AI and of whatever watches must agree. Being a second or two out moves a check from one scenario to the next.
- `--watch` takes a file, so copy the report out of the volume or bucket first.
- Tremor cannot limit what Krkn-AI hits. Set that in its `cluster_components` and `scenario` sections.
