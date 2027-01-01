"""Secrets are hidden while typing, and what we import is declared.

Both from the HACS review (hacs/default#14889): the SIP password was a plain
text field, readable by anyone looking at the screen, and dnspython was used
without being a requirement, so it was there only when another integration had
pulled it in."""
from __future__ import annotations

import ast
import asyncio
import importlib
import json
import sys
import types
from pathlib import Path

import pytest

COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "vimar_intercom"

# Import name -> name on PyPI, for what the manifest must list.
DECLARED = {"Crypto": "pycryptodome", "dns": "dnspython", "pyhap": "HAP-python",
            "pyqrcode": "PyQRCode", "base36": "base36"}
# Requirements of Home Assistant itself: always installed.
CORE = {"homeassistant", "voluptuous", "aiohttp", "requests", "cryptography"}


@pytest.fixture
def cf(monkeypatch):
    module = importlib.import_module("custom_components.vimar_intercom.config_flow")
    # A schema that stays a plain dict, to read the fields back.
    monkeypatch.setattr(module, "vol", types.SimpleNamespace(
        Schema=lambda fields: fields, Required=lambda key, **_kw: key, Optional=lambda key, **_kw: key))
    return module


@pytest.mark.parametrize("step, field", [
    ("manual", "sip_password"), ("qr", "qr_text"), ("reconfigure", "qr_text")])
def test_a_secret_is_hidden_while_typing(cf, step, field):
    flow = cf.VimarIntercomConfigFlow()
    flow.async_show_form = lambda **kw: kw
    flow._get_reconfigure_entry = lambda: None
    form = asyncio.run(getattr(flow, f"async_step_{step}")())
    shown = form["data_schema"][field]
    assert getattr(shown, "config", {}).get("type") == "password"


def test_every_third_party_import_is_a_requirement():
    """Ours or Home Assistant's own: a library that only another integration
    installs is missing on some systems."""
    requirements = json.loads((COMPONENT / "manifest.json").read_text(encoding="utf-8"))["requirements"]
    names = {r.split(">=")[0] for r in requirements}
    imported = set()
    for path in COMPONENT.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                imported |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and not node.level:
                imported.add(node.module.split(".")[0])
    third_party = imported - set(sys.stdlib_module_names) - CORE
    assert third_party <= DECLARED.keys(), "a new library: add it to the manifest and here"
    assert {DECLARED[m] for m in third_party} <= names
