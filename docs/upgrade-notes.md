# Upgrade notes

What a fork needs to know when it merges a newer upstream. Newest first. After each merge, run `tremor config check` on the fork's config: it names any key that has become unknown or invalid.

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
