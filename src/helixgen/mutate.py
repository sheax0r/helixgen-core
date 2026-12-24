"""In-place mutation verbs for a parsed `.hsp` body dict.

This is the heart of the `.hsp`-canonical redesign: instead of
compiling a spec into a fresh `.hsp` body, we address a block already placed
in `preset.flow[*].bNN` and mutate its `slot` dict directly, in place.

Block addressing mirrors `patch.resolve_block`'s disambiguation semantics
(display name, optionally narrowed by `path`/`lane`/`pos`) but resolves
against the `.hsp` body's `preset.flow` structure instead of a spec dict, and
returns a `(flow_index, bnn_key, slot_index)` coordinate rather than a
`(path_index, block_index)` one. `slot_index` is always `0` today — the only
addressable slot in a `bNN` entry is `slot[0]`; a dual-cab's second physical
slot (`slot[1]`) is opaque verbatim state (see `decompile._block_entry`'s
`raw.slots`) and is not independently addressable here.

More verbs (`set_enabled`, `add_block`, controller wiring, ...) land in this
same module in later phases of the redesign; keep additions here rather than
spawning new modules per verb.
"""
from __future__ import annotations

import copy
from contextlib import contextmanager
from typing import Any

from helixgen import controllers, flowparams
from helixgen.controllers import ControllerError
from helixgen.generate import (
    HSP_SNAPSHOT_SLOTS,
    MAX_LANE_SLOTS as _MAX_LANE_SLOTS,
    GenerateError,
    _apply_trails_harness,
    _build_exp_controller,
    _build_fs_controller,
    _build_fs_param_controller,
    _chassis_device_id,
    _coerce_param_value,
    _is_stereo_param,
    _resolve_irhash,
    _rewrite_input_endpoint,
    _to_hsp_bnn,
    authoring_defaults,
    validate_params,
)
from helixgen.hsp import (
    CHASSIS_MODEL_PREFIX,
    ENDPOINT_KEYS,
    LOOPER_MODEL_PREFIX,
    _translate_model_id,
    translate_to_hsp,
)
from helixgen.ir import IR_MODEL_PREFIX
from helixgen.layout import align_branches, branch_regions, follow_splits
from helixgen.library import Block, Library

__all__ = [
    "MutateError",
    "resolve_slot",
    "set_param",
    "set_flow_param",
    "set_enabled",
    "set_snapshot",
    "remove_snapshot",
    "add_block",
    "remove_block",
    "wrap_in_split",
    "unwrap_split",
    "LaneFullError",
    "swap_model",
    "set_ir",
    "set_trails",
    "set_input",
    "wire_footswitch",
    "wire_expression",
    "unwire_footswitch",
    "unwire_expression",
]

# Signal-flow pseudo-block names accepted by `set_param` (routed to
# `set_flow_param`). These address a path's endpoints / split / merge mixer
# rather than a library block; the names win over any same-named library
# block by design (display names are humanized model titles, so a collision
# does not occur in practice).
_FLOW_PSEUDO_BLOCKS = ("input", "output", "split", "join", "merge")


class MutateError(ValueError):
    """A `.hsp` body-level mutation could not be applied (bad address, etc.)."""


class LaneFullError(MutateError):
    """The edit needs more user slots than the lane has (12 per lane)."""


def _bnn_keys(path_dict: dict[str, Any]) -> list[str]:
    """Sorted user-block keys (`b01`..`b12`) in a flow path dict, endpoints excluded."""
    return sorted(
        k for k in path_dict
        if isinstance(k, str) and k.startswith("b") and k not in ENDPOINT_KEYS and k[1:].isdigit()
    )


def _iter_slots(
    body: dict[str, Any], library: Library
) -> list[tuple[int, str, int, Block, int, int]]:
    """Walk `preset.flow[*]` and return every resolvable user block's primary
    (index-0) slot as `(flow_index, bnn_key, slot_index, block, lane, pos)`.

    Skips `b00`/`b13` endpoints, split/join/input/output structural slots,
    `P35_` chassis-routing models, and any slot whose model the library
    cannot resolve (mirrors `decompile._name_index`'s skip-on-KeyError).
    """
    flow = (body.get("preset") or {}).get("flow") or []
    out: list[tuple[int, str, int, Block, int, int]] = []
    for fi, path_dict in enumerate(flow):
        if not isinstance(path_dict, dict):
            continue
        for key in _bnn_keys(path_dict):
            bnn = path_dict.get(key)
            if not isinstance(bnn, dict) or bnn.get("type") in ("split", "join", "input", "output"):
                continue
            slots = bnn.get("slot")
            if not slots or not isinstance(slots, list):
                continue
            slot0 = slots[0]
            if not isinstance(slot0, dict) or "model" not in slot0:
                continue
            model = slot0["model"]
            # Skip P35_ chassis-routing models, but NOT loopers
            # (`P35_LooperHelix*`), which are real user blocks in the library
            # and can carry a footswitch (mirrors `hsp.extract_blocks_from_hsp`).
            if (isinstance(model, str) and model.startswith(CHASSIS_MODEL_PREFIX)
                    and not model.startswith(LOOPER_MODEL_PREFIX)):
                continue
            try:
                block = library.load_block(_translate_model_id(model))
            except KeyError:
                continue
            lane, pos = flowparams.lane_pos(key)
            out.append((fi, key, 0, block, lane, pos))
    return out


def resolve_slot(
    body: dict[str, Any],
    name: str,
    library: Library,
    *,
    path: int | None = None,
    lane: int | None = None,
    pos: int | None = None,
) -> tuple[int, str, int]:
    """Resolve a display name (or model_id) to a `(flow_index, bnn_key, slot_index)`
    coordinate in `body`, mirroring `patch.resolve_block`'s disambiguation.

    `name` matches a placed block's `display_name`, `model_id`, or a **legacy
    alias** — a display name superseded by hgc-3ll. A recipe or patch written
    against a pre-rename library must keep working here too, not just at
    placement: without aliases a footswitch entry naming `Tape Echo Stereo`
    failed against a preset whose block is now `Tape Echo`.

    `path`/`lane`/`pos` narrow the match when the name is ambiguous. Raises
    `MutateError` if no block matches (message lists every placed block) or
    if more than one does (message says to disambiguate).
    """
    placed = _iter_slots(body, library)
    name_matches = [t for t in placed
                    if name in (t[3].display_name, t[3].model_id)
                    or name in getattr(t[3], "aliases", ())]

    matches = name_matches
    if path is not None:
        matches = [t for t in matches if t[0] == path]
    if lane is not None:
        matches = [t for t in matches if t[4] == lane]
    if pos is not None:
        matches = [t for t in matches if t[5] == pos]

    if not matches:
        placed_names = [t[3].display_name for t in placed]
        raise MutateError(
            f"Block {name!r} is not in the preset (with the given path/lane/pos). "
            f"Placed blocks: {placed_names}."
        )
    if len(matches) > 1:
        raise MutateError(
            f"Block {name!r} matches {len(matches)} placements; "
            f"disambiguate with path=/lane=/pos=."
        )
    fi, key, si, _block, _lane, _pos = matches[0]
    return (fi, key, si)


def _slot_dict(body: dict[str, Any], fi: int, key: str, si: int) -> dict[str, Any]:
    return body["preset"]["flow"][fi][key]["slot"][si]


def set_param(
    body: dict[str, Any],
    block: str,
    param: str,
    value: Any,
    library: Library,
    *,
    snapshot: Any = None,
    path: int | None = None,
    lane: int | None = None,
    pos: int | None = None,
) -> None:
    """Set one param on one block, in place, preserving the wrapper shape.

    Validates `param` against the library schema (`generate.validate_params`,
    raising `ParamValidationError` for an unknown name) and coerces `value`
    to the schema's declared type (`generate._coerce_param_value` — an int
    given for a float-schema param becomes a float, matching the guard
    `generate._to_hsp_bnn` already applies, since a raw int there can
    silently brick the block on-device).

    `snapshot=None` (default) writes into the existing `params[param]` wrapper:
      - plain `{"value": x}` — updates `value`.
      - controlled `{"controller": {...}, "value": x}` — updates `value`,
        leaves `controller` untouched.
      - stereo `{"1": {"value": x}, "2": {"value": y}}` — updates both
        channels' `value`.
      - missing entirely — creates a plain `{"value": x}` wrapper.

    `snapshot=<name-or-index>` (resolved by `_resolve_snapshot_index`) instead
    sets that one slot of the wrapper's 8-element per-snapshot `snapshots`
    overrides array (see `_write_snapshot_slot` for the densify/re-sync
    contract). The wrapper must already carry a base `value` (there is no
    base to densify the other slots to otherwise); an existing `controller`
    is left untouched (a param can be controller-driven AND snapshot-tracked
    on the device); stereo-shaped params are not supported.

    The exact names ``input`` / ``output`` / ``split`` / ``join`` / ``merge``
    are signal-flow PSEUDO-BLOCKS and route to :func:`set_flow_param` (they
    address the path's endpoints / split / merge mixer, not a library block);
    those names win over any same-named library block by design. Per-snapshot
    values on pseudo-blocks are supported only for ``output`` (level/pan).
    """
    if block in _FLOW_PSEUDO_BLOCKS:
        if lane is not None:
            raise MutateError(
                f"{block!r} is a signal-flow pseudo-block; 'lane' does not "
                f"apply (address it with path=/pos=)."
            )
        set_flow_param(body, block, param, value, path=path or 0, pos=pos,
                       snapshot=snapshot)
        return
    fi, key, si = resolve_slot(body, block, library, path=path, lane=lane, pos=pos)
    slot = _slot_dict(body, fi, key, si)

    lib_block = library.load_block(_translate_model_id(slot.get("model", "")))
    validate_params(lib_block, {param: value})
    coerced = _coerce_param_value(lib_block, param, value)

    params = slot.setdefault("params", {})
    wrapped = params.get(param)
    if snapshot is not None:
        if isinstance(wrapped, dict) and _is_stereo_param(wrapped):
            raise MutateError(
                f"Param {block!r}.{param!r} is stereo-shaped; stereo params "
                f"are not supported for per-snapshot values."
            )
        if not isinstance(wrapped, dict) or wrapped.get("value") is None:
            # a missing wrapper OR a wrapper without a base `value` (e.g.
            # controller-only): densifying against None would corrupt it
            # (value: None + a sparse array the transcoder silently drops)
            raise MutateError(
                f"Block {block!r} has no existing base value for param "
                f"{param!r}; set the base value first (per-snapshot "
                f"overrides densify the untouched slots to the base)."
            )
        idx = _resolve_snapshot_index(body, snapshot)
        _write_snapshot_slot(body, wrapped, idx, coerced)
        return
    _warn_if_base_overridden(wrapped, f"{block!r} param {param!r}")
    _write_slot_param(slot, param, coerced)


# --- set_flow_param (input/output/split/join pseudo-blocks) ------------------

def _flow_path_dict(body: dict[str, Any], path: int) -> dict[str, Any]:
    flow = (body.get("preset") or {}).get("flow") or []
    if not (0 <= path < len(flow)) or not isinstance(flow[path], dict):
        raise MutateError(
            f"Path {path} not in body flow (flow has {len(flow)} path(s)).")
    return flow[path]


def _warn_if_base_overridden(wrapped: Any, label: str) -> None:
    """Stderr warning when a plain BASE edit lands on a param whose
    per-snapshot ``snapshots`` array VARIES: the device applies the tracked
    per-snapshot value on every snapshot, so the base edit is inaudible
    on-device (a uniform array is skipped by the transcoder — the base still
    wins there, so it does not warn)."""
    snaps = wrapped.get("snapshots") if isinstance(wrapped, dict) else None
    if not isinstance(snaps, list):
        return
    vals = [v for v in snaps if v is not None]
    if len({repr(v) for v in vals}) > 1:
        import sys
        print(
            f"warning: {label}: the base value is overridden by a "
            f"per-snapshot overrides array on all 8 snapshots — this base "
            f"edit will be inaudible on-device. Use --snapshot to edit one "
            f"snapshot, or edit every snapshot's slot.", file=sys.stderr)


def _write_slot_param(slot: dict[str, Any], name: str, value: Any) -> None:
    """Write one slot param preserving the wrapper shape (plain / controlled /
    stereo per-channel), mirroring `set_param`'s write semantics."""
    params = slot.setdefault("params", {})
    wrapped = params.get(name)
    if isinstance(wrapped, dict) and _is_stereo_param(wrapped):
        for channel in ("1", "2"):
            chan = wrapped.get(channel)
            if isinstance(chan, dict):
                chan["value"] = value
            else:
                wrapped[channel] = {"value": value}
    elif isinstance(wrapped, dict):
        wrapped["value"] = value
    else:
        params[name] = {"value": value}


