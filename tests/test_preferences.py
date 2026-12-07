"""Tests for helixgen.preferences: load/env-precedence/scaffold."""
import datetime
import json
import sys
from pathlib import Path

import pytest

from helixgen.preferences import (
    ConnectRetry,
    Instrument,
    Preferences,
    PreferencesError,
    default_prefs_path,
    load_preferences,
    scaffold_default,
)


# ---------------------------------------------------------------------------
# connect_retry (flaky-LAN connect backoff)
# ---------------------------------------------------------------------------


def test_connect_retry_defaults(tmp_path, monkeypatch):
    for k in ("HELIXGEN_CONNECT_RETRY_ATTEMPTS", "HELIXGEN_CONNECT_RETRY_BASE_DELAY",
              "HELIXGEN_CONNECT_RETRY_MAX_DELAY"):
        monkeypatch.delenv(k, raising=False)
    prefs = load_preferences(tmp_path / "none.json")
    assert prefs.connect_retry == ConnectRetry(attempts=4, base_delay=0.5, max_delay=4.0)


def test_connect_retry_from_file(tmp_path, monkeypatch):
    for k in ("HELIXGEN_CONNECT_RETRY_ATTEMPTS", "HELIXGEN_CONNECT_RETRY_BASE_DELAY",
              "HELIXGEN_CONNECT_RETRY_MAX_DELAY"):
        monkeypatch.delenv(k, raising=False)
    path = tmp_path / "preferences.json"
    path.write_text(json.dumps(
        {"connect_retry": {"attempts": 2, "base_delay": 1, "max_delay": 8}}))
    prefs = load_preferences(path)
    assert prefs.connect_retry == ConnectRetry(attempts=2, base_delay=1.0, max_delay=8.0)


def test_connect_retry_env_overrides_file(tmp_path, monkeypatch):
    path = tmp_path / "preferences.json"
    path.write_text(json.dumps({"connect_retry": {"attempts": 2}}))
    monkeypatch.setenv("HELIXGEN_CONNECT_RETRY_ATTEMPTS", "6")
    prefs = load_preferences(path)
    assert prefs.connect_retry.attempts == 6


def test_connect_retry_non_finite_file_falls_back(tmp_path, monkeypatch):
    """Infinity/NaN in the file (json.loads accepts those tokens) must fall
    back, not raise — int(round(inf)) would otherwise crash load_preferences
    and every unguarded caller of it."""
    for k in ("HELIXGEN_CONNECT_RETRY_ATTEMPTS", "HELIXGEN_CONNECT_RETRY_BASE_DELAY",
              "HELIXGEN_CONNECT_RETRY_MAX_DELAY"):
        monkeypatch.delenv(k, raising=False)
    path = tmp_path / "preferences.json"
    path.write_text('{"connect_retry": {"attempts": Infinity, '
                    '"base_delay": NaN, "max_delay": Infinity}}')
    prefs = load_preferences(path)  # must not raise
    assert prefs.connect_retry == ConnectRetry(attempts=4, base_delay=0.5, max_delay=4.0)


def test_connect_retry_non_finite_env_falls_back(tmp_path, monkeypatch):
    monkeypatch.setenv("HELIXGEN_CONNECT_RETRY_ATTEMPTS", "inf")
    monkeypatch.setenv("HELIXGEN_CONNECT_RETRY_MAX_DELAY", "inf")
    prefs = load_preferences(tmp_path / "none.json")  # must not raise
    assert prefs.connect_retry.attempts == 4
    assert prefs.connect_retry.max_delay == 4.0


def test_connect_retry_garbage_falls_back(tmp_path, monkeypatch):
    for k in ("HELIXGEN_CONNECT_RETRY_ATTEMPTS", "HELIXGEN_CONNECT_RETRY_BASE_DELAY",
              "HELIXGEN_CONNECT_RETRY_MAX_DELAY"):
        monkeypatch.delenv(k, raising=False)
    path = tmp_path / "preferences.json"
    path.write_text(json.dumps(
        {"connect_retry": {"attempts": "-3", "base_delay": "abc"}}))
    prefs = load_preferences(path)  # must not raise
    assert prefs.connect_retry.attempts == 4
    assert prefs.connect_retry.base_delay == 0.5


# ---------------------------------------------------------------------------
# default_prefs_path
# ---------------------------------------------------------------------------


def test_default_prefs_path_uses_home(monkeypatch):
    monkeypatch.delenv("HELIXGEN_PREFS", raising=False)
    monkeypatch.delenv("HELIXGEN_HOME", raising=False)
    monkeypatch.setenv("HOME", "/tmp/fake-home")
    assert default_prefs_path() == Path("/tmp/fake-home/.helixgen/preferences.json")


def test_default_prefs_path_honors_env_var(monkeypatch):
    monkeypatch.setenv("HELIXGEN_PREFS", "/custom/prefs.json")
    assert default_prefs_path() == Path("/custom/prefs.json")


def test_default_prefs_path_honors_helixgen_home(tmp_path, monkeypatch):
    # With $HELIXGEN_HOME set and no $HELIXGEN_PREFS, prefs resolve UNDER the
    # tmp home -- never the real ~/.helixgen (data-safety: `library migrate`
    # rewrites this file).
    monkeypatch.delenv("HELIXGEN_PREFS", raising=False)
    monkeypatch.setenv("HELIXGEN_HOME", str(tmp_path))
    assert default_prefs_path() == tmp_path / "preferences.json"


