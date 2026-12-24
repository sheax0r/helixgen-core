"""Recipe: author a fresh `.hsp` (Stadium) body by replaying a spec-shaped
"recipe" onto a cloned chassis.

This is the authoring front-end of the `.hsp`-canonical redesign. Where the
legacy `generate._compose_preset_hsp` compiled a spec into a fresh body, this
module does the same job as a sequence of edits onto a cloned chassis body:

- Block placement, per-block params, base bypass, IR reference, verbatim
  `raw` state, delay/reverb `Trails`, and per-snapshot overrides are written
  through the shared low-level helpers `generate._to_hsp_bnn` /
  `_emit_splits` / `_emit_structural` / `_assign_positions` (the exact
  routines the golden pipeline uses, so output is byte-meaning identical).
- Input routing and controller wiring (footswitches, expression pedals) are
  applied as `mutate.*` verbs — the same verbs that mutate an existing body —
  so authoring and editing share one code path for those concerns.

`apply_recipe` REPLACES the `.hsp` branch of `generate.compose_preset`. The
legacy `.hlx` compose path stays in `generate.py` (out of scope here); an
`.hlx`-shaped chassis raises `GenerateError` rather than being reimplemented.
"""
from __future__ import annotations

import copy
import sys
from typing import Any

from helixgen import flowparams, mutate
from helixgen.chassis import CHASSIS_SHAPE_KEY
from helixgen.generate import (
    HSP_SNAPSHOT_SLOTS,
    GenerateError,
    _assign_positions,
    _build_snapshot_metadata,
    _build_snapshot_overrides,
    _emit_splits,
    _emit_structural,
    _is_chassis_meta_key,
    _provenance,
    _resolve_irhash,
    _to_hsp_bnn,
    resolve_blocks,
    validate_params,
)
from helixgen.hsp import dumps_hsp
from helixgen.ir import IR_MODEL_PREFIX
from helixgen.layout import align_branches, unaligned
from helixgen.spec import BlockEntry, InputSpec, Spec, parse_spec


def _effective_input(path_entry, path_index: int) -> tuple[str, InputSpec | None]:
    """(effective mode, InputSpec-or-None) for a path's `input` field."""
    inp = path_entry.input
    if isinstance(inp, InputSpec):
        return (inp.source or flowparams.default_input_mode(path_index)), inp
    return (inp or flowparams.default_input_mode(path_index)), None


_INPUT_FIELD_ATTRS = (
    ("pad", "pad"),
    ("trim", "trim"),
    ("gate", "gate_enabled"),
    ("threshold", "gate_threshold"),
    ("decay", "gate_decay"),
    ("lowcut", "lowcut"),
)


def _normalize_input_endpoint(path_dict: dict[str, Any], mode: str,
                              input_spec: InputSpec | None) -> None:
    """Write the full modeled param set onto a path's `b00` input endpoint:
    schema defaults overlaid with the recipe's input-object fields.

    Deterministic by design (spec §3.1): every real export carries a complete
    `b00` param set, and normalizing stops the chassis's gate/trim/pad state
    from leaking into authored presets. Mono models get `{"value": x}`
    wrappers; the stereo ("both") model gets per-channel `{"1","2"}` wrappers
    plus a scalar `StereoLink`.
    """
    b00 = path_dict.get("b00")
    if not (isinstance(b00, dict) and b00.get("slot")):
        return
    stereo = mode == "both"

    values: dict[str, Any] = dict(flowparams.INPUT_HSP_DEFAULTS)
    if mode in ("none", "mic"):
        values.pop("Pad", None)          # neither model carries Pad
    if mode == "mic":
        values["LowCut"] = flowparams.MIC_LOWCUT_DEFAULT
    for field, attr in _INPUT_FIELD_ATTRS:
        v = getattr(input_spec, attr) if input_spec else None
        if v is None:
            continue
        hsp_name = flowparams.INPUT_FIELD_SPECS[field][0]
        if hsp_name not in values:
            continue  # e.g. Pad on a "none" input (parse already rejects it)
        if isinstance(v, dict):
            values[hsp_name] = {
                ch: flowparams.input_field_to_hsp(field, cv)[1]
                for ch, cv in v.items()
            }
        else:
            values[hsp_name] = flowparams.input_field_to_hsp(field, v)[1]

    params: dict[str, Any] = {}
    for name, v in values.items():
        if stereo:
            if isinstance(v, dict):
                params[name] = {ch: {"value": cv} for ch, cv in v.items()}
            else:
                params[name] = {"1": {"value": v}, "2": {"value": copy.deepcopy(v)}}
        else:
            if isinstance(v, dict):  # per-channel on mono can't happen post-parse
                v = v.get("1")
            params[name] = {"value": v}
    if stereo:
        link = input_spec.link if (input_spec and input_spec.link is not None) \
            else flowparams.STEREO_LINK_DEFAULT
        params["StereoLink"] = {"value": link}
    b00["slot"][0]["params"] = params


