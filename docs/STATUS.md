# Status

Session changelog and next steps. Newest first. Pull requests and issues are the full record.

## Next steps

The feature list holds the open work, including the live checks that need real accounts or clusters. Open issues are intake only until they are reviewed:

- [#123](https://github.com/sjgmdcx/tremor/issues/123): review of new ARTEXXETRA backlog items.
- [#180](https://github.com/sjgmdcx/tremor/issues/180), [#181](https://github.com/sjgmdcx/tremor/issues/181) and [#200](https://github.com/sjgmdcx/tremor/issues/200): ARTEXXETRA items awaiting review.

## Changelog

### 2026-12-30 (stolen token replay)

- Attack-as-Code: `stolen-token-replay`, a new built-in attack step. A fresh "workload" decoy identity (`tremor-workload`), with only read rights on its own namespace's configmaps, stands in for another decoy pod; the runner mints that account's token itself rather than reading one off a running pod, and the step calls the Kubernetes API once, read-only, with it. Checked sjgmdcx/artexxetra first: its Kubernetes rules (`detect/kube.go`) match on the action alone, and its cloud-identity rules (`detect/cloud.go`) need a multi-day learning period one short run never reaches, so nothing there distinguishes a stolen, replayed token from an ordinary call by the same account. The judge marks it "not watched" rather than guessing at a match.

### 2026-12-30

- Open work moved from issues to the feature list: live checks #92 to #95, and feature issues #136 and #141. Docs no longer point at the "live check" label.
- Fixed: `attack-step` runs ignored `--dry-run`, the kill switch, change windows and cluster UID pins.
- Added the runbook, manifest, product scope, architecture and this status page, a rules file for coding agents, and a git-ignored `tmp/` folder.
- Attack-as-Code: AI app and MCP, network, identity and break-in steps (#155, #156, #158, #159), a fix for the shell step (#157) and the live trial script (#160, #161).
- Attack-as-Code: a double-submit CSRF form on the decoy web app and a forged-request replay step, `web-csrf-cookie-swap`, that replays a captured token with the cookie swapped (closes #189). ARTEXXETRA has no rule for this yet, so the judge marks it "not watched"; a rule would need to watch refused `/transfer` POSTs where a cookie and body token both arrived non-empty but different, from one source.

### 2026-12-29

- Attack-as-Code: guards, run path, decoy setup, judging against ARTEX, Kubernetes, shell and web probing steps (#124 to #127, #142, #143, #147, #149 to #154).

### 2026-12-27

- Go runner trial written up (#100, #101). Scheduled sync of the ARTEXXETRA backlog (#122).

### 2026-12-25 and 2026-12-26

- Steps in other chaos platforms, the Steadybit extension, feedback forms and a security policy (#89 to #91, #96, #98, #99).

### 2026-12-24

- Engine registry and prebuilt experiments, random schedules, Envoy Gateway, Istio, Toxiproxy, LitmusChaos, run requests (#78 to #88).

Earlier work is in the [upgrade notes](upgrade-notes.md) and the [merged pull requests](https://github.com/sjgmdcx/tremor/pulls?q=is%3Apr+is%3Amerged).