def _set_input_flow_param(body: dict[str, Any], path_dict: dict[str, Any],
                          param: str, value: Any) -> None:
    b00 = path_dict.get("b00")
    if not (isinstance(b00, dict) and b00.get("slot")):
        raise MutateError("Path has no b00 input endpoint.")
    slot = b00["slot"][0]
    device_id = _chassis_device_id(body)
    mode = controllers.input_mode_for_model(device_id, slot.get("model", ""))

    if param == "impedance":
        if not isinstance(value, str):
            raise MutateError('"impedance" takes a string (e.g. "1M", '
                              '"FirstEnabled").')
        try:
            flowparams.validate_impedance(value)
        except ValueError as exc:
            raise MutateError(str(exc)) from exc
        jacks = flowparams.jacks_for_mode(mode or "")
        if not jacks:
            raise MutateError(
                f"input source {mode!r} uses no instrument jack; impedance "
                f"does not apply.")
        params = body.setdefault("preset", {}).setdefault("params", {})
        for jack in jacks:
            params[f"{jack}Z"] = value
        return

    if param not in flowparams.INPUT_FIELD_SPECS:
        raise MutateError(
            f"unknown input param {param!r}; valid params: "
            f"{['impedance', *flowparams.INPUT_FIELD_SPECS]}.")
    if param == "link" and mode != "both":
        raise MutateError('"link" (StereoLink) applies only to the stereo '
                          '"both" input.')
    if param == "pad" and not flowparams.jacks_for_mode(mode or ""):
        raise MutateError('"pad" requires an instrument input source '
                          '(inst1/inst2/both).')
    if param == "lowcut" and mode != "mic":
        raise MutateError('"lowcut" applies only to the "mic" input source.')
    try:
        flowparams.validate_input_field(param, value)
    except ValueError as exc:
        raise MutateError(str(exc)) from exc
    hsp_name, hsp_value = flowparams.input_field_to_hsp(param, value)
    _write_slot_param(slot, hsp_name, hsp_value)


def _set_output_flow_param(
    body: dict[str, Any], path_dict: dict[str, Any], param: str, value: Any,
    *, snapshot: Any = None,
) -> None:
    b13 = path_dict.get("b13")
    if not (isinstance(b13, dict) and b13.get("type") == "output"
            and b13.get("slot")):
        raise MutateError("Path has no lane-0 output endpoint (b13).")
    if param not in flowparams.OUTPUT_FIELD_TO_HSP:
        raise MutateError(f"unknown output param {param!r}; valid params: "
                          f"{sorted(flowparams.OUTPUT_FIELD_TO_HSP)}.")
    try:
        flowparams.validate_output_field(param, value)
    except ValueError as exc:
        raise MutateError(str(exc)) from exc
    hsp_name = flowparams.OUTPUT_FIELD_TO_HSP[param]
    if snapshot is not None:
        slot = b13["slot"][0]
        params = slot.setdefault("params", {})
        wrapped = params.get(hsp_name)
        if not isinstance(wrapped, dict):
            # a chassis-fresh b13 often carries no wrapper at all — densify
            # against the device default (flowparams.OUTPUT_HSP_DEFAULTS)
            wrapped = {"value": flowparams.OUTPUT_HSP_DEFAULTS[hsp_name]}
            params[hsp_name] = wrapped
        idx = _resolve_snapshot_index(body, snapshot)
        _write_snapshot_slot(body, wrapped, idx, float(value))
        return
    _warn_if_base_overridden(
        (b13["slot"][0].get("params") or {}).get(hsp_name),
        f"output {param!r}")
    _write_slot_param(b13["slot"][0], hsp_name, float(value))


def _set_split_join_param(path_dict: dict[str, Any], kind: str, param: str,
                          value: Any, pos: int | None) -> None:
    candidates = []
    for key in _bnn_keys(path_dict):
        bnn = path_dict.get(key)
        if isinstance(bnn, dict) and bnn.get("type") == kind and bnn.get("slot"):
            candidates.append((key, bnn))
    if pos is not None:
        candidates = [(k, b) for (k, b) in candidates if flowparams.lane_pos(k)[1] == pos]
    if not candidates:
        raise MutateError(
            f"Path has no {kind} block"
            + (f" at pos {pos}" if pos is not None else "") + ".")
    if len(candidates) > 1:
        raise MutateError(
            f"Path has {len(candidates)} {kind} blocks; disambiguate with pos= "
            f"(positions: {[flowparams.lane_pos(k)[1] for k, _ in candidates]}).")
    slot = candidates[0][1]["slot"][0]
    model = slot.get("model", "")
    try:
        flowparams.validate_wire_params(model, {param: value})
    except ValueError as exc:
        raise MutateError(str(exc)) from exc
    value = flowparams.coerce_wire_params(model, {param: value})[param]
    _write_slot_param(slot, param, value)


def set_flow_param(
    body: dict[str, Any],
    kind: str,
    param: str,
    value: Any,
    *,
    path: int = 0,
    pos: int | None = None,
    snapshot: Any = None,
) -> None:
    """Set one signal-flow param on a path's pseudo-block, in place.

    ``kind`` is one of the pseudo-block names ``input`` / ``output`` /
    ``split`` / ``join`` (``merge`` is an alias of ``join``):

    - ``input`` params use the recipe vocabulary — ``impedance`` (preset-level
      instNZ for the jacks the path's source uses), ``pad`` (bool → enum 2/1),
      ``trim``, ``gate`` (bool → noiseGate), ``threshold``, ``decay``,
      ``link`` (stereo only). Stereo inputs write both channels.
    - ``output`` params: ``level`` (dB → gain) and ``pan``, on the lane-0
      ``b13`` endpoint.
    - ``split``/``join`` params are the literal wire names (``BalanceA``,
      ``Frequency``, ``A Level``, …), validated against the placed model's
      schema; ``pos`` disambiguates when a path carries two split regions.

    ``snapshot=<name-or-index>`` writes that one slot of the param's 8-element
    per-snapshot overrides array instead of the base value (see
    `_write_snapshot_slot`). Supported only for ``output`` — the loudness
    phase-2 actuator (`docs/superpowers/specs/2026-07-14-loudness-feedback-
    normalization.md`); the transcoder synthesizes the matching device
    snapshot target from the b13 array. Per-snapshot input/split/join values
    have no transcoder support and are rejected.
    """
    if kind == "merge":
        kind = "join"
    if snapshot is not None and kind != "output":
        raise MutateError(
            f"per-snapshot values are supported only on the \"output\" "
            f"pseudo-block (level/pan), not {kind!r}."
        )
    path_dict = _flow_path_dict(body, path)
    if kind == "input":
        _set_input_flow_param(body, path_dict, param, value)
    elif kind == "output":
        _set_output_flow_param(body, path_dict, param, value, snapshot=snapshot)
    elif kind in ("split", "join"):
        _set_split_join_param(path_dict, kind, param, value, pos)
    else:
        raise MutateError(
            f"unknown flow pseudo-block {kind!r}; valid: {list(_FLOW_PSEUDO_BLOCKS)}.")


# --- set_enabled -----------------------------------------------------------

def _active_snapshot(body: dict[str, Any]) -> int:
    """The device's on-load snapshot index (`preset.params.activesnapshot`,
    defaulting to 0 when absent — matches `generate._compose_preset_hsp`,
    which always writes 0)."""
    params = (body.get("preset") or {}).get("params") or {}
    value = params.get("activesnapshot", 0)
    return value if isinstance(value, int) else 0


def _clamped_active_snapshot(body: dict[str, Any], length: int) -> int:
    """`_active_snapshot`, clamped to a valid index into a `length`-slot
    array. Guards `snaps[_active_snapshot(body)]` against `IndexError` if
    `preset.params.activesnapshot` ever points past a malformed/short
    snapshots array (`length` should normally be `HSP_SNAPSHOT_SLOTS`, but a
    caller may pass whatever array it actually has in hand)."""
    if length <= 0:
        raise MutateError("Cannot index an empty snapshots array.")
    return min(max(_active_snapshot(body), 0), length - 1)


def _resolve_snapshot_index(body: dict[str, Any], snapshot: Any) -> int:
    """Resolve a snapshot name (matched against `preset.snapshots[*].name`)
    or a bare int index to an index into the 8-slot snapshot arrays. A
    digit-only string that matches no snapshot NAME falls back to its int
    value (the CLI passes `--snapshot` values as strings), so `--snapshot 2`
    addresses index 2 unless a snapshot is literally named "2"."""
    if isinstance(snapshot, int) and not isinstance(snapshot, bool):
        return snapshot
    meta = (body.get("preset") or {}).get("snapshots") or []
    for i, s in enumerate(meta):
        if isinstance(s, dict) and s.get("name") == snapshot:
            return i
    if isinstance(snapshot, str) and snapshot.isdigit():
        return int(snapshot)
    names = [s.get("name") for s in meta if isinstance(s, dict)]
    raise MutateError(f"Snapshot {snapshot!r} not found. Known snapshots: {names}.")


def _mark_snapshot_valid(body: dict[str, Any], idx: int) -> None:
    """Flag `preset.snapshots[idx]` as a snapshot that EXISTS.

    A preset imported from the device (`device to-hsp`) carries `valid: false`
    for every snapshot nobody has used, and the transcoder writes no `tamv`
    for one of those — the shape the device itself stores. Editing that slot
    is exactly the act of bringing the snapshot into existence, which is what
    the hardware does when you first select and touch an unused snapshot, so
    say so here; otherwise the edit lands in the `.hsp` and is dropped again
    on the next `device install`/`sync`, silently (bead hgc-oqd).
    """
    snaps = (body.get("preset") or {}).get("snapshots")
    if isinstance(snaps, list) and 0 <= idx < len(snaps) \
            and isinstance(snaps[idx], dict):
        snaps[idx]["valid"] = True


def _write_snapshot_slot(
    body: dict[str, Any], wrapped: dict[str, Any], idx: int, value: Any
) -> None:
    """Write one slot of a param wrapper's 8-element `snapshots` overrides
    array, in place, then densify and re-sync.

    Any `null` slot is densified to the PRE-EDIT base value — param snapshot
    arrays densify to base, matching `generate._wrap_value_with_snapshots`
    (`@enabled` arrays densify to True instead; the two are deliberately
    different — see `set_enabled`). `wrapped["value"]` is re-synced to the
    active snapshot's slot (`preset.params.activesnapshot`) so the block
    shows its active-snapshot value on load.

    Requires `preset.snapshots` meta: without it the device transcoder
    (`bridge.hsp_to_paths`'s has_snaps gate) drops every snapshots array, so
    the override would be silently dead on-device — error instead.
    """
    if not (body.get("preset") or {}).get("snapshots"):
        raise MutateError(
            "Preset defines no snapshots (`preset.snapshots` meta is "
            "absent) — a per-snapshot override would be silently dropped "
            "on device install/sync. Author snapshots first (recipe "
            "`snapshots` field), or set the base value instead."
        )
    if not (0 <= idx < HSP_SNAPSHOT_SLOTS):
        raise MutateError(
            f"Snapshot index {idx} out of range (0..{HSP_SNAPSHOT_SLOTS - 1}).")
    base = wrapped.get("value")
    snaps = wrapped.get("snapshots")
    snaps = list(snaps) if isinstance(snaps, list) else [None] * HSP_SNAPSHOT_SLOTS
    if len(snaps) < HSP_SNAPSHOT_SLOTS:
        snaps.extend([None] * (HSP_SNAPSHOT_SLOTS - len(snaps)))
    snaps[idx] = value
    snaps = [base if s is None else s for s in snaps]
    wrapped["snapshots"] = snaps
    wrapped["value"] = snaps[_clamped_active_snapshot(body, len(snaps))]
    _mark_snapshot_valid(body, idx)


def set_enabled(
    body: dict[str, Any],
    block: str,
    enabled: bool,
    library: Library,
    *,
    snapshot: Any = None,
    path: int | None = None,
    lane: int | None = None,
    pos: int | None = None,
) -> None:
    """Bypass-toggle one block, in place, at the `bNN`-level `@enabled`
    wrapper (device-validated: Stadium reads bypass there, NOT at the
    slot-level `@enabled`, which stays untouched).

    `snapshot=None` (default) sets the base `@enabled.value` directly.

    `snapshot=<name-or-index>` instead flips that one slot of the 8-element
    `@enabled.snapshots` array (resolved by `_resolve_snapshot_index`:
    matched against `preset.snapshots[*].name`; an int — or a digit-only
    string matching no name — is a 0-based index). Any other `null` slot in the array is
    densified to the pre-edit base value — a sparse (null-containing) array
    left on-device snapshot recall unreliable (see 0.5.1). After a snapshot
    edit, `@enabled.value` is re-synced to `snapshots[<active snapshot>]`
    (`preset.params.activesnapshot`) so the block shows its active-snapshot
    state on load, matching `generate._wrap_value_with_snapshots`.
    """
    fi, key, si = resolve_slot(body, block, library, path=path, lane=lane, pos=pos)
    bnn = body["preset"]["flow"][fi][key]
    enabled = bool(enabled)

    wrapped = bnn.get("@enabled")
    if not isinstance(wrapped, dict):
        wrapped = {"value": True}
        bnn["@enabled"] = wrapped

    if snapshot is None:
        wrapped["value"] = enabled
        snaps = wrapped.get("snapshots")
        if isinstance(snaps, list) and snaps:
            snaps[_clamped_active_snapshot(body, len(snaps))] = enabled
        return

    idx = _resolve_snapshot_index(body, snapshot)
    snaps = wrapped.get("snapshots")
    snaps = list(snaps) if isinstance(snaps, list) else [None] * HSP_SNAPSHOT_SLOTS
    if len(snaps) < HSP_SNAPSHOT_SLOTS:
        snaps.extend([None] * (HSP_SNAPSHOT_SLOTS - len(snaps)))
    if not (0 <= idx < len(snaps)):
        raise MutateError(f"Snapshot index {idx} out of range (0..{len(snaps) - 1}).")

    snaps[idx] = enabled
    # Densify null slots to True (an unset snapshot is ENABLED, independent of
    # the base value) -- matches `generate._to_hsp_bnn`'s @enabled fill. Filling
    # with the base value instead would wrongly bypass a base-bypassed block in
    # every untouched snapshot. (Param snapshots densify to base; @enabled does
    # NOT -- the two are deliberately different.)
    snaps = [True if s is None else s for s in snaps]
    wrapped["snapshots"] = snaps
    wrapped["value"] = snaps[_clamped_active_snapshot(body, len(snaps))]
    _mark_snapshot_valid(body, idx)


