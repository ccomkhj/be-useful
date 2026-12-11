# Contributing to nightshift

Thanks for helping. The project aims to stay small, dependency-free and easy to read.

## Development

```bash
python -m unittest discover -s tests                 # fast tests, no Docker needed
NIGHTSHIFT_E2E=1 python -m unittest tests.test_e2e   # a complete shift in Docker
python -m nightshift demo && python -m nightshift ui # try your change by hand
```

Set `NIGHTSHIFT_HOME` to a scratch directory to keep experiments away from your real configuration.

## Layout

| Path | What it is |
|---|---|
| `nightshift/sandbox/runner.py` | The shift loop. Runs inside the sandbox, standard library only, Python 3.8+. |
| `nightshift/sandbox/Dockerfile` | The default sandbox image. |
| `nightshift/core.py` | Machines, SSH transport, launching, reading state, pull. |
| `nightshift/cli.py` | The command line. |
| `nightshift/server.py`, `nightshift/ui/index.html` | The dashboard: a small JSON API and one HTML file. |
| `nightshift/demo/` | The toy project and scripted agent behind `nightshift demo`. |

## Ground rules

- No runtime dependencies, on the laptop or in the sandbox.
- The remote machine needs only Docker. Do not add host requirements.
- Every change to the loop needs a test in `tests/test_runner.py`; those tests drive the real loop with small scripted agents.
- Adding an agent means adding a case to `agent_command()` in the runner and its credential names to `AGENT_ENV` in `core.py`.

By contributing you agree that your work is licensed under Apache 2.0.
