"""CLI tests for `device settings save` / `device settings restore` — the
output-level settings snapshots. No real device: `helixgen.device.HelixClient`
is monkeypatched with a fake whose property reads/writes are canned.

Spec: docs/superpowers/specs/2026-12-04-output-level-settings-snapshots-design.md
"""
import json

import pytest
from click.testing import CliRunner

from helixgen.cli import cli
from helixgen.device import HelixError
from helixgen.device import settings as S


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("HELIXGEN_HELIX_IP", "10.0.0.99")
    monkeypatch.setenv("HELIXGEN_SETTINGS_SNAPSHOTS", str(tmp_path))


def _pdef(key):
    return S.PropertyDef(key=key, name=f"name:{key}", short="", type="f",
                         vmin=-120.0, vmax=0.0, default=0.0, enum=[], units=0,
                         id=None)


class FakeDev:
    """A fake HelixClient: canned property values, recorded writes."""

    def __init__(self, values=None, undefined=(), reject=()):
        self._values = dict(values or {})
        self._undefined = set(undefined)
        self._reject = set(reject)
        self.writes = []
        self.sock = object()

    def __call__(self, *a, **k):  # HelixClient(ip, port) -> self
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def product_info(self):
        return {"serial": "SN1", "firmware": "1.4.1"}

    def get_property_def(self, key):
        if key in self._undefined:
            raise HelixError(f"{key} not defined on this device's firmware")
        return _pdef(key)

    def get_property(self, key):
        if key in self._undefined:
            raise HelixError(f"{key} not defined on this device's firmware")
        return S.PropertyValue(key=key, type="f", value=self._values[key])

    def set_property(self, key, typ, value):
        self.writes.append((key, typ, value))
        if key in self._reject:
            return False
        self._values[key] = value
        return True


def _patch(monkeypatch, fake):
    import helixgen.device as device_mod
    monkeypatch.setattr(device_mod, "HelixClient", fake)


def _run(*args):
    return CliRunner().invoke(cli, list(args))


# ---------------------------------------------------------------- constant

def test_output_level_keys_are_real_catalog_keys():
    # Guards the constant against a typo: every default key must exist in the
    # shipped Global-Settings catalog.
    assert set(S.OUTPUT_LEVEL_KEYS) <= set(S.all_keys())
    assert S.OUTPUT_LEVEL_KEYS == [
        "global.out.level.qtr", "global.out.level.xlr", "global.out.level.spdif"]


# -------------------------------------------------------------------- save

def test_save_default_captures_output_levels(monkeypatch, tmp_path):
    _patch(monkeypatch, FakeDev({"global.out.level.qtr": -3.0,
                                 "global.out.level.xlr": 0.0,
                                 "global.out.level.spdif": -1.5}))
    r = _run("device", "settings", "save", "levels")
    assert r.exit_code == 0, r.output
    data = json.loads((tmp_path / "levels.json").read_text())
    assert set(data["keys"]) == set(S.OUTPUT_LEVEL_KEYS)
    assert data["serial"] == "SN1" and data["firmware"] == "1.4.1"
    assert "captured" in data
    assert data["keys"]["global.out.level.qtr"]["value"] == -3.0


def test_save_keys_flag_overrides_default(monkeypatch, tmp_path):
    _patch(monkeypatch, FakeDev({"global.tuner.type": 1}))
    r = _run("device", "settings", "save", "x", "--keys", "global.tuner.type")
    assert r.exit_code == 0, r.output
    assert set(json.loads((tmp_path / "x.json").read_text())["keys"]) == {
        "global.tuner.type"}


def test_save_help_carries_contract():
    # the agent-facing contract must stay in --help
    out = _run("device", "settings", "save", "--help").output
    assert "output level" in out and "skipped" in out


def test_save_unreadable_key_does_not_abort(monkeypatch, tmp_path):
    _patch(monkeypatch, FakeDev(
        {"global.out.level.qtr": -3.0, "global.out.level.spdif": -1.5},
        undefined=["global.out.level.xlr"]))
    r = _run("device", "settings", "save", "levels")
    assert r.exit_code == 0, r.output
    data = json.loads((tmp_path / "levels.json").read_text())
    assert set(data["keys"]) == {"global.out.level.qtr", "global.out.level.spdif"}
    assert "global.out.level.xlr" in r.output  # warned on the skip
