# Upgrade notes

What a fork needs to know when it merges a newer upstream. Newest first. After each merge, run `tremor config check` on the fork's config: it names any key that has become unknown or invalid.

## Helm chart

**New**

- `deploy/helm/tremor/` installs the runner, the CRDs, both service accounts, their Roles, one ClusterRole per fault type, NetworkPolicies and a policy guarding the tool config. See its README.
- `config/helm-values.example.yaml` is the template for the fork's `config/helm-values.yaml`.
- `make crds` regenerates the CRDs in `deploy/crds/` and in the chart.

**Changed behaviour**

- `deploy/runner/` is removed. Install with the chart, or `helm template` it for plain manifests. If you applied `deploy/runner/` by hand, uninstall those objects first: the chart creates objects with the same names.
- No fault is granted by default. List the namespaces for pod faults and enable node faults one by one in the values. The old example RoleBinding for `tremor-demo` is gone.
- Run Jobs may reach only DNS and the Kubernetes API until you add egress rules for their probes, sinks and trackers (`networkPolicy.job.extraEgress`).
- The chart has no default image. Set `image.repository` and `image.digest` to the image your fork's workflow published.

## Experiments as resources and the in-cluster runner

**New**

- Experiments can be Kubernetes resources: `apiVersion: tremor.sjgmdcx.github.io/v1alpha1`, `kind: Experiment`, the experiment body under `spec`. Flux or Argo CD can deliver them. Approvals are `ExperimentApproval` resources. CRDs are in `deploy/crds/`. The API group `tremor.sjgmdcx.github.io` belongs to the sjgmdcx project. Anyone who reuses Tremor must change `GROUP` in `src/tremor/resources.py` to a DNS name they control, and run `make crds`, which regenerates `deploy/crds/` and the Helm chart's copy.
- `tremor convert FILE` rewrites an old `tremor/v1alpha1` file as a resource. `--in-place` overwrites it. YAML comments are not kept.
- `tremor approve --as-resource` prints an `ExperimentApproval` for a resource, to commit where reviewers merge.
- `tremor crds` prints the CRDs. `--write DIR` refreshes them.
- `tremor runner` runs the in-cluster runner. It starts one Job per approved run. `tremor run-resource` is the Job's entrypoint. It checks the approval again before injecting. Manifests were in `deploy/runner/` (replaced by the Helm chart).
- Pods authenticate with their service account. The kubeconfig is not read in a pod. `in-cluster` is the context name for that cluster.
- `runner:` section in the tool config. See `config/tremor.example.yaml`.

**Changed behaviour**

- Old `tremor/v1alpha1` files still validate and run. `tremor validate` prints how to convert them.
- `metadata.description` moves to `spec.description` in resources, because Kubernetes drops unknown metadata fields.
- The runner needs a Role, the leader Lease and the ledger ConfigMaps. The Helm chart now creates these.

## Runner image

**New**

- `.github/workflows/image.yml` builds a distroless runner image with melange and apko on Wolfi on every push and pull request, and publishes it from the default branch and `v*` tags to `ghcr.io/<owner>/tremor-runner`, signed keyless with cosign and with SPDX SBOMs attached. Enable GitHub Actions in the fork to get it. See [Runner image](../README.md#runner-image).
- `python -m tremor` runs the CLI. The image uses it as its entrypoint.
- `image/` holds the apko config, the melange recipes generated from `uv.lock`, the image checks and the size budget. It is upstream-owned.

**Changed behaviour**

- After changing `uv.lock`, run `uv run python -m image.recipes --write` and commit the result. CI fails while the recipes are stale.

## Fault ledger and `tremor recover`

**New**

- Before a real injection, `tremor run` writes a fault ledger entry (a ConfigMap named `tremor-fault-<run id>`) in the target cluster, and deletes it after a successful restore. See [Fault ledger and recovery](../README.md#fault-ledger-and-recovery).
- `tremor recover` undoes faults left by runs that were killed before they could restore.
- `ledger.namespace` in the tool config sets the ledger's namespace. `$TREMOR_LEDGER_NAMESPACE` and `--ledger-namespace` override it. Unset, it is the runner pod's namespace, else `default`.
- `report.json` has two new fields, `runId` and `ledger`.

**Changed behaviour**

- Every real `tremor run` now needs `get`, `list`, `create`, `patch` and `delete` on `configmaps` in the ledger namespace. Without them the run stops before it touches the cluster. Dry runs do not need them.
- `tremor run` refuses to start while the ledger holds a fault from an earlier run that was never undone. Run `tremor recover` first.
- Nodes cordoned by Tremor carry a new `tremor/run-id` annotation, and Chaos Mesh objects a `tremor.dev/run-id` label.

## Fork config model and `tremor config check`

**New**

- The tool config holds every organisation setting. New sections: `sinks` (webhook, incident.io, PagerDuty, Komodor), `trackers` (GitHub or Jira) and `approvals.approvers`. See `config/tremor.example.yaml` and the [fork guide](fork-guide.md).
- `tremor config check [PATH] [--json] [--strict]` validates the config offline and lists the credential variables it needs, without printing their values.
- `tremor run --no-config-sinks` skips the configured sinks for one run.

**Changed behaviour**

- `tremor run` now reads the tool config on every run, not only for node and control-plane faults. A config file that is invalid or writable by other users now stops every run, with a pointer to `tremor config check`. Before, it stopped only node and control-plane runs.
- Sinks in the config are used by every `tremor run` that does not override them with a flag. A configured sink whose credential variable is unset stops the run before it touches the cluster, as the matching flag always did.
- `tremor track`, `tremor status` and `tremor verify` no longer require `--repo` or `--jira-project` when `trackers` is set. Without either, they exit 2 with a message instead of an argument error.
- When `approvals.approvers` is set, `tremor approve --by NAME` refuses a name not on the list, and `tremor run --approved` refuses an approval record by someone no longer on it. Names match without regard to case. An empty list allows anyone, as before. This limits who an approval may name. It does not prove who ran the command.
- `tremor github-run start` falls back to `allowedContexts` and `approvals.approvers` in the tool config when neither the flag nor the environment variable is set.
- A config file that is group- or world-writable is accepted when it sits on a read-only mount, such as a ConfigMap volume.

**Stricter than the flags**

- URLs in `sinks` must be https with no user name, password or token parameter in them. The `--sink` flag does not refuse token parameters; the config does, because the file is kept in git.
