# Security policy

Tremor deletes pods, drains nodes and can stop virtual machines, so a flaw in its limits can do real damage. Please report one privately.

## Reporting a vulnerability

Use [Report a vulnerability](https://github.com/sjgmdcx/tremor/security/advisories/new) on GitHub. Only the maintainer and the people you add can see the report. Do not open a public issue or pull request for it.

Say what an attacker needs, what they gain and how to reproduce it, with the commit or image digest you used. Test only on clusters you own or are authorised to test.

One person maintains Tremor in their own time, so there is no guaranteed response time. You will be told whether the report is accepted, and credited in the advisory if you wish.

## What counts

Anything that gets past a limit Tremor claims to enforce, for example:

- a fault outside the approved blast radius, or in a protected namespace
- a run without a valid approval, or with one that was changed after signing
- a request, agent or platform step that can approve a run, or reach more than its account allows
- a run that ignores the kill switch
- credentials, probe URLs or other internal fields in an event, a tracker item, a log or an MCP answer
- a way past sign-in on the console, the MCP server, the verdict endpoint or the Steadybit extension

An ordinary bug, including a restore that failed with no attacker involved, belongs in a [public issue](https://github.com/sjgmdcx/tremor/issues/new/choose). Limits that the documentation already states are not vulnerabilities, though ideas for closing them are welcome. A flaw in a tool that Tremor works with, such as Chaos Mesh, should go to that project.

## Supported versions

There are no releases yet. Fixes go to `main` only, so a fork gets them by [merging upstream](docs/fork-guide.md#taking-upstream-changes) and building its image again.
