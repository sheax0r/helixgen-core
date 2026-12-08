"""CLI entry points for `helixgen device` — network control of a Line 6
Helix Stadium over the LAN (OSC-over-ZeroMQ).

This module is a pure extraction of what was the `# --- device` section of
`helixgen.cli`; the `device` click group is imported back into `cli` there
(`cli.add_command(device)`) so `helixgen.cli:cli` stays the single entry
point and every `@device.*` registration is unchanged. Device-layer
third-party imports stay lazy inside each command (the optional `device`
extra), exactly as before.
"""
from __future__ import annotations

import contextlib
import datetime
import functools
import inspect
import json
import os
import re
import sys
import time
from pathlib import Path

import click

from helixgen.hsp import read_hsp


# --- lazy device-layer accessors (backlog #54 / S7) -----------------------
#
# The networked-device layer is imported lazily *inside* each command body so
# the optional `device` extra's (pyzmq + msgpack) ImportError stays at
# device-verb call time — it must never surface at `helixgen`/`device --help`
# or CLI import. Importing `helixgen.device` itself is dependency-free (the
# third-party imports are lazy inside the client), so these accessors keep the
# ImportError surface exactly where it is while folding the ~65 formerly
# copy-pasted `from helixgen.device import ...` statements into two places.


def _client():
    """Lazy import of the device client pair `(HelixClient, HelixError)`."""
    from helixgen.device import HelixClient, HelixError

    return HelixClient, HelixError


@contextlib.contextmanager
def _connect(ip, port):
    """Open a `HelixClient`, translating device/IO errors to `ClickException`.

    The standard entry for a device verb::

        with _connect(ip, port) as h:
            ...

    A `HelixError` or `OSError` raised while connecting *or* inside the block
    becomes a clean `click.ClickException` (same message the per-verb
    `except HelixError / except OSError` arms produced). A verb that must also
    translate `ValueError` keeps its own `try: ... except ValueError` wrapping
    this; errors of other types propagate unchanged.
    """
    HelixClient, HelixError = _client()

    # Resolve connect-retry knobs from preferences (env > file > default). A
    # broken prefs file must not kill every device verb — fall back to the
    # client's own defaults, which match the preference defaults.
    retry_kwargs = {}
    try:
        from helixgen.preferences import load_preferences

        cr = load_preferences().connect_retry
        retry_kwargs = dict(
            connect_retry_attempts=cr.attempts,
            connect_retry_base_delay=cr.base_delay,
            connect_retry_max_delay=cr.max_delay,
        )
    except Exception:
        retry_kwargs = {}

    try:
        with HelixClient(ip, port, **retry_kwargs) as h:
            yield h
    except (HelixError, OSError) as e:
        raise click.ClickException(str(e)) from e


def _serial_of(h, ip: str) -> str:
    """The connected device's serial (`/ProductInfoGet`), for keying its
    `devices/<serial>.json` observation file; falls back to `f"ip-{ip}"` when
    the query fails or reports no serial (preferring the client's RESOLVED
    address over the possibly-None --ip param, #74). Best-effort — never
    raises."""
    try:
        serial = (h.product_info() or {}).get("serial")
        if serial:
            return str(serial)
    except Exception:  # noqa: BLE001 — advisory identity, never fatal
        pass
    return f"ip-{getattr(h, 'ip', None) or ip}"


def _echo_library_rows(rows) -> None:
    """Emit the human-readable library listing (slot, name, on/off, setlists)."""
    for row in rows:
        sls = ", ".join(row["setlists"])
        click.echo(f"{(row['slot'] or '-'):<4} {row['name']:<28} "
                   f"{'on' if row['on_device'] else 'off':<3}  [{sls}]")


def _hss_print_listing(hss_file, bundle, filled, hss_mod) -> None:
    """`--list` output for `device setlist import-hss`: per-slot filled/empty
    state, payload format, and preset name (fully offline)."""
    click.echo(f"{hss_file.name}: setlist {bundle.name!r} "
               f"({len(filled)}/{len(bundle.slots)} slots filled)")
    for s in bundle.slots:
        state = "filled" if s.filled else "empty"
        fmt = f"[{s.payload_format}]" if s.filled else ""
        label = hss_mod.hss_slot_label(s) if s.filled else ""
        click.echo(f"  {s.pos:>3}  {state:6}  {fmt:9} {label}")


def _hss_print_dry_run(hss_file, target_setlist, filled, hss_mod) -> None:
    """`--dry-run` output for `device setlist import-hss`: the filled slots that
    would be imported, flagging any slot the import would fail (unrecognized
    payload, or a strict-transcode failure such as an unresolvable block)."""
    click.echo(f"DRY RUN: would import {len(filled)} preset(s) into "
               f"setlist {target_setlist!r}:")
    for s in filled:
        # the real import's own preflight (strict transcode included), so the
        # preview never calls a slot importable that the import will fail
        _blob, err = hss_mod.prepare_slot(s)
        note = (f"  [{s.payload_format}]" if err is None
                else "  (would SKIP: payload isn't a .hsp or content blob)"
                if not hss_mod.looks_like_content_blob(s.blob)
                else f"  (would FAIL: {err.split(': ', 1)[-1]})")
        click.echo(f"  slot {s.pos}: {hss_mod.hss_slot_label(s)}{note}")


def _library_hsp_for(name: str):
    """The library `.hsp` whose ``meta.name`` is ``name``, or None.

    The library directory IS the index (2026-09-09 design) — there is no
    registry to consult and nothing to keep in agreement with the files.
    """
    from helixgen.home import tones_dir
    from helixgen.hsp import read_hsp
    d = tones_dir()
    if not d.is_dir():
        return None
    want = (name or "").strip().casefold()
    hits = []
    for path in sorted(d.glob("*.hsp")):
        try:
            body = read_hsp(path)
        except Exception:  # noqa: BLE001 - a bad file must not break lookup
            continue
        if str((body.get("meta") or {}).get("name", "")).strip().casefold() == want:
            hits.append(path)
    if len(hits) > 1:
        # Everywhere else in this design an ambiguous name is a hard error;
        # first-wins here would write normalize's trims into an arbitrary one
        # of two library files claiming the same tone.
        raise click.ClickException(
            f"{len(hits)} library tones are named {name!r}: "
            + ", ".join(str(h) for h in hits)
            + " — rename one so the name identifies exactly one .hsp")
    return hits[0] if hits else None


# --- device: network control of a Line 6 Helix Stadium --------------------

#: Shared --ip help: honest about the resolution order (#68g, #74).
_IP_HELP = ("Helix device IP. Resolution: --ip wins, else $HELIXGEN_HELIX_IP, "
            "else the device record persisted by `helixgen device discover`. "
            "There is NO built-in default — with none of the three set, the "
            "verb fails fast (no network stall) telling you to run "
            "`helixgen device discover`. An empty or whitespace-only --ip is "
            "rejected (pass a real address, or omit the flag to fall back).")

#: Shared --setlist help for the preset verbs (#68b): the closed
#: user/factory/throwaway token set is gone — real device setlist names work.
_SETLIST_HELP = ("'user' (the preset POOL, where every user preset lives), "
                 "'factory', or a device setlist NAME (e.g. 'Throwaway' — "
                 "matched case-insensitively; setlists hold REFERENCES to "
                 "pool presets).")


def _snapshot_root() -> Path:
    """Where device photographs live: $HELIXGEN_BACKUP, else <home>/backup."""
    import os
    from helixgen.home import helixgen_home
    env = os.environ.get("HELIXGEN_BACKUP")
    return Path(env).expanduser() if env else helixgen_home() / "backup"


def _settings_snapshots_root() -> Path:
    """Where settings snapshots live: $HELIXGEN_SETTINGS_SNAPSHOTS, else
    <home>/settings-snapshots."""
    from helixgen.home import helixgen_home
    env = os.environ.get("HELIXGEN_SETTINGS_SNAPSHOTS")
    return (Path(env).expanduser() if env
            else helixgen_home() / "settings-snapshots")


def _snapshot_at_ref(root: Path, git_ref: str):
    """Materialise the snapshot tree as of ``git_ref`` into a temp dir.

    Returns ``(path, tempdir)``; the caller removes the tempdir. Restoring
    "the way it was last Tuesday" is the whole reason the photograph is
    git-tracked, so this reads the tree out of git rather than asking the
    user to check anything out (which would disturb their working tree).
    """
    import subprocess, tempfile
    root = Path(root)
    try:
        top = subprocess.run(["git", "-C", str(root), "rev-parse",
                              "--show-toplevel"],
                             check=True, capture_output=True, text=True
                             ).stdout.strip()
        rel = root.resolve().relative_to(Path(top).resolve())
    except (OSError, subprocess.CalledProcessError, ValueError) as e:
        raise click.ClickException(
            f"--from {git_ref} needs {root} to be inside a git repo: {e}") from e
    tmp = tempfile.mkdtemp(prefix="helixgen-snap-")
    spec = f"{git_ref}:{rel.as_posix()}" if str(rel) != "." else git_ref
    try:
        archive = subprocess.run(["git", "-C", top, "archive", spec],
                                 check=True, capture_output=True).stdout
    except (OSError, subprocess.CalledProcessError) as e:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)
        raise click.ClickException(
            f"cannot read the snapshot at {git_ref}: {e}") from e
    import io, tarfile
    with tarfile.open(fileobj=io.BytesIO(archive)) as tf:
        tf.extractall(tmp)
    return Path(tmp), tmp


def _resolve_ip_or_fail(explicit=None):
    """The #74 resolution chain (--ip > $HELIXGEN_HELIX_IP > persisted
    device record), converted to a crisp CLI failure — immediate, no
    network, naming `helixgen device discover` — when nothing resolves.
    ClickException (exit 1), matching what the client-resolving verbs
    surface, so agents see ONE exit code for the unconfigured state."""
    from helixgen.device import discovery

    try:
        return discovery.resolve_ip(explicit)
    except discovery.IPResolutionError as e:
        raise click.ClickException(str(e)) from e


def _telemetry_preflight(ip: str, port: int) -> None:
    """Fail fast when no device is reachable, BEFORE a telemetry subscribe
    (#64c). A ZMQ SUB socket connects lazily, so to `tuner`/`meters`/
    `measure` an unreachable or powered-off device is indistinguishable
    from silence — the verb would sit out its whole --seconds window and
    then report "no meter data". One cheap TCP connect to the RPC control
    port (--port) distinguishes the two up front with an instructive
    error instead."""
    from helixgen.device import discovery

    why = discovery.connect_error(ip, port)
    if why:
        raise click.ClickException(
            f"no Helix Stadium reachable at {ip}:{port} — {why}")


def _ip_callback(ctx, param, value):
    """click callback for --ip: apply the resolution chain at parse time,
    LENIENTLY — an unresolvable IP becomes None so offline-capable modes
    (--list/--dry-run/local verbs) still parse and run. Anything that
    actually needs the device resolves-or-fails at use time (HelixClient /
    HelixSubscriber constructors, the _locked wrapper, the sftp verbs) —
    immediately and instructively, never as a connect stall.

    An *empty* or whitespace-only --ip (typically an unset shell variable
    expanded to nothing) is a mistake, not a request to fall back to the
    record — reject it loudly at parse time rather than resolving silently
    on to the next step (#77)."""
    from helixgen.device import discovery

    if value is not None and not value.strip():
        raise click.BadParameter(
            "--ip may not be empty or whitespace — omit it entirely to use "
            "$HELIXGEN_HELIX_IP or the `helixgen device discover` record, or "
            "pass a real address.")
    try:
        return discovery.resolve_ip(value)
    except discovery.IPResolutionError:
        return None


def _ip_option(f):
    """The shared --ip option (resolution chain #74) on its own, for verbs
    that don't take --port."""
    return click.option(
        "--ip",
        envvar="HELIXGEN_HELIX_IP",
        default=None,
        show_default="from `helixgen device discover` record",
        callback=_ip_callback,
        help=_IP_HELP,
    )(f)


def _port_callback(ctx, param, value):
    """click callback for --port: an explicit value wins; otherwise reuse the
    nonstandard RPC port persisted by `device discover` for the resolved
    device, falling back to the standard 2002 (#77). Resolved leniently — a
    None ip (offline modes) still yields the default."""
    from helixgen.device import discovery

    return discovery.resolve_port(ctx.params.get("ip"), explicit=value)


def _device_option(f):
    """Add shared --ip / --port options for the networked device commands."""
    f = click.option(
        "--port",
        default=None,
        show_default="from `helixgen device discover` record, else 2002",
        type=int,
        callback=_port_callback,
        help="Helix device control port. Defaults to the port persisted by "
             "`helixgen device discover` (2002 unless the device advertised "
             "a nonstandard one).",
    )(f)
    f = _ip_option(f)
    return f


# --- machine-local advisory device locks (workspace #71, 0.22.0) ----------

_NO_LOCK_HELP = ("Skip the machine-local advisory device lock for this verb "
                 "(DANGEROUS: concurrent helixgen processes may collide on "
                 "the device; see `helixgen device lock --help`). Also skips "
                 "the $HELIXGEN_LOCK_TOKEN session check, so a token whose "
                 "session was already reclaimed no longer stops the write.")


def _check_session_or_fail(ip: str, scopes, *, strict: bool = False) -> None:
    """`locks.check_session` as a CLI error (#97). No token → no-op."""
    from helixgen import locks

    try:
        locks.check_session(ip, scopes, strict=strict)
    except locks.LockLost as e:
        raise click.ClickException(str(e)) from e


@contextlib.contextmanager
def _reading_session(ip, scopes):
    """The guard every call that READS the device runs under (#97): refuse a
    dangling token, then heartbeat the session's leases for the call's
    duration (a read can be the LONG verb — `watch`, `measure --seconds N`,
    an `ir-prune` dry run over the whole pool). The check is always
    ``strict``: a read has no transient-acquire fallback, so a scope held by
    someone else right now is a refusal, not something to contend for. An
    unresolved ip is left to the
    verb body's own fail-fast; no token → no check and no lock, so unlocked
    reads stay exactly as free as they were."""
    if not (scopes and ip):
        yield
        return
    _check_session_or_fail(ip, scopes, strict=True)
    from helixgen import locks

    with locks.keep_alive(ip):
        yield


def _locked(*scopes: str, verb: str, when=None, note: str | None = None):
    """Auto-acquire the verb's advisory device-lock scope(s) for its duration.

    Innermost decorator (right above ``def``): wraps the raw callback, adds
    the per-verb ``--no-lock`` escape hatch, and — unless skipped — holds
    one lease per scope around the verb body (released on exit, even on
    failure). ``when(kwargs)`` may narrow the scopes dynamically (e.g.
    dry-run modes → no lock). A scope already covered by a session lease we
    own ($HELIXGEN_LOCK_TOKEN, or a `device lock` taken from this shell)
    is passed through and its TTL renewed. On contention, waits up to
    $HELIXGEN_LOCK_TIMEOUT (default 30 s; 0 = fail fast), then errors
    naming the holder.

    ``note`` is appended to the verb's ``--help`` for a verb whose ``when``
    can narrow to NO lease while still reading the device (`ir-prune`'s dry
    run): that mode is guarded exactly like an ``@_reads`` verb, and this
    changes when the verb exits nonzero, so it belongs in the per-verb help
    (the agent-facing contract). It must be verb-specific — the generic
    :data:`_READS_SESSION_NOTE` opens "takes no device lease", which is a
    LIE for the mode that does take one.
    """
    def deco(f):
        @functools.wraps(f)
        def wrapper(*args, **kwargs):
            no_lock = kwargs.pop("no_lock", False)
            eff = tuple(when(kwargs)) if when is not None else scopes
            if no_lock:
                return f(*args, **kwargs)
            from helixgen import locks

            if not eff:
                # narrowed to no lease (a dry-run mode) — but a dry run that
                # still READS the device is exactly a read-only verb, so it
                # runs under the same guard (#97). The verb's DECLARED scopes
                # say what it touches; a verb declaring none (`import-hss
                # --list`) is offline and guarded by nothing, as before.
                with _reading_session(kwargs.get("ip"), scopes):
                    return f(*args, **kwargs)

            # _ip_callback resolves leniently (None when unconfigured); a
            # verb about to take a device lock is going to write to the
            # device, so here the chain is enforced — fail fast with the
            # `device discover` pointer. The resolved value is written back
            # so the verb body sees the same address the lock is keyed by.
            ip = kwargs.get("ip") or _resolve_ip_or_fail()
            if "ip" in kwargs:
                kwargs["ip"] = ip
            # #97: a presented-but-dangling token means the session this
            # call belongs to is gone — refuse rather than quietly taking
            # a fresh transient lease and mutating on.
            _check_session_or_fail(ip, eff)
            try:
                lease = locks.acquire(ip, eff, label=f"helixgen device {verb}")
            except locks.LockHeld as e:
                raise click.ClickException(
                    f"{e} — someone else is driving this device. STOP and "
                    f"re-establish state rather than retrying blind: if you "
                    f"are in a held session, re-read whatever you were about "
                    f"to act on once the device is yours again. Wait longer "
                    f"with HELIXGEN_LOCK_TIMEOUT, or (dangerous) pass "
                    f"--no-lock") from e
            # keep_alive: entry-time renewal alone loses the lease mid-verb
            # for anything that outruns its TTL (`normalize`, a long `--seconds`
            # window) — see locks.keep_alive (#97).
            with lease, locks.keep_alive(ip):
                return f(*args, **kwargs)

        if note:
            wrapper.__doc__ = (inspect.cleandoc(f.__doc__ or "")
                               + "\n\n" + note)
        return click.option("--no-lock", "no_lock", is_flag=True,
                            default=False, help=_NO_LOCK_HELP)(wrapper)
    return deco


#: Appended to every ``@_reads`` verb's help (#97). These verbs take no
#: lease, but they DO now refuse when $HELIXGEN_LOCK_TOKEN opens nothing.
_READS_SESSION_NOTE = (
    "LOCKS: read-only — takes no device lease. But if $HELIXGEN_LOCK_TOKEN "
    "is set and no longer opens a live lease over what this verb reads, the "
    "verb FAILS instead of printing numbers for a device someone else may "
    "be driving (#97); re-take a lease (`helixgen device lock --scope all "
    "--pid $PPID`) or `unset HELIXGEN_LOCK_TOKEN` to read unlocked."
)

#: Counterpart for a verb that is OFFLINE unless a flag is passed: the
#: session check only applies in the flag's mode, so promising an
#: unconditional failure would be as wrong as promising none.
_READS_WHEN_NOTE = (
    "LOCKS: offline without {flag} — takes no device lease and ignores "
    "$HELIXGEN_LOCK_TOKEN. With {flag} it reads the device, and then a "
    "$HELIXGEN_LOCK_TOKEN that no longer opens a live lease over the "
    "'{scope}' scope FAILS the verb instead of reporting on a device someone "
    "else may be driving (#97); re-take a lease (`helixgen device lock "
    "--scope all --pid $PPID`) or `unset HELIXGEN_LOCK_TOKEN` to read unlocked."
)

#: `ir-prune` is the one verb whose lock posture DIFFERS by mode: its dry run
#: is a guarded read, `--yes` takes the 'irs' scope for the delete pass.
_IR_PRUNE_LOCK_NOTE = (
    "LOCKS: the dry run is read-only and takes no device lease; --yes takes "
    "the 'irs' scope for the whole delete pass, so it waits on (and blocks) "
    "another 'irs' holder like any mutating verb. Either way, if "
    "$HELIXGEN_LOCK_TOKEN is set and no longer opens a live lease over 'irs', "
    "the verb FAILS instead of acting for a device someone else may be "
    "driving (#97); re-take a lease (`helixgen device lock --scope all "
    "--pid $PPID`) or `unset HELIXGEN_LOCK_TOKEN` to run unlocked."
)


def _reads(*scopes: str, when=None, note: str | None = None):
    """Read-only counterpart of :func:`_locked` (#97): takes NO lease, adds
    no flag — but if $HELIXGEN_LOCK_TOKEN is set it must still open a live
    lease covering the scope(s) this verb READS. A token is an explicit
    "I am in a held session"; once that session has been reclaimed, a read
    is no more trustworthy than a write (the 2026-07-27 workflow was denied
    `device snapshot 0` and then handed a well-formed `device measure` of
    whatever snapshot happened to be active). No token → no check and no
    lock: unlocked reads stay free. ``when(kwargs)`` narrows the scopes
    dynamically (e.g. offline-unless---verify verbs). See
    :func:`_reading_session` for the guard itself.

    Innermost decorator, right above ``def``, like :func:`_locked`.

    The wrapped verb's ``--help`` gains :data:`_READS_SESSION_NOTE`: this
    changes when a read-only verb EXITS NONZERO, and per-verb help is the
    agent-facing contract, so it cannot live only in ``docs/CLI.md``. A verb
    whose ``when`` narrows to NO scope in its default mode passes its own
    ``note`` (:data:`_READS_WHEN_NOTE`) — there the check applies only in the
    flag's mode, and the generic note would promise a failure that cannot
    happen.
    """
    def deco(f):
        @functools.wraps(f)
        def wrapper(*args, **kwargs):
            eff = tuple(when(kwargs)) if when is not None else scopes
            with _reading_session(kwargs.get("ip"), eff):
                return f(*args, **kwargs)

        wrapper.__doc__ = (inspect.cleandoc(f.__doc__ or "")
                           + "\n\n" + (note or _READS_SESSION_NOTE))
        return wrapper
    return deco


def _resolve_setlist_dest(h, name: str):
    """Resolve a --setlist value against a live client (#68b).

    Returns ``(kind, container_cid, label)`` where ``kind`` is ``"pool"``
    (``user`` — the preset pool ``-2``), ``"factory"`` (``-1``), or
    ``"setlist"`` (a real device setlist, matched by display name
    case-insensitively; ``container_cid`` is its positive cid). The old
    closed ``user|factory|throwaway`` choice is gone: ``throwaway`` now
    resolves the device setlist actually named "Throwaway" (the old mapping
    to the setlists ROOT ``-5`` never worked: listings were empty and every
    write was rejected). Raises ``ClickException`` naming the device's real
    setlists when nothing matches.
    """
    from helixgen.device import Container, HelixError

    key = (name or "user").strip().lower()
    if key == "user":
        return "pool", int(Container.POOL), "user"
    if key == "factory":
        return "factory", int(Container.FACTORY), "factory"
    try:
        cid = h.resolve_setlist_cid(name)
    except HelixError as e:
        raise click.ClickException(str(e)) from e
    if cid is None:
        try:
            have = ", ".join(
                repr(m.get("name")) for m in h.list_setlists()) or "(none)"
        except HelixError:
            have = "(could not list)"
        raise click.ClickException(
            f"no device setlist named {name!r}; device setlists: {have}. "
            "Also valid: 'user' (the preset pool) and 'factory'.")
    # Return the setlist's CANONICAL display name, not the user's typed case
    # (the match is case-insensitive but the device's setlist names
    # are case-sensitive — a typed-case label would mint a duplicate).
    label = name
    try:
        label = next((str(m.get("name")) for m in h.list_setlists()
                      if m.get("cid_") == cid), name)
    except HelixError:
        pass
    return "setlist", int(cid), label


def _setlist_refs(h, setlist_cid: int, *, strict: bool = False):
    """A device setlist's preset REFERENCES (cctp 1003), posi-sorted, each
    with a display name (falling back to the referenced pool preset's)."""
    from helixgen.device import Cctp

    refs = [m for m in h.list_container(setlist_cid, strict=strict)
            if m.get("cctp") == Cctp.REFERENCE]
    refs.sort(key=lambda m: m.get("posi", 1 << 30))
    out = []
    for m in refs:
        m = dict(m)
        if not m.get("name") and m.get("rcid") is not None:
            ref = h.get_ref(m["rcid"]) or {}
            m["name"] = ref.get("name", "")
        out.append(m)
    return out


def _install_via_dest(h, kind: str, dest_cid: int, label: str, pos: int,
                      writer, *, force: bool = False):
    """Route a new-preset write to a --setlist destination (#68b).

    ``writer(container, cpos)`` performs the actual slot write (push /
    save / transcode-install) and returns the new pool cid. For
    kind=="pool" it writes straight at ``pos``. For kind=="setlist" the
    preset content always lives in the POOL: the setlist position ``pos``
    is checked empty (strict — always, even under ``force``; backlog #69),
    the content is written at the lowest empty pool posi, and a REFERENCE
    is added to the setlist at ``pos``. The factory container is read-only.

    ``force`` (the ``slots restore --force`` escape hatch) only ever
    applies to a POOL destination's slot check (inside ``writer``); an
    occupied NAMED-SETLIST position is refused even with ``force``:
    ``reference_into_setlist`` never removes an incumbent, so proceeding
    would stack a second reference at one position — device behavior that
    is uncataloged (backlog #69; a 2026-07-17 hardware-characterization
    attempt was blocked by a persistent backlog-#38 /CreateContent
    status-1 episode). Fail-safe: refuse, and point at removing the
    incumbent reference first. The occupancy listing is strict (#40) —
    with or without ``force``, a listing timeout aborts rather than
    reading the position as empty.

    Returns ``(new_cid, pool_posi, ref_cid_or_None)``.
    """
    from helixgen.device import Container

    if kind == "factory":
        raise click.ClickException("the factory container is read-only")
    if kind == "pool":
        return writer(dest_cid, pos), pos, None
    occupant = h.find_by_pos(dest_cid, pos, strict=True)
    if occupant is not None:
        if force:
            raise click.ClickException(
                f"setlist {label!r} position {pos} already holds a reference "
                f"(cid {occupant.get('cid_')}); --force cannot replace it: "
                "the device's behavior with two references stacked at one "
                "position is uncataloged (backlog #69). Remove the incumbent "
                f"first (`helixgen device delete {occupant.get('cid_')} "
                f"--setlist {label!r}`), then re-run.")
        raise click.ClickException(
            f"setlist {label!r} position {pos} is not empty")
    pool_pos = h._lowest_empty_posi(Container.POOL)
    new_cid = writer(int(Container.POOL), pool_pos)
    if new_cid is None:
        # the pool write failed — never send a nil-cid reference to the device
        return None, pool_pos, None
    ref_cid = h.reference_into_setlist(dest_cid, new_cid, pos)
    if ref_cid is None:
        click.echo(
            f"warning: installed cid {new_cid} into the pool (posi "
            f"{pool_pos}) but could not add the reference into setlist "
            f"{label!r} at {pos}; add it with `device create --from "
            f"{new_cid} --setlist {label!r} --pos {pos}`", err=True)
    return new_cid, pool_pos, ref_cid


def _auto_upload_irs(ip: str, hashes, client=None) -> None:
    """Upload each missing IR hash by resolving it to a local wav via the
    helixgen IR mapping, then SFTP-pushing it (device auto-registers).

    Thin echo-formatting wrapper around the shared core in
    ``helixgen.device.ir_upload`` (backlog #6 — the same core also backs
    ``device copy``). Unlike ``device copy``, which tolerates a per-IR upload
    failure and keeps going (a sync run shouldn't be all-or-nothing on IR
    trouble), ``device install --auto-irs`` **aborts the whole install** on a
    hard upload error (``push_ir`` itself failing, e.g. a dropped
    connection) — a preset whose referenced IR couldn't be pushed is never
    installed. It does so via a clean ``ClickException``, and only after
    echoing every hash's outcome (not just the first failure) so the user
    sees the full picture before the command exits non-zero. An upload
    that would exceed the firmware 1.4 IR cap (``ir_cap``, checked when
    ``client`` is given) aborts the same way."""
    from helixgen.device import ir_upload

    upload_errors = []
    for entry in ir_upload.upload_missing_irs(ip, list(hashes),
                                              client=client):
        outcome = entry.get("outcome")
        if outcome == "no_mapping":
            # Applies identically to every hash (mapping.json itself failed
            # to load) — abort the whole command, matching the original
            # upfront-check behavior.
            raise click.ClickException(entry["note"])
        if outcome in ("already", "imported"):
            click.echo(entry["note"])
        else:
            click.echo(f"warning: {entry['note']}", err=True)
            if outcome in ("upload_error", "ir_cap"):
                upload_errors.append(entry["note"])
    if upload_errors:
        raise click.ClickException(
            "IR upload failed: " + "; ".join(upload_errors))


