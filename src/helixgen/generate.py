"""Generate: turn a parsed Spec + Library into a .hlx or .hsp preset dict.

Dispatches on `chassis._helixgen_chassis_shape`:
- "hlx" (or absent) → legacy Helix .hlx shape (data.tone.dspN.blockN/cabN)
- "hsp"             → Stadium .hsp shape (preset.flow[i].bNN.slot[0])
"""
from __future__ import annotations

import copy
import datetime
import json
import re
import struct
import sys
from pathlib import Path
from typing import Any

from helixgen import __version__
from helixgen import controllers, flowparams
from helixgen.chassis import CHASSIS_SHAPE_KEY
from helixgen.hsp import HSP_MAGIC, translate_to_hsp
from helixgen.ingest import (
    DSP_BLOCK_KEY_PREFIX,
    DSP_CAB_KEY_PREFIX,
    PRESET_DSP_KEYS,
    RAW_BLOCK_CAB_LINK_KEY,
    RAW_BLOCK_MODEL_KEY,
    RAW_BLOCK_NON_PARAM_KEYS,
    RAW_BLOCK_SYSTEM_KEY_PREFIX,
)
from helixgen.library import Block, Library
from helixgen.spec import BlockEntry, JoinEntry, SplitEntry, StructuralEntry, Spec, parse_spec


_HASH_RE = re.compile(r"^[0-9a-f]{32}$", re.IGNORECASE)

MAX_LANE_SLOTS = 12  # user-block slots per lane: b01..b12 (lane 0), b15..b26 (lane 1)


def _resolve_irhash(block_default: str | None, spec_ir: str | None, irs: "IrMapping") -> str:
    """Decide which irhash to emit on an IR slot.

    Priority: spec_ir (resolved via IrMapping) > block_default > error.
    """
    from helixgen.ir import IrMappingError  # local import to avoid cycle

    if spec_ir is not None:
        if _HASH_RE.fullmatch(spec_ir):
            h = spec_ir.lower()
            if irs is not None:
                try:
                    irs.resolve_by_hash(h)
                except IrMappingError:
                    print(
                        f"warning: IR hash {h} is not registered; passing it "
                        f"through unchanged (the device must already hold this IR).",
                        file=sys.stderr,
                    )
            return h
        # basename form still requires a registered mapping
        if irs is None:
            raise GenerateError(
                f"cannot resolve IR basename {spec_ir!r}: no IR mapping available"
            )
        try:
            h, _ = irs.resolve_by_basename(spec_ir)
        except IrMappingError as e:
            raise GenerateError(str(e)) from e
        return h
    if block_default is not None:
        return block_default
    raise GenerateError(
        "IR block requires an `ir` field (no canonical irhash available); "
        "see `helixgen list-irs`"
    )


ResolvedPath = list[tuple[Block, dict[str, Any]]]


class ParamValidationError(ValueError):
    """User specified parameters that don't exist on the resolved block."""


class GenerateError(ValueError):
    """Generation failed for a structural reason (chassis, slots, etc.)."""


def resolve_blocks(spec: Spec, library: Library) -> list[ResolvedPath]:
    """Look up every block in the spec against the library.

    Non-BlockEntry entries (SplitEntry, JoinEntry) are skipped here; the
    placement loop handles them separately (Task 7).
    """
    resolved: list[ResolvedPath] = []
    for path in spec.paths:
        chain: ResolvedPath = []
        for entry in path.blocks:
            if not isinstance(entry, BlockEntry):
                continue
            block = library.find_block(entry.block)
            chain.append((block, entry.params))
        resolved.append(chain)
    return resolved


def validate_params(block: Block, user_params: dict[str, Any]) -> None:
    """Hard-fail if any user_params key isn't in the block's schema."""
    known = set(block.params)
    unknown = sorted(set(user_params) - known)
    if not unknown:
        return
    raise ParamValidationError(
        f"Unknown param(s) {unknown} for block {block.display_name!r}. "
        f"Known params: {sorted(known)}."
    )