# --- set_snapshot / remove_snapshot (scene-level ops) -----------------------

def _default_snapshot_meta() -> list[dict[str, Any]]:
    """The 8-slot `preset.snapshots` meta for a preset that had none.

    Matches `generate._build_snapshot_metadata`'s placeholder shape — name
    `Snap N`, `valid: True` — NOT `device to-hsp`'s `valid: false`/unnamed
    shape, because `view._snapshot_names` is built to trim exactly `Snap N`
    placeholders: an empty/absent name reads as a configured snapshot and
    would make `view` project 8 blank scenes. All 8 valid matches what
    `generate` ships for an authored preset, so an in-place create is
    indistinguishable from one.
    """
    return [{"name": f"Snap {i + 1}", "color": "auto",
             "expsw": 1 if i == 0 else -1, "source": 0, "tempo": 120.0,
             "valid": True} for i in range(HSP_SNAPSHOT_SLOTS)]


def _snapshot_meta(body: dict[str, Any]) -> list:
    return (body.get("preset") or {}).get("snapshots") or []


def _is_placeholder_name(name: Any, idx: int) -> bool:
    """A slot's name is a placeholder (unconfigured) iff it is empty/absent or
    the generator's `Snap N` default. Matches `view._snapshot_names`'s trim."""
    return not name or name == f"Snap {idx + 1}"


def _is_configured(body: dict[str, Any], idx: int) -> bool:
    """A snapshot is CONFIGURED iff it carries a non-default (non-placeholder)
    name — the user-facing "exists" test (distinct from the device-fidelity
    `valid` flag, which the ops maintain underneath)."""
    meta = _snapshot_meta(body)
    if not (0 <= idx < len(meta) and isinstance(meta[idx], dict)):
        return False
    return not _is_placeholder_name(meta[idx].get("name"), idx)


def _resolve_snapshot_target(
    body: dict[str, Any], index: int | None, name: str | None,
) -> int:
    """Resolve an `index`/`name` pair to a target snapshot index, enforcing the
    disambiguation rules shared by `set_snapshot` and `remove_snapshot`:

    - `name` matching >1 slot requires an explicit `index` (one of those slots);
      an `index` outside them is a contradiction.
    - `name` matching exactly one slot plus a different `index` is a
      contradiction.
    - `name` matching no slot (a create target) requires an `index`.
    - neither given is an error.

    Returns the target index (validated into range). Does NOT create meta or
    check `configured` — callers layer those on.
    """
    meta = _snapshot_meta(body)
    if name is not None:
        matches = [i for i, s in enumerate(meta)
                   if isinstance(s, dict) and s.get("name") == name]
        if len(matches) > 1:
            if index is None:
                raise MutateError(
                    f"Snapshot name {name!r} matches slots {matches}; "
                    f"disambiguate with an explicit index.")
            if index not in matches:
                raise MutateError(
                    f"Snapshot name {name!r} is at slots {matches}, not "
                    f"index {index}.")
            target = index
        elif len(matches) == 1:
            if index is not None and index != matches[0]:
                raise MutateError(
                    f"Snapshot name {name!r} already names index {matches[0]}, "
                    f"so --name targets that slot, not index {index} — the name "
                    f"and index contradict. To edit slot {matches[0]}, drop "
                    f"--index; to configure slot {index}, give it a distinct "
                    f"name.")
            target = matches[0] if index is None else index
        else:  # name resolves to nothing -> a create needs an index
            if index is None:
                raise MutateError(
                    f"Snapshot {name!r} does not exist; creating it requires "
                    f"an explicit --index (0..{HSP_SNAPSHOT_SLOTS - 1}).")
            target = index
    elif index is not None:
        target = index
    else:
        raise MutateError("Target a snapshot by --index or --name.")

    if not (0 <= target < HSP_SNAPSHOT_SLOTS):
        raise MutateError(
            f"Snapshot index {target} out of range "
            f"(0..{HSP_SNAPSHOT_SLOTS - 1}).")
    return target


def _iter_snapshot_wrappers(body: dict[str, Any]):
    """Yield every param / `@enabled` / output wrapper dict in the preset that
    carries a per-snapshot `snapshots` array. The single walk shared by
    `active`-resync, `clone_from`, and `remove_snapshot`'s revert — so none of
    them re-implements the flow traversal. Yields `(kind, wrapped)` where
    `kind` is "enabled" (densify-to-True semantics) or "value" (densify-to-base,
    for params and output gain/pan)."""
    flow = (body.get("preset") or {}).get("flow") or []
    for path_dict in flow:
        if not isinstance(path_dict, dict):
            continue
        for key, bnn in path_dict.items():
            if not (isinstance(key, str) and key.startswith("b")
                    and isinstance(bnn, dict)):
                continue
            en = bnn.get("@enabled")
            if isinstance(en, dict) and isinstance(en.get("snapshots"), list):
                yield "enabled", en
            for slot in (bnn.get("slot") or []):
                if not isinstance(slot, dict):
                    continue
                for w in (slot.get("params") or {}).values():
                    if isinstance(w, dict) and isinstance(w.get("snapshots"), list):
                        yield "value", w


def _resync_values_to_active(body: dict[str, Any]) -> None:
    """Re-sync every snapshot-tracked wrapper's load `value` to the active
    snapshot's slot — the invariant `value == snapshots[active]` that each
    per-snapshot writer maintains per-write, applied across the whole preset
    after `activesnapshot` itself moved."""
    for _kind, w in _iter_snapshot_wrappers(body):
        snaps = w["snapshots"]
        if snaps:
            w["value"] = snaps[_clamped_active_snapshot(body, len(snaps))]


def _apply_snapshot_content(
    body: dict[str, Any], idx: int, library: Library | None,
    *, enable, disable, params, output,
) -> None:
    """Apply inline scene content to snapshot `idx`, each a thin sugar over the
    existing per-snapshot writer (so it is last-wins-equivalent to the
    `--snapshot` verbs). `enable`/`disable` are block-ref lists; `params` a
    list of `{block, param, value[, path/lane/pos]}`; `output` a
    `{level?, pan?, path?}`."""
    if (enable or disable or params or output) and library is None:
        raise MutateError("inline snapshot content requires a library.")
    for ref in (enable or []):
        _set_enabled_from_ref(body, ref, True, library, idx)
    for ref in (disable or []):
        _set_enabled_from_ref(body, ref, False, library, idx)
    for p in (params or []):
        if not isinstance(p, dict) or "block" not in p or "param" not in p \
                or "value" not in p:
            raise MutateError(
                "each snapshot param needs 'block', 'param' and 'value'.")
        set_param(body, p["block"], p["param"], p["value"], library,
                  snapshot=idx, path=p.get("path"), lane=p.get("lane"),
                  pos=p.get("pos"))
    if output:
        if not isinstance(output, dict):
            raise MutateError("snapshot 'output' must be an object.")
        opath = output.get("path", 0)
        for field in ("level", "pan"):
            if field in output:
                set_flow_param(body, "output", field, output[field],
                               path=opath, snapshot=idx)


def _set_enabled_from_ref(body, ref, enabled, library, idx):
    """`set_enabled` from a block ref that is either a bare name or a
    `{block, path?, lane?, pos?}` dict (the recipe's disable/enable form)."""
    if isinstance(ref, dict):
        set_enabled(body, ref["block"], enabled, library, snapshot=idx,
                    path=ref.get("path"), lane=ref.get("lane"),
                    pos=ref.get("pos"))
    else:
        set_enabled(body, ref, enabled, library, snapshot=idx)


def set_snapshot(
    body: dict[str, Any],
    *,
    index: int | None = None,
    name: str | None = None,
    active: bool = False,
    clone_from: Any = None,
    disable: list | None = None,
    enable: list | None = None,
    params: list | None = None,
    output: dict | None = None,
    library: Library | None = None,
) -> list[str]:
    """Create / name / activate / clone a snapshot scene, in place.

    The Stadium always has 8 physical slots; "create" means NAME a slot (plus
    optional content). When the preset carries no `preset.snapshots` meta (its
    recipe omitted snapshots), this synthesizes the 8-slot meta first so the
    per-snapshot writers don't error — which is what lets a preset shipped
    without snapshots gain them with no regenerate.

    Target the slot with `index` and/or `name` (see `_resolve_snapshot_target`
    for the rules). Creating a configured snapshot needs a `name`; editing an
    already-configured slot or adding content may use `index` alone.

    `active` makes the slot load-active (re-syncing every wrapper's `value`).
    `clone_from` (index or name of a CONFIGURED source) copies that slot's full
    per-snapshot state into the target — state only, never the source's name,
    so a clone can't backdoor a duplicate name. Inline `enable`/`disable`/
    `params`/`output` are sugar over the `--snapshot` writers, applied AFTER
    the clone (last-wins). Returns a list of warnings.
    """
    target = _resolve_snapshot_target(body, index, name)

    # set_snapshot is the CONFIGURED-scene op: it must leave the target named.
    # Targeting an unconfigured slot by index alone — even to set active or
    # write content — needs a --name, else the slot stays unconfigured (invisible
    # to `view` and un-removable), and `--active` would load the preset on a
    # phantom scene. Per-snapshot content on an unnamed slot is still available
    # via the `--snapshot` verbs; this op always produces a named scene.
    if name is None and not _is_configured(body, target):
        raise MutateError(
            f"Slot {target} is unconfigured; set_snapshot needs a --name to "
            f"create a scene there (--active/content on an unnamed slot would "
            f"leave it invisible to `view` and `remove-snapshot`). Pass --name, "
            f"or target an already-named slot to edit it.")

    preset = body.setdefault("preset", {})
    if not preset.get("snapshots"):
        preset["snapshots"] = _default_snapshot_meta()
    meta = preset["snapshots"]
    # A present-but-malformed sub-8-slot meta (hand-edited / legacy) skips the
    # synthesize guard above, so `meta[target]` would raise a bare IndexError
    # for a target the 0..7 ceiling allowed but `len(meta)` doesn't (hgc-dsd).
    # The device always has 8 slots, so pad a short meta up to 8 with
    # index-correct placeholder defaults before any slot access — the op then
    # succeeds with a valid 8-slot meta instead of crashing opaquely.
    if len(meta) < HSP_SNAPSHOT_SLOTS:
        meta.extend(_default_snapshot_meta()[len(meta):])
    if not (isinstance(meta[target], dict)):
        meta[target] = {}

    if name is not None:
        meta[target]["name"] = name
    _mark_snapshot_valid(body, target)

    if active:
        preset.setdefault("params", {})["activesnapshot"] = target

    if clone_from is not None:
        src = _resolve_snapshot_index(body, clone_from)
        if not (0 <= src < HSP_SNAPSHOT_SLOTS):
            raise MutateError(
                f"clone_from index {src} out of range "
                f"(0..{HSP_SNAPSHOT_SLOTS - 1}).")
        if not _is_configured(body, src):
            raise MutateError(
                f"clone_from snapshot {clone_from!r} is not configured "
                f"(no name) — nothing to copy.")
        if src == target:
            raise MutateError("clone_from cannot be the target snapshot.")
        for _kind, w in _iter_snapshot_wrappers(body):
            snaps = w["snapshots"]
            if len(snaps) == HSP_SNAPSHOT_SLOTS:
                snaps[target] = snaps[src]
                w["value"] = snaps[_clamped_active_snapshot(body, len(snaps))]
        _mark_snapshot_valid(body, target)

    _apply_snapshot_content(body, target, library, enable=enable,
                            disable=disable, params=params, output=output)

    if active:
        _resync_values_to_active(body)
    return []


def remove_snapshot(
    body: dict[str, Any],
    *,
    index: int | None = None,
    name: str | None = None,
) -> list[str]:
    """Remove (unconfigure) a snapshot scene, in place — the inverse of
    `set_snapshot`'s create.

    Reverts the slot's name to its `Snap N` placeholder, sets `valid: false`,
    and reverts every per-snapshot array slot to the HOME scene — snapshot 0,
    the base anchor `view` itself reads a param's base from (`_output_base`) —
    so the removed slot stops carrying its own overrides (and does NOT inherit
    whatever scene happened to be active). If the removed slot was the active
    snapshot, `activesnapshot` falls back to 0. Errors if the slot is not
    CONFIGURED (no name — mirrors `remove_footswitch`). The 8-slot meta is
    kept; only the one slot's name/valid and the per-snapshot arrays change.

    Removing snapshot 0 itself is a near no-op on the arrays (it IS the base
    anchor, so there is nothing to revert it to) — only its name/valid clear.
    """
    target = _resolve_snapshot_target(body, index, name)
    if not _is_configured(body, target):
        raise MutateError(
            f"Snapshot {index if index is not None else name!r} is not "
            f"configured (no name) — nothing to remove.")

    params = body.setdefault("preset", {}).setdefault("params", {})
    if _active_snapshot(body) == target:
        params["activesnapshot"] = 0
    # Revert the slot to the HOME scene (snapshot 0), not the active one: an
    # active non-home scene must not bleed its overrides into the removed slot.
    for kind, w in _iter_snapshot_wrappers(body):
        snaps = w["snapshots"]
        if len(snaps) != HSP_SNAPSHOT_SLOTS:
            continue
        snaps[target] = snaps[0]
        w["value"] = snaps[_clamped_active_snapshot(body, len(snaps))]

    meta = _snapshot_meta(body)
    meta[target]["name"] = f"Snap {target + 1}"
    meta[target]["valid"] = False
    return []