def _install_hsp_open(h, body: dict, container: int, pos: int, name: str, *,
                      setlist_label: str, auto_irs: bool = False,
                      force: bool = False, known_empty: bool = False,
                      ip: str | None = None) -> int:
    """Install a parsed .hsp ``body`` onto an already-open client at
    ``(container, pos)`` and return the new cid. Shared by ``device install``
    and ``device slots restore``. Raises ClickException on any failure.

    Template-free: the ``.hsp`` is transcoded straight into a device
    ``_sbepgsm`` blob (:func:`transcode.hsp_to_sbepgsm`) and written into an
    empty slot — no device template is loaded, so the active tone is untouched.

    ``force`` skips the slot-emptiness check so the push proceeds at a
    possibly-OCCUPIED posi (``device slots restore --force`` — #25; the
    device INSERTS there, shifting the occupant down one — it is never
    deleted or overwritten, matching the ``.sbe`` path); without it an
    occupied slot is refused. The check is strict (backlog #40): a listing
    timeout raises instead of reading as "empty", so it never proceeds to
    write into a slot it couldn't actually confirm was free.

    ``known_empty`` also skips the check, but for the opposite reason: the
    CALLER already established the posi is empty (the setlist path, where
    ``_install_via_dest`` just computed a strictly lowest-empty pool posi).
    The two must not be conflated — ``force`` means "route the create through
    the #94 attribution gate (pre-create cid snapshot), refusing to touch an
    entry that predates the call", while ``known_empty`` means "anything here
    is ours, so clean it up by (name, pos)" (#38). Using ``force`` for the
    setlist case orphaned an empty pool stub on every failed write and blamed
    a ``--force`` the user never passed.
    """
    from helixgen.device import bridge, transcode

    prechecked_empty = known_empty or not force
    if not (force or known_empty) and h.find_by_pos(
            container, pos, strict=True) is not None:
        raise click.ClickException(f"{setlist_label} slot {pos} is not empty")
    missing = sorted(bridge.check_irs(h, body)["missing"])
    if missing and auto_irs:
        _auto_upload_irs(ip, missing, client=h)
    else:
        for m in missing:
            click.echo(
                f"warning: IR {m} is referenced but not on the device; "
                f"re-run with --auto-irs, or import it (helixgen register-irs / "
                f"the editor), or the cab will be silent", err=True)
    try:
        blob = transcode.hsp_to_sbepgsm(body, strict=True)
    except bridge.UnresolvedModel as e:
        raise click.ClickException(str(e)) from e
    with h.mutating():
        cid = h._raw.push_to_slot(container, pos, name, blob,
                                  prechecked_empty=prechecked_empty)
    if cid is None:
        raise click.ClickException("failed to install preset")
    return cid


@click.group(name="device")
def device() -> None:
    """Drive a networked Line 6 Helix Stadium over the LAN (Stadium-only).

    Requires the `device` extra (`pip install 'helixgen[device]'`) for the
    pyzmq/msgpack transport. Run `helixgen device discover` ONCE to find the
    Stadium on your LAN and persist its address; after that every verb
    resolves the IP automatically (--ip > $HELIXGEN_HELIX_IP > the persisted
    device record — no built-in default; with none set, verbs fail fast).

    THE MODEL IS FILE COPY, NOT SYNC. `device copy <tone.hsp> --to <setlist>`
    puts one authored preset on the device, upserting by the file's meta.name:
    if that name is already there its content is updated IN PLACE, otherwise
    it is pooled and referenced. `device rm` takes one out, `device move`
    repositions one. Each call touches exactly the preset you name — nothing
    reconciles a whole library in the background.

    THE DEVICE IS THE TRUTH about what is loaded and in what order. There is
    no local intent file: read membership and order with `device setlist list`
    / `device list`. The retired ~/.helixgen/setlists/manifest.json and
    `device copy` are GONE — if you have a legacy manifest, the migration is
    `device backup`, commit, delete the file. The tone LIBRARY
    ($HELIXGEN_HOME/library/tones/*.hsp) is just a directory; a tone is in it
    exactly when its .hsp is there.

    IDENTITY IS THE DISPLAY NAME, and device names are not unique — an
    ambiguous name is an ERROR naming the competing cids, never a guess.
    Pass --cid to disambiguate.

    BACKUP / RESTORE: `device backup` photographs the device into
    $HELIXGEN_HOME/backup/<serial>/ (pool/*.sbe = the device's own bytes,
    setlists/*.json = each reference's position, plus IRs) — git-trackable, and `--dry-run` is the
    diff against the live device. `device restore` replays one; `--prune`
    (which DELETES presets absent from the snapshot) is the one destructive
    path here. `device decode` renders a .sbe as JSON for git diffs.

    READ vs WRITE: verbs that only read/list device state are safe (info,
    active, read, list, setlists, setlist list, list-irs, blocks, params,
    settings list/get, tuner, meters, measure, watch, backup, pull, pull-ir,
    plus the offline verbs decode, globaleq list and --list/--dry-run modes).
    Everything else MUTATES the device — and the live-ops verbs (snapshot, bypass, model, set-param, and every
    control on the `device live` page) change the ACTIVE tone immediately. Prefer an
    empty/expendable slot when testing writes.

    The Stadium's network stack is flaky: if a verb drops or stalls, re-run it
    — `copy` and the live-ops verbs are idempotent + auto-reconnecting, and
    the slot-writing verbs fail safe on an occupied slot instead;
    `setlist import-hss` is the one NOT-idempotent retry (see its --help). If
    it keeps dropping, reboot the Helix.

    Presets live once in the pool (cid container -2) and setlists hold
    references to them, so one tone can be in many setlists at once and
    removing it from one leaves the others untouched.

    FIRMWARE 1.4: the app stopped bundling the `hedit` SFTP key, so IR
    transfer (pull-ir, list-irs, backup IRs) needs a one-time local capture —
    run `device link-key` once (macOS). The key is stored at
    ~/.helixgen/id_hedit and stays on your machine.

    SEE ALSO: docs/CLI.md "Device commands" for the full per-verb reference.

    LOCKING: every device-MUTATING verb auto-acquires a machine-local
    advisory lock scope (editbuffer / library / irs / globals) for its
    duration so concurrent helixgen processes on this machine don't collide;
    hold scopes across calls with `device lock`, inspect with `device lock
    --status`, and see docs/CLI.md "Device locks" for the verb -> scope table.
    """


_LOCK_SCOPE_HELP = (
    "editbuffer = live-ops on the ACTIVE tone; library = pool/setlist/"
    "preset-content writes; irs = device IR writes; globals = Global "
    "Settings/EQ writes; all = exclusive over the whole device.")


@device.command(name="lock")
@click.option("--scope", "scopes", multiple=True,
              type=click.Choice(["editbuffer", "library", "irs", "globals",
                                 "all"]),
              default=("all",), show_default=True,
              help="Scope(s) to hold (repeatable). " + _LOCK_SCOPE_HELP)
@click.option("--label", default=None,
              help="Who/what holds the lock (shown to blocked processes; "
                   "required unless --status).")
@click.option("--ttl", type=float, default=None,
              show_default="900 (300 with --detach)",
              help="Lease time-to-live in seconds; every verb you run with "
                   "the token exported renews it, READ-ONLY ones included, "
                   "so only an idle stretch can outlast it. An expired "
                   "lease is reclaimed by the "
                   "next contender. 0 = no TTL expiry (reclaim then relies "
                   "on pid-liveness or `device unlock`); refused with "
                   "--detach, which has no pid to fall back on, and it is "
                   "the only spelling of 'no expiry' — a NEGATIVE ttl is "
                   "refused. A positive "
                   "TTL under 10s is refused: renewal skips a lease within "
                   "2s of expiry, so it could lapse mid-workflow.")
@click.option("--pid", "owner_pid", type=int, default=None,
              help="Bind the lease to the process PID instead of the invoking "
                   "shell — the AGENT mechanism: `--pid $PPID` from a tool "
                   "call names the long-lived agent process, which spans the "
                   "whole workflow and dies with it. Liveness is then "
                   "decidable, so no 120s dead-pid grace applies; the TTL "
                   "still bounds an IDLE lease (every verb run with the token "
                   "renews it) and is the only reclaim path where liveness "
                   "cannot be probed (another host, Windows). Passthrough is "
                   "by TOKEN, not by shell. Refused if PID is not alive now; "
                   "mutually exclusive with --detach.")
@click.option("--detach", is_flag=True, default=False,
              help="Take a DETACHED lease: no pid is recorded, so the lease "
                   "does NOT die with the shell that took it. For work with "
                   "no owning process at all (cron, CI); when a process DOES "
                   "span the workflow, prefer --pid. TTL-only: release with "
                   "`device unlock`.")
@click.option("--status", "show_status", is_flag=True, default=False,
              help="Don't lock — report the device's current leases (scope, "
                   "holder, age, live/stale, ours) and exit 0. The holder "
                   "names the kind: 'detached', 'pid <n> alive'/'dead' for a "
                   "--pid lease on this host, plain 'pid <n>' otherwise.")
@click.option("--json", "as_json", is_flag=True, default=False,
              help="With --status: emit the lease rows as JSON.")
@_ip_option
def device_lock(scopes, label, ttl, owner_pid, detach, show_status, as_json,
                ip) -> None:
    """Hold a machine-local advisory device lock across CLI calls (a session
    lease), so concurrent helixgen processes don't collide on the device.

    Every device-MUTATING verb already auto-acquires its scope(s) for the
    verb's duration — `device lock` is for holding a scope ACROSS calls
    (an agent session, a test run). Leases are JSON files under
    ~/.helixgen/locks/<ip>/<scope>.lock ($HELIXGEN_LOCKS overrides the
    root); no daemon, no fcntl. Purely local: the device itself is never
    contacted, and clients on OTHER machines or the Stadium desktop editor
    are NOT covered (advisory, machine-local only).

    The printed HELIXGEN_LOCK_TOKEN is how your later CLI calls prove the
    lease is theirs — export it, and covered verbs pass through (renewing
    the TTL) instead of blocking; calls from the same shell also pass
    through by parent-pid. Contenders wait $HELIXGEN_LOCK_TIMEOUT seconds
    (default 30; 0 = fail fast), reclaim stale leases (expired TTL or dead
    same-host pid) with a warning, then fail naming the holder. Release
    with `device unlock`; inspect with `device lock --status [--json]`.

    AGENTS: use --pid $PPID —

        helixgen device lock --scope all --pid $PPID --label "<who>"

    A plain session lease records the INVOKING SHELL's pid, and an agent's
    shell exits when its tool call returns — the lease then becomes
    reclaimable after a 120s grace and a contender takes the device
    mid-workflow (#97). --pid binds the lease to a process YOU name that
    spans the workflow instead (from a tool call, $PPID is the long-lived
    agent process). Its liveness is decidable, so no dead-pid grace applies;
    the TTL (default 900s) still expires an IDLE lease — every verb you run
    with the token exported renews it — and is the only reclaim path where
    liveness cannot be probed (another host, Windows). Export
    HELIXGEN_LOCK_TOKEN: a --pid lease passes through by TOKEN, not by shell
    (the recorded pid is the one you named, not the caller). Release with
    `device unlock` when the workflow ends.

    --detach is for work with NO owning process at all (cron, CI): it
    records no pid, so only its TTL (default 300s, renewed by every verb you
    run with the token exported — READ-ONLY ones included, so an active
    workflow cannot time out) or `device unlock` releases it. --ttl 0 is
    refused with --detach: no pid AND no expiry would leave a lease only
    `device unlock --force` could clear. --pid and --detach are mutually
    exclusive.

    Re-locking a scope you already own renews it in place (new label/ttl,
    same stored token) and switches its kind: --detach over a session lease
    drops the pid, --pid re-binds it to the pid you name, a plain re-lock
    re-binds it to the invoking shell.
    """
    from helixgen import locks

    if show_status:
        # Read-only introspection stays usable on an unconfigured machine
        # (0.22.0 behavior: exit 0), locks being keyed per-ip.
        if not ip:
            if as_json:
                click.echo(json.dumps([], indent=2))
            else:
                click.echo("no device IP configured (run `helixgen device "
                           "discover` or pass --ip) — no leases to report")
            return
        rows = locks.status(ip)
        if as_json:
            click.echo(json.dumps(rows, indent=2))
            return
        if not rows:
            click.echo(f"no device locks held for {ip}")
            return
        for r in rows:
            age = (f"{r['age_seconds']:.0f}s"
                   if isinstance(r.get("age_seconds"), (int, float)) else "?")
            ttl = (f"{r['ttl_seconds']:g}s"
                   if isinstance(r.get("ttl_seconds"), (int, float)) else "?")
            alive = r.get("pid_alive")
            who = ("detached" if r.get("kind") == "detached"
                   else f"pid {r['pid']}"
                   + ("" if alive is None
                      else f" {'alive' if alive else 'dead'}"))
            click.echo(
                f"{r['scope']:<10} {r['state']:<5} "
                f"{'ours' if r['ours'] else '    '}  {r['label']!r}  "
                f"{who} on {r['hostname']}  "
                f"age {age} / ttl {ttl}")
        return

    ip = ip or _resolve_ip_or_fail()  # locks are keyed per-ip (#74)
    if not label:
        raise click.ClickException(
            "--label is required (name the session holding the lock, e.g. "
            "--label 'setlist rebuild agent')")
    try:
        # Session leases record the INVOKING SHELL's pid (this CLI process
        # exits immediately); never released here — `device unlock` frees
        # them. --pid records a process the CALLER names, one that spans the
        # workflow (#97b); --detach records NO pid at all (#97). Re-locking an
        # owned scope renews it in place (new label/ttl, SAME stored token).
        # A --pid lease is an ordinary session lease for TTL purposes
        # (DEFAULT_SESSION_TTL): its TTL is a backstop, pid liveness is the
        # real check, so it needs no shorter default the way --detach does.
        default_ttl = (locks.DEFAULT_DETACHED_TTL if detach
                       else locks.DEFAULT_SESSION_TTL)
        token, outcomes = locks.session_lock(
            ip, scopes, label=label,
            ttl=default_ttl if ttl is None else ttl,
            detach=detach, pid=owner_pid)
    except (locks.LockError, ValueError) as e:
        # contention, plus the lock layer's own --ttl invariants (non-finite,
        # zero with --detach, too short to keep alive) — every one of those
        # messages already says what to pass instead.
        raise click.ClickException(str(e)) from e
    for s, action in outcomes:
        click.echo(f"{action} '{s}' on {ip} (label {label!r})")
    click.echo(f"HELIXGEN_LOCK_TOKEN={token}")
    if detach:
        click.echo("export HELIXGEN_LOCK_TOKEN so your helixgen calls pass "
                   "through this lock; release with `helixgen device "
                   "unlock`. This lease is DETACHED (no pid): it survives "
                   "the shell that took it, and only its TTL expires it — "
                   "every verb you run with the token exported renews it "
                   "(reads included), so keep the token exported and unlock "
                   "when you are done.", err=True)
    elif owner_pid is not None:
        click.echo(f"export HELIXGEN_LOCK_TOKEN so your helixgen calls pass "
                   f"through this lock; release with `helixgen device "
                   f"unlock`. This lease is bound to pid {owner_pid}: it "
                   f"survives the shell that took it and is reclaimable the "
                   f"moment that process dies (no dead-pid grace). Keep the "
                   f"token exported — every verb you run with it renews the "
                   f"TTL backstop, reads included.", err=True)
    else:
        click.echo("export HELIXGEN_LOCK_TOKEN so your helixgen calls pass "
                   "through this lock; release with `helixgen device unlock`. "
                   "Run `device lock` from your long-lived shell (not via a "
                   "wrapper script): the lease records the parent pid, and a "
                   "dead parent gives contenders a reclaim path after "
                   f"{locks.SESSION_PID_GRACE_S:.0f}s idle. Agents (each tool "
                   "call a fresh shell) should use `--pid $PPID` instead.",
                   err=True)


@device.command(name="unlock")
@click.option("--scope", "scopes", multiple=True,
              type=click.Choice(["editbuffer", "library", "irs", "globals",
                                 "all"]),
              default=None,
              help="Scope(s) to release (repeatable; default: every lease "
                   "you own). " + _LOCK_SCOPE_HELP)
@click.option("--force", is_flag=True, default=False,
              help="Also break leases you do NOT own (dangerous — the "
                   "holder may be mid-write on the device).")
@click.option("--json", "as_json", is_flag=True, default=False,
              help="Emit {released, kept} as JSON.")
@_ip_option
def device_unlock(scopes, force, as_json, ip) -> None:
    """Release advisory device locks taken with `device lock`.

    Ownership is proven by $HELIXGEN_LOCK_TOKEN or by calling from the same
    shell that locked (parent-pid match). Without --scope, every lease you
    own is released and foreign leases are left (reported, not an error);
    an EXPLICIT --scope you don't own is an error unless --force (which
    breaks even a live foreign lease — dangerous). Stale leases (expired
    TTL / dead pid) can always be cleared.

    A PID-BOUND lease (`device lock --pid $PPID`, the agent mechanism) or a
    DETACHED lease (`device lock --detach`) outlives the shell that took it,
    so this is how you release it: with $HELIXGEN_LOCK_TOKEN exported it is
    yours; otherwise wait out its TTL (a pid lease also frees the moment its
    process dies) or break it with --force. Always unlock at the end of a
    workflow — nothing else will.
    """
    ip = ip or _resolve_ip_or_fail()  # locks are keyed per-ip (#74)
    from helixgen import locks

    try:
        res = locks.release_scopes(ip, list(scopes) if scopes else None,
                                   force=force)
    except locks.LockError as e:
        raise click.ClickException(str(e)) from e
    _warn_dangling_token_after_unlock(ip)  # stderr — --json stdout unaffected
    if as_json:
        click.echo(json.dumps(res, indent=2))
        return
    for s in res["released"]:
        click.echo(f"released '{s}' on {ip}")
    if not res["released"]:
        click.echo(f"no leases of yours to release on {ip}")
    for k in res["kept"]:
        click.echo(f"kept '{k['scope']}' — held by {k['holder']}", err=True)


def _warn_dangling_token_after_unlock(ip: str) -> None:
    """The token outlives the lease it opened: this process cannot unset the
    caller's env var, and a token that now opens nothing makes every later
    device verb — reads included — fail with LockLost (#97). Releasing your
    own lease is the documented end of an agent workflow, so say plainly
    what to do rather than leaving a shell that errors on `device list`."""
    from helixgen import locks

    tok = locks.env_token()
    if not tok:
        return
    if any(locks.covering_lease(ip, s, tok) is not None
           for s in locks.VALID_SCOPES):
        return  # still holding something — the token is still good
    other = locks._owned_on_other_device(ip, tok)
    if other is not None:
        # Leases are keyed by address string: the token may still open a
        # live lease under another spelling of the (possibly same) device.
        # Advising `unset` here would strand that lease until TTL/pid-death.
        click.echo(f"your $HELIXGEN_LOCK_TOKEN still opens a live lease "
                   f"under {other!r} — release it with `helixgen device "
                   f"unlock --ip {other}` before unsetting the token.",
                   err=True)
        return
    click.echo("your $HELIXGEN_LOCK_TOKEN no longer opens any lease: "
               "`unset HELIXGEN_LOCK_TOKEN` (while it is set, helixgen "
               "device verbs — reads included — will refuse), or take a "
               "fresh lease with `helixgen device lock`.", err=True)


@device.command(name="list")
@click.option(
    "--setlist",
    default="user",
    show_default=True,
    help="What to list: " + _SETLIST_HELP,
)
@click.option("--json", "as_json", is_flag=True, default=False,
              help="Emit the raw device records as JSON.")
@_device_option
@_reads("library")
def device_list(setlist: str, as_json: bool, ip: str, port: int) -> None:
    """List the presets in the pool, factory, or a named setlist. Read-only.

    --setlist user (default) lists the preset POOL — where every user preset
    actually lives; each row shows the slot label, the preset's integer CID
    (the content id every other device verb addresses presets by), and its
    name. --setlist <NAME> lists a real device setlist (case-insensitive
    display name, e.g. Throwaway): its entries are REFERENCES to pool
    presets, so each row shows the position, the reference's own cid, and
    rcid= the pool preset it points at. --json emits the raw records
    (cid_, name, cctp, posi, and rcid for references).
    """
    from helixgen.device import slot_label

    with _connect(ip, port) as h:
        kind, container, label = _resolve_setlist_dest(h, setlist)
        if kind == "setlist":
            items = _setlist_refs(h, container)
        else:
            items = h.list_presets(container)
    if as_json:
        click.echo(json.dumps(items, indent=2))
        return
    if kind == "setlist":
        for m in items:
            posi = m.get("posi")
            click.echo(f"{'?' if posi is None else posi:>3}  "
                       f"cid={m.get('cid_')}  "
                       f"rcid={m.get('rcid')}  {m.get('name', '')}")
        return
    for m in items:
        click.echo(f"{slot_label(m.get('posi')):<4} cid={m.get('cid_')}  {m.get('name', '')}")


@device.command(name="setlists")
@click.option("--json", "as_json", is_flag=True, default=False,
              help="Emit the setlist list as JSON.")
@_device_option
@_reads("library")
def device_setlists(as_json: bool, ip: str, port: int) -> None:
    """List the device's setlist containers."""
    with _connect(ip, port) as h:
        setlists = h.list_setlists()
    if as_json:
        click.echo(json.dumps(setlists, indent=2))
        return
    for m in setlists:
        click.echo(f"cid={m.get('cid_')}  {m.get('name', '')}")


@device.command(name="discover")
@click.option("--timeout", type=float, default=3.0, show_default=True,
              help="mDNS listen window in seconds (values below 0.5 are "
                   "floored to 0.5).")
@click.option("--probe/--no-probe", default=True, show_default=True,
              help="If mDNS finds nothing, fall back to a bounded TCP "
                   "connect-probe of the LOCAL subnet only, on the "
                   "Stadium's RPC port 2002, once per private interface "
                   "(see Known limitations). Each range comes from that "
                   "interface's own NETMASK (a /22 is probed as a /22, not "
                   "as a /24), capped at 1024 addresses around this "
                   "machine's address on it, and the messages name the "
                   "ranges actually probed (short timeouts, bounded "
                   "concurrency; "
                   "never probes beyond the local subnet, and refuses to "
                   "scan at all when the range is not in a private RFC "
                   "1918 range).")
@click.option("--json", "as_json", is_flag=True, default=False,
              help="Emit the discovered device records as JSON.")
@click.option("--forget", "forget", metavar="SERIAL-OR-IP", default=None,
              help="Instead of discovering, PRUNE the persisted record whose "
                   "serial or IP matches SERIAL-OR-IP (a stale DHCP lease you "
                   "no longer want resolved). Exits nonzero with a clear "
                   "message if nothing matches or no records exist yet.")
def device_discover(timeout: float, probe: bool, as_json: bool,
                    forget: "str | None" = None) -> None:
    """Find Helix Stadium devices on the LAN and PERSIST their addresses.

    Discovery is mDNS/Bonjour first — the Stadium advertises
    `_stadiumserver._tcp` and answers a one-shot multicast query itself —
    with an optional local-subnet TCP probe fallback for networks that
    block multicast. Every candidate is CONFIRMED with the read-only
    /ProductInfoGet handshake (serial, model, firmware) before it is
    trusted; confirmed devices are persisted into
    ~/.helixgen/devices/<serial>.json, which every other device verb then
    resolves automatically (--ip > $HELIXGEN_HELIX_IP > this record).

    Run it once (and again whenever the device's DHCP lease changes).
    Community prior art: the Stadium desktop app's DISCOVERY layer is
    flaky while direct-to-IP sessions are stable — so helixgen discovers
    once, persists, and keeps every session direct-to-IP.

    Read-only on the device (no lock taken). With several Stadiums found,
    all are listed and persisted; the most recently discovered becomes the
    default (deterministic: ip_updated_at desc, then serial desc) — pass
    --ip on any verb to target another.

    Use --forget SERIAL-OR-IP to PRUNE a stale persisted record instead of
    discovering (matches a record's serial or IP; exits nonzero with a
    clear message when nothing matches or no records exist yet).

    On macOS, when EVERY mDNS send / probe connect fails instantly with
    EHOSTUNREACH/EPERM, this process is denied Local Network access: the
    error names System Settings > Privacy & Security > Local Network
    (enable the terminal app, then restart it) instead of "no Helix
    Stadium found". Every connecting verb's TCP preflight reports the same.

    \b
    Known limitations (backlog #77):
      * FIXED (hgc-094): discovery no longer looks only at the
        default-route interface. Every link-up interface with a private
        (RFC 1918) address gets its own mDNS query and probe range.
        Physical interfaces are tried first; VPN/tunnel links and VM/
        container bridges (utun/tun/wg/docker/br-/virbr/vmnet/bridge...)
        only as a last resort when no physical private interface finds
        a device — so a VPN holding the default route no longer hides a
        LAN Stadium, and a VPN-only Stadium is still found.
      * The mDNS listener hears unicast replies only (no multicast group
        join). The Stadium answers unicast (verified live, fw 1.3.2);
        firmware that replied only via multicast would fall through to
        the subnet probe.
      * The subnet probe stays inside the machine's own subnet (derived
        from the interface NETMASK, capped at 1024 addresses) and refuses
        public (non-RFC 1918) ranges outright.
    """
    from helixgen.device import discovery, observations

    if forget is not None:
        try:
            removed = observations.forget_device(forget)
        except FileNotFoundError as e:
            raise click.ClickException(
                f"no persisted device records yet ({e} does not exist) — "
                "nothing to forget; run `helixgen device discover` first")
        if not removed:
            raise click.ClickException(
                f"no persisted record matches {forget!r} — run "
                "`helixgen device discover --json` to see the recorded "
                "serial/IP of each device")
        for path in removed:
            click.echo(f"forgot {path.stem} ({path})", err=True)
        if as_json:
            click.echo(json.dumps([str(p) for p in removed], indent=2))
        return

    HelixClient, HelixError = _client()

    # hgc-094: every link-up private interface, physical tier first, then
    # VPN/tunnel + VM/container bridges as a last resort (a VPN holding the
    # default route used to hide a LAN Stadium).
    tiers = discovery.probe_tiers()
    attempts = denied = 0

    def _attempt(fn):
        # hgc-7he: one denied range/socket set must not discard the others'
        # hits; the denial is reported only if EVERYTHING was denied.
        nonlocal attempts, denied
        attempts += 1
        try:
            return fn()
        except discovery.LocalNetworkDenied:
            denied += 1
            return []

    candidates: list = []
    probed_nets: list = []
    for tier in tiers or [[]]:
        candidates = _attempt(lambda: discovery.mdns_discover(
            timeout=timeout, bind_ips=[me for me, _ in tier]))
        if candidates or not probe:
            if candidates:
                break
            continue
        # Name the ranges actually swept, never "the LAN" — the old wording
        # asserted more than it checked (hc-3qw).
        nets = [str(net) for _, net in tier]
        probed_nets += nets
        click.echo("mDNS found nothing — falling back to a TCP connect-probe "
                   f"of {', '.join(nets) or 'the local subnet'} (port 2002)…",
                   err=True)
        if tier:
            hits = sorted({ip for me, net in tier
                           for ip in _attempt(lambda: discovery.probe_subnet(
                               subnet_ip=me, prefixlen=net.prefixlen))})
        else:  # nothing private found: the old path (warns + refuses)
            hits = _attempt(discovery.probe_subnet)
        candidates = [discovery.Candidate(ip=ip, via="probe") for ip in hits]
        if candidates:
            break
    if not candidates and attempts and denied == attempts:
        raise click.ClickException(
            "discovery could not reach the local network: "
            + discovery.LOCAL_NETWORK_HINT)
    probed = ", ".join(probed_nets) or None
    if not candidates:
        raise click.ClickException(
            "no Helix Stadium found (mDNS `_stadiumserver._tcp` browse"
            + (f" + a connect-probe of {probed}" if probed else
               " + subnet probe" if probe else "")
            + "). Is the device powered on and on this network/subnet? A "
            "device outside the range above is not covered — try a longer "
            "--timeout, or pass --ip explicitly to the other verbs.")

    confirmed = []
    for cand in sorted(candidates, key=lambda c: c.ip):
        # Confirm (and later persist) on the candidate's own RPC port — a
        # nonstandard SRV advertisement carries a nonstandard port (#77).
        cand_port = cand.rpc_port or discovery.RPC_PORT
        try:
            with HelixClient(cand.ip, cand_port) as h:
                info = h.product_info()
        except (HelixError, OSError) as e:
            click.echo(f"warning: {cand.ip} (via {cand.via}) did not pass "
                       f"the device-info handshake — skipped ({e})", err=True)
            continue
        serial = str(info.get("serial") or f"ip-{cand.ip}")
        confirmed.append({
            "ip": cand.ip,
            "serial": serial,
            "model": info.get("model"),
            "helixgen_model": info.get("helixgen_model"),
            "firmware": info.get("firmware"),
            "hostname": cand.hostname,
            "via": cand.via,
            # only the nonstandard port is recorded; None = default 2002.
            "port": cand.rpc_port,
        })
    if not confirmed:
        raise click.ClickException(
            "discovery found candidate address(es) but none passed the "
            "device-info handshake — see warnings above.")

    # Persist serial-ascending so the LAST write (newest ip_updated_at) is
    # the highest serial — matching the resolver's deterministic tie-break
    # (ip_updated_at desc, then serial desc).
    confirmed.sort(key=lambda d: d["serial"])
    for row in confirmed:
        path = observations.record_device_ip(
            row["serial"], row["ip"],
            model=row.get("model"), firmware=row.get("firmware"),
            port=row.get("port"))
        row["record"] = str(path)
    recorded = observations.devices_with_ips()
    default_serial = recorded[0]["serial"] if recorded else None
    for row in confirmed:
        row["default"] = row["serial"] == default_serial

    # $HELIXGEN_HELIX_IP outranks the record — a stale export would keep
    # verbs pointed at the old address no matter how often you re-discover.
    env_ip = os.environ.get("HELIXGEN_HELIX_IP")
    if env_ip and not any(r["ip"] == env_ip for r in confirmed):
        click.echo(f"warning: $HELIXGEN_HELIX_IP={env_ip} is set and outranks "
                   "the persisted record — verbs will keep using it, not the "
                   "address just discovered; unset it (or update it) to use "
                   "the record", err=True)

    from helixgen import home
    click.echo(f"persisted {len(confirmed)} device record(s) under "
               f"{home.devices_dir()} — device verbs now resolve the IP "
               f"automatically", err=True)
    if len(confirmed) > 1:
        click.echo("multiple devices found: the most recently discovered is "
                   "the default; pass --ip to target another", err=True)
    if as_json:
        click.echo(json.dumps(confirmed, indent=2))
        return
    for row in confirmed:
        model = row.get("helixgen_model") or row.get("model") or "?"
        star = "  <- default" if row.get("default") else ""
        port = f"  port {row['port']}" if row.get("port") else ""
        click.echo(f"{row['ip']:<15}  serial {row['serial']}  {model}  "
                   f"fw {row.get('firmware') or '?'}  (via {row['via']})"
                   f"{port}{star}")