def _resolve_jack_impedances(spec: Spec) -> dict[str, str]:
    """Per-jack impedance strings across all paths: the EXPLICIT recipe value
    when any path gives one, else the device-declared default for every jack
    a live source uses.

    Explicitness matters (review F1): a path that merely *uses* a jack
    without naming an impedance is not a "FirstEnabled" request — an explicit
    value from any path wins over other paths' omissions. Only two paths
    giving the same jack **different explicit** values conflict.
    """
    jack_z: dict[str, str] = {}
    explicit: set[str] = set()
    for path_index, path_entry in enumerate(spec.paths):
        mode, input_spec = _effective_input(path_entry, path_index)
        imp = input_spec.impedance if input_spec else None
        for jack in flowparams.jacks_for_mode(mode):
            if isinstance(imp, dict) and jack in imp:
                want = imp[jack]
            elif isinstance(imp, str):
                want = imp
            else:
                # jack used but impedance omitted: default, non-binding
                jack_z.setdefault(jack, flowparams.IMPEDANCE_DEFAULT)
                continue
            if jack in explicit and jack_z[jack] != want:
                raise GenerateError(
                    f"conflicting impedance for {jack}: paths request both "
                    f"{jack_z[jack]!r} and {want!r}."
                )
            jack_z[jack] = want
            explicit.add(jack)
    return jack_z


def _output_snapshot_overrides(spec: Spec) -> dict[int, dict[str, list[Any]]]:
    """Per-path ``{hsp param name: 8-slot override list}`` from the spec's
    snapshot-level ``output`` entries (backlog #76). Values are ABSOLUTE
    (the level/pan in force on that snapshot); a ``None`` slot means "use
    the path's base value" and is densified by `_apply_output`."""
    out: dict[int, dict[str, list[Any]]] = {}
    for snap_idx, snap in enumerate(spec.snapshots):
        for ov in snap.output:
            fields = out.setdefault(ov.path, {})
            for fieldname, hsp_name in flowparams.OUTPUT_FIELD_TO_HSP.items():
                v = getattr(ov, fieldname)
                if v is None:
                    continue
                arr = fields.setdefault(hsp_name, [None] * HSP_SNAPSHOT_SLOTS)
                arr[snap_idx] = float(v)
    return out