# ---------------------------------------------------------------------------
# load_preferences: defaults, no file
# ---------------------------------------------------------------------------


def test_load_defaults_when_no_file(tmp_path, monkeypatch):
    monkeypatch.delenv("HELIXGEN_PREFS", raising=False)
    for key in (
        "HELIXGEN_DEVICE_MODEL",
        "HELIXGEN_FAVOR_IRS",
        "HELIXGEN_REVEAL_IN_FINDER",
        "HELIXGEN_GUARD_PAID_IRS",
        "HELIXGEN_PRESET_DIR",
        "HELIXGEN_AUTHOR",
        "HELIXGEN_DEFAULT_GUITAR",
    ):
        monkeypatch.delenv(key, raising=False)

    missing = tmp_path / "does-not-exist.json"
    prefs = load_preferences(missing)

    assert prefs.schema_version == 1
    assert prefs.device_model is None
    assert prefs.favor_irs is False
    assert prefs.guard_paid_irs_in_git is True
    assert prefs.preset_output_dir is None
    assert prefs.author is None
    assert prefs.default_guitar is None
    assert prefs.instruments == []


def test_load_reveal_in_finder_platform_derived_default_darwin(tmp_path, monkeypatch):
    monkeypatch.delenv("HELIXGEN_REVEAL_IN_FINDER", raising=False)
    monkeypatch.setattr(sys, "platform", "darwin")
    missing = tmp_path / "does-not-exist.json"
    prefs = load_preferences(missing)
    assert prefs.reveal_in_finder is True


def test_load_reveal_in_finder_platform_derived_default_linux(tmp_path, monkeypatch):
    monkeypatch.delenv("HELIXGEN_REVEAL_IN_FINDER", raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    missing = tmp_path / "does-not-exist.json"
    prefs = load_preferences(missing)
    assert prefs.reveal_in_finder is False


# ---------------------------------------------------------------------------
# load_preferences: file values
# ---------------------------------------------------------------------------


def test_load_reads_file_values(tmp_path, monkeypatch):
    monkeypatch.delenv("HELIXGEN_FAVOR_IRS", raising=False)
    monkeypatch.delenv("HELIXGEN_DEVICE_MODEL", raising=False)
    path = tmp_path / "preferences.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "device": {"model": "Stadium XL"},
                "favor_irs": True,
                "reveal_in_finder": False,
                "guard_paid_irs_in_git": False,
                "preset_output_dir": "~/presets",
                "author": "mike",
                "instruments": [],
            }
        )
    )
    prefs = load_preferences(path)
    assert prefs.device_model == "Stadium XL"
    assert prefs.favor_irs is True
    assert prefs.reveal_in_finder is False
    assert prefs.guard_paid_irs_in_git is False
    assert prefs.preset_output_dir == "~/presets"
    assert prefs.author == "mike"


def test_load_reads_default_guitar(tmp_path, monkeypatch):
    monkeypatch.delenv("HELIXGEN_DEFAULT_GUITAR", raising=False)
    path = tmp_path / "preferences.json"
    path.write_text(json.dumps({"default_guitar": "Les Paul Jr"}))
    prefs = load_preferences(path)
    assert prefs.default_guitar == "Les Paul Jr"


def test_default_guitar_non_string_raises(tmp_path, monkeypatch):
    monkeypatch.delenv("HELIXGEN_DEFAULT_GUITAR", raising=False)
    path = tmp_path / "preferences.json"
    path.write_text(json.dumps({"default_guitar": 123}))
    with pytest.raises(PreferencesError):
        load_preferences(path)


def test_env_default_guitar_override(tmp_path, monkeypatch):
    monkeypatch.setenv("HELIXGEN_DEFAULT_GUITAR", "EC-1000")
    path = tmp_path / "preferences.json"
    path.write_text(json.dumps({"default_guitar": "Les Paul Jr"}))
    prefs = load_preferences(path)
    assert prefs.default_guitar == "EC-1000"


def test_default_guitar_in_scaffold(tmp_path):
    path = scaffold_default(tmp_path / "preferences.json")
    data = json.loads(path.read_text())
    assert data["default_guitar"] is None


def test_load_unknown_key_tolerated(tmp_path):
    path = tmp_path / "preferences.json"
    path.write_text(json.dumps({"schema_version": 1, "some_future_key": "x"}))
    prefs = load_preferences(path)
    assert prefs.schema_version == 1


# ---------------------------------------------------------------------------
# env override beats file
# ---------------------------------------------------------------------------


def test_env_override_beats_file(tmp_path, monkeypatch):
    path = tmp_path / "preferences.json"
    path.write_text(json.dumps({"favor_irs": False}))
    monkeypatch.setenv("HELIXGEN_FAVOR_IRS", "1")
    prefs = load_preferences(path)
    assert prefs.favor_irs is True


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("1", True),
        ("0", False),
        ("true", True),
        ("false", False),
        ("True", True),
        ("False", False),
        ("yes", True),
        ("no", False),
        ("YES", True),
        ("NO", False),
    ],
)
def test_env_bool_parsing_valid(tmp_path, monkeypatch, raw, expected):
    monkeypatch.setenv("HELIXGEN_FAVOR_IRS", raw)
    prefs = load_preferences(tmp_path / "missing.json")
    assert prefs.favor_irs is expected


