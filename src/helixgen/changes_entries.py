"""Concrete tone-affecting change entries, registered onto changes.REGISTRY.

Each entry is a content detector + idempotent in-place migration for one
shipped engine fix. Importing this module registers them all (via
:func:`helixgen.changes.register`). Entries are added here as fixes land;
`library upgrade` and `helixgen changes` pick them up automatically.
"""
from __future__ import annotations

import re
from typing import Any, List, Tuple

from helixgen.changes import ChangeEntry, Finding, register
from helixgen.generate import HSP_SNAPSHOT_SLOTS
from helixgen.layout import align_branches, misplaced

_BLOCK_KEY = re.compile(r"b\d+$")


# ---------------------------------------------------------------------------
# fs-bypass-snapshot-assign (core #143, engine 0.84.0)
# ---------------------------------------------------------------------------
def _stale_bypass_coords(body: dict) -> List[Tuple[int, str]]:
    """(flow_index, block_key) for every block whose ``@enabled`` carries a
    footswitch/EXP bypass controller but no per-snapshot ``snapshots`` array.

    A controller on ``@enabled`` (as opposed to on a param's value wrapper) is
    exactly a bypass assignment; a dense/varying ``snapshots`` array means the
    fix already applied (or the tone authored a varying bypass) — left alone.
    """
    coords: List[Tuple[int, str]] = []
    flow = ((body.get("preset") or {}).get("flow")) or []
    for fi, path_dict in enumerate(flow):
        if not isinstance(path_dict, dict):
            continue
        for key, wrapper in path_dict.items():
            if not _BLOCK_KEY.fullmatch(key) or not isinstance(wrapper, dict):
                continue
            enabled = wrapper.get("@enabled")
            if not isinstance(enabled, dict):
                continue
            if enabled.get("controller") is not None and "snapshots" not in enabled:
                coords.append((fi, key))
    return coords


def _fs_bypass_detect(ctx: Any) -> Finding:
    coords = _stale_bypass_coords(ctx.body)
    if not coords:
        return Finding(False, [], "unchanged")
    return Finding(True, [k for _, k in coords], "would-assign",
                   f"{len(coords)} bypass block(s)")


def _fs_bypass_apply(ctx: Any) -> Finding:
    coords = _stale_bypass_coords(ctx.body)
    for fi, key in coords:
        enabled = ctx.body["preset"]["flow"][fi][key]["@enabled"]
        base = enabled.get("value")
        enabled["snapshots"] = [True if base is None else bool(base)] * HSP_SNAPSHOT_SLOTS
    if not coords:
        return Finding(False, [], "unchanged")
    return Finding(True, [k for _, k in coords], "assigned",
                   f"{len(coords)} bypass block(s)")


# ---------------------------------------------------------------------------
# headphones-highcut (core #116, engine 0.65.0)
# ---------------------------------------------------------------------------
def _retrofit(ctx: Any):
    """Run the headphones room-mic High Cut retrofit on ctx.body (read-only:
    returns a result carrying .changed / .body / .venue_detail / .skip_reason).
    None when the entry's resources were not loaded."""
    from helixgen import venue as _venue
    r = ctx.resources
    if "block_library" not in r:
        return None
    return _venue.retrofit_headphones(
        ctx.body, ctx.variant.venue_detail, r["block_library"], r["irs"],
        close_highcut_hz=r["close_highcut_hz"])


def _headphones_detect(ctx: Any) -> Finding:
    if getattr(ctx.variant, "venue", None) != "headphones":
        return Finding(False, [], "unchanged")
    res = _retrofit(ctx)
    if res is None or not res.changed:
        return Finding(False, [], "unchanged")
    return Finding(True, [], "would-retrofit", "room-mic High Cut")


def _headphones_apply(ctx: Any) -> Finding:
    if getattr(ctx.variant, "venue", None) != "headphones":
        return Finding(False, [], "unchanged")
    res = _retrofit(ctx)
    if res is None or not res.changed:
        return Finding(False, [], "unchanged")
    # ponytail: detect+apply each recompute the retrofit (~2x per headphones
    # variant); headphones variants are few, so no result cache yet.
    ctx.body = res.body
    ctx.variant.venue_detail = res.venue_detail
    return Finding(True, [], "retrofitted", "room-mic High Cut")


