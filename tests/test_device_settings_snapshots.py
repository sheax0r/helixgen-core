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
from helixgen.device.client import PropertyUnavailable
from helixgen.device import settings as S


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("HELIXGEN_HELIX_IP", "10.0.0.99")
    monkeypatch.setenv("HELIXGEN_SETTINGS_SNAPSHOTS", str(tmp_path))
    # keep the advisory `globals` lock restore takes out of the real ~/.helixgen
    monkeypatch.setenv("HELIXGEN_HOME", str(tmp_path / "home"))


def _write_snap(tmp_path, name, keys):
    (tmp_path / f"{name}.json").write_text(json.dumps({
        "serial": "SN1", "firmware": "1.4.1",
        "captured": "2026-12-06T00:00:00+00:00",
        "keys": {k: {"value": v, "display": str(v)} for k, v in keys.items()},
    }))


def _pdef(key):
    return S.PropertyDef(key=key, name=f"name:{key}", short="", type="f",
                         vmin=-120.0, vmax=0.0, default=0.0, enum=[], units=0,
                         id=None)


class FakeDev:
    """A fake HelixClient: canned property values, recorded writes."""

    def __init__(self, values=None, undefined=(), reject=(), lost=()):
        self._values = dict(values or {})
        self._undefined = set(undefined)   # firmware-undefined -> PropertyUnavailable
        self._reject = set(reject)         # device NAKs the write (set_property False)
        self._lost = set(lost)             # transport drop -> HelixError, socket stays live
        self.writes = []
        self.sock = object()               # the real client keeps a live socket on drop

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
            raise PropertyUnavailable(f"{key} not defined on this firmware")
        if key in self._lost:
            raise HelixError("device connection lost after reconnect attempts")
        return _pdef(key)

    def get_property(self, key):
        if key in self._undefined:
            raise PropertyUnavailable(f"{key} not defined on this firmware")
        if key in self._lost:
            raise HelixError("device connection lost after reconnect attempts")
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


# ----------------------------------------------------------------- restore

Q = "global.out.level.qtr"
X = "global.out.level.xlr"
S_ = "global.out.level.spdif"


def test_restore_writes_only_differing_keys(monkeypatch, tmp_path):
    _write_snap(tmp_path, "levels", {Q: -3.0, X: 0.0, S_: -1.5})
    fake = FakeDev({Q: -6.0, X: 0.0, S_: -1.5})  # only qtr differs
    _patch(monkeypatch, fake)
    r = _run("device", "settings", "restore", "levels")
    assert r.exit_code == 0, r.output
    assert fake.writes == [(Q, "f", -3.0)]
    assert "1" in r.output  # one changed


def test_restore_dry_run_writes_nothing(monkeypatch, tmp_path):
    _write_snap(tmp_path, "levels", {Q: -3.0})
    fake = FakeDev({Q: -6.0})
    _patch(monkeypatch, fake)
    r = _run("device", "settings", "restore", "levels", "--dry-run")
    assert r.exit_code == 0, r.output
    assert fake.writes == []
    assert Q in r.output


def test_restore_only_subset(monkeypatch, tmp_path):
    _write_snap(tmp_path, "levels", {Q: -3.0, X: -2.0})
    fake = FakeDev({Q: -6.0, X: -6.0})  # both differ
    _patch(monkeypatch, fake)
    r = _run("device", "settings", "restore", "levels", "--only", Q)
    assert r.exit_code == 0, r.output
    assert fake.writes == [(Q, "f", -3.0)]  # xlr not touched


def test_restore_only_unknown_key_errors(monkeypatch, tmp_path):
    _write_snap(tmp_path, "levels", {Q: -3.0})
    fake = FakeDev({Q: -6.0})
    _patch(monkeypatch, fake)
    r = _run("device", "settings", "restore", "levels", "--only", "global.nope")
    assert r.exit_code != 0
    assert "global.nope" in r.output
    assert fake.writes == []


def test_restore_firmware_undefined_key_skipped(monkeypatch, tmp_path):
    _write_snap(tmp_path, "levels", {Q: -3.0, X: 0.0})
    fake = FakeDev({Q: -6.0}, undefined=[X])
    _patch(monkeypatch, fake)
    r = _run("device", "settings", "restore", "levels")
    assert r.exit_code == 0, r.output
    assert fake.writes == [(Q, "f", -3.0)]
    assert X in r.output  # warned on the skip


def test_restore_missing_snapshot_errors(monkeypatch, tmp_path):
    _patch(monkeypatch, FakeDev({}))
    r = _run("device", "settings", "restore", "ghost")
    assert r.exit_code != 0
    assert "ghost" in r.output


def test_restore_write_rejected_is_per_key_error(monkeypatch, tmp_path):
    _write_snap(tmp_path, "levels", {Q: -3.0, S_: -1.5})
    fake = FakeDev({Q: -6.0, S_: -6.0}, reject=[Q])  # both differ, qtr rejected
    _patch(monkeypatch, fake)
    r = _run("device", "settings", "restore", "levels")
    assert r.exit_code != 0  # a rejected write is a real error
    assert (S_, "f", -1.5) in fake.writes  # the other key still applied
    assert Q in r.output


def test_restore_all_match_writes_nothing(monkeypatch, tmp_path):
    _write_snap(tmp_path, "levels", {Q: -3.0})
    fake = FakeDev({Q: -3.0})  # already matches
    _patch(monkeypatch, fake)
    r = _run("device", "settings", "restore", "levels")
    assert r.exit_code == 0, r.output
    assert fake.writes == []


def test_restore_reports_incomplete_on_lost_connection(monkeypatch, tmp_path):
    _write_snap(tmp_path, "levels", {Q: -3.0, X: -2.0, S_: -1.5})
    # the real client raises HelixError (socket still live) when reconnect is
    # exhausted mid-restore — distinct from a firmware-undefined PropertyUnavailable
    fake = FakeDev({Q: -6.0, X: -6.0, S_: -6.0}, lost=[X])
    _patch(monkeypatch, fake)
    r = _run("device", "settings", "restore", "levels")
    # a half-done restore (a mutation) must be loud: nonzero + a clear note
    assert r.exit_code != 0
    assert "connection" in r.output.lower() or "incomplete" in r.output.lower()
    assert fake.writes == [(Q, "f", -3.0)]  # only the first target was applied


def test_restore_help_carries_contract():
    out = _run("device", "settings", "restore", "--help").output
    assert "dry-run" in out and "--only" in out
