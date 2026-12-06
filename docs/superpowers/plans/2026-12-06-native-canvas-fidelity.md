# Native-canvas fidelity for `device live` — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans (native, this session) to implement task-by-task. Steps use checkbox (`- [ ]`) syntax.

**Goal:** Make the `device live` signal-flow canvas read and behave like Line 6's Helix Stadium Edit — compact icon tiles, tight A/B split stacking, solid drag-reorder, native add/swap — in ONE PR, view/interaction only.

**Architecture:** One vanilla-JS file `src/helixgen/liveedit/page.html` (full-re-render `render()`). Reshape the tile (`tileEl` + `.tile` CSS), slim the split-lane geometry (`.lane`/`.par`/`--gap` + `render()` headers), re-wire + harden drag-reorder (`wireTileDrag`), and make the model pane contextual with an in-canvas empty "add" slot (`render()` + `mountModelPane`). Existing structural endpoints only.

**Tech Stack:** Vanilla JS/CSS/HTML, no deps, no build. Tests: Node fake-DOM scenarios (`tests/js/liveedit_page_scenarios.js`, run by `tests/test_liveedit_page.py`) + a throwaway Chromium stub (`scratchpad/dragstub.py`) for the real-browser drag path the fake DOM can't model.

**Spec:** Self-contained task brief from the orchestrating session (plugin-repo design doc `docs/superpowers/specs/2026-12-04-native-canvas-fidelity-design.md`, not in this repo). Findings: shared-notes `canvas-fidelity-findings.md`.

## Global Constraints

- VIEW/INTERACTION only. Reuse existing endpoints: `/add-block` (path+model_id, APPENDS), `/swap`, `/move-block` (path,src,dst), `/add-split`, `/move-into-split`, `/remove-block`. NO new engine/protocol/wire behavior.
- Written `.hsp` must round-trip unchanged (no preset-state change).
- Preserve: live-write-on-change, follow-the-device, undo/redo, snapshots bar, device-native Save, adjective knob-search (tile hl-* + arrow), library/IR browser, meters.
- Keep rotary KNOBS in the sidebar (the one intentional divergence from native sliders).
- One vanilla-JS file, no deps, full-re-render. Degrade gracefully below the 1340px four-pane breakpoint (keep drawer/tab fallback + docked `#focus`).
- No `innerHTML`/`outerHTML`/`insertAdjacentHTML`/`document.write`/`eval` (pinned by `test_page_never_builds_markup_from_server_strings`). No `.children.forEach` (use `Array.from`).
- Every write still sends `body.client = ME; body.rev = S.rev`.

## Review Focus

- **Two-DSP-path preset (`path 2` / `pt.extra`):** tight stacking must stay readable with the heavy "Path N · second row" header removed. → Task 2 scenario.
- **Parallel split preset (fork/merge):** compact tiles + slimmed lanes must still render fork/lanes/merge and keep drag-to-split + move-into-split working. → Task 2 scenario; existing S42/S43 must pass.
- **Real-browser drop gating:** `drop` fires only if `dragover` called `preventDefault()`; the fake DOM fires `drop` directly and can't catch this. → Task 3 scenario asserts dragover preventDefault; plus Chromium stub repro.
- **Narrow window (<1340px):** icon tiles + docked `#focus` + model-pane add/swap fallback must still work. → Task 1/4 visual check in the stub at 800px.
- **Dual-cab / mono-stereo block (`second_model`/`ms_form`):** compact tile + its sidebar actions (2nd cab, convert) intact (sidebar unchanged). → confirm existing mono_stereo scenarios pass.

---

### Task 1: Compact icon tiles

**Files:** Modify `src/helixgen/liveedit/page.html` (`.tile*` CSS ~380-417; `tileEl` ~1540). Test: `tests/js/liveedit_page_scenarios.js`.

