# Resolve AI

[Resolve AI](https://resolve.ai) investigates incidents by querying the tools it is connected to. Given Tremor's stored reports, it can check whether a chaos experiment was running when an incident began, and whether an experiment has already shown the weakness behind it.

It reads them through Tremor's [MCP server](../README.md#mcp-over-streamable-http), which the Helm chart can run as a pod. Nothing is pushed: Resolve AI documents no way to send it events. It cannot start, stop or approve a run.

**This has not been run against Resolve AI.** The Resolve AI side below follows its public documentation as of December 2026. Tremor's side is tested in CI on kind, and by hand with the official MCP Python SDK. Tremor is not affiliated with Resolve AI.

## What it can read

| Tool | Answers |
| --- | --- |
| `list_runs` | What ran, where, when and how it went. `since` and `until` find the runs that overlap an incident. Also filters by `namespace`, `experiment` and `outcome` |
| `list_findings` | Weaknesses that past runs exposed, how often and when last, worked out from the stored reports |
| `get_report` | One run in full: the experiment, targets, each probe result and the restore |

All three are marked `readOnlyHint: true` and `destructiveHint: false`, which Resolve AI [uses](https://docs.resolve.ai/mcp-integrations) to classify a tool as read or write.

Answers leave out the kubeconfig context, the cluster UID, probe URLs and probe detail, error text and abort notes. Runs from different clusters carry a different `cluster` label, which is a hash. They do include experiment and workload names, namespaces, hypotheses and the name of the approver, and all of that goes to Resolve AI when it asks.

A run appears once its report is stored, after it finishes. For a fault in progress, Tremor writes [Kubernetes Events](telemetry.md) on its targets, and Resolve AI's Kubernetes integration [lists Events](https://docs.resolve.ai/resolve-satellite) among what it collects.

## Set up Tremor

You need reports in a volume or a bucket: see [Reports](runner.md#reports).

1. Make a token and store it in the runner's namespace:

   ```sh
   kubectl -n tremor-system create secret generic tremor-mcp \
     --from-literal=TREMOR_MCP_TOKEN="$(openssl rand -hex 32)"
   ```

   If reports are in a bucket and the pod has no workload identity, add `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` for an identity that may list the bucket and get objects.

2. Make a TLS certificate for the Service's name, as a Secret of type `kubernetes.io/tls`. With [cert-manager](https://cert-manager.io) and an issuer of your own:

   ```yaml
   apiVersion: cert-manager.io/v1
   kind: Certificate
   metadata:
     name: tremor-mcp
     namespace: tremor-system
   spec:
     secretName: tremor-mcp-tls
     dnsNames: [tremor-mcp.tremor-system.svc]
     issuerRef: {kind: ClusterIssuer, name: internal-ca}
   ```

   A renewed certificate is picked up within a few minutes, without a restart.

3. Switch the pod on in `config/helm-values.yaml`, and name who may reach it. This example assumes the Resolve Satellite runs in a namespace called `resolve`:

   ```yaml
   mcp:
     enabled: true
     credentials:
       existingSecret: tremor-mcp
     tls:
       existingSecret: tremor-mcp-tls
     allowFrom:
       - namespaceSelector:
           matchLabels:
             kubernetes.io/metadata.name: resolve
   ```

For a release called `tremor` in `tremor-system` the address is `https://tremor-mcp.tremor-system.svc/mcp`.

## Set up Resolve AI

Resolve AI reaches MCP servers inside your network through its [Satellite](https://docs.resolve.ai/resolve-satellite), a pod you install with its chart. Its provider-hosted route takes only servers on its own allowlist, so use the Satellite.

1. Put the same token in the Satellite's namespace, under the key `token`:

   ```sh
   kubectl -n tremor-system get secret tremor-mcp -o jsonpath='{.data.TREMOR_MCP_TOKEN}' \
     | base64 -d \
     | kubectl -n resolve create secret generic tremor-mcp --from-file=token=/dev/stdin
   ```

2. Add the integration to the Satellite's values file:

   ```yaml
   integrations:
     tremor:
       type: mcpIntegration
       create: true
       secretName: tremor-mcp
       connection:
         mcpServerUrl: https://tremor-mcp.tremor-system.svc/mcp
         authMethod: token
   ```

3. Run `helm upgrade` for the Satellite and restart its pod, which reads secrets only when it starts. Then check that the integration is healthy and that its three tools are classed as read, on Resolve AI's MCP page.

Two details are not spelled out in Resolve AI's documentation, so check them first if the integration is unhealthy:

- **A private certificate authority.** The Satellite page has `httpAgentCertificate` and `httpAgentCertificatePath`, beside `connection`, for integrations behind one, but shows them only for Splunk. If they have no effect for `mcpIntegration`, use a certificate from an authority the Satellite already trusts. That needs a DNS name you own that points at the Service. List it in `mcp.hosts` and use it in `mcpServerUrl`.
- **The token from an existing Secret.** The MCP page says the values of a Secret named in `secretName` are merged into `connection`, and its token example sets `token` inline instead.

## Try it without Resolve AI

```sh
kubectl -n tremor-system port-forward service/tremor-mcp 8443:443
```

```sh
curl --cacert ca.crt --connect-to ::localhost:8443 \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26"}}' \
  https://tremor-mcp.tremor-system.svc/mcp
```

A 200 that names `tremor` means that the certificate, the token and the host name are right. `ca.crt` is the authority that signed the certificate.

## Limits

- The token is shared, and reads every stored report. To replace it, change both Secrets and restart both pods.
- The newest 1,000 runs are searched. `olderNotSearched` counts the rest, and `unreadable` the reports that could not be read.
- If the store cannot be read, a tool returns an error, or its last good answer with `stale: true`. It never says that nothing ran.
- A `ReadWriteOnce` claim ties the pod to the node that run Jobs and the console use. Use a bucket or a `ReadWriteMany` claim if that matters.
- Any MCP client that takes a URL and a bearer token can use the pod in the same way. Only the Resolve AI section is specific to it.
