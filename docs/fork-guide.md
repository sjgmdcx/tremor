# Running Tremor from a fork

Tremor is not installed from a package index. An organisation forks this repository, adds its own settings and experiments, and deploys Tremor from the fork. This guide explains where those settings live and how to keep taking upstream fixes without merge conflicts.

## The rule: upstream owns code, the fork owns settings

Every path is owned by one side. A fork that edits only its own paths can merge upstream at any time without conflicts.

| Path | Owner | What goes there |
| --- | --- | --- |
| `src/`, `tests/`, `schemas/`, `console/`, `examples/`, `docs/`, `image/`, `deploy/`, `runner-go/`, `Makefile`, `pyproject.toml`, `uv.lock`, `README.md`, `CONTRIBUTING.md`, `SECURITY.md`, `.github/ISSUE_TEMPLATE/`, `.github/workflows/ci.yml`, `.github/workflows/image.yml`, `.github/workflows/chart-kind.yml` | Upstream | Tremor itself. Do not edit in a fork. Send a pull request upstream instead |
| `config/tremor.example.yaml`, `config/helm-values.example.yaml` | Upstream | Templates. Read them, do not edit them |
| `config/tremor.yaml` | Fork | The organisation's tool config. Upstream never ships this file |
| `config/helm-values.yaml` | Fork | The organisation's Helm values: image, fault namespaces, network policy. Upstream never ships this file |
| `config/` (any other file) | Fork | Files the config points to, such as `config/jira-fields.json` |
| `experiments/` | Fork | The organisation's experiment files |
| `.github/workflows/fork-*.yml` | Fork | The fork's own CI. Prefix the name with `fork-` so it never collides with an upstream workflow |

The only upstream files a fork changes are the ones `tremor manifests` generates for its API group: `deploy/crds/`, the chart's `files/crds/` and the examples. The fork never edits them by hand; see [Choosing the API group](#choosing-the-api-group).

If any other change can only be made by editing an upstream path, that is a gap in Tremor. Raise it upstream rather than carrying a patch.

## Where settings come from

Tremor reads one YAML file, the tool config. Its path is `$TREMOR_CONFIG`, else `~/.config/tremor/config.yaml`. Every organisation setting lives there: allowed contexts, protected namespaces, fault limits, chaosd TLS paths, GitHub-hosted runs, sinks, trackers, approvers and their public keys, the console's sign-in, the fault ledger namespace, where run Jobs store their reports, telemetry and the verdict endpoint. `config/tremor.example.yaml` lists every key.

Credentials never go in the file. Each sink and tracker reads its credential from an environment variable, which a pod fills from a Secret. Unknown keys are refused, so a `token:` key is an error rather than a secret quietly committed to git.

| Setting | Config key | Credential variable |
| --- | --- | --- |
| Webhook sink | `sinks.webhook` | `TREMOR_SINK_SECRET` |
| incident.io | `sinks.incidentIo` | `TREMOR_INCIDENT_IO_TOKEN` |
| PagerDuty | `sinks.pagerduty` | `TREMOR_PAGERDUTY_ROUTING_KEY` |
| Komodor | `sinks.komodor` | `TREMOR_KOMODOR_API_KEY` |
| GitHub tracker | `trackers.github` | `GITHUB_TOKEN` |
| Jira tracker | `trackers.jira` | `JIRA_EMAIL`, `JIRA_API_TOKEN` |
| Reports bucket | `reports.bucket` | `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, or workload identity on EKS |
| OpenTelemetry collector | `telemetry.otlp` | `OTEL_EXPORTER_OTLP_HEADERS`, only if it needs a key |
| GitHub-hosted runs | `githubRuns` | `TREMOR_GITHUB_TOKEN` |
| Console sign-in | `console.signIn` | `TREMOR_CONSOLE_CLIENT_SECRET`, in the console's own Secret |
| Approving in the console | `approvals.consoleKey` | `TREMOR_CONSOLE_SIGNING_KEY`, in the console's own Secret |
| Verdict endpoint | `verdictEndpoint` | `TREMOR_VERDICT_TOKEN`, in a Secret only the runner gets |
| MCP pod | `mcp` in the Helm values | `TREMOR_MCP_TOKEN`, in the MCP pod's own Secret |

Flags on the command line still win over the file for that one command. `tremor run --no-config-sinks` skips the configured sinks for one run.

### Why one file

Three sources were weighed: a file, environment variables, and reading a ConfigMap through the Kubernetes API.

- **A file** works the same on a laptop and in a pod. In a pod, a ConfigMap is mounted as the file, so Flux or Argo CD deliver it like any other manifest. It can be reviewed in a pull request and checked offline with `tremor config check`.
- **Environment variables for every setting** suit flat values but not lists and nested sections such as `trackers.jira`, and they are hard to review as a whole. Tremor keeps them for credentials only, where keeping the value out of git is the point.
- **Reading a ConfigMap through the API** would give the runner a `get configmaps` permission it otherwise does not need, would not work on a laptop without a cluster, and could not be checked offline.

So: one file, mounted from a ConfigMap in a cluster, with credentials in environment variables from a Secret.

## Setting the owner

The owner is the GitHub user or organisation that publishes your copy of Tremor. Set it once and the owner-bound values follow it:

```yaml
# config/tremor.yaml
owner: acme
```

| Follows the owner | Value for `owner: acme` | Override on its own |
| --- | --- | --- |
| API group | `tremor.acme.github.io` | `apiGroup`, `$TREMOR_API_GROUP` |
| Runner image, published by the image workflow | `ghcr.io/acme/tremor-runner` | `image.repository` in the Helm values |
| [Go runner](go-runner.md) image, from the same workflow | `ghcr.io/acme/tremor-runner-go` | `runner.goImage.repository` in the Helm values |
| Tremor source in the run workflows | `git+https://github.com/acme/tremor@main` | the `TREMOR_SOURCE` repository variable |