**Interfaces:**
- Consumes: `iconSvg(category)`, `catLabel`, `STRUCT`, `NO_BYPASS`, `SEL`, `selectTile`, `applyHighlight`.
- Produces: tiles keep `.tile` + `data-b="path/block"`, class `c-<cat>`, `.off`/`.sel`/`.node`, child `.ic`, `.ti-dir` (adjective arrow), `.ti-byp` (non-NO_BYPASS), `.ti-meter`+`.ti-meter-fill` (input/output). NO `.ti-nm`/`.ti-cat` text. `title` + `aria-label` = block name. Fixed width.

- [ ] **Step 1: Failing scenario** `S51 compact icon tile` — after `State([amp])`, the amp tile has a `.ic`, NO `.ti-nm` child, and `title`/`aria-label` == the block name; input tile (`0/0`) still has `.ti-meter-fill`.
- [ ] **Step 2: Run** `node tests/js/liveedit_page_scenarios.js` → S51 FAILS.
- [ ] **Step 3: Implement** — rewrite `.tile` CSS to fixed width (column: icon centered, accent via `--acc`, `.ti-byp` corner pip, `.ti-dir` corner, `.ti-meter` compact for I/O); set `display:none` is wrong — instead stop appending `.ti-cat`/`.ti-nm` in `tileEl`; set `t.title` + `t.setAttribute("aria-label", …)`. Keep `.node` (split/join) icon-only too. Keep hl-* selectors.
- [ ] **Step 4: Run** full `node` scenarios → S51 + S19 (tile hl), S39 (off), S41 (meters) PASS.
- [ ] **Step 5: Chromium stub visual check** at 1920px and 800px — tiles compact, name in sidebar, hover shows title.
- [ ] **Step 6: Commit** `feat(liveedit): compact icon-only signal-flow tiles`.

### Task 2: Tight A/B split stacking + slim path chrome

**Files:** Modify `page.html` (`--gap`/`--wireh` ~15; `.path`/`.path-hd` ~226-229; `.lane`/`.lanes`/`.lane-tag` ~255-261; `render()` path headers ~2673-2698; `lane()` ~1651). Test: scenarios.

**Interfaces:** Consumes `segEl`, `conn`, `lane`, `column`. Produces: split still renders `.par`>tile(split)+`.fork`+`.lanes`(A/B)+`.merge`+tile(join); `pt.extra` rendered tightly WITHOUT a "second row" `.path-hd`; lane chrome slimmed (thin tag, reduced padding, smaller `--gap`).

- [ ] **Step 1: Failing scenario** `S52 tight stacking` — on a split preset, the `.lanes` + `.fork` + `.merge` still exist; and the rendered canvas contains NO text node "second row" even when `pt.extra` is populated.
- [ ] **Step 2: Run** → S52 FAILS (current renders "· second row").
- [ ] **Step 3: Implement** — drop the `pt.extra` `.path-hd` "second row" header (render `column(pt.extra)` tightly under the main column); slim `.lane` (remove heavy dashed box / big padding → thin lane rule), shrink `.lane-tag` to a small A/B pip, reduce `--gap`; reduce `.path` margin. Keep horizontal scroll (`#flowcanvas overflow-x:auto`).
- [ ] **Step 4: Run** full scenarios → S52 + S42/S43 (split/lane-B drag) PASS.
- [ ] **Step 5: Chromium stub visual check** with a split + a 2-DSP-path canned preset.
- [ ] **Step 6: Commit** `feat(liveedit): tight native A/B split stacking`.

### Task 3: Drag-reorder rebuilt + hardened for compact tiles

**Files:** Modify `page.html` (`wireTileDrag` ~1584; `tileEl` drag hooks). Test: scenarios.

**Interfaces:** Consumes `MOVE_SLOTS`, `structSend`. Produces: compact tiles keep `draggable`, dragstart/dragover/drop → `/move-block`; dragover calls `preventDefault()` for a valid same-path movable target.