def test_env_bool_parsing_typo_raises(tmp_path, monkeypatch):
    monkeypatch.setenv("HELIXGEN_FAVOR_IRS", "ture")
    with pytest.raises(PreferencesError):
        load_preferences(tmp_path / "missing.json")


def test_env_device_model_override(tmp_path, monkeypatch):
    monkeypatch.setenv("HELIXGEN_DEVICE_MODEL", "Stadium")
    prefs = load_preferences(tmp_path / "missing.json")
    assert prefs.device_model == "Stadium"


def test_env_author_override(tmp_path, monkeypatch):
    monkeypatch.setenv("HELIXGEN_AUTHOR", "env-author")
    path = tmp_path / "preferences.json"
    path.write_text(json.dumps({"author": "file-author"}))
    prefs = load_preferences(path)
    assert prefs.author == "env-author"


def test_env_preset_dir_override(tmp_path, monkeypatch):
    monkeypatch.setenv("HELIXGEN_PRESET_DIR", "/env/dir")
    prefs = load_preferences(tmp_path / "missing.json")
    assert prefs.preset_output_dir == "/env/dir"


# ---------------------------------------------------------------------------
# malformed JSON
# ---------------------------------------------------------------------------


def test_malformed_json_raises_clear_error(tmp_path):
    path = tmp_path / "preferences.json"
    path.write_text("{not valid json")
    with pytest.raises(PreferencesError) as exc_info:
        load_preferences(path)
    assert str(path) in str(exc_info.value)


def test_missing_explicit_helixgen_prefs_file_raises(tmp_path, monkeypatch):
    missing = tmp_path / "explicit-missing.json"
    monkeypatch.setenv("HELIXGEN_PREFS", str(missing))
    with pytest.raises(PreferencesError):
        load_preferences()


