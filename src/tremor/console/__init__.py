"""The web console: a read-only view of stored run reports.

``tremor console`` serves a page and a JSON API over the reports :mod:`tremor.handoff`
stores, read from a directory (a mounted volume, or a local ``tremor-reports``) or from
a bucket. It cannot start, stop or approve anything, holds no Kubernetes permission and
never writes to the store.

- :mod:`tremor.console.sources` reads a store.
- :mod:`tremor.console.index` keeps a summary of each run and derives findings.
- :mod:`tremor.console.pdf` turns one record into a PDF.
- :mod:`tremor.console.server` serves them. The page itself is in ``console/app`` and is
  built into ``static/`` here.
"""
