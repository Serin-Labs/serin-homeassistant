"""The integration's requirement fits the Home Assistant it runs in."""

import json
from importlib.metadata import metadata, version
from pathlib import Path

from packaging.specifiers import SpecifierSet
from packaging.version import Version

MANIFEST = Path(__file__).parents[3] / "custom_components" / "serin" / "manifest.json"


def test_aioserin_admits_every_python_home_assistant_supports() -> None:
    """aioserin's ``requires-python`` must admit each Python version that the
    installed Home Assistant accepts. Home Assistant states a lower bound
    only, so its lowest version and every later minor version up to the
    newest one released must be admitted, and aioserin may state no upper
    bound."""
    home_assistant = SpecifierSet(metadata("homeassistant")["Requires-Python"])
    aioserin = SpecifierSet(metadata("aioserin")["Requires-Python"])
    lower = [Version(s.version) for s in home_assistant if s.operator in (">=", ">")]
    assert lower, f"Home Assistant states no lower bound: {home_assistant}"
    assert not [s for s in aioserin if s.operator in ("<", "<=", "==", "~=", "!=")], aioserin
    floor = max(lower)
    for candidate in (
        floor,
        Version(f"{floor.major}.{floor.minor}.{floor.micro + 1}"),
        Version(f"{floor.major}.{floor.minor + 1}.0"),
    ):
        if candidate in home_assistant:
            assert candidate in aioserin, f"aioserin {aioserin} refuses Python {candidate}"


def test_manifest_names_the_installed_aioserin() -> None:
    """The manifest's pin is the version these tests ran against."""
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    assert manifest["requirements"] == [f"aioserin=={version('aioserin')}"]
