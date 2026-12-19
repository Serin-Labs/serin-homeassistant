# Serin for Home Assistant

A native Home Assistant integration for Serin heat pump controllers, and the
contract it talks to them through.

Status: no integration yet. This repository holds the contract every Serin
firmware serves to integrations (the **Common API**), example documents, a
mock controller and a conformance suite. The integration and its client
library follow.

## Layout

| Path | What it holds |
|---|---|
| `contract/` | The Common API, version 1: the text a firmware is built from, and JSON Schemas of its documents and messages |
| `fixtures/` | Example controllers, invented: a hub with many zones, and a one-unit controller |
| `src/serin_mock/` | A mock controller that serves the Common API from the fixtures over HTTP and WebSocket |
| `src/serin_conformance/` | A pytest suite that checks a host (the mock or a real controller) against the contract |
| `tests/` | Tests of the repository and of the mock |
| `packages/aioserin/` | The place of the client library, published to PyPI later. Not written yet |
| `custom_components/serin/` | The Home Assistant integration. Absent until it exists (below) |

There is no `custom_components/serin/` folder yet. The Marketplace installs
the first folder it finds under `custom_components/`, and its validation
fails on a folder with no `manifest.json`. The folder arrives with the first
integration code, so every commit is either without an integration or with
a complete one.

## Checks

Python 3.14.

```sh
python3.14 -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.txt
pip install --no-deps -e .

ruff check .
ruff format --check .
mypy
pytest
```

These are the steps of `.github/workflows/ci.yml`, which runs them on every
pull request and every push to `main`. `pytest` includes a run
of the conformance suite against four mocks (the two fixtures, each in mode
`token` and mode `none`), with the command check on.

## Trying it

```sh
python -m serin_mock serve --fixture hub        # a mock on http://127.0.0.1:8080
python -m serin_conformance                     # the suite against the mocks
python -m serin_conformance --host <address> --token <value>   # against a controller, read-only
```

See `src/serin_mock/README.md` and `src/serin_conformance/README.md`.

## Licence

Apache-2.0. See `LICENSE`.