def _apply_output(path_dict: dict[str, Any], output_spec,
                  snap_overrides: dict[str, list[Any]] | None = None,
                  *, has_snapshots: bool = False) -> None:
    """Normalize the path's primary (lane-0 `b13`) output endpoint level/pan:
    schema defaults overlaid with the recipe `output` object. Runs AFTER
    `_emit_structural`, so an explicit `output` wins over a stale structural
    copy; wrapper shape is preserved (only `value` is updated).

    `snap_overrides` (from `_output_snapshot_overrides`) realizes the
    snapshot-level `output` field (#76): each overridden param gets a DENSE
    8-slot `snapshots` array (unset slots densify to the base value, matching
    `generate._wrap_value_with_snapshots`) and its `value` re-syncs to slot 0
    (activesnapshot is always 0 on authored output). When the spec declares
    snapshots (`has_snapshots`), the recipe is authoritative for the
    per-snapshot output state: a param WITHOUT an authored override gets any
    stale `snapshots` array (a verbatim structural carry from `view`, or a
    chassis leak) dropped — the same "explicit recipe wins" rule the base
    value already follows. Without declared snapshots the arrays are left
    verbatim (today's carry behavior for placeholder-named presets)."""
    b13 = path_dict.get("b13")
    is_output = (isinstance(b13, dict) and b13.get("type") == "output"
                 and b13.get("slot"))
    if not is_output:
        if output_spec is not None or snap_overrides:
            raise GenerateError(
                "path has no lane-0 output endpoint (b13); cannot apply "
                "output level/pan."
            )
        return
    values = dict(flowparams.OUTPUT_HSP_DEFAULTS)
    if output_spec is not None:
        if output_spec.level is not None:
            values["gain"] = float(output_spec.level)
        if output_spec.pan is not None:
            values["pan"] = float(output_spec.pan)
        if output_spec.to is not None:
            # The destination IS the endpoint model (b13 carries no routing
            # param). Same "explicit recipe wins over a stale structural copy"
            # rule the level/pan values follow -- this runs after
            # `_emit_structural`.
            b13["slot"][0]["model"] = \
                flowparams.OUTPUT_DESTINATIONS[output_spec.to]
    params = b13["slot"][0].setdefault("params", {})
    for name, v in values.items():
        wrapped = params.get(name)
        if isinstance(wrapped, dict) and not (
            "1" in wrapped and isinstance(wrapped.get("1"), dict)
        ):
            wrapped["value"] = v
        else:
            wrapped = {"value": v}
            params[name] = wrapped
        overrides = (snap_overrides or {}).get(name)
        if overrides and any(o is not None for o in overrides):
            snaps = [v if o is None else o for o in overrides]
            wrapped["snapshots"] = snaps
            wrapped["value"] = snaps[0]
        elif has_snapshots:
            wrapped.pop("snapshots", None)


def apply_mic_preference(recipe: dict[str, Any], mic, chassis=None) -> list[str]:
    """Inject the stored mic-input preference into a recipe, in place.

    The preference is a DEFAULT, not an override, so this backs off in every
    case where the author has said something of their own:

    - the recipe already gives that path an ``input`` — the recipe wins;
    - that path already carries blocks — it is somebody's second amp, not a
      free slot, and re-jacking its input would silence it;
    - another path's output is routed INTO the mic path (``to: "path2a"`` and
      friends), which makes an "empty" path anything but. This is checked in the
      RECIPE and, when ``chassis`` is given, in the chassis' own ``b13`` output
      models (``P35_OutputPath2*``) — routing the chassis baked in that the
      recipe does not restate (hgc-2kw.1).

    Returns a list of human-readable reasons it declined, for the caller to
    surface — silence here is what made the original mic bug so expensive.
    """
    if mic is None or not getattr(mic, "enabled", False):
        return []

    idx = mic.path
    paths = recipe.get("paths")
    if not isinstance(paths, list) or not paths:
        return []  # not a valid recipe — leave it for parse_spec to reject
    while len(paths) <= idx:
        paths.append({"blocks": []})
    target = paths[idx]
    if not isinstance(target, dict):
        return [f"mic preference skipped: paths[{idx}] is not an object."]

    if target.get("input") is not None:
        return [f"mic preference skipped: paths[{idx}] already sets its own "
                f"input ({target['input']!r}) — the recipe wins."]
    if target.get("blocks"):
        return [f"mic preference skipped: paths[{idx}] already has "
                f"{len(target['blocks'])} block(s); it is in use, not free."]

    for i, other in enumerate(paths):
        if i == idx or not isinstance(other, dict):
            continue
        dest = (other.get("output") or {}).get("to")
        if isinstance(dest, str) and dest.lower().startswith(f"path{idx + 1}"):
            return [f"mic preference skipped: paths[{i}] routes its output "
                    f"into paths[{idx}] ({dest!r}), so that path is not free."]

    # Same fed-by-another-path check against the CHASSIS flow (hgc-2kw.1): a
    # chassis path whose b13 output model is a `P35_OutputPath2*` routing into
    # the mic path makes it not free, even when the recipe doesn't restate the
    # routing. Mirrors the recipe check via the model -> `to` inverse map.
    cflow = (((chassis or {}).get("preset") or {}).get("flow")
             if isinstance(chassis, dict) else None) or []
    for i, pdict in enumerate(cflow):
        if i == idx or not isinstance(pdict, dict):
            continue
        b13 = pdict.get("b13")
        slots = b13.get("slot") if isinstance(b13, dict) else None
        model = slots[0].get("model") if isinstance(slots, list) and slots else None
        to = flowparams.OUTPUT_DESTINATION_BY_MODEL.get(model)
        if isinstance(to, str) and to.lower().startswith(f"path{idx + 1}"):
            return [f"mic preference skipped: the chassis routes path {i}'s "
                    f"output into path {idx} (b13 {model}), so that path is not "
                    f"free."]

    target["input"] = mic.input_field()
    if mic.level is not None:
        out = target.setdefault("output", {})
        if isinstance(out, dict) and out.get("level") is None:
            out["level"] = mic.level
    return []