The image workflow and the run workflow templates take the owner from GitHub (`github.repository_owner`), so they need no edit. The chart has no default image: set `image.repository` and `image.digest` in `config/helm-values.yaml` to what your image workflow published.

`$TREMOR_OWNER` overrides the file. Upstream's owner is written once, as `DEFAULT_OWNER` in `src/tremor/project.py`, and nowhere else: a test fails if it appears in any other file except the generated ones and Markdown links to upstream. The project name, `tremor`, stays fixed.

## Choosing the API group

Experiments and approvals are Kubernetes custom resources, and their API group must be a DNS name the owner controls. With only `owner` set, the group is `tremor.<owner>.github.io`, which suits a GitHub organisation. A fork that owns a domain can set the group directly, such as `tremor.acme.example`:

```yaml
# config/tremor.yaml
apiGroup: tremor.acme.example
```

`$TREMOR_API_GROUP` overrides the file, for a one-off or a test cluster. Nothing else names the group. The runner, run Jobs, `tremor validate`, `tremor convert`, `tremor approve --as-resource`, labels on Jobs and the CRDs all derive from the effective value. `tremor config check` prints it and where it came from.

The group must be lower case, contain a dot, and not end in `k8s.io` or `kubernetes.io`, which Kubernetes reserves.

Then regenerate the files that carry the group:

```sh
TREMOR_CONFIG=config/tremor.yaml uv run tremor manifests --experiments experiments
```

That rewrites `deploy/crds/`, the chart's `deploy/helm/tremor/files/crds/` and the examples for the fork's group, and moves the Tremor resources in `experiments/` to it, keeping comments. The chart reads the group from its `files/crds/`, so its templates and values never name it. Commit the result. Add the same command with `--check` to the fork's CI (below) so a stale copy fails the build.

These are the only upstream paths a fork changes, and only through the generator. When a merge from upstream conflicts in one of them, take either side and run `tremor manifests` again.

### Set it once, before installing

Kubernetes treats a different group as a different resource. Change the group after the CRDs are installed and the runner stops seeing the existing Experiments and approvals: they stay in the cluster under the old group, orphaned, and the runner stops at start-up if the new group's CRDs are missing. Annotations on run Jobs are prefixed with the group too, so a runner on the new group does not see an old Job as busy. The blast-radius Leases and the fault ledger do not depend on the group, so they still guard against overlapping runs and open faults.

### Changing the API group

If you must move an installed Tremor to a new group:

1. Stop new runs: let running Jobs finish, then scale the runner to zero. Run `tremor recover` and check the fault ledger is empty.
2. Set `apiGroup` (or `owner`) to the new value and run `tremor manifests --experiments experiments`. Commit the result.
3. Upgrade the Helm release. It installs the new CRDs beside the old ones and points the RBAC at the new group. Label your experiment namespaces again with the new `<group>/chaos=allowed`, as the key follows the group.
4. Apply the moved Experiments. Approvals are single use, so create new `ExperimentApproval`s for any run still wanted. The spec hash does not include the group, so a reviewer's approval of the same spec gives the same hash.
5. Start the runner. Its log names the group it uses.
6. When nothing references the old group, delete its CRDs. That deletes every old Experiment and approval with them, including their status history, so export any you want to keep first (`kubectl get experiments.<old-group> -A -o yaml`).

