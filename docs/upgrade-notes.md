# Upgrade notes

What a fork needs to know when it merges a newer upstream. Newest first. After each merge, run `tremor config check` on the fork's config: it names any key that has become unknown or invalid.

## Configurable API group and owner

**New**

- `owner` in the tool config, or `$TREMOR_OWNER`, names the GitHub owner of your copy. The API group (`tremor.<owner>.github.io`) and the runner image in `deploy/runner/runner.yaml` (`ghcr.io/<owner>/tremor-runner`) default from it. Upstream's owner is written once, as `DEFAULT_OWNER` in `src/tremor/project.py`. See [Setting the owner](fork-guide.md#setting-the-owner).
- The run workflow templates in `examples/github/` install Tremor from the `TREMOR_SOURCE` repository variable, else from `tremor` under the running repository's owner. Copy the new lines into your run repository's workflow.

- The API group of `Experiment` and `ExperimentApproval` is a setting. `$TREMOR_API_GROUP` wins, else `apiGroup` in the tool config, else the group derived from the owner. Set it once, before installing the CRDs. See [Choosing the API group](fork-guide.md#choosing-the-api-group).
- `tremor manifests` regenerates every file that names the group or the owner: `deploy/crds/`, `deploy/runner/rbac.yaml`, the image lines of `deploy/runner/runner.yaml` and the examples. A fork runs `tremor manifests --out config/deploy --experiments experiments` instead, so it never edits an upstream path. `--check` changes nothing and exits 1 if a file is stale.
- `tremor config check` prints the effective owner and group and where each came from, and warns when `$TREMOR_API_GROUP` overrides a different `apiGroup`.
- `tremor convert FILE` also moves a resource from another group to the configured one, keeping comments.
- The runner checks at start-up that the cluster serves its group, and stops with a clear message if not. It passes its group to each run Job as `TREMOR_API_GROUP`.

**Changed behaviour**

- A resource whose `apiVersion` names another group is refused with a message naming both groups, rather than as an unknown `apiVersion`.
- `deploy/runner/rbac.yaml` is generated. The per-namespace rights of run Jobs moved to `deploy/runner/job-target-rbac.example.yaml`, which names no group and is not generated.
- `GROUP`, `API_VERSION` and `LABEL_PREFIX` in `tremor.resources` are gone. Use `api_group()`, `api_version()` and `label_prefix()`.
- A test fails if the group or the owner is written literally anywhere outside its default and the generated files.

## Experiments as resources and the in-cluster runner

**New**

- Experiments can be Kubernetes resources: `apiVersion: <group>/v1alpha1`, `kind: Experiment`, the experiment body under `spec`. Flux or Argo CD can deliver them. Approvals are `ExperimentApproval` resources. CRDs are in `deploy/crds/`. Upstream's default group belongs to the upstream project, so anyone who reuses Tremor sets their own; see [Configurable API group](#configurable-api-group).
- `tremor convert FILE` rewrites an old `tremor/v1alpha1` file as a resource. `--in-place` overwrites it. YAML comments are not kept.
- `tremor approve --as-resource` prints an `ExperimentApproval` for a resource, to commit where reviewers merge.
- `tremor crds` prints the CRDs. `--write DIR` writes them. `tremor manifests` now refreshes them with every other group-dependent file.
- `tremor runner` runs the in-cluster runner. It starts one Job per approved run. `tremor run-resource` is the Job's entrypoint. It checks the approval again before injecting. Manifests are in `deploy/runner/`.
- Pods authenticate with their service account. The kubeconfig is not read in a pod. `in-cluster` is the context name for that cluster.
- `runner:` section in the tool config. See `config/tremor.example.yaml`.

**Changed behaviour**

- Old `tremor/v1alpha1` files still validate and run. `tremor validate` prints how to convert them.
- `metadata.description` moves to `spec.description` in resources, because Kubernetes drops unknown metadata fields.
- The runner needs a Role, the leader Lease and the ledger ConfigMaps. See `deploy/runner/rbac.yaml`.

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