# --- add_block / remove_block -----------------------------------------------

def _is_parallel_routed(path_dict: dict[str, Any]) -> bool:
    """True if `path_dict` contains a `split`/`join` structural block --
    i.e. this path has a parallel-routed lane 1 branch."""
    return any(
        isinstance(path_dict.get(k), dict) and path_dict[k].get("type") in ("split", "join")
        for k in _bnn_keys(path_dict)
        if flowparams.lane_pos(k)[0] == 0
    )


def _lane0_chain(path_dict: dict[str, Any]) -> list[str]:
    """Lane-0 keys (blocks AND splits/joins) in chain order."""
    return sorted(
        (k for k in _bnn_keys(path_dict) if flowparams.lane_pos(k)[0] == 0),
        key=lambda k: path_dict[k].get("position", flowparams.lane_pos(k)[1]),
    )


def _split_spans(path_dict: dict[str, Any], chain: list[str]) -> list[tuple[int, int]] | None:
    """`(split_index, end_index)` into `chain` for every split region: each
    split paired with its join in grid order (as `untranscode._endpoint_pointers`
    pairs them), and an unpaired split -- a USB tap, whose B side runs to
    b27 -- spanning to the end of the lane (`end_index == len(chain)`).
    `None` for a join with no split before it (wiring we can't reason about).

    Lane-0 positions STRICTLY inside a span are the split region: an edit
    there would change what the branch hears, and lane 1 is not renumbered.
    """
    spans: list[tuple[int, int]] = []
    open_splits: list[int] = []
    for i, k in enumerate(chain):
        typ = path_dict[k].get("type")
        if typ == "split":
            open_splits.append(i)
        elif typ == "join":
            if not open_splits:
                return None
            spans.append((open_splits.pop(), i))
    return spans + [(s, len(chain)) for s in open_splits]


def _repoint_splits(path_dict: dict[str, Any], key_map: dict[str, str]) -> None:
    """Rewrite split/join `branch`/`endpoint` pointers after lane 0 moved
    (`key_map`: old key -> new key, already applied to `path_dict`).

    The pointers name `bNN` keys (see `generate._emit_splits`): `endpoint` is
    the partner, `branch` a lane-1 key -- or the partner when no lane-1 block
    sits in the region. Lane 1 is never renumbered here, so a lane-1 `branch`
    stays put (`layout.follow_splits` moves it after), EXCEPT a split's `branch` aimed at the empty row-1 slot
    beneath it (`b{14+pos}`, what `to-hsp` writes for a split with nothing
    in its region, e.g. a pulled USB tap): it follows the split, or the
    transcoder keeps feeding row 1 from the column the split left.
    """
    for old, new in key_map.items():
        bnn = path_dict[new]
        if bnn.get("type") not in ("split", "join"):
            continue
        beneath = f"b{14 + int(old[1:]):02d}"
        for ptr in ("branch", "endpoint"):
            if bnn.get(ptr) in key_map:
                bnn[ptr] = key_map[bnn[ptr]]
        if (bnn.get("type") == "split" and bnn.get("branch") == beneath
                and beneath not in path_dict):
            bnn["branch"] = f"b{14 + int(new[1:]):02d}"


def _find_block(model: str, library: Library) -> Block:
    try:
        return library.find_block(model)
    except (KeyError, LookupError) as exc:
        raise MutateError(str(exc)) from exc


def _renumber_lane(path_dict: dict[str, Any], lane: int, ordered: list[dict[str, Any]],
                   positions: list[int] | None = None) -> dict[int, str]:
    """Replace every `bNN` entry in `path_dict` for `lane` with `ordered`
    (already in the desired final sequence), assigning each entry its
    `position` and `bNN` key (`b01..b12` for lane 0, `b15..b26` for lane 1 --
    lane 1 numbering starts at pos=1, i.e. `b15`; `b14` is never assigned,
    matching `generate._assign_positions`). Returns {index-in-ordered:
    new_key} for caller bookkeeping.

    `positions` gives the grid position for each entry of `ordered` and must
    be strictly increasing -- this is how a lane keeps its recorded layout
    (gaps included) across an edit. `None` re-packs the lane onto 1..n,
    which is what `generate` authors and the only shape a caller with no
    layout to preserve can produce.
    """
    if positions is None:
        positions = list(range(1, len(ordered) + 1))
    if len(positions) != len(ordered):
        # A zip() here would silently DELETE the tail of the lane.
        raise MutateError(
            f"Lane {lane}: {len(ordered)} blocks but {len(positions)} positions."
        )
    if positions and positions[-1] > _MAX_LANE_SLOTS:
        raise LaneFullError(
            f"Lane {lane} would have {len(ordered)} blocks; only "
            f"{_MAX_LANE_SLOTS} user slots "
            f"(b{14 * lane + 1:02d}..b{14 * lane + _MAX_LANE_SLOTS:02d}) available."
        )
    for k in _bnn_keys(path_dict):
        if flowparams.lane_pos(k)[0] == lane:
            del path_dict[k]

    new_keys: dict[int, str] = {}
    for i, (bnn, pos) in enumerate(zip(ordered, positions)):
        bnn["position"] = pos
        new_key = f"b{14 * lane + pos:02d}"
        path_dict[new_key] = bnn
        new_keys[i] = new_key
    return new_keys


def _insert_positions(positions: list[int], insert_at: int) -> list[int] | None:
    """Grid positions for a lane after inserting one block at chain index
    `insert_at`, keeping every existing block on the slot it already
    occupies wherever the row has room.

    `positions` is the lane's current occupied slots, ascending. The new
    block goes next to its predecessor and the unbroken run of blocks in the
    way slides ONE slot into the nearest empty one, stopping there -- which
    is what the hardware does when you insert into a row, and why a gap gets
    used instead of the whole row moving. 64 of Line 6's 66 factory presets
    ship a gapped row, so "preserve" is the common case, not the exotic one.

    The run can slide either way, and the shorter move wins (ties go right,
    the historical direction). Sliding LEFT matters more than it sounds: a
    row like `[1,2,3,4,5,6,12]` (factory 2A) is boxed in on the right for an
    append, and without the left slide the whole row re-packs -- one block
    moving beats seven, and on this corpus the right-only version fell back
    for two thirds of appends.

    Returns `None` for coordinates it cannot reason about (not ascending,
    duplicated, below slot 1) and for a lane with no empty slot at all --
    the caller re-packs, which for a FULL lane is the pre-existing
    "12 user slots" error rather than a silent move. Boxed in on both sides
    and the lane not full cannot happen: exhausted over all 4096 subsets of
    slots 1..12 x every insert index, the only `None`s are the 12-block
    rows, and 46% of inserts move nobody at all.
    """
    if positions and (positions != sorted(set(positions)) or positions[0] < 1):
        return None
    lo = positions[insert_at - 1] if insert_at else 0

    right = lo + 1                       # nearest empty slot above `lo`
    for p in positions[insert_at:]:
        if p != right:
            break
        right += 1
    left = lo                            # nearest empty slot below `lo`
    for p in reversed(positions[:insert_at]):
        if p != left:
            break
        left -= 1

    can_right, can_left = right <= _MAX_LANE_SLOTS, left >= 1
    if can_right and (not can_left or right - lo - 1 <= lo - left):
        # new block at lo+1; the run (lo, right) each move up one.
        return (positions[:insert_at] + [lo + 1]
                + [p + 1 if p < right else p for p in positions[insert_at:]])
    if can_left:
        # new block at lo; the run [left, lo] each move down one.
        return ([p - 1 if p > left else p for p in positions[:insert_at]]
                + [lo] + positions[insert_at:])
    return None


def _midi_records(body: dict[str, Any]) -> list:
    """The ``preset._helixgen_midi`` list, or ``[]`` when absent/malformed."""
    recs = (body.get("preset") or {}).get("_helixgen_midi")
    return recs if isinstance(recs, list) else []


def _remap_midi_positions(
    body: dict[str, Any], fi: int, lane: int,
    pos_map: dict[int, int], *, removed_pos: int | None = None,
) -> None:
    """Reconcile ``preset._helixgen_midi`` coordinates after a lane renumber.

    The MIDI records live OUTSIDE the block dicts (unlike FS/EXP controllers,
    which ride inside the block's own wrappers and survive `_renumber_lane`
    for free), so every renumbering path must remap them or the bindings go
    stale — `bridge._hsp_midi_by_coord` keys strictly on ``(path, lane, pos)``
    and a stale record is silently dropped on install/sync (or worse,
    mis-targets whatever lands on the old coordinate).

    ``pos_map`` maps each surviving block's OLD key-derived position to its
    NEW position; a block that did not move needs no entry. ``removed_pos``
    (if given) is the deleted block's old position: records targeting it are
    DROPPED with a stderr warning naming the CC. Records at a position in
    neither set were already dangling and are left untouched.
    """
    recs = _midi_records(body)
    if not recs:
        return
    import sys
    kept: list = []
    for rec in recs:
        if (isinstance(rec, dict) and rec.get("path") == fi
                and rec.get("lane") == lane
                and isinstance(rec.get("pos"), int)
                and not isinstance(rec.get("pos"), bool)):
            old = rec["pos"]
            if removed_pos is not None and old == removed_pos:
                what = ("bypass" if rec.get("param") is None
                        else f"param {rec.get('param')!r}")
                print(
                    f"warning: removed block {rec.get('block')!r} carried a "
                    f"MIDI CC {rec.get('cc')} {what} binding; binding dropped.",
                    file=sys.stderr,
                )
                continue
            if old in pos_map:
                rec["pos"] = pos_map[old]
        kept.append(rec)
    recs[:] = kept


def add_block(
    body: dict[str, Any],
    model: str,
    library: Library,
    *,
    path: int = 0,
    after: str | None = None,
    params: dict[str, Any] | None = None,
    warnings_out: list[str] | None = None,
) -> str:
    """Insert a new block into `body.preset.flow[path]`'s main (lane-0)
    chain, in place, and return its new `bNN` key.

    `model` resolves via `Library.find_block` (display name, alias, or
    model_id). The `bNN` skeleton is synthesized by `generate._to_hsp_bnn`
    (correct `type`/wrapped param defaults/`@enabled`) — reused rather than
    duplicated, per the Task 1a slot-skeleton decision.

    `after=None` appends to the end of the chain; `after="<name>"` inserts
    immediately following that block (resolved the same way `resolve_slot`
    resolves any other block reference, narrowed to this `path`/lane 0).

    The lane keeps the grid layout it records: the new block goes next to its
    predecessor and only the unbroken run of blocks in the way slides one
    slot into the nearest gap (see `_insert_positions` — the same thing the
    hardware does, and what keeps a `device to-hsp` import from being
    re-packed by its first edit, bead hgc-hhp). Key order therefore keeps
    matching chain order either way (device- and decompile-relied-upon; see
    `decompile._bnn_keys`).

    A lane whose coordinates cannot be honoured at all (see
    `_insert_positions`) re-packs onto `b01..bn` — the historical behaviour,
    since the alternative is refusing an edit that used to work — reported
    on stderr, or appended to `warnings_out` when given (the `patch --json`
    warnings list), because a re-pack is the one outcome here that moves
    blocks the caller did not ask to move. A FULL lane still raises.
    """
    flow = (body.get("preset") or {}).get("flow") or []
    if not (0 <= path < len(flow)) or not isinstance(flow[path], dict):
        raise MutateError(f"Path {path} not in body flow (flow has {len(flow)} path(s)).")
    path_dict = flow[path]

    block = _find_block(model, library)
    lane = 0

    existing_keys = _lane0_chain(path_dict)
    ordered = [path_dict[k] for k in existing_keys]

    if after is None:
        insert_at = len(ordered)
    else:
        after_fi, after_key, _si = resolve_slot(body, after, library, path=path, lane=lane)
        insert_at = existing_keys.index(after_key) + 1

    spans = _split_spans(path_dict, existing_keys)
    if spans is None or any(s < insert_at <= e for s, e in spans):
        raise MutateError(
            "add_block not supported inside a split region or on lane 1 yet "
            f"(path {path} contains a split/join)."
        )

    new_bnn = _to_hsp_bnn(block, params or {}, position=0, path_index=lane)
    with _atomic(body):
        regions = branch_regions(path_dict)
        key_map = _insert_lane0(body, path, insert_at, new_bnn, warnings_out)[1]
        _follow(body, path, regions, key_map)
    return _key_of(path_dict, new_bnn)


