# The console

`tremor console` serves a web page of the runs in a report store: each run with its probe chart, events, blast radius and approval, the findings across them, and a PDF report of any run. It only reads. It cannot start, stop or approve a run, and it has no access to a cluster.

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

**It has no sign-in yet**, so it listens on the pod's own localhost and has no Service. Kubernetes decides who may port-forward: whoever has `pods/portforward` in the namespace can read every report in the store. Do not put a proxy in front of it to publish it.

The pod runs as its own service account with no Role and no token. It passes Pod Security `restricted`, mounts the volume read-only, and its NetworkPolicy allows no ingress and no route to the Kubernetes API.

### From a volume

Create the claim before you enable the console, or its pod stays `Pending` and `helm --wait` fails. The console holds the volume for as long as it runs. With a `ReadWriteOnce` claim that ties every run Job to the console's node, and a Job scheduled elsewhere waits until its deadline. Use `ReadWriteMany`, or a bucket, on a cluster with more than one node.

### From a bucket

The console needs its own identity, which reads and does not write: `s3:ListBucket` on the bucket, limited to the prefix, and `s3:GetObject` on `<bucket>/<prefix>/*`. Give it one of:

1. A Secret with `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`, named in `console.credentials.existingSecret`.
2. A role for its service account on EKS, in `serviceAccounts.console.annotations`.
3. EKS Pod Identity for the `tremor-console` service account, with a rule for `169.254.170.23` port 80 in `networkPolicy.console.extraEgress`.

If the tool config has a volume and a bucket, the console reads the volume. Set `console.readFrom: bucket` to change that.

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
