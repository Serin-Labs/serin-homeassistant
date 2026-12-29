# Serin for Home Assistant

A native Home Assistant integration for Serin heat pump controllers, and the
contract it talks to them through.

For a normal installation, use the [latest release](https://github.com/Serin-Labs/serin-homeassistant/releases/latest).
Home Assistant installs the [aioserin client](https://pypi.org/project/aioserin/)
automatically. For development, use the local library under
`packages/aioserin` as described in [Checks](#checks).

The [integration guide](docs/integration.md) describes setup and use. This
repository also holds the contract every Serin firmware serves to
integrations (the **Common API**), example documents, a mock controller, a
conformance suite, and the client library `aioserin`.

## Layout

| Path | What it holds |
|---|---|
| `contract/` | The Common API, version 1: the text a firmware is built from, and JSON Schemas of its documents and messages |
| `fixtures/` | Example controllers, invented: a hub with many zones, and a one-unit controller |
| `src/serin_mock/` | A mock controller that serves the Common API from the fixtures over HTTP and WebSocket |
| `src/serin_conformance/` | A pytest suite that checks a host (the mock or a real controller) against the contract |
| `tests/` | Tests of the repository and of the mock; `tests/components/serin/` tests the integration |
| `packages/aioserin/` | `aioserin`, the async client library of the Common API: its own package, published to PyPI from a tag `aioserin-v<version>`. See `packages/aioserin/README.md` |
| `custom_components/serin/` | The Home Assistant integration (domain `serin`). Users' documentation: `docs/integration.md` |
| `docs/` | The integration's documentation for users |

The Marketplace installs the only folder under `custom_components/`.
`custom_components/serin/quality_scale.yaml` records the integration
against each rule of Home Assistant's quality scale.

## Checks

Python 3.14.

```sh
python3.14 -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.txt
pip install --no-deps -e .
pip install --no-deps -e packages/aioserin

ruff check .
ruff format --check .
mypy
pytest
(cd packages/aioserin && mypy && pytest --cov=aioserin --cov-fail-under=95)
```

The integration's checks need Home Assistant's test plugin, in an
environment of their own (it pins its own versions):

```sh
python3.14 -m venv .venv-ha
. .venv-ha/bin/activate
pip install -r requirements-ha.txt
pip install --no-deps -e . -e packages/aioserin

mypy custom_components/serin $(git ls-files 'tests/components/*.py')
pytest -c tests/components/pytest.ini --rootdir . tests/components \
  --cov=custom_components.serin --cov-report=term-missing --cov-fail-under=100
```

These are the steps of `.github/workflows/ci.yml`, which runs them on every
pull request and every push to `main`; it also runs the integration's tests
on the oldest Home Assistant release `hacs.json` names, and Home Assistant's
own validation (hassfest) and the Marketplace's (HACS). `pytest` includes a run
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