@contextmanager
def _atomic(body: dict[str, Any]):
    """Put `preset` back as it was if the edit raises part-way."""
    before = copy.deepcopy(body["preset"])
    try:
        yield
    except BaseException:
        body["preset"] = before
        raise


def _key_of(path_dict: dict[str, Any], bnn: dict[str, Any]) -> str:
    return next(k for k, v in path_dict.items() if v is bnn)


def _follow(body: dict[str, Any], path: int, regions: Any, key_map: dict[str, str]) -> None:
    if not follow_splits(body, path, regions, key_map):
        raise LaneFullError(
            f"Path {path} has no room to keep its parallel branch between its "
            f"split and join after this edit.")


def _insert_lane0(body: dict[str, Any], path: int, insert_at: int, new_bnn: dict[str, Any],
                  warnings_out: list[str] | None) -> tuple[str, dict[str, str]]:
    """Put `new_bnn` at chain index `insert_at` of path `path`'s lane 0, keeping
    the lane's layout (`_insert_positions`), and rewrite split pointers and MIDI
    records to match. Returns `(new key, {old key: new key})` for the lane's
    existing entries. Callers check split regions and capacity first."""
    path_dict = body["preset"]["flow"][path]
    existing_keys = _lane0_chain(path_dict)
    ordered = [path_dict[k] for k in existing_keys]
    ordered.insert(insert_at, new_bnn)

    old_positions = [flowparams.lane_pos(k)[1] for k in existing_keys]
    positions = _insert_positions(old_positions, insert_at)
    if positions is None:
        new_keys = _renumber_lane(path_dict, 0, ordered)   # raises if lane full
        msg = (f"path {path} records grid coordinates that cannot be honoured "
               f"(not ascending, duplicated, or off-grid); re-packing its "
               f"blocks onto b01..b{len(ordered):02d}.")
        if warnings_out is None:
            import sys
            print(f"warning: {msg}", file=sys.stderr)
        else:
            warnings_out.append(msg)
        # Re-packed: index j in existing_keys lands at j+1, +1 more past the insert.
        pos_map = {p: (j + 1 if j < insert_at else j + 2)
                   for j, p in enumerate(old_positions)}
    else:
        new_keys = _renumber_lane(path_dict, 0, ordered, positions)
        pos_map = dict(zip(old_positions,
                           positions[:insert_at] + positions[insert_at + 1:]))
    key_map = {old: new_keys[j if j < insert_at else j + 1]
               for j, old in enumerate(existing_keys)}
    _repoint_splits(path_dict, key_map)
    _remap_midi_positions(body, path, 0, pos_map)
    return new_keys[insert_at], key_map


def remove_block(
    body: dict[str, Any],
    block: str,
    library: Library,
    *,
    path: int | None = None,
    lane: int | None = None,
    pos: int | None = None,
) -> None:
    """Delete a placed block from `body`, in place, leaving the rest of the
    lane exactly where it is.

    Removing a block frees its grid slot and nothing else needs to move —
    key order still matches chain order with a hole in it, which is what a
    real preset looks like (64 of Line 6's 66 factory presets ship a gapped
    row) and what the hardware leaves behind when you delete a block. The
    lane used to be re-packed onto `b01..bn` here, which silently moved
    every later block off the slot the user put it on (bead hgc-hhp).
    """
    fi, key, _si = resolve_slot(body, block, library, path=path, lane=lane, pos=pos)
    path_dict = body["preset"]["flow"][fi]
    del_lane, del_pos = flowparams.lane_pos(key)
    if del_lane == 1:
        refused = _is_parallel_routed(path_dict)
    else:
        chain = _lane0_chain(path_dict)
        spans = _split_spans(path_dict, chain)
        i = chain.index(key)
        refused = spans is None or any(s < i < e for s, e in spans)
    if refused:
        raise MutateError(
            "remove_block not supported inside a split region or on lane 1 yet "
            f"(path {fi} contains a split/join)."
        )
    del path_dict[key]
    # Nothing moved, so the only MIDI records to reconcile are the removed
    # block's own — they are dropped, with a warning.
    _remap_midi_positions(body, fi, del_lane, {}, removed_pos=del_pos)


# --- wrap_in_split / unwrap_split ----------------------------------------------

def _wire_bnn(kind: str, model: str, params: dict[str, Any] | None) -> dict[str, Any]:
    """A split/join bNN skeleton, shaped exactly as `generate._emit_splits` writes
    it (pointers and position are filled in by the caller)."""
    params = dict(params or {})
    try:
        flowparams.validate_wire_params(model, params)
    except ValueError as exc:
        raise MutateError(f"{kind}: {exc}") from exc
    params = flowparams.coerce_wire_params(model, params)
    return {"@enabled": {"value": True}, "type": kind, "position": 0, "path": 0,
            "slot": [{"model": model, "@enabled": {"value": True},
                      "params": {k: {"value": v} for k, v in params.items()}}]}


def wrap_in_split(
    body: dict[str, Any],
    block: str,
    sibling: str,
    library: Library,
    *,
    path: int | None = None,
    lane: int | None = None,
    pos: int | None = None,
    sibling_params: dict[str, Any] | None = None,
    sibling_ir: str | None = None,
    irs: Any = None,
    split_type: str = "y",
    split_params: dict[str, Any] | None = None,
    join_params: dict[str, Any] | None = None,
    warnings_out: list[str] | None = None,
) -> dict[str, str]:
    """Put a placed lane-0 `block` inside a new split, beside a new lane-1
    `sibling`: `split -> [block | sibling] -> join`, in place. Returns the
    bNN keys `{"split", "block", "sibling", "join"}`.

    Lane 0 gets the split right before `block` and the join right after it,
    each inserted the way `add_block` inserts (the run in the way slides one
    slot, split pointers and MIDI records follow). The sibling goes directly
    beneath `block`, between the split and join columns, where `generate` puts
    it (the next free lane-1 slot if that one is taken). The split/join are shaped
    as `generate._emit_splits` writes them, so wrapping a generated chain gives
    the body the equivalent split recipe generates. `sibling_ir` (a wav
    basename or hash, resolved against `irs` like `set_ir`) binds an IR
    sibling's `irhash`.

    Refuses (`MutateError`) a `block` on lane 1 or already inside a split
    region; raises `LaneFullError` when lane 0 has no room for the split and
    join or lane 1 none for the sibling. The body is untouched on any error.
    """
    fi, key, _si = resolve_slot(body, block, library, path=path, lane=lane, pos=pos)
    path_dict = body["preset"]["flow"][fi]
    if flowparams.lane_pos(key)[0] != 0:
        raise MutateError(f"Block {block!r} is on lane 1; only a lane-0 block can be wrapped.")
    chain = _lane0_chain(path_dict)
    i = chain.index(key)
    spans = _split_spans(path_dict, chain)
    if spans is None or any(s < i < e for s, e in spans):
        raise MutateError(f"Block {block!r} is already inside a split region (path {fi}).")
    if len(chain) + 2 > _MAX_LANE_SLOTS:
        raise LaneFullError(
            f"Lane 0 of path {fi} has {len(chain)} entries; a split and join need "
            f"2 more of its {_MAX_LANE_SLOTS} user slots.")

    sib_block = _find_block(sibling, library)
    validate_params(sib_block, sibling_params or {})
    irhash = None
    if sibling_ir is not None:
        if not sib_block.model_id.startswith(IR_MODEL_PREFIX):
            raise MutateError(f"Sibling {sibling!r} is not an IR block; sibling_ir needs one.")
        try:
            irhash = _resolve_irhash(block_default=None, spec_ir=sibling_ir, irs=irs)
        except GenerateError as exc:
            raise MutateError(str(exc)) from exc
    if split_type not in flowparams.SPLIT_TYPES:
        raise MutateError(f"Unknown split type {split_type!r}; "
                          f"valid: {sorted(flowparams.SPLIT_TYPES)}.")
    split = _wire_bnn("split", flowparams.SPLIT_TYPES[split_type], split_params)
    join = _wire_bnn("join", flowparams.JOIN_MODEL, join_params)
    sib_bnn = _to_hsp_bnn(sib_block, sibling_params or {}, position=0,
                          path_index=1, irhash=irhash)

    wrapped = path_dict[key]
    with _atomic(body):
        align_branches(body, [fi])     # a stray branch would cross the new one
        regions = branch_regions(path_dict)
        _, first = _insert_lane0(body, fi, i, split, warnings_out)
        _, second = _insert_lane0(body, fi, i + 2, join, warnings_out)
        _follow(body, fi, regions, {a: second[b] for a, b in first.items()})
        lane1 = {p for ln, p in map(flowparams.lane_pos, _bnn_keys(path_dict)) if ln == 1}
        sib_pos = flowparams.lane_pos(_key_of(path_dict, wrapped))[1]
        if sib_pos in lane1:
            sib_pos = max(lane1) + 1
        if sib_pos > _MAX_LANE_SLOTS:
            raise LaneFullError(f"Lane 1 of path {fi} has no free slot for the sibling.")
        sib_key = f"b{14 + sib_pos:02d}"
        sib_bnn["position"] = sib_pos
        path_dict[sib_key] = sib_bnn
        split_key, join_key = _key_of(path_dict, split), _key_of(path_dict, join)
        split.update(branch=sib_key, endpoint=join_key)
        join.update(branch=sib_key, endpoint=split_key)
    return {"split": split_key, "block": _key_of(path_dict, wrapped),
            "sibling": sib_key, "join": join_key}


def _close_up(positions: list[int], freed: int) -> list[int]:
    """`positions` (ascending) with the unbroken run right after the freed
    slot slid back one -- undoing the slide `_insert_positions` makes."""
    out, nxt = [], freed + 1
    for p in positions:
        if p == nxt:
            out.append(p - 1)
            nxt += 1
        else:
            out.append(p)
    return out


def unwrap_split(
    body: dict[str, Any],
    block: str,
    library: Library,
    *,
    path: int | None = None,
    lane: int | None = None,
    pos: int | None = None,
    warnings_out: list[str] | None = None,
) -> str:
    """The inverse of `wrap_in_split`, in place: `block` must be the only lane-0
    block of a split region whose B lane holds exactly one lane-1 block; the
    split, the join and that lane-1 block are deleted and `block`'s new key is
    returned.

    Each freed lane-0 slot pulls the unbroken run right after it back one
    slot, undoing the slide the wrap's inserts made: on a lane the wrap slid
    right (always, on a packed generated lane) the original keys come back
    exactly. Split pointers and MIDI records follow; the deleted sibling's
    MIDI records are dropped with a warning, as `remove_block` does.
    """
    fi, key, _si = resolve_slot(body, block, library, path=path, lane=lane, pos=pos)
    path_dict = body["preset"]["flow"][fi]
    chain = _lane0_chain(path_dict) if flowparams.lane_pos(key)[0] == 0 else []
    i = chain.index(key) if key in chain else -1
    region = next(((s, e) for s, e in _split_spans(path_dict, chain) or []
                   if s < i < e < len(chain)), None)
    if region is None:
        raise MutateError(f"Block {block!r} is not inside a split/join region.")
    s, e = region
    split_key, join_key = chain[s], chain[e]
    if e - s != 2:
        raise MutateError(f"The split around {block!r} holds other lane-0 blocks too.")
    sib = path_dict[split_key].get("branch")
    if not (isinstance(sib, str) and sib in path_dict and flowparams.lane_pos(sib)[0] == 1
            and path_dict[join_key].get("branch") == sib):
        raise MutateError(
            f"The split around {block!r} must hold exactly one lane-1 block to unwrap.")

    for k in (split_key, join_key, sib):
        del path_dict[k]
    _remap_midi_positions(body, fi, 1, {}, removed_pos=flowparams.lane_pos(sib)[1])
    regions = branch_regions(path_dict)
    keys = [k for k in chain if k not in (split_key, join_key)]
    old = [flowparams.lane_pos(k)[1] for k in keys]
    new = _close_up(_close_up(old, flowparams.lane_pos(join_key)[1]), flowparams.lane_pos(split_key)[1])
    new_keys = _renumber_lane(path_dict, 0, [path_dict[k] for k in keys], new)
    _repoint_splits(path_dict, {k: new_keys[j] for j, k in enumerate(keys)})
    _remap_midi_positions(body, fi, 0, dict(zip(old, new)))
    kept = path_dict[new_keys[keys.index(key)]]
    _follow(body, fi, regions, {k: new_keys[j] for j, k in enumerate(keys)})
    return _key_of(path_dict, kept)


# --- swap_model --------------------------------------------------------------

