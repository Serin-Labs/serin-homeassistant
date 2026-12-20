"""The repository's own layout rules: what the Home Assistant Marketplace and
the Apache-2.0 licence ask of it."""

import json
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_hacs_json_names_the_integration_and_minimum_version() -> None:
    hacs = json.loads((ROOT / "hacs.json").read_text(encoding="utf-8"))
    assert hacs["name"] == "Serin"
    # The integration uses UpdateFailedUnreachable and the per-entry device
    # registry lookups, both new in 2026.12; CI tests it on 2026.12.0.
    assert hacs["homeassistant"] == "2026.12.0"
    # The integration lives in custom_components/serin/, not at the root.
    assert "content_in_root" not in hacs


def test_licence_is_apache_2() -> None:
    text = (ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "Apache License" in text
    assert "Version 2.0, January 2004" in text


def test_python_is_3_14() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["project"]["requires-python"] == ">=3.14"
    assert project["project"]["license"] == "Apache-2.0"


def test_integration_folder_is_complete() -> None:
    # The Marketplace installs the first folder under custom_components/; it
    # is the only one, and it carries a manifest with a version.
    folders = [
        p.name
        for p in (ROOT / "custom_components").iterdir()
        if p.is_dir() and not p.name.startswith(("_", "."))
    ]
    assert folders == ["serin"]
    folder = ROOT / "custom_components" / "serin"
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["domain"] == "serin"
    assert manifest["version"]