def _coerce_param_value(block: Block, key: str, value: Any) -> Any:
    """Coerce a user-supplied param value to the block schema's declared type.

    The Stadium .hsp parser is type-sensitive: a numeric param declared `float`
    that is written as an int (e.g. a cab `HighCut`/`LowCut` passed as `6500`
    instead of `6500.0`) can corrupt the block on-device, rendering it silent.
    Library exemplars always store floats as floats; user values arrive with
    whatever JSON/Python type the caller used (JSON `6500` → int). Coerce to the
    declared type so generated params match the exemplar encoding.

    Only safe, lossless coercions are applied; non-numeric or unknown-schema
    values pass through untouched.
    """
    schema = block.params.get(key)
    if not schema:
        return value
    declared = schema.get("type")
    # Target is bool: the device stores bools as JSON true/false, and a numeric
    # 0/1 there corrupts the block the same way an int-for-float does. Convert
    # the unambiguous 0/1 a caller might have used for false/true (JSON specs
    # often write 1/0 for booleans). Leave bools and other numbers as-is.
    if declared == "bool":
        if not isinstance(value, bool) and isinstance(value, (int, float)) and value in (0, 1):
            return bool(value)
        return value
    # bool is a subclass of int — never coerce bools into numbers.
    if isinstance(value, bool):
        return value
    if declared == "float" and isinstance(value, int):
        return float(value)
    if declared == "int" and isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def authoring_defaults(block: Block) -> dict[str, Any]:
    """The flat block dict authoring starts from before a recipe says anything.

    The library exemplar is the block's STRUCTURE — which params exist, the
    `@model`/`@type`/`@enabled` metadata — and that part is kept verbatim. Its
    param VALUES are something much weaker: a single sighting, whatever the one
    preset that happened to seed the library had on that knob. Treating those
    as "unset" silently authored a stranger's settings onto every knob a recipe
    left alone (hgc-x7i): a bare Parametric EQ came out at HighGain 0.6 /
    LowFreq 80 / MidGain 1.0 where the model's own defaults are 0 / 150 / 0,
    values Line 6 never ships.

    So every KNOB the vendored device defs know is re-based onto the DEVICE's
    own default (`paraminfo.param_info(...)["default"]`, out of
    `device/_defs_data.json`). Two carve-outs keep the sighted value, because
    for them the exemplar is better evidence than the asset:

    - a param the defs have never heard of — the sighting is the only thing
      known about it;
    - a param the editor exposes NO control for (`internal`: `IrData`,
      `AmpCabPeak*`, `AmpCabZFir`). These are plumbing, not knobs, so no author
      ever set them and the sighting IS the device's own value; and the asset's
      `def` for some of them is plainly a placeholder — across the 26 Agoura
      amps `AmpCabShelfF`/`AmpCabPeakQ` vary per model while `AmpCabPeakG` /
      `AmpCabShelfG` / `AmpCabPeak2G` are a blanket 0, which would flatten a
      +12 dB shelf the device itself reported.

    Defaults are pushed through `_coerce_param_value` (the defs store a float
    param's default as a bare `1`, and an int where the Stadium expects a float
    can corrupt the block on-device) and then through float32, which is the
    precision the device stores and exports — so a default compares EQUAL to
    the same value read back off a real export (`0.707` vs `0.7070000171661377`)
    instead of reading as a moved knob.

    Every `.hsp` writer (`_to_hsp_bnn`, `mutate.swap_model`) and the reader
    (`view._block_entry`, which omits params equal to this baseline) go through
    here, so `view` -> `generate` stays a round-trip. The legacy `.hlx` writer
    deliberately does NOT: these are Stadium definitions, and that path has no
    reader to stay symmetric with.
    """
    from helixgen.device import paraminfo  # local: keeps this module import-light

    flat = copy.deepcopy(block.exemplar)
    for key in list(flat):
        if key not in block.params:
            continue  # @model/@type/@enabled/irhash: structure, not a knob
        info = paraminfo.param_info(block.model_id, key)
        default = info.get("default")
        if default is None or info.get("internal"):
            continue
        default = _coerce_param_value(block, key, default)
        if isinstance(default, float):
            default = struct.unpack("<f", struct.pack("<f", default))[0]
        flat[key] = default
    return flat


def _is_amp(block: Block) -> bool:
    return block.category == "amp"


def _is_cab(block: Block) -> bool:
    return block.category == "cab"


def compose_preset(spec: Spec, library: Library, *, source: str, irs: "IrMapping | None" = None) -> dict[str, Any]:
    """Build a preset dict from spec + library. Shape-aware: dispatches by
    chassis shape so .hlx and .hsp libraries each produce native output.
    """
    if not library.has_chassis():
        raise GenerateError(
            "Library has no chassis. Run `helixgen ingest <real-export>` first."
        )

    chassis = library.load_chassis()
    shape = chassis.get(CHASSIS_SHAPE_KEY, "hlx")

    if shape == "hlx":
        return _compose_preset_hlx(spec, library, source=source, chassis=chassis)
    if shape == "hsp":
        from helixgen.recipe import apply_recipe  # local import avoids generate<->recipe cycle
        return apply_recipe(spec, library, chassis=chassis, irs=irs, source=source)
    raise GenerateError(
        f"Unknown chassis shape {shape!r}. Re-ingest from a real export."
    )


def _provenance(source: str) -> dict[str, str]:
    return {
        "version": __version__,
        "spec_source": source,
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }


def _compose_preset_hlx(
    spec: Spec, library: Library, *, source: str, chassis: dict[str, Any]
) -> dict[str, Any]:
    """Compose a .hlx-shape preset.

    For each path in the spec, place chain entries into the matching dsp:
    - Non-cab blocks go to sequential `block0`, `block1`, ... slots.
    - Cab blocks go to sequential `cab0`, `cab1`, ... slots.
    - When an amp is followed by a cab, the amp's `@cab` is set to the cab's
      slot key so Stadium/Helix renders the pairing correctly.
    """
    if (any(p.input is not None for p in spec.paths)
            or any(p.has_output_override for p in spec.paths)
            or any(p.output is not None and p.output.to is not None
                   for p in spec.paths)
            or spec.footswitches or spec.expression or spec.midi
            or spec.commands):
        print(
            "warning: input routing / output level-pan / footswitches / "
            "expression / MIDI CC / Command Center commands are Stadium-only; "
            "ignored for .hlx chassis output.",
            file=sys.stderr,
        )
    resolved = resolve_blocks(spec, library)
    for chain in resolved:
        for block, user_params in chain:
            validate_params(block, user_params)

    preset = copy.deepcopy(chassis)
    tone = preset.setdefault("data", {}).setdefault("tone", {})

    for path_index, chain in enumerate(resolved):
        if path_index >= len(PRESET_DSP_KEYS):
            raise GenerateError(
                f"Spec has {len(resolved)} paths but only {len(PRESET_DSP_KEYS)} DSPs available."
            )
        dsp_key = PRESET_DSP_KEYS[path_index]
        dsp = tone.setdefault(dsp_key, {})

        block_index = 0
        cab_index = 0
        last_amp_slot: str | None = None
        block_entries_hlx = [e for e in spec.paths[path_index].blocks if isinstance(e, BlockEntry)]
        for (block, user_params), block_entry in zip(chain, block_entries_hlx):
            # Exemplar, NOT authoring_defaults: `_defs_data.json` is Stadium
            # firmware, this is the legacy Helix writer, and it has no `view`
            # counterpart to stay symmetric with (hgc-x7i review F5).
            placed = copy.deepcopy(block.exemplar)
            if block_entry.enabled is not None:
                placed["@enabled"] = block_entry.enabled
            for k, v in user_params.items():
                placed[k] = _coerce_param_value(block, k, v)

            if _is_cab(block):
                slot = f"{DSP_CAB_KEY_PREFIX}{cab_index}"
                cab_index += 1
                dsp[slot] = placed
                if last_amp_slot is not None:
                    dsp[last_amp_slot][RAW_BLOCK_CAB_LINK_KEY] = slot
                    last_amp_slot = None
            else:
                slot = f"{DSP_BLOCK_KEY_PREFIX}{block_index}"
                block_index += 1
                dsp[slot] = placed
                if _is_amp(block):
                    last_amp_slot = slot
                else:
                    last_amp_slot = None

    meta = preset.setdefault("data", {}).setdefault("meta", {})
    meta["name"] = spec.name
    # Clear the donor chassis's factory notes — see recipe.apply_recipe (hgc-a8p).
    meta["info"] = ""
    if spec.author is not None:
        meta["author"] = spec.author
    meta["helixgen"] = _provenance(source)
    return preset


# ---------------------------------------------------------------------------
# .hsp (Stadium) composition.
#
# The .hsp wire format is structurally different: blocks live in
# preset.flow[path_index] keyed `b00..b13`. Each bNN has bNN-level metadata
# (`type`, `position`, `path`) and a `slot` array. Each slot has `model`,
# `@enabled` (wrapped as {"value": ...}), `version`, and a nested `params`
# dict where each value is wrapped as {"value": x}.
#
# The library stores blocks in a flattened, .hlx-normalized form (params
# unwrapped, model_id translated). To generate .hsp we have to un-flatten,
# re-wrap, and translate model ids back to the Stadium namespace.
# ---------------------------------------------------------------------------

HSP_SNAPSHOT_SLOTS = 8           # Stadium has 8 fixed snapshot slots per preset
DEFAULT_INPUT_MODES = flowparams.DEFAULT_INPUT_MODES  # by path index


def _is_chassis_meta_key(key: str) -> bool:
    """True for top-level chassis annotations that must not appear in output."""
    return key.startswith("_helixgen_")


def _chassis_device_id(chassis: dict[str, Any]) -> str:
    """Return the chassis's device_id, or 'stadium_xl' if absent/unrecognized."""
    return (chassis.get("meta") or {}).get("device_id") or "stadium_xl"


def _build_exp_controller(
    source_id: int, min_val: float, max_val: float,
    curve: str | None = None, threshold: float | None = None,
) -> dict[str, Any]:
    """Build the controller dict that wraps a param value for an EXP assignment.

    Shape derived from real Stadium XL exports (type=param, behavior=continuous,
    numeric delay/goid/threshold). `curve` is a name from `controllers.CURVES`
    (default "linear" — the only corpus-observed value). An EXP assignment is a
    param controller with a fixed "continuous" behavior.
    """
    return _build_fs_param_controller(
        source_id, "continuous", min_val, max_val,
        curve=curve, threshold=threshold,
    )


def _build_fs_controller(
    source_id: int, behavior: str, *, position: bool = False,
    curve: str | None = None, threshold: float | None = None,
) -> dict[str, Any]:
    """Build the controller dict that wraps @enabled for an FS assignment.

    Shape derived from real Stadium XL exports.

    `position=True` marks an expression-pedal toe/position switch (e.g.
    EXP1Toe). Such a switch needs explicit min/max/threshold to actually bind
    the bypass toggle — with the null bounds a digital footswitch uses, the
    device ignores the binding and the toe reverts to its EXP1/EXP2 default,
    leaving the target (e.g. a wah) stuck bypassed. min=False/max=True are the
    two @enabled states the toe toggles between; delay/goid go to 0.

    An explicit `threshold` (the position at which the switch flips) forces
    the explicit-bounds shape too — the corpus-majority encoding
    (min=False/max=True/threshold=0.0 on 566 of the corpus's 951 bypass
    controllers; 360 carry null bounds, 25 carry 0.0/1.0).
    """
    explicit = position or threshold is not None
    return {
        "behavior":   behavior,
        "bypassed":   False,
        "curve":      curve or "linear",
        "delay":      0 if explicit else None,
        "goid":       0 if explicit else None,
        "max":        True if explicit else None,
        "midisource": 0,
        "min":        False if explicit else None,
        "source":     source_id,
        "threshold":  (threshold if threshold is not None else 0.0) if explicit else None,
        "type":       "targetbypass",
    }