def swap_model(
    body: dict[str, Any],
    old: str,
    new: str,
    library: Library,
    *,
    path: int | None = None,
    lane: int | None = None,
    pos: int | None = None,
) -> list[str]:
    """Replace a placed block's model with another of the same category, in
    place, and return a list of human-readable warnings for anything that
    could not be carried over.

    Ports `patch.swap_model`'s semantics (same-category-only; carry params
    the target shares by name; warn on any dropped) onto an `.hsp` slot dict
    instead of a spec-json block entry. Because slots are already wrapped
    (`{"value": x}` / `{"controller": {...}, "value": x}`), a carried param
    keeps its controller assignment (e.g. an EXP-driven "Drive") intact --
    spec-level `patch.swap_model` has no such wrapper to preserve.

    `old` resolves like any other `resolve_slot` reference (narrowed by
    `path`/`lane`/`pos`); `new` resolves via `Library.find_block` (display
    name, alias, or model_id) but need not be placed anywhere.

    If the resolved slot carries an `irhash` and the target is not an IR
    block (`HX2_ImpulseResponse*`), the `irhash` is dropped with a warning
    -- an IR reference on a non-IR block is meaningless.
    """
    fi, key, si = resolve_slot(body, old, library, path=path, lane=lane, pos=pos)
    slot = _slot_dict(body, fi, key, si)

    old_block = library.load_block(_translate_model_id(slot.get("model", "")))
    new_block = _find_block(new, library)

    if old_block.category != new_block.category:
        raise MutateError(
            f"Cannot swap {old!r} ({old_block.category}) for {new!r} "
            f"({new_block.category}): categories differ."
        )

    warnings: list[str] = []
    old_params: dict[str, Any] = slot.get("params") or {}
    new_keys = set(new_block.params.keys())
    dropped = sorted(set(old_params) - new_keys)
    if dropped:
        warnings.append(
            f"swap {old!r}→{new!r}: dropped param(s) {dropped} not on target."
        )

    new_params: dict[str, Any] = {
        k: {"value": v}
        for k, v in authoring_defaults(new_block).items()
        if k in new_block.params
    }
    new_params.update({k: v for k, v in old_params.items() if k in new_keys})

    slot["model"] = translate_to_hsp(new_block.model_id)
    slot["params"] = new_params

    if "irhash" in slot and not new_block.model_id.startswith(IR_MODEL_PREFIX):
        del slot["irhash"]
        warnings.append(f"swap {old!r}→{new!r}: dropped IR (target is not an IR block).")

    # Reconcile MIDI records targeting this coordinate (they live outside the
    # block dicts, unlike FS/EXP controllers which ride inside the param
    # wrappers and were carried above): a binding whose param the new model
    # lacks is dropped with a warning (same style as the dropped-param warning);
    # survivors get their stored block name refreshed so the record stays
    # self-consistent with what now sits at the coordinate.
    swap_lane, swap_pos = flowparams.lane_pos(key)
    recs = _midi_records(body)
    if recs:
        kept: list = []
        for rec in recs:
            if (isinstance(rec, dict) and rec.get("path") == fi
                    and rec.get("lane") == swap_lane and rec.get("pos") == swap_pos):
                pname = rec.get("param")
                if pname is not None and pname not in new_block.params:
                    warnings.append(
                        f"swap {old!r}→{new!r}: dropped MIDI CC {rec.get('cc')} "
                        f"binding on param {pname!r} not on target."
                    )
                    continue
                rec["block"] = new_block.display_name or new_block.model_id
            kept.append(rec)
        recs[:] = kept

    return warnings


# --- set_ir --------------------------------------------------------------

def set_ir(
    body: dict[str, Any],
    block: str,
    ir: str,
    library: Library,
    irs: Any,
    *,
    path: int | None = None,
    lane: int | None = None,
    pos: int | None = None,
) -> None:
    """Bind a registered IR to a placed IR block's `irhash`, in place.

    Ports `generate._resolve_irhash`'s resolution: `ir` may be a wav
    basename (looked up in `irs`' mapping) or a 32-char hex hash (used
    directly, with a stderr warning if unregistered -- the device may
    already hold it). Raises `MutateError` if `block` does not resolve to
    an `HX2_ImpulseResponse*` block, or if `ir` cannot be resolved.
    """
    fi, key, si = resolve_slot(body, block, library, path=path, lane=lane, pos=pos)
    slot = _slot_dict(body, fi, key, si)

    lib_block = library.load_block(_translate_model_id(slot.get("model", "")))
    if not lib_block.model_id.startswith(IR_MODEL_PREFIX):
        raise MutateError(
            f"Block {block!r} ({lib_block.category}) is not an IR block; "
            f"set_ir only applies to HX2_ImpulseResponse* blocks."
        )

    try:
        irhash = _resolve_irhash(block_default=None, spec_ir=ir, irs=irs)
    except GenerateError as exc:
        raise MutateError(str(exc)) from exc

    slot["irhash"] = irhash


# --- set_trails ------------------------------------------------------------

def set_trails(
    body: dict[str, Any],
    block: str,
    trails: bool,
    library: Library,
    *,
    path: int | None = None,
    lane: int | None = None,
    pos: int | None = None,
) -> None:
    """Set a delay/reverb block's harness `Trails` (spillover) flag, in place.

    Ports the trails branch of `generate._to_hsp_bnn`: the value lives at
    `bNN.harness.params.Trails`, not on the slot. If the bNN has no verbatim
    harness yet, one is synthesized with the device constants observed
    across real exports; an existing harness has only its `Trails` entry
    overwritten. Raises `MutateError` for any block whose category is not
    `delay` or `reverb`.
    """
    fi, key, si = resolve_slot(body, block, library, path=path, lane=lane, pos=pos)
    bnn = body["preset"]["flow"][fi][key]
    slot = bnn["slot"][si]

    lib_block = library.load_block(_translate_model_id(slot.get("model", "")))
    if not flowparams.trails_capable(lib_block.category, lib_block.model_id):
        raise MutateError(
            f"Block {block!r} has category {lib_block.category!r}; trails "
            f"(harness spillover) applies only to delay, reverb, and FX-Loop "
            f"blocks."
        )

    _apply_trails_harness(bnn, bool(trails))


# --- set_input ---------------------------------------------------------------

def set_input(body: dict[str, Any], path: int, jack: str) -> None:
    """Rewrite one path's input-endpoint (`b00`) jack routing, in place.

    `jack` is a logical mode ("inst1"/"inst2"/"both"/"none"/"mic"), resolved to a
    Stadium input model via `controllers.resolve_input_model` (keyed by the
    chassis's `meta.device_id`, defaulting to Stadium XL). Ports
    `generate._rewrite_input_endpoint`, which also reshapes `b00`'s params
    between the mono and stereo wrapper shapes when the target's
    channel-count differs from the current model's.
    """
    # Coerce `path` before the range check (hgc-2kw.3): a 1-element list/tuple
    # `[N]` -> N (CLI multi-value quirk), a float like 1.7 -> 1, so a bad shape
    # gives a clean MutateError instead of a raw TypeError from the comparison.
    if isinstance(path, (list, tuple)) and len(path) == 1:
        path = path[0]
    if isinstance(path, bool) or not isinstance(path, (int, float)):
        raise MutateError(f"path must be an integer (got {path!r}).")
    try:
        path = int(path)
    except (ValueError, OverflowError):  # nan / inf: keep the clean-error contract
        raise MutateError(f"path must be a finite integer (got {path!r}).") from None

    flow = (body.get("preset") or {}).get("flow") or []
    if not (0 <= path < len(flow)) or not isinstance(flow[path], dict):
        raise MutateError(f"Path {path} not in body flow (flow has {len(flow)} path(s)).")

    # Warn when re-jacking a path that already carries processing blocks
    # (hgc-2kw.6): set_input only rewrites the input endpoint — it does not
    # clear them, and re-jacking a path that carries an amp silences that amp.
    occupied = [k for k, v in flow[path].items()
                if k[:1] == "b" and k[1:].isdigit() and isinstance(v, dict)
                and v.get("type") not in ("input", "output")]
    if occupied:
        import sys
        print(f"warning: path {path} already carries {len(occupied)} processing "
              f"block(s); set_input re-jacks its input but does not clear them "
              f"(re-jacking a path that carries an amp silences that amp).",
              file=sys.stderr)

    device_id = _chassis_device_id(body)
    try:
        target_model = controllers.resolve_input_model(device_id, jack)
    except ControllerError as exc:
        raise MutateError(str(exc)) from exc

    try:
        _rewrite_input_endpoint(flow[path], target_model)
    except GenerateError as exc:
        raise MutateError(str(exc)) from exc


# --- controller wiring: wire_footswitch / wire_expression ----

def _validate_fs_args(behavior, curve, color, param, min, max, block) -> None:
    """Validate footswitch-assignment arguments; raise ``MutateError`` on any
    bad ``behavior``/``curve``/``color`` or missing/misapplied ``min``/``max``
    (mirrors the spec-side validation)."""
    if behavior not in ("latching", "momentary"):
        raise MutateError(
            f"Unknown footswitch behavior {behavior!r}; must be 'latching' or 'momentary'."
        )
    if curve is not None and curve not in controllers.CURVES:
        raise MutateError(
            f"Unknown curve {curve!r}; must be one of {list(controllers.CURVES)}."
        )
    if color is not None and color not in controllers.FS_COLORS:
        raise MutateError(
            f"Unknown footswitch color {color!r}; "
            f"must be one of {sorted(controllers.FS_COLORS)}."
        )
    if param is not None and not all(
        isinstance(v, (int, float)) and not isinstance(v, bool) for v in (min, max)
    ):
        raise MutateError(
            f"FS param target {block!r}.{param!r} requires numeric min and max "
            f"(the two raw param values the switch toggles between)."
        )
    if param is None and (min is not None or max is not None):
        raise MutateError(
            "min/max apply only to param footswitch targets; a bypass "
            "assignment toggles the block on/off (mirrors spec validation)."
        )


def _write_fs_scribble(entry, switch, source_id, label, color) -> None:
    """Set a switch's scribble strip (``fs_label``/``fs_color``) in its
    ``sources`` entry, in place. Only the stomp banks (A ``0x010101NN`` / B
    ``0x010102NN``) have strips; a label/color on the toe switch or an EXP pedal
    would be silently invisible on the device — warn and keep the entry
    corpus-shaped (toe/EXP entries carry no ``fs_*`` keys)."""
    import sys
    if (source_id & 0xFFFFFF00) not in (0x01010100, 0x01010200):
        print(
            f"warning: switch {switch!r} has no scribble strip on the "
            f"device; its label/color will not be shown (only FS1–FS5 / "
            f"FS7–FS11 have strips).",
            file=sys.stderr,
        )
        return
    if label is not None and len(label) > controllers.FS_LABEL_MAX:
        print(
            f"warning: footswitch label {label!r} is "
            f"{len(label)} chars; the device shows at most "
            f"{controllers.FS_LABEL_MAX}.",
            file=sys.stderr,
        )
    # Full scribble-strip shape observed across real exports:
    # {bypass, fs_color, fs_label, fs_topidx}.
    entry.setdefault("fs_topidx", 0)
    entry["fs_label"] = label if label is not None else entry.get("fs_label", "")
    entry["fs_color"] = color if color is not None else entry.get("fs_color", "auto")


def wire_footswitch(
    body: dict[str, Any],
    switch: str,
    block: str,
    behavior: str,
    library: Library,
    *,
    path: int | None = None,
    lane: int | None = None,
    pos: int | None = None,
    param: str | None = None,
    min: float | None = None,
    max: float | None = None,
    curve: str | None = None,
    threshold: float | None = None,
    label: str | None = None,
    color: str | None = None,
) -> None:
    """Assign a physical footswitch to a placed block, in place.

    Without `param`, writes a `targetbypass` controller dict onto the block's
    bNN-level `@enabled` wrapper (the same wrapper `set_enabled` mutates).
    With `param` (plus numeric `min`/`max` in raw param units), writes a
    `param`-type controller onto that param's value wrapper instead — the
    switch then toggles the param between the two values (corpus-real; see
    `generate._build_fs_param_controller`). Either way the resolved source id
    is registered in `preset.sources`; `label`/`color` set that switch's
    scribble strip there (`fs_label` / `fs_color`).

    `switch` is a logical name — one of the assignable footswitches
    "FS1".."FS5" / "FS7".."FS11" (FS6 = MODE and FS12 = TAP/Tuner are reserved
    and rejected), or "EXP1Toe" for the expression-pedal toe/position switch
    (wah auto-engage) — resolved via `controllers.resolve_controller_source`
    against the chassis device_id. `curve` is a `controllers.CURVES` name;
    `threshold` sets the switch's flip point (both optional).

    Assignment is permissive (matches the device-validated original
    `generate._build_fs_assignments`): one switch may drive multiple blocks
    and params (a merge switch), and re-wiring a target to a different switch
    is last-wins. Only an invalid `behavior`/`curve`/`color` or an
    unresolvable `switch`/`block`/`param` raises `MutateError`.
    """
    _validate_fs_args(behavior, curve, color, param, min, max, block)
    fi, key, si = resolve_slot(body, block, library, path=path, lane=lane, pos=pos)
    device_id = _chassis_device_id(body)
    try:
        source_id = controllers.resolve_controller_source(device_id, switch)
    except ControllerError as exc:
        raise MutateError(str(exc)) from exc

    bnn = body["preset"]["flow"][fi][key]
    if param is not None:
        # FS → param toggle: attach the controller to the param's value wrapper.
        slot = _slot_dict(body, fi, key, si)
        lib_block = library.load_block(_translate_model_id(slot.get("model", "")))
        if param not in lib_block.params:
            raise MutateError(
                f"FS target {switch} → {block!r}.{param!r}: unknown param. "
                f"Known params: {sorted(lib_block.params.keys())}."
            )
        wrapped = (slot.get("params") or {}).get(param)
        if not isinstance(wrapped, dict):
            raise MutateError(
                f"Block {block!r} has no existing value for param {param!r}."
            )
        if _is_stereo_param(wrapped):
            raise MutateError(
                f"FS target {block!r}.{param!r}: stereo-shaped params are "
                f"not supported for footswitch assignment."
            )
        controller = _build_fs_param_controller(
            source_id, behavior, min, max, curve=curve, threshold=threshold)
    else:
        wrapped = bnn.get("@enabled")
        if not isinstance(wrapped, dict):
            wrapped = {"value": True}
            bnn["@enabled"] = wrapped
        controller = _build_fs_controller(
            source_id, behavior,
            position=controllers.is_position_switch(switch),
            curve=curve, threshold=threshold,
        )

    # Assignment is permissive, matching the device-validated behavior of the
    # original `generate._build_fs_assignments` (keyed by block; its source-id
    # set is deduped): the Stadium allows ONE switch to drive MULTIPLE targets
    # (a merge switch -- e.g. a wah and a volume both bound to `EXP1Toe`, or a
    # bypass plus a param), and re-wiring a target to a different switch is
    # last-wins. Real exports rely on both, so no conflict is raised here --
    # that would reject valid hardware configurations and break faithful
    # round-tripping.
    sources = body.setdefault("preset", {}).setdefault("sources", {})
    # Last-wins: if this target already carried a controller from a DIFFERENT
    # source (re-pointing a block to another switch), overwriting leaves the
    # old source orphaned -- a ghost scribble strip bound to nothing. Capture
    # it and prune below if nothing else still uses it.
    prev = wrapped.get("controller")
    prev_source = prev.get("source") if isinstance(prev, dict) else None
    wrapped["controller"] = controller
    if param is None and "snapshots" not in wrapped:
        # Snapshot-assign the bypass. A footswitch (or EXP toe) is a live,
        # non-snapshot actor on on/off: without a per-snapshot array the bypass
        # is global, so a stomp survives snapshot switches and snapshot recall is
        # path-dependent. A dense base-filled array pins the block in every
        # snapshot (factory presets snapshot-assign block bypass for the same
        # reason). The device treats a constant dense array as a real
        # assignment, so no transcoder change is needed. An authored VARYING
        # array (the block is disabled in some snapshot) is already present and
        # left untouched. A missing/null base is ENABLED, matching every other
        # layer (bridge._snap_bypass, generate, set_enabled) — not bool(None).
        base = wrapped.get("value")
        wrapped["snapshots"] = [True if base is None else bool(base)] * HSP_SNAPSHOT_SLOTS
    if prev_source is not None and prev_source != source_id:
        _prune_source_if_orphaned(body, prev_source)
    entry = sources.setdefault(str(source_id), {"bypass": False})
    if label is not None or color is not None:
        _write_fs_scribble(entry, switch, source_id, label, color)