@device.command(name="info")
@click.option("--json", "as_json", is_flag=True, default=False,
              help="Emit the device info as JSON (includes the raw reply).")
@_device_option
@_reads("library")
def device_info(as_json: bool, ip: str, port: int) -> None:
    """Show the connected device's identity: model, firmware, serial, storage.

    Read-only (`/ProductInfoGet` — part of the editor's own connect
    handshake); never touches presets or the edit buffer.
    """
    with _connect(ip, port) as h:
        info = h.product_info()
    if as_json:
        click.echo(json.dumps(info, indent=2))
        return

    def _gb(n):
        return f"{n / 1e9:.1f} GB" if isinstance(n, (int, float)) else "?"

    model = info.get("model") or "?"
    if info.get("helixgen_model"):
        model = f"{model} ({info['helixgen_model']})"
    click.echo(f"model:     {model}")
    click.echo(f"device id: {info.get('device_id')}")
    click.echo(f"serial:    {info.get('serial')}")
    fw = info.get("firmware") or "?"
    build = info.get("firmware_build")
    date = info.get("firmware_date")
    extra = " ".join(str(x) for x in (f"build {build}" if build else None,
                                      date) if x)
    click.echo(f"firmware:  {fw}{f'  ({extra})' if extra else ''}")
    click.echo(f"storage:   {_gb(info.get('sd_available_bytes'))} free of "
               f"{_gb(info.get('sd_total_bytes'))}")


@device.group(name="settings")
def device_settings() -> None:
    """Read/write the device's **Global Settings** over the network.

    The Stadium exposes its Global Settings pages (Ins/Outs, Switches/Pedals,
    Displays, Preferences, Songs, Tempo/Click, MIDI, Date/Time) plus Tuner and
    Wireless as device *properties*. `list` browses the catalog, `get` reads a
    live value, `set` writes one — no Stadium app needed. Keys are grouped into
    pages; run `helixgen device settings list` to see them.
    """


@device_settings.command(name="list")
@click.option("--page", "page", default=None,
              help="Only this page (e.g. ins-outs, midi, tuner). Omit for all.")
@click.option("--values", is_flag=True, default=False,
              help="Also fetch each key's live value + range from the device.")
@click.option("--json", "as_json", is_flag=True, default=False,
              help="Emit as JSON.")
@_device_option
@_reads(when=lambda kw: ("globals",) if kw.get("values") else (),
        note=_READS_WHEN_NOTE.format(flag="--values", scope="globals"))
def device_settings_list(page, values, as_json, ip, port):
    """List Global-Settings keys, grouped by page (offline unless --values)."""
    from helixgen.device import settings as S
    HelixClient, HelixError = _client()

    try:
        catalog = {page: S.keys_for_page(page)} if page else S.pages()
    except KeyError:
        raise click.ClickException(
            f"unknown page {page!r}; choose from {', '.join(S.page_names())}")

    if not values:
        if as_json:
            click.echo(json.dumps(catalog, indent=2))
            return
        for pg in sorted(catalog):
            click.echo(f"\n[{pg}]")
            for k in catalog[pg]:
                click.echo(f"  {k}")
        return

    rows = []
    aborted = None
    try:
        with HelixClient(ip, port) as h:
            for pg in sorted(catalog):
                for k in catalog[pg]:
                    try:
                        d = h.get_property_def(k)
                        v = h.get_property(k)
                        rows.append({"page": pg, "key": k, "name": d.name,
                                     "value": v.value,
                                     "display": S.render_value(d, v.value),
                                     "type": d.type, "min": d.vmin, "max": d.vmax,
                                     "enum": d.enum})
                    except (HelixError, ValueError) as e:
                        rows.append({"page": pg, "key": k, "error": str(e)})
                    # a dead socket (reconnect exhausted) makes every remaining
                    # key fast-fail — stop and report a clean partial result.
                    if h.sock is None:
                        aborted = k
                        break
                if aborted:
                    break
    except HelixError as e:
        raise click.ClickException(str(e)) from e
    except OSError as e:
        raise click.ClickException(str(e)) from e
    if as_json:
        out = {"settings": rows}
        if aborted:
            out["aborted_at"] = aborted
        click.echo(json.dumps(out, indent=2))
        return
    cur = None
    for r in rows:
        if r["page"] != cur:
            cur = r["page"]
            click.echo(f"\n[{cur}]")
        if "error" in r:
            click.echo(f"  {r['key']:<40} <err: {r['error']}>")
        else:
            rng = (f"  {{{', '.join(r['enum'])}}}" if r["enum"]
                   else f"  [{r['min']}..{r['max']}]")
            click.echo(f"  {r['key']:<40} = {r['display']:<16} {r['name']}{rng}")
    if aborted:
        click.echo(f"\n(connection lost — stopped at {aborted}; re-run to continue)")


@device_settings.command(name="get")
@click.argument("key")
@click.option("--json", "as_json", is_flag=True, default=False,
              help="Emit as JSON.")
@_device_option
@_reads("globals")
def device_settings_get(key, as_json, ip, port):
    """Read one Global-Settings value (with its name, range, and enum labels)."""
    from helixgen.device import settings as S

    try:
        with _connect(ip, port) as h:
            d = h.get_property_def(key)
            v = h.get_property(key)
    except ValueError as e:
        raise click.ClickException(str(e)) from e
    if as_json:
        click.echo(json.dumps({
            "key": key, "name": d.name, "value": v.value,
            "display": S.render_value(d, v.value), "type": d.type,
            "min": d.vmin, "max": d.vmax, "default": d.default,
            "enum": d.enum, "page": S.page_for_key(key)}, indent=2))
        return
    rng = (f"{{{', '.join(d.enum)}}}" if d.enum else f"[{d.vmin}..{d.vmax}]")
    click.echo(f"{key}")
    click.echo(f"  name    {d.name}")
    click.echo(f"  value   {S.render_value(d, v.value)}")
    click.echo(f"  range   {rng}   (default {d.default})")


@device_settings.command(name="set")
@click.argument("key")
@click.argument("value")
@_device_option
@_locked("globals", verb="settings set")
def device_settings_set(key, value, ip, port):
    """Write one Global-Settings value. VALUE may be a number or an enum label
    (e.g. `helixgen device settings set global.tuner.type Strobe`)."""
    from helixgen.device import settings as S

    try:
        with _connect(ip, port) as h:
            d = h.get_property_def(key)
            coerced = S.coerce_value(d, value)
            ok = h.set_property(key, d.type, coerced)
            readback = h.get_property(key)
    except ValueError as e:
        raise click.ClickException(str(e)) from e
    if not ok:
        raise click.ClickException(f"device did not confirm the write to {key}")
    click.echo(f"{key} = {S.render_value(d, readback.value)}  ({d.name})")


@device_settings.command(name="save")
@click.argument("name")
@click.option("--keys", "keys", multiple=True,
              help="Capture these keys instead of the output-level default.")
@click.option("--all", "all_keys_flag", is_flag=True, default=False,
              help="Capture every readable Global-Settings key.")
@click.option("--dir", "dir_", default=None,
              help="Snapshot dir (default $HELIXGEN_SETTINGS_SNAPSHOTS, "
                   "else <home>/settings-snapshots).")
@click.option("--json", "as_json", is_flag=True, default=False,
              help="Emit as JSON.")
@_device_option
@_reads("globals")
def device_settings_save(name, keys, all_keys_flag, dir_, as_json, ip, port):
    """Save Global-Settings to a named local file (a settings snapshot).

    The default capture is the output level keys
    (global.out.level.{qtr,xlr,spdif}); `--keys` picks an explicit set and
    `--all` grabs every readable key. A key the device can't read is skipped
    with a warning, never aborting the save. Reapply with `settings restore`.
    """
    from helixgen.device import settings as S
    HelixClient, HelixError = _client()

    if keys and all_keys_flag:
        raise click.ClickException("--keys and --all are mutually exclusive")
    sel = (S.all_keys() if all_keys_flag
           else list(keys) if keys else list(S.OUTPUT_LEVEL_KEYS))

    captured: dict = {}
    skipped: list = []
    try:
        with HelixClient(ip, port) as h:
            info = h.product_info() or {}
            for k in sel:
                try:
                    d = h.get_property_def(k)
                    v = h.get_property(k)
                    captured[k] = {"value": v.value,
                                   "display": S.render_value(d, v.value)}
                except (HelixError, ValueError) as e:
                    skipped.append((k, str(e)))
                if h.sock is None:
                    break
    except HelixError as e:
        raise click.ClickException(str(e)) from e
    except OSError as e:
        raise click.ClickException(str(e)) from e

    for k, err in skipped:
        click.echo(f"skipped {k}: {err}", err=True)
    if not captured:
        raise click.ClickException("no settings captured; nothing written")

    root = Path(dir_).expanduser() if dir_ else _settings_snapshots_root()
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{name}.json"
    payload = {
        "serial": info.get("serial"),
        "firmware": info.get("firmware"),
        "captured": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "keys": captured,
    }
    path.write_text(json.dumps(payload, indent=2) + "\n")

    if as_json:
        click.echo(json.dumps({"path": str(path), "saved": sorted(captured),
                               "skipped": [k for k, _ in skipped]}, indent=2))
    else:
        click.echo(f"saved {len(captured)} setting(s) to {path}")


@device_settings.command(name="restore")
@click.argument("name")
@click.option("--only", "only", multiple=True,
              help="Restore just these keys (a subset of the snapshot).")
@click.option("--dir", "dir_", default=None,
              help="Snapshot dir (default $HELIXGEN_SETTINGS_SNAPSHOTS, "
                   "else <home>/settings-snapshots).")
@click.option("--dry-run", "dry_run", is_flag=True, default=False,
              help="Preview the diff and write nothing (takes no device lock).")
@click.option("--json", "as_json", is_flag=True, default=False,
              help="Emit as JSON.")
@_device_option
@_locked("globals", verb="settings restore",
         when=lambda kw: () if kw.get("dry_run") else ("globals",),
         note="With --dry-run this reads the device to preview the diff and "
              "takes no lock.")
def device_settings_restore(name, only, dir_, dry_run, as_json, ip, port):
    """Reapply a saved settings snapshot to the device.

    Reads each saved key's live value, and (unless --dry-run) writes back only
    the keys whose live value differs. --only restores a subset. A saved key
    the current firmware doesn't define is skipped with a warning; a write the
    device rejects is a per-key error that doesn't abort the rest.
    """
    from helixgen.device import settings as S
    from helixgen.device.client import PropertyUnavailable
    HelixClient, HelixError = _client()

    root = Path(dir_).expanduser() if dir_ else _settings_snapshots_root()
    path = root / f"{name}.json"
    if not path.is_file():
        raise click.ClickException(f"no such settings snapshot {name!r} in {root}")
    saved = (json.loads(path.read_text()) or {}).get("keys") or {}

    if only:
        unknown = [k for k in only if k not in saved]
        if unknown:
            raise click.ClickException(
                f"snapshot {name!r} has no key(s): {', '.join(unknown)}")
        targets = list(only)
    else:
        targets = list(saved)

    changed: list = []       # (key, from_display, to_display)
    unchanged = 0
    skipped: list = []       # (key, reason)
    errors: list = []        # (key, reason)
    aborted = None           # key we stopped at when the connection dropped
    try:
        with HelixClient(ip, port) as h:
            for k in targets:
                want = saved[k]["value"]
                try:
                    d = h.get_property_def(k)
                    v = h.get_property(k)
                except (PropertyUnavailable, ValueError) as e:
                    # firmware doesn't define this key (or a bad value): skip it,
                    # never fatal — the rest of the restore still applies.
                    skipped.append((k, str(e)))
                    continue
                except HelixError as e:
                    # a transport failure (connection dropped, reconnect
                    # exhausted) — a half-done restore must stop and be loud.
                    aborted = (k, str(e))
                    break
                if v.value == want:
                    unchanged += 1
                else:
                    to_disp = saved[k].get("display", str(want))
                    changed.append((k, S.render_value(d, v.value), to_disp))
                    if not dry_run:
                        try:
                            ok = h.set_property(k, d.type, want)
                        except ValueError as e:
                            errors.append((k, str(e)))
                        except HelixError as e:
                            errors.append((k, str(e)))
                            aborted = (k, str(e))
                            break
                        else:
                            if not ok:
                                errors.append((k, "device did not confirm the write"))
    except HelixError as e:
        raise click.ClickException(str(e)) from e
    except OSError as e:
        raise click.ClickException(str(e)) from e

    for k, reason in skipped:
        click.echo(f"skipped {k}: {reason}", err=True)

    if as_json:
        click.echo(json.dumps({
            "dry_run": dry_run,
            "changed": [{"key": k, "from": f, "to": t} for k, f, t in changed],
            "unchanged": unchanged,
            "skipped": [k for k, _ in skipped],
            "errors": [{"key": k, "reason": r} for k, r in errors],
            "aborted_at": aborted[0] if aborted else None,
        }, indent=2))
    else:
        verb = "would change" if dry_run else "changed"
        if changed:
            click.echo(f"{verb} {len(changed)} setting(s):")
            for k, frm, to in changed:
                click.echo(f"  {k}: {frm} -> {to}")
        else:
            click.echo("already matches; nothing to write")
        tail = f"{unchanged} unchanged"
        if skipped:
            tail += f", {len(skipped)} skipped"
        if errors:
            tail += f", {len(errors)} error(s)"
        click.echo(tail)
        if aborted:
            click.echo(f"connection lost — restore incomplete, stopped at "
                       f"{aborted[0]}; re-run to finish")

    if errors or aborted:
        parts = []
        if errors:
            parts.append("failed to write: " + ", ".join(k for k, _ in errors))
        if aborted:
            parts.append(f"restore incomplete (connection lost at {aborted[0]})")
        raise click.ClickException("; ".join(parts))


@device.group(name="globaleq")
def device_globaleq() -> None:
    """Write the device's **Global EQ** over the network (no Stadium app).

    The Stadium has three independent Global EQs — one per output layer: 1/4"
    (`qtr`), XLR (`xlr`), Phones (`pho`) — each a 7-band EQ (lowcut, lowshelf,
    low, mid, high, highshelf, highcut) plus an output level. `list` prints the
    catalog; `set` writes one band parameter. Global EQ is **write-only** over
    the network (the device serves no per-key read-back), so there is no `get`.
    """


@device_globaleq.command(name="list")
@click.option("--json", "as_json", is_flag=True, default=False,
              help="Emit as JSON.")
def device_globaleq_list(as_json):
    """List the Global EQ outputs, bands, and their valid params (offline)."""
    from helixgen.device import globaleq as G

    cat = G.catalog()
    if as_json:
        click.echo(json.dumps(cat, indent=2))
        return
    cur = None
    for r in cat:
        if r["output"] != cur:
            cur = r["output"]
            click.echo(f"\n[{r['output']}]  {r['output_name']}")
        if r["band"]:
            freq = f"  (default {r['default_freq']:g} Hz)" if r["default_freq"] else ""
            click.echo(f"  {r['band']:<10} #{r['band_index']}  "
                       f"params: {', '.join(r['params'])}{freq}")
        else:
            click.echo(f"  {'(output)':<10}      params: {', '.join(r['params'])}")
    click.echo("\nExample: helixgen device globaleq set qtr low gain 3.5")


@device_globaleq.command(
    name="set", context_settings={"ignore_unknown_options": True})
@click.argument("output")
@click.argument("band")
@click.argument("param")
@click.argument("value")
@_device_option
@_locked("globals", verb="globaleq set")
def device_globaleq_set(output, band, param, value, ip, port):
    """Write one Global EQ parameter.

    OUTPUT ∈ qtr/xlr/pho. BAND ∈ lowcut/lowshelf/low/mid/high/highshelf/highcut
    (or use `-` with PARAM `level` for the output level). PARAM ∈
    enable/freq/gain/q/slope/level. Examples:

      helixgen device globaleq set qtr low gain 3.5

      helixgen device globaleq set xlr lowcut enable off

      helixgen device globaleq set pho - level -2.0
    """
    from helixgen.device import globaleq as G

    band_arg = "" if band.strip() in ("-", "") else band
    try:
        key = G.key_for(output, band_arg, param)  # validates before connecting
        with _connect(ip, port) as h:
            ok = h.set_globaleq(output, band_arg, param, value)
    except ValueError as e:
        raise click.ClickException(str(e)) from e
    if not ok:
        raise click.ClickException(f"device did not confirm the Global EQ write ({key})")
    click.echo(f"{key} = {value}")


@device.command(name="read")
@click.argument("cid", type=int)
@click.option("--json", "as_json", is_flag=True, default=False,
              help="Emit the content ref as JSON.")
@_device_option
@_reads("library")
def device_read(cid: int, as_json: bool, ip: str, port: int) -> None:
    """Read the content ref for a CID (name/slot/parent)."""
    from helixgen.device import slot_label

    with _connect(ip, port) as h:
        ref = h.get_ref(cid)
    if ref is None:
        raise click.ClickException(f"no content ref for cid {cid}")
    if as_json:
        click.echo(json.dumps(ref, indent=2))
        return
    click.echo(f"name:   {ref.get('name', '')}")
    click.echo(f"cid:    {ref.get('cid_', cid)}")
    click.echo(f"parent: {ref.get('cpid')}")
    click.echo(f"slot:   {slot_label(ref.get('posi'))}")


@device.command(name="load")
@click.argument("cid", type=int)
@_device_option
@_locked("editbuffer", verb="load")
def device_load(cid: int, ip: str, port: int) -> None:
    """Load a preset into the edit buffer by CID."""
    with _connect(ip, port) as h:
        ok = h.load_preset(cid)
    if not ok:
        raise click.ClickException(f"failed to load preset cid {cid}")
    click.echo(f"loaded cid {cid}")


@device.command(name="create")
@click.option("--from", "src_cid", type=int, required=True,
              help="Source preset CID to copy/reference (required).")
@click.option("--setlist", default="user", show_default=True,
              help="Destination: " + _SETLIST_HELP)
@click.option("--pos", type=int, required=True,
              help="Destination position (0-based posi; required).")
@_device_option
@_locked("library", verb="create")
def device_create(src_cid: int, setlist: str, pos: int, ip: str, port: int) -> None:
    """Copy or reference a preset into a slot; prints the new CID.

    Takes no positional arguments — both --from (the source preset's CID)
    and --pos (the destination) are required options. With --setlist user
    (default) the source is COPIED into the pool as a new independent
    preset; the device auto-names the copy after the source ("<Name> (1)"
    style) — rename it with `device rename <cid> <name>`. With a NAMED
    setlist no copy is made: a REFERENCE to the source pool preset is added
    to the setlist at --pos (references are pointers; the pool preset is
    shared), and the printed new CID is the reference's own cid.
    """
    with _connect(ip, port) as h:
        kind, container, label = _resolve_setlist_dest(h, setlist)
        if kind == "factory":
            raise click.ClickException("the factory container is read-only")
        if kind == "setlist":
            if h.find_by_pos(container, pos, strict=True) is not None:
                raise click.ClickException(
                    f"setlist {label!r} position {pos} is not empty")
            new_cid = h.reference_into_setlist(container, src_cid, pos)
        else:
            new_cid = h._raw.create_from(src_cid, container, pos)
    if new_cid is None:
        raise click.ClickException(
            f"failed to copy cid {src_cid} into {setlist} slot {pos}")
    if kind == "setlist":
        click.echo(f"created reference cid {new_cid} -> pool cid {src_cid} "
                   f"in setlist {label!r} at position {pos}")
        return
    click.echo(f"created cid {new_cid}")


@device.command(name="rename")
@click.argument("cid", type=int)
@click.argument("new_name")
@_device_option
@_locked("library", verb="rename")
def device_rename(cid: int, new_name: str, ip: str, port: int) -> None:
    """Rename the preset at CID."""
    with _connect(ip, port) as h:
        ok = h.rename(cid, new_name)
    if not ok:
        raise click.ClickException(f"failed to rename cid {cid}")
    click.echo(f"renamed cid {cid} -> {new_name!r}")


@device.command(name="delete")
@click.argument("cid", type=int)
@click.option("--setlist", default="user", show_default=True,
              help="Where the preset lives: " + _SETLIST_HELP)
@click.option("--yes", is_flag=True, default=False, help="Skip the confirmation prompt.")
@_device_option
@_locked("library", verb="delete")
def device_delete(cid: int, setlist: str, yes: bool, ip: str, port: int) -> None:
    """Delete the preset at CID (pool), or a reference from a named setlist.

    With --setlist user (default) the pool preset itself is deleted. With a
    NAMED setlist only the setlist's REFERENCE is removed — CID may be the
    reference's own cid or the referenced pool preset's cid (rcid); the pool
    preset is never touched.
    """
    if not yes:
        click.confirm(f"Delete cid {cid} from {setlist!r}?", abort=True)
    with _connect(ip, port) as h:
        kind, container, label = _resolve_setlist_dest(h, setlist)
        if kind == "setlist":
            refs = _setlist_refs(h, container, strict=True)
            match = (next((m for m in refs if m.get("cid_") == cid), None)
                     or next((m for m in refs if m.get("rcid") == cid), None))
            if match is None:
                raise click.ClickException(
                    f"setlist {label!r} has no reference with cid or "
                    f"rcid {cid} (see `device list --setlist {label!r}`)")
            ok = h.remove_reference(container, match.get("cid_"))
        else:
            ok = h._raw.delete(container, [cid])
    if not ok:
        raise click.ClickException(f"failed to delete cid {cid}")
    if kind == "setlist":
        click.echo(f"removed reference cid {match.get('cid_')} "
                   f"(-> pool cid {match.get('rcid')}) from setlist "
                   f"{label!r} — the pool preset was not touched")
        return
    click.echo(f"deleted cid {cid}")


@device.command(name="set-param")
@click.argument("path", type=int)
@click.argument("block", type=int)
@click.argument("param_id", type=int)
@click.argument("value", type=float)
@click.option("--force", is_flag=True, default=False,
              help="Write a value outside the advertised range anyway.")
@_device_option
@_locked("editbuffer", verb="set-param")
def device_set_param(path: int, block: int, param_id: int, value: float,
                     force: bool, ip: str, port: int) -> None:
    """Set one param in the live edit buffer (PATH BLOCK PARAM_ID VALUE).

    PATH/BLOCK are `device blocks` coordinates (DSP index + grid slot, sent
    to the wire unchanged). Don't guess PARAM_ID: run `device params PATH
    BLOCK` first — it lists every param's numeric pid, name, and CURRENT
    value. VALUE is in the param's RAW units — dB / Hz / enum-int exactly as
    `device params` reports them — NOT normalized 0..1. Mutates the ACTIVE
    tone immediately (volatile until the preset is saved).

    VALUE is checked against the range `device params` advertises for that
    pid (bounds inclusive) and REJECTED when outside it — the device itself
    clamps nothing, so a typo'd value would otherwise land and be applied
    (measured on hardware 2026-07-30: +25 on the output gain's [-120..20]).
    A pid with no advertised range is not checked. `--force` writes anyway:
    the range comes from the vendored model defs, which can be narrower than
    the firmware's — that headroom is deliberately NOT used to lift the +20
    dB output-level ceiling (see docs/BACKLOG.md).

    Example (proven on hardware, fw 1.3.2 — output block at path 0 grid
    slot 13; `device params 0 13` shows `gain` = pid 2, in dB):

      helixgen device set-param 0 13 2 3.0

    For hands-on dialing by a human (every param of the loaded tone as a
    knob in a browser page), use `helixgen device live` instead of a
    series of these.
    """
    with _connect(ip, port) as h:
        ok = h.set_param(path, block, param_id, value, force=force)
    if not ok:
        raise click.ClickException(
            f"failed to set param {param_id} on path {path} block {block}")
    click.echo(f"set path {path} block {block} param {param_id} = {value}")


@device.command(name="snapshot")
@click.argument("index", type=int)
@_device_option
@_locked("editbuffer", verb="snapshot")
def device_snapshot(index: int, ip: str, port: int) -> None:
    """Recall a snapshot (0-based, 0..7) on the live device.

    Changes the ACTIVE tone's current snapshot immediately (like stepping the
    snapshot footswitch). `/activateSnapshot`.
    """
    try:
        with _connect(ip, port) as h:
            h.activate_snapshot(index)
    except ValueError as e:
        raise click.ClickException(str(e)) from e
    click.echo(f"recalled snapshot {index}")


@device.command(name="blocks")
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit as JSON.")
@_device_option
@_reads("editbuffer")
def device_blocks(as_json: bool, ip: str, port: int) -> None:
    """List the live edit buffer's blocks with their (path, block) coordinates.

    `block` is the DSP grid slot (0-27; not necessarily contiguous — e.g.
    the output block sits at slot 13/27). These are exactly the coordinates
    `device bypass` / `device model` / `device set-param` / `device params`
    address. Reads the active edit buffer (does not change the tone).
    On fw 1.4 the on/off shown is LIVE — a `device bypass` (or footswitch)
    toggle shows here at once (HW 2026-11-13); on fw 1.3 and earlier it was
    the preset's saved base bypass until the preset was saved.
    """
    from helixgen.ingest import humanize_model_id

    with _connect(ip, port) as h:
        blocks = h.edit_buffer_blocks()
    if as_json:
        click.echo(json.dumps(blocks, indent=2))
        return
    if not blocks:
        click.echo("no blocks (empty edit buffer?)")
        return
    for b in blocks:
        name = humanize_model_id(b["model"]) if b.get("model") else f"?model {b['model_id']}"
        state = "on " if b["enabled"] else "OFF"
        click.echo(f"  path {b['path']} block {b['block']:>2}  [{state}]  {name}")


@device.command(name="params")
@click.argument("path", type=int)
@click.argument("block", type=int)
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit as JSON.")
@_device_option
@_reads("editbuffer")
def device_params(path: int, block: int, as_json: bool, ip: str, port: int) -> None:
    """List one edit-buffer block's params: numeric pid, name, CURRENT value.

    PATH/BLOCK are `device blocks` coordinates. This is the pid-discovery
    surface for `device set-param`: each row is a param's numeric pid, its
    name from the model defs, the value currently stored in the edit buffer,
    and its type/range/default. Values are in the param's RAW units (dB, Hz,
    enum-int, bool as 0/1) — the same units `device set-param` writes; they
    are NOT normalized 0..1. Read-only (does not change the tone).
    """
    with _connect(ip, port) as h:
        info = h.edit_buffer_params(path, block)
    if as_json:
        click.echo(json.dumps(info, indent=2))
        return
    from helixgen.ingest import humanize_model_id

    name = (humanize_model_id(info["model"]) if info.get("model")
            else f"?model {info['model_id']}")
    click.echo(f"path {info['path']} block {info['block']}  "
               f"[{'on ' if info['enabled'] else 'OFF'}]  {name}")
    for p in info["params"]:
        cur = "-" if p["value"] is None else repr(p["value"])
        rng = (f"[{p['min']}..{p['max']}]"
               if p["min"] is not None or p["max"] is not None else "")
        click.echo(f"  pid {p['pid']:>4}  {p['name'] or '?':<22} "
                   f"= {cur:<12} {p['type'] or '?'} {rng} "
                   f"(default {p['default']})")


