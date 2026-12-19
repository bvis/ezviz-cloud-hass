"""Guards that keep version, supported-HA and translation declarations in sync."""

from __future__ import annotations

import importlib
import json
import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
COMPONENT = ROOT / "custom_components" / "ezviz_cloud"
PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())


def _keys(data: dict, prefix: str = "") -> set[str]:
    keys: set[str] = set()
    for key, value in data.items():
        keys.add(prefix + key)
        if isinstance(value, dict):
            keys |= _keys(value, f"{prefix}{key}.")
    return keys


def test_pyproject_version_matches_manifest() -> None:
    manifest = json.loads((COMPONENT / "manifest.json").read_text())
    assert PYPROJECT["project"]["version"] == manifest["version"]


def test_hacs_minimum_matches_dev_floor() -> None:
    hacs = json.loads((ROOT / "hacs.json").read_text())["homeassistant"]
    floors = [
        m.group(1)
        for dep in PYPROJECT["project"]["optional-dependencies"]["dev"]
        if (m := re.fullmatch(r"homeassistant>=(\S+)", dep))
    ]
    assert floors == [hacs]


@pytest.mark.parametrize(
    "locale", sorted(p.stem for p in (COMPONENT / "translations").glob("*.json"))
)
def test_translation_keys_match_strings(locale: str) -> None:
    source = _keys(json.loads((COMPONENT / "strings.json").read_text()))
    target = _keys(json.loads((COMPONENT / "translations" / f"{locale}.json").read_text()))
    assert source == target


CARD = (COMPONENT / "frontend" / "ezviz-cloud-live-card.js").read_text()
CARD_STRINGS: dict[str, dict[str, str]] = json.loads(
    re.search(r"/\* translations \*/(.*?)/\* end translations \*/", CARD, re.S).group(1)  # type: ignore[union-attr]
)


def test_card_speaks_the_integration_languages() -> None:
    integration = {p.stem for p in (COMPONENT / "translations").glob("*.json")}
    assert set(CARD_STRINGS) == integration


def test_card_keeps_the_player_quiet() -> None:
    # At its default level the player prints its options, code included, to the console.
    assert "loggerOptions:{level:'WARN'}" in CARD


@pytest.mark.parametrize("lang", sorted(CARD_STRINGS))
def test_card_translations_are_complete(lang: str) -> None:
    english = CARD_STRINGS["en"]
    assert set(CARD_STRINGS[lang]) == set(english)
    for key, text in CARD_STRINGS[lang].items():
        assert re.findall(r"\{\w+\}", text) == re.findall(r"\{\w+\}", english[key]), key


def test_card_uses_exactly_its_keys() -> None:
    used = set(re.findall(r'\bt\(\w+(?:\._lang)?, "(\w+)"', CARD))
    used |= set(re.findall(r"(?:key|errorKey):[\"'](\w+)", CARD))
    used |= {f"label_{n}" for n in re.findall(r'\{ name: "(\w+)"', CARD)}
    used |= set(re.findall(r'_showProgress\(\d+, "(\w+)"', CARD))
    used |= set(re.findall(r'^\s+\[/.+/i, "(\w+)"\],$', CARD, re.M))
    assert used == set(CARD_STRINGS["en"])


async def test_capture_blueprint_is_a_valid_automation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from homeassistant import core
    from homeassistant.components.automation.config import (
        AUTOMATION_BLUEPRINT_SCHEMA,
        PLATFORM_SCHEMA,
    )
    from homeassistant.components.blueprint.models import Blueprint, BlueprintInputs
    from homeassistant.util.yaml import load_yaml_dict

    path = ROOT / "blueprints/automation/ezviz_cloud/capture_photo.yaml"
    blueprint = Blueprint(
        load_yaml_dict(str(path)),
        expected_domain="automation",
        schema=AUTOMATION_BLUEPRINT_SCHEMA,
    )
    instance = BlueprintInputs(
        blueprint,
        {
            "use_blueprint": {
                "path": "capture_photo.yaml",
                "input": {
                    "trigger_entity": "binary_sensor.doorbell",
                    "capture_button": "button.door_capture_photo",
                },
            }
        },
    )
    # Template checks need a running hass; a bare instance is enough.
    monkeypatch.setattr(core._hass, "hass", core.HomeAssistant(str(tmp_path)))
    substituted = instance.async_substitute()
    assert substituted["variables"]["trigger_state"] == "on"
    assert substituted["variables"]["live_camera"] == ""
    config = PLATFORM_SCHEMA(substituted)
    # The live-view notification goes first, then the capture, then the photo one.
    live, press, photo = config["actions"]
    assert press["target"]["entity_id"] == ["button.door_capture_photo"]
    assert live["then"][0]["data"]["data"]["entity_id"].template == "{{ live_camera }}"
    assert "image" in photo["then"][0]["data"]["data"].template


@pytest.mark.parametrize("platform", ["button", "camera", "number", "select", "sensor"])
def test_platforms_set_parallel_updates(platform: str) -> None:
    module = importlib.import_module(f"custom_components.ezviz_cloud.{platform}")
    assert module.PARALLEL_UPDATES == 0


def test_card_loads_the_bundled_player_version() -> None:
    from custom_components.ezviz_cloud.const import PLAYER_URL

    bundled = json.loads((COMPONENT / "frontend" / "ezuikit" / "package.json").read_text())
    assert f'const EZUIKIT_BASE = "{PLAYER_URL}";' in CARD
    assert PLAYER_URL.endswith(f"/{bundled['version']}")
    assert "https://" not in CARD.split("/* translations */")[0]