def _build_fs_param_controller(
    source_id: int, behavior: str, min_val: float, max_val: float,
    curve: str | None = None, threshold: float | None = None,
) -> dict[str, Any]:
    """Build the controller dict for a footswitch-toggled PARAM assignment.

    The switch toggles the param between `min_val` and `max_val` (raw param
    units — e.g. a Level in dB). Corpus-real: 77 of the 211 exports' controllers
    are exactly this shape (type=param with a stomp source, behavior latching/
    momentary, raw min/max, threshold 0.0).
    """
    return {
        "behavior":   behavior,
        "bypassed":   False,
        "curve":      curve or "linear",
        "delay":      0,
        "goid":       0,
        "max":        max_val,
        "midisource": 0,
        "min":        min_val,
        "source":     source_id,
        "threshold":  threshold if threshold is not None else 0.0,
        "type":       "param",
    }


def _wrap_value_with_snapshots(
    base: Any, snapshot_overrides: list[Any] | None
) -> dict[str, Any]:
    """Wrap a value in the Stadium `{"value": x}` envelope, optionally with a
    per-snapshot overrides array. The array is included only when at least
    one slot has a non-None override (else the wrapper stays plain).

    The array is always dense: every slot gets an explicit value, with
    `None` overrides filled in with `base`. The device firmware treats `null`
    on a live snapshot as undefined recall state, so a sparse array leaves
    the block's on/off (or param value) unrestored when switching snapshots
    away and back.
    """
    wrapped: dict[str, Any] = {"value": base}
    if snapshot_overrides and any(o is not None for o in snapshot_overrides):
        snaps = [base if o is None else o for o in snapshot_overrides]
        wrapped["snapshots"] = snaps
        # `value` is the device's live/on-load state, which must mirror the
        # active snapshot (activesnapshot is always 0). A stale base value
        # leaves the block showing the base value until snapshots are toggled.
        wrapped["value"] = snaps[0]
    return wrapped


def _is_stereo_param(value: Any) -> bool:
    """True if a slot-param value uses the stereo `{"1": ..., "2": ...}` shape."""
    return (
        isinstance(value, dict)
        and "1" in value
        and isinstance(value["1"], dict)
        and "value" in value["1"]
    )


def _reshape_input_params(
    params: dict[str, Any], *, to_stereo: bool
) -> dict[str, Any]:
    """Convert input-endpoint params between mono and stereo shapes.

    Mono shape:   {"<name>": {"value": x}, ...}
    Stereo shape: {"<name>": {"1": {"value": x}, "2": {"value": y}}, ...,
                   "StereoLink": {"value": False}}

    Going mono → stereo wraps each scalar value into per-channel entries
    (both channels start equal) and adds `StereoLink: false`. Going stereo
    → mono takes channel 1 (channel 2 is discarded) and drops StereoLink.
    Identity transforms (already in target shape) return the input
    unchanged.
    """
    currently_stereo = any(_is_stereo_param(v) for v in params.values())
    if currently_stereo == to_stereo:
        return dict(params)

    if to_stereo:
        out: dict[str, Any] = {}
        for k, v in params.items():
            if k == "StereoLink":
                continue
            out[k] = {"1": copy.deepcopy(v), "2": copy.deepcopy(v)}
        out["StereoLink"] = {"value": False}
        return out

    # stereo → mono
    out = {}
    for k, v in params.items():
        if k == "StereoLink":
            continue
        if _is_stereo_param(v):
            out[k] = copy.deepcopy(v["1"])
        else:
            out[k] = copy.deepcopy(v)
    return out


def _drop_params_absent_from(params: dict[str, Any], target_model: str) -> dict[str, Any]:
    """Drop params the target input model does not have.

    Input models differ in more than channel count: `P35_InputMic` has `LowCut`
    and no `Pad`, `P35_InputNone` has no `Pad` either. Carrying a stale `Pad`
    across the swap is inert on push (`transcode._synth_parm` iterates the
    TARGET model's table and ignores extras) but leaves a param in the `.hsp`
    that the model cannot hold. Params the target has but the source did not
    are left absent — `_synth_parm` fills them from the model defaults.
    """
    # The stereo input's defs names carry the channel: `Pad_1` (1.4+) /
    # `Pad.1` (1.3). The `.hsp` nests them under the bare `Pad`.
    def base(name: str) -> str:
        return re.sub(r"[._][12]$", "", name)

    from helixgen.device import defs  # local: keeps this module import-light
    known = {base(n) for n in defs.model_params_for(target_model)}
    if not known:  # unknown model — defs miss; leave params untouched
        return params
    return {k: v for k, v in params.items() if base(k) in known}


