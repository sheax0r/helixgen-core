"""Keep parallel branches under their own split on the 2x14 grid.

The Stadium's editor lays a path out by COLUMN: a split at column ``s`` drops
straight down to row 1 (``bblk = 14 + s``), and its branch blocks occupy row-1
columns between the split and its join. Line 6's factory presets follow that
(36 of 37 split/join nodes on fw 1.5). helixgen used to number lane 1 from
column 1 whatever the split's column, which routes audio (the split pointed
back at column 1) but leaves the branch outside its own split/join.
"""
from __future__ import annotations

import re
from typing import Any

from helixgen.flowparams import lane_pos

_LAST = 12  # last user column of a row
_NO_INPUT = "P35_InputNone"


_KEY = re.compile(r"b\d\d")


def _keys(path: dict[str, Any]) -> list[str]:
    return sorted(k for k in path if _KEY.fullmatch(k))


def _model(bnn: Any) -> str:
    slot = (bnn or {}).get("slot") or [{}]
    return (slot[0].get("model") or "") if isinstance(slot[0], dict) else ""


def branch_regions(path: dict[str, Any]) -> list[list[Any]] | None:
    """``[split col, join col | None, owned lane-1 cols]`` in grid order, or
    None for wiring this can't reason about (nested, or a stray join)."""
    cols = {lane_pos(k): path[k] for k in _keys(path) if isinstance(path[k], dict)}
    regions: list[list[Any]] = []
    for (lane, c), b in sorted(cols.items()):
        if lane or b.get("type") not in ("split", "join"):
            continue
        is_open = bool(regions) and regions[-1][1] is None
        if (b["type"] == "split") == is_open:
            return None
        if is_open:
            regions[-1][1] = c
        else:
            regions.append([c, None, []])

    def declared(r: list[Any]) -> range:
        ends = [path[f"b{c:02d}"].get("branch") for c in r[:2] if c is not None]
        if len(ends) < 2 or not all(
                isinstance(e, str) and e[1:].isdigit() and lane_pos(e)[0] for e in ends):
            return range(0)
        lo, hi = sorted(lane_pos(e)[1] for e in ends)
        return range(lo, hi + 1)

    joined = [r for r in regions if r[1] is not None]
    for c in sorted(p for lane, p in cols if lane and 1 <= p <= _LAST):
        named = [r for r in regions if c in declared(r)]
        inside = [r for r in regions if r[0] <= c <= (r[1] or _LAST)]
        if len(named) == 1:
            owner = named[0]
        elif inside:
            owner = inside[0]
        elif joined:   # what the signal reaches: the first join at/after it
            owner = next((r for r in joined if r[1] >= c), joined[-1])
        else:
            return None
        owner[2].append(c)
    return regions


def _outside(path: dict[str, Any]) -> bool:
    """True when a branch block lies outside its own split/join columns."""
    if _model(path.get("b14")) not in ("", _NO_INPUT):
        return False                   # row 1 is a path of its own
    return any(not r[0] <= c <= (r[1] or _LAST)
               for r in branch_regions(path) or [] for c in r[2])


def _fit(path: dict[str, Any], regions: list[tuple]) -> dict[str, str] | None:
    """``{old key: new key}`` placing every branch between its split's and
    join's columns, or None when the row has no room.

    ``regions`` is ``(split col, join col | None, lane-1 cols, offsets)``:
    ``offsets`` are the wanted columns relative to the split, None to leave
    that branch where it is. Lane 0 slides right only as far as needed (a gap
    absorbs it); a join moves only when its branch would not fit before it.
    A branch may start directly beneath its split and end directly beneath its
    join, as in factory presets."""
    split_at = {r[0]: r for r in regions}
    join_at = {r[1]: r for r in regions if r[1] is not None}
    moves: dict[str, str] = {}
    new_col: dict[int, int] = {}
    prev = 0
    for old in (c for lane, c in map(lane_pos, _keys(path))
                if lane == 0 and 1 <= c <= _LAST):
        new = max(old, prev + 1)
        if old in join_at:
            split, _, owned, offsets = join_at[old]
            if offsets is not None:
                new = max(new, new_col[split] + len(owned) - 1)
        new_col[old] = prev = new
        moves[f"b{old:02d}"] = f"b{new:02d}"
    for split, join, owned, offsets in split_at.values():
        limit = _LAST if join is None else new_col[join]
        for c, off in reversed(list(zip(owned, offsets or ()))):
            limit = min(new_col[split] + off, limit)
            if limit < new_col[split]:
                return None
            moves[f"b{14 + c:02d}"] = f"b{14 + limit:02d}"
            limit -= 1
    landed = [moves.get(k, k) for k in _keys(path)]
    if prev > _LAST or len(set(landed)) != len(landed):
        return None
    return {a: b for a, b in moves.items() if a != b}