With Flux or Argo CD, let the GitOps tool prune the old objects once the files in git use the new group.

## Setting up a fork

```sh
cp config/tremor.example.yaml config/tremor.yaml
$EDITOR config/tremor.yaml
uv run tremor config check config/tremor.yaml
git add config/tremor.yaml && git commit -m "Add our tool config"
```

On a laptop, point Tremor at the fork's file:

```sh
export TREMOR_CONFIG="$PWD/config/tremor.yaml"
chmod go-w config/tremor.yaml
```

Tremor refuses a config file that other users can write to, because anyone who can edit it can widen the allowlist.

### Writing the first experiments

`tremor init` writes starter experiments for a workload into `experiments/`, in the fork's API group. See [Starter experiments](starters.md), which also shows how to deliver them with Flux or Argo CD.

### Checking the config in the fork's CI

Add a workflow such as `.github/workflows/fork-config.yml` with this step after installing uv:

```yaml
- run: uv run tremor config check config/tremor.yaml
```

Add a second step so the generated manifests never drift from the group:

```yaml
- run: uv run tremor manifests --experiments experiments --check
  env:
    TREMOR_CONFIG: config/tremor.yaml
```

`tremor config check` reports every problem with its key, such as `sinks.webhook.url: sink URL must use https`, and exits 1 if any is an error. Missing credential variables and certificate files are warnings offline, because CI has no Secrets.

### Engines of your own

An engine written in your organisation is loaded with `engines.load` in `config/tremor.yaml`, or from an installed package. See [Adding an engine](../README.md#adding-an-engine). Keep its code in a package of its own, not in `src/`.

The runner image holds Tremor and its locked dependencies only, and has no pip. To use your engine in the cluster, build an image on top of it that copies the package into Python's `site-packages`, and give the chart that image's digest. Tremor has no tooling for this yet. Run `tremor config check --strict` in the pod: it fails if an engine named in the config is not there.

### Building the runner image

`.github/workflows/image.yml` builds the runner image from your fork once GitHub Actions is enabled, and publishes it to `ghcr.io/<your-owner>/tremor-runner` from your default branch, signed keyless with your fork's workflow identity. Nothing needs configuring and no secret is used. Use the image by digest in the pod spec below. See [Runner image](../README.md#runner-image) for what is in it and how to verify the signature.

### In a cluster

Install with the Helm chart in `deploy/helm/tremor/` (see its README), which does all of this. The shape underneath is:

```sh
kubectl -n tremor create configmap tremor-config --from-file=config.yaml=config/tremor.yaml
kubectl -n tremor create secret generic tremor-credentials \
  --from-literal=TREMOR_SINK_SECRET=... --from-literal=GITHUB_TOKEN=...
```

```yaml
# In the runner's pod spec
containers:
  - name: tremor
    env:
      - name: TREMOR_CONFIG
        value: /etc/tremor/config/config.yaml
    envFrom:
      - secretRef:
          name: tremor-credentials
    volumeMounts:
      - name: config
        mountPath: /etc/tremor/config
        readOnly: true
volumes:
  - name: config
    configMap:
      name: tremor-config
```

Kubernetes mounts ConfigMap volumes read-only, so Tremor accepts the file there whatever its mode bits say. Run `tremor config check --strict` at start-up in the pod: it also fails on an unset credential variable or a missing chaosd certificate file.

In a GitOps setup, generate the ConfigMap from `config/tremor.yaml` with Kustomize's `configMapGenerator` so the file in git is the only copy. Keep the Secret out of git, or use Sealed Secrets, SOPS or External Secrets.

## Taking upstream changes

```sh
git remote add upstream https://github.com/sjgmdcx/tremor.git   # once
git fetch upstream
git merge upstream/main
uv run tremor config check config/tremor.yaml
TREMOR_CONFIG=config/tremor.yaml uv run tremor manifests --experiments experiments
uv run pytest
```

Merge, do not rebase, so the fork's history stays intact and repeat merges stay cheap. Then read [upgrade-notes.md](upgrade-notes.md) for anything that changed in the tool config or in behaviour. `tremor config check` names any key that a change has made unknown or invalid.

If the merge conflicts in a file `tremor manifests` writes, run it again and commit. Any other conflict means a fork-owned rule above was broken. Resolve it by taking upstream's version of the upstream path and moving the fork's change into a fork-owned path or an upstream pull request.