def _rewrite_input_endpoint(path_dict: dict[str, Any], target_model: str) -> None:
    """Rewrite path_dict['b00'] to use `target_model`, reshaping params as needed.

    Mutates path_dict in place. Param values from the chassis are preserved
    across the swap; only the model and (where mono/stereo differs) the param
    wrapping shape change. Raises GenerateError if the path has no b00 slot.
    """
    b00 = path_dict.get("b00")
    if not isinstance(b00, dict) or not b00.get("slot"):
        raise GenerateError(
            "Chassis path has no b00 input slot; cannot apply spec input mode."
        )
    slot = b00["slot"][0]
    if slot.get("model") == target_model:
        return
    target_is_stereo = target_model.endswith("_2")
    slot["params"] = _drop_params_absent_from(
        _reshape_input_params(slot.get("params") or {}, to_stereo=target_is_stereo),
        target_model,
    )
    slot["model"] = target_model


def _build_bnn_enabled_wrapper(
    base_enabled: bool,
    enabled_overrides: list[bool | None] | None,
    fs_controller: dict[str, Any] | None,
) -> dict[str, Any]:
    """Build the bNN-level ``@enabled`` wrapper carrying the real base bypass.

    The per-snapshot array fills unset slots with True (an unset snapshot is
    enabled, independent of the base) — do NOT reuse ``_wrap_value_with_snapshots``
    here, which would fill with ``base_enabled`` and wrongly bypass enabled
    snapshots. ``value`` is the device's live/on-load bypass state, which must
    mirror the active snapshot (activesnapshot is always 0): when snapshot 0
    disables the block, a stale ``value: True`` leaves it audibly active on first
    load until snapshots are toggled away and back. A footswitch bypass
    ``fs_controller`` (when given) attaches to the wrapper.
    """
    enabled_wrapped: dict[str, Any] = {"value": base_enabled}
    if enabled_overrides and any(o is not None for o in enabled_overrides):
        enabled_wrapped["snapshots"] = [
            True if o is None else o for o in enabled_overrides
        ]
        first = enabled_overrides[0]
        enabled_wrapped["value"] = base_enabled if first is None else first
    if fs_controller is not None:
        enabled_wrapped["controller"] = fs_controller
    return enabled_wrapped


def _apply_trails_harness(bnn: dict[str, Any], trails: bool) -> None:
    """Stamp the author-facing Trails (delay/reverb spillover) into the bNN
    harness, in place. Start from any verbatim harness (raw), else synthesize a
    complete one using the device constants observed across real exports, then
    set the authoritative Trails value (overriding any verbatim value)."""
    harness = bnn.get("harness")
    if not isinstance(harness, dict):
        harness = {
            "@enabled": {"value": True},
            "params": {
                "EvtIdx": {"value": -1},
                "Trails": {"value": trails},
                "bypass": {"value": False},
                "upper": {"value": True},
            },
        }
        bnn["harness"] = harness
    else:
        params = harness.get("params")
        if not isinstance(params, dict):
            params = {}
            harness["params"] = params
        params["Trails"] = {"value": trails}


def _to_hsp_bnn(
    block: Block,
    user_params: dict[str, Any],
    *,
    position: int,
    path_index: int,
    enabled_base: bool | None = None,
    enabled_overrides: list[bool | None] | None = None,
    param_overrides: dict[str, list[Any]] | None = None,
    fs_controller: dict[str, Any] | None = None,
    exp_controllers: dict[str, dict[str, Any]] | None = None,
    irhash: str | None = None,
    raw: dict[str, Any] | None = None,
    trails: bool | None = None,
) -> dict[str, Any]:
    """Build one Stadium bNN dict from a library Block and user param overrides.

    `enabled_overrides` is a per-snapshot list (length HSP_SNAPSHOT_SLOTS) of
    bool/None — None means "use the base @enabled value." `param_overrides`
    maps param-name → per-snapshot value list. `fs_controller`, when provided,
    attaches a footswitch bypass controller dict to the bNN-level `@enabled`
    wrapper. `exp_controllers`, when provided, attaches per-param expression-
    pedal controller dicts onto matching param values. For IR blocks, `irhash`
    is emitted directly onto the slot dict. Any may be None / empty when not
    relevant.
    """
    flat = authoring_defaults(block)
    for k, v in user_params.items():
        flat[k] = _coerce_param_value(block, k, v)

    slot_inner: dict[str, Any] = {
        "model": translate_to_hsp(flat.get(RAW_BLOCK_MODEL_KEY, block.model_id)),
    }
    base_enabled = enabled_base if enabled_base is not None else flat.get("@enabled", True)
    # Slot-level @enabled is inert on Stadium; the device reads bypass at the
    # bNN level (see the bNN @enabled built below). Keep the slot at the
    # exemplar value (~always True).
    slot_inner["@enabled"] = {"value": flat.get("@enabled", True)}
    if "@version" in flat:
        slot_inner["version"] = flat["@version"]

    # IR blocks carry a slot-level irhash identifying the loaded impulse response.
    if irhash is not None:
        slot_inner["irhash"] = irhash

    params: dict[str, Any] = {}
    for k, v in flat.items():
        if not isinstance(k, str) or k.startswith(RAW_BLOCK_SYSTEM_KEY_PREFIX):
            continue
        if k in RAW_BLOCK_NON_PARAM_KEYS:
            continue
        snap_overrides = (param_overrides or {}).get(k)
        if snap_overrides is not None:
            snap_overrides = [
                o if o is None else _coerce_param_value(block, k, o)
                for o in snap_overrides
            ]
        wrapped = _wrap_value_with_snapshots(v, snap_overrides)
        if exp_controllers and k in exp_controllers:
            wrapped["controller"] = exp_controllers[k]
        params[k] = wrapped
    slot_inner["params"] = params

    # bNN-level @enabled carries the real base bypass value + snapshot array.
    enabled_wrapped = _build_bnn_enabled_wrapper(
        base_enabled, enabled_overrides, fs_controller)

    bnn: dict[str, Any] = {
        "@enabled": enabled_wrapped,
        "type": flat.get("@type", _hsp_type_for_block(block)),
        "position": position,
        "path": path_index,
        "favorite": 0,
        "slot": [slot_inner],
    }
    if raw:
        harness = raw.get("harness")
        if isinstance(harness, dict):
            bnn["harness"] = copy.deepcopy(harness)
        extra_slots = raw.get("slots")
        if isinstance(extra_slots, list):
            bnn["slot"].extend(copy.deepcopy(s) for s in extra_slots)
    if trails is not None:
        _apply_trails_harness(bnn, trails)
    return bnn


