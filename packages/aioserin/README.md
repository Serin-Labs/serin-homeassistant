# aioserin

The asynchronous Python client library for the Serin Common API. Not written
yet: this folder is its place in the repository.

When it is written:

- It is its own package with its own `pyproject.toml` here, built from this
  folder and published to PyPI from a public CI pipeline, with each PyPI
  version matching a tag of this repository (`aioserin-v<version>`).
- It is typed and ships `py.typed`.
- It takes an `aiohttp.ClientSession` and a host from its caller.
- Its tests run against the mock controller in `src/serin_mock/` and the
  fixtures in `fixtures/`.
- The integration in `custom_components/serin/` reaches it only through an
  exact `==` pin in its `manifest.json` `requirements`, never by an import
  from outside its own folder.
