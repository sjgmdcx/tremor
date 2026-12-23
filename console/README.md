# Tremor console

The console's pages are in `app/`, described in [docs/console.md](../docs/console.md). `prototype/` is the design it grew from, and also shows parts that are not built yet.

## The prototype

A clickable prototype of the Tremor web console. It is a design and review aid, not the console itself. Everything is simulated in the browser: the cluster, the agent, the runs, the pull requests, the boards and the SRE tools. It talks to nothing and sends nothing anywhere.

## Run it

It is plain HTML and JavaScript with no build step. Serve the folder and open it:

```sh
python3 -m http.server --directory console/prototype 8080
```

Then open http://localhost:8080. Opening `index.html` as a file also works in most browsers.

## What it shows

- Experiments, runs and a live run with a seismograph of probe checks, start with a typed cluster confirmation, and abort.
- Describing an experiment in plain English, a stand-in agent that drafts the YAML, schema checks, and the pull request, merge and runner approval flow.
- Insights: rule-based recommendations from run history.
- Findings: evidence written by Tremor kept apart from agent suggestions, backlog items for GitHub Projects or Jira, SRE event delivery, and a two-gate remediation flow (a named approver in the console, then review in the repository). The console has no merge control.
- Observe-mode runs, symptom tags, and unknown `schemaVersion` records shown as a sanitised raw record.
- PDF report preview, light, dark and system themes, and a phone layout.
- Settings for theme, approvals, findings mode, boards, sinks, the agent integration and approvers. Admin only for the findings settings.

Switch between Sam (runner), Alex (author), Pat (viewer) and Dana (admin) in the top bar to see what each role can do. Controls marked "Prototype only" stand in for systems the console does not control, such as the repository or the board.

## Tests

The simulator, validator and recommendation rules have tests that need only Node 22:

```sh
node console/tests/sim.test.js
```

## Limits

- The experiment validator in `prototype/sim.js` mirrors `src/tremor/schema.py` by hand. It is not generated from it and can drift.
- Recommendation thresholds are starting guesses, not tuned on real data.
- The dark theme colours were chosen by eye. Contrast is not measured.
- Redaction in the raw record view works on key names and is a heuristic.

## Vendored code

`prototype/vendor/js-yaml.min.js` is js-yaml 4.3.3 (MIT licence, see `prototype/vendor/LICENSE-js-yaml`).