def test_missing_default_path_when_path_none_uses_defaults(tmp_path, monkeypatch):
    monkeypatch.delenv("HELIXGEN_PREFS", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    prefs = load_preferences()
    assert prefs.favor_irs is False


# ---------------------------------------------------------------------------
# scaffold_default
# ---------------------------------------------------------------------------


def test_scaffold_writes_default_file(tmp_path):
    path = tmp_path / "preferences.json"
    result = scaffold_default(path)
    assert result == path
    assert path.exists()
    data = json.loads(path.read_text())
    assert data["schema_version"] == 1
    assert "_comment" in data
    assert data["favor_irs"] is False
    assert data["instruments"] == []


def test_scaffold_is_idempotent(tmp_path):
    path = tmp_path / "preferences.json"
    scaffold_default(path)
    on_disk_first = path.read_text()
    result = scaffold_default(path)
    assert result == path
    assert path.read_text() == on_disk_first


def test_scaffold_leaves_no_tmp_file(tmp_path):
    path = tmp_path / "preferences.json"
    scaffold_default(path)
    leftovers = list(tmp_path.glob("*.tmp"))
    assert leftovers == []


def test_scaffold_default_path_honors_env(tmp_path, monkeypatch):
    monkeypatch.delenv("HELIXGEN_PREFS", raising=False)
    monkeypatch.delenv("HELIXGEN_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    result = scaffold_default()
    assert result == tmp_path / ".helixgen" / "preferences.json"
    assert result.exists()


# ---------------------------------------------------------------------------
# instruments round-trip
# ---------------------------------------------------------------------------


def test_instruments_round_trip(tmp_path):
    path = tmp_path / "preferences.json"
    path.write_text(
        json.dumps(
            {
                "instruments": [
                    {
                        "name": "Gibson Les Paul Junior",
                        "type": "guitar",
                        "pickups": "one bridge P-90",
                        "selector": "none",
                        "genres": ["punk", "garage"],
                        "notes": "breaks up early",
                    },
                    {
                        "name": "ESP LTD EC-1000",
                        "type": "guitar",
                        "pickups": "2 humbuckers",
                        "selector": "3-way",
                        "active": True,
                        "genres": ["modern metal"],
                    },
                ]
            }
        )
    )
    prefs = load_preferences(path)
    assert len(prefs.instruments) == 2
    assert isinstance(prefs.instruments[0], Instrument)
    assert prefs.instruments[0].name == "Gibson Les Paul Junior"
    assert prefs.instruments[0].type == "guitar"
    assert prefs.instruments[0].selector == "none"
    assert prefs.instruments[0].genres == ["punk", "garage"]
    assert prefs.instruments[0].notes == "breaks up early"
    assert prefs.instruments[1].active is True


def test_instruments_validates_list_of_objects(tmp_path):
    path = tmp_path / "preferences.json"
    path.write_text(json.dumps({"instruments": ["not-an-object"]}))
    with pytest.raises(PreferencesError):
        load_preferences(path)


def test_instruments_requires_name_and_type(tmp_path):
    path = tmp_path / "preferences.json"
    path.write_text(json.dumps({"instruments": [{"pickups": "no name here"}]}))
    with pytest.raises(PreferencesError):
        load_preferences(path)


def test_instruments_not_list_raises(tmp_path):
    path = tmp_path / "preferences.json"
    path.write_text(json.dumps({"instruments": "not-a-list"}))
    with pytest.raises(PreferencesError):
        load_preferences(path)


# ---------------------------------------------------------------------------
# $HELIXGEN_PREFS redirect
# ---------------------------------------------------------------------------


def test_helixgen_prefs_env_redirects_load(tmp_path, monkeypatch):
    custom = tmp_path / "somewhere" / "custom-prefs.json"
    custom.parent.mkdir()
    custom.write_text(json.dumps({"favor_irs": True}))
    monkeypatch.setenv("HELIXGEN_PREFS", str(custom))
    prefs = load_preferences()
    assert prefs.favor_irs is True


def test_helixgen_prefs_env_redirects_scaffold(tmp_path, monkeypatch):
    custom = tmp_path / "somewhere" / "custom-prefs.json"
    monkeypatch.setenv("HELIXGEN_PREFS", str(custom))
    result = scaffold_default()
    assert result == custom
    assert custom.exists()


# ---------------------------------------------------------------------------
# device.model validation
# ---------------------------------------------------------------------------


def test_device_model_invalid_enum_raises(tmp_path):
    path = tmp_path / "preferences.json"
    path.write_text(json.dumps({"device": {"model": "Not A Real Device"}}))
    with pytest.raises(PreferencesError):
        load_preferences(path)


def test_device_model_null_is_unset(tmp_path):
    path = tmp_path / "preferences.json"
    path.write_text(json.dumps({"device": {"model": None}}))
    prefs = load_preferences(path)
    assert prefs.device_model is None


@pytest.mark.parametrize(
    "raw",
    ["stadium_xl", "STADIUM XL", "stadium-xl", "Stadium XL"],
)
def test_device_model_xl_forms_normalize_to_display(tmp_path, raw):
    """Both canonical-token and display forms (any case/separator) load and normalize."""
    path = tmp_path / "preferences.json"
    path.write_text(json.dumps({"device": {"model": raw}}))
    prefs = load_preferences(path)
    assert prefs.device_model == "Stadium XL"


@pytest.mark.parametrize("raw", ["stadium", "Stadium"])
def test_device_model_base_forms_normalize_to_display(tmp_path, raw):
    path = tmp_path / "preferences.json"
    path.write_text(json.dumps({"device": {"model": raw}}))
    prefs = load_preferences(path)
    assert prefs.device_model == "Stadium"


def test_device_model_genuinely_invalid_still_raises(tmp_path):
    path = tmp_path / "preferences.json"
    path.write_text(json.dumps({"device": {"model": "helix_lt"}}))
    with pytest.raises(PreferencesError):
        load_preferences(path)


# ---------------------------------------------------------------------------
# volume-normalization opt-out keys
# ---------------------------------------------------------------------------


def test_volume_normalize_defaults_true(tmp_path):
    prefs = load_preferences(tmp_path / "nope.json")  # missing file -> defaults
    assert prefs.volume_normalize_snapshots is True
    assert prefs.volume_normalize_baseline is True


def test_volume_normalize_from_file(tmp_path):
    p = tmp_path / "preferences.json"
    p.write_text(json.dumps({
        "volume_normalize_snapshots": False,
        "volume_normalize_baseline": False,
    }))
    prefs = load_preferences(p)
    assert prefs.volume_normalize_snapshots is False
    assert prefs.volume_normalize_baseline is False


def test_volume_normalize_env_overrides_file(tmp_path, monkeypatch):
    p = tmp_path / "preferences.json"
    p.write_text(json.dumps({"volume_normalize_snapshots": True}))
    monkeypatch.setenv("HELIXGEN_VOLUME_NORMALIZE_SNAPSHOTS", "0")
    monkeypatch.delenv("HELIXGEN_VOLUME_NORMALIZE_BASELINE", raising=False)
    prefs = load_preferences(p)
    assert prefs.volume_normalize_snapshots is False   # env beat the file
    assert prefs.volume_normalize_baseline is True      # default


def test_volume_normalize_in_scaffold(tmp_path):
    path = scaffold_default(tmp_path / "preferences.json")
    data = json.loads(path.read_text())
    assert data["volume_normalize_snapshots"] is True
    assert data["volume_normalize_baseline"] is True


# ---------------------------------------------------------------------------
# git_commit_tones (#26 skill git-commit key)
# ---------------------------------------------------------------------------


def test_git_commit_tones_defaults_auto(tmp_path):
    prefs = load_preferences(tmp_path / "nope.json")  # missing file -> defaults
    assert prefs.git_commit_tones == "auto"


def test_git_commit_tones_in_scaffold(tmp_path):
    path = scaffold_default(tmp_path / "preferences.json")
    data = json.loads(path.read_text())
    assert data["git_commit_tones"] == "auto"


def test_git_commit_tones_null_is_unset(tmp_path):
    """JSON null (explicit "no override") defaults to "auto", matching the
    device.model: null-is-unset convention elsewhere in this module."""
    path = tmp_path / "preferences.json"
    path.write_text(json.dumps({"git_commit_tones": None}))
    prefs = load_preferences(path)
    assert prefs.git_commit_tones == "auto"


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("auto", "auto"),
        ("AUTO", "auto"),
        (True, "true"),
        (False, "false"),
        (1, "true"),
        (0, "false"),
        ("true", "true"),
        ("false", "false"),
        ("1", "true"),
        ("0", "false"),
        ("yes", "true"),
        ("no", "false"),
    ],
)
def test_git_commit_tones_from_file(tmp_path, raw, expected):
    path = tmp_path / "preferences.json"
    path.write_text(json.dumps({"git_commit_tones": raw}))
    prefs = load_preferences(path)
    assert prefs.git_commit_tones == expected