def apply_stored_defaults(recipe: Any, shape: str = "hsp", chassis=None) -> None:
    """Apply stored user preferences to a RAW recipe dict, in place.

    Call this immediately before `parse_spec` at every entry point that turns
    a user-supplied recipe dict into a `Spec`. There are three
    (`cli.generate`, `generate.generate_preset`, `apply_recipe`) and a
    preference wired into only some of them is worse than one wired into
    none: it would apply or not depending on which verb the user reached for.

    `shape` is the chassis shape (`"hsp"` / `"hlx"`). The mic preference
    injects an `input` (Stadium-only routing); a `.hlx` chassis ignores input
    routing, so applying it there only trips the "Stadium-only ... ignored"
    warning for a field the user never authored — skip it for `.hlx` (hgc-srv).

    Never raises — a malformed preferences file disables the defaults rather
    than failing the generate, and says so on stderr.
    """
    if not isinstance(recipe, dict) or shape != "hsp":
        return
    from helixgen.preferences import load_preferences, _parse_mic_input
    try:
        mic = _parse_mic_input(load_preferences().mic_input)
    except Exception as e:
        print(f"stored preferences ignored (mic_input not applied): {e}",
              file=sys.stderr)
        return
    for why in apply_mic_preference(recipe, mic, chassis=chassis):
        print(why, file=sys.stderr)


