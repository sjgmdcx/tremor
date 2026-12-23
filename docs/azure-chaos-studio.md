# Azure Chaos Studio

Chaos Studio injects the fault. `tremor chaos-studio` checks your steady state first, waits for the experiment to run in Azure, watches while the fault is on, and writes the same report as any other run. With `--cancel-on-abort`, a tripped abort condition cancels the experiment in Azure.

Chaos Studio documents no step that calls outside code, so it cannot start a Tremor run. You start Tremor, then the experiment. Tremor never starts anything in Azure.

This follows Microsoft's [REST API reference](https://learn.microsoft.com/en-us/rest/api/chaosstudio/), version 2026-11-01, as read in December 2026. **It has not been run against Azure.** See [What is not tested](#what-is-not-tested).

## Run it

1. Describe the watch. Any experiment file works. One with [`fault.type: external`](runner.md#watch-only-runs) says best what happens, as in [`examples/azure`](../examples/azure/zone-outage.tremor.yaml). Set `duration` to cover the time the fault is on.

2. Install `azure-identity` next to Tremor, for example with `uv pip install azure-identity`, and sign in. Tremor uses its `DefaultAzureCredential`, which finds an `az login` session, a managed or workload identity, or a service principal in environment variables.

3. Start Tremor with the resource id of the experiment or scenario:

   ```sh
   tremor chaos-studio examples/azure/zone-outage.tremor.yaml --cancel-on-abort \
     --resource-id "$RESOURCE_ID"
   ```

4. When it prints `steady state holds; start the Chaos Studio experiment now`, start the experiment in the portal, the CLI or your pipeline.

The exit code is 0 if the hypothesis held and 1 otherwise.

| Option | Default | What it does |
| --- | --- | --- |
| `--resource-id` | required | The experiment or scenario to watch |
| `--cancel-on-abort` | off | Cancel the execution on an abort. Needs `abortConditions` in the file |
| `--poll-seconds` | 10 | How often to ask Azure while waiting. At least 5, because Azure [allows 100 reads](https://learn.microsoft.com/en-us/azure/chaos-studio/chaos-studio-service-limits) in five minutes |
| `--wait-seconds` | 900 | How long to wait for an execution to run |
| `--management-url` | `https://management.azure.com` | Azure Resource Manager's address in another Azure cloud. Set `AZURE_AUTHORITY_HOST` as well, so that sign-in uses the same cloud |
| `--context` | current | The cluster for `kubernetes` probes |

## Experiments and scenarios

Microsoft is [replacing experiments (classic) with workspaces and scenarios](https://learn.microsoft.com/en-us/azure/chaos-studio/chaos-studio-migrate-from-classic). Tremor reads both, and tells them apart by the resource id:

```text
/subscriptions/<id>/resourceGroups/<group>/providers/Microsoft.Chaos/experiments/<name>
/subscriptions/<id>/resourceGroups/<group>/providers/Microsoft.Chaos/workspaces/<workspace>/scenarios/<name>
```

## Permissions

Give Tremor's identity a custom role with only these actions, scoped to the experiment or workspace. Leave out the cancel action if you do not use `--cancel-on-abort`.

| | Read | Cancel |
| --- | --- | --- |
| Experiment (classic) | `Microsoft.Chaos/experiments/executions/read` | `Microsoft.Chaos/experiments/cancel/action` |
| Scenario | `Microsoft.Chaos/workspaces/scenarios/runs/read` | `Microsoft.Chaos/workspaces/scenarios/runs/cancel/action` |

## What it does, step by step

1. **Checks that the fault is not on.** If an execution is already running or ending, Tremor refuses to watch it and leaves it alone, because it could no longer check steady state before the fault. One that is queued is fine.
2. **Checks steady state.** If a probe fails, the run ends as `not-steady`.
3. **Waits** for an execution that was not there before, and for it to reach `Running`. If two appear, it stops, because it cannot tell which is yours.
4. **Watches** for the experiment file's `duration`.
5. **Checks steady state again** and writes the report.

With `--cancel-on-abort`, Tremor cancels the execution when:

- an abort condition trips. It then waits for Azure to confirm before the final check, for up to `restore.timeoutSeconds` (120 unless the file sets it).
- it is interrupted with Ctrl-C or SIGTERM. It does not wait for Azure then.
- steady state fails while an execution is already queued.
- a queued execution does not run within `--wait-seconds`, or Azure stops answering while Tremor waits for it.

A probe that exceeds `toleratedFailures` without tripping an abort condition refutes the hypothesis but cancels nothing, as in any other run. If the cancel itself fails, Tremor says so on stderr and in the report. The fault may then still be on, so cancel it in Azure.

## The verdict

`held` needs proof that the fault happened. If the execution failed, was cancelled by someone else, only partly succeeded, or cannot be read at the end, a run that would have held is `inconclusive`. A refutation stands either way.

`report.json` has the execution under `externalRun`: its id, its status in Azure's own word, and its start and stop times. The subscription and resource group are not recorded.

## Limits

- An execution still running when `duration` ends counts as having worked, and is left running. The final check then happens with the fault still on.
- Tremor sees the fault start up to `--poll-seconds` late. An execution shorter than that can be missed, and the run is then `inconclusive`.
- The classic cancel call names the experiment, not the execution. Tremor reads the execution first and does not cancel if it is already over.
- `Running` means the execution is running. Chaos Studio may still be on a delay step, with no fault on yet.
- Change windows and the kill switch do not apply, as with `tremor observe`.
- It is a command, not an in-cluster run. The [runner image](../README.md#runner-image) does not contain `azure-identity`.

## What is not tested

The unit tests run against a fake built from Microsoft's documentation. No Azure account was available, so these are open:

- Signing in, and whether the permissions above are enough.
- The real answers to the list, get and cancel calls.
- The status words of classic executions. Microsoft documents them only in passing: samples show `success` and `failed`, and the portal guide names `PreProcessingQueued`, `WaitingToStart` and `Running`. Tremor ignores upper and lower case. It treats a word it does not know as over once the execution has a stop time, and never as a success.
- How long a cancel takes to undo a fault.
- Azure Government and Azure in China.
