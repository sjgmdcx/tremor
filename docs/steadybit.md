# Steadybit

[Steadybit](https://steadybit.com) can run Tremor experiments as steps of its own experiments. A small extension, `tremor steadybit`, shows Steadybit's agent the experiments that people have approved for [runs on demand](run-requests.md). A step starts one, follows it and fails if the hypothesis was refuted. Stopping the step stops the run and restores the target.

The extension asks and Tremor decides. It cannot approve a run, change an experiment or exceed what the approvers signed. It works with the Python and the [Go](go-runner.md) runner.

**This has not been run against Steadybit itself**, as that needs an account. See [What was tested](#what-was-tested). The Steadybit side below follows its public documentation as of December 2026. Tremor integrates with Steadybit and is not affiliated with it.

## What Steadybit sees

- **Targets.** Each Experiment that is approved for runs on demand is a target of the type "Tremor experiment". It has the attributes `tremor.experiment`, `tremor.namespace`, `tremor.fault`, `k8s.cluster-name` and `k8s.namespace`, which is the namespace the fault applies to. Steadybit environments can use them to decide who may run what. An experiment appears within a minute of its approval and goes when the approval is used up, out of date or stale.
- **One action**, "Run Tremor experiment". It takes exactly one target and one setting, **Longest run**. The run is cancelled if it takes longer. It has to cover the experiment's duration, its restore timeout and a minute to start, and the step says how much that is if you set too little.

## How a step ends

| What happened | The step |
| --- | --- |
| The hypothesis held | Succeeds |
| The hypothesis was refuted | Fails (`failed`) |
| The runner refused, for example because the approved runs are used up | Ends with a technical error (`errored`) and the runner's reason |
| The run was aborted or inconclusive, or gave no result | `errored` |
| It took longer than the longest run | The run is cancelled, `errored` |
| No runner answered within three minutes | The request is cancelled, `errored` |
| The cluster could not be reached for a minute | `errored`. The run stops and restores by itself |
| Someone stopped the experiment in Steadybit | The run is cancelled and restores |
| The target was not restored | The error says so. Check the target |

Only a hypothesis that held ends a step well. If Steadybit's agent or the extension dies, the heartbeats stop. The run notices within about a minute, stops and restores without either of them.

After a stop, the extension waits up to 8 seconds for the restore. If that takes longer it answers with an HTTP error, on which the agent is meant to ask again. Steadybit may then report a stop problem although the restore is under way. The run request and the report have the final word.

## What leaves the cluster

The agent passes these on to Steadybit's platform: the names, namespaces and fault types of approved experiments, the cluster's name, how each run ended, its run ID, and the reason when the runner refuses one or the Kubernetes API returns an error. Hypotheses, probe URLs, what the probes measured and approvers' names are not part of what the extension reports about a run. A refusal can quote names from your approval.

## Set up Tremor

You need the [Helm chart](../deploy/helm/tremor/README.md) and Steadybit's agent in the same cluster. The examples assume a release called `tremor` in `tremor-system`, and the agent in `steadybit-agent`.

Whoever can reach the extension can use up approved runs. So it serves nothing over the network without mutual TLS: the agent has to show a client certificate from an authority that you choose.

1. Make the extension's certificate, as a Secret of type `kubernetes.io/tls`. With [cert-manager](https://cert-manager.io) and an issuer of your own:

   ```yaml
   apiVersion: cert-manager.io/v1
   kind: Certificate
   metadata:
     name: tremor-steadybit
     namespace: tremor-system
   spec:
     secretName: tremor-steadybit-tls
     dnsNames: [tremor-steadybit.tremor-system.svc.cluster.local]
     issuerRef: {kind: ClusterIssuer, name: internal-ca}
   ```

   A renewed certificate is picked up without a restart.

2. Make an authority for the agent alone, and the agent's client certificate. Everyone with a certificate from this authority gets in, so do not reuse one that signs for others:

   ```yaml
   apiVersion: cert-manager.io/v1
   kind: Issuer
   metadata: {name: self-signed, namespace: steadybit-agent}
   spec: {selfSigned: {}}
   ---
   apiVersion: cert-manager.io/v1
   kind: Certificate
   metadata: {name: tremor-client-ca, namespace: steadybit-agent}
   spec:
     isCA: true
     commonName: tremor-client-ca
     secretName: tremor-client-ca
     duration: 87600h
     issuerRef: {kind: Issuer, name: self-signed}
   ---
   apiVersion: cert-manager.io/v1
   kind: Issuer
   metadata: {name: tremor-client-ca, namespace: steadybit-agent}
   spec: {ca: {secretName: tremor-client-ca}}
   ---
   apiVersion: cert-manager.io/v1
   kind: Certificate
   metadata: {name: tremor-client, namespace: steadybit-agent}
   spec:
     commonName: steadybit-agent
     secretName: tremor-client
     usages: [client auth]
     issuerRef: {kind: Issuer, name: tremor-client-ca}
   ```

3. Copy the authority's certificate, not its key, to the runner's namespace:

   ```sh
   kubectl -n steadybit-agent get secret tremor-client-ca -o jsonpath='{.data.tls\.crt}' \
     | base64 -d \
     | kubectl -n tremor-system create secret generic tremor-steadybit-clients --from-file=ca.crt=/dev/stdin
   ```

   The extension reads it when it starts. Restart the pod after you replace it.

4. Switch the extension on in `config/helm-values.yaml`:

   ```yaml
   steadybit:
     enabled: true
     clusterName: prod-eu          # the same as global.clusterName of the agent's chart
     tls:
       existingSecret: tremor-steadybit-tls
       clientCASecret: tremor-steadybit-clients
     allowFrom:
       - namespaceSelector:
           matchLabels:
             kubernetes.io/metadata.name: steadybit-agent
   ```

5. [Approve an experiment for runs on demand](run-requests.md#approve-runs-on-demand). Nothing shows up in Steadybit until you do.

## Set up Steadybit's agent

The extension's Service carries the annotation that the agent's auto-registration looks for. By default it looks only in the agent's own namespace, so widen that. The agent also needs its client certificate, and the authority behind the extension's certificate, here the file `internal-ca.crt`:

```sh
kubectl -n steadybit-agent create configmap tremor-extension-ca --from-file=ca.crt=internal-ca.crt
```

```yaml
# values for Steadybit's steadybit-agent chart
agent:
  extensions:
    autoregistration:
      namespace: "*"
    tls:
      clientCertificate:
        fromSecret: tremor-client
  extraCertificates:
    fromVolume: extra-certs
  extraVolumes:
    - name: extra-certs
      configMap:
        name: tremor-extension-ca
```

Steadybit describes these settings under [Using Mutual TLS for Extensions](https://docs.steadybit.com/install-and-configure/install-agent/using-mutual-tls-for-extensions). Two things to know:

- The page does not say which keys the Secret of the client certificate needs. The example assumes `tls.crt` and `tls.key`, as in any `kubernetes.io/tls` Secret. Check that first if the agent cannot connect.
- With `namespace: "*"` the agent registers annotated extensions in every namespace. Anyone who may create a Service in the cluster can then offer it one. `autoregistration.matchLabels` narrows that.

## Try it without Steadybit

On your own machine, with a kubeconfig that may read Experiments and ask for runs:

```sh
tremor steadybit --cluster-name dev --namespace tremor-system
curl -s http://127.0.0.1:8085/discoveries/experiments/targets
```

On a loopback address it serves plain HTTP. Any other `--host` needs `--tls-cert`, `--tls-key` and `--client-ca`.

`make actionkit-check` runs it against a client made of Steadybit's published [test kits](https://github.com/steadybit/action-kit), with a fake cluster behind it. It needs Go.

## What was tested

| | How |
| --- | --- |
| Every answer matches the vendor's OpenAPI schemas, and its test kit can discover, start, follow and stop a run | `make actionkit-check`, in CI |
| A step runs what was approved, a cancelled step restores the target, and the account can do nothing else | On kind in CI, over mutual TLS, with both runners. Steadybit's test kit stands in for the agent |
| The agent's auto-registration finds the extension | By hand: Steadybit's published `extension-auto-registration-kubernetes`, against a real API server with this chart's Service |
| Steadybit's agent and platform | **Not tested.** This includes how results look in its interface, how long the agent waits for an answer and how often it repeats a stop |

## Limits

- Every tool that may ask for runs can cancel the requests of the others. Kubernetes permissions cannot tell them apart.
- One extension serves one runner namespace.
- An approval has a number of runs and an end date. A Steadybit experiment on a schedule uses them up, and then its steps end as `errored`.
- `duration` in Steadybit is a limit. The experiment file decides how long the fault lasts.