- [ ] **Step 1: Failing/guard scenario** `S53 reorder drop is enabled` — dragstart on `0/1`, then dispatch `dragover` on `0/3` with a spy `preventDefault`; assert it WAS called (proves drop can fire in a real browser). Also assert drop still POSTs `/move-block {src,dst}`.
- [ ] **Step 2: Run** → confirm S53 passes against current code (guards the real-browser gap) OR fails if compact-tile rework broke wiring.
- [ ] **Step 3: Implement/verify** — ensure the compact tile DOM still gets `draggable` + listeners; no change needed if Task 1 preserved `data-b`. (Broadening reorder to split-paths is OUT of scope this PR — engine-unvalidated; file a bead.)
- [ ] **Step 4: Run** full scenarios → S53 + S40 PASS.
- [ ] **Step 5: Chromium stub real-drag** — drag amp→cab at 800px AND 1920px; stub logs `/move-block`.
- [ ] **Step 6: Commit** `fix(liveedit): keep drag-reorder solid on the compact canvas`.

### Task 4: Native add/swap interaction

**Files:** Modify `page.html` (`render()` path build ~2673-2698 — add trailing empty "add" slot; `mountModelPane` ~3489 — contextual heading/target; keep `openAddPicker` narrow fallback; keep sidebar swap via `.nm.swappable`). Test: scenarios.

**Interfaces:** Consumes `ensureModels`, `buildModelBrowser`, `structSend`, `SEL`, `BLOCKS`, `PANE_EDITABLE`. Produces: a trailing `.tile.addslot` per path (tap → set add-target(path) + render model pane in "Add to Path N" mode → `/add-block`); selecting a block → sidebar (unchanged) + model pane shows swap for that block.

- [ ] **Step 1: Failing scenario** `S54 empty-slot add` — after `State([amp])`, an `.addslot` tile exists on path 0; `onclick` then a model-pane pick POSTs `/add-block {path:0, model_id}`. `S54 block tap swaps` — selecting the amp then a same-category pick POSTs `/swap`.
- [ ] **Step 2: Run** → S54 FAILS (no `.addslot` yet).
- [ ] **Step 3: Implement** — render trailing `.addslot` tile (icon "+", not draggable) per path row-0 chain; onclick sets `ADD_PATH` + re-mounts model pane titled "Add a block to Path N" (all cats) → `/add-block` to that path; when a block is selected, model pane heading = "Swap <name>" and picks `/swap` for that block (keep the current add-fallback when nothing selected). Remove the static "+ Add block" header button in favor of the in-canvas add slot (keep `openAddPicker` for narrow modal).
- [ ] **Step 4: Run** full scenarios → S54 + S49/S50 PASS.
- [ ] **Step 5: Chromium stub check** — empty-slot add + block swap, at 1920px and 800px.
- [ ] **Step 6: Commit** `feat(liveedit): native empty-slot add + contextual swap`.

### Task 5: Full verification + release

**Files:** `pyproject.toml` + `src/helixgen/__init__.py` (version bump, re-fetch origin/main first). Test: full suite.

- [ ] **Step 1:** `PYTHONPATH=$PWD/src python -m pytest tests/test_liveedit_page.py tests/test_cli_parity.py tests/test_packaging.py -q` → PASS.
- [ ] **Step 2:** Full `node tests/js/liveedit_page_scenarios.js` → "all page scenarios pass", no FAIL.
- [ ] **Step 3:** Chromium stub full visual pass (simple, split, 2-path; wide + narrow).
- [ ] **Step 4:** Adversarial review subagent (prompt to BREAK). Fix confirmed findings or defer as beads.
- [ ] **Step 5:** HW smoke on Stadium XL (192.168.4.84): reorder, add, swap, split land on device. If unreachable, ship + note owed.
- [ ] **Step 6:** Re-fetch `origin/main`, bump version (both files) to next minor, commit, open PR, watch CI, merge when green, push `vX.Y.Z` tag (PyPI). Report version + PR to plugin session.
