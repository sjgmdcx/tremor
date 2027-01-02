# Status

Session changelog and next steps. Newest first. Pull requests and issues are the full record.

## Next steps

The feature list holds the open work, including the live checks that need real accounts or clusters. Open issues are intake only until they are reviewed:

- [#123](https://github.com/sjgmdcx/tremor/issues/123): review of new ARTEXXETRA backlog items.
- [#180](https://github.com/sjgmdcx/tremor/issues/180): ARTEXXETRA item awaiting review.

## Changelog

### 2027-01-02 (firewall rules did not load)

- `web-firewall-bypass` and `web-request-handling`: each firewall rule was split over two lines with a backslash. LeWAF's proxy reads the rules file line by line, so it failed to load them and answered 500 to every request, which made both steps meaningless. Each rule is now one line. Checked locally with lewaf 0.7.6: the proxy loads 5 rules, refuses a `union select` query with 403 and passes a plain one to its upstream. Not yet run in a cluster.

### 2027-01-01 (OAuth redirect and consent-cache checks)

- Attack-as-Code: feature 81, `web-oauth-redirect-abuse` (closes #212). A decoy OAuth-style `/oauth/authorize` endpoint with three deliberately loose checks, mirroring what ARTEX's own attack tool gained in this raw backlog item: it ignores the redirect URI's scheme when the host and path otherwise match a registered client's, it trusts any loopback redirect outright without checking registration at all, and its consent cache is keyed on scope alone, so a client that never itself asked for consent can reuse another client's. The step sends one legitimate call (establishes the cached consent), then three calls from an attacker-controlled client id, each isolating one of the three checks; every one of the four is wrongly accepted.
- Checked ARTEXXETRA's repository first: it has no rule for any of this. Its only consent-related rule, `entra-app-consent` (`detect/entra.go`), reads Microsoft Entra ID sign-in logs, not a generic OAuth/OIDC authorize endpoint, so the judge reports the step "not watched", same precedent as `web-homoglyph-input` and `web-csrf-cookie-swap`. A rule would need to watch an accepted authorize call whose logged reason is not empty, or a scope accepted under `consent=cached` for a client that never itself sent `consent=fresh` for it.
- Not verified: no kind cluster is available in this session. Checked by unit tests only (the decoy endpoint's three checks, the fixed request set, the judge's "not watched" mapping).

### 2027-01-01 (hidden parameter discovery)

- Attack-as-Code: feature 82, `web-hidden-parameter-discovery` (raw item, closes #214). One clean sign-in to the decoy's `/login`, then the same sign-in again with each of a fixed list of common parameter names (`admin`, `role`, `internal_id` and the like) added in turn as an extra body field. The endpoint gained one genuine hidden field, `debug`, which turns on a short diagnostics block in a successful response; every other guessed name is ignored, the same as the existing accounts API already ignores fields it does not expect.
- Checked ARTEXXETRA first: its only body-shaped rule, `body-probing` (`defensive/internal/detect/bodies.go`), counts only refused (400/422) POSTs. Every sign-in this step sends succeeds, so a clean parameter-mining pass is not watched; the judge reports it honestly rather than guessing at a match.

### 2026-12-31 (firewall bypass and request handling)

- Attack-as-Code: feature 70, `web-firewall-bypass` and `web-request-handling` (closes #136). One harmless marked request rewritten the ways a web firewall is known to be tricked (header overrides, dot segments, null bytes, double encoding, case, parameter pollution), plus races (several copies of one request sent at once) and request-smuggling shapes (both `Content-Length` and `Transfer-Encoding` on one request). Neither step has an ARTEXXETRA rule yet, so the judge reports both as "not watched".
- New: a LeWAF (https://github.com/abilian/lewaf) reverse-proxy pod stands in front of the decoy web target for these two steps only, so the rewrites are judged against a real firewall's request parsing, not just the stand-in site. It is created, used, and deleted per run, with its own illustrative SecLang rules (adapted from LeWAF's own reverse-proxy example), a ConfigMap, and the same ingress/egress NetworkPolicy shape the decoy site itself uses. Needs `TREMOR_DECOY_FIREWALL_IMAGE`, an image with `lewaf` installed; the run refuses the two steps without it, the same way the decoy site's own image is required.
- Not verified: no kind cluster is available in this session. Checked by unit tests only (the firewall's manifests, the executor's wiring, cleanup on every failure path) and by reading LeWAF's own reverse-proxy example and CLI. Nobody has run this against a live LeWAF proxy or a live decoy site yet; do that before relying on a result from these two steps.

### 2026-12-30 (stolen token replay)

- Attack-as-Code: `stolen-token-replay`, a new built-in attack step. A fresh "workload" decoy identity (`tremor-workload`), with only read rights on its own namespace's configmaps, stands in for another decoy pod; the runner mints that account's token itself rather than reading one off a running pod, and the step calls the Kubernetes API once, read-only, with it. Checked ARTEXXETRA first: its Kubernetes rules (`detect/kube.go`) match on the action alone, and its cloud-identity rules (`detect/cloud.go`) need a multi-day learning period one short run never reaches, so nothing there distinguishes a stolen, replayed token from an ordinary call by the same account. The judge marks it "not watched" rather than guessing at a match.

### 2026-12-30

- Fixed: `web-record-id-guessing` read as `missed` even when ARTEXXETRA noticed it, because its rule names the account and the step did not record one.
- The judge reports the break-in steps as `not judged` rather than `not watched`.
- Fixed: both break-in steps were refused on a real cluster, because the decoy could not open the exec connection. The live trial now runs every step, and restarts k3s if it gives up while the VM is starting.
- Open work moved from issues to the feature list: live checks #92 to #95, and feature issues #136 and #141. Docs no longer point at the "live check" label.
- Fixed: `attack-step` runs ignored `--dry-run`, the kill switch, change windows and cluster UID pins.
- Added the runbook, manifest, product scope, architecture and this status page, a rules file for coding agents, and a git-ignored `tmp/` folder.
- Attack-as-Code: AI app and MCP, network, identity and break-in steps (#155, #156, #158, #159), a fix for the shell step (#157) and the live trial script (#160, #161).
- Attack-as-Code: a double-submit CSRF form on the decoy web app and a forged-request replay step, `web-csrf-cookie-swap`, that replays a captured token with the cookie swapped (closes #189). ARTEXXETRA has no rule for this yet, so the judge marks it "not watched"; a rule would need to watch refused `/transfer` POSTs where a cookie and body token both arrived non-empty but different, from one source.
- Attack-as-Code: a records page on the decoy web app with a deliberate broken object-level check, and `web-record-id-guessing`, a step that signs in as one decoy account and walks a short fixed range of sequential record IDs to read records belonging to other, made-up owners. Each read is logged with who asked, the record, and its real owner. ARTEXXETRA already has a rule for this shape of traffic (`walking-records`), so the judge is mapped to it.
- Attack-as-Code: a password-spraying step, `identity-password-spray`, a short fixed list of common passwords tried across ten fictitious decoy accounts, none of which exists (closes #181, #200). Judged against ARTEXXETRA's `password-spray` rule, distinct from feature 72's `identity-stolen-credential-replay` (one leaked password, a few named accounts).
- Attack-as-Code: two data-exfiltration steps reusing the network listener, `net-exfil-dns` (a small, fixed, obviously fake data sample, base32-encoded and sent as the same shape of lookups as `net-dns-lookups`) and `net-exfil-upload` (the same sample, whole, as one upload's body). Checked against ARTEXXETRA's repository: its `dns-tunnel` rule watches `net-exfil-dns` by volume, same as `net-dns-lookups`; it has no rule at all for a successful upload's content or size, so `net-exfil-upload` is `not watched`. A rule for that would need to watch a POST body holding a recognisable sensitive-data pattern, or one far larger than its source has ever sent.

### 2026-12-29

- Attack-as-Code: guards, run path, decoy setup, judging against ARTEX, Kubernetes, shell and web probing steps (#124 to #127, #142, #143, #147, #149 to #154).

### 2026-12-27

- Go runner trial written up (#100, #101). Scheduled sync of the ARTEXXETRA backlog (#122).

### 2026-12-25 and 2026-12-26

- Steps in other chaos platforms, the Steadybit extension, feedback forms and a security policy (#89 to #91, #96, #98, #99).

### 2026-12-24

- Engine registry and prebuilt experiments, random schedules, Envoy Gateway, Istio, Toxiproxy, LitmusChaos, run requests (#78 to #88).

Earlier work is in the [upgrade notes](upgrade-notes.md) and the [merged pull requests](https://github.com/sjgmdcx/tremor/pulls?q=is%3Apr+is%3Amerged).