@device.command(name="active")
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit as JSON.")
@_device_option
@_reads("editbuffer")
def device_active(as_json: bool, ip: str, port: int) -> None:
    """Show the device's ACTIVE preset: cid, name, and pool slot. Read-only.

    Reads the live device property `server.active.preset.id` (it tracks the
    player's own panel selection as well as network loads) and resolves the
    cid via the read-only /GetContentRef. Save/restore the player's
    selection around your own work: note the cid printed here, then
    `device load <cid>` to put it back.

    Two more facts (0.60.0), both in --json:

    `edited` — whether the edit buffer holds UNSAVED changes (the device's own
    flag; null if it could not be read). CHECK IT BEFORE YOU LOAD ANYTHING:
    `device load`, and every verb that loads a preset, discards unsaved
    edits — including whatever the player just dialed in on the hardware or
    in `device live`. `device to-hsp` reads the STORED preset, so unsaved
    edits are not in what it returns either.

    `pool_cid` — the user-pool preset that holds the tone. For a tone loaded
    from a setlist `cid` is the SETLIST REFERENCE (its container is the
    setlist) and `pool_cid` is the preset it points at: pass `pool_cid`, not
    `cid`, to `device to-hsp`. Equal to `cid` for a pool preset; null for a
    factory preset.
    """
    HelixClient, HelixError = _client()

    try:
        with HelixClient(ip, port) as h:
            info = h.active_preset()
            info["pool_cid"] = h.resolve_pool_cid(info["cid"], info.get("ccid"))
            try:
                info["edited"] = h.preset_edited()
            except HelixError:
                info["edited"] = None
    except HelixError as e:
        raise click.ClickException(str(e)) from e
    except OSError as e:
        raise click.ClickException(str(e)) from e
    if as_json:
        click.echo(json.dumps(info, indent=2))
        return
    click.echo(f"cid:   {info['cid']}")
    click.echo(f"name:  {info.get('name') or '?'}")
    click.echo(f"slot:  {info.get('slot') or '?'}  (posi {info.get('posi')}, "
               f"container {info.get('ccid')})")
    if info["pool_cid"] != info["cid"]:
        click.echo(f"pool:  {info['pool_cid'] if info['pool_cid'] is not None else '— (not a user preset)'}"
                   "  (the preset this entry points at)")
    if info["edited"]:
        click.echo("state: UNSAVED edits in the edit buffer — loading any "
                   "preset discards them")


@device.command(name="bypass")
@click.argument("path", type=int)
@click.argument("block", type=int)
@click.argument("state", type=click.Choice(["on", "off"]))
@_device_option
@_locked("editbuffer", verb="bypass")
def device_bypass(path: int, block: int, state: str, ip: str, port: int) -> None:
    """Enable/bypass a block in the live edit buffer (PATH BLOCK on|off).

    `on` = active, `off` = bypassed. Find coordinates with `device blocks`
    (BLOCK is the grid slot, sent to the wire unchanged). Changes the ACTIVE
    tone immediately (`/BlockEnableSet`). Note: the toggle is a *volatile*
    live state — audible at once, but not written to the preset (so `device
    blocks`, which reads the saved base state, won't reflect it) until you
    save the preset.
    """
    enable = state == "on"
    with _connect(ip, port) as h:
        h.set_block_enable(path, block, enable)
    click.echo(f"path {path} block {block} -> {'on' if enable else 'bypassed'}")


@device.command(name="model")
@click.argument("path", type=int)
@click.argument("block", type=int)
@click.argument("model")
@click.option("--sub", type=click.IntRange(0, 1), default=0,
              help="Sub-position within the block: 0 = primary model (default), "
                   "1 = a dual-cab 2nd cab (place a cab model with --sub 1 at an "
                   "existing cab block's slot). Only 0 and 1 are known.")
@_device_option
@_locked("editbuffer", verb="model")
def device_model(path: int, block: int, model: str, sub: int,
                 ip: str, port: int) -> None:
    """Set a block's model in the live edit buffer (PATH BLOCK MODEL).

    PATH/BLOCK are `device blocks` coordinates (BLOCK = the grid slot, sent
    unchanged). MODEL is a numeric model id or a model-id string like
    `HD2_AmpBritPlexiNrm` (see `list-blocks`). The device rejects a
    cross-category swap. `--sub 1` addresses a dual-cab 2nd cab. Changes the
    ACTIVE tone. `/ModelSet`.
    """
    from helixgen.device import defs as _defs

    if model.lstrip("-").isdigit():
        model_id = int(model)
    else:
        model_id = _defs.model_id_for(model)
        if model_id is None:
            raise click.ClickException(
                f"unknown model {model!r}; pass a numeric model id or an exact "
                "model-id string (see `helixgen list-blocks`)")
    with _connect(ip, port) as h:
        h.set_block_model(path, block, model_id, sub=sub)
    tail = f" sub {sub}" if sub else ""
    click.echo(f"path {path} block {block}{tail} -> model {model} ({model_id})")


@device.command(name="move-block")
@click.argument("path", type=int)
@click.argument("src", type=int)
@click.argument("dst", type=int)
@_device_option
@_locked("editbuffer", verb="move-block")
def device_move_block(path: int, src: int, dst: int, ip: str, port: int) -> None:
    """Move a block to a new grid slot in the live signal chain (PATH SRC DST).

    SRC/DST are `device blocks` grid slots on DSP PATH (lane A = 0..13, lane B
    = 14..27). `movb` relocates the block, EXCHANGING it with whatever is at DST
    (an empty DST is a plain move); I/O slots (0/13/14/27) are rejected. Moving
    into lane B without the matching split/merge wiring orphans the block — for
    parallel routing use the full split agenda. HW-validated on DSP 0. The
    device applies it in place and echoes `/setEditBuffer` — no reload. A
    topology edit (`/doAgenda [{movb}]`); not written to the preset until save.
    """
    with _connect(ip, port) as h:
        h.move_block(path, src, dst)
    click.echo(f"path {path} block {src} -> slot {dst}")


@device.command(name="add-split")
@click.argument("path", type=int)
@click.argument("block", type=int)
@_device_option
@_locked("editbuffer", verb="add-split")
def device_add_split(path: int, block: int, ip: str, port: int) -> None:
    """Split a block onto a NEW parallel lane in the live chain (PATH BLOCK).

    Synthesized topology (the Stadium app's drag-down-to-parallel): BLOCK (a
    `device blocks` lane-A grid slot, 1..11 on DSP PATH) moves to lane B (slot
    BLOCK+14), a split node is inserted at BLOCK and a join at BLOCK+1, and the
    lane-A blocks after it shift right to make room. A `/doAgenda` transaction
    (`movb`+`setm`+`spld`+`jono`); the device applies it in place and echoes
    `/setEditBuffer` — no reload. HW-validated 2026-11-22.

    Builds the FIRST parallel section on a series chain: refused if BLOCK is not
    a lane-A block in 1..11, if there is no block there, if lane B already
    carries a parallel section (slots 15..26 occupied), or if shifting the later
    blocks would reach the output. Re-reads to confirm the device applied it.
    Volatile until you save; `device to-hsp`/`copy` round-trip the synthesized
    split (verified byte-exact and semantically, just like a factory split).
    """
    with _connect(ip, port) as h:
        h.add_split(path, block)
    click.echo(f"path {path} block {block} -> split onto a parallel lane")


@device.command(name="remove-block")
@click.argument("path", type=int)
@click.argument("block", type=int)
@_device_option
@_locked("editbuffer", verb="remove-block")
def device_remove_block(path: int, block: int, ip: str, port: int) -> None:
    """Remove a block from the live signal chain (PATH BLOCK).

    BLOCK is a `device blocks` grid slot on DSP PATH. The device has no working
    `clrb` op (HW-disproven on fw 1.4.1); removal is a `/ModelSet` of the slot
    to the Null model, which DROPS the block, leaving a HOLE — nothing else
    shifts (matching the offline `remove-block` verb and the hardware). Reads
    the live buffer and refuses the fixed I/O slots (0/13/14/27), an empty slot,
    and a routing/endpoint node (split/join/…) — nulling a split node would
    orphan its parallel lane. Volatile until you save; `device to-hsp`/`copy`
    round-trip the result.
    """
    with _connect(ip, port) as h:
        h.remove_block(path, block)
    click.echo(f"path {path} block {block} -> removed (slot left empty)")


@device.command(name="reorder")
@click.argument("setlist")
@click.argument("target")
@click.option("--to", "to_index", type=int, required=True,
              help="Destination POSITION (posi, 0-based) the item lands on — a setlist has 128 (0..127), gaps included.")
@_device_option
@_locked("library", verb="reorder")
def device_reorder(setlist: str, target: str, to_index: int,
                   ip: str, port: int) -> None:
    """Move a preset to a new position within a setlist (`/ReorderContainerContent`).

    SETLIST is a setlist display name (e.g. `throwaway`) or a literal
    container cid; TARGET is a preset display name or a literal cid within
    that setlist. Pass `setlists` as SETLIST to instead reorder the top-level
    setlist list itself (TARGET is then a setlist name/cid) — a real setlist
    literally named "setlists" must be addressed by its container cid.

    Numeric arguments are cid-first: an all-digits TARGET/SETLIST is always
    parsed as a cid, never a display name. If an item is display-named that
    digit string, the cid reading wins with a stderr warning when the cid
    resolves in the container, and the command errors (naming the item's
    real cid) when it doesn't.

    --to is the destination POSITION (posi) the item lands on, not an index
    among the listed items: fw 1.4 setlists keep real gaps, so `--to 5` in a
    two-preset setlist is a valid empty position. Items between the old and
    new position shift one place (gaps shift with them). Bounds: a setlist
    0..127 (fw 1.4+). Older firmware, the pool (-2) and the setlists
    root keep --to as an index bounded by the current length; a setlist
    reorder is refused when the firmware version can't be read.

    This is a direct, immediate DEVICE-side write. For the ordinary
    name-addressed form of the same move, prefer `device move <name> --in
    <setlist> --to <N>`; this verb is the cid-first / container-level escape
    hatch (reordering the setlist list itself, or an item whose display name
    is ambiguous).
    """
    from helixgen.device import reorder as R

    try:
        with _connect(ip, port) as h:
            res = R.reorder_setlist_item(h, setlist, target, to_index)
    except ValueError as e:
        raise click.ClickException(str(e)) from e
    for w in res.get("warnings", []):
        click.echo(f"warning: {w}", err=True)
    click.echo(f"moved cid {res['moved_cid']} to position {res['new_pos']} "
               f"in {setlist!r} ({len(res['items'])} item(s) now listed)")


@device.command(name="pull")
@click.argument("cid", type=int)
@click.argument("outfile", type=click.Path(dir_okay=False, path_type=Path))
@_device_option
@_reads("library")
def device_pull(cid: int, outfile: Path, ip: str, port: int) -> None:
    """Save a preset's raw content blob (a .sbe backup) without activating it.

    Reads via the non-activating ``/GetContentData`` — the device's live tone is
    never disturbed.
    """
    with _connect(ip, port) as h:
        blob = h.get_content(cid)
    outfile.write_bytes(blob)
    click.echo(f"wrote {len(blob)} bytes to {outfile}")


#: `device to-hsp` reads the device only when SOURCE is a cid; with a local
#: .sbe path it is wholly offline, so the generic read-session note would
#: promise a failure that cannot happen.
_TO_HSP_LOCK_NOTE = (
    "LOCKS: offline when SOURCE is a .sbe path — takes no device lease and "
    "ignores $HELIXGEN_LOCK_TOKEN. When SOURCE is a CID it reads the device, "
    "and then a $HELIXGEN_LOCK_TOKEN that no longer opens a live lease over "
    "the 'library' scope FAILS the verb instead of handing back a preset "
    "someone else may have overwritten (#97); re-take a lease (`helixgen "
    "device lock --scope all --pid $PPID`) or `unset HELIXGEN_LOCK_TOKEN` to "
    "read unlocked."
)


#: A source that looks like a device CID: ASCII digits only. ``str.isdigit()``
#: is True for superscripts and other Unicode digit forms that ``int()`` then
#: rejects with a traceback (or, worse, silently accepts — the Arabic-Indic
#: digits "\u0664\u0662" parse as 42).
_CID_RE = re.compile(r"^[0-9]+$")


def _is_cid_source(source) -> bool:
    """True when a `device to-hsp` SOURCE addresses a device CID rather than a
    local file.

    A file whose name happens to be all digits is genuinely ambiguous; that is
    refused rather than guessed (see :func:`device_to_hsp`), so the rule here
    stays purely syntactic and the two call sites — the lock decorator and the
    verb body — can never disagree about which mode the verb is in.
    """
    return isinstance(source, str) and bool(_CID_RE.match(source))


def _preset_name_for_cid(h, cid: int):
    """The device's own name for a preset cid, or ``None``.

    The name is NOT in the content blob — it lives in the containing setlist
    entry — so it has to be read separately. The POOL is searched first, then
    FACTORY (a factory cid is absent from the pool listing, and returning
    ``None`` there would hand back an unnamed .hsp with no explanation). A
    listing that fails outright is reported, not swallowed: the caller can
    still proceed with --name, but silence would look like "this preset has no
    name".
    """
    from helixgen.device import Container

    for container in (int(Container.POOL), int(Container.FACTORY)):
        try:
            listing = h.list_presets(container)
        except Exception as e:  # noqa: BLE001
            click.echo(f"warning: could not read the preset listing for the "
                       f"name of cid {cid}: {e}", err=True)
            return None
        for meta in listing:
            if meta.get("cid_") == cid:
                return meta.get("name") or None
    click.echo(f"warning: cid {cid} is in neither the pool nor the factory "
               f"listing, so its name is unknown; pass --name to set one.",
               err=True)
    return None


@device.command(name="to-hsp")
@click.argument("source")
@click.option("-o", "--out", "outfile", required=True,
              type=click.Path(dir_okay=False, path_type=Path),
              help="Where to write the .hsp.")
@click.option("--name", "preset_name", default=None,
              help="meta.name for the .hsp. Default: the device preset's name "
                   "(CID source) or the .sbe filename stem — device content "
                   "carries no preset name of its own.")
@click.option("--author", default=None, help="meta.author for the .hsp.")
@click.option("--library", "library_path", default=None,
              type=click.Path(file_okay=False, path_type=Path),
              help="Block library root (default ~/.helixgen/library). Supplies "
                   "the helixgen param-name vocabulary; for a model with no "
                   "library block the device's own param names are used.")
@click.option("--verify/--no-verify", default=True, show_default=True,
              help="Re-transcode the .hsp and report whether it reproduces the "
                   "source bytes exactly.")
@_device_option
@_reads("library",
        when=lambda kw: ("library",) if _is_cid_source(kw.get("source")) else (),
        note=_TO_HSP_LOCK_NOTE)
def device_to_hsp(source: str, outfile: Path, preset_name, author,
                  library_path, verify: bool, ip: str, port: int) -> None:
    """Convert device content (.sbe / `_sbepgsm`) into a helixgen .hsp.

    The reverse of `device install`: a preset authored on the hardware or in HX
    Edit becomes a real .hsp that `view`, `patch` and the surgical edit verbs
    all handle, and that `device install` pushes straight back.

    SOURCE is either a local .sbe path (wholly offline — no device, no lease)
    or a device CID (ASCII digits, read via the non-activating
    `/GetContentData` so the live tone is never disturbed). A local file whose
    name is all digits is ambiguous and is REFUSED rather than guessed — write
    `./42` for the file.

    Fidelity covers models, params, snapshots, footswitch/EXP assignments,
    Command Center commands, MIDI CC controller bindings, IR references, EVERY
    model slot of a dual-cab block (the B cab's own mic, level and EQ), and the
    full signal graph (dual-DSP, parallel splits, dual-amp).

    **Anything that cannot be carried is reported on stderr, one line per
    loss** — read those warnings. Silence means nothing was dropped.

    Not every stderr line is a loss, though: device state the rest of helixgen
    does not model is reported there too. One case exists today — a block or
    param whose plain value differs from the one its ACTIVE snapshot holds,
    which the hardware allows and this conversion carries verbatim, but which
    a later base-level `set-param`/`enable` will collapse.

    With --verify (the default) the .hsp is transcoded back and compared:
    content helixgen itself installed reproduces the device's own bytes
    EXACTLY. Otherwise the verify re-converts and reports which case it is --
    a FIXED POINT (the difference is canonicalization: `pm__` key order,
    `snps.si__` order, `cg__` id numbering, the `hist`/`selb`/`self`
    edit-buffer scratch keys; the tone is intact), or NOT a fixed point, which
    means re-installing would not reproduce the source and you should diff
    `helixgen view` of the two before trusting it.
    """
    from helixgen.device import untranscode
    from helixgen.library import Library, default_library_path

    if _is_cid_source(source):
        if Path(source).exists():
            raise click.ClickException(
                f"{source!r} is both a device CID and a local file; refusing to "
                f"guess. Write './{source}' for the file, or move it.")
        cid = int(source)
        with _connect(ip, port) as h:
            blob = h.get_content(cid)
            if preset_name is None:
                preset_name = _preset_name_for_cid(h, cid)
        origin = f"cid {cid}"
    else:
        path = Path(source)
        if path.is_dir():
            raise click.ClickException(f"{source}: is a directory, not a .sbe "
                                       f"file.")
        if not path.exists():
            raise click.ClickException(
                f"{source}: no such file, and not a device CID (a non-negative "
                f"integer). Pass a local .sbe path or a CID.")
        try:
            blob = path.read_bytes()
        except OSError as e:
            raise click.ClickException(f"{source}: {e}") from e
        if preset_name is None:
            preset_name = path.stem
        origin = str(path)

    library = Library(library_path or default_library_path())
    try:
        body = untranscode.sbe_bytes_to_hsp(blob, name=preset_name,
                                            library=library, author=author)
    except Exception as e:  # noqa: BLE001
        raise click.ClickException(f"{origin}: could not transcode: {e}") from e

    from helixgen.hsp import read_hsp, write_hsp

    write_hsp(outfile, body)
    click.echo(f"wrote {outfile} from {origin}")
    from helixgen import usbtaps
    if usbtaps.has_tap(read_hsp(outfile)) and not usbtaps.has_tap(body):
        click.echo("note: the written .hsp also carries USB taps (usb_taps "
                   "preference); verify below checks the conversion WITHOUT them.",
                   err=True)

    if not verify:
        return
    from helixgen.device import transcode as _transcode

    try:
        again = _transcode.hsp_to_sbepgsm(body)
    except Exception as e:  # noqa: BLE001
        click.echo(f"warning: could not re-transcode to verify: {e}", err=True)
        return
    if again == blob:
        click.echo("verify: byte-exact round trip")
        return
    # Not byte-exact. Say WHAT differs rather than asserting a cause we have
    # not checked: re-run the conversion on the re-transcoded content and see
    # whether it lands on the same .hsp. A fixed point means the difference is
    # canonicalization (serialization conventions, cg__ id numbering) and the
    # tone is intact; anything else is a real divergence the user must not be
    # told to ignore.
    try:
        again2 = untranscode.sbe_bytes_to_hsp(again, name=preset_name,
                                              library=library, author=author)
    except Exception as e:  # noqa: BLE001
        click.echo(f"warning: verify could not re-read the re-transcoded "
                   f"content: {e}", err=True)
        return
    if again2 == body:
        click.echo(
            f"verify: not byte-exact ({len(again)} vs {len(blob)} bytes), but a "
            f"FIXED POINT — converting the re-transcoded content yields this "
            f"same .hsp. The difference is canonicalization (device-side "
            f"serialization conventions, cg__ id numbering), not tone.",
            err=True)
    else:
        click.echo(
            f"verify: NOT a fixed point ({len(again)} vs {len(blob)} bytes) — "
            f"re-installing this .hsp would not reproduce the source content. "
            f"Read the warnings above for what could not be carried across, "
            f"and diff `helixgen view` of the two before trusting it.",
            err=True)


@device.command(name="save")
@click.argument("name")
@click.option("--setlist", default="user", show_default=True,
              help="Destination: " + _SETLIST_HELP)
@click.option("--pos", type=int, required=True, help="Destination slot (posi).")
@_device_option
@_locked("library", verb="save")
def device_save(name: str, setlist: str, pos: int, ip: str, port: int) -> None:
    """Save the device's CURRENT edit buffer as a new preset; prints the new CID.

    Mirrors the editor's "Save Preset As -> Save As New". The target slot must be
    empty (checked strictly — backlog #40 — so a listing timeout raises instead
    of reading as empty). Whatever preset/edits are live on the device are
    persisted. With a NAMED --setlist the preset content is saved into the
    POOL (lowest empty slot) and a REFERENCE is added to the setlist at
    --pos.
    """
    with _connect(ip, port) as h, h.mutating():
        # One subscription for the whole save — the strict emptiness check
        # below decides where to write AND authorizes the failed-write
        # cleanup to delete by (name, pos), so it must read a settled
        # container index rather than a lagging one (#38).
        kind, container, label = _resolve_setlist_dest(h, setlist)

        def _writer(cont, cpos):
            if kind == "pool" and h.find_by_pos(cont, cpos, strict=True) is not None:
                raise click.ClickException(
                    f"{label} slot {cpos} is not empty; refusing to overwrite")
            # both paths reach here with a known-empty posi (the pool
            # branch just checked strictly; the setlist branch saves into
            # a freshly computed lowest-empty pool posi), so a same-named
            # stub after a failed save is ours to clean up (#95)
            return h._raw.save_edit_buffer_to(cont, cpos, name,
                                              prechecked_empty=True)

        new_cid, pool_pos, ref_cid = _install_via_dest(
            h, kind, container, label, pos, _writer)
    if new_cid is None:
        raise click.ClickException(f"failed to save edit buffer to {setlist} slot {pos}")
    where = (f"pool slot {pool_pos}, referenced into setlist {label!r} at {pos}"
             if kind == "setlist" else f"{label} slot {pos}")
    click.echo(f"saved edit buffer as cid {new_cid} ({name!r}) in {where}")


@device.command(name="list-irs")
@click.option("--json", "as_json", is_flag=True, default=False,
              help="Emit as JSON; each entry also carries `file` = the IR's "
                   "on-device .wav basename (what `device pull-ir` takes).")
@_device_option
@_reads("irs")
def device_list_irs(as_json: bool, ip: str, port: int) -> None:
    """List the impulse responses on the device (name + hash).

    --json additionally resolves each IR's on-device FILE basename (`file`,
    via /IrPathForHashGet) — the file keeps its original upload basename
    even after a `device rename-ir` (which changes only the display name),
    so `file` is what `device pull-ir` needs.

    The listing is read strictly: a dropped or truncated reply errors rather
    than printing as "no IRs". The device's -11 listing cache is never
    invalidated by watched-dir IR imports (hardware-observed 2026-07-27) —
    only an RPC content write refreshes it. helixgen's `push-ir` nudges the
    cache after registering, so an IR pushed by helixgen must appear; an IR
    imported by another client may stay unlisted until some content write.
    The point lookup (/IrPathForHashGet) remains the authority on presence.
    """
    HelixClient, HelixError = _client()

    try:
        with HelixClient(ip, port) as h:
            # strict: a dropped/undecodable -11 reply must not print as "no
            # IRs on the device" (#38 Task 4).
            irs = h.list_irs(strict=True)
            if as_json:
                lookup = getattr(h, "ir_path_for_hash", None)
                for m in irs:
                    path = None
                    if callable(lookup):
                        try:
                            path = lookup(m.get("hash", ""))
                        except HelixError:
                            path = None
                    m["file"] = path.rsplit("/", 1)[-1] if path else None
    except HelixError as e:
        raise click.ClickException(str(e)) from e
    except OSError as e:
        raise click.ClickException(str(e)) from e
    if as_json:
        click.echo(json.dumps(irs, indent=2))
        return
    for m in irs:
        click.echo(f"{m.get('hash','')}  {'stereo' if not m.get('mono') else 'mono'}  {m.get('name','?')}")


@device.command(name="delete-ir")
@click.argument("name_or_hash")
@click.option("--yes", is_flag=True, default=False, help="Skip the confirmation prompt.")
@click.option("--force", is_flag=True, default=False,
              help="Delete even if on-device presets still reference this IR "
                   "(they will show a silent cab), or if a preset can't be "
                   "read to check. Without it, delete-ir refuses while any "
                   "on-device tone uses the IR — remove those tones first.")
@click.option("--force-wedge", is_flag=True, default=False,
              help="If a 32-hex hash isn't in the IR registry but its file "
                   "still resolves on the device (the delete->quick-reimport "
                   "wedge), remove the orphaned file. Do NOT use on an IR you "
                   "just imported — its listing may merely be lagging (a "
                   "helixgen push-ir import is nudged into the listing; only "
                   "imports by other clients lag).")
@_device_option
@_locked("irs", verb="delete-ir")
def device_delete_ir(name_or_hash: str, yes: bool, force: bool,
                     force_wedge: bool, ip: str, port: int) -> None:
    """Delete one user IR from the device, by name or 32-hex hash.

    Removes the IR's registry entry (container -11) AND its backing .wav on
    the device (best-effort). Refuses (unless ``--force``) while on-device
    presets still reference the IR — those would show a silent cab. See
    ``ir-prune`` to clean up ALL unreferenced IRs at once.
    """
    from helixgen.device import maintenance as mt
    from helixgen.libraryui.session import _default_ir_usage

    if not yes:
        click.confirm(
            f"Delete IR {name_or_hash!r} from the device?", abort=True)
    try:
        with _connect(ip, port) as h:
            if not force:
                u = _default_ir_usage(h, name_or_hash, [])
                tones, indet = u.get("tones") or [], u.get("indeterminate") or []
                if tones or indet:
                    parts = []
                    if tones:
                        parts.append(
                            f"{len(tones)} preset(s) reference it ("
                            + ", ".join(str(t.get("name") or t.get("cid"))
                                        for t in tones)
                            + ")")
                    if indet:
                        parts.append(f"{len(indet)} preset(s) couldn't be read "
                                     "to check")
                    raise click.ClickException(
                        f"IR {name_or_hash!r} is still in use: "
                        + "; ".join(parts)
                        + ". Remove those tones first, or pass --force.")
            res = mt.delete_device_ir(h, name_or_hash, ip=ip,
                                      force_wedge=force_wedge)
    except ValueError as e:
        raise click.ClickException(str(e)) from e
    if not res["ok"]:
        raise click.ClickException(f"failed to delete IR {name_or_hash!r}")
    if res.get("cid") is None:
        click.echo(f"removed orphaned IR file for {res['name']!r} "
                   f"({res['hash']}) — it had no registry entry (wedged)")
    else:
        click.echo(f"deleted IR {res['name']!r} ({res['hash']})"
                   + ("" if res["file_removed"] else
                      "  (warning: its .wav lingers on the device filesystem)"))


@device.command(name="rename-ir")
@click.argument("name_or_hash")
@click.argument("new_name")
@_device_option
@_locked("irs", verb="rename-ir")
def device_rename_ir(name_or_hash: str, new_name: str, ip: str, port: int) -> None:
    """Rename a user IR on the device (match by name or 32-hex hash).

    Renaming changes only the display name — the IR's hash (which presets
    reference) is untouched, so nothing breaks.
    """
    from helixgen.device import maintenance as mt

    try:
        with _connect(ip, port) as h:
            target = mt.resolve_device_ir_live(h, name_or_hash)
            ok = h.rename(target["cid_"], new_name)
    except ValueError as e:
        raise click.ClickException(str(e)) from e
    if not ok:
        raise click.ClickException(f"failed to rename IR {name_or_hash!r}")
    click.echo(f"renamed IR {target.get('name')!r} -> {new_name!r}")


@device.command(name="ir-prune")
@click.option("--yes", is_flag=True, default=False,
              help="Actually delete (default is a dry-run report).")
@click.option("--force", is_flag=True, default=False,
              help="Also delete IRs referenced only by local off-device .hsp files.")