def test_git_commit_tones_invalid_value_raises(tmp_path):
    path = tmp_path / "preferences.json"
    path.write_text(json.dumps({"git_commit_tones": "sometimes"}))
    with pytest.raises(PreferencesError):
        load_preferences(path)


def test_git_commit_tones_out_of_range_int_raises(tmp_path):
    """Bare ints are accepted only as the boolean shorthand 1/0."""
    path = tmp_path / "preferences.json"
    path.write_text(json.dumps({"git_commit_tones": 123}))
    with pytest.raises(PreferencesError):
        load_preferences(path)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("auto", "auto"),
        ("true", "true"),
        ("false", "false"),
        ("1", "true"),
        ("0", "false"),
    ],
)
def test_env_git_commit_tones_override(tmp_path, monkeypatch, raw, expected):
    path = tmp_path / "preferences.json"
    path.write_text(json.dumps({"git_commit_tones": "false"}))
    monkeypatch.setenv("HELIXGEN_GIT_COMMIT_TONES", raw)
    prefs = load_preferences(path)
    assert prefs.git_commit_tones == expected


def test_env_git_commit_tones_invalid_raises(tmp_path, monkeypatch):
    monkeypatch.setenv("HELIXGEN_GIT_COMMIT_TONES", "sometimes")
    with pytest.raises(PreferencesError):
        load_preferences(tmp_path / "missing.json")


# ---------------------------------------------------------------------------
# deprecation warnings for retired keys (Task 11)
# ---------------------------------------------------------------------------


def test_deprecated_instruments_key_warns_on_stderr(tmp_path, capsys):
    prefs = tmp_path / "preferences.json"
    prefs.write_text(json.dumps({
        "schema_version": 1,
        "instruments": [{"name": "Les Paul Jr", "type": "guitar"}],
    }))
    p = load_preferences(prefs)
    # still parsed for back-compat
    assert len(p.instruments) == 1
    captured = capsys.readouterr()
    err = captured.err
    assert "instruments" in err and "deprecated" in err
    assert "library migrate" in err
    # deprecation notices go to STDERR only -- stdout must stay clean so a
    # sibling `--json` command's machine-readable output is never corrupted.
    assert captured.out == ""


def test_deprecated_preset_output_dir_warns_on_stderr(tmp_path, capsys):
    prefs = tmp_path / "preferences.json"
    prefs.write_text(json.dumps({
        "schema_version": 1, "preset_output_dir": "~/presets"}))
    load_preferences(prefs)
    captured = capsys.readouterr()
    err = captured.err
    assert "preset_output_dir" in err and "deprecated" in err
    # stdout stays clean (guards --json output from deprecation-notice corruption)
    assert captured.out == ""


def test_no_deprecation_warning_when_keys_absent_or_empty(tmp_path, capsys):
    prefs = tmp_path / "preferences.json"
    prefs.write_text(json.dumps({
        "schema_version": 1, "instruments": [], "preset_output_dir": None}))
    load_preferences(prefs)
    err = capsys.readouterr().err
    assert "deprecated" not in err


def test_deprecation_warning_fires_once_per_process_per_file(tmp_path, capsys):
    # 79g: one command run (e.g. `library migrate`) loads preferences several
    # times; the identical notice must not repeat for the same file.
    prefs = tmp_path / "preferences.json"
    prefs.write_text(json.dumps({
        "schema_version": 1,
        "instruments": [{"name": "Les Paul Jr", "type": "guitar"}],
    }))
    load_preferences(prefs)
    first = capsys.readouterr().err
    assert first.count("deprecated") == 1

    load_preferences(prefs)
    load_preferences(prefs)
    assert "deprecated" not in capsys.readouterr().err


def test_deprecation_warning_still_fires_for_a_different_file(tmp_path, capsys):
    # the once-per-process dedupe is keyed by (file, key): a DIFFERENT prefs
    # file still gets its own notice.
    a = tmp_path / "a" / "preferences.json"
    b = tmp_path / "b" / "preferences.json"
    for p in (a, b):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({
            "schema_version": 1, "preset_output_dir": "~/presets"}))
    load_preferences(a)
    assert "deprecated" in capsys.readouterr().err
    load_preferences(b)
    assert "deprecated" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# normalization block (he-xth / hc-2wn)
# ---------------------------------------------------------------------------


_NORMALIZE_ENV = (
    "HELIXGEN_NORMALIZE_MODE",
    "HELIXGEN_NORMALIZE_TARGET_DB",
    "HELIXGEN_NORMALIZE_SECONDS",
    "HELIXGEN_NORMALIZE_TOLERANCE_DB",
    "HELIXGEN_NORMALIZE_MEASURE_VIA",
    "HELIXGEN_NORMALIZE_CAPTURE_INPUT",
)


@pytest.fixture
def no_normalize_env(monkeypatch):
    for key in _NORMALIZE_ENV:
        monkeypatch.delenv(key, raising=False)


