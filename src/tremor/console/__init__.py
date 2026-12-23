"""The web console: stored run reports and, with sign-in, approvals.

``tremor console`` serves a page and a JSON API over the reports :mod:`tremor.handoff`
stores, read from a directory (a mounted volume, or a local ``tremor-reports``) or from
a bucket. It never writes to the store and cannot start or stop a run. Unless it takes
approvals it holds no Kubernetes permission.

- :mod:`tremor.console.sources` reads a store.
- :mod:`tremor.console.index` keeps a summary of each run and derives findings.
- :mod:`tremor.console.pdf` turns one record into a PDF.
- :mod:`tremor.console.signin` signs people in with OpenID Connect.
- :mod:`tremor.console.approvals` signs approvals for those who may give them.
- :mod:`tremor.console.server` serves them. The page itself is in ``console/app`` and is
  built into ``static/`` here.
"""