@click.option("--ignore-warnings", "ignore_warnings", is_flag=True, default=False,
              help="Proceed even if some local tones' IR references can't be "
                   "verified (missing/unreadable .hsp).")
@click.option("--only", default=None, metavar="NAME_OR_HASH",
              help="Restrict deletion to this one IR.")
@click.option("--json", "as_json", is_flag=True, default=False,
              help="Emit the result dict as JSON.")
@_device_option
@_locked("irs", verb="ir-prune", note=_IR_PRUNE_LOCK_NOTE,
         when=lambda kw: ("irs",) if kw.get("yes") else ())
def device_ir_prune(yes: bool, force: bool, ignore_warnings: bool,
                    only: str | None, as_json: bool,
                    ip: str, port: int) -> None:
    """Delete device IRs that no preset references any more (DRY-RUN by default).

    Diffs the device's user IRs against every IR hash referenced by the
    presets on the device (non-activating content reads across the pool),
    by the live edit buffer, and by your local tone-library sources (.hsp
    files, and the .sbe device-content blobs `device push` records). IRs
    referenced on the device are never touched; IRs referenced only by a
    local off-device tone are "protected" (need --force). Local tones whose
    recorded source can't be read are surfaced as warnings, and executing over
    warnings needs --ignore-warnings (a separate consent from --force).
    Nothing is deleted without --yes, and the plan is re-scanned and
    re-verified immediately before any delete (a disagreement aborts with
    nothing deleted).
    """
    _, HelixError = _client()
    from helixgen.device import maintenance as mt

    try:
        res = mt.ir_prune(ip=ip, port=port, execute=yes, force=force,
                          ignore_warnings=ignore_warnings, only=only)
    except (HelixError, ValueError) as e:
        raise click.ClickException(str(e)) from e
    except OSError as e:
        raise click.ClickException(str(e)) from e
    if as_json:
        click.echo(json.dumps(res, indent=2))
        return
    for w in res.get("warnings", []):
        click.echo(f"warning: {w}", err=True)
    click.echo(f"device IRs: {res['device_irs']}  "
               f"referenced: {len(res['referenced'])}  "
               f"protected: {len(res['protected'])}  "
               f"orphans: {len(res['orphans'])}")
    for m in res["protected"]:
        click.echo(f"  protected  {m.get('hash')}  {m.get('name')}  "
                   f"(local: {', '.join(m.get('local_tones', []))})")
    for m in res["orphans"]:
        click.echo(f"  orphan     {m.get('hash')}  {m.get('name')}")
    if res["dry_run"]:
        if res["orphans"] or (force and res["protected"]):
            click.echo("dry-run: nothing deleted — re-run with --yes to delete"
                       + (" (add --force for protected IRs)"
                          if res["protected"] and not force else ""))
        else:
            click.echo("dry-run: nothing to prune")
    else:
        for m in res["deleted"]:
            click.echo(f"  deleted    {m.get('hash')}  {m.get('name')}")
        click.echo(f"deleted {len(res['deleted'])} IR(s)")
    for e in res["errors"]:
        click.echo(f"error: {e}", err=True)
    if not res["ok"]:
        raise click.ClickException("ir-prune finished with errors (see above)")


@device.command(name="set-info")
@click.argument("cids", nargs=-1, type=int, required=True)
@click.option("--color", default=None,
              help="Preset color: a name (auto, white, red, dark orange, light "
                   "orange, yellow, green, turquoise, blue, violet, pink, off) "
                   "or a raw index 0-11.")
@click.option("--notes", default=None, help="Preset notes text (Preset Info panel).")
@_device_option
@_locked("library", verb="set-info")
def device_set_info(cids: tuple[int, ...], color: str | None, notes: str | None,
                    ip: str, port: int) -> None:
    """Set preset color and/or notes on one or more CIDs (batch-capable).

    Color is a content attr; notes are written via a non-activating content
    round-trip — the device's live tone is never disturbed.
    """
    HelixClient, HelixError = _client()
    from helixgen.device import maintenance as mt

    if color is None and notes is None:
        raise click.ClickException("give --color and/or --notes")
    if color is not None:
        try:
            mt.color_index(color)  # validate once, before touching any preset
        except ValueError as e:
            raise click.ClickException(str(e)) from e
    failures = []
    try:
        with HelixClient(ip, port) as h:
            for cid in cids:
                try:
                    out = mt.set_preset_info(h, cid, color=color, notes=notes)
                except HelixError as e:
                    failures.append(cid)
                    click.echo(f"cid {cid}: FAILED ({e})", err=True)
                    continue
                bits = ", ".join(f"{k}={'ok' if v else 'FAILED'}"
                                 for k, v in out.items())
                click.echo(f"cid {cid}: {bits}")
                if not all(out.values()):
                    failures.append(cid)
    except (HelixError, ValueError) as e:
        raise click.ClickException(str(e)) from e
    except OSError as e:
        raise click.ClickException(str(e)) from e
    if failures:
        raise click.ClickException(
            f"{len(failures)} of {len(cids)} preset(s) failed: "
            + ", ".join(str(c) for c in failures))