register(ChangeEntry(
    id="headphones-highcut",
    landed_in="0.65.0",
    kind="bugfix",
    summary="clamp a wide-open room mic to the headphones High Cut ceiling",
    research=(
        "Older headphones variants were built with the room IR wide open. The "
        "venue retrofit mirrors the close mic's High Cut onto the room IR "
        "(applying the ceiling to a wide-open close) and re-matches the room "
        "Level. A room IR whose High Cut was set by hand is left alone."),
    detect=_headphones_detect,
    apply=_headphones_apply,
))


# ---------------------------------------------------------------------------
# factory-info-clear (core #117/#132, engine 0.65.0)
# ---------------------------------------------------------------------------
def _factory_info_detect(ctx: Any) -> Finding:
    donors = ctx.resources.get("factory_donor_infos") or set()
    info = (ctx.body.get("meta") or {}).get("info")
    if isinstance(info, str) and info and info in donors:
        return Finding(True, [], "would-clear", "factory meta.info leakage")
    return Finding(False, [], "unchanged")


def _factory_info_apply(ctx: Any) -> Finding:
    if not _factory_info_detect(ctx).affected:
        return Finding(False, [], "unchanged")
    ctx.body["meta"]["info"] = ""
    return Finding(True, [], "cleared", "factory meta.info leakage")


register(ChangeEntry(
    id="factory-info-clear",
    landed_in="0.65.0",
    kind="cosmetic",
    summary="clear leaked factory rig notes from meta.info",
    research=(
        "Tones generated before hgc-a8p copied the donor chassis wholesale and "
        "kept its factory rig notes in meta.info. The donor string is recorded "
        "verbatim in the library's chassis.json; a tone whose meta.info matches "
        "it exactly is factory leakage and is cleared. A note the user set "
        "themselves never matches, so it is left alone."),
    detect=_factory_info_detect,
    apply=_factory_info_apply,
))


register(ChangeEntry(
    id="fs-bypass-snapshot-assign",
    landed_in="0.84.0",
    kind="bugfix",
    summary="footswitch/EXP-bypassed blocks are snapshot-assigned "
            "(fixes path-dependent snapshot recall)",
    research=(
        "Pre-0.84 wire_footswitch attached a bypass controller to a block's "
        "@enabled without a per-snapshot array, so a stomp survived snapshot "
        "switches and recall was path-dependent (Soft->Heavy->Soft != "
        "load->Soft). The fix pins a dense [bool(value)]*8 array; a missing "
        "value is ENABLED. An authored varying array is left untouched."),
    detect=_fs_bypass_detect,
    apply=_fs_bypass_apply,
))


# ---------------------------------------------------------------------------
# branch-under-split (engine 0.114.0)
# ---------------------------------------------------------------------------
def _branch_detect(ctx: Any) -> Finding:
    hits = misplaced(ctx.body)
    if not hits:
        return Finding(False, [], "unchanged")
    return Finding(True, [k for _, keys in hits for k in keys], "would-move",
                   "parallel branch outside its split/join columns")


def _branch_apply(ctx: Any) -> Finding:
    found = _branch_detect(ctx)
    if not found.affected:
        return found
    align_branches(ctx.body)
    return Finding(True, found.blocks, "moved", found.detail)


register(ChangeEntry(
    id="branch-under-split",
    landed_in="0.114.0",
    kind="bugfix",
    summary="parallel branch blocks sit under their own split "
            "(Stadium editor layout)",
    research=(
        "generate numbered lane 1 from column 1 whatever the split's column, "
        "so the branch lay outside its split/join on the Stadium grid. Factory "
        "presets put it between them, with the split pointing straight down. "
        "Block order and settings are unchanged. Re-copy the tone to the "
        "device after upgrading: every re-copy also rewrites the DSP 2 split "
        "pointer that older installs put off the grid."),
    detect=_branch_detect,
    apply=_branch_apply,
))
