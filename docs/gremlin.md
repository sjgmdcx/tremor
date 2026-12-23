# Gremlin Health Checks

Gremlin runs its own experiment. Tremor watches your steady state from inside the cluster, and a Gremlin [Health Check](https://gremlin.com/docs/platform-health-checks) polls Tremor's verdict. When Tremor refutes the hypothesis, the Health Check fails and Gremlin halts its experiment.

Tremor starts nothing in Gremlin, stops nothing there and holds no Gremlin credential. Gremlin holds only a token that reads verdicts.

This follows Gremlin's documentation as of December 2026. **It has not been run against Gremlin.** CI checks Tremor's side on kind, with `kubectl` causing the outage and polling the endpoint. Tremor is an independent project, not affiliated with or endorsed by Gremlin. Check that your agreement with Gremlin allows the way you plan to use it.

## 1. Switch the verdict endpoint on

Follow [Switch it on](verdict-endpoint.md#switch-it-on) and give Gremlin [a token of its own](verdict-endpoint.md#the-token).

Gremlin polls from outside the cluster, so it needs one of two ways in:

- **Its [private network agent](https://gremlin.com/docs/platform-integration-agent)**, installed in the cluster. Nothing is exposed, and the poll stays inside the cluster. Let its namespace reach the endpoint in `config/helm-values.yaml`:

  ```yaml
  verdictEndpoint:
    credentials:
      existingSecret: tremor-verdict
    allowFrom:
      - namespaceSelector:
          matchLabels:
            kubernetes.io/metadata.name: gremlin
  ```

  By default that agent may call any address it can reach. Limit it to the verdict in its own config file:

  ```yaml
  integration_agent_allow_list:
    - ^http://tremor-verdict\.tremor-system\.svc/verdict/
  ```

- **An ingress or gateway that terminates TLS.** See [Callers outside the cluster](verdict-endpoint.md#callers-outside-the-cluster).

## 2. Describe the watch

An Experiment whose fault is `external` only watches:

```yaml
spec:
  hypothesis: The demo app keeps answering while its cache is unreachable.
  steadyState:
    allowedHosts: [demo.tremor-demo.svc.cluster.local]
    intervalSeconds: 5
    probes:
      - name: demo-responds
        type: http
        url: http://demo.tremor-demo.svc.cluster.local/
        toleratedFailures: 2
  fault:
    type: external
    tool: Gremlin
    description: Blackhole attack from the demo pods to the cache on port 6379 for 5 minutes
  blastRadius:
    namespace: tremor-demo
    labelSelector: app=demo
  abortConditions:
    - probe: demo-responds
      consecutiveFailures: 2
  duration: 10m
```

The whole file is [examples/gremlin/watch-cache-outage.tremor.yaml](../examples/gremlin/watch-cache-outage.tremor.yaml). Make `duration` longer than Gremlin's experiment, with a few minutes to spare for starting it. One hour is the most. [Watch-only runs](runner.md#watch-only-runs) has the rules.

## 3. Add the Health Check

In Gremlin, add a [custom Health Check](https://gremlin.com/docs/platform-health-checks-custom):

| Setting | Value |
| --- | --- |
| URL | `http://tremor-verdict.tremor-system.svc/verdict/demo-survives-a-cache-outage?require=running` |
| Header | `Authorization: Bearer YOUR_TOKEN` |
| Behind a firewall or on-premises | Yes, if you use the private network agent |
| Healthy status code | `200` |
| Request timeout | 5000 ms. The default of 1000 ms can halt a healthy experiment when the Kubernetes API is slow |
| Polling interval | 15 seconds, the shortest |

**Keep `require=running`.** It passes only while Tremor is watching. Without it, a watch that ended well goes on passing for an hour, and Gremlin would carry on with nobody watching.

Attach the Health Check to the Gremlin service, scenario or test.

## 4. Run it

1. Approve the watch, as for [any run](approvals.md#approve-with-an-ssh-key). The runner starts it within seconds.
2. Wait until the endpoint answers 200. That means the first checks passed and the watch is on. Before then the Health Check fails.
3. Start the experiment in Gremlin.

To repeat it, give the Experiment a [schedule](runner.md#schedules) a few minutes ahead of Gremlin's own. One approval covers every run on it.

## What stops Gremlin

| What happens | The Health Check gets |
| --- | --- |
| A probe fails more than it may, or an abort condition trips | 503 `refuted`, for the rest of the watch and after it |
| Someone turns on Tremor's [kill switch](../README.md#kill-switch) | 503 `inconclusive` |
| The watch ends before Gremlin's experiment does | 503 `held` |
| The Job watching dies | 503 `unknown` within 30 seconds, or `failed` |
| A [freeze or a closed change window](../README.md#change-windows) refused the watch | 503 `refused` |

It is not instant. Expect up to one probe interval for Tremor to see a failure, up to one polling interval for Gremlin to ask, and then the time Gremlin takes to halt. With the settings above that is around 20 seconds plus Gremlin's own time, and longer if you tolerate failures.

## Limits

- Tremor cannot tell whether Gremlin injected anything. `held` means the steady state held during the watch. Compare the times in Tremor's report with Gremlin's before you call it evidence.
- Tremor cannot limit what Gremlin hits. Set the blast radius in Gremlin.
- Gremlin acts on the Health Check, not Tremor. If the Health Check is not attached, a refutation stops nothing.
- Poll an Experiment with an `external` fault. With any other, Tremor injects a fault of its own beside Gremlin's.