def _hsp_type_for_block(block: Block) -> str:
    """Fallback `type` field when the library exemplar lacks @type."""
    if block.category == "amp":
        return "amp"
    if block.category == "cab":
        return "cab"
    return "fx"


def _resolve_spec_block(
    name_or_id: str,
    resolved: list[ResolvedPath],
    *,
    spec: "Spec | None" = None,
    path: "int | None" = None,
    lane: "int | None" = None,
    pos: "int | None" = None,
) -> tuple[int, int, Block]:
    """Locate a block in the resolved spec chains by display_name or model_id.

    A **legacy alias** resolves too, exactly as it does when the block is
    placed: a recipe written against a pre-hgc-3ll library names its blocks by
    the old display names, and it must keep working for the WHOLE recipe, not
    just the ``paths`` section. Matching only the current display name here let
    a recipe place ``"ressor LAStudio Comp Mono"`` and then fail on its own
    snapshot's ``disable`` list for the same block.

    When ``lane`` or ``pos`` is given, matches are filtered to only those whose
    corresponding ``BlockEntry`` in ``spec`` carries matching coordinates.  A
    bare name reference resolves only when it uniquely identifies one placed
    block; otherwise ``GenerateError`` names the ambiguous candidates.
    """
    matches: list[tuple[int, int, Block]] = []
    for path_idx, chain in enumerate(resolved):
        if path is not None and path_idx != path:
            continue
        for chain_idx, (block, _) in enumerate(chain):
            if (block.model_id == name_or_id
                    or block.display_name == name_or_id
                    or name_or_id in getattr(block, "aliases", ())):
                matches.append((path_idx, chain_idx, block))

    if spec is not None and (lane is not None or pos is not None):
        coord_matches: list[tuple[int, int, Block]] = []
        for (pi, ci, block) in matches:
            block_entries = [e for e in spec.paths[pi].blocks if isinstance(e, BlockEntry)]
            if ci >= len(block_entries):
                continue
            entry = block_entries[ci]
            e_lane = entry.lane  # defaults to 0
            e_pos = entry.pos
            if (lane is None or e_lane == lane) and (pos is None or e_pos == pos):
                coord_matches.append((pi, ci, block))
        matches = coord_matches

    if not matches:
        raise GenerateError(
            f"Spec references block {name_or_id!r} but no such block is "
            f"in the spec's paths. Add it to a path first."
        )
    if len(matches) > 1:
        raise GenerateError(
            f"Block {name_or_id!r} matches multiple placed blocks; "
            f"disambiguate with lane/pos."
        )
    return matches[0]


def _build_snapshot_overrides(
    spec: Spec, resolved: list[ResolvedPath]
) -> tuple[
    dict[tuple[int, int], list[bool | None]],
    dict[tuple[int, int], dict[str, list[Any]]],
]:
    """Resolve spec snapshots into per-(path, block_in_chain) override maps.

    Returns:
      - enabled_map: {(path_idx, chain_idx): [snap0_bool_or_None, ..., snap7_...]}
      - param_map:   {(path_idx, chain_idx): {param_name: [snap0_val_or_None, ...]}}

    Snapshots beyond what the spec defines are filled with None (use base).
    Validates that referenced blocks exist and snapshot params are real
    (delegates the latter to validate_params).
    """
    enabled_map: dict[tuple[int, int], list[bool | None]] = {}
    param_map: dict[tuple[int, int], dict[str, list[Any]]] = {}

    for snap_idx, snap in enumerate(spec.snapshots):
        # disable: turn off the referenced block in this snapshot
        for ref in snap.disable:
            path_idx, chain_idx, _ = _resolve_spec_block(
                ref.block, resolved, spec=spec,
                path=ref.path, lane=ref.lane, pos=ref.pos)
            key = (path_idx, chain_idx)
            enabled_map.setdefault(key, [None] * HSP_SNAPSHOT_SLOTS)
            enabled_map[key][snap_idx] = False

        # params: override values for the referenced block in this snapshot
        for ov in snap.params:
            r = ov.ref
            path_idx, chain_idx, block = _resolve_spec_block(
                r.block, resolved, spec=spec, path=r.path, lane=r.lane, pos=r.pos)
            validate_params(block, ov.params)
            key = (path_idx, chain_idx)
            block_params = param_map.setdefault(key, {})
            for pname, pval in ov.params.items():
                arr = block_params.setdefault(pname, [None] * HSP_SNAPSHOT_SLOTS)
                arr[snap_idx] = pval

    return enabled_map, param_map


