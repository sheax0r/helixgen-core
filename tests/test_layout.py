"""Parallel branches sit under their own split, and split pointers stay on the
flow's own grid -- the two things factory presets do and helixgen's did not."""
import copy
import json
from types import SimpleNamespace

import pytest

from helixgen import changes, changes_entries, mutate  # noqa: F401
from helixgen.device import content, transcode, untranscode
from helixgen.generate import compose_preset
from helixgen.layout import align_branches, misplaced
from helixgen.spec import parse_spec

Y = "P35_AppDSPSplitY"


def _b(kind, model="M", **kw):
    return {"type": kind, "slot": [{"model": model, "params": {}}], **kw}


def _cells(path):
    return {k: v["slot"][0]["model"] for k, v in path.items()}


def _old_layout():
    """What helixgen <0.114 wrote: branch at b15, split at b04, USB tap at b11."""
    return {"preset": {"flow": [{
        "b00": _b("input", endpoint="b13"),
        "b03": _b("amp", "AMP"),
        "b04": _b("split", Y, branch="b15", endpoint="b06"),
        "b05": _b("cab", "CAB_A"),
        "b06": _b("join", "J", branch="b15", endpoint="b04"),
        "b07": _b("fx", "DLY"),
        "b11": _b("split", Y),
        "b13": _b("output", endpoint="b00"),
        "b15": _b("cab", "CAB_B"),
        "b27": _b("output", "P35_OutputUSB3_4"),
    }], "_helixgen_midi": [
        {"path": 0, "lane": 1, "pos": 1, "cc": 9, "block": "CAB_B"}]}}


def test_branch_moves_under_its_split_and_nothing_else_does():
    body = _old_layout()
    before = _cells(body["preset"]["flow"][0])
    assert align_branches(body)
    path = body["preset"]["flow"][0]
    want = dict(before)
    want["b19"] = want.pop("b15")
    assert _cells(path) == want
    assert (path["b04"]["branch"], path["b04"]["endpoint"]) == ("b19", "b06")
    assert (path["b06"]["branch"], path["b06"]["endpoint"]) == ("b19", "b04")
    assert body["preset"]["_helixgen_midi"][0]["pos"] == 5
    assert not misplaced(body) and not align_branches(body)      # idempotent


def test_long_branch_slides_the_join_into_the_gap():
    body = _old_layout()
    path = body["preset"]["flow"][0]
    for i in range(16, 19):
        path[f"b{i}"] = _b("fx", f"FX{i}")
    path["b06"]["branch"] = "b18"
    align_branches(body)
    cells = _cells(body["preset"]["flow"][0])
    assert [cells[k] for k in ("b18", "b19", "b20", "b21")] == ["CAB_B", "FX16", "FX17", "FX18"]
    assert cells["b07"] == "J" and cells["b08"] == "DLY" and cells["b11"] == Y


def test_each_pair_keeps_its_own_branch():
    body = {"preset": {"flow": [{
        "b02": _b("split", Y, branch="b15", endpoint="b04"),
        "b04": _b("join", "J1", branch="b15", endpoint="b02"),
        "b07": _b("split", Y, branch="b16", endpoint="b09"),
        "b09": _b("join", "J2", branch="b16", endpoint="b07"),
        "b15": _b("fx", "ONE"), "b16": _b("fx", "TWO")}]}}
    align_branches(body)
    cells = _cells(body["preset"]["flow"][0])
    assert cells["b17"] == "ONE" and cells["b22"] == "TWO"


@pytest.mark.parametrize("edit", [
    # no room for the branch and join
    lambda p: p.update({f"b{i:02d}": _b("fx") for i in range(1, 13) if i not in (4, 6, 11)}
                       | {f"b{i}": _b("fx") for i in range(16, 25)}, b06={**p["b06"], "branch": "b24"}),
    # row 1 is an independent path with its own input
    lambda p: p.update(b14=_b("input", "P35_InputMic")),
    # already native: branch within the split/join columns
    lambda p: p.update(b19=p.pop("b15")),
])
def test_left_exactly_alone(edit):
    body = _old_layout()
    edit(body["preset"]["flow"][0])
    before = copy.deepcopy(body)
    assert not align_branches(body)
    assert body == before


def _spec(pos=None):
    branch = {"block": "Brit Amp", "lane": 1, **({"pos": pos} if pos else {})}
    return parse_spec({"name": "n", "paths": [{"blocks": [
        {"block": "Tube Drive"}, {"block": "Tube Drive"},
        {"split": {"model": Y}}, {"block": "Brit Amp"}, branch,
        {"join": {}}, {"block": "Tube Drive"}]}]})


