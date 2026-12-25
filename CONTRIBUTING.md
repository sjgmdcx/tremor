# Contributing to Tremor

Tremor is an early release, so the most useful contribution is trying it and [saying how it went](https://github.com/sjgmdcx/tremor/issues/new/choose). Results from clusters and platforms we have not tried are worth the most. [What has been tested](README.md#what-has-been-tested) lists the gaps, and the issues labelled [live check](https://github.com/sjgmdcx/tremor/issues?q=is%3Aissue+label%3A%22live+check%22) say how to fill them.

Report security problems privately. See [SECURITY.md](SECURITY.md).

## Before you write code

Open an issue first for anything larger than a small fix, so that you do not build something that will not be merged. New fault types, engines and changes to the experiment file need agreement, because both runners and every fork have to follow.

If you run Tremor in your organisation, keep your settings in a fork. The [fork guide](docs/fork-guide.md) says which files are yours. Send changes to the rest here.

## Set up

You need Python 3.10 or later, [uv](https://docs.astral.sh/uv/) and, for some tests, Go 1.27, Node 22 and Helm.

```sh
uv sync
make check        # lint, format, types, generated files and unit tests. No cluster needed
```

| If you change | Also run |
| --- | --- |
| The scheduler, a fault type or the experiment file | `make go-check && make go-parity`. The [Go runner](docs/go-runner.md#how-they-are-kept-alike) has to behave the same |
| The Helm chart | `make helm-lint` |
| The console | `make console-check` |
| An engine, abort or restore | The matching `make e2e` target on kind. [Testing](README.md#testing) lists them |

After changing the experiment file or a CRD, run `uv run tremor manifests` and commit what it writes. After changing dependencies, run `uv run python -m image.recipes --write`.

CI runs all of this, kind included. The live suites never run in CI, because they need [real accounts](docs/live-tests.md).

## Pull requests

- One feature or fix for each pull request, complete when you open it.
- Commit a failing test first, then the change that makes it pass.
- A new fault needs a hard limit on what it can hit, a way to end early, an undo step in the [fault ledger](README.md#fault-ledger-and-recovery), and a test that the undo works.
- Say in the documentation what you tested for real and what only against a fake.
- Note anything a fork must do in the [upgrade notes](docs/upgrade-notes.md).
- Name nothing that belongs to one owner, such as an organisation or a registry, outside the places the [fork guide](docs/fork-guide.md#setting-the-owner) gives. A test checks this.
- Never commit credentials, account IDs or real cluster names.

Contributions are accepted under the [Apache License 2.0](LICENSE), as section 5 of the licence says.
