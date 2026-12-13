"""The `device live` page's behaviour, exercised in Node against a fake DOM
(hgc-58a). The page is one self-contained HTML file with no build step, so
these scenarios load its real <script> and drive it with synthetic events and
server messages. Skipped where node is not installed."""
import shutil
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).parent
PAGE = HERE.parent / "src" / "helixgen" / "liveedit" / "page.html"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_page_scenarios_pass_in_node():
    r = subprocess.run(["node", str(HERE / "js" / "liveedit_page_scenarios.js")],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "all page scenarios pass" in r.stdout
    assert "FAIL" not in r.stdout


def test_page_never_builds_markup_from_server_strings():
    # every string from the device (preset, model, label, error text) is
    # untrusted — a preset name is user-editable on the hardware.
    js = PAGE.read_text().split("<script>")[1].split("</script>")[0]
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert sink not in js, f"page script uses {sink}"


def test_page_sends_the_revision_and_its_own_id_with_every_write():
    js = PAGE.read_text()
    assert "body.client = ME; body.rev = S.rev;" in js


def test_page_has_library_drawer_and_endpoints():
    html = PAGE.read_text()
    for marker in ('id="libtoggle"', 'id="drawer"', "/library/state", '"/library/" + action', '"/preset"'):
        assert marker in html, marker


def test_page_never_iterates_htmlcollection_with_foreach():
    # Element.children is an HTMLCollection in a real browser — it has no
    # .forEach (only NodeList does). The test DOM backs .children with a plain
    # Array, so a raw `.children.forEach` passes the Node scenarios but throws
    # in every browser. Require Array.from(...) (the convention elsewhere here).
    js = PAGE.read_text().split("<script>")[1].split("</script>")[0]
    assert ".children.forEach" not in js, "iterate Array.from(x.children), not x.children.forEach"


def test_page_has_library_browse_filter():
    # 81v.9: the Tones tab has a client-side filter (no device I/O / re-fetch).
    html = PAGE.read_text()
    for marker in ("function applyLibFilter", '"lsearch"', "libQuery",
                   "dataset.q", '"lempty"', '"lsetfilter"', "libSetMembers"):
        assert marker in html, marker


def test_adjsearch_does_not_disable_autocomplete():
    # The "Find knobs for" field is datalist-backed; current Chrome suppresses
    # the native <datalist> suggestion popup whenever autocomplete="off" is set,
    # so the attribute must stay off this input or the dropdown goes dead.
    html = PAGE.read_text()
    line = next(ln for ln in html.splitlines() if 'id="adjsearch"' in ln)
    assert 'autocomplete="off"' not in line, line


def test_page_has_ir_folder_controls():
    # 81v.7: IR rows group by library folder and can be (re)assigned a folder.
    html = PAGE.read_text()
    for marker in ('"/library/set_ir_folder"', '"lfolderhd"', '"Unfiled"',
                   "i.folder"):
        assert marker in html, marker


def test_page_has_library_import_control():
    # 81v.9: the Tones tab imports a .hsp FILE into the library via base64 POST.
    html = PAGE.read_text()
    for marker in ("function libImportRow", '"/library/import_file"',
                   "readAsDataURL", 'accept = ".hsp"'):
        assert marker in html, marker


def test_page_has_snapshot_panel_and_endpoints():
    html = PAGE.read_text()
    for marker in ('id="snappanel"', 'id="snapbody"', '"/snapshot/rename"', '"/snapshot"',
                   '"/snapshot/globals"', "Snapshot settings", "global.snapshot.edits",
                   '"/snapshot/copy"', '"/snapshot/swap"', "Paste here", "Swap here",
                   '"/snapshot/color"', "sp-swatch", "SNAP_COLORS"):
        assert marker in html, marker


def test_snapshot_colour_palette_stays_aligned_with_the_device_palette():
    # the page hand-copies the colr palette; the swatch's array index IS the
    # colr it posts, so a drift from maintenance.PRESET_COLORS would store one
    # colour while showing another. Pin the names + length to the source.
    import re
    from helixgen.device.maintenance import COLOR_LABELS, PRESET_COLORS
    html = PAGE.read_text()
    names_src = re.search(r"const SNAP_COLOR_NAMES = \[([^\]]*)\]", html)
    hexes_src = re.search(r"const SNAP_COLORS = \[([^\]]*)\]", html)
    assert names_src and hexes_src
    names = [s.strip().strip('"') for s in names_src.group(1).split(",") if s.strip()]
    hexes = [s for s in hexes_src.group(1).split(",") if s.strip()]
    expected = [COLOR_LABELS.get(t, t.title()) for t in PRESET_COLORS]
    assert names == expected, (names, expected)
    assert len(hexes) == len(PRESET_COLORS)


def test_page_registers_the_device_pane_and_endpoints():
    # 81v.5: the Device pane mounts via addPane and drives /device/*.
    html = PAGE.read_text()
    for marker in ('id="devicepane"', 'addPane({ id: "device"',
                   "/device/state", "/device/values", "/device/set"):
        assert marker in html, marker


def test_page_registers_the_controllers_pane_and_endpoint():
    # 81v.3: the Controllers pane mounts via addPane, reads /controllers/state,
    # and assigns / clears MIDI-CC controllers via /controllers/*.
    html = PAGE.read_text()
    for marker in ('id="ctlpane"', 'id="ctlbody"', 'id="ctlassign"',
                   'addPane({ id: "controllers"', "/controllers/state",
                   "/controllers/assign", "/controllers/clear",
                   "/controllers/assign-bypass", "/controllers/clear-bypass"):
        assert marker in html, marker


def test_page_registers_the_globaleq_pane_and_endpoints():
    # 81v.6: the Global EQ pane mounts via addPane, reads the connect-time
    # snapshot (GET /globaleq/state) and writes one control at a time
    # (POST /globaleq/set).
    html = PAGE.read_text()
    for marker in ('id="eqpane"', 'id="eqtabs"', 'id="eqbody"',
                   'addPane({ id: "globaleq"', "/globaleq/state", "/globaleq/set",
                   "/globaleq/reset", "/globaleq/apply"):
        assert marker in html, marker


def test_page_registers_the_command_center_pane_and_endpoint():
    # 81v.4: the Command Center pane mounts via addPane, reads /commands/state,
    # and authors MIDI commands on footswitches (write): the Add/Edit form reads
    # the source catalogue and writes via /commands/add + /commands/remove.
    html = PAGE.read_text()
    for marker in ('id="cmdpane"', 'id="cmdbody"', 'id="cmdassign"',
                   'addPane({ id: "commands"', "/commands/state",
                   "/commands/sources", '"/commands/add"', '"/commands/remove"'):
        assert marker in html, marker


def test_page_registers_the_tuner_pane_and_endpoint():
    # 81v.10: the Tuner pane mounts via addPane and polls /tuner/reading.
    html = PAGE.read_text()
    for marker in ('id="tunerpane"', 'id="tuner-note"', 'id="tuner-pointer"',
                   'addPane({ id: "tuner"', "/tuner/reading"):
        assert marker in html, marker


def test_page_registers_the_device_info_pane_and_endpoint():
    # 81v.11: the Device Info pane mounts via addPane and reads /device/info.
    html = PAGE.read_text()
    for marker in ('id="deviceinfopane"', 'id="dinfobody"',
                   'addPane({ id: "deviceinfo"', "/device/info"):
        assert marker in html, marker


def test_four_pane_rig_drops_the_centred_max_width_cap():
    # #rig is a <main>, so the base `main{max-width:1040px;margin:0 auto}` rule
    # caps + centres it. In the four-pane shell the pane grid must FILL the work
    # area, not sit in a centred 1040px column with dead space to the right, so
    # the four-pane rule has to override both. The jsdom scenarios can't catch
    # this (no layout engine), so pin it at the source: the override is scoped
    # to :not(.pane-other) so the peripheral tabs keep the centred column.
    html = PAGE.read_text()
    rule = next(ln for ln in html.splitlines()
                if "body.has-panes:not(.pane-other) #rig{" in ln)
    assert "max-width:none" in rule and "margin:0" in rule, rule