def test_generate_places_the_branch_under_the_split(hsp_library):
    path = compose_preset(_spec(), hsp_library, source="t")["preset"]["flow"][0]
    assert path["b03"]["type"] == "split" and path["b05"]["type"] == "join"
    assert "b18" in path and "b15" not in path
    assert path["b18"]["position"] == 4 and path["b03"]["branch"] == "b18"


def test_generate_honours_an_explicit_branch_pos(hsp_library):
    path = compose_preset(_spec(pos=1), hsp_library, source="t")["preset"]["flow"][0]
    assert "b15" in path and "b18" not in path


def _push(body):
    """Insert at the head of path 0's lane 0, as add_block does."""
    path = body["preset"]["flow"][0]
    regions = mutate.branch_regions(path)
    km = mutate._insert_lane0(body, 0, 0, _b("fx", "HD2_DistTube"), [])[1]
    mutate._follow(body, 0, regions, km)


def _models(body):
    return sorted(json.dumps(v["slot"][0], sort_keys=True)
                  for k, v in body["preset"]["flow"][0].items() if k[:1] == "b")


def _grid(row0, row1, split, join):
    """Row-0/row-1 columns -> a body; each block's Gain is its own label."""
    def amp(n):
        return {"type": "amp", "position": 0, "path": 0, "@enabled": {"value": True},
                "slot": [{"model": "HD2_AmpBrit", "params": {"Drive": {"value": n / 100}}}]}
    path = {f"b{c:02d}": amp(c) for c in row0}
    path |= {f"b{14 + c}": amp(14 + c) for c in row1}
    ends = (f"b{14 + row1[0]}", f"b{14 + row1[-1]}")
    path[f"b{split:02d}"] = _b("split", Y, branch=ends[0], endpoint=f"b{join:02d}")
    path[f"b{join:02d}"] = _b("join", "P35_AppDSPJoin", branch=ends[1], endpoint=f"b{split:02d}")
    for key, bnn in path.items():
        bnn["position"] = int(key[1:]) % 14
    return {"preset": {"flow": [path]}}


def test_a_gap_that_absorbs_the_slide_does_not_push_the_branch_past_the_join():
    body = _grid([1, 3], [3, 5], split=2, join=5)
    want = _models(body)
    _push(body)
    path = body["preset"]["flow"][0]
    assert path["b03"]["type"] == "split" and path["b05"]["type"] == "join"
    assert {"b18", "b19"} <= set(path) and not misplaced(body)
    assert [m for m in want if m not in _models(body)] == []


def test_two_tight_pairs_do_not_land_on_each_other():
    body = _grid([1, 2], [3, 4], split=3, join=4)
    second = _grid([], [5, 6, 8], split=5, join=8)["preset"]["flow"][0]
    body["preset"]["flow"][0].update(second)
    want = _models(body)
    _push(body), _push(body)
    assert set(want) <= set(_models(body)) and not misplaced(body)
    assert [len(r[2]) for r in mutate.branch_regions(body["preset"]["flow"][0])] == [2, 3]


def test_a_tight_branch_slides_the_join_or_the_edit_is_refused():
    body = _grid([1, 3], [2, 3, 4], split=2, join=4)     # gap only after join
    _push(body)
    assert not misplaced(body)
    full = _grid([1, 3, *range(6, 13)], [2, 3, 4, 5], split=2, join=5)
    before = copy.deepcopy(full)
    with pytest.raises(mutate.LaneFullError), mutate._atomic(full):
        _push(full)                                      # gap at 4 absorbs it
    assert full == before


def test_an_old_layout_branch_is_never_dragged_onto_the_row1_input(hsp_library):
    body = _grid([2, 3, 5, 7, 8, 9, 10, 11, 12], [1], split=4, join=6)
    want = _models(body)
    mutate.add_block(body, "Tube Drive", hsp_library)
    path = body["preset"]["flow"][0]
    assert "b14" not in path and "b15" in path
    assert set(want) <= set(_models(body))


@pytest.mark.parametrize("branch", [1, 4])      # pre-0.114 layout, native layout
def test_wrap_beside_an_existing_pair_keeps_every_block(hsp_library, branch):
    body = _grid([1, 2, 4], [branch], split=3, join=5)
    want = _models(body)
    for pos in (1, None):
        pos = pos or max(k for k in (1, 2, 3, 4, 5, 6)
                         if body["preset"]["flow"][0].get(f"b{k:02d}", {}).get("slot", [{}])[0]
                         .get("params", {}).get("Drive") == {"value": 0.02})
        mutate.wrap_in_split(body, "HD2_AmpBrit", "Tube Drive", hsp_library, lane=0, pos=pos)
    assert set(want) <= set(_models(body)) and not misplaced(body)
    regions = mutate.branch_regions(body["preset"]["flow"][0])
    assert [len(r[2]) for r in regions] == [1, 1, 1]


