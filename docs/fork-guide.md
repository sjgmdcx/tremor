# Running Tremor from a fork

Tremor is not installed from a package index. An organisation forks this repository, adds its own settings and experiments, and deploys Tremor from the fork. This guide explains where those settings live and how to keep taking upstream fixes without merge conflicts.

## The rule: upstream owns code, the fork owns settings

Every path is owned by one side. A fork that edits only its own paths can merge upstream at any time without conflicts.

| Path | Owner | What goes there |
| --- | --- | --- |
| `src/`, `tests/`, `schemas/`, `console/`, `examples/`, `docs/`, `image/`, `deploy/`, `Makefile`, `pyproject.toml`, `uv.lock`, `.github/workflows/ci.yml`, `.github/workflows/image.yml`, `.github/workflows/chart-kind.yml` | Upstream | Tremor itself. Do not edit in a fork. Send a pull request upstream instead |
| `config/tremor.example.yaml`, `config/helm-values.example.yaml` | Upstream | Templates. Read them, do not edit them |
| `config/tremor.yaml` | Fork | The organisation's tool config. Upstream never ships this file |
| `config/helm-values.yaml` | Fork | The organisation's Helm values: image, fault namespaces, network policy. Upstream never ships this file |
| `config/` (any other file) | Fork | Files the config points to, such as `config/jira-fields.json` |
| `experiments/` | Fork | The organisation's experiment files |
| `.github/workflows/fork-*.yml` | Fork | The fork's own CI. Prefix the name with `fork-` so it never collides with an upstream workflow |

One upstream path is changed on purpose: the Experiment API group, `GROUP` in `src/tremor/resources.py`, with the CRDs `make crds` regenerates. The upstream group belongs to the upstream project, so a fork sets one on a domain it controls. See `deploy/helm/tremor/README.md`.

If any other change can only be made by editing an upstream path, that is a gap in Tremor. Raise it upstream rather than carrying a patch.

## Where settings come from

Tremor reads one YAML file, the tool config. Its path is `$TREMOR_CONFIG`, else `~/.config/tremor/config.yaml`. Every organisation setting lives there: allowed contexts, protected namespaces, fault limits, chaosd TLS paths, GitHub-hosted runs, sinks, trackers, approvers and the fault ledger namespace. `config/tremor.example.yaml` lists every key.

Credentials never go in the file. Each sink and tracker reads its credential from an environment variable, which a pod fills from a Secret. Unknown keys are refused, so a `token:` key is an error rather than a secret quietly committed to git.

| Setting | Config key | Credential variable |
| --- | --- | --- |
| Webhook sink | `sinks.webhook` | `TREMOR_SINK_SECRET` |
| incident.io | `sinks.incidentIo` | `TREMOR_INCIDENT_IO_TOKEN` |
| PagerDuty | `sinks.pagerduty` | `TREMOR_PAGERDUTY_ROUTING_KEY` |
| Komodor | `sinks.komodor` | `TREMOR_KOMODOR_API_KEY` |
| GitHub tracker | `trackers.github` | `GITHUB_TOKEN` |
| Jira tracker | `trackers.jira` | `JIRA_EMAIL`, `JIRA_API_TOKEN` |
| GitHub-hosted runs | `githubRuns` | `TREMOR_GITHUB_TOKEN` |

Flags on the command line still win over the file for that one command. `tremor run --no-config-sinks` skips the configured sinks for one run.

### Why one file

Three sources were weighed: a file, environment variables, and reading a ConfigMap through the Kubernetes API.

- **A file** works the same on a laptop and in a pod. In a pod, a ConfigMap is mounted as the file, so Flux or Argo CD deliver it like any other manifest. It can be reviewed in a pull request and checked offline with `tremor config check`.
- **Environment variables for every setting** suit flat values but not lists and nested sections such as `trackers.jira`, and they are hard to review as a whole. Tremor keeps them for credentials only, where keeping the value out of git is the point.
- **Reading a ConfigMap through the API** would give the runner a `get configmaps` permission it otherwise does not need, would not work on a laptop without a cluster, and could not be checked offline.

So: one file, mounted from a ConfigMap in a cluster, with credentials in environment variables from a Secret.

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

### Checking the config in the fork's CI

Add a workflow such as `.github/workflows/fork-config.yml` with this step after installing uv:

```yaml
- run: uv run tremor config check config/tremor.yaml
```

`tremor config check` reports every problem with its key, such as `sinks.webhook.url: sink URL must use https`, and exits 1 if any is an error. Missing credential variables and certificate files are warnings offline, because CI has no Secrets.

### Building the runner image

`.github/workflows/image.yml` builds the runner image from your fork once GitHub Actions is enabled, and publishes it to `ghcr.io/<your-owner>/tremor-runner` from your default branch, signed keyless with your fork's workflow identity. Nothing needs configuring and no secret is used. Use the image by digest in the pod spec below. See [Runner image](../README.md#runner-image) for what is in it and how to verify the signature.

### In a cluster

A Helm chart is planned and will template this. Until then, the shape is:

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
uv run pytest
```

Merge, do not rebase, so the fork's history stays intact and repeat merges stay cheap. Then read [upgrade-notes.md](upgrade-notes.md) for anything that changed in the tool config or in behaviour. `tremor config check` names any key that a change has made unknown or invalid.

If the merge conflicts, a fork-owned rule above was broken. Resolve it by taking upstream's version of the upstream path and moving the fork's change into a fork-owned path or an upstream pull request.