def _build_fs_assignments(
    spec: Spec, resolved: list[ResolvedPath], device_id: str
) -> tuple[dict[tuple[int, int], dict[str, Any]], set[int]]:
    """Resolve FS assignments to (path,chain) → controller-dict + source-id set."""
    fs_map: dict[tuple[int, int], dict[str, Any]] = {}
    source_ids: set[int] = set()
    for fs in spec.footswitches:
        path_idx, chain_idx, _ = _resolve_spec_block(
            fs.block, resolved, spec=spec, path=fs.path, lane=fs.lane, pos=fs.pos
        )
        source_id = controllers.resolve_controller_source(device_id, fs.switch)
        fs_map[(path_idx, chain_idx)] = _build_fs_controller(
            source_id, fs.behavior,
            position=controllers.is_position_switch(fs.switch),
        )
        source_ids.add(source_id)
    return fs_map, source_ids


def _build_exp_assignments(
    spec: Spec, resolved: list[ResolvedPath], device_id: str
) -> tuple[dict[tuple[int, int, str], dict[str, Any]], set[int]]:
    """Resolve EXP assignments to (path, chain, param) → controller dict + source IDs."""
    exp_map: dict[tuple[int, int, str], dict[str, Any]] = {}
    source_ids: set[int] = set()
    for assignment in spec.expression:
        source_id = controllers.resolve_controller_source(device_id, assignment.pedal)
        for target in assignment.targets:
            path_idx, chain_idx, block = _resolve_spec_block(
                target.block, resolved, spec=spec, path=target.path, lane=target.lane, pos=target.pos
            )
            if target.param not in block.params:
                raise GenerateError(
                    f"EXP target {assignment.pedal} → "
                    f"{target.block!r}.{target.param!r}: unknown param. "
                    f"Known params: {sorted(block.params.keys())}."
                )
            exp_map[(path_idx, chain_idx, target.param)] = _build_exp_controller(
                source_id, target.min, target.max,
            )
            source_ids.add(source_id)
    return exp_map, source_ids


def _build_snapshot_metadata(spec: Spec) -> list[dict[str, Any]]:
    """Build the 8-entry preset.snapshots metadata list.

    First N entries take their names from the spec; remaining slots are
    filled with `Snap M` placeholders so the device sees all 8 as usable.
    """
    snaps: list[dict[str, Any]] = []
    for i in range(HSP_SNAPSHOT_SLOTS):
        if i < len(spec.snapshots):
            name = spec.snapshots[i].name
        else:
            name = f"Snap {i + 1}"
        snaps.append({
            "name": name,
            "color": "auto",
            "expsw": 1 if i == 0 else -1,  # first snapshot owns the expression pedal
            "source": 0,
            "tempo": 120.0,
            "valid": True,
        })
    return snaps


def _entry_label(entry) -> str:
    """Name an entry for an error message: the block's display name, a
    split/join model, or — for a verbatim structural slot — the model it
    carries, since that is all the author has to recognize it by."""
    name = getattr(entry, "block", None) or getattr(entry, "model", None)
    if name:
        return name
    raw = getattr(entry, "raw", None) or {}
    slot = raw.get("slot")
    first = slot[0] if isinstance(slot, list) and slot else None
    model = first.get("model") if isinstance(first, dict) else None
    return f"structural {model}" if model else "a structural entry"


def _assign_positions(path_entry, path_index: int | None = None) -> dict:
    """Assign effective (lane, pos, key) to every entry in path_entry.blocks
    in a single pass over ALL entry types (BlockEntry, SplitEntry, JoinEntry).

    Returns a dict keyed by id(entry) → (lane, pos, key).  Using one shared
    counter for both blocks and structural entries ensures that the placement
    loop and _emit_splits always agree on which slot each entry occupies.

    Every entry must land on a REAL, UNCLAIMED user slot (hgc-x9g). The bNN key
    is the grid coordinate and the device's instance id derives from it, so a
    key written twice — or written onto a slot that is not a user slot — is not
    a layout the device can hold. Both used to be silent data loss: the second
    write to one key made the first entry vanish from the preset, and a `pos` of
    0 or 13 overwrote the path's own input/output endpoint. A StructuralEntry is
    exempt from the range check — verbatim endpoints ARE pos 0 / 13, and
    `_emit_structural` re-emits them at exactly that key.
    """
    next_pos = {0: 1, 1: 1}
    eff: dict[int, tuple[int, int, str]] = {}
    claimed: dict[str, Any] = {}
    for e in path_entry.blocks:
        lane = getattr(e, "lane", 0)
        pos = e.pos if e.pos is not None else next_pos[lane]
        next_pos[lane] = max(next_pos[lane], pos + 1)
        key = f"b{14 * lane + pos:02d}"
        where = "" if path_index is None else f"path {path_index} "
        if not isinstance(e, StructuralEntry) and not 1 <= pos <= MAX_LANE_SLOTS:
            raise GenerateError(
                f"{where}{_entry_label(e)} resolves to lane {lane} pos {pos} "
                f"({key}), which is not a user slot: a lane has only "
                f"{MAX_LANE_SLOTS} user slots, at pos 1..{MAX_LANE_SLOTS} "
                f"(pos 0 and 13 are the path's own input/output endpoints)."
            )
        if key in claimed:
            raise GenerateError(
                f"{where}lane {lane} pos {pos} ({key}) is claimed by two "
                f"entries: {_entry_label(claimed[key])} and {_entry_label(e)}. "
                f'One grid slot holds one block — give them distinct "pos" '
                f"values (or drop \"pos\" to place them in list order)."
            )
        claimed[key] = e
        eff[id(e)] = (lane, pos, key)
    return eff