def wire_expression(
    body: dict[str, Any],
    pedal: str,
    targets: list[dict[str, Any]],
    library: Library,
) -> None:
    """Sweep one or more block params with an expression pedal, in place.

    Ports `generate._build_exp_controller` + `_build_exp_assignments`: each
    target dict is `{"block", "param", "min"=0.0, "max"=1.0}` (plus optional
    `"path"`/`"lane"`/`"pos"` to disambiguate, matching `resolve_slot`, and
    optional `"curve"` — a `controllers.CURVES` name, default "linear").
    Writes a `param`-type controller dict onto the param's existing value
    wrapper and registers the pedal's source id in `preset.sources`.

    Raises `MutateError` for: an empty `targets` list or an unknown param.
    Assignment is last-wins (matches the device-validated
    original `generate._build_exp_assignments`): a repeated `(block, param)`
    within `targets`, or a param already driven by another pedal, is
    overwritten rather than rejected. Stereo-shaped params (`{"1": ..., "2":
    ...}`) are out of scope -- see `set_param`'s stereo handling, which this
    verb does not replicate.
    """
    if not isinstance(targets, list) or not targets:
        raise MutateError(
            "wire_expression requires a non-empty targets LIST of "
            "{'block','param'} dicts.")

    device_id = _chassis_device_id(body)
    try:
        source_id = controllers.resolve_controller_source(device_id, pedal)
    except ControllerError as exc:
        raise MutateError(str(exc)) from exc

    resolved: list[tuple] = []
    for i, target in enumerate(targets):
        if not isinstance(target, dict):
            raise MutateError(
                f"EXP target {i}: each target must be a {{'block','param',...}} "
                f"dict, got {target!r}.")
        if "block" not in target or "param" not in target:
            missing = [k for k in ("block", "param") if k not in target]
            raise MutateError(
                f"EXP target {i}: missing required field(s) {missing}.")
        block = target["block"]
        param = target["param"]
        # `min > max` is a valid inverted sweep (heel = max effect, toe = min);
        # real exports carry it and the original `_build_exp_controller` passed
        # it through untouched, so it is NOT rejected here.
        min_val = target.get("min", 0.0)
        max_val = target.get("max", 1.0)
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool)
                   for v in (min_val, max_val)):
            raise MutateError(
                f"EXP target {i} ({block!r}.{param!r}): min/max must be numeric "
                f"(the raw param values the sweep runs between).")
        curve = target.get("curve")
        if curve is not None and curve not in controllers.CURVES:
            raise MutateError(
                f"Unknown curve {curve!r}; must be one of {list(controllers.CURVES)}."
            )
        threshold = target.get("threshold")

        fi, key, si = resolve_slot(
            body, block, library,
            path=target.get("path"), lane=target.get("lane"), pos=target.get("pos"),
        )
        slot = _slot_dict(body, fi, key, si)
        lib_block = library.load_block(_translate_model_id(slot.get("model", "")))
        if param not in lib_block.params:
            raise MutateError(
                f"EXP target {pedal} → {block!r}.{param!r}: unknown param. "
                f"Known params: {sorted(lib_block.params.keys())}."
            )
        wrapped = (slot.get("params") or {}).get(param)
        if not isinstance(wrapped, dict):
            raise MutateError(
                f"Block {block!r} has no existing value for param {param!r}."
            )
        if _is_stereo_param(wrapped):
            raise MutateError(
                f"EXP target {block!r}.{param!r}: stereo-shaped params are "
                f"not supported for expression assignment."
            )
        # Last-wins: a param already carrying a controller is overwritten,
        # matching the original `generate._build_exp_assignments` (its
        # `exp_map` is keyed by (block, param), so a later assignment replaces
        # an earlier one). A duplicate (block, param) within `targets`, or a
        # second pedal driving the same param, resolves to the last write --
        # real exports contain both, so raising would break round-tripping.
        resolved.append((wrapped, min_val, max_val, curve, threshold))

    # Commit only after every target validates, so a failure partway through
    # `targets` leaves the body untouched.
    orphan_candidates: set[int] = set()
    for wrapped, min_val, max_val, curve, threshold in resolved:
        prev = wrapped.get("controller")
        if isinstance(prev, dict):
            prev_source = prev.get("source")
            if prev_source is not None and prev_source != source_id:
                orphan_candidates.add(prev_source)
        wrapped["controller"] = _build_exp_controller(
            source_id, min_val, max_val, curve=curve, threshold=threshold)

    sources = body.setdefault("preset", {}).setdefault("sources", {})
    sources.setdefault(str(source_id), {"bypass": False})
    # Re-pointing a param from another pedal (last-wins) can orphan that
    # pedal's source -- prune any now-unreferenced one.
    for prev_source in orphan_candidates:
        _prune_source_if_orphaned(body, prev_source)


def wire_midi(
    body: dict[str, Any],
    cc: int,
    targets: list[dict[str, Any]],
    library: Library,
) -> None:
    """Bind an incoming MIDI Control Change (``cc`` 0..127) to one or more
    placed targets, in place (backlog #33).

    Each target dict is ``{"block", "param"|None, "bypass": bool, "min", "max",
    "path"/"lane"/"pos"}``: a param sweep (``param`` set) or a block-bypass
    toggle (``bypass=True``). CC-only — MIDI Note sources are out of scope.

    Unlike footswitch/expression assignments, the MIDI binding is NOT written
    as a device-native ``.hsp`` controller dict: the ``.hsp``'s ``midisource``
    controller-source encoding is 0 across the whole 211-export corpus (no
    factory preset uses MIDI) and the parity capture pinned only the DEVICE
    ``.sbe`` / wire encoding, not the ``.hsp`` JSON shape — so inventing a
    device-native ``.hsp`` encoding is out of scope. Instead the assignment is
    recorded in a helixgen-namespaced ``preset._helixgen_midi`` list that the
    transcoder reads to synthesize the device ``ctrl``/``ctm_`` records, and
    ``view`` lifts back into the recipe. See BACKLOG #33.
    """
    if not isinstance(cc, int) or isinstance(cc, bool) or not (0 <= cc <= 127):
        raise MutateError(f"MIDI cc must be an integer 0..127 (got {cc!r}).")
    if not targets:
        raise MutateError("wire_midi requires a non-empty targets list.")

    records: list[dict[str, Any]] = []
    for target in targets:
        block = target["block"]
        bypass = bool(target.get("bypass", False))
        param = None if bypass else target.get("param")
        fi, key, si = resolve_slot(
            body, block, library,
            path=target.get("path"), lane=target.get("lane"), pos=target.get("pos"),
        )
        num = int(key[1:])
        lane = 1 if num >= 14 else 0
        pos = num - 14 * lane
        rec: dict[str, Any] = {"cc": cc, "path": fi, "lane": lane, "pos": pos,
                               "block": block}
        if bypass:
            rec["param"] = None
        else:
            slot = _slot_dict(body, fi, key, si)
            lib_block = library.load_block(_translate_model_id(slot.get("model", "")))
            if param not in lib_block.params:
                raise MutateError(
                    f"MIDI CC {cc} → {block!r}.{param!r}: unknown param. "
                    f"Known params: {sorted(lib_block.params.keys())}."
                )
            wrapped = (slot.get("params") or {}).get(param)
            if not isinstance(wrapped, dict):
                raise MutateError(
                    f"Block {block!r} has no existing value for param {param!r}."
                )
            if _is_stereo_param(wrapped):
                raise MutateError(
                    f"MIDI target {block!r}.{param!r}: stereo-shaped params are "
                    f"not supported for MIDI assignment."
                )
            rec["param"] = param
            rec["min"] = target.get("min", 0.0)
            rec["max"] = target.get("max", 1.0)
        records.append(rec)

    # Commit only after every target validates.
    midi = body.setdefault("preset", {}).setdefault("_helixgen_midi", [])
    midi.extend(records)


# Command Center MIDI subtype -> the native ``Command`` param value that selects
# it (findings §5, confirmed by `Epic Lots of EQ.hsp`): PC=0, CC=1, MMC=2, Note=3.
_MIDI_SUBTYPE = {"midi_pc": 0, "midi_cc": 1, "midi_mmc": 2, "midi_note": 3}


def _command_native_record(command: str, fields: dict[str, Any], *,
                           behavior: str, toggle: bool, ordinal: int) -> dict[str, Any]:
    """Build one ``preset.commands`` record (the encoding real exports carry;
    see BACKLOG #16). ``PresetSnapshot`` and ``MIDI`` param sets mirror the
    corpus byte-for-byte (all keys always present)."""
    def wrap(d: dict[str, int]) -> dict[str, dict[str, int]]:
        return {k: {"value": v} for k, v in d.items()}

    if command == "snapshot":
        params = {"Action": 0, "Command": 0, "Preset": 0, "Setlist": 0,
                  "Snapshot": fields["snapshot"]}
        ctype = "PresetSnapshot"
    else:
        # MIDI: all 11 params present; ``Command`` selects the subtype.
        params = {"CC#": 0, "Command": _MIDI_SUBTYPE[command], "LSB": 0,
                  "MIDI Ch": fields["channel"], "MSB": 0, "Message": 0,
                  "Note": 0, "NoteOff": 0, "PC": 0, "Value": 0, "Velocity": 0}
        if command == "midi_cc":
            params["CC#"] = fields["cc"]
            params["Value"] = fields["value"]
        elif command == "midi_pc":
            params["PC"] = fields["program"]
            params["MSB"] = fields["bank_msb"]
            params["LSB"] = fields["bank_lsb"]
        elif command == "midi_note":
            params["Note"] = fields["note"]
            params["Velocity"] = fields["velocity"]
            params["NoteOff"] = 1 if fields["note_off"] else 0
        elif command == "midi_mmc":
            params["Message"] = fields["message"]
        ctype = "MIDI"

    return {"behavior": behavior, "curve": "linear", "delay": 0, "goid": 0,
            "ordinal": ordinal, "params": wrap(params), "threshold": 0.0,
            "toggle": toggle, "type": ctype}


