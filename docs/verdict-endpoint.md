# Verdict endpoint

Other chaos tools can poll the [in-cluster runner](runner.md) to learn how a Tremor run is going, and stop their own fault when Tremor refutes the hypothesis. It is off by default.

`GET /verdict/<experiment>` answers for the latest run of that Experiment:

| Status | `verdict` | Meaning |
| --- | --- | --- |
| 200 | `running` | A run is in progress, its Job is watching the probes and nothing has refuted it |
| 200 | `held` | The latest run held, and finished less than an hour ago |
| 503 | `starting` | A run was started, but its Job is not watching yet. For a [watch-only run](runner.md#watch-only-runs), also until its first checks have passed |
| 503 | `refuted` | A probe failed more than it may, an abort condition tripped or the target was not restored |
| 503 | `inconclusive` | The run proved nothing, for example because the kill switch stopped it |
| 503 | `refused`, `failed` | The run was not allowed to start, was missed, or ended without a result |
| 503 | `none` | No run yet, or none that finished in the last hour |
| 503 | `unknown` | The Job has gone quiet for 30 seconds, or the Kubernetes API did not answer |
| 404, 400, 401 | | No such experiment or approval, an option that is not understood, or no valid token |

**Only 200 is a pass**, so a check that looks at nothing but the status code fails safe. A refutation shows as soon as the probe result is in, before the fault is undone.

```json
{"verdict": "running", "experiment": "checkout-survives-pod-loss", "approval": "run-7", "startedAt": "2026-12-23T14:00:05Z"}
```

The answer names the run and never what it saw. Probe URLs and error messages stay in the report.

Options go in the query. One that is misspelt gets a 400, not a pass:

- `approval=NAME` answers for the run of one `ExperimentApproval`, and never for an earlier run. Use it whenever you know the name. For an approval with a [schedule](runner.md#schedules) or for [runs on demand](run-requests.md), it is the latest run on it. A tool that asked for a run should read its own request's status instead.
- `require=held` turns `running` into a 503, for a check made once at the end.
- `require=running` turns `held` into a 503, for a tool that injects its own fault and must stop when nobody is watching any more.
- `require=steady` asks about this moment and not about the run: 200 while a Job is watching and every probe passed its latest check, even if an earlier failure has refuted the run. It is for tools that inject one fault after another during a single watch, such as [Krkn-AI](krkn-ai.md). The body then also has `steady`. Do not use it to decide whether a hypothesis held.
- `maxAge=SECONDS` changes how long a finished run counts, from the default 3600.

## Switch it on

1. Make a token and store it in the runner's namespace:

   ```sh
   kubectl -n tremor-system create secret generic tremor-verdict \
     --from-literal=TREMOR_VERDICT_TOKEN="$(openssl rand -hex 32)"
   ```

2. Add the endpoint to the tool config, `config/tremor.yaml`:

   ```yaml
   verdictEndpoint:
     port: 9465
   ```

3. Name the Secret, and who may reach the port, in `config/helm-values.yaml`:

   ```yaml
   verdictEndpoint:
     credentials:
       existingSecret: tremor-verdict
     allowFrom:
       - namespaceSelector:
           matchLabels:
             kubernetes.io/metadata.name: chaos-mesh
   ```

The chart then adds a Service. For a release called `tremor` in `tremor-system` the address is `http://tremor-verdict.tremor-system.svc/verdict/<experiment>`. Try it with:

```sh
curl -i -H "Authorization: Bearer $TOKEN" \
  http://tremor-verdict.tremor-system.svc/verdict/checkout-survives-pod-loss
```

### The token

- There is no unauthenticated mode. The runner does not start if the endpoint is on and the token is missing or shorter than 32 characters.
- A token can read the verdict of every Experiment in the runner's namespace. It can do nothing else: it cannot start, stop or approve a run.
- `TREMOR_VERDICT_TOKEN` may hold several tokens separated by white space, so each tool can have its own. To replace one, add the new token, restart the runner, move the callers over, then remove the old one and restart again. `kubectl -n tremor-system rollout restart deploy/tremor-runner` does so without downtime.

### Callers outside the cluster

The endpoint is plain HTTP. Do not send the token across a network you do not trust. For a caller outside the cluster, put an ingress or gateway that terminates TLS in front of the Service, name it in `allowFrom`, and route only `/verdict/`.

## Polling from each platform

These follow each vendor's documentation as of December 2026. **None has been run against the platform itself.** The endpoint is polled in CI on kind from another namespace.

Unless Tremor should inject a fault too, poll an Experiment that [only watches](runner.md#watch-only-runs) and add `?require=running` to the URLs below. Start the other tool's fault once the endpoint says `running`. Before that a check gets a 503.

### Chaos Mesh

A [StatusCheck](https://chaos-mesh.org/docs/status-check-in-workflow/) node in a Workflow, which stops the Workflow when the check fails:

```yaml
- name: tremor-verdict
  templateType: StatusCheck
  deadline: 5m
  abortWithStatusCheck: true
  statusCheck:
    mode: Continuous
    type: HTTP
    intervalSeconds: 5
    timeoutSeconds: 3
    failureThreshold: 1
    http:
      url: http://tremor-verdict.tremor-system.svc/verdict/checkout-survives-pod-loss
      method: GET
      headers:
        Authorization: ["Bearer YOUR_TOKEN"]
      criteria:
        statusCode: "200"
```

The token sits in the Workflow as plain text, so give Chaos Mesh one of its own and limit who can read Workflows. The poll comes from the Chaos Mesh controller manager.

### Gremlin

A custom Health Check. See [Gremlin Health Checks](gremlin.md) for the whole set-up.

### Krkn-AI

A health check with `require=steady`, which Krkn-AI turns into part of each scenario's fitness score. See [Krkn-AI](krkn-ai.md) for the whole set-up, and for what was tested with Krkn-AI itself.

### Steadybit

To start experiments from Steadybit, use the [extension](steadybit.md). To poll a run that something else started, use the [HTTP check](https://hub.steadybit.com/action/com.steadybit.extension_http.check.periodically) with the URL, an `Authorization` header, status codes `200` and a required success rate of 100. The rate is evaluated at the end of the check's duration, so keep that short or repeat the step if a refutation should stop the experiment early.

### Harness

An [HTTP probe](https://developer.harness.io/resilience-testing/chaos-testing/probes/http-probe) with authorisation type Bearer, comparing the response code with `== 200`.

### LitmusChaos

The documented [`httpProbe`](https://docs.litmuschaos.io/docs/concepts/probes) has no field for a header, so it cannot send the token. Use a `cmdProbe` whose image has `curl`, and compare the status code it prints:

```sh
curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $TOKEN" \
  http://tremor-verdict.tremor-system.svc/verdict/checkout-survives-pod-loss
```

## How it works

The run Job writes its verdict to the ConfigMap `tremor-verdict-<experiment>` when it changes and every 5 seconds. Any runner replica reads that and the Experiment's status, so the endpoint does not depend on which one leads. Once the runner has recorded the outcome, the recorded one counts. Neither account needs a new permission. The ConfigMap is deleted with its Experiment.

A Job that cannot write it carries on with its run, and the endpoint answers 503.

## Limits

- It serves runs started by the in-cluster runner. [`tremor observe`](../README.md#observe-mode) has its own endpoint, without a token, for tools on the same host.
- Whoever can write ConfigMaps in the runner's namespace can fake the verdict of a run in progress. They could already tamper with the fault ledger.
- The Job's and the runner's clocks must agree to within about 25 seconds, or a run in progress reads `unknown`.
- There is no limit on how often a caller may poll. Each poll costs the Kubernetes API one or two reads.