def test_normalization_absent_block_is_all_unset(tmp_path, no_normalize_env):
    # The whole point of the block being additive: an absent one must leave
    # every CLI default in force, so every field reads None (mode is the one
    # exception -- "play" needs no setup at all).
    prefs = load_preferences(tmp_path / "missing.json")
    n = prefs.normalization
    # `sample` is the default MODE, and it resolves to the packaged stimulus
    # even with nothing configured -- replaying a fixed loop is the normal
    # way to measure, not an upgrade you have to opt into.
    assert n.mode == "sample"
    assert n.resolved_stimulus().name == "helix-cal-loop.wav"
    assert n.target_db is None
    assert n.seconds is None
    assert n.tolerance_db is None
    assert n.measure_via is None
    assert n.capture_input is None
    assert n.target_source is None
    assert n.sample.path is None
    assert n.calibration.reference_input_db is None
    assert n.is_calibrated is False


def test_normalization_reads_the_full_block(tmp_path, no_normalize_env):
    p = tmp_path / "preferences.json"
    p.write_text(json.dumps({
        "schema_version": 1,
        "normalization": {
            "mode": "sample",
            "target_db": 17.5,
            "target_source": {"kind": "factory_preset",
                              "name": "Stadium Rock Rig",
                              "measured_total_db": 17.51,
                              "measured_on": "2026-07-29"},
            "seconds": 10,
            "tolerance_db": 1.0,
            "measure_via": "capture",
            "capture_input": "Helix Stadium XL",
            "sample": {"path": "/tmp/helix-cal-loop.wav", "loop_seconds": 5.0,
                       "playback_cmd": "play -q {path} repeat 9999",
                       "output_device": "External Headphones", "volume": 53},
            "calibration": {"reference_input_db": -31.0,
                            "reference_guitar": "esp-ltd-ec-1000",
                            "achieved_input_db": -30.72,
                            "calibrated_on": "2026-07-29"},
        },
    }))
    n = load_preferences(p).normalization
    assert n.mode == "sample"
    assert n.target_db == 17.5
    assert n.seconds == 10.0
    assert n.tolerance_db == 1.0
    assert n.measure_via == "capture"
    assert n.capture_input == "Helix Stadium XL"
    assert n.target_source["name"] == "Stadium Rock Rig"
    assert n.sample.loop_seconds == 5.0
    assert n.sample.volume == 53
    assert n.calibration.reference_input_db == -31.0
    assert n.calibration.reference_guitar == "esp-ltd-ec-1000"
    assert n.is_calibrated is True


def test_normalization_env_overrides_win_over_file(tmp_path, monkeypatch):
    p = tmp_path / "preferences.json"
    p.write_text(json.dumps({
        "schema_version": 1,
        "normalization": {"mode": "sample", "target_db": 17.5,
                          "measure_via": "meters"},
    }))
    monkeypatch.setenv("HELIXGEN_NORMALIZE_MODE", "play")
    monkeypatch.setenv("HELIXGEN_NORMALIZE_TARGET_DB", "12.0")
    monkeypatch.setenv("HELIXGEN_NORMALIZE_MEASURE_VIA", "capture")
    n = load_preferences(p).normalization
    assert n.mode == "play"
    assert n.target_db == 12.0
    assert n.measure_via == "capture"


def test_normalization_rejects_unknown_mode(tmp_path, no_normalize_env):
    p = tmp_path / "preferences.json"
    p.write_text(json.dumps({"normalization": {"mode": "whistling"}}))
    with pytest.raises(PreferencesError, match="normalization.mode"):
        load_preferences(p)


def test_normalization_rejects_unknown_measure_via(tmp_path, no_normalize_env):
    p = tmp_path / "preferences.json"
    p.write_text(json.dumps({"normalization": {"measure_via": "usb"}}))
    with pytest.raises(PreferencesError, match="normalization.measure_via"):
        load_preferences(p)


def test_normalization_rejects_non_numeric_target_db(tmp_path, no_normalize_env):
    p = tmp_path / "preferences.json"
    p.write_text(json.dumps({"normalization": {"target_db": "loud"}}))
    with pytest.raises(PreferencesError, match="normalization.target_db"):
        load_preferences(p)


def test_normalization_rejects_non_object_block(tmp_path, no_normalize_env):
    p = tmp_path / "preferences.json"
    p.write_text(json.dumps({"normalization": [1, 2]}))
    with pytest.raises(PreferencesError, match="normalization must be an object"):
        load_preferences(p)


def test_normalization_bad_env_value_is_an_error(tmp_path, monkeypatch):
    monkeypatch.setenv("HELIXGEN_NORMALIZE_TARGET_DB", "loud")
    with pytest.raises(PreferencesError, match="HELIXGEN_NORMALIZE_TARGET_DB"):
        load_preferences(tmp_path / "missing.json")


def test_scaffold_writes_the_normalization_block(tmp_path, no_normalize_env):
    path = scaffold_default(tmp_path / "preferences.json")
    data = json.loads(path.read_text())
    assert "normalization" in data
    assert data["normalization"]["mode"] == "sample"
    # scaffolded values must round-trip through the loader unchanged
    n = load_preferences(path).normalization
    assert n.mode == "sample"
    assert n.target_db == 17.5          # the shipped reference, not null


# --- staleness warnings ----------------------------------------------------


