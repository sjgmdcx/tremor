<h1><img src="../docs/brand/tremor-banner.svg" alt="Tremor: Chaos-as-Code for Kubernetes" width="100%"></h1>

# Tremor console

The console's pages are in `app/`, described in [docs/console.md](../docs/console.md). Build it with `make console`, which writes the pages into `src/tremor/console/static`, and check it with `make console-check`.

## Previews

These screenshots use the demo data in the test fixtures, not a real cluster.

### Experiments

The home page lists each experiment with its fault, blast radius and recent runs. A banner flags the last refuted run.

![Experiments, light theme](previews/experiments-light.png)

### A run

A run shows its verdict, the probe checks over time with the point where it stopped, and where the result was sent.

![A refuted run, light theme](previews/run-light.png)

### An experiment in dark theme

The file as it last ran, with the blast radius highlighted, and what the experiment does in plain English.

![An experiment, dark theme](previews/experiment-dark.png)

### Insights

Recommendations come from fixed rules over stored runs. Each one links to its evidence, and nothing runs until a person acts.

![Insights, light theme](previews/insights-light.png)
