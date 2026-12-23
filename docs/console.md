# The console

`tremor console` serves a web page of the runs in a report store: each run with its probe chart, events, blast radius and approval, the findings across them, and a PDF report of any run. On its own it only reads, and has no access to a cluster. With [sign-in](#sign-in) it can be published, and approvers can [approve experiments](#approving) in it. It cannot start or stop a run.

## On your machine

```sh
make console                          # once: builds the pages, needs Node 22
uv run tremor console                 # reads tremor-reports/, as tremor run writes it
uv run tremor console --report-dir DIR
uv run tremor console --bucket        # reads reports.bucket from the tool config
```

Then open http://localhost:8765. `--port` changes the port.

## In the cluster

The chart runs it as an optional pod, from the runner's image. It needs a [report store](runner.md#reports) in the tool config.

```yaml
# config/helm-values.yaml
console:
  enabled: true
```

```sh
kubectl -n tremor-system port-forward deploy/tremor-console 8765
```

Without sign-in it listens on the pod's own localhost and has no Service. Kubernetes decides who may port-forward: whoever has `pods/portforward` in the namespace can read every report in the store. Do not put a proxy in front of it. To publish it, set up [sign-in](#sign-in).

The pod runs as its own service account with no Role and no token, unless it takes approvals. It passes Pod Security `restricted`, mounts the volume read-only, and its NetworkPolicy allows no ingress and no route to the Kubernetes API.

### From a volume

Create the claim before you enable the console, or its pod stays `Pending` and `helm --wait` fails. The console holds the volume for as long as it runs. With a `ReadWriteOnce` claim that ties every run Job to the console's node, and a Job scheduled elsewhere waits until its deadline. Use `ReadWriteMany`, or a bucket, on a cluster with more than one node.

### From a bucket

The console needs its own identity, which reads and does not write: `s3:ListBucket` on the bucket, limited to the prefix, and `s3:GetObject` on `<bucket>/<prefix>/*`. Give it one of:

1. A Secret with `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`, named in `console.credentials.existingSecret`.
2. A role for its service account on EKS, in `serviceAccounts.console.annotations`.
3. EKS Pod Identity for the `tremor-console` service account, with a rule for `169.254.170.23` port 80 in `networkPolicy.console.extraEgress`.

If the tool config has a volume and a bucket, the console reads the volume. Set `console.readFrom: bucket` to change that.

## Sign-in

The console signs people in with your OpenID Connect provider, such as Entra ID, Okta, Google, Keycloak or Dex. It is tested against a stand-in provider, not yet against any of these.

1. Register a web application with the provider. Its redirect address is `https://tremor.acme.example/auth/callback`.
2. Describe it in the tool config:

   ```yaml
   console:
     signIn:
       issuer: https://login.acme.example
       clientId: tremor-console
       url: https://tremor.acme.example
       viewers: ["@acme.example"]      # who may read, besides the approvers
   ```

3. Put the client secret in a Secret, and name the Secret and your proxy in the chart's values:

   ```sh
   kubectl -n tremor-system create secret generic tremor-console \
     --from-file=TREMOR_CONSOLE_CLIENT_SECRET=client-secret.txt
   ```

   ```yaml
   console:
     enabled: true
     credentials:
       existingSecret: tremor-console
     allowFrom:
       - namespaceSelector:
           matchLabels:
             kubernetes.io/metadata.name: ingress-nginx
   ```

4. Route `url` to the `tremor-console` Service, port 80, from an Ingress or HTTPRoute that terminates TLS and keeps the `Host` header. The chart does not create the route.

Only approvers with `signIn` and `viewers` get in. Everyone else is refused after signing in. A person is identified by the token's `email` claim, which the provider must mark as verified. Set `claim` to use another, such as `preferred_username`, but only one that people cannot change for themselves.

A session lasts eight hours and lives in the pod's memory, so a restart signs everyone out. Removing someone from the tool config restarts the pod, which ends their session. Disabling them at the provider stops the next sign-in, not a session already open.

To try it without publishing, set `url: http://localhost:8765`, register that address with the provider and use `kubectl port-forward`.

## Approving

With sign-in set up, approvers can approve the Experiments in the console's namespace. The Approvals page shows each one with its full spec, who has signed so far and what it waits for.

1. Make a key for the console, its own and with no passphrase, and add it to the console's Secret:

   ```sh
   ssh-keygen -t ed25519 -N "" -C tremor-console -f console-key
   kubectl -n tremor-system create secret generic tremor-console \
     --from-file=TREMOR_CONSOLE_CLIENT_SECRET=client-secret.txt \
     --from-file=TREMOR_CONSOLE_SIGNING_KEY=console-key \
     --dry-run=client -o yaml | kubectl apply -f -
   ```

2. Put `console-key.pub` in `approvals.consoleKey` in the tool config, and give each approver `signIn`. Then delete the local copy of the private key.
3. Set `console.approvals.enabled: true` in the chart's values. The console's account may then read Experiments and create approvals in the release namespace, and nothing else.

Pressing Approve signs the version on your screen. If the Experiment has changed since, nothing is approved and you are asked to read it again. The runner starts the run as it does for any other approval. See [Approvals](approvals.md) for what is checked, and its limits: whoever can read the signing key can approve as anyone who has `signIn`.

## What it shows

- The newest 1,000 runs in the store. It says how many older ones it left out.
- A report it cannot read, such as one from a newer Tremor, is listed with the reason, not hidden.
- If the store stops answering, it keeps showing what it last read, with a warning.
- The record holds when the fault started. When it ended and when the blast radius was back are worked out from the checks, so those edges on the chart are right to about one probe interval.

## The PDF report

Page one is the finding: verdict, chart, events, blast radius and who approved it. The rest is the evidence: probes, failed checks, targets, and the experiment as it ran. It ends with the SHA-256 of the `report.json` it was drawn from. That shows the record is unchanged. It is not a signature.

The PDF uses the standard Helvetica and Courier fonts, which cover Western European text only. Any other character prints as `?`. It is not tagged for screen readers, so use the page or the Markdown download there.

Reports are not redacted. A PDF can hold probe URLs, error text and the context name, so check it before you send it to anyone.

## Working on the pages

The pages are React and Material UI, in `console/app`. `npm run dev` there serves them with reload, and passes API calls to a `tremor console` on port 8765. `make console-check` runs the type check and tests. `make console` builds them into `src/tremor/console/static`, which is not in git. The image workflow builds them for the image.