def test_calibration_warnings_none_when_uncalibrated(tmp_path, no_normalize_env):
    # play mode needs no calibration at all -- warning about its absence
    # would be noise on the one path that is always ready to run.
    prefs = load_preferences(tmp_path / "missing.json")
    assert prefs.normalization.calibration_warnings(default_guitar="strat") == []


def test_calibration_warns_on_a_different_reference_guitar(tmp_path, no_normalize_env):
    p = tmp_path / "preferences.json"
    p.write_text(json.dumps({
        "default_guitar": "prestige",
        "normalization": {"mode": "sample", "calibration": {
            "reference_input_db": -31.0, "reference_guitar": "esp-ltd-ec-1000",
            "calibrated_on": _today()}},
    }))
    prefs = load_preferences(p)
    warnings = prefs.normalization.calibration_warnings(
        default_guitar=prefs.default_guitar)
    assert any("esp-ltd-ec-1000" in w and "prestige" in w for w in warnings)


def test_calibration_warns_when_stale(tmp_path, no_normalize_env):
    p = tmp_path / "preferences.json"
    p.write_text(json.dumps({
        "normalization": {"mode": "sample", "calibration": {
            "reference_input_db": -31.0, "reference_guitar": "g",
            "calibrated_on": "2020-01-01"}},
    }))
    n = load_preferences(p).normalization
    assert any("2020-01-01" in w for w in n.calibration_warnings(default_guitar="g"))


def test_calibration_quiet_when_fresh_and_matching(tmp_path, no_normalize_env):
    p = tmp_path / "preferences.json"
    p.write_text(json.dumps({
        "normalization": {"mode": "sample", "calibration": {
            "reference_input_db": -31.0, "reference_guitar": "g",
            "calibrated_on": _today()}},
    }))
    n = load_preferences(p).normalization
    assert n.calibration_warnings(default_guitar="g") == []


def test_calibration_warnings_ignore_unparseable_date(tmp_path, no_normalize_env):
    # a hand-edited date must not crash a normalize run over a warning.
    p = tmp_path / "preferences.json"
    p.write_text(json.dumps({
        "normalization": {"mode": "sample", "calibration": {
            "reference_input_db": -31.0, "calibrated_on": "last tuesday"}},
    }))
    n = load_preferences(p).normalization
    assert n.calibration_warnings(default_guitar=None) == []


def _today() -> str:
    return datetime.date.today().isoformat()


# --- save_normalization (he-xth / hc-5dx) -----------------------------------


def test_save_normalization_merges_nested_blocks_key_by_key(tmp_path):
    from helixgen.preferences import save_normalization

    p = tmp_path / "preferences.json"
    p.write_text(json.dumps({
        "schema_version": 1, "author": "mike",
        "normalization": {"target_db": 17.5,
                          "sample": {"path": "/a.wav", "loop_seconds": 5.0}},
    }))
    save_normalization({"mode": "sample",
                        "sample": {"volume": 53},
                        "calibration": {"reference_input_db": -31.0}}, p)
    data = json.loads(p.read_text())
    assert data["author"] == "mike"                     # untouched
    assert data["normalization"]["target_db"] == 17.5   # untouched
    assert data["normalization"]["sample"]["loop_seconds"] == 5.0  # merged, not replaced
    assert data["normalization"]["sample"]["volume"] == 53
    assert data["normalization"]["calibration"]["reference_input_db"] == -31.0


def test_save_normalization_creates_a_missing_file(tmp_path):
    from helixgen.preferences import save_normalization

    p = tmp_path / "nested" / "preferences.json"
    save_normalization({"mode": "play"}, p)
    assert json.loads(p.read_text())["normalization"]["mode"] == "play"


def test_save_normalization_writes_through_a_symlink(tmp_path):
    # a dotfiles-managed preferences.json is commonly a symlink; replacing
    # the LINK leaves the real file stale and unlinked from the user's repo.
    from helixgen.preferences import save_normalization

    real = tmp_path / "real.json"
    real.write_text(json.dumps({"schema_version": 1, "author": "mike"}))
    link = tmp_path / "preferences.json"
    link.symlink_to(real)

    save_normalization({"mode": "sample"}, link)
    assert link.is_symlink()
    assert json.loads(real.read_text())["normalization"]["mode"] == "sample"
    assert json.loads(real.read_text())["author"] == "mike"


def test_save_normalization_rejects_a_json_array(tmp_path):
    from helixgen.preferences import save_normalization

    p = tmp_path / "preferences.json"
    p.write_text("[1, 2]")
    with pytest.raises(PreferencesError, match="must contain a JSON object"):
        save_normalization({"mode": "play"}, p)


def test_save_normalization_leaves_no_tmp_file_behind(tmp_path):
    from helixgen.preferences import save_normalization

    p = tmp_path / "preferences.json"
    save_normalization({"mode": "play"}, p)
    assert [f.name for f in tmp_path.iterdir()] == ["preferences.json"]


def test_normalization_rejects_a_non_string_sample_path(tmp_path, no_normalize_env):
    p = tmp_path / "preferences.json"
    p.write_text(json.dumps({"normalization": {"sample": {"path": 123}}}))
    with pytest.raises(PreferencesError, match="sample.path"):
        load_preferences(p)