def _offsets(split: int, join: int | None, owned: list[int]) -> list[int] | None:
    """Each branch column relative to the split; None for a stray branch."""
    ok = all(split <= c <= (join or _LAST) for c in owned)
    return [c - split for c in owned] if ok else None


def _plan(path: dict[str, Any]) -> dict[str, str]:
    """``{old key: new key}`` putting every branch inside its split/join
    columns; ``{}`` when already so, or when the row has no room."""
    if not _outside(path):
        return {}
    return _fit(path, [(s, j, owned, _offsets(s, j, owned)
                        or [1 + i for i in range(len(owned))])
                       for s, j, owned in branch_regions(path) or []]) or {}


def misplaced(body: dict[str, Any]) -> list[tuple[int, list[str]]]:
    """``(path index, keys that would move)`` for each path needing alignment."""
    flows = (body.get("preset") or {}).get("flow") or []
    plans = ((i, _plan(p)) for i, p in enumerate(flows) if isinstance(p, dict))
    return [(i, sorted(m)) for i, m in plans if m]


def unaligned(body: dict[str, Any], paths: Any) -> list[int]:
    """Indices among ``paths`` whose branch is outside its split/join."""
    flows = (body.get("preset") or {}).get("flow") or []
    return [i for i in paths if i < len(flows) and isinstance(flows[i], dict)
            and _outside(flows[i])]


def align_branches(body: dict[str, Any], paths: Any = None) -> bool:
    """Move each misplaced branch under its split, in place. Signal order and
    every block's settings are unchanged; split/join pointers and MIDI records
    follow. Returns whether anything moved. ``paths`` limits the path indices."""
    changed = False
    for i, path in enumerate((body.get("preset") or {}).get("flow") or []):
        if not isinstance(path, dict) or (paths is not None and i not in paths):
            continue
        moves = _plan(path)
        if not moves:
            continue
        owned = {f"b{r[0]:02d}": (r[1], r[2]) for r in branch_regions(path) or []}
        for split, (join, cols) in owned.items():
            if cols and join is not None:
                path[split]["branch"] = f"b{14 + cols[0]:02d}"
                path[f"b{join:02d}"]["branch"] = f"b{14 + cols[-1]:02d}"
            elif not cols and lane_pos(path[split].get("branch") or "b00")[0]:
                # An empty branch enters row 1 beneath its split: re-derived.
                path[split].pop("branch")
        _move(body, i, moves)
        changed = True
    return changed


def follow_splits(body: dict[str, Any], path_index: int,
                  regions: list[list[Any]] | None, key_map: dict[str, str]) -> bool:
    """After an edit slid lane 0 (``key_map``: old key -> new key), slide each
    branch along with its split. ``regions`` is `branch_regions` from BEFORE
    the edit. A branch that was already outside its split/join stays put.
    False when the row has no room: the caller must undo its edit."""
    def now(col: int | None) -> int | None:
        old = f"b{col or 0:02d}"
        return col and lane_pos(key_map.get(old, old))[1]

    moves = _fit(body["preset"]["flow"][path_index],
                 [(now(s), now(j), owned, _offsets(s, j, owned))
                  for s, j, owned in regions or []])
    if moves:
        _move(body, path_index, moves)
    return moves is not None


def _move(body: dict[str, Any], path_index: int, moves: dict[str, str]) -> None:
    from helixgen.mutate import _remap_midi_positions
    path = body["preset"]["flow"][path_index]
    moved = {moves.get(k, k): path.pop(k) for k in _keys(path)}
    for key, bnn in sorted(moved.items()):
        path[key] = bnn
        if not isinstance(bnn, dict):
            continue
        if key in moves.values():
            bnn["position"] = lane_pos(key)[1]
        for ptr in ("branch", "endpoint"):
            if bnn.get(ptr) in moves:
                bnn[ptr] = moves[bnn[ptr]]
    for lane in (0, 1):
        _remap_midi_positions(body, path_index, lane, {
            lane_pos(a)[1]: lane_pos(b)[1]
            for a, b in moves.items() if lane_pos(a)[0] == lane})