def wire_command(
    body: dict[str, Any],
    switch: str,
    command: str,
    fields: dict[str, Any],
    *,
    behavior: str = "latching",
    toggle: bool = False,
    label: str | None = None,
    color: str | None = None,
) -> None:
    """Author a Command Center command onto a footswitch/Instant slot, in place
    (backlog #16). Writes NATIVELY into ``preset.commands`` (the encoding real
    exports carry — corpus-proven; unlike #33 MIDI-CC which needed a sidecar),
    keyed by the switch's ``.hsp`` source id, and registers the source in
    ``preset.sources``.

    ``switch`` is ``FS1``–``FS5`` / ``FS7``–``FS11`` or ``Instant1``–``Instant6``
    (resolved via :func:`controllers.resolve_command_source`; reserved
    ``FS6``/``FS12`` rejected). ``command`` is one of ``midi_cc``/``midi_pc``/
    ``midi_note``/``midi_mmc``/``snapshot``/``preset`` and ``fields`` its
    validated family params (see :mod:`spec`). Several commands may share a
    switch (a merged switch) — each gets the next ``ordinal`` in call order.

    ``label``/``color`` set the FS scribble strip (``preset.sources``); on an
    Instant slot (no strip) they warn and are ignored.
    """
    if color is not None and color not in controllers.FS_COLORS:
        raise MutateError(
            f"Unknown footswitch color {color!r}; "
            f"must be one of {sorted(controllers.FS_COLORS)}."
        )
    device_id = _chassis_device_id(body)
    source_id = controllers.resolve_command_source(device_id, switch)
    is_footswitch = switch.startswith("FS")

    commands = body.setdefault("preset", {}).setdefault("commands", {})
    key = str(source_id)
    records = commands.setdefault(key, [])
    records.append(_command_native_record(
        command, fields, behavior=behavior, toggle=toggle,
        ordinal=len(records)))

    sources = body["preset"].setdefault("sources", {})
    entry = sources.setdefault(key, {"bypass": False})
    entry.setdefault("bypass", False)
    if is_footswitch:
        entry.setdefault("fs_topidx", 0)
        entry["fs_label"] = label if label is not None else entry.get("fs_label", "")
        entry["fs_color"] = color if color is not None else entry.get("fs_color", "auto")
    elif label is not None or color is not None:
        import sys
        print(
            f"warning: {switch} has no scribble strip; label/color ignored.",
            file=sys.stderr,
        )


def _iter_controller_wrappers(body: dict[str, Any], *, only: dict | None = None):
    """Yield every value wrapper in the flow that can hold a `"controller"`
    key: each block's `@enabled` bypass wrapper and each of its params'
    value wrappers. `only`, when given, is a single bNN dict to restrict the
    walk to (a block already resolved via `resolve_slot`); otherwise the
    whole `preset.flow` is walked. Yields the wrapper dicts themselves, so a
    caller can read or delete their `"controller"`.
    """
    if only is not None:
        bnns = [only]
    else:
        bnns = []
        flow = (body.get("preset") or {}).get("flow") or []
        for path_dict in flow:
            if not isinstance(path_dict, dict):
                continue
            for key in _bnn_keys(path_dict):
                bnn = path_dict.get(key)
                if isinstance(bnn, dict):
                    bnns.append(bnn)
    for bnn in bnns:
        enabled = bnn.get("@enabled")
        if isinstance(enabled, dict):
            yield enabled
        for slot in bnn.get("slot") or []:
            if not isinstance(slot, dict):
                continue
            for wrapped in (slot.get("params") or {}).values():
                if isinstance(wrapped, dict):
                    yield wrapped


def _source_in_use(body: dict[str, Any], source_id: int) -> bool:
    """True if `source_id` is still referenced anywhere that keeps its
    `preset.sources` registration live: any flow controller wrapper, OR a
    Command Center command. A footswitch's controller source id and its
    command source id are the SAME number (`controllers.resolve_command_source`
    reuses the controller ids), so a `preset.commands[str(source_id)]` entry
    must block the source from being pruned (else removing the block-bypass
    half orphans the command — its bypass flag + scribble strip)."""
    for w in _iter_controller_wrappers(body):
        ctrl = w.get("controller")
        if isinstance(ctrl, dict) and ctrl.get("source") == source_id:
            return True
    commands = (body.get("preset") or {}).get("commands") or {}
    return str(source_id) in commands


def _prune_source_if_orphaned(body: dict[str, Any], source_id: int) -> None:
    """Drop `preset.sources[str(source_id)]` when nothing references it any
    more (`_source_in_use` is False). No-op otherwise."""
    if not _source_in_use(body, source_id):
        sources = (body.get("preset") or {}).get("sources") or {}
        sources.pop(str(source_id), None)


def _unwire_source(
    body: dict[str, Any], source_id: int, *, only: dict | None = None
) -> int:
    """Delete every controller bound to `source_id` from the flow (optionally
    restricted to the single bNN `only`), then prune the source's
    `preset.sources` registration if nothing else still references it.
    Returns the number of controllers removed. Pure structural edit — the
    inverse of what `wire_footswitch`/`wire_expression` write.
    """
    removed = 0
    for wrapped in _iter_controller_wrappers(body, only=only):
        ctrl = wrapped.get("controller")
        if isinstance(ctrl, dict) and ctrl.get("source") == source_id:
            del wrapped["controller"]
            removed += 1
    # Prune only when NOTHING else references the source — a `only`-scoped
    # removal may have left the switch driving other blocks, and a shared
    # footswitch/command source id must survive while the command remains.
    if removed:
        _prune_source_if_orphaned(body, source_id)
    return removed


def unwire_footswitch(
    body: dict[str, Any],
    switch: str,
    library: Library,
    *,
    block: str | None = None,
    path: int | None = None,
    lane: int | None = None,
    pos: int | None = None,
) -> None:
    """Remove a footswitch assignment, in place — the inverse of
    `wire_footswitch`. Deletes every controller driven by `switch` (both the
    `@enabled` bypass toggle and any param toggles it drives), then prunes the
    switch's `preset.sources` entry once nothing else references it.

    `block` (plus optional `path`/`lane`/`pos`) narrows the removal to one
    block — use it to unwire just one target of a merge switch while leaving
    the switch driving its other blocks. Without `block`, every target of the
    switch is removed.

    Raises `MutateError` if `switch` is unresolvable, or if no binding for it
    exists to remove (matching `remove_block`'s strictness — a no-op removal
    almost always means the switch name or `block` is wrong).
    """
    device_id = _chassis_device_id(body)
    try:
        source_id = controllers.resolve_controller_source(device_id, switch)
    except ControllerError as exc:
        raise MutateError(str(exc)) from exc
    only = None
    if block is not None:
        fi, key, _si = resolve_slot(body, block, library, path=path, lane=lane, pos=pos)
        only = body["preset"]["flow"][fi][key]
    if _unwire_source(body, source_id, only=only) == 0:
        where = f" on block {block!r}" if block is not None else ""
        raise MutateError(f"No {switch} footswitch assignment to remove{where}.")


def unwire_expression(
    body: dict[str, Any],
    pedal: str,
    library: Library,
) -> None:
    """Remove an expression-pedal assignment, in place — the inverse of
    `wire_expression`. Deletes every param controller driven by `pedal`
    across the whole preset and prunes the pedal's `preset.sources` entry.

    Raises `MutateError` if `pedal` is unresolvable, or if it drives no param
    (nothing to remove).
    """
    device_id = _chassis_device_id(body)
    try:
        source_id = controllers.resolve_controller_source(device_id, pedal)
    except ControllerError as exc:
        raise MutateError(str(exc)) from exc
    if _unwire_source(body, source_id) == 0:
        raise MutateError(f"No {pedal} expression assignment to remove.")


# --- batch operations (`helixgen patch`) -------------------------------------

# Each entry takes (body, library, op_dict) and mutates `body` in place,
# returning a list[str] of warnings (empty for ops that never warn).

def _op_set_param(body: dict, library: Library, o: dict) -> list[str]:
    set_param(
        body, o["block"], o["param"], o["value"], library,
        snapshot=o.get("snapshot"),
        path=o.get("path"), lane=o.get("lane"), pos=o.get("pos"),
    )
    return []


def _op_set_enabled(body: dict, library: Library, o: dict) -> list[str]:
    set_enabled(
        body, o["block"], o["enabled"], library,
        snapshot=o.get("snapshot"),
        path=o.get("path"), lane=o.get("lane"), pos=o.get("pos"),
    )
    return []


def _op_add_block(body: dict, library: Library, o: dict) -> list[str]:
    warnings: list[str] = []
    add_block(
        body, o["block"], library,
        path=o.get("path", 0), after=o.get("after"), params=o.get("params"),
        warnings_out=warnings,
    )
    return warnings


def _op_remove_block(body: dict, library: Library, o: dict) -> list[str]:
    remove_block(
        body, o["block"], library,
        path=o.get("path"), lane=o.get("lane"), pos=o.get("pos"),
    )
    return []


def _op_swap_model(body: dict, library: Library, o: dict) -> list[str]:
    return swap_model(
        body, o["old"], o["new"], library,
        path=o.get("path"), lane=o.get("lane"), pos=o.get("pos"),
    )


def _op_set_input(body: dict, library: Library, o: dict) -> list[str]:
    set_input(body, int(o["path"]), o["jack"])
    return []


def _op_set_footswitch(body: dict, library: Library, o: dict) -> list[str]:
    wire_footswitch(
        body, o["switch"], o["block"], o.get("behavior", "latching"), library,
        path=o.get("path"), lane=o.get("lane"), pos=o.get("pos"),
        param=o.get("param"), min=o.get("min"), max=o.get("max"),
        curve=o.get("curve"), threshold=o.get("threshold"),
        label=o.get("label"), color=o.get("color"),
    )
    return []


def _op_set_expression(body: dict, library: Library, o: dict) -> list[str]:
    wire_expression(body, o["pedal"], o["targets"], library)
    return []


def _op_remove_footswitch(body: dict, library: Library, o: dict) -> list[str]:
    unwire_footswitch(
        body, o["switch"], library,
        block=o.get("block"),
        path=o.get("path"), lane=o.get("lane"), pos=o.get("pos"),
    )
    return []


def _op_remove_expression(body: dict, library: Library, o: dict) -> list[str]:
    unwire_expression(body, o["pedal"], library)
    return []


def _op_set_snapshot(body: dict, library: Library, o: dict) -> list[str]:
    return set_snapshot(
        body, index=o.get("index"), name=o.get("name"),
        active=bool(o.get("active", False)), clone_from=o.get("clone_from"),
        disable=o.get("disable"), enable=o.get("enable"),
        params=o.get("params"), output=o.get("output"), library=library,
    )


def _op_remove_snapshot(body: dict, library: Library, o: dict) -> list[str]:
    return remove_snapshot(body, index=o.get("index"), name=o.get("name"))


PATCH_OPS = {
    "set_param": _op_set_param,
    "set_enabled": _op_set_enabled,
    "add_block": _op_add_block,
    "remove_block": _op_remove_block,
    "swap_model": _op_swap_model,
    "set_input": _op_set_input,
    "set_footswitch": _op_set_footswitch,
    "set_expression": _op_set_expression,
    "remove_footswitch": _op_remove_footswitch,
    "remove_expression": _op_remove_expression,
    "set_snapshot": _op_set_snapshot,
    "remove_snapshot": _op_remove_snapshot,
}

# Required fields per op, validated up front so a missing key reports itself
# as "op N (set_param): missing required field(s) ..." instead of a bare
# KeyError escaping from the op body.
_PATCH_OP_REQUIRED = {
    "set_param": ("block", "param", "value"),
    "set_enabled": ("block", "enabled"),
    "add_block": ("block",),
    "remove_block": ("block",),
    "swap_model": ("old", "new"),
    "set_input": ("path", "jack"),
    "set_footswitch": ("switch", "block"),
    "set_expression": ("pedal", "targets"),
    "remove_footswitch": ("switch",),
    "remove_expression": ("pedal",),
    # index-or-name (+ create needs a name) is enforced inside set_snapshot;
    # no single key is unconditionally required here.
    "set_snapshot": (),
    "remove_snapshot": (),
}


def apply_operations(
    body: dict[str, Any], operations: list, library: Library
) -> list[str]:
    """Apply a sequence of `{"op": ..., ...}` dicts to a parsed `.hsp` body,
    in place, returning the accumulated warnings (`swap_model` messages about
    params/IRs/MIDI bindings that could not be carried over).

    The op vocabulary is :data:`PATCH_OPS` (`set_param`, `set_enabled`,
    `add_block`, `remove_block`, `swap_model`, `set_input`, `set_footswitch`,
    `set_expression`, `remove_footswitch`, `remove_expression`, `set_snapshot`,
    `remove_snapshot`), each
    dispatching to the matching surgical verb in this module. An unknown op raises
    :class:`MutateError` — callers apply ops to an in-memory body and only
    write the file after ALL ops succeeded, so a bad op never half-patches
    the preset on disk. (This is the engine behind `helixgen patch`,
    formerly the MCP `patch_preset` tool.)
    """
    if not isinstance(operations, list):
        raise MutateError(
            f"operations must be a JSON list of op dicts, got {type(operations).__name__}")
    warnings: list[str] = []
    for i, o in enumerate(operations):
        if not isinstance(o, dict):
            raise MutateError(f"op {i}: each operation must be a dict, got {o!r}")
        op = o.get("op")
        if op not in PATCH_OPS:
            raise MutateError(
                f"op {i}: unknown patch op {op!r}; valid: {sorted(PATCH_OPS)}")
        missing = [k for k in _PATCH_OP_REQUIRED[op] if k not in o]
        if missing:
            raise MutateError(
                f"op {i} ({op}): missing required field(s) {missing}")
        try:
            warnings.extend(PATCH_OPS[op](body, library, o))
        except MutateError as e:
            raise MutateError(f"op {i} ({op}): {e}") from e
    return warnings
