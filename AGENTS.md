# Rules for work in this repository

Read [docs/RUNBOOK.md](docs/RUNBOOK.md) to run and test Tremor, [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) to find your way round the code, and [CONTRIBUTING.md](CONTRIBUTING.md) before you open a pull request.

## Workspace hygiene

1. **No orphaned files.** Never leave temporary test scripts, scratchpads, debug logs or unused assets in the repository. Delete them as soon as the fix they were for is verified.
2. **Scratch work goes in `/tmp`.** A temporary script lives in the `tmp/` folder at the root of this repository, which git ignores. Remove it before you finish.
3. **Keep the manifest current.** When you create, move or delete a file that stays in the repository, update [docs/MANIFEST.md](docs/MANIFEST.md) with its path and a one-line purpose.
4. **Check before you finish.** Run `git status`. Only the intended code and documentation changes should be there.

## Documentation

- A change to what the tool can do also changes [docs/RUNBOOK.md](docs/RUNBOOK.md) and [docs/PRD.md](docs/PRD.md).
- A new component or data model also changes [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).
- Add what you did, and what is next, to [docs/STATUS.md](docs/STATUS.md).
- Do not write down anything you have not checked. Where something is unknown or untested, say so.

## Code

- One feature or fix for each pull request, complete when you open it. Commit in small steps.
- Commit a failing test first, then the change that makes it pass.
- `make check` must pass. [CONTRIBUTING.md](CONTRIBUTING.md#set-up) lists what else to run for the Go runner, the Helm chart, the console and the engines.
- Never commit credentials, account IDs or real cluster names. This repository is public.
