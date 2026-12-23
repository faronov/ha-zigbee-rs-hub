"""strings.json, translations/en.json and translations/ru.json stay complete and in sync."""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

import pytest
import yaml

from custom_components.zigbee_rs_hub import const
import homeassistant
from homeassistant.const import MAJOR_VERSION, MINOR_VERSION

COMPONENT = Path(__file__).parent.parent / "custom_components" / "zigbee_rs_hub"
STRINGS = json.loads((COMPONENT / "strings.json").read_text(encoding="utf-8"))
EN = json.loads((COMPONENT / "translations" / "en.json").read_text(encoding="utf-8"))
RU = json.loads((COMPONENT / "translations" / "ru.json").read_text(encoding="utf-8"))
# HA's common strings, what `[%key:common::…%]` references in strings.json name.
COMMON = json.loads((Path(homeassistant.__file__).parent / "strings.json").read_text("utf-8"))

REFERENCE = re.compile(r"\[%key:([a-z0-9_:]+)%\]")
PLACEHOLDER = re.compile(r"\{[^{}]*\}")
HTML = re.compile(r"</?[a-zA-Z][^>]*>")


def flatten(data: dict[str, Any], prefix: str = "") -> dict[str, str]:
    """`{"a": {"b": "x"}}` as `{"a.b": "x"}`."""
    out: dict[str, str] = {}
    for key, value in data.items():
        if isinstance(value, dict):
            out.update(flatten(value, f"{prefix}{key}."))
        else:
            out[f"{prefix}{key}"] = value
    return out


def resolve(text: str) -> str:
    """The English text of a strings.json value, its references to HA's common strings resolved."""

    def lookup(match: re.Match[str]) -> str:
        node: Any = COMMON
        parts = match.group(1).split("::")
        assert parts[0] == "common", f"only common references are resolved: {match.group(0)}"
        for part in parts:
            node = node[part]
        return node

    return REFERENCE.sub(lookup, text)


FLAT_STRINGS = flatten(STRINGS)
FLAT_EN = flatten(EN)
FLAT_RU = flatten(RU)


@pytest.mark.skipif(
    (MAJOR_VERSION, MINOR_VERSION) < (2026, 10), reason="HA worded its common strings differently"
)
def test_en_is_strings_resolved() -> None:
    """translations/en.json is strings.json with HA's common references resolved."""
    assert FLAT_EN.keys() == FLAT_STRINGS.keys()
    for key, text in FLAT_STRINGS.items():
        assert FLAT_EN[key] == resolve(text), f"{key}: en.json is strings.json resolved"


def test_ru_has_the_keys_of_en() -> None:
    """Every English string has a Russian one and nothing else is there."""
    assert sorted(FLAT_RU.keys() - FLAT_EN.keys()) == []
    assert sorted(FLAT_EN.keys() - FLAT_RU.keys()) == []


@pytest.mark.parametrize(("name", "flat"), [("en", FLAT_EN), ("ru", FLAT_RU)])
def test_translation_values(name: str, flat: dict[str, str]) -> None:
    """Non-empty plain strings: no unresolved references, no HTML."""
    for key, text in flat.items():
        assert isinstance(text, str), f"{name}: {key}"
        assert text.strip(), f"{name}: {key} is empty"
        assert "[%key:" not in text, f"{name}: {key} has an unresolved reference"
        assert not HTML.search(text), f"{name}: {key} has HTML"


def test_ru_keeps_the_placeholders() -> None:
    """A translation keeps every `{placeholder}` of the English string, and adds none."""
    for key, text in FLAT_EN.items():
        assert sorted(PLACEHOLDER.findall(FLAT_RU[key])) == sorted(PLACEHOLDER.findall(text)), key


def test_services_are_translated() -> None:
    """Every action and field of services.yaml has a name and description, and only those."""
    services = yaml.safe_load((COMPONENT / "services.yaml").read_text(encoding="utf-8"))
    assert services.keys() == STRINGS["services"].keys()
    for service, spec in services.items():
        strings = STRINGS["services"][service]
        assert strings["name"] and strings["description"], service
        fields = (spec or {}).get("fields") or {}
        assert fields.keys() == strings.get("fields", {}).keys(), service
        for field, field_spec in fields.items():
            assert strings["fields"][field]["name"], f"{service}.{field}"
            assert strings["fields"][field]["description"], f"{service}.{field}"
            select = ((field_spec or {}).get("selector") or {}).get("select") or {}
            if key := select.get("translation_key"):
                options = STRINGS["selector"][key]["options"]
                assert set(options) == set(select["options"]), f"{service}.{field}"


def test_translation_keys_of_the_code_exist() -> None:
    """Literal translation keys in the code (exceptions, issues, entities) are in strings.json."""
    issues = set(STRINGS["issues"])
    exceptions = set(STRINGS["exceptions"])
    entities = {key for platform in STRINGS["entity"].values() for key in platform}
    keys: set[str] = set()
    issue_constants: set[str] = set()
    entity_keys: set[str] = set()
    for source in COMPONENT.glob("*.py"):
        text = source.read_text(encoding="utf-8")
        keys.update(re.findall(r"\btranslation_key=\"(\w+)\"", text))
        issue_constants.update(re.findall(r"^ISSUE_\w+ = \"(\w+)\"", text, re.MULTILINE))
        entity_keys.update(re.findall(r"_attr_translation_key = \"(\w+)\"", text))
    assert keys, "no translation keys found: the pattern is stale"
    assert sorted(keys - issues - exceptions) == []
    assert sorted(issue_constants - issues) == []
    assert sorted(entity_keys - entities) == []
    for platform, key in const.TRANSLATED_KEYS:
        assert key in STRINGS["entity"][platform], f"{platform}.{key}"