def apply_recipe(
    recipe: dict[str, Any] | Spec,
    library,
    *,
    chassis: dict[str, Any],
    irs: Any = None,
    source: str = "recipe",
) -> dict[str, Any]:
    """Clone `chassis` and replay `recipe` onto it, returning an `.hsp` body dict.

    `recipe` is a spec-shaped dict (parsed via `spec.parse_spec`) or an
    already-parsed `Spec`. `chassis` is a Stadium `.hsp` chassis dict (e.g.
    from `library.load_chassis()`); a non-`hsp` chassis raises `GenerateError`
    (the legacy `.hlx` compose path in `generate.py` owns that shape).
    """
    shape = chassis.get(CHASSIS_SHAPE_KEY, "hlx")
    if shape != "hsp":
        raise GenerateError(
            f"recipe authoring supports only .hsp (Stadium) chassis; got "
            f"shape {shape!r}. Use generate.compose_preset for .hlx output."
        )

    # The stored mic preference is injected as a recipe-level default so it
    # flows through the ordinary input pipeline — same validation, same
    # endpoint normalization — rather than being a second way to route. The
    # chassis is passed so the fed-by-another-path guard also sees routing the
    # chassis baked into its b13 outputs (hgc-2kw.1).
    apply_stored_defaults(recipe, chassis=chassis)

    spec = recipe if isinstance(recipe, Spec) else parse_spec(recipe, source=source)

    resolved = resolve_blocks(spec, library)
    for chain in resolved:
        for block, user_params in chain:
            validate_params(block, user_params)

    # Reject `ir`/`no_ir`/`trails` on blocks that cannot carry them, matching
    # the guards `generate._compose_preset_hsp` enforces before placement.
    for path_entry, chain in zip(spec.paths, resolved):
        block_entries = [e for e in path_entry.blocks if isinstance(e, BlockEntry)]
        for block_entry, (block, _) in zip(block_entries, chain):
            is_ir = block.model_id.startswith(IR_MODEL_PREFIX)
            if block_entry.ir is not None and not is_ir:
                raise GenerateError(
                    f"block {block.display_name!r} is not an IR block; "
                    f"remove the 'ir' field or change the block"
                )
            if block_entry.no_ir and not is_ir:
                raise GenerateError(
                    f"block {block.display_name!r} is not an IR block; "
                    f"remove the 'no_ir' field or change the block"
                )
            if block_entry.trails is not None and not flowparams.trails_capable(
                block.category, block.model_id
            ):
                raise GenerateError(
                    f"Block {block_entry.block!r} sets \"trails\" but its "
                    f"category is {block.category!r}; trails (harness spillover) "
                    f"applies only to delay, reverb, and FX-Loop blocks."
                )

    enabled_map, param_map = _build_snapshot_overrides(spec, resolved)
    output_snap_map = _output_snapshot_overrides(spec)
    has_snapshots = bool(spec.snapshots)

    body = copy.deepcopy(chassis)
    # Strip private library annotations — not part of the wire format.
    for k in [k for k in body if isinstance(k, str) and _is_chassis_meta_key(k)]:
        del body[k]

    flow = body.setdefault("preset", {}).setdefault("flow", [])

    # --- input routing + endpoint params (spec §3.1: deterministic) --------
    for path_index, path_entry in enumerate(spec.paths):
        if path_index >= len(flow) or not isinstance(flow[path_index], dict):
            continue
        mode, input_spec = _effective_input(path_entry, path_index)
        mutate.set_input(body, path_index, mode)
        _normalize_input_endpoint(flow[path_index], mode, input_spec)

    # Chassis flows beyond the spec's paths keep their input model but get the
    # same deterministic endpoint-param normalization (a spec with 1 path on a
    # 2-flow chassis must produce the same flow[1] endpoints as regenerating
    # its own `view` projection, which lists every flow).
    device_id = (body.get("meta") or {}).get("device_id") or "stadium_xl"
    from helixgen import controllers as _controllers
    for path_index in range(len(spec.paths), len(flow)):
        path_dict = flow[path_index]
        if not isinstance(path_dict, dict):
            continue
        b00 = path_dict.get("b00")
        model = (b00.get("slot") or [{}])[0].get("model", "") if isinstance(b00, dict) else ""
        mode = _controllers.input_mode_for_model(device_id, model)
        if mode is not None:
            _normalize_input_endpoint(path_dict, mode, None)
        _apply_output(path_dict, None, has_snapshots=has_snapshots)

    # --- preset-level input impedance (used jacks only) ---------------------
    for jack, z in _resolve_jack_impedances(spec).items():
        body["preset"].setdefault("params", {})[f"{jack}Z"] = z

    # --- block placement (shared core helpers) -----------------------------
    for path_index, chain in enumerate(resolved):
        if path_index >= len(flow):
            raise GenerateError(
                f"Spec has {len(resolved)} paths but chassis flow has only "
                f"{len(flow)} path(s)."
            )
        path_dict = flow[path_index]
        if not isinstance(path_dict, dict):
            raise GenerateError(
                f"Chassis flow path {path_index} is not an object; cannot place blocks."
            )
        path_entry = spec.paths[path_index]
        eff = _assign_positions(path_entry, path_index)
        # Per-lane capacity is enforced by `_assign_positions` itself: a 13th
        # block (or a 12-block lane plus a split/join) resolves to a pos outside
        # 1..12 and is refused there, by name — as is an explicit `pos` aimed at
        # an endpoint slot, which the old count-based guard walked straight past.
        block_entries = [e for e in path_entry.blocks if isinstance(e, BlockEntry)]
        for chain_idx, (block, user_params) in enumerate(chain):
            block_entry = block_entries[chain_idx]
            lane, pos, key = eff[id(block_entry)]

            resolved_irhash: str | None = None
            if block.model_id.startswith(IR_MODEL_PREFIX) and not block_entry.no_ir:
                resolved_irhash = _resolve_irhash(
                    block_default=block.default_irhash,
                    spec_ir=block_entry.ir,
                    irs=irs,
                )

            path_dict[key] = _to_hsp_bnn(
                block, user_params,
                position=pos,
                path_index=lane,
                enabled_base=block_entry.enabled,
                enabled_overrides=enabled_map.get((path_index, chain_idx)),
                param_overrides=param_map.get((path_index, chain_idx)),
                irhash=resolved_irhash,
                raw=block_entry.raw,
                trails=block_entry.trails,
            )
        _emit_splits(path_dict, path_entry, eff)
        _emit_structural(path_dict, path_entry)
        # Output level/pan LAST, so an explicit recipe `output` (and any
        # snapshot-level `output` overrides, #76) wins over a verbatim
        # structural endpoint carried from `view`.
        _apply_output(path_dict, path_entry.output,
                      output_snap_map.get(path_index),
                      has_snapshots=has_snapshots)

    # --- controller wiring (mutate verbs) ----------------------------------
    # Reset chassis-carryover scribble strips: the cloned chassis carries the
    # ORIGINATING preset's fs_label/fs_color values, which would silently leak
    # stale labels onto an authored tone (and read back out of `view` as if
    # the recipe had set them). Authored output carries only what the recipe
    # declares; bypass/fs_topidx keep the chassis shape.
    for entry in (body.get("preset", {}).get("sources") or {}).values():
        if isinstance(entry, dict):
            if "fs_label" in entry:
                entry["fs_label"] = ""
            if "fs_color" in entry:
                entry["fs_color"] = "auto"

    for fs in spec.footswitches:
        mutate.wire_footswitch(
            body, fs.switch, fs.block, fs.behavior, library,
            path=fs.path, lane=fs.lane, pos=fs.pos,
            param=fs.param, min=fs.min, max=fs.max,
            curve=fs.curve, threshold=fs.threshold,
            label=fs.label, color=fs.color,
        )
    for assignment in spec.expression:
        targets = [
            {
                "block": t.block, "param": t.param, "min": t.min, "max": t.max,
                "path": t.path, "lane": t.lane, "pos": t.pos, "curve": t.curve,
                "threshold": t.threshold,
            }
            for t in assignment.targets
        ]
        mutate.wire_expression(body, assignment.pedal, targets, library)
    for assignment in spec.midi:
        midi_targets = [
            {
                "block": t.block, "param": t.param, "bypass": t.bypass,
                "min": t.min, "max": t.max,
                "path": t.path, "lane": t.lane, "pos": t.pos,
            }
            for t in assignment.targets
        ]
        mutate.wire_midi(body, assignment.cc, midi_targets, library)
    for cmd in spec.commands:
        mutate.wire_command(
            body, cmd.switch, cmd.command, cmd.fields,
            behavior=cmd.behavior, toggle=cmd.toggle,
            label=cmd.label, color=cmd.color,
        )

    # Auto-placed branches move under their split (see `layout`);
    # a path giving any lane-1 block an explicit `pos` is placed as written.
    auto = [i for i, p in enumerate(spec.paths)
            if not any(isinstance(e, BlockEntry) and e.lane == 1 and e.pos is not None
                       for e in p.blocks)]
    align_branches(body, auto)
    for i in unaligned(body, auto):
        print(f"warning: {spec.name!r} path {i}: no room to place the parallel "
              f"branch between its split and join; it may play or edit wrongly "
              f"on the device. Use fewer blocks on this path.", file=sys.stderr)

    # --- snapshot metadata + active-snapshot pointer -----------------------
    body["preset"]["snapshots"] = _build_snapshot_metadata(spec)
    body["preset"].setdefault("params", {})["activesnapshot"] = 0

    # --- meta + provenance --------------------------------------------------
    meta = body.setdefault("meta", {})
    meta["name"] = spec.name
    # The donor chassis's `info` is the factory preset's notes (its rig
    # description) — carrying it verbatim annotated every authored tone with
    # someone else's rig (hgc-a8p). Clear it here, the generate-side authority
    # on output meta: chassis-extract-time clearing would miss chassis already
    # stored in a library. We have no tone description to substitute, so blank.
    meta["info"] = ""
    if spec.author is not None:
        meta["author"] = spec.author
    meta["helixgen"] = _provenance(source)
    return body


def generate_from_recipe(
    recipe: dict[str, Any] | Spec,
    library,
    *,
    irs: Any = None,
    chassis: dict[str, Any],
    source: str = "recipe",
) -> bytes:
    """Author a `.hsp` body from `recipe` and serialize it to Stadium bytes."""
    return dumps_hsp(apply_recipe(recipe, library, chassis=chassis, irs=irs, source=source))