def test_normalization_rejects_a_non_numeric_volume(tmp_path, no_normalize_env):
    # reached `int()` as a traceback before: every neighbouring key errors
    # cleanly, so this one must too.
    p = tmp_path / "preferences.json"
    p.write_text(json.dumps({"normalization": {"sample": {"volume": "loud"}}}))
    with pytest.raises(PreferencesError, match="sample.volume"):
        load_preferences(p)


def test_normalization_rejects_an_out_of_range_volume(tmp_path, no_normalize_env):
    p = tmp_path / "preferences.json"
    p.write_text(json.dumps({"normalization": {"sample": {"volume": 250}}}))
    with pytest.raises(PreferencesError, match="between 0 and 100"):
        load_preferences(p)


def test_scaffold_carries_the_shipped_target_and_its_provenance(
        tmp_path, no_normalize_env):
    # 17.5 is a CONSTANT, not a per-rig measurement: separate runs only land
    # on a common level if they all use the same number, so a fresh profile
    # ships with it instead of a null that makes normalize self-anchor.
    from helixgen.preferences import DEFAULT_TARGET_DB, scaffold_default

    path = scaffold_default(tmp_path / "preferences.json")
    block = json.loads(path.read_text())["normalization"]
    assert block["target_db"] == DEFAULT_TARGET_DB == 17.5
    src = block["target_source"]
    assert src["name"] == "Stadium Rock Rig"
    assert src["measured_total_db"] == 17.51
    assert src["measure_via"] == "meters"   # NOT a LUFS target
    # and it round-trips through the loader as a real target
    assert load_preferences(path).normalization.target_db == 17.5


def test_default_venue_from_file_and_env(tmp_path, monkeypatch):
    monkeypatch.delenv("HELIXGEN_DEFAULT_VENUE", raising=False)
    path = tmp_path / "preferences.json"
    path.write_text(json.dumps({"default_venue": "headphones"}))
    assert load_preferences(path).default_venue == "headphones"
    monkeypatch.setenv("HELIXGEN_DEFAULT_VENUE", "direct")
    assert load_preferences(path).default_venue == "direct"


def test_default_venue_absent_is_none_and_bad_value_errors(tmp_path, monkeypatch):
    monkeypatch.delenv("HELIXGEN_DEFAULT_VENUE", raising=False)
    path = tmp_path / "preferences.json"
    path.write_text("{}")
    assert load_preferences(path).default_venue is None
    path.write_text(json.dumps({"default_venue": "bogus"}))
    with pytest.raises(PreferencesError):
        load_preferences(path)


def test_default_venue_in_scaffold(tmp_path):
    path = scaffold_default(tmp_path / "preferences.json")
    assert json.loads(path.read_text())["default_venue"] is None


def test_env_default_venue_blank_is_unset_and_bad_raises(tmp_path, monkeypatch):
    path = tmp_path / "preferences.json"
    path.write_text(json.dumps({"default_venue": "amp-in"}))
    monkeypatch.setenv("HELIXGEN_DEFAULT_VENUE", "  ")
    assert load_preferences(path).default_venue == "amp-in"
    monkeypatch.setenv("HELIXGEN_DEFAULT_VENUE", "moon")
    with pytest.raises(PreferencesError):
        load_preferences(path)


# ---------------------------------------------------------------------------
# headphones_highcut_hz
# ---------------------------------------------------------------------------


def test_headphones_highcut_defaults_to_8000(tmp_path, monkeypatch):
    monkeypatch.delenv("HELIXGEN_HEADPHONES_HIGHCUT_HZ", raising=False)
    monkeypatch.delenv("HELIXGEN_PREFS", raising=False)
    assert load_preferences(tmp_path / "nope.json").headphones_highcut_hz == 8000.0


def test_headphones_highcut_null_disables(tmp_path, monkeypatch):
    monkeypatch.delenv("HELIXGEN_HEADPHONES_HIGHCUT_HZ", raising=False)
    p = tmp_path / "p.json"
    p.write_text('{"headphones_highcut_hz": null}')
    assert load_preferences(p).headphones_highcut_hz is None


def test_headphones_highcut_from_file_and_env_override(tmp_path, monkeypatch):
    monkeypatch.delenv("HELIXGEN_HEADPHONES_HIGHCUT_HZ", raising=False)
    p = tmp_path / "p.json"
    p.write_text('{"headphones_highcut_hz": 6500}')
    assert load_preferences(p).headphones_highcut_hz == 6500.0
    monkeypatch.setenv("HELIXGEN_HEADPHONES_HIGHCUT_HZ", "off")
    assert load_preferences(p).headphones_highcut_hz is None
    monkeypatch.setenv("HELIXGEN_HEADPHONES_HIGHCUT_HZ", "7200")
    assert load_preferences(p).headphones_highcut_hz == 7200.0


def test_headphones_highcut_rejects_an_out_of_range_value(tmp_path, monkeypatch):
    monkeypatch.delenv("HELIXGEN_HEADPHONES_HIGHCUT_HZ", raising=False)
    p = tmp_path / "p.json"
    p.write_text('{"headphones_highcut_hz": 80}')
    with pytest.raises(PreferencesError, match="within"):
        load_preferences(p)


def test_scaffold_includes_headphones_highcut(tmp_path, monkeypatch):
    monkeypatch.delenv("HELIXGEN_PREFS", raising=False)
    path = scaffold_default(tmp_path / "preferences.json")
    assert json.loads(path.read_text())["headphones_highcut_hz"] == 8000