@device.command(name="push-ir")
@click.argument("wav", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@_ip_option
@_locked("irs", verb="push-ir")
def device_push_ir(wav: Path, ip: str) -> None:
    """Import an impulse-response .wav onto the device — instantly, like the editor.

    Two things make an external upload behave exactly like the editor's own
    import: (1) subscribing to the device's 2001 change stream activates its
    watched-directory monitor, so the file registers in ~0.1-1 s instead of on
    the device's slow ~15-20 min scan; (2) the uploaded IR embeds a ``HASH``
    chunk holding helixgen's ``irhash`` (as the editor's file does), so the
    device registers it under exactly that hash and the preset resolves.

    After registration the new IR is nudged into the device's -11 listing
    cache (a no-op same-name rename) — a watched-dir import never invalidates
    that cache on its own, so without the nudge `list-irs`/`rename-ir`/
    `delete-ir` would miss the IR indefinitely. An "already on device" answer
    is verified against a nudged listing: a wedged orphan file (#93) is
    removed and re-imported instead of being reported as already present.
    The wedge verdict needs a confirmed listing refresh — an empty or failed
    listing (or a nudge that didn't confirm) keeps the trusting "already"
    answer; `delete-ir --force-wedge` is the sure clear then.

    Firmware 1.4 caps the device IR list at 2048 files: a fresh import onto
    a full device is refused before uploading (free space with `ir-prune` /
    `delete-ir`). `device copy` / `install --auto-irs` refuse a whole batch
    that would overflow, naming how many more fit.
    """
    # sftp path needs a real address even when --no-lock skipped the
    # _locked wrapper's resolution (#74; HelixSFTP(None) would try
    # localhost).
    ip = ip or _resolve_ip_or_fail()
    _, HelixError = _client()
    from helixgen.device import sftp as _sftp

    try:
        res = _sftp.push_ir(ip, str(wav))
    except HelixError as e:
        raise click.ClickException(str(e)) from e
    if not res.get("ok"):
        raise click.ClickException(f"upload of {wav.name} failed")
    hh = res.get("helixgen_hash")
    dh = res.get("device_hash")
    if res.get("already"):
        click.echo(f"already on device: {res['name']} ({hh})")
    elif res.get("registered") and res.get("hash_match"):
        click.echo(f"imported + registered instantly: {res['name']} ({hh})")
    elif res.get("registered"):
        click.echo(f"registered {res['name']} but under {dh}, not the expected "
                   f"{hh} — the preset may not resolve this IR", err=True)
    else:
        click.echo(f"uploaded {res['name']} ({hh}) — {res.get('note')}", err=True)


# --- the file-copy model: copy / rm / move (2026-09-09 design) -------------

@device.command(name="copy")
@click.argument("hsp_file", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--to", "setlist", default=None,
              help="Destination setlist NAME (case-insensitive). Omit to put "
                   "the preset in the POOL with no setlist reference.")
@click.option("--pos", type=int, default=None,
              help="Reference position in the setlist. Omitted = append. An "
                   "OCCUPIED position is REFUSED, not insert-shifted (#69) — "
                   "copy, then `device move`.")
@click.option("--no-irs", is_flag=True, default=False,
              help="Skip IR upload. By default a copy uploads every IR the "
                   "tone references, because a copy that leaves a cab reading "
                   "'No Model' is a broken copy.")
@click.option("--cid", type=int, default=None,
              help="Disambiguate a duplicate preset NAME by content id.")
@click.option("--json", "as_json", is_flag=True, default=False)
@_device_option
@_locked("library", "irs", verb="copy")
def device_copy(hsp_file: Path, setlist, pos, no_irs, cid, as_json, ip, port):
    """Copy an authored .hsp onto the device. Upserts by the file's meta.name.

    If a preset of that name is already in the target, its content is UPDATED
    IN PLACE (a non-activating write — the player's live tone is undisturbed).
    Otherwise the tone is installed into the pool and referenced at --pos.
    So re-copying an edited .hsp is how you push a revision: there is no
    separate update verb.

    Transcodes the .hsp into the device's native format — any block chain,
    full fidelity, no template (dual-amp, parallel splits, snapshots,
    footswitch/EXP all synthesized). IRs upload by default; --no-irs opts out.

    Identity is the display NAME. Device names are not unique: an ambiguous
    name is an ERROR listing the competing cids, never a guess — pass --cid.
    MUTATES the device. EXPERIMENTAL.
    """
    from helixgen.device import copy as _copy
    try:
        with _connect(ip, port) as h:
            res = _copy.copy_tone(h, hsp_file, setlist=setlist, pos=pos,
                                  with_irs=not no_irs, cid=cid)
    except _copy.AmbiguousName as e:
        raise click.ClickException(str(e)) from e
    except ValueError as e:
        raise click.ClickException(str(e)) from e
    if as_json:
        click.echo(json.dumps(res, indent=2))
    else:
        where = f" in {res['setlist']!r}" if res.get("setlist") else " in the pool"
        click.echo(f"{res['action']} {res['name']!r} (cid {res['cid']}){where}")
        for err in res.get("errors") or []:
            click.echo(f"  ! {err}", err=True)
    if not res.get("ok"):
        raise SystemExit(1)


@device.command(name="rm")
@click.argument("name")
@click.option("--from", "setlist", required=True,
              help="Setlist to drop the reference from (case-insensitive).")
@click.option("--also-pool", is_flag=True, default=False,
              help="Also delete the POOL preset. Refused when another setlist "
                   "still references it — this never orphans.")
@click.option("--cid", type=int, default=None,
              help="Disambiguate a duplicate preset NAME by content id.")
@click.option("--yes", is_flag=True, default=False, help="Skip confirmation.")
@click.option("--json", "as_json", is_flag=True, default=False)
@_device_option
@_locked("library", verb="rm")
def device_rm(name, setlist, also_pool, cid, yes, as_json, ip, port):
    """Take a preset out of a setlist. The pool preset survives by default.

    Drops the setlist's REFERENCE. The pooled content stays — and stays
    available to every other setlist that references it — unless --also-pool.
    MUTATES the device. EXPERIMENTAL.
    """
    from helixgen.device import copy as _copy
    if also_pool and not yes:
        click.confirm(f"delete pool preset {name!r} outright?", abort=True)
    try:
        with _connect(ip, port) as h:
            res = _copy.remove_tone(h, name, setlist=setlist,
                                    also_pool=also_pool, cid=cid)
    except _copy.AmbiguousName as e:
        raise click.ClickException(str(e)) from e
    except ValueError as e:
        raise click.ClickException(str(e)) from e
    if as_json:
        click.echo(json.dumps(res, indent=2))
    else:
        click.echo(f"removed {res['name']!r} from {setlist!r}"
                   + (" (pool preset deleted)" if res.get("removed_pool") else ""))
        for err in res.get("errors") or []:
            click.echo(f"  ! {err}", err=True)
    if not res.get("ok"):
        raise SystemExit(1)


@device.command(name="move")
@click.argument("name")
@click.option("--in", "setlist", required=True,
              help="Setlist to reorder within (case-insensitive).")
@click.option("--to", "to", type=int, required=True,
              help="Destination POSITION (posi, 0..127) in the setlist — gaps count; items in between shift one place.")
@click.option("--cid", type=int, default=None,
              help="Disambiguate a duplicate preset NAME by content id.")
@click.option("--json", "as_json", is_flag=True, default=False)
@_device_option
@_locked("library", verb="move")
def device_move(name, setlist, to, cid, as_json, ip, port):
    """Reposition a preset within a setlist's order.

    A DEVICE-side reorder: it takes effect immediately and there is nothing
    local to update afterwards. MUTATES the device. EXPERIMENTAL.
    """
    from helixgen.device import copy as _copy
    try:
        with _connect(ip, port) as h:
            res = _copy.move_tone(h, name, setlist=setlist, to=to, cid=cid)
    except _copy.AmbiguousName as e:
        raise click.ClickException(str(e)) from e
    except ValueError as e:
        raise click.ClickException(str(e)) from e
    if as_json:
        click.echo(json.dumps(res, indent=2))
    else:
        click.echo(f"moved {res['name']!r} {res.get('from')} -> {res.get('to')}"
                   f" in {setlist!r}")
    if not res.get("ok"):
        raise SystemExit(1)


@device.command(name="decode")
@click.argument("source", type=click.Path(allow_dash=True, dir_okay=False,
                                          path_type=Path))
@click.option("--indent", type=int, default=2, show_default=True)
def device_decode(source: Path, indent: int) -> None:
    """Print a .sbe content blob as native JSON. Wholly OFFLINE.

    Renders the device's own content structure (4CC keys) losslessly — no
    transcoder, so nothing is dropped the way `device to-hsp` reports any state
    it cannot carry. This is what `device backup` wires as git's textconv
    driver, so a photograph diffs as readable JSON instead of binary.
    Reads stdin when SOURCE is '-'.
    """
    from helixgen.device import content as _content
    blob = (sys.stdin.buffer.read() if str(source) == "-"
            else Path(source).read_bytes())
    try:
        doc = _content.decode_any(blob)
    except Exception as e:  # noqa: BLE001 - a bad blob is a user error here
        raise click.ClickException(f"not a device content blob: {e}") from e
    click.echo(json.dumps(doc, indent=indent, sort_keys=True, default=repr))


@device.command(name="pull-ir")
@click.argument("filename")
@click.argument("outfile", type=click.Path(dir_okay=False, path_type=Path))
@_ip_option
@_reads("irs")
def device_pull_ir(filename: str, outfile: Path, ip: str) -> None:
    """Download an IR .wav from the device by its on-device FILE basename.

    FILENAME is the exact `.wav` basename in the device's ir/ directory —
    discover it with `device list-irs --json` (the `file` field). The file
    keeps the basename it was originally uploaded/imported with:
    `device rename-ir` changes only the DISPLAY name (validated live), so a
    renamed IR still downloads under its original basename. EXPERIMENTAL.
    """
    ip = ip or _resolve_ip_or_fail()  # sftp path needs a real address (#74)
    _, HelixError = _client()
    from helixgen.device import sftp as _sftp

    try:
        with _sftp.HelixSFTP(ip) as s:
            s.download_ir(filename, str(outfile))
    except HelixError as e:
        raise click.ClickException(str(e)) from e
    click.echo(f"downloaded {filename} -> {outfile}")


@device.group(name="setlist")
def device_setlist() -> None:
    """Manage the DEVICE's setlists (create / rename / delete / duplicate),
    and list what they reference.

    Membership and order are device state (2026-09-09 file-copy design) —
    there is no local manifest. Put a preset into a setlist with
    `device copy <tone.hsp> --to <setlist>`, take one out with `device rm`,
    and reposition one with `device move`.
    """


@device_setlist.command(name="list")
@click.argument("setlist", required=False)
@click.option("--json", "as_json", is_flag=True, default=False)
@_device_option
@_reads("library")
def device_setlist_list(setlist, as_json: bool, ip: str, port: int) -> None:
    """List the device's setlists and the presets they reference, IN ORDER.

    Reads the DEVICE. Membership and order are device state (2026-09-09
    design) — there is no local manifest to consult and nothing to keep in
    agreement. Read-only. With SETLIST, lists just that one.
    """
    from helixgen.device import Container
    from helixgen.device.client import Cctp
    with _connect(ip, port) as h:
        pool = {e.get("cid_"): e.get("name", "")
                for e in h.list_presets(Container.POOL, strict=True)}
        out = {}
        for sl in h.list_setlists(strict=True):
            nm = str(sl.get("name") or "")
            if setlist and nm.casefold() != setlist.casefold():
                continue
            refs = sorted(
                (m for m in h.list_container(sl.get("cid_"), strict=True)
                 if m.get("cctp") == Cctp.REFERENCE),
                key=lambda m: m.get("posi", 1 << 30))
            out[nm] = [pool.get(m.get("rcid")) for m in refs]
    if setlist and not out:
        raise click.ClickException(f"setlist {setlist!r} not found on the device")
    if as_json:
        click.echo(json.dumps(out, indent=2))
        return
    if not out:
        click.echo("(no setlists on the device)")
        return
    for nm, names in out.items():
        click.echo(f"{nm}  ({len(names)} preset{'s' if len(names) != 1 else ''})")
        for i, n in enumerate(names):
            click.echo(f"    {i}: {n}")


@device_setlist.command(name="create")
@click.argument("setlist")
@_device_option
@_locked("library", verb="setlist create")
def device_setlist_create_cmd(setlist: str, ip: str, port: int) -> None:
    """Create a new empty setlist ON THE DEVICE.

    Uses the device's own create command (/CreateContent under the setlists
    root) — no Stadium app needed. Errors if a setlist with that name already
    exists on the device.
    """
    with _connect(ip, port) as h:
        existing = h.resolve_setlist_cid(setlist)
        if existing is not None:
            raise click.ClickException(
                f"setlist {setlist!r} already exists on the device "
                f"(cid {existing})")
        cid = h.create_setlist(setlist)
    if cid is None:
        raise click.ClickException(f"device refused to create setlist {setlist!r}")
    click.echo(f"created setlist {setlist!r} on the device (cid {cid})")


@device_setlist.command(name="rename")
@click.argument("setlist")
@click.argument("new_name")
@_device_option
@_locked("library", verb="setlist rename")
def device_setlist_rename_cmd(setlist: str, new_name: str, ip: str, port: int) -> None:
    """Rename a setlist ON THE DEVICE."""
    with _connect(ip, port) as h:
        cid = h.resolve_setlist_cid(setlist)
        if cid is None:
            raise click.ClickException(
                f"setlist {setlist!r} not found on the device")
        if h.resolve_setlist_cid(new_name) is not None:
            raise click.ClickException(
                f"a setlist named {new_name!r} already exists on the device")
        ok = h.rename(cid, new_name)
    if not ok:
        raise click.ClickException(f"failed to rename setlist {setlist!r}")
    click.echo(f"renamed setlist {setlist!r} -> {new_name!r} (cid {cid})")


@device_setlist.command(name="delete")
@click.argument("setlist")
@click.option("--yes", is_flag=True, default=False, help="Skip the confirmation prompt.")
@_device_option
@_locked("library", verb="setlist delete")
def device_setlist_delete_cmd(setlist: str, yes: bool, ip: str, port: int) -> None:
    """Delete a setlist ON THE DEVICE. Its references die with it — the pool
    presets they pointed at are NEVER deleted (never-orphan).

    """
    with _connect(ip, port) as h:
        cid = h.resolve_setlist_cid(setlist)
        if cid is None:
            raise click.ClickException(
                f"setlist {setlist!r} not found on the device")
        if not yes:
            click.confirm(
                f"Delete setlist {setlist!r} (cid {cid}) from the device? "
                f"(its presets stay in the pool)", abort=True)
        ok = h.delete_setlist(cid)
    if not ok:
        raise click.ClickException(f"failed to delete setlist {setlist!r}")
    click.echo(f"deleted setlist {setlist!r} from the device — its pool "
               f"presets were not touched")


@device_setlist.command(name="duplicate")
@click.argument("src")
@click.argument("dst")
@_device_option
@_locked("library", verb="setlist duplicate")
def device_setlist_duplicate_cmd(src: str, dst: str, ip: str, port: int) -> None:
    """Duplicate a setlist ON THE DEVICE: copy SRC's references into DST.

    DST is created on the device if absent; if it exists it must be empty.
    References are pointers — the pool presets are shared, not copied.
    """
    with _connect(ip, port) as h:
        src_cid = h.resolve_setlist_cid(src)
        if src_cid is None:
            raise click.ClickException(f"setlist {src!r} not found on the device")
        dst_cid = h.resolve_setlist_cid(dst)
        created = False
        if dst_cid is None:
            dst_cid = h.create_setlist(dst)
            created = True
            if dst_cid is None:
                raise click.ClickException(
                    f"device refused to create setlist {dst!r}")
        copied = h.duplicate_setlist_refs(src_cid, dst_cid)
    click.echo(f"duplicated setlist {src!r} -> {dst!r} "
               f"({'created, ' if created else ''}{copied} reference(s) copied)")


@device_setlist.command(name="import-hss")
@click.argument("hss_file", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--list", "list_only", is_flag=True, default=False,
              help="List the bundle's contents only — offline, no device write.")
@click.option("--setlist", "setlist_name", default=None,
              help="Destination setlist name (default: the bundle's own name).")
@click.option("--dry-run", is_flag=True, default=False,
              help="Show what would be installed/created without writing to the device.")
@_device_option
@_locked(verb="setlist import-hss", when=lambda kw: () if (kw.get("list_only") or kw.get("dry_run")) else ("library",))
def device_setlist_import_hss(hss_file: Path, list_only: bool, setlist_name: str | None,
                              dry_run: bool, ip: str, port: int) -> None:
    """EXPERIMENTAL: import a `.hss` setlist-bundle export (backlog #31, READ side).

    A `.hss` is the Stadium app's "export setlist" file: a 24-byte header +
    gzip + tar of `manifest.json` + 128 fixed slot files. `--list` decodes it
    fully offline (no device needed) and prints each slot's filled/empty state,
    payload format, and preset name. Without `--list`, each filled slot is
    installed into the device POOL (non-activating) and referenced into a
    device setlist (created if absent) in the bundle's slot order — reusing the
    same install + setlist-create + reference primitives as `device install` /
    `device copy`.

    Both the container framing (header/gzip/tar/manifest/128-slot/empty-sentinel)
    and the FILLED-slot framing are pinned against real captured exports. A
    filled slot embeds the preset's `.hsp` (magic `rpshnosj` + JSON); it is
    transcoded to device content on the way in, STRICTLY (as `device copy`):
    a block whose model can't be resolved fails that slot with an error naming
    the model — never installed with the block silently dropped. Device
    content blobs (`_sbepgsm` / `/SetContentData`) are also accepted (detected
    by magic).

    Imported presets live only on the device: nothing local records them. To
    bring one into the library, pull it back with `device to-hsp <cid>`.
    `--dry-run` runs the same per-slot preflight (strict transcode included)
    and flags every slot the import would fail; if NO slot is importable the
    destination setlist is not created.

    NOT idempotent on retry: re-running after a partial failure installs and
    references the already-succeeded slots AGAIN (duplicate pool presets +
    references). After a partial failure, delete the setlist + the orphaned
    pool presets (or import into a fresh setlist) before retrying.
    """
    from helixgen.device import hss as hss_mod

    try:
        bundle = hss_mod.read_hss(hss_file)
    except hss_mod.HssFormatError as e:
        raise click.ClickException(str(e)) from e

    filled = bundle.filled_slots

    if list_only:
        _hss_print_listing(hss_file, bundle, filled, hss_mod)
        return

    target_setlist = setlist_name or bundle.name
    if not target_setlist:
        raise click.ClickException(
            "the bundle has no setlist name in its manifest; pass --setlist explicitly")

    if not filled:
        click.echo(f"no filled slots in {hss_file.name}; nothing to import")
        return

    if dry_run:
        _hss_print_dry_run(hss_file, target_setlist, filled, hss_mod)
        return

    try:
        with _connect(ip, port) as h:
            result = hss_mod.import_bundle(h, bundle, setlist=setlist_name)
    except ValueError as e:
        raise click.ClickException(str(e)) from e

    installed = result["installed"]
    errors = result["errors"]
    click.echo(f"imported {len(installed)}/{len(filled)} preset(s) from {hss_file.name} "
               f"into setlist {result['setlist']!r} "
               f"({'created, ' if result['created'] else ''}cid {result['cid']})")
    for w in result.get("warnings", []):
        click.echo(f"  warning: {w}", err=True)
    if errors:
        for e in errors:
            click.echo(f"  warning: {e}", err=True)
        raise click.ClickException(
            f"{len(errors)}/{len(filled)} preset(s) failed to import; see warnings above")


@device_setlist.command(name="export-hss")
@click.argument("setlist")
@click.argument("out_file", type=click.Path(dir_okay=False, path_type=Path))
@_device_option
@_reads("library")
def device_setlist_export_hss(setlist: str, out_file: Path, ip: str, port: int) -> None:
    """EXPERIMENTAL: export a DEVICE setlist to a `.hss` bundle (backlog #31).

    Reads the named device setlist's references (order + slot) and assembles a
    byte-faithful `.hss` — 24-byte header + gzip + tar of `manifest.json` + 128
    slot files — embedding each referenced preset's local `.hsp` (resolved by
    preset name via the tone library) verbatim, exactly as the Stadium app
    embeds a `.hsp` per preset. The output's header + decompressed tar are
    byte-identical to a real app export (only the compressed gzip stream
    differs — the app uses a non-zlib DEFLATE encoder).

    A referenced preset with NO local `.hsp` (device-born, or untracked by the
    tone library) is SKIPPED with a warning — helixgen has no device-content →
    `.hsp` converter, so a device-only preset can't be re-embedded (backlog #31
    residual). The `.hss` is still written with the presets that did resolve.
    """
    from helixgen.device import hss as hss_mod
    with _connect(ip, port) as h:
        result = hss_mod.export_setlist_to_hss(h, setlist)

    out_file.write_bytes(result["bytes"])
    click.echo(f"wrote {out_file} ({len(result['bytes'])} bytes) — "
               f"{len(result['embedded'])} preset(s) from setlist {setlist!r}")
    for name in result["embedded"]:
        click.echo(f"  embedded: {name}")
    for s in result["skipped"]:
        click.echo(f"  warning: skipped {s}", err=True)


@device.command(name="push")
@click.argument("infile", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.argument("name")
@click.option("--setlist", default="user", show_default=True,
              help="Destination: " + _SETLIST_HELP)
@click.option("--pos", type=int, required=True, help="Destination slot (posi); must be empty.")
@_device_option
@_locked("library", verb="push")
def device_push(infile: Path, name: str, setlist: str, pos: int, ip: str, port: int) -> None:
    """Install a local content file (.sbe backup) into a new preset slot.

    Restores a backup / clones a preset / installs authored content. The target
    slot must be empty (checked strictly — backlog #40 — so a listing timeout
    raises instead of reading as empty). With a NAMED --setlist the content
    lands in the POOL (lowest empty slot) and a REFERENCE is added to the
    setlist at --pos. The .sbe already IS device content, so it is written
    verbatim (no transcode). Nothing local records the push: the device is the
    record of what is on it, so re-photograph with `device backup` afterwards
    if you want it captured. NOTE `ir-prune` protects IRs referenced by the
    tone LIBRARY ($HELIXGEN_HOME/library/tones) — a .sbe pushed from elsewhere
    is not scanned, so its IRs are protected only while a device preset
    references them.
    """
    blob = infile.read_bytes()
    with _connect(ip, port) as h, h.mutating():
        # One subscription for the whole push — the strict emptiness check
        # below decides where to write AND is what passes
        # prechecked_empty=True, authorizing the failed-write cleanup to
        # delete by (name, pos); it must not be answered from a lagging
        # container index (#38).
        kind, container, label = _resolve_setlist_dest(h, setlist)

        def _writer(cont, cpos):
            if kind == "pool" and h.find_by_pos(cont, cpos, strict=True) is not None:
                raise click.ClickException(f"{label} slot {cpos} is not empty")
            # both paths reach here with a known-empty posi (the pool
            # branch just checked strictly; the setlist branch pushes into
            # a freshly computed lowest-empty pool posi), so a same-named
            # stub after a failed write is ours to clean up (#38).
            return h._raw.push_to_slot(cont, cpos, name, blob,
                                       prechecked_empty=True)

        new_cid, pool_pos, _ref = _install_via_dest(
            h, kind, container, label, pos, _writer)
    if new_cid is None:
        raise click.ClickException(f"failed to push {infile} into {setlist} slot {pos}")
    where = (f"pool slot {pool_pos}, referenced into setlist {label!r} at {pos}"
             if kind == "setlist" else f"{label} slot {pos}")
    click.echo(f"pushed {infile.name} as cid {new_cid} ({name!r}) in {where}")


@device.command(name="restore")
@click.option("--dir", "root", type=click.Path(file_okay=False, path_type=Path),
              default=None, help="Snapshot root (default $HELIXGEN_HOME/backup).")
@click.option("--serial", default=None,
              help="Which device snapshot to replay (default: the only one).")
@click.option("--from", "git_ref", default=None,
              help="Replay the snapshot as of a git ref (e.g. HEAD~3). "
                   "Requires the snapshot root to be inside a git repo.")
@click.option("--setlist", default=None,
              help="Restore only this setlist's membership and order.")
@click.option("--prune", is_flag=True, default=False,
              help="ALSO DELETE device presets absent from the snapshot. "
                   "Destructive and irreversible on the device.")
@click.option("--dry-run", is_flag=True, default=False,
              help="Print the plan and exit without touching the device.")
@click.option("--yes", is_flag=True, default=False, help="Skip confirmation.")
@click.option("--json", "as_json", is_flag=True, default=False)
@_device_option
@_locked("library", "irs", verb="restore",
         when=lambda kw: () if kw.get("dry_run") else ("library", "irs"),
         note="A --dry-run takes NO lease and only reads the device.")
def device_restore(root, serial, git_ref, setlist, prune, dry_run, yes,
                   as_json, ip, port):
    """Replay a device photograph onto the hardware.

    Pool content first, then setlist membership: each reference goes back at
    its RECORDED position (gaps preserved; a pre-position backup restores
    compact, 0..n-1; a gapped backup is refused on firmware < 1.4). A
    misplaced reference is moved ADD-FIRST — re-added at its position, then
    the old one removed — so a failed step never leaves the preset absent;
    swaps park one reference at a free position. A position held by a
    preset the backup does not have there is reported, never overwritten,
    unless --prune removes that reference. Additive-and-update by default:
    it creates what is missing and updates what differs, and never deletes
    a preset (without --prune the only references removed are the old
    copies of ones just re-added).

    --prune ALSO deletes device presets the snapshot does not have. That is
    the one genuinely destructive path here and it has no undo on the device
    — always run --dry-run and show the user the plan first.

    Restores from the device's own bytes, so nothing passes through a
    transcoder. MUTATES the device (except --dry-run). EXPERIMENTAL.
    """
    from helixgen.device import snapshot as _snap

    root = Path(root) if root else _snapshot_root()
    tmp = None
    if git_ref:
        root, tmp = _snapshot_at_ref(root, git_ref)
    try:
        with _connect(ip, port) as h:
            plan = _snap.plan_restore(h, root, serial=serial, setlist=setlist,
                                      prune=prune)
            if as_json and dry_run:
                click.echo(json.dumps(plan, indent=2))
            else:
                for line in plan["summary"]:
                    click.echo(f"  {line}")
                for err in plan["errors"]:
                    click.echo(f"  ! {err}", err=True)
            if plan["errors"] and not plan["ops"]:
                raise SystemExit(1)
            if dry_run:
                click.echo(f"{len(plan['ops'])} op(s) planned (dry run)")
                return
            deletes = [o for o in plan["ops"] if "delete" in o["op"]]
            if deletes and not yes:
                click.confirm(f"{len(deletes)} preset(s) will be DELETED from "
                              f"the device. Proceed?", abort=True)
            res = _snap.apply_restore(h, plan)
    finally:
        if tmp is not None:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)
    if as_json:
        click.echo(json.dumps(res, indent=2))
    else:
        click.echo(f"applied {res['applied']} op(s)")
        for err in res["errors"]:
            click.echo(f"  ! {err}", err=True)
    if not res["ok"]:
        raise SystemExit(1)


@device.command(name="backup")
@click.option("--dir", "root", type=click.Path(file_okay=False, path_type=Path),
              default=None,
              help="Snapshot root (default $HELIXGEN_HOME/backup, "
                   "or $HELIXGEN_BACKUP).")
@click.option("--dry-run", is_flag=True, default=False,
              help="Compute and report what WOULD change; write nothing. This "
                   "is the diff against the live device.")
@click.option("--json", "as_json", is_flag=True, default=False)
@_device_option
@_reads("library", "irs")
def device_backup(root, dry_run: bool, as_json: bool, ip: str, port: int) -> None:
    """Photograph the device into <root>/<serial>/ — pool, setlists, IRs.

    Writes the device's OWN content bytes (pool/<Name>.sbe), each setlist's
    references with their positions (setlists/<Name>.json: [{name, posi}] —
    fw 1.4 setlists keep real gaps), the device's processed IRs, and
    device.json. `.sbe` rather than `.hsp` because it is the device's OWN bytes:
    a backup must restore exactly what was on the device, including state the
    `.hsp` model does not carry and blocks with no helixgen model, which
    `device to-hsp` reports and drops. `device decode` renders the bytes for
    git diffs.

    Unchanged files are not rewritten, so a re-run leaves a clean git status;
    presets no longer on the device are pruned from the tree — except after
    ANY failed read, when nothing is pruned (a preset that could not be
    fetched must not look deleted).

    IR collection cross-checks the -11 listing against every irhash actually
    referenced by a pulled preset, because that listing's cache goes stale
    (#38) and would silently under-collect; each pulled file's MD5 is verified
    against its hash. Read-only and NON-ACTIVATING. EXPERIMENTAL.
    """
    from helixgen.device import snapshot as _snap
    from datetime import datetime, timezone

    root = Path(root) if root else _snapshot_root()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with _connect(ip, port) as h:
        res = _snap.take(h, root, dry_run=dry_run, now=now)
    if as_json:
        click.echo(json.dumps(res, indent=2))
    else:
        for line in res["changed"]:
            click.echo(f"  {line}")
        verb = "would change" if dry_run else "wrote"
        click.echo(f"{verb} {len(res['changed'])} file(s) in {res['root']}")
        for m in res["irs"]["missing"]:
            click.echo(f"  ! IR {m['irhash']}: {m['reason']}", err=True)
        for err in res["errors"]:
            click.echo(f"  ! {err}", err=True)
    if res["errors"]:
        raise SystemExit(1)


@device.command(name="watch")
@click.option("--seconds", type=float, default=5.0, show_default=True,
              help="How long to watch the device's live event streams.")
@click.option("--filter", "filter_addr", multiple=True,
              help="Only show these OSC addresses (repeatable).")
@_device_option
@_reads("editbuffer")
def device_watch(seconds: float, filter_addr, ip: str, port: int) -> None:
    """Watch the device's live property/telemetry streams (ports 2001/2003)."""
    from helixgen.device.subscribe import HelixSubscriber
    _, HelixError = _client()

    flt = set(filter_addr) or None
    try:
        with HelixSubscriber(ip) as sub:
            for ev in sub.stream(duration=seconds, filter_addrs=flt):
                click.echo(f"{ev.port}  {ev.addr:<20} {ev.args}")
    except HelixError as e:
        raise click.ClickException(str(e)) from e
    except OSError as e:
        raise click.ClickException(str(e)) from e


@device.command(name="tuner")
@click.option("--seconds", type=float, default=15.0, show_default=True,
              help="How long to run the tuner (streams live pitch).")
@click.option("--json", "as_json", is_flag=True, default=False,
              help="Emit one JSON reading per line instead of a live display.")
@_device_option
@_reads("editbuffer")
def device_tuner(seconds: float, as_json: bool, ip: str, port: int) -> None:
    """Live network tuner — reads the device's always-on pitch detector.

    Subscribes to the 2003 telemetry stream and decodes the pitch readout (no
    Stadium app, and no need to engage the hardware tuner — the detector is
    always live). Play a note and watch the note/cents update. Ctrl-C to stop.

    Reachability is preflighted (one cheap TCP probe of the --port control
    port) so an unreachable device fails fast with a clear error instead of
    streaming silence for the whole window (the telemetry SUB socket
    connects lazily and cannot tell a dead host from a quiet one).
    """
    from helixgen.device.subscribe import HelixSubscriber
    _, HelixError = _client()
    from helixgen.device import tuner as T

    ip = _resolve_ip_or_fail(ip)
    _telemetry_preflight(ip, port)

    def _bar(cents: int) -> str:
        # 21-cell meter, centre = in tune; ◀/▶ show flat/sharp direction
        pos = max(-10, min(10, round(cents / 5)))
        cells = ["·"] * 21
        cells[10] = "|"
        cells[10 + pos] = "◀" if pos < 0 else ("▶" if pos > 0 else "●")
        return "".join(cells)

    last = None
    try:
        with HelixSubscriber(ip) as sub:
            for ev in sub.stream(duration=seconds, filter_addrs={"/dspEvent"},
                                 include_noise=True):
                r = T.reading_from_event_args(ev.args)
                if r is None:
                    continue
                if as_json:
                    click.echo(json.dumps({
                        "signal": r.signal, "note": r.name, "cents": r.cents,
                        "hz": round(r.hz, 2), "midi": round(r.midi, 3)}))
                    continue
                if not r.signal:
                    line = "  —   (no signal)".ljust(48)
                else:
                    line = (f"  {r.name:<4} {r.cents:+3d}c  "
                            f"{r.hz:7.2f} Hz  {_bar(r.cents)}").ljust(48)
                if line != last:
                    click.echo("\r" + line, nl=False)
                    last = line
        if not as_json:
            click.echo("")  # finish the live line
    except KeyboardInterrupt:
        if not as_json:
            click.echo("")
    except HelixError as e:
        raise click.ClickException(str(e)) from e
    except OSError as e:
        raise click.ClickException(str(e)) from e


@device.command(name="meters")
@click.option("--seconds", type=float, default=15.0, show_default=True,
              help="How long to run the meters (streams live level telemetry).")
@click.option("--json", "as_json", is_flag=True, default=False,
              help="Emit one JSON reading per line instead of a live display.")
@_device_option
@_reads("editbuffer")
def device_meters(seconds: float, as_json: bool, ip: str, port: int) -> None:
    """Live network level meters — reads the device's grid-level telemetry.

    Subscribes to the 2003 telemetry stream and decodes the two meter arrays
    (`/dspEvent` eid_=1, mid_=796/800 — 128-float grid level data) that ride
    the same burst as the network tuner (no Stadium app needed). Read-only.
    Ctrl-C to stop.

    Reachability is preflighted (one cheap TCP probe of the --port control
    port) so an unreachable device fails fast with a clear error instead of
    streaming silence for the whole window (the telemetry SUB socket
    connects lazily and cannot tell a dead host from a quiet one).
    """
    from helixgen.device.subscribe import HelixSubscriber
    _, HelixError = _client()
    from helixgen.device import meters as M

    ip = _resolve_ip_or_fail(ip)
    _telemetry_preflight(ip, port)

    def _bar(peak: float, scale: float = 0.08, cells: int = 24) -> str:
        n = max(0, min(cells, round((peak / scale) * cells)))
        return "#" * n + "-" * (cells - n)

    last: dict = {}
    try:
        with HelixSubscriber(ip) as sub:
            for ev in sub.stream(duration=seconds, filter_addrs={"/dspEvent"},
                                 include_noise=True):
                for r in M.readings_from_event_args(ev.args):
                    if as_json:
                        click.echo(json.dumps({
                            "mid": r.mid, "peak": round(r.peak, 4),
                            "values": [round(v, 4) for v in r.values]}))
                        continue
                    last[r.mid] = r
                    line = "  ".join(
                        f"{mid}: {_bar(last[mid].peak)} {last[mid].peak:.3f}"
                        for mid in sorted(last))
                    click.echo("\r" + line.ljust(70), nl=False)
        if not as_json:
            click.echo("")  # finish the live line
    except KeyboardInterrupt:
        if not as_json:
            click.echo("")
    except HelixError as e:
        raise click.ClickException(str(e)) from e
    except OSError as e:
        raise click.ClickException(str(e)) from e


#: Shared --source help for measure/normalize (workspace #82, core half).
_SOURCE_HELP = ("Signal source feeding the chain. 'input' (default): a "
                "player on the instrument jack — samples are gated on a "
                "real pitch reading plus input level (hum/silence ignored). "
                "'loop': a front-of-chain LOOPER replays a recorded signal "
                "— the input jack is structurally silent (no pitch, no "
                "input level), so samples are gated on CHAIN-OUT level "
                "instead, and the number to compare across targets is the "
                "raw output_db (gain_db is null: no input reference; the "
                "looped source is identical across targets by "
                "construction).")


@device.command(name="measure")
@click.option("--seconds", type=float, default=10.0, show_default=True,
              help="How long to sample the telemetry window.")
@click.option("--min-playing", type=int, default=40, show_default=True,
              help="Minimum playing-gated samples for a trustworthy result "
                   "(~10 samples/sec of actual playing).")
@click.option("--source", type=click.Choice(["input", "loop"]),
              default="input", show_default=True, help=_SOURCE_HELP)
@click.option("--json", "as_json", is_flag=True, default=False,
              help="Emit the result as one JSON object.")
@_device_option
@_reads("editbuffer")
def device_measure(seconds: float, min_playing: int, source: str,
                   as_json: bool, ip: str, port: int) -> None:
    """Measure how loud the ACTIVE tone is while you play — read-only.

    Samples the 2003 telemetry for --seconds and reduces the playing-gated
    readings (real pitch + non-silent input; hum and silence are ignored) to
    robust dB statistics: instrument input level, chain-out level, and the
    input-invariant chain gain (output/input) — gain_db is the number to
    compare across snapshots/presets when level-matching. PLAY STEADILY
    during the window — the result reports how much actual playing it saw
    and fails (exit code 1, JSON ok:false + reason) when there wasn't
    enough to trust; just re-run it.

    With --source loop (a front-of-chain looper replaying a recorded
    signal), the input-jack gate above would read pure silence — samples
    are gated on chain-out level instead, gain_db is null (no input
    reference), and output_db is the number to compare across targets.

    Reachability is preflighted (one cheap TCP probe of the --port control
    port) so an unreachable device fails fast with a clear error instead of
    sitting out the whole window and reporting "no meter data" (the
    telemetry SUB socket connects lazily and cannot tell a dead host from a
    quiet one).
    """
    from helixgen.device.subscribe import HelixSubscriber
    from helixgen.device import HelixError
    from helixgen.device import measure as ME

    ip = _resolve_ip_or_fail(ip)
    _telemetry_preflight(ip, port)

    collected = []
    interrupted = False
    t0 = time.monotonic()
    try:
        with HelixSubscriber(ip) as sub:
            events = sub.stream(duration=seconds,
                                filter_addrs={"/dspEvent"},
                                include_noise=True)
            for sample in ME.samples_from_events(events):
                collected.append(sample)
    except KeyboardInterrupt:
        interrupted = True  # summarize the partial window, don't discard it
    except HelixError as e:
        raise click.ClickException(str(e)) from e
    except OSError as e:
        raise click.ClickException(str(e)) from e
    # #64d: report the window actually sampled — a Ctrl-C'd partial window
    # must not claim the full --seconds, and playing_seconds derives from
    # the observed sample rate inside summarize().
    elapsed = time.monotonic() - t0
    result = ME.summarize(collected, seconds=elapsed,
                          min_playing=min_playing, source=source)

    if as_json:
        click.echo(json.dumps({k: (round(v, 2) if isinstance(v, float) else v)
                               for k, v in result._asdict().items()}))
    else:
        window = f"{result.seconds:.1f}s"
        if interrupted:
            window += f" (Ctrl-C at {result.seconds:.1f}s of {seconds:.0f}s)"
        click.echo(f"window   : {window} "
                   f"({result.n_samples} samples, "
                   f"{result.playing_seconds:.1f}s playing)")
        click.echo(f"input    : {result.input_db:7.2f} dB")
        click.echo(f"output   : {result.output_db:7.2f} dB "
                   f"(p75 {result.output_db_p75:.2f} dB)")
        if result.gain_db is None:
            click.echo("gain     :     n/a (loop source — compare output_db "
                       "across targets)")
        else:
            click.echo(f"gain     : {result.gain_db:7.2f} dB (chain out/in)")
        if not result.ok:
            click.echo(f"NOT OK   : {result.reason}")
    if not result.ok:
        raise SystemExit(1)


# --- device calibrate (normalization protocol, he-xth / hc-5dx) -------------

@device.command(name="calibrate")
@click.option("--stimulus", type=click.Path(dir_okay=False, path_type=Path),
              default=None,
              help="The recorded loop to calibrate (default: the "
                   "`normalization.sample.path` preference). The shipped "
                   "stimulus is the plugin's helix-cal-loop.wav — 10 guitar "
                   "DI notes, EXACTLY 5.00 s, so a measurement window can "
                   "cover whole loop cycles.")
@click.option("--volume", type=int, default=None,
              help="Output volume to start from (default: the "
                   "`normalization.sample.volume` preference, else 50). On "
                   "macOS the loop sets it; elsewhere it is reported for you "
                   "to set by hand.")
@click.option("--guitar", default=None,
              help="The guitar the by-hand reference is played on (default: "
                   "your `default_guitar`). RECORDED, because instruments "
                   "differ by 10+ dB — a reference taken with another guitar "
                   "is not a reference.")
@click.option("--seconds", type=float, default=10.0, show_default=True,
              help="Measurement window per step.")
@click.option("--min-playing", type=int, default=40, show_default=True,
              help="Minimum playing-gated samples for a trustworthy window.")
@click.option("--tolerance-db", type=float, default=1.0, show_default=True,
              help="Stop once the stimulus reads within this of the by-hand "
                   "reference.")
@click.option("--max-steps", type=int, default=5, show_default=True,
              help="Give up after this many stimulus windows. Giving up "
                   "writes NOTHING: a stimulus that will not converge is "
                   "usually not reaching the jack at all.")
@click.option("--json", "as_json", is_flag=True, default=False,
              help="Emit the calibration as one JSON object; prompts and "
                   "progress go to stderr.")
@_device_option
@_reads("editbuffer")
def device_calibrate(stimulus: Path | None, volume: int | None,
                     guitar: str | None, seconds: float, min_playing: int,
                     tolerance_db: float, max_steps: int, as_json: bool,
                     ip: str, port: int) -> None:
    """Calibrate a recorded stimulus against your own playing, and save it.

    `sample`-mode normalization replays a fixed recording so runs are
    repeatable — but the SOURCE LEVEL decides what the trims mean. A clean
    chain tracks source level ~1:1 while a saturated one is nearly
    source-independent (measured 0.16 dB/dB), so the clean-to-saturated
    spread — and every trim derived from it — is a function of how hard the
    source drives the chain, NOT a property of the preset. Pick a playback
    level arbitrarily and the run is perfectly repeatable and consistently
    wrong.

    Two steps. First you PLAY BY HAND for one window and the jack level
    (input_db) is recorded as the reference. Then the stimulus is played and
    measured, and the volume stepped, until it reads within --tolerance-db
    of that reference. The reference is `input_db` — the jack level itself,
    which is chain-independent — and deliberately NOT `gain_db`: on a clean
    chain, gain_db is precisely the quantity that does not move with source
    level, so nulling against it "converges" instantly at any level and
    calibrates nothing.

    Both the calibration and the stimulus are written to
    `normalization` in preferences.json, and the mode is set to `sample`;
    `device normalize` then takes its defaults from there. A run that does
    not converge writes nothing — the usual cause is that the audio never
    reached the jack, because the Stadium is itself a USB audio interface
    and often steals the system default output.
    """
    from helixgen import preferences as PREFS
    from helixgen.device import stimulus as ST

    if max_steps < 1:
        raise click.ClickException(
            f"--max-steps must be at least 1 (got {max_steps}) — a run with "
            f"no stimulus window cannot calibrate anything")

    say = (lambda msg: click.echo(msg, err=True)) if as_json else click.echo
    # --json redirects the prompts to stderr rather than SUPPRESSING them:
    # an unannounced by-hand window measures an empty room and fails.
    ask = functools.partial(click.prompt, default="", show_default=False,
                            prompt_suffix=" ", err=as_json)

    try:
        prefs = PREFS.load_preferences()
    except PREFS.PreferencesError as e:
        raise click.ClickException(str(e)) from e
    normalization = prefs.normalization

    path = stimulus or normalization.sample.path
    if not path:
        raise click.ClickException(
            "no stimulus to calibrate: pass --stimulus <file.wav> or set "
            "`normalization.sample.path` in preferences.json (the plugin "
            "ships helix-cal-loop.wav for this)")
    path = Path(path).expanduser()
    playback_cmd = normalization.sample.playback_cmd
    try:
        ST.preflight(path, playback_cmd)
    except ST.StimulusError as e:
        raise click.ClickException(str(e)) from e
    path = path.resolve()   # stored in prefs: a relative path breaks elsewhere

    ctx = click.get_current_context(silent=True)

    def _from_prefs(name, value, preferred):
        """Same resolution rule as `device normalize`: an unpassed flag yields
        to the profile. Two verbs reading one block must not disagree."""
        from click.core import ParameterSource
        passed = (ctx is not None and ctx.get_parameter_source(name)
                  is ParameterSource.COMMANDLINE)
        return value if passed or preferred is None else preferred

    seconds = _from_prefs("seconds", seconds, normalization.seconds)
    tolerance_db = _from_prefs("tolerance_db", tolerance_db,
                               normalization.tolerance_db)
    start_volume = (volume if volume is not None
                    else normalization.sample.volume)
    if start_volume is None:
        start_volume = 50
    reference_guitar = guitar or prefs.default_guitar

    # --- step 1: the by-hand reference --------------------------------------
    say("step 1/2 — the REFERENCE: play the guitar steadily for the whole "
        f"window ({seconds:.0f}s). This reads the jack level your own "
        "playing produces, which is what the stimulus gets matched to.")
    ask("press Enter when you are ready to play")
    hand = _measure_window(ip, seconds, min_playing)
    if not hand.ok:
        raise click.ClickException(
            f"the by-hand window is not usable ({hand.reason}) — nothing was "
            f"saved; re-run and play steadily for the whole window")
    reference = round(hand.input_db, 2)
    say(f"reference: {reference:+.2f} dB at the jack"
        + (f" (guitar {reference_guitar!r})" if reference_guitar else ""))

    # --- step 2: null the stimulus against it -------------------------------
    say(f"step 2/2 — the STIMULUS: {path} now plays and the output volume is "
        f"stepped until it reads within {tolerance_db:g} dB of that. Make "
        f"sure the computer's OUTPUT DEVICE is the one cabled to the "
        f"instrument jack — the Stadium is itself a USB interface and often "
        f"steals the system default.")
    if normalization.sample.output_device:
        say(f"(your profile says the output device should be "
            f"{normalization.sample.output_device!r})")
    ask("press Enter when the cable is in and the guitar is out")

    # The loop DRIVES the system volume, so remember where it started and put
    # it back on every exit path -- success, failure or Ctrl-C. Leaving a
    # user's machine wherever the search ended, with a loop cabled into a
    # guitar amp, is not an acceptable exit state.
    entry_volume = ST.get_output_volume()
    steps, current, achieved, manual = [], int(start_volume), None, False
    try:
        for _ in range(max_steps):
            if not ST.set_output_volume(current):
                manual = True
                say(f"set the output volume to {current} BY HAND (helixgen "
                    f"could not set it on this machine), then re-run")
                break
            try:
                with ST.playing(path, playback_cmd):
                    # the gate stays on the JACK: the stimulus is cabled into
                    # it, so input_db is exactly the quantity being nulled.
                    window = _measure_window(ip, seconds, min_playing,
                                             source="input")
            except ST.StimulusError as e:
                raise click.ClickException(str(e)) from e
            delta = reference - round(window.input_db, 2)
            steps.append({"volume": current,
                          "input_db": round(window.input_db, 2),
                          "delta_db": round(delta, 2),
                          "ok": window.ok, "reason": window.reason})
            say(f"  volume {current}: {window.input_db:+.2f} dB "
                f"({delta:+.2f} dB from the reference)")
            if not window.ok:
                # NOT a level problem: a window that gates nothing reads the
                # dB floor, and stepping the volume toward that would ramp
                # straight to 100 and stay there for every remaining window.
                raise click.ClickException(
                    f"the stimulus window measured nothing ({window.reason}) "
                    f"— NOTHING was saved. The audio is not reaching the "
                    f"instrument jack: pin the computer's OUTPUT DEVICE to "
                    f"the one cabled to the Stadium (it is itself a USB "
                    f"interface and often steals the system default), check "
                    f"the cable, and confirm the file plays by hand.")
            if abs(delta) <= tolerance_db:
                achieved = round(window.input_db, 2)
                break
            nxt = ST.next_volume(current, delta_db=delta)
            if nxt == current:
                raise click.ClickException(
                    f"the output volume is already at {current} and the "
                    f"stimulus is still {delta:+.2f} dB from the reference — "
                    f"NOTHING was saved. Raise the level before the computer "
                    f"output (interface gain, or an unengaged input Pad), or "
                    f"re-take the reference with the same guitar.")
            current = nxt
    finally:
        if entry_volume is not None:
            ST.set_output_volume(entry_volume)

    if achieved is None:
        raise click.ClickException(
            ("set the volume by hand and re-run" if manual else
             f"the stimulus did not converge in {max_steps} windows — "
             f"NOTHING was saved. Try a wider --tolerance-db, more "
             f"--max-steps, or check that the playback level can actually "
             f"reach the reference."))

    # `looper` also needs calibration (same physics), and rewriting it to
    # `sample` would flip the implied --source back to `input`, whose gate
    # reads pure silence while a looper replays -- every target SKIPPED.
    calibrated_mode = ("looper" if normalization.mode == "looper"
                       else "sample")
    saved = PREFS.save_normalization({
        "mode": calibrated_mode,
        "sample": {"path": str(path), "volume": current,
                   "playback_cmd": playback_cmd},
        "calibration": {
            "reference_input_db": reference,
            "reference_guitar": reference_guitar,
            "achieved_input_db": achieved,
            "calibrated_on": datetime.date.today().isoformat(),
        },
    })

    if as_json:
        click.echo(json.dumps({
            "stimulus": str(path),
            "reference_input_db": reference,
            "reference_guitar": reference_guitar,
            "achieved_input_db": achieved,
            "volume": current,
            "mode": calibrated_mode,
            "tolerance_db": tolerance_db,
            "seconds": seconds,
            "converged": True,
            "steps": steps,
            "preferences": str(saved),
        }, indent=2))
    else:
        click.echo(f"calibrated ({calibrated_mode} mode): volume {current} "
                   f"reads {achieved:+.2f} dB "
                   f"against a {reference:+.2f} dB reference — saved to "
                   f"{saved}")
        click.echo("`device normalize` now takes its mode, stimulus and "
                   "volume from there. Re-run this whenever the rig changes "
                   "(different guitar, different cable, moved knob).")


# --- device normalize (loudness phase 2, backlog #62) -----------------------

def _measure_window(ip: str, seconds: float, min_playing: int,
                    source: str = "input"):
    """One playing-gated telemetry window -> ``measure.MeasureResult``
    (the same reduction `device measure` performs). ``source`` selects the
    gate: ``"input"`` (jack pitch+level) or ``"loop"`` (chain-out level,
    workspace #82)."""
    from helixgen.device.subscribe import HelixSubscriber
    from helixgen.device import measure as ME

    collected = []
    t0 = time.monotonic()
    with HelixSubscriber(ip) as sub:
        events = sub.stream(duration=seconds, filter_addrs={"/dspEvent"},
                            include_noise=True)
        for sample in ME.samples_from_events(events):
            collected.append(sample)
    # #64d: summarize over the window actually sampled (observed rate).
    return ME.summarize(collected, seconds=time.monotonic() - t0,
                        min_playing=min_playing, source=source)


def _normalize_resolve_target(results, target_db):
    """The TOTAL-loudness target (dB) for a normalize run: ``--target-db``
    when given, else the FIRST successfully measured target (the anchor) —
    its measured chain gain PLUS the output level already in force. Returns
    ``(target_total_db, anchor_result_or_None)``; raises ``ClickException``
    when no anchor exists."""
    if target_db is not None:
        return float(target_db), None
    for r in results:
        if r.get("ok"):
            return r["total_db"], r
    raise click.ClickException(
        "no target could be measured (every window had too little playing) "
        "— nothing to anchor the trims to; re-run and play steadily, or "
        "give --target-db")


def _normalize_plan(results, target_total, tolerance_db):
    """Stamp each ok result with its ``trim_db`` (0.0 = in band). Trims are
    sized from each target's TOTAL loudness (chain gain + output level in
    force), which is what makes a re-run of the loop a no-op — see
    ``normalize.total_loudness``."""
    from helixgen.device import normalize as NZ

    for r in results:
        r["trim_db"] = (
            NZ.compute_trim(r["total_db"], target_total, tolerance_db)
            if r.get("ok") else None)
        r["applied"] = False


def _normalize_reachability(results, target_total, tolerance_db=0.0):
    """Stamp each ok result with ``reachable`` + its ``ceiling_db``, and
    return the ones that fall short.

    The trim is the LAST stage of the chain, so a target can only be lifted
    to ``measured total - the level already in force + the output block's
    +20 dB cap``. Anything asked for above that ceiling is NOT a level
    problem: it is in-chain gain staging (typically the amp's channel
    volume, which is wildly non-linear in dB -- 0.55 -> 1.0 was +24.7 dB on
    one measured amp). Reporting it BEFORE the write is the point; the write
    still proceeds and lands clamped at the cap, because a silently dropped
    trim would leave the library both unbalanced and unexplained."""
    from helixgen.device import normalize as NZ

    short = []
    for r in results:
        if not r.get("ok"):
            continue
        ceiling = r["total_db"] - r["output_level_db"] + NZ.OUTPUT_LEVEL_MAX
        r["ceiling_db"] = round(ceiling, 2)
        # A target already INSIDE the tolerance band needs no trim at all,
        # so its ceiling is irrelevant -- calling it "unreachable" sends the
        # user off to fix gain staging on a tone that is already correct.
        # (Measured on a real library: a snapshot 0.54 dB from target, with
        # a +-1 dB band, was reported unreachable.)
        in_band = abs(target_total - r["total_db"]) <= tolerance_db
        r["reachable"] = in_band or target_total <= ceiling + 1e-9
        if not r["reachable"]:
            # Writing the clamped trim would raise this chain's output by the
            # cap and its NOISE FLOOR by exactly as much, without reaching
            # the target -- a worse tone AND still unmatched. The fix is
            # in-chain gain staging, so leave the file alone and say so.
            r["trim_db"] = 0.0
            short.append({
                k: r[k] for k in ("snapshot", "tone", "name", "total_db",
                                  "output_level_db", "ceiling_db")
                if k in r})
    return short


def _normalize_say_unreachable(unreachable, say) -> None:
    """Report the targets the requested total cannot lift, BEFORE any write.

    The spec is explicit that this lands before files are touched: a user who
    learns their tones were out of range only after the .hsp files were
    rewritten has been told too late to decide anything."""
    from helixgen.device import normalize as NZ

    for u in unreachable:
        label = (f"snapshot {u['name']!r}" if "snapshot" in u
                 else f"tone {u['tone']!r}")
        say(f"  {label}: CANNOT REACH the target — its ceiling is "
            f"{u['ceiling_db']:+.2f} dB total (measured {u['total_db']:+.2f} "
            f"at {u['output_level_db']:+.1f} level, +{NZ.OUTPUT_LEVEL_MAX:g} "
            f"dB output cap). That is in-chain GAIN STAGING, not a level "
            f"move: raise the amp's channel volume (both amps on a dual-amp "
            f"preset), then re-run. NOTHING is written for this target — a "
            f"trim clamped at the cap would raise its noise floor by the "
            f"same amount without reaching the target.")


def _normalize_record_library(entries, *, scope, target_total_db,
                              tolerance_db, seconds, source, measure_via):
    """Upsert a ``normalized`` record onto every fully-normalized ``.hsp``
    that is a registered tone-library variant (resolved via the library's
    tone metadata -- see ``tone_meta.find_variant_by_hsp``). ``entries`` is
    ``(hsp_path, targets)`` pairs -- each ``targets`` a list of that file's
    per-target result dicts, stored VERBATIM (full measurement telemetry:
    the chain-out dBFS ``output_db`` flags in-chain clipping, which agents
    consume for gain-staging fixes). Non-library paths are silently ignored
    (no warning spam), and ANY per-entry failure -- variant detection,
    deserialization, or the metadata save -- warns to stderr without
    failing the normalize run or its --json report (the trims in the .hsp
    are the real outcome; the record is advisory and re-creatable). Records
    overwrite -- latest run wins. Returns the recorded rows for the --json
    payload."""
    import copy
    from datetime import datetime

    from helixgen import __version__, tone_meta

    recorded = []
    for hsp_path, targets in entries:
        # the warning label is computed BEFORE anything that can raise:
        # identity-derived attributes (meta.logical_slug) themselves raise
        # ValueError on a hand-corrupted meta, so they must never be
        # evaluated inside the failure path
        label = Path(hsp_path).name
        try:
            found = tone_meta.find_variant_by_hsp(hsp_path)
            if found is None:
                continue
            meta, key = found
            variant = meta.variants[key]
            label = variant.preset_name or label
            variant.normalized = {
                "at": datetime.now().astimezone().isoformat(
                    timespec="seconds"),
                "scope": scope,
                "source": source,
                "measure_via": measure_via,
                "target_total_db": round(float(target_total_db), 2),
                "tolerance_db": float(tolerance_db),
                "seconds": float(seconds),
                "helixgen_version": __version__,
                "targets": copy.deepcopy(list(targets)),
            }
            tone_meta.save_tone_meta(meta)
            recorded.append({"tone": meta.logical_slug, "variant": key,
                             "preset_name": variant.preset_name,
                             "path": str(hsp_path)})
        except Exception as e:
            click.echo(f"warning: could not record normalization on library "
                       f"tone for {label!r}: {e}", err=True)
            continue
    return recorded


def _normalize_settings(flags: dict):
    """Resolve each normalize setting as flag > `normalization` prefs block >
    the option's own default, and report WHERE each landed.

    "Did the user pass this?" is answered by click's PARAMETER SOURCE, not by
    a None sentinel -- so every option keeps its real, advertised default in
    `--help` (the agent contract) while an unpassed one still yields to the
    profile. Returns ``(settings, origin, normalization, default_guitar)``;
    ``origin`` maps each key to "flag" / "prefs" / "default" so a run's own
    --json says how it was configured -- a run whose target came from a
    profile is otherwise indistinguishable from one that anchored itself, and
    they are not the same run. Preferences that fail to load warn and leave
    the built-ins in force: a broken profile must not block a device
    session."""
    from click.core import ParameterSource

    from helixgen import preferences as PREFS

    try:
        prefs = PREFS.load_preferences()
    except PREFS.PreferencesError as e:
        click.echo(f"warning: ignoring preferences ({e})", err=True)
        prefs = PREFS.Preferences()
    normalization = prefs.normalization

    ctx = click.get_current_context(silent=True)
    settings, origin = {}, {}
    for key, value in flags.items():
        from_cmdline = (
            ctx is not None
            and ctx.get_parameter_source(key) is ParameterSource.COMMANDLINE)
        preferred = getattr(normalization, key, None)
        if from_cmdline:
            settings[key], origin[key] = value, "flag"
        elif preferred is not None:
            settings[key], origin[key] = preferred, "prefs"
        else:
            settings[key], origin[key] = value, "default"
    return settings, origin, normalization, prefs.default_guitar


@device.command(name="normalize")
@click.argument("preset", required=False,
                type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--setlist", default=None, metavar="NAME",
              help="Level-match every preset this DEVICE setlist references "
                   "instead of one preset's snapshots (mutually exclusive "
                   "with the PRESET argument).")
@click.option("--target-db", type=float, default=None,
              help="Absolute target for each target's TOTAL loudness in dB "
                   "— the measured median chain gain (`--measure-via "
                   "meters`, as `device measure` reports) or the measured "
                   "integrated LUFS (`--measure-via capture`). Either "
                   "measurement is taken DOWNSTREAM of the output block, so "
                   "it already includes the trim in force. Default: the "
                   "first successfully measured target is the anchor and "
                   "everything else is trimmed to match its total.")
@click.option("--measure-via", type=click.Choice(["meters", "capture"]),
              default="meters", show_default=True,
              help="How each target is measured (unset, the "
                   "`normalization.measure_via` preference wins over this "
                   "default). 'meters' (default): the "
                   "2003 telemetry stream's playing-gated median chain gain "
                   "— no extra dependency, no cabling, but it is the "
                   "DEVICE's own envelope meter, not a perceptual number. "
                   "'capture': record the Stadium's USB audio output with "
                   "sox and take BS.1770 INTEGRATED LUFS over it — needs "
                   "`pip install 'helixgen[analyze]'` plus the `sox` binary "
                   "and --capture-input, and each target costs a real-time "
                   "capture window. Both are checked BEFORE the first "
                   "capture, never after. Which metric level-matches BETTER "
                   "by ear is an open question (hc-3kg): the default is "
                   "unchanged.")
@click.option("--capture-input", default=None, metavar="NAME",
              help="Capture device NAME for --measure-via capture (e.g. "
                   "'Helix Stadium XL'). REQUIRED in capture mode and "
                   "deliberately not defaulted: addressing the device by "
                   "name never touches the system default input, and "
                   "capturing the wrong input would write confident, wrong "
                   "trims.")
@click.option("--capture-channels", type=int, default=1, show_default=True,
              help="Channels to capture (--measure-via capture). The "
                   "Stadium's USB map is ch1/2 = processed output, ch7 = DI "
                   "tap, ch3-6 silent; the default captures the processed "
                   "output mono. Capture 8 with --capture-remix 1,2 to fold "
                   "the processed pair down instead.")
@click.option("--capture-remix", default=None, metavar="SPEC",
              help="sox `remix` spec applied to the capture (e.g. '1,2' to "
                   "fold an 8-channel capture down to the processed pair).")
@click.option("--capture-skip", type=float, default=2.5, show_default=True,
              help="Seconds dropped from EACH end of a capture before "
                   "analysis: out go the capture start/stop transients, and "
                   "a looper's reverb tails still overlap naturally in the "
                   "middle (capturing exactly one loop period truncates "
                   "long-reverb leads and under-counts them). --seconds "
                   "must exceed twice this.")
@click.option("--capture-dir",
              type=click.Path(file_okay=False, path_type=Path), default=None,
              help="Keep each target's capture WAV in this directory "
                   "(created if needed) instead of a temp dir wiped at the "
                   "end — one WAV per target, for A/B listening or "
                   "re-analysis with `analyze-audio`.")
@click.option("--seconds", type=float, default=10.0, show_default=True,
              help="Measurement window per target (unset, the "
                   "`normalization.seconds` preference wins over this "
                   "default).")
@click.option("--min-playing", type=int, default=40, show_default=True,
              help="Minimum playing-gated samples for a trustworthy "
                   "measurement (~10 samples/sec of actual playing). "
                   "--measure-via meters only: the capture path has no "
                   "equivalent floor — BS.1770's own gates decide what "
                   "counts as program material (backlog #104d).")
@click.option("--tolerance-db", type=float, default=1.0, show_default=True,
              help="Deltas at or below this magnitude are in band and NOT "
                   "trimmed (don't chase meter noise). Unset, the "
                   "`normalization.tolerance_db` preference wins over this "
                   "default.")
@click.option("--source", type=click.Choice(["input", "loop"]),
              default="input", show_default=True,
              help=_SOURCE_HELP + " Unset, the source implied by the "
                   "`normalization.mode` preference wins over this default "
                   "(mode `looper` implies --source loop; `play` and "
                   "`sample` both drive the instrument jack).")
@click.option("--no-stimulus", is_flag=True, default=False,
              help="Do NOT play the profile's recorded stimulus, even in "
                   "`sample` mode — measure whatever is already reaching the "
                   "jack (you are driving playback yourself, or checking the "
                   "rig by hand).")
@click.option("--yes", is_flag=True, default=False,
              help="Actually write the trims into the local .hsp file(s) "
                   "(default is a measure-and-report dry-run).")
@click.option("--json", "as_json", is_flag=True, default=False,
              help="Emit the run (per-target measurements, trims, written "
                   "files) as one JSON object; progress goes to stderr. "
                   "Carries `settings_from`, naming each setting's origin "
                   "(flag / prefs / default) so a run is reproducible from "
                   "its own report.")
@_device_option
@_locked("editbuffer", verb="normalize")
def device_normalize(preset: Path | None, setlist: str | None,
                     target_db: float | None, measure_via: str,
                     capture_input: str | None, capture_channels: int,
                     capture_remix: str | None, capture_skip: float,
                     capture_dir: Path | None, seconds: float,
                     min_playing: int, tolerance_db: float, source: str,
                     no_stimulus: bool,
                     yes: bool, as_json: bool, ip: str, port: int) -> None:
    """Level-match snapshots or a setlist by MEASURING while you play (DRY-RUN
    by default).

    The closed loop over `device measure` (loudness spec phase 2): recall
    each target on the device, prompt you to PLAY the same riff steadily for
    the window, then compute each target's dB trim so its TOTAL loudness
    matches the target total: the anchor's (the first target that measured
    ok) unless --target-db gives an absolute total. Sizing trims from totals
    makes the loop IDEMPOTENT: re-running it (or running it over a
    hand-balanced preset whose output levels already equalize) computes
    in-band zero trims instead of compounding. Deltas within --tolerance-db
    are in band and left alone. Targets whose window had too little actual
    playing are SKIPPED with a warning (and the run exits 1 to flag the
    partial result).

    A target's TOTAL loudness IS its measured value — both measurement paths
    are DOWNSTREAM of the output block's gain (measured on hardware, Stadium
    XL fw 1.3.2), so an existing trim is already in the number and adding
    the output level on top would double-count it (that bug made the loop
    oscillate; see hc-daz). --measure-via meters (default) uses the
    telemetry median chain gain; --measure-via capture records the Stadium's
    USB output with sox and uses BS.1770 integrated LUFS.

    Two scopes: `device normalize <preset.hsp>` level-matches the preset's
    NAMED snapshots — it recalls each snapshot on the device, so the ACTIVE
    device tone must BE this preset (device sync/install it first). The
    active preset's name is verified against the .hsp before anything is
    measured; a mismatch aborts the run (an unverifiable name only warns).
    `device normalize --setlist <name>` level-matches every tone of a local
    manifest setlist that has a local .hsp and a matching .hsp in the tone library
    (loads each by CID and verifies the loaded preset's name matches the
    tone — a mismatch means a stale observation and that tone is SKIPPED;
    tones without a local .hsp or a placement are SKIPPED too). The
    previously ACTIVE preset is restored (best-effort) after a setlist run;
    snapshot scope restores the preset's on-load snapshot.

    DRY-RUN by default: measuring happens, trims are only reported. Re-run
    with --yes to write them into the LOCAL .hsp file(s) — the source of
    truth — as output-block `level` moves (per-snapshot overrides in
    snapshot scope; a whole-preset shift, base plus any per-snapshot array,
    in setlist scope — a uniform shift that preserves the preset's own
    scene-to-scene and path-to-path balance). The device copy is NOT
    written by this verb: run `device copy` for it first.hsp. If a mid-run write fails, the
    error lists the files already written. Recalling snapshots / loading
    presets does change the device's ACTIVE tone selection while measuring.

    The output block's `level` is dB-native, so a trim is EXACT by
    construction and lands in ONE move. Both measurement paths sit
    DOWNSTREAM of that gain, so a written trim IS visible once the device
    copy is rebuilt (`device copy` / `device install`): re-measuring is a
    valid way to CONFIRM a trim, and re-running the whole loop is a no-op
    that reports in-band zeros rather than compounding.

    `--measure-via capture` is the perceptual path: each target is recorded
    off the Stadium's USB audio output with sox (format flags before the
    device name, so the capture is pinned at 48 kHz and never silently
    resampled) and reduced to BS.1770 INTEGRATED LUFS over the MIDDLE of the
    window (--capture-skip drops each end). It needs `pip install
    'helixgen[analyze]'`, the `sox` binary and --capture-input NAME — all
    checked BEFORE the first capture, so a missing dependency never costs
    you a played window. Whether LUFS level-matches better BY EAR than the
    meter median is still open (hc-3kg, needs a listening test), so the
    default is unchanged; --capture-dir keeps the WAVs for that comparison.

    With --source loop (a front-of-chain LOOPER replays a recorded signal;
    workspace #82), the input-jack gate reads pure silence — measuring
    gates on chain-out level instead, and each target's total loudness is
    its raw measured chain-out output_db PLUS the output level in force
    (the looped source is identical across targets by construction, so
    output_db differences ARE the chain differences; gain_db is null).
    Keep the SAME loop replaying across every target of a run.

    When a --yes run's .hsp is a registered tone-library variant (its path
    resolves to a variant in the library's tone metadata), the run is also
    RECORDED on that variant as a `normalized` record — timestamp, scope,
    target total, tolerance, window seconds, and the FULL per-target
    measurements exactly as --json reports them (chain gain, chain-out
    dBFS — a value over 0 flags in-chain clipping, the gain-staging tell —
    playing seconds, output level in force, total loudness, trim, applied;
    in-band zero trims included: a zero-trim run still confirms the tone
    measures level-matched). Records overwrite: latest run wins. A
    snapshot-scope run with any SKIPPED target records nothing (the tone
    was not fully level-matched); setlist scope records each measured-ok
    tone. Non-library .hsp files are untouched, and dry-run never writes
    metadata. Summaries via `describe <tone>` / `library show <name>`
    (full telemetry under `library show --json`); this verb's --json
    reports the records under "library_recorded".
    """
    HelixClient, HelixError = _client()
    from helixgen.device import normalize as NZ
    from helixgen.hsp import write_hsp

    if (preset is None) == (setlist is None):
        raise click.ClickException(
            "give exactly one scope: a PRESET .hsp (snapshot scope) or "
            "--setlist NAME (setlist scope)")

    from helixgen import preferences as PREFS

    settings, settings_from, normalization, default_guitar = (
        _normalize_settings({
            "target_db": target_db, "seconds": seconds,
            "tolerance_db": tolerance_db, "source": source,
            "measure_via": measure_via, "capture_input": capture_input}))
    target_db = settings["target_db"]
    seconds = settings["seconds"]
    tolerance_db = settings["tolerance_db"]
    source = settings["source"]
    measure_via = settings["measure_via"]
    capture_input = settings["capture_input"]

    if (measure_via == "capture" and target_db is not None
            and target_db > 0):
        where = {"flag": "--target-db", "prefs": "your saved target",
                 "default": "the built-in target"}[settings_from["target_db"]]
        raise click.ClickException(
            f"{where} ({target_db:g}) is not a LUFS target: integrated "
            f"loudness is at or below 0 by construction, so this number came "
            f"from the METERS metric (chain gain). Measuring via capture "
            f"against it would ask every tone for ~{target_db:g} dB of trim "
            f"and slam each output level to the cap. Pick a LUFS target "
            f"(e.g. -18) for --measure-via capture, or drop back to "
            f"--measure-via meters."
            + {"flag": "",
               "prefs": (" It came from `normalization.target_db` in your "
                         "preferences — the two settings are stored "
                         "independently, so changing measure_via does not "
                         "convert one into the other."),
               "default": (" You did not choose it: it is the built-in "
                           "meters target (the factory reference), which "
                           "capture mode cannot use. Pass --target-db "
                           "explicitly here."),
               }[settings_from["target_db"]])

    say = (lambda msg: click.echo(msg, err=True)) if as_json else click.echo

    # L7: the playing gate needs ~10 credited samples/sec, so a short window
    # cannot reach a high --min-playing and EVERY target would be skipped.
    if measure_via == "meters" and seconds * 10 < min_playing:
        say(f"warning: --seconds {seconds:g} can yield at most ~{seconds*10:.0f} "
            f"gated samples, below --min-playing {min_playing} — every target "
            f"would be SKIPPED. Raise --seconds or lower --min-playing.")

    # A recorded stimulus is only comparable between sessions while its
    # source-level calibration holds; `play` mode has no such dependency
    # (the guitar IS the stimulus), so it never warns.
    if normalization.mode in ("sample", "looper"):
        warnings_out = normalization.calibration_warnings(
            default_guitar=default_guitar)
        for warning in warnings_out:
            say(f"warning: {warning}")
        if not normalization.is_calibrated:
            # An UNCALIBRATED replay is the silent failure mode: it runs
            # fine, it is repeatable within one session, and its trims are
            # an artifact of whatever the system volume happens to be. Said
            # once per run, never as a blocker -- the numbers are still
            # right relative to each other within a preset.
            say("note: this rig is not calibrated, so the stimulus plays at "
                "whatever the system volume currently is. Snapshots within "
                "one preset still balance correctly against each other, but "
                "hitting an ABSOLUTE target — and comparing runs made on "
                "different days — depends on the source level. "
                "`helixgen device calibrate` pins it: one window of playing, "
                "once per rig.")
    # `sample` mode's whole promise is that the CLI plays the stimulus —
    # an agent orchestrating a background sox process is exactly what this
    # verb exists to avoid, and a sample run with nothing playing measures
    # silence and skips every target.
    stimulus_path = None
    if normalization.mode == "sample" and not no_stimulus:
        from helixgen.device import stimulus as ST

        # Resolves to the PACKAGED stimulus when the profile names none, so
        # replaying a fixed loop is the default for everyone -- a user who
        # configured nothing is not sentenced to hand-playing a window per
        # target on every run.
        candidate = normalization.resolved_stimulus()
        if candidate is None:
            say("note: no stimulus available (the bundled one is missing "
                "from this install) — measuring what you play instead")
        else:
            try:
                # checked BEFORE the first target: a missing player found
                # halfway through costs the user a whole run
                ST.preflight(candidate, normalization.sample.playback_cmd)
                stimulus_path = candidate
            except ST.StimulusError as e:
                # A missing player is not a reason to fail a run the user
                # can still do by hand -- say what would fix it and carry on
                # measuring their playing.
                say(f"note: cannot replay the stimulus ({e}) — measuring "
                    f"what you play instead. Install `sox` for unattended "
                    f"runs, or pass --no-stimulus to silence this.")

    results: list[dict] = []
    written: list[str] = []
    warnings: list[str] = []
    # #82: the per-target prompt and comparison metric depend on the source
    # — a human on the jack plays; a looper replays; input mode compares the
    # input-invariant chain gain, loop mode the raw chain-out output_db.
    if stimulus_path is not None:
        play_prompt = ("the recorded stimulus plays automatically — leave the "
                       "rig alone")
    elif source == "input":
        play_prompt = "PLAY the same riff steadily"
    else:
        play_prompt = "keep the LOOPER replaying the same recorded riff"
    if measure_via == "capture":
        # hc-57h: USB capture is downstream of the output gain (measured),
        # so integrated LUFS is directly comparable across targets and the
        # --source gate never enters the metric — it only picks the prompt.
        measured_key, measured_label, measured_word = (
            "lufs_integrated", "integrated loudness", "LUFS")
    else:
        measured_key = "gain_db" if source == "input" else "output_db"
        measured_label = "chain gain" if source == "input" else "chain out"
        measured_word = "gain" if source == "input" else "out"

    def _measured_fields(res) -> dict:
        return {"ok": res.ok, "reason": res.reason,
                "gain_db": (None if res.gain_db is None
                            else round(res.gain_db, 2)),
                "output_db": round(res.output_db, 2),
                "input_db": round(res.input_db, 2),
                "playing_seconds": round(res.playing_seconds, 1)}

    def _capture_fields(m, wav: Path) -> dict:
        def _r(v):
            return None if v is None else round(float(v), 2)
        ok = m.lufs_integrated is not None
        return {
            "ok": ok,
            "reason": "" if ok else (
                "the capture carried no gated audio — nothing was playing, "
                "or --capture-input names the wrong device"),
            "lufs_integrated": _r(m.lufs_integrated),
            "peak_dbfs": _r(m.peak_dbfs),
            "true_peak_dbtp": _r(m.true_peak_dbtp),
            "crest_db": _r(m.crest_db),
            "clipped": bool(m.clipped),
            "analyzed_seconds": round(float(m.seconds), 1),
            # only a KEPT capture gets a path: without --capture-dir the WAV
            # is wiped at the end of the run, and these entries are stored
            # verbatim in the library's `normalized` record — a permanent
            # record must not point at a deleted temp file
            "capture": str(wav) if capture_dir is not None else None,
        }

    # capture mode preflight: the [analyze] extra + sox are checked BEFORE
    # the first capture (a missing dep discovered afterwards costs a whole
    # played window), and the capture root is settled up front.
    cap_root: Path | None = None
    tmp_cap_root: str | None = None
    if measure_via == "capture":
        from helixgen import audio_capture as AC
        from helixgen.audio_metrics import AudioMetricsError

        if not capture_input:
            raise click.ClickException(
                "--measure-via capture needs --capture-input NAME (the "
                "Stadium's USB audio device, e.g. 'Helix Stadium XL'); it is "
                "not defaulted on purpose — capturing the system default "
                "input would measure the wrong thing and write confident, "
                "wrong trims")
        if seconds <= 2 * capture_skip:
            raise click.ClickException(
                f"--seconds {seconds:g} leaves nothing to analyze after "
                f"--capture-skip {capture_skip:g} is dropped from each end; "
                f"give --seconds > {2 * capture_skip:g} (30 is the proven "
                f"window) or a smaller --capture-skip")
        try:
            AC.preflight()
        except AudioMetricsError as e:
            raise click.ClickException(str(e)) from e
        if capture_dir is not None:
            capture_dir.mkdir(parents=True, exist_ok=True)
            cap_root = capture_dir
        else:
            import tempfile
            tmp_cap_root = tempfile.mkdtemp(prefix="helixgen-capture-")
            cap_root = Path(tmp_cap_root)

    @contextlib.contextmanager
    def _stimulus_playing():
        """Play the profile's stimulus for the duration of one window, AT THE
        CALIBRATED VOLUME.

        Per window rather than once per run: the loop between targets recalls
        snapshots and loads presets, and a stimulus that keeps playing through
        those is neither measured nor useful. Each window therefore gets an
        identical stretch of the same loop, which is the property that makes
        the runs comparable.

        Re-applying ``sample.volume`` is what makes that property survive
        BETWEEN sessions: calibration records the volume that hit the
        reference, and without setting it back every run silently measures at
        whatever the system volume happens to be — the one variable the whole
        calibration exists to pin down. The volume the run found is restored
        afterwards, since it is the user's machine, not ours."""
        if stimulus_path is None:
            yield
            return
        from helixgen.device import stimulus as ST

        want = normalization.sample.volume
        if want is None:
            # Uncalibrated: pin a known level rather than inheriting whatever
            # the system volume happens to be. A machine left at 100% drives
            # the jack far hotter than any guitar and silently invalidates
            # every measurement in the run.
            want = PREFS.DEFAULT_STIMULUS_VOLUME
        entry_volume = ST.get_output_volume()
        if want is not None and not ST.set_output_volume(want):
            say(f"warning: could not set the output volume to the calibrated "
                f"{want} — set it by hand, or this run measures at whatever "
                f"the system volume happens to be")
        try:
            with ST.playing(stimulus_path,
                            normalization.sample.playback_cmd):
                yield
        except ST.StimulusError as e:
            raise click.ClickException(str(e)) from e
        finally:
            if entry_volume is not None:
                ST.set_output_volume(entry_volume)

    def _measure_target(label: str) -> dict:
        """One target's measurement, by whichever path --measure-via picked."""
        if measure_via == "meters":
            with _stimulus_playing():
                window = _measure_window(ip, seconds, min_playing, source)
            return _measured_fields(window)
        from helixgen.naming import slugify

        wav = cap_root / f"{len(results):02d}-{slugify(label) or 'target'}.wav"
        try:
            with _stimulus_playing():
                m = AC.capture_and_analyze(
                    wav, seconds, skip_seconds=capture_skip,
                    device=capture_input, channels=capture_channels,
                    remix=capture_remix)
        except AudioMetricsError as e:
            # a capture failure mid-run is a real rig problem (device
            # unplugged, name changed) — not a target to skip past
            raise click.ClickException(str(e)) from e
        return _capture_fields(m, wav)

    def _check_source_level(entry: dict) -> None:
        """Flag a jack level no guitar produces. `gain_db` is a RATIO, so a
        wrong source level looks perfectly plausible in the results while
        making every derived trim an artifact of the playback volume — the
        one failure the numbers alone cannot show."""
        got = entry.get("input_db")
        if got is None or not entry.get("ok"):
            return
        ref = normalization.calibration.reference_input_db
        if ref is not None:
            if abs(got - ref) > 3.0:
                say(f"warning: the jack is reading {got:+.1f} dBFS but this "
                    f"rig was calibrated against {ref:+.1f} — something in "
                    f"the playback path changed, so this run is not "
                    f"comparable to earlier ones. Re-run `device calibrate`.")
            return
        low, high = PREFS.PLAUSIBLE_INPUT_DB
        if not (low <= got <= high):
            hotter = "hotter" if got > high else "quieter"
            say(f"warning: the jack is reading {got:+.1f} dBFS, far {hotter} "
                f"than an instrument-level source (a guitar sits around "
                f"{low:.0f}..{high:.0f}). Every trim below is an artifact of "
                f"the playback level, not of the tone. Run `device "
                f"calibrate`, or check the computer's output volume.")

    def _measured_detail(entry: dict) -> str:
        return (f"{entry['playing_seconds']:.1f}s playing"
                if measure_via == "meters"
                else f"{entry['analyzed_seconds']:.1f}s analyzed")

    try:
        if preset is not None:
            scope = "snapshots"
            body = read_hsp(preset)
            targets = NZ.snapshot_targets(body)
            if not targets:
                raise click.ClickException(
                    f"{preset} has no named snapshots to level-match "
                    f"(name them in the recipe/on the device first)")
            if len(targets) < 2 and target_db is None:
                raise click.ClickException(
                    "only one named snapshot — nothing to match it against "
                    "(give --target-db for an absolute target)")
            say(f"normalize (snapshot scope): {len(targets)} named "
                f"snapshot(s) in {preset}")
            expected_name = (body.get("meta") or {}).get("name")
            with HelixClient(ip, port) as h:
                # identity guard: the loop recalls snapshots on whatever tone
                # is ACTIVE — verify it IS this .hsp before measuring anything
                try:
                    active_info = h.active_preset()
                except HelixError:
                    active_info = None
                active_name = (active_info or {}).get("name")
                if not expected_name or not active_name:
                    say("warning: could not verify the device's ACTIVE "
                        "preset name — proceeding; make sure the active "
                        "tone IS this preset (device sync/install it first)")
                elif active_name != expected_name:
                    raise click.ClickException(
                        f"the device's ACTIVE preset is {active_name!r} "
                        f"(cid {active_info.get('cid')}), not this .hsp's "
                        f"{expected_name!r} — sync/install and select it "
                        f"first, then re-run")
                for idx, name in targets:
                    h.activate_snapshot(idx)
                    say(f"snapshot {idx} {name!r}: {play_prompt} for "
                        f"~{seconds:.0f}s ...")
                    entry = {"snapshot": idx, "name": name,
                             **_measure_target(name)}
                    _check_source_level(entry)
                    if entry["ok"]:
                        say(f"  measured {measured_label} "
                            f"{entry[measured_key]:+.2f} dB "
                            f"({_measured_detail(entry)})")
                        level = NZ.reference_output_level(body, idx)
                        entry["output_level_db"] = round(level, 1)
                        entry["total_db"] = round(
                            NZ.total_loudness(body, entry[measured_key], idx), 2)
                    else:
                        say(f"  warning: SKIPPED — {entry['reason']}")
                    results.append(entry)
                # leave the device on the preset's on-load snapshot
                active = ((body.get("preset") or {}).get("params")
                          or {}).get("activesnapshot", 0)
                try:
                    h.activate_snapshot(active if isinstance(active, int)
                                        and not isinstance(active, bool) else 0)
                except HelixError:
                    pass

            target, anchor = _normalize_resolve_target(results, target_db)
            _normalize_plan(results, target, tolerance_db)
            unreachable = _normalize_reachability(results, target,
                                                  tolerance_db)
            _normalize_say_unreachable(unreachable, say)
            if yes:
                for r in results:
                    if r.get("ok") and r["trim_db"]:
                        warnings.extend(NZ.apply_snapshot_trim(
                            body, r["snapshot"], r["trim_db"]))
                        r["applied"] = True
                if any(r["applied"] for r in results):
                    write_hsp(preset, body)
                    written.append(str(preset))
            anchor_json = ({"snapshot": anchor["snapshot"],
                            "name": anchor["name"]} if anchor else None)
            payload = {"scope": scope, "preset": str(preset)}
        else:
            scope = "setlist"
            # Membership comes from the DEVICE and the .hsp from the library
            # directory (2026-09-09 design). The retired path read desired
            # membership from the manifest and the CID from a per-device
            # observation file that only `device copy` ever refreshed — so a
            # reorganised Helix silently measured the WRONG preset until the
            # name guard below caught it. Resolving live removes the staleness
            # class entirely; the guard stays, because names are not unique.
            from helixgen.device import Container
            from helixgen.device.client import Cctp
            with HelixClient(ip, port) as h:
                sl_cid = h.resolve_setlist_cid(setlist)
                if sl_cid is None:
                    raise click.ClickException(
                        f"setlist {setlist!r} not found on the device "
                        f"(see `device setlist list`)")
                pool = {e.get("cid_"): str(e.get("name") or "")
                        for e in h.list_presets(Container.POOL, strict=True)}
                refs = sorted(
                    (m for m in h.list_container(sl_cid, strict=True)
                     if m.get("cctp") == Cctp.REFERENCE),
                    key=lambda m: m.get("posi", 1 << 30))
                # A reference whose pool row is missing (or unnamed) cannot be
                # measured, but it must be REPORTED as a skip, never silently
                # dropped: a run that quietly ignores a preset in the setlist
                # and still reports success is the exact silent-wrong-answer
                # failure this design exists to remove.
                targets = []
                for m in refs:
                    rcid = m.get("rcid")
                    nm = pool.get(rcid)
                    if nm:
                        targets.append((nm, rcid))
                    else:
                        say(f"warning: reference to cid {rcid} SKIPPED — no "
                            f"such preset in the pool listing (dangling "
                            f"reference)")
                        results.append({"tone": None, "cid": rcid, "path": None,
                                        "ok": False,
                                        "reason": "dangling setlist reference"})
                if not targets:
                    raise click.ClickException(
                        f"setlist {setlist!r} has no presets on the device")
                say(f"normalize (setlist scope): {len(targets)} tone(s) in "
                    f"{setlist!r}")
                # save the player's current selection; restored after the run
                try:
                    prev_cid = (h.active_preset() or {}).get("cid")
                except HelixError:
                    prev_cid = None
                for name, tone_cid in targets:
                    lib = _library_hsp_for(name)
                    hsp_path = str(lib) if lib else None
                    if not hsp_path:
                        say(f"warning: {name!r}: SKIPPED — no local .hsp in "
                            f"the library to write trims into")
                        results.append({"tone": name, "path": None,
                                        "ok": False,
                                        "reason": "no local .hsp"})
                        continue
                    h.load_preset(int(tone_cid))
                    # identity guard: names are not unique, so confirm the
                    # device loaded the preset we meant before measuring it
                    try:
                        loaded_name = (h.active_preset() or {}).get("name")
                    except HelixError:
                        loaded_name = None
                    if loaded_name and loaded_name != name:
                        say(f"warning: {name!r}: SKIPPED — cid {tone_cid} on "
                            f"the device is named {loaded_name!r}")
                        results.append({
                            "tone": name, "path": hsp_path, "ok": False,
                            "reason": f"device name mismatch: cid "
                                      f"{tone_cid} is {loaded_name!r}"})
                        continue
                    if not loaded_name:
                        say(f"warning: {name!r}: could not verify the "
                            f"loaded preset's name — proceeding")
                    say(f"tone {name!r}: {play_prompt} for "
                        f"~{seconds:.0f}s ...")
                    entry = {"tone": name, "path": hsp_path,
                             **_measure_target(name)}
                    _check_source_level(entry)
                    if entry["ok"]:
                        say(f"  measured {measured_label} "
                            f"{entry[measured_key]:+.2f} dB "
                            f"({_measured_detail(entry)})")
                        tone_body = read_hsp(Path(hsp_path))
                        level = NZ.reference_output_level(tone_body)
                        entry["output_level_db"] = round(level, 1)
                        entry["total_db"] = round(
                            NZ.total_loudness(tone_body, entry[measured_key]), 2)
                    else:
                        say(f"  warning: SKIPPED — {entry['reason']}")
                    results.append(entry)
                # best-effort: put the player's selection back
                if prev_cid is not None:
                    try:
                        h.load_preset(int(prev_cid))
                    except HelixError:
                        pass

            target, anchor = _normalize_resolve_target(results, target_db)
            _normalize_plan(results, target, tolerance_db)
            unreachable = _normalize_reachability(results, target,
                                                  tolerance_db)
            _normalize_say_unreachable(unreachable, say)
            if yes:
                for r in results:
                    if r.get("ok") and r["trim_db"]:
                        tone_body = read_hsp(Path(r["path"]))
                        warnings.extend(NZ.apply_base_trim(
                            tone_body, r["trim_db"]))
                        try:
                            write_hsp(Path(r["path"]), tone_body)
                        except OSError as e:
                            already = ("; trims ALREADY written to: "
                                       + ", ".join(written)
                                       if written else
                                       "; no files had been written yet")
                            raise click.ClickException(
                                f"failed writing {r['path']}: {e}{already}. "
                                f"Re-running normalize is safe — trims are "
                                f"sized from total loudness, so already-"
                                f"written files re-measure in band.") from e
                        written.append(r["path"])
                        r["applied"] = True
            anchor_json = {"tone": anchor["tone"]} if anchor else None
            payload = {"scope": scope, "setlist": setlist}
    except HelixError as e:
        raise click.ClickException(str(e)) from e
    except OSError as e:
        raise click.ClickException(str(e)) from e
    finally:
        # --capture-dir keeps the WAVs; without it they were scratch
        if tmp_cap_root is not None:
            import shutil

            shutil.rmtree(tmp_cap_root, ignore_errors=True)

    for w in warnings:
        say(f"warning: {w}")

    # library recording: a --yes run whose .hsp is a registered library
    # variant gets a `normalized` record on that variant's tone metadata --
    # the run parameters plus the FULL per-target telemetry, verbatim (in-
    # band zero trims included: they confirm level-match). Snapshot scope
    # records only a COMPLETE run (any skipped snapshot means the tone was
    # not fully level-matched); setlist scope records each measured-ok tone
    # with its own single target entry. Dry-run never writes metadata.
    library_recorded: list[dict] = []
    if yes:
        if scope == "snapshots":
            if results and all(r.get("ok") for r in results):
                library_recorded = _normalize_record_library(
                    [(str(preset), results)], scope=scope,
                    target_total_db=target, tolerance_db=tolerance_db,
                    seconds=seconds, source=source, measure_via=measure_via)
        else:
            entries = [(r["path"], [r]) for r in results if r.get("ok")]
            library_recorded = _normalize_record_library(
                entries, scope=scope, target_total_db=target,
                tolerance_db=tolerance_db, seconds=seconds, source=source,
                measure_via=measure_via)

    skipped = [r for r in results if not r.get("ok")]
    if as_json:
        payload.update({
            "source": source,
            "measure_via": measure_via,
            "mode": normalization.mode,
            "stimulus": str(stimulus_path) if stimulus_path else None,
            "seconds": seconds,
            "settings_from": settings_from,
            "target_total_db": round(target, 2),
            "anchor": anchor_json,
            "tolerance_db": tolerance_db,
            "dry_run": not yes,
            "targets": results,
            "unreachable": unreachable,
            "written": written,
            "library_recorded": library_recorded,
        })
        click.echo(json.dumps(payload, indent=2))
    else:
        anchor_desc = ("--target-db" if anchor_json is None else
                       f"anchor {anchor_json.get('name', anchor_json.get('tone'))!r}")
        click.echo(f"plan (target = {anchor_desc}, {target:+.2f} dB total "
                   f"loudness = measured {measured_label}, which already "
                   f"includes the output level in force):")
        for r in results:
            label = (f"snapshot {r['snapshot']} {r['name']!r}"
                     if scope == "snapshots" else f"tone {r['tone']!r}")
            if not r.get("ok"):
                click.echo(f"  {label}: SKIPPED ({r['reason']})")
            elif r["trim_db"]:
                state = "applied" if r["applied"] else "would trim"
                click.echo(f"  {label}: {r['total_db']:+.2f} dB total "
                           f"({r[measured_key]:+.2f} {measured_word} "
                           f"{r['output_level_db']:+.1f} level) — {state} "
                           f"{r['trim_db']:+.1f} dB")
            elif not r.get("reachable", True):
                # NOT "in band": its trim is zero because the target is out
                # of its reach, which is the opposite of already-correct.
                click.echo(f"  {label}: {r['total_db']:+.2f} dB total — "
                           f"UNREACHABLE (ceiling {r['ceiling_db']:+.2f} dB); "
                           f"left alone, fix the chain's gain staging")
            else:
                mark = " (anchor)" if r is anchor else ""
                click.echo(f"  {label}: {r['total_db']:+.2f} dB total — "
                           f"in band (±{tolerance_db:g} dB){mark}")
        if yes:
            if written:
                for p in written:
                    click.echo(f"wrote {p}")
                click.echo(
                    "run `helixgen device sync <setlist>` (or `device "
                    "install`) to rebuild the device copy — the trims are "
                    "written to the LOCAL .hsp only. Once synced, a "
                    "re-measure will read the new levels (the meter taps sit "
                    "downstream of the output gain).")
            else:
                click.echo("nothing to write (every target in band or skipped)")
            for rec in library_recorded:
                click.echo(f"recorded in library: {rec['tone']} "
                           f"(variant {rec['variant']})")
        else:
            click.echo("dry-run: no trims written — re-run with --yes to "
                       "write them into the .hsp")
    if skipped:
        raise SystemExit(1)


@device.command(name="link-key")
@click.option("--app", default=None, metavar="PATH",
              help="Path to Helix Stadium.app (default: autodetect in /Applications).")
@click.option("--timeout", type=float, default=180.0, show_default=True,
              help="Seconds to wait for you to import an IR in the app.")
@click.option("--keep-debug-app", is_flag=True, default=False,
              help="Leave the re-signed ~/Helix Stadium Debug.app in place.")
@click.option("--json", "as_json", is_flag=True, default=False,
              help="Emit the result as JSON.")
def device_link_key(app, timeout, keep_debug_app, as_json):
    """Capture the firmware 1.4 `hedit` SFTP key to ~/.helixgen/id_hedit (macOS).

    ONE-TIME LOCAL SETUP, not a device verb. App 1.4 stopped bundling the
    editor's SSH key and rotated it, which broke IR transfer (`pull-ir`,
    `list-irs`, `backup` IRs, `copy` with IRs). The 1.4 app writes the key to a
    temp file only at connect time, so this re-signs a debuggable copy of YOUR
    installed app, attaches, and watches it authenticate once while you import a
    new IR. The key is written to ~/.helixgen/id_hedit (which the engine finds
    automatically) — it stays on this machine and is never uploaded or shared.

    Needs the `linkkey` extra (`uv tool install --force
    'helixgen[device,linkkey]'`). macOS only. You must have the Helix Stadium
    app installed and your Stadium reachable (the import triggers a transfer).
    Steps are printed as it runs; when prompted, import ONE NEW IR (one the
    device does not already have) in the app's Cab IR browser.
    """
    from helixgen.device import linkkey as _lk
    _, HelixError = _client()
    # Progress goes to stderr so --json keeps stdout pure; and so the "import an
    # IR" prompt is visible in JSON mode too (otherwise the blocking wait looks
    # like a hang).
    try:
        res = _lk.capture(app=app, timeout=timeout,
                          keep_debug_app=keep_debug_app,
                          log=lambda m: click.echo(m, err=True))
    except HelixError as e:
        raise click.ClickException(str(e)) from e

    if as_json:
        click.echo(json.dumps(res, indent=2))
    elif res["ok"]:
        click.echo(f"\n✓ captured the hedit key to {res['dest']} ({res['mode']})")
        if res.get("fingerprint"):
            click.echo(f"  {res['fingerprint']}")
        if res.get("passphrase_set"):
            click.echo("  NOTE: the key is passphrase-protected; set "
                       "$HELIXGEN_HELIX_SSH_KEY handling is not wired for that "
                       "yet — report this.")
        click.echo("  IR transfer (pull-ir, list-irs, backup) now works — "
                   "verify with `helixgen device list-irs`.")
    else:
        click.echo("\n✗ no key captured — the app never authenticated. Make sure "
                   "you imported a NEW IR (one the device lacks) and the Stadium "
                   "is reachable, then re-run.")
    if not res["ok"]:
        raise SystemExit(1)


@device.command(name="live")
@click.option("--port-http", "http_port", type=click.IntRange(0, 65535),
              default=8765, show_default=True,
              help="Local port for the page (bound to 127.0.0.1 only). "
                   "0 picks a free port.")
@click.option("--no-open", is_flag=True, default=False,
              help="Do not open the page at all; just print its URL (for "
                   "agents).")
@click.option("--browser", "force_browser", is_flag=True, default=False,
              help="Open the page as a tab in your DEFAULT browser instead of "
                   "a standalone app window. By default, if a Chromium-family "
                   "browser (Chrome/Edge/Brave/Chromium) is installed, the "
                   "page opens in a chromeless app window with its own "
                   "profile (no 127.0.0.1 URL in your browser history), and "
                   "closing that window stops the editor.")
@click.option("--no-lock", "no_lock", is_flag=True, default=False,
              help="Do not take the advisory `editbuffer` device lock around "
                   "the page's writes (DANGEROUS: the page may then write "
                   "while another helixgen process is driving the device).")
@_device_option
def device_live(http_port: int, no_open: bool, force_browser: bool,
                no_lock: bool, ip: str, port: int) -> None:
    """Open the LIVE CHAIN EDITOR: a local browser page for dialing the ACTIVE
    tone by hand.

    The page shows the loaded tone as a horizontal signal chain, left to
    right — every block of every DSP path, inputs and outputs included,
    parallel sections as stacked lanes between their split and merge — with
    each parameter as a knob, switch or list and a bypass switch per block.
    On a wide window it is a four-pane Stadium-style shell (preset browser |
    horizontal canvas | model browser | knob editor); narrower, the model
    browser and knob editor collapse to the +Add popup and the focus dock.

    LONG-RUNNING: serves http://127.0.0.1:<port>/ until interrupted (Ctrl-C
    or SIGTERM). The first line printed is `live editor: <url>`. An agent
    should start this in the BACKGROUND, give the user the URL, and stop
    there: the human turns the knobs, and nothing about the page needs
    narrating.

    OPENING: by default the page opens in a standalone, chromeless app window
    (its own isolated profile, so no 127.0.0.1 URL clutters the user's browser
    history) when a Chromium-family browser is installed; closing that window
    stops the editor. Pass --browser to open it as a tab in the default
    browser instead, or --no-open to open nothing and just print the URL (what
    an agent running in the background should use).

    EVERY CONTROL WRITES TO THE DEVICE IMMEDIATELY — to the live edit buffer
    of whatever tone is loaded, heard at once. Values are sent in the param's
    RAW range and clamped to it (the device itself clamps nothing).

    Nothing persists until Save is pressed on the page (until then the page
    shows Unsaved, `device active` reports `edited`, and loading any preset
    discards the changes). Save is the hardware's own Save: it overwrites the
    ACTIVE tone's preset in place — a preset in the user pool; for a tone
    loaded from a setlist, the pool preset its setlist entry points at, so
    the save shows in every setlist holding it (a factory preset is refused —
    use `helixgen device save` to store the edit buffer as a new preset).
    The tone LIBRARY is NOT updated: after a Save the library's `.hsp` for
    that tone is stale, a later `device copy` of it would overwrite the
    tweaks, and `helixgen device to-hsp` is how the device's version comes
    back into the library.

    The page follows the device: a knob turned on the hardware, a footswitch
    bypass, a snapshot or preset switch (from the hardware, HX Edit or
    another helixgen verb) shows up without a reload. Undo / redo (Ctrl/Cmd+Z,
    Ctrl/Cmd+Shift+Z) re-write the previous value; a knob drag is one undo
    step; history clears when the preset or the snapshot changes.

    No structural editing: no adding, removing or moving blocks, no model
    swaps. Only each block's primary model is shown — not a dual cab's
    second cab, nor harness settings such as Trails.

    Needs firmware 1.4 or later (the page relies on the device acknowledging
    every live write, which older firmware does not do for bypass).

    LIBRARY DRAWER: the page also carries the tone/IR LIBRARY drawer (this
    supersedes the removed `helixgen library ui`): browse and search the
    authored library, see how each tone lines up with the connected Helix
    ("changed" badges, content diffs, stale-after-save reconcile), and
    reconcile the two — copy a tone to the device, pull a device preset back
    into the library, manage setlists, push / rename / delete IRs. Edit on a
    drawer row loads that tone and follows it in the chain editor. Diff badges
    are cached per device and refreshed in the background. On a wide window the
    browser is a PERSISTENT left pane (Stadium's preset column); below that the
    slide-out drawer is the fallback.

    OFFLINE COLD START: the page binds and serves with NO device present — the
    chain shows disconnected, the drawer's computer side (browse, search,
    filters) works, and its device actions stay disabled. A background
    discovery loop connects a Stadium when one appears (or wakes); no restart.

    LOCKING: NO advisory scope is held for the page's lifetime. Each write
    takes only the scope it needs, only while it runs: `editbuffer` for a knob
    turn (released about 2 s after the last change), `library` for a drawer
    copy / setlist edit, `irs` for an IR push — exactly the scopes the matching
    `device` verbs take. So other helixgen processes keep working while the
    page is open — an agent can generate and `device copy` tones onto the
    device, and the drawer follows those writes via its content-store
    subscriber (badges update, no reload). If another helixgen process is
    writing the same scope at that instant, the page's write is refused and it
    says who is driving; retry. With $HELIXGEN_LOCK_TOKEN set, the page writes
    under that session (other verbs carrying the token pass through its lease),
    and a token whose session is gone stops the page's writes just as it stops
    any other verb.
    """
    import errno
    import signal
    import threading
    import webbrowser

    from helixgen import home
    from helixgen.device import discovery as _discovery
    from helixgen.device.subscribe import HelixSubscriber
    from helixgen.liveedit import server as _server
    from helixgen.liveedit import window as _window
    from helixgen.liveedit.diffcache import DiffCache, default_path
    from helixgen.liveedit.drawer import LibraryDrawer
    from helixgen.liveedit.lease import EditLease
    from helixgen.liveedit.reconcile import run_reconcile
    from helixgen.liveedit.session import LiveError, LiveSession

    HelixClient, HelixError = _client()

    # COLD START (hgc, task 8/9): the page binds and serves with NO device —
    # the chain shows disconnected, the library drawer works offline — and a
    # background discovery loop connects a Stadium when (and if) one appears.
    session = LiveSession(None, liveness=True)     # no device yet; lease on connect
    drawer = LibraryDrawer(home.library_dir())     # client + cache wired on connect

    stop_evt = threading.Event()
    _win: list = []  # app-window child(ren) to close when the server stops (hgc-a7h)
    # shared across the discovery/connect thread and this one
    state: dict = {"srv": None, "infra": False, "h": None, "libc": None,
                   "rejected": set()}

    def _push_badge(cid, verdict) -> None:
        session.emit_library({"kind": "badge", "cid": cid, "diff": verdict})

    def _reconcile() -> None:
        with contextlib.suppress(Exception):
            run_reconcile(drawer, on_update=_push_badge,
                          should_stop=stop_evt.is_set)

    def _settle(cid) -> None:
        """A device save re-verifies that preset's diff off the subscriber
        thread (resolve_diff takes the shared library-client lock), then pushes
        the settled badge to the page."""
        def _run() -> None:
            with contextlib.suppress(Exception):
                verdict = drawer.resolve_diff(cid)
                if drawer.cache is not None:
                    with contextlib.suppress(Exception):
                        drawer.cache.save()
                _push_badge(cid, verdict)
        threading.Thread(target=_run, daemon=True).start()

    def _connect(found_ip: str) -> None:
        """Bring a found device up: firmware gate, read the edit buffer, and
        (first time only) wire the library drawer, advisory lease, subscriber
        and diff reconcile. Tolerant of a flaky device — any failure returns
        and the discovery loop retries."""
        if found_ip in state["rejected"]:
            return
        try:
            h = HelixClient(found_ip, port).connect()
        except Exception:  # noqa: BLE001 — asleep/unreachable: the loop retries
            return
        try:
            pi = h.product_info() or {}
            fw = pi.get("firmware") or ""
            parts = tuple(int(x) for x in fw.split(".")[:2])
        except Exception:  # noqa: BLE001 — unknown firmware: let it try
            pi, parts = {}, ()
        if parts and parts < (1, 4):
            click.echo(f"note: {found_ip} reports firmware {fw}; `device live` "
                       "needs 1.4 or later. Ignoring this device.", err=True)
            state["rejected"].add(found_ip)
            with contextlib.suppress(Exception):
                h.close()
            return
        dev_ip = getattr(h, "ip", None) or found_ip
        session.lease = EditLease(dev_ip, enabled=not no_lock)
        try:
            session.connect_device(h)              # read the live edit buffer
        except LiveError:
            with contextlib.suppress(Exception):
                h.close()
            return                                 # keep discovering
        old, state["h"] = state.get("h"), h        # drop a stale client (reconnect)
        if old is not None and old is not h:
            with contextlib.suppress(Exception):
                old.close()
        if state["infra"]:
            return                                 # subscriber etc. already running
        state["infra"] = True
        click.echo(f"live editor: connected to {dev_ip}")

        # The drawer runs on its OWN client (the editor's is single-threaded
        # and busy with writes). It holds NO lifetime library/irs lease — each
        # drawer write takes only its own scope, transiently, in the server's
        # action handler (see liveedit.server + drawer.ACTION_SCOPES) — so
        # other helixgen processes (an agent pushing tones, say) keep working
        # while the page is open, and the page follows their writes via the
        # content-store subscriber below.
        serial = pi.get("serial")
        libc = HelixClient(found_ip, port).connect()
        state["libc"] = libc
        cache = DiffCache(default_path(serial)) if serial else None
        drawer.connect(lambda: libc, cache)
        # One subscriber for the editor's lifetime: zmq reconnects its SUB
        # socket across device drops, so a later drop + rediscovery reuses it.
        # It also routes content-store events to the drawer (live badge/add/
        # remove deltas over SSE; a save re-verifies its diff off-thread).
        sub = HelixSubscriber(dev_ip, ports=(2001, 2003))
        threading.Thread(
            target=_server.run_subscriber, args=(state["srv"], sub),
            kwargs={"session": session, "drawer": drawer,
                    "push": session.emit_library, "schedule": _settle},
            daemon=True).start()
        threading.Thread(target=_reconcile, daemon=True).start()

    def _discover():
        """One discovery attempt -> a device ip or None. --ip / a persisted
        record resolves instantly; otherwise one light mDNS browse."""
        try:
            return _discovery.resolve_ip(ip, warn=False)
        except Exception:  # noqa: BLE001 — no record/flag: try the network
            pass
        try:
            cands = _discovery.mdns_discover(timeout=1.0)
        except Exception:  # noqa: BLE001 — multicast blocked/denied: no hit
            cands = []
        return cands[0].ip if cands else None

    def _ready(url: str, srv=None) -> None:
        state["srv"] = srv
        click.echo(f"live editor: {url}")
        click.echo("every control on the page writes to the device; "
                   "Ctrl-C here stops the editor.")
        sys.stdout.flush()
        if not no_open:
            proc = None
            if not force_browser:
                on_exit = srv.shutdown if srv is not None else None
                proc = _window.launch(url, on_exit=on_exit)
                if proc is not None:
                    _win.append(proc)      # so Ctrl-C can close it (hgc-a7h)
            if proc is None:
                webbrowser.open(url)       # --browser, or no Chromium installed
        # serving now: start looking for a device (connects when one appears)
        threading.Thread(
            target=lambda: _server.run_discovery(
                _discover, _connect, connected=lambda: session.connected,
                should_stop=stop_evt.is_set),
            daemon=True).start()

    def _term(*_a):
        raise KeyboardInterrupt

    for sig in ("SIGTERM", "SIGHUP"):              # stop cleanly when killed
        try:
            signal.signal(getattr(signal, sig), _term)
        except (ValueError, AttributeError):
            pass                                   # not the main thread / no such signal

    try:
        _server.serve(session, "127.0.0.1", http_port, on_ready=_ready,
                      drawer=drawer)
    except OSError as e:
        if e.errno in (errno.EADDRINUSE, errno.EACCES):
            raise click.ClickException(
                f"could not serve the page on 127.0.0.1:{http_port} ({e}) — is "
                "another `helixgen device live` already running? Pass "
                "--port-http to use a different port.") from e
        if e.errno == errno.EPIPE:
            return                                 # our stdout went away: just stop
        raise click.ClickException(str(e)) from e
    finally:
        stop_evt.set()
        for proc in _win:                          # close a dead 127.0.0.1 window
            _window.terminate(proc)
        lease = session.lease
        if lease is not None:
            with contextlib.suppress(Exception):
                lease.release(final=True)
        for c in (state["h"], state["libc"]):
            if c is not None:
                with contextlib.suppress(Exception):
                    c.close()
