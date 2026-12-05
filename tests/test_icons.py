"""icons.json and the entity translation keys must stay in step."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

_PKG = Path(__file__).resolve().parent.parent / "custom_components" / "anthemav_serial"
_ICONS = json.loads((_PKG / "icons.json").read_text())["entity"]
_NAMES = json.loads((_PKG / "translations" / "en.json").read_text())["entity"]


@pytest.mark.parametrize("platform", ["number", "select", "switch"])
def test_every_entity_has_an_icon(platform):
    assert set(_ICONS[platform]) == set(_NAMES[platform])


def test_icons_name_only_known_platforms():
    assert set(_ICONS) <= set(_NAMES)