def _emit_splits(path_dict: dict[str, Any], path_entry, eff: dict) -> None:
    """Emit split/join bNN slots with computed branch/endpoint pointers.

    Plain BlockEntry blocks are already placed by the caller. ``eff`` is the
    shared position map from ``_assign_positions`` so keys match exactly.
    Region (branch-block) membership is determined by LIST ORDER: the lane-1
    blocks listed between a split and its join belong to that split.
    """
    eff_list = []  # (entry, lane, pos, key) in list order
    for e in path_entry.blocks:
        lane, pos, key = eff[id(e)]
        eff_list.append((e, lane, pos, key))

    # Sequential (non-nested) split regions: collect lane-1 keys between each
    # split and its join, in list order.
    regions = []            # (s_entry, s_pos, s_key, j_entry, j_pos, j_key, [branch_keys])
    open_split = None       # (s_entry, s_pos, s_key)
    branch_keys: list[str] = []
    for (e, lane, pos, key) in eff_list:
        if isinstance(e, SplitEntry):
            open_split = (e, pos, key)
            branch_keys = []
        elif isinstance(e, JoinEntry):
            se, sp, sk = open_split
            regions.append((se, sp, sk, e, pos, key, branch_keys))
            open_split = None
            branch_keys = []
        elif lane == 1 and open_split is not None and isinstance(e, BlockEntry):
            branch_keys.append(key)

    for (se, sp, sk, je, jp, jk, bkeys) in regions:
        first_b = bkeys[0] if bkeys else jk
        last_b = bkeys[-1] if bkeys else sk
        path_dict[sk] = {
            "@enabled": {"value": True},
            "type": "split", "position": sp, "path": 0,
            "branch": first_b, "endpoint": jk,
            "slot": [{"model": se.model, "@enabled": {"value": True},
                      "params": {k: {"value": v} for k, v in se.params.items()}}],
        }
        path_dict[jk] = {
            "@enabled": {"value": True},
            "type": "join", "position": jp, "path": 0,
            "branch": last_b, "endpoint": sk,
            "slot": [{"model": je.model, "@enabled": {"value": True},
                      "params": {k: {"value": v} for k, v in je.params.items()}}],
        }


def _emit_structural(path_dict: dict[str, Any], path_entry) -> None:
    """Write each StructuralEntry (endpoint or orphaned split/join) verbatim to
    its bNN key. Key is computed from the entry's own lane/pos — deliberately
    NOT via _assign_positions — so it never perturbs the block auto-position
    counter. Overwrites the chassis endpoint slots (e.g. b13 main output) with
    the correct per-preset routing block."""
    for e in path_entry.blocks:
        if isinstance(e, StructuralEntry):
            key = f"b{14 * e.lane + e.pos:02d}"
            path_dict[key] = copy.deepcopy(e.raw)


def generate_preset(
    spec_path: Path,
    output_path: Path,
    library: Library,
    irs: "IrMapping | None" = None,
) -> Path:
    """Top-level: read spec from disk, compose, write output.

    Output format follows the chassis shape: .hlx → pretty JSON; .hsp →
    8-byte magic header + compact JSON (so a Stadium can re-read it).
    """
    from helixgen.ir import IrMapping  # local import to avoid cycle

    spec_path = Path(spec_path)
    output_path = Path(output_path)

    if irs is None:
        irs = IrMapping.load()  # default location; returns empty mapping if no file

    raw = json.loads(spec_path.read_text())
    chassis = library.load_chassis()
    shape = chassis.get(CHASSIS_SHAPE_KEY, "hlx")
    from helixgen.recipe import apply_stored_defaults
    # pass the chassis so the mic-preference fed-by guard sees chassis-baked
    # output routing, not just recipe-level `output.to` (hgc-2kw.1)
    apply_stored_defaults(raw, shape, chassis=chassis if shape == "hsp" else None)
    spec = parse_spec(raw, source=str(spec_path))
    preset = compose_preset(spec, library, source=str(spec_path), irs=irs)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    if shape == "hsp":
        # No sidecar: the .hsp is the sole source of truth (surgical edits
        # mutate it in place via `mutate.py`).
        from helixgen.usbtaps import apply_preference
        body = json.dumps(apply_preference(preset), separators=(",", ":")).encode("utf-8")
        output_path.write_bytes(HSP_MAGIC + body)
    else:
        output_path.write_text(json.dumps(preset, indent=2))
    return output_path