def test_generate_warns_when_a_branch_has_no_room(hsp_library, capsys):
    blocks = [{"block": "Tube Drive"}] * 8 + [{"split": {"model": Y}}] + [
        {"block": "Brit Amp", "lane": 1}] * 6 + [{"join": {}}]
    compose_preset(parse_spec({"name": "n", "paths": [{"blocks": blocks}]}),
                   hsp_library, source="t")
    assert "no room" in capsys.readouterr().err


def test_odd_keys_are_ignored():
    body = {"preset": {"flow": [{"b4": _b("split", Y), "b6": _b("join"), "b15": _b("fx")}]}}
    assert misplaced(body) == [] and not align_branches(body)


def test_a_branch_follows_the_split_an_edit_pushes(hsp_library):
    body = compose_preset(_spec(), hsp_library, source="t")
    path = body["preset"]["flow"][0]
    branch = path["b18"]
    for _ in range(3):
        _push(body)
    assert path["b06"]["type"] == "split" and path["b08"]["type"] == "join"
    assert path["b21"] is branch and path["b21"]["position"] == 7
    assert path["b06"]["branch"] == path["b08"]["branch"] == "b21"


# --- device pointers ---------------------------------------------------------

def _pointers(doc):
    return {(fi, gp): (b["bflw"], b["bblk"])
            for fi, flow in enumerate(doc["sfg_"]["flow"])
            for gp, b in untranscode._iter_blocks(flow) if b.get("hasb")}


def _two_paths():
    drive = {"block": "HD2_DistMinotaurMono", "params": {}}
    s, j = transcode._SPLIT_SCAFFOLD, transcode._JOIN_SCAFFOLD
    path = {"blocks": [{**drive, "lane": 0, "pos": 4}, {**drive, "lane": 1, "pos": 4}],
            "structural": [{**copy.deepcopy(s), "_pos": 3, "_lane": 0},
                           {**copy.deepcopy(j), "_pos": 5, "_lane": 0},
                           {**copy.deepcopy(s), "_pos": 11, "_lane": 0}]}
    return {"name": "x", "paths": [path, copy.deepcopy(path)]}


def test_pointers_are_slots_in_their_own_flow():
    """Factory presets: always 14 + column, in BOTH flows. A flow-1 pointer of
    28 + slot is off the 28-slot grid; the device then links the split to flow
    0's input."""
    got = _pointers(transcode.recipe_to_sbepgsm(_two_paths()))
    assert got == {(f, c): (f, 14 + c) for f in (0, 1) for c in (3, 5, 11)}


def test_pull_repairs_the_links_old_installs_left():
    doc = transcode.recipe_to_sbepgsm(_two_paths())
    blocks = {(fi, gp): b for fi, flow in enumerate(doc["sfg_"]["flow"])
              for gp, b in untranscode._iter_blocks(flow)}
    clean = _pointers(doc)
    blocks[0, 0].update(hasb=True, bflw=1, bblk=11)       # as fw 1.5 saved them
    blocks[1, 11].update(bflw=0, bblk=0)
    blocks[1, 3].update(bblk=28 + 17)                     # as helixgen wrote it
    body = untranscode.sbe_bytes_to_hsp(content.encode_content_data(doc), name="x")
    again = content.decode_any(transcode.hsp_to_sbepgsm(body))
    assert _pointers(again) == clean


def test_split_pointer_survives_a_device_shuffled_bmap():
    doc = transcode.recipe_to_sbepgsm(_two_paths())
    bmap = doc["sfg_"]["flow"][0]["bmap"]
    bmap[4], bmap[17] = bmap[17], bmap[4]
    for gp, b in untranscode._iter_blocks(doc["sfg_"]["flow"][0]):
        b["id__"] = bmap[gp]
    body = untranscode.sbe_bytes_to_hsp(content.encode_content_data(doc), name="x")
    assert body["preset"]["flow"][0]["b03"]["branch"] == "b17"


# --- library upgrade entry -----------------------------------------------------

def test_registry_entry_repairs_once():
    (e,) = [e for e in changes.REGISTRY if e.id == "branch-under-split"]
    ctx = SimpleNamespace(body=_old_layout())
    assert e.detect(ctx).blocks == ["b15"]
    assert e.apply(ctx).status == "moved"
    assert not e.detect(ctx).affected and not e.apply(ctx).affected
