"""`python -m tremor` runs the CLI. The runner image uses this as its entrypoint."""

from tremor.cli import main

raise SystemExit(main())
