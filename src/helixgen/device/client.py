"""HelixClient — network control of a Line 6 Helix Stadium over the LAN.

Speaks the editor's own protocol: OSC messages over ZeroMQ (ZMTP 3.0), msgpack
blob payloads.  Connects a DEALER to the device's ROUTER on port 2002 for
request/response RPC.  See ``docs/helix-protocol.md`` for the wire format.

``pyzmq`` and ``msgpack`` are imported lazily so importing helixgen without the
``device`` extra never fails; construct/connect raises a clear error instead.
"""
from __future__ import annotations

import contextlib
import itertools
import logging
import struct
import time
from enum import IntEnum
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .osc import osc_encode, parse_osc_message
from . import content as _content
from . import agenda as _agenda
from . import settings as _settings
from . import globaleq as _globaleq
from . import mixer as _mixer
from . import defs as _defs
from . import irmd as _irmd

logger = logging.getLogger(__name__)


class _ConnectionDropped(Exception):
    """Internal signal: a send/recv raised the zmq error type mid-RPC — a likely
    connection drop that _rpc should try to recover from by reconnecting."""


class Container(IntEnum):
    """Top-level device content containers (addressed by negative cid)."""

    FACTORY = -1
    POOL = -2            # the preset pool; the ONLY container /CreateContent accepts
    SETLISTS_ROOT = -5   # holds the setlist items (cctp==1001); NOT a setlist itself
    USER_IRS = -11


class Cctp(IntEnum):
    """Content-type tags (the ``cctp`` field on a container item)."""

    PRESET = 1000
    SETLIST = 1001
    TEMPLATE = 1002
    REFERENCE = 1003   # a setlist entry pointing (rcid) at a pool preset


# ``/CreateContent`` ctype values. A container item's ``type`` field carries
# the ctype it was created with: presets are ``2`` (long-observed) and setlist
# items are ``1003`` (live-verified 2026-07-14 — /CreateContent(-5, pos, 1003,
# {name}) creates a working setlist; see the IR + library polish design spec).
CTYPE_PRESET = 2
CTYPE_SETLIST = 1003

_SLOT_LETTERS = "ABCD"


class HelixError(Exception):
    """A device RPC failed or the network client could not be used."""


class PropertyUnavailable(HelixError):
    """The device's firmware does not define this property key (fw 1.4 answers
    ``/getPropertyValue [reqid, key, b'', -21]``) — the key is absent, which
    is not a failed read."""


def slot_label(posi: Optional[int]) -> str:
    """Device ``posi`` -> Helix bank/slot label, e.g. 0 -> '1A', 5 -> '2B'."""
    if posi is None:
        return ""
    return f"{posi // 4 + 1}{_SLOT_LETTERS[posi % 4]}"


#: The device's per-DSP block grid size (slots 0..27; inputs sit at 0/14,
#: outputs at 13/27 on a Stadium XL).
GRID_SLOTS = 28

#: The "empty block" model. Setting a slot's model to this via ``/ModelSet``
#: makes the device DROP the block from ``blks`` entirely (leaving a hole,
#: nothing else shifts) — this is how :meth:`HelixClient.remove_block` deletes
#: a block. HW-decoded 2026-11-22 on a Stadium XL (fw 1.4.1): the ``clrb``
#: ``/doAgenda`` op recorded in ``docs/helix-protocol.md`` is a **no-op** in
#: every shape tried (standalone, the captured remove-split compound, instance-id
#: addressing), while ``swap``/``setm``/``movb`` in the same transport apply; and
#: ``/setSelectedBlock`` / ``/clrb`` are not known RPCs. The null model
#: (``HD2_AppNullModelMono`` 132 and ``...Stereo`` 96 behave identically — the
#: device drops the block regardless of width) is the working removal mechanism.
NULL_MODEL = 132  # HD2_AppNullModelMono

#: The device property carrying the ACTIVE preset's cid (discovered via
#: ``/MatchingPropertyDefinitionsGet``, live-verified 2026-07-15 fw 1.3.2:
#: it reflected the player's own panel selection before any network load,
#: and tracks ``/LoadPresetWithCID``).
ACTIVE_PRESET_KEY = "server.active.preset.id"


# Ack wait for a ``fast=True`` live write (hgc-58a): long enough to ride out
# LAN jitter (acks land in ~10 ms on a Stadium XL), short enough that a write
# the device silently dropped does not stall a live control for the full RPC
# timeout.
_FAST_ACK_WAIT = 0.5


def _status0(replies: "List[tuple]") -> bool:
    """True when a ``/status`` reply reports success. Unlike :meth:`HelixClient._ok`
    (which reads ``args[1]``), this reads the LAST arg as the status code, so it
    also handles replies that carry a device-allocated id before the code —
    e.g. ``/ControllerMIDISourceAdd`` answers ``/status [reqid, cid, 0]``. An
    ``/error`` reply is an explicit failure."""
    for addr, args in replies:
        if addr == "/error":
            return False
        if addr == "/status" and len(args) >= 2 and args[-1] == 0:
            return True
    return False


def _grid_slot(block: int) -> int:
    """Validate a public block coordinate (the device's DSP **grid slot**).

    The live-ops wire commands (``/BlockEnableSet``, ``/ModelSet``,
    ``/ParamValueSet``, ``/ParamValueGet``) address a block by its grid
    slot — the int PAIRED with each block dict in the ``sfg_.flow[dsp].blks``
    flat list (0..27; e.g. inputs 0/14, outputs 13/27) — which is exactly
    what ``device blocks`` / :meth:`HelixClient.edit_buffer_blocks` now
    report, passed through unchanged.

    ERRATUM (2026-07-15, fw 1.3.2) to the 2026-07-14 ``(key-1)/2`` finding:
    that formula translated the block's *flat-list position* and only
    coincided with the true slot while a chain occupies contiguous slots
    from 0. HW-proof: ``/ParamValueGet`` answers at the paired key (output
    block ``gain`` pid 2 read 6.0 dB at slot 13) and a ``/ParamValueSet``
    at slot 13 landed and read back, while the formula index addressed the
    wrong slot whenever the grid had gaps (the root cause of the "output
    block set-param always fails" live finding).
    """
    k = int(block)
    if not 0 <= k < GRID_SLOTS:
        raise HelixError(
            f"block {block!r} is not a DSP grid slot (int 0..{GRID_SLOTS - 1})"
            " — use the coordinates printed by `device blocks`")
    return k


class _RawOps:
    """The raw, model-blind protocol primitives, namespaced off a client as
    ``client._raw``.

    These are composable but easy to misuse (they will happily orphan a
    referenced pool preset, or try a /CreateContent the device rejects). Prefer
    the model-correct public methods on :class:`HelixClient`
    (``install_into_pool`` / ``reference_into_setlist`` / ``remove_reference`` /
    ``mirror_setlist``). Each op here just delegates to the ``_``-prefixed
    method that holds the real body.
    """

    def __init__(self, client: "HelixClient"):
        self._c = client

    def create_content(self, container: int, pos: int, name: str,
                       ctype: int = 2) -> Optional[int]:
        return self._c._create_content(container, pos, name, ctype)

    def create_copy(self, container: int, src_cids: Sequence[int], pos: int) -> bool:
        return self._c._create_copy(container, src_cids, pos)

    def create_from(self, src_cid: int, container: int, pos: int) -> Optional[int]:
        return self._c._create_from(src_cid, container, pos)

    def set_content_data(self, cid: int, blob: bytes) -> bool:
        return self._c._set_content_data(cid, blob)

    def delete(self, container: int, cids: Sequence[int]) -> bool:
        return self._c._delete(container, cids)

    def save_preset_with_cid(self, cid: int, block_count: int = 0) -> bool:
        return self._c._save_preset_with_cid(cid, block_count)

    def save_edit_buffer_to(self, container: int, pos: int, name: str, *,
                            prechecked_empty: bool = False) -> Optional[int]:
        return self._c._save_edit_buffer_to(container, pos, name,
                                            prechecked_empty=prechecked_empty)

    def push_to_slot(self, container: int, pos: int, name: str,
                     blob: bytes, *,
                     prechecked_empty: bool = False) -> Optional[int]:
        return self._c._push_to_slot(container, pos, name, blob,
                                     prechecked_empty=prechecked_empty)


class HelixClient:
    def __init__(self, ip: Optional[str] = None, port: int = 2002,
                 *, connect_settle: float = 0.6, rpc_timeout: float = 2.0,
                 reconnect_tries: int = 3, reconnect_backoff: float = 0.5,
                 connect_retry_attempts: int = 4,
                 connect_retry_base_delay: float = 0.5,
                 connect_retry_max_delay: float = 4.0):
        if ip is None:
            # #74 resolution chain ($HELIXGEN_HELIX_IP > persisted device
            # record) — there is NO hardcoded default IP. Fails fast with
            # an instructive HelixError instead of stalling on a connect.
            from helixgen.device import discovery

            try:
                ip = discovery.resolve_ip()
            except discovery.IPResolutionError as e:
                raise HelixError(str(e)) from e
        self.ip = ip
        self.port = port
        self.connect_settle = connect_settle
        self.rpc_timeout = rpc_timeout
        # bounded auto-reconnect on a mid-RPC connection drop (the Stadium's
        # network stack is flaky). Backoff grows per attempt.
        self.reconnect_tries = reconnect_tries
        self.reconnect_backoff = reconnect_backoff
        # bounded retry of the connect-time TCP preflight: rides out a transient
        # drop that is back a few seconds later (the flaky Stadium LAN). Defaults
        # mirror preferences.ConnectRetry; the CLI resolves per-session overrides.
        self.connect_retry_attempts = connect_retry_attempts
        self.connect_retry_base_delay = connect_retry_base_delay
        self.connect_retry_max_delay = connect_retry_max_delay
        self._rid = itertools.count(1000)
        # the request id of the most recent RPC sent (None before the first).
        # The device echoes edit-buffer writes on the 2001 stream with `seq`
        # equal to this id, which lets a live UI recognise its own echoes.
        self.last_request_id: Optional[int] = None
        self._zmq = None
        self._ctx = None
        self.sock = None
        self.poller = None
        # raw protocol primitives live behind this namespace (see _RawOps).
        self._raw = _RawOps(self)
        # nesting depth of an active mutating() 2001-subscription context.
        self._mutating = 0
        # settle time after opening the mutating() subscriber (see mutating()).
        self.mutate_settle = 0.6
        # bounded settle between the retries of the confirming re-list that
        # decides whether a /CreateContent actually landed (#38; the container
        # index lags a just-completed write). Budgeted to match the other
        # lag-absorbing loop over the same index (maintenance.
        # resolve_device_ir_live) — under-waiting here turns a landed write
        # into a confident "it failed", and a retry then duplicates content.
        self.create_confirm_delay = 0.4
        self.create_confirm_tries = 5

    # -- lifecycle ---------------------------------------------------------
    def _load_zmq(self):
        try:
            import zmq
        except ImportError as exc:
            raise HelixError(
                "the device feature needs pyzmq; install with "
                "`pip install 'helixgen[device]'`"
            ) from exc
        return zmq

    def _load_msgpack(self):
        try:
            import msgpack
        except ImportError as exc:
            raise HelixError(
                "the device feature needs msgpack; install with "
                "`pip install 'helixgen[device]'`"
            ) from exc
        return msgpack

    def _open_socket(self) -> None:
        """Create the DEALER socket + poller and settle for the ZMTP handshake.

        Shared by :meth:`connect` and :meth:`reconnect`. Deliberately performs
        NO ``verify`` read — that lives in ``connect`` so a reconnect can't
        recurse back through ``_rpc`` while it is mid-recovery.
        """
        zmq = self._load_zmq()
        try:
            self._zmq = zmq
            self._ctx = zmq.Context.instance()
            self.sock = self._ctx.socket(zmq.DEALER)
            self.sock.setsockopt(zmq.LINGER, 0)
            self.sock.connect(f"tcp://{self.ip}:{self.port}")
            self.poller = zmq.Poller()
            self.poller.register(self.sock, zmq.POLLIN)
        except zmq.ZMQError as exc:
            raise HelixError(f"could not open device socket: {exc}") from exc
        time.sleep(self.connect_settle)  # let the ZMTP handshake complete

    def connect(self, verify: bool = True) -> "HelixClient":
        """Open the DEALER socket. If ``verify``, confirm a device actually
        answers (a lazily-connected socket to a dead/wrong host never errors on
        its own, which would otherwise make every read look like an empty
        result).

        A plain-TCP preflight runs first (hgc-7he): ZeroMQ retries a refused
        or privacy-blocked connect silently, so without it every failure
        mode collapsed into the generic "no Helix Stadium answered" — a
        macOS Local Network denial included."""
        from helixgen.device import discovery

        self._load_zmq()       # a missing extra stays the first error
        self._load_msgpack()
        why = discovery.connect_retry(
            self.ip, self.port,
            attempts=self.connect_retry_attempts,
            base_delay=self.connect_retry_base_delay,
            max_delay=self.connect_retry_max_delay,
            timeout=self.rpc_timeout)
        if why:
            raise HelixError(
                f"no Helix Stadium reachable at {self.ip}:{self.port} — {why}")
        self._open_socket()
        if verify and self.get_ref(Container.POOL) is None:
            self.close()
            raise HelixError(
                f"no Helix Stadium answered at {self.ip}:{self.port} "
                "(wrong IP, device off, or Remote Access disabled?)")
        return self

    def reconnect(self) -> "HelixClient":
        """Tear down and re-open the DEALER socket/poller after a suspected
        connection drop. Re-creates the socket and re-settles WITHOUT the
        ``verify`` read-loop (which would re-enter ``_rpc`` mid-recovery)."""
        self.close()
        self._open_socket()
        return self

    def close(self) -> None:
        if self.sock is not None:
            self.sock.close()
            self.sock = None

    def __enter__(self) -> "HelixClient":
        return self.connect()

    def __exit__(self, *exc) -> None:
        self.close()

    # -- core RPC ----------------------------------------------------------
    def _rpc(self, addr: str, args: Sequence, *,
             first_wait: Optional[float] = None, settle: float = 0.4,
             raw_blobs: bool = False) -> List[tuple]:
        """Send a command (a request id is prepended) and gather reply frames.

        Returns a list of ``(reply_addr, decoded_args)`` whose first arg matches
        our request id.  Blob args are msgpack-decoded unless ``raw_blobs`` is
        set (then they stay as raw ``bytes`` — used for the ``_sbepgsm`` blob).
        """
        if self.sock is None:
            raise HelixError("client is not connected; call connect() first")
        if first_wait is None:
            first_wait = self.rpc_timeout
        # Bounded auto-reconnect: only an ACTUAL send/recv exception (the zmq
        # error type, surfaced as _ConnectionDropped) triggers a reconnect+retry
        # cycle. An empty reply is NOT treated as a drop (some commands reply
        # with nothing) — it just returns [] as before. This conservative rule
        # avoids false retries while still recovering from a dead socket.
        attempt = 0
        while True:
            try:
                return self._rpc_send_recv(
                    addr, args, first_wait=first_wait, settle=settle,
                    raw_blobs=raw_blobs)
            except _ConnectionDropped as drop:
                attempt += 1
                if attempt > self.reconnect_tries or self.sock is None:
                    raise HelixError(
                        f"device connection lost after {self.reconnect_tries} "
                        "reconnect attempts; if this persists, reboot the Helix"
                    ) from drop.__cause__
                logger.warning(
                    "device connection dropped mid-RPC (%s); reconnect attempt "
                    "%d/%d", drop.__cause__, attempt, self.reconnect_tries)
                time.sleep(self.reconnect_backoff * attempt)
                self.reconnect()

    def _rpc_send_recv(self, addr: str, args: Sequence, *,
                       first_wait: float, settle: float,
                       raw_blobs: bool) -> List[tuple]:
        """One send + reply-gather pass. Raises :class:`_ConnectionDropped` if a
        send/recv raises the zmq error type (so :meth:`_rpc` can reconnect and
        retry); a malformed reply still raises :class:`HelixError` directly (it
        is a protocol fault, not a connection drop, and must not retry)."""
        # zmq's exception type, or an empty tuple when a fake socket is injected
        zmq_error = getattr(self._zmq, "ZMQError", ()) if self._zmq else ()
        rid = next(self._rid)
        self.last_request_id = rid
        try:
            self.sock.send(osc_encode(addr, [("i", rid)] + list(args)))
        except zmq_error as exc:
            raise _ConnectionDropped() from exc
        replies: List[tuple] = []
        got = False
        while True:
            # Keep the full first_wait window until OUR reply lands; an
            # unsolicited frame must not shrink it to the settle window.
            events = dict(self.poller.poll(int((settle if got else first_wait) * 1000)))
            if not events:
                break
            try:
                raw = self.sock.recv()
            except zmq_error as exc:
                raise _ConnectionDropped() from exc
            i = raw.find(b"/")
            if i < 0:
                continue
            try:
                raddr, rargs, _ = parse_osc_message(raw, i)
                if raw_blobs:
                    dec = [v for _t, v in rargs]
                else:
                    dec = [_content.decode_blob(v) if t == "b" else v
                           for t, v in rargs]
            except (ValueError, IndexError, KeyError, RuntimeError) as exc:
                raise HelixError(f"malformed device reply: {exc}") from exc
            if dec and dec[0] == rid:
                replies.append((raddr, dec))
                got = True  # only our matching reply narrows the poll window
        return replies

    def _ok(self, replies: List[tuple]) -> bool:
        for addr, args in replies:
            if addr == "/status" and len(args) >= 2:
                return args[1] == 0
        return False

    # -- reads -------------------------------------------------------------
    def list_container(self, cid: int, *, strict: bool = False) -> List[Dict[str, Any]]:
        """List a container's items.

        With ``strict=False`` (the legacy default) a timeout or an undecodable
        reply silently reads as an empty/partial list — fine for interactive
        browsing, **catastrophic for destructive planning** (an "empty pool"
        makes every user IR look like an orphan to ``ir-prune``).
        ``strict=True`` distinguishes the failure modes:

        * zero reply frames (timeout / connection drop) → :class:`HelixError`;
        * a blob argument that failed msgpack decoding (truncated chunked
          reply) → :class:`HelixError`;
        * a genuine empty-array reply → ``[]``.

        Empty-position placeholders (no ``cid_``, no name; fw 1.4+) are never
        returned.
        """
        replies = self._rpc("/GetContainerContents", [("i", cid)])
        if strict and not replies:
            raise HelixError(
                f"no reply listing container {cid} (timeout or connection "
                "drop); refusing to treat it as empty — retry, and reboot the "
                "Helix if it persists")
        items: List[Dict[str, Any]] = []
        for _addr, args in replies:
            for a in args:
                if isinstance(a, list):
                    items.extend(x for x in a if isinstance(x, dict))
                elif isinstance(a, dict):
                    items.append(a)
                elif strict and isinstance(a, (bytes, bytearray)):
                    raise HelixError(
                        f"undecodable listing blob for container {cid} "
                        "(truncated chunked reply?); refusing a partial "
                        "listing — retry")
        # fw 1.4 (build 1341) lists EVERY position of a slotted container —
        # empty ones as placeholders with neither ``cid_`` nor ``name``. They
        # are not content: drop them so empty positions read as empty again.
        # (A NAMED row without a cid is kept — that is the "listed but no cid
        # reported" create-confirmation state, see push_to_slot.)
        items = [m for m in items if "cid_" in m or m.get("name")]
        return items

    def list_presets(self, container: int = Container.POOL, *,
                     strict: bool = False) -> List[Dict[str, Any]]:
        presets = [m for m in self.list_container(container, strict=strict)
                   if m.get("cctp") == Cctp.PRESET]
        presets.sort(key=lambda m: m.get("posi", 1 << 30))
        return presets

    def list_setlists(self, *, strict: bool = False) -> List[Dict[str, Any]]:
        """Return the device's real user setlists.

        A setlist is an item of type ``cctp==1001`` living inside the setlists
        root container ``-5``. (The old implementation swept a hard-coded
        ``(FACTORY, POOL, SETLISTS_ROOT)`` list of container ids — but ``-5`` is the
        *root*, not a setlist, so that was wrong.) Each returned dict carries at
        least ``cid_``, ``name``, ``posi``.
        """
        out = []
        for m in self.list_container(Container.SETLISTS_ROOT, strict=strict):
            if m.get("cctp") == Cctp.SETLIST:
                out.append(dict(m))
        out.sort(key=lambda m: m.get("posi", 1 << 30))
        return out

    def list_setlists_by_name(
        self, name: str, *, strict: bool = True,
        setlists: Optional[List[Dict[str, Any]]] = None,
    ) -> List[Dict[str, Any]]:
        """Every user setlist whose display name matches ``name``
        case-insensitively (``strip().casefold()`` on both sides), in device
        (posi) order.

        This is the single home for the setlist name-match (#52):
        ``resolve_setlist_cid`` takes the first result's cid, and the
        ``device reorder`` numeric-argument clash check needs the *full* match
        set (to warn/raise on a digit-named collision). Pass a pre-fetched
        listing as ``setlists=`` to filter it without a second RPC (the reorder
        path already holds one strict listing it also scans for cid membership);
        otherwise the listing is fetched via ``list_setlists(strict=strict)``.
        """
        want = name.strip().casefold()
        source = setlists if setlists is not None else self.list_setlists(strict=strict)
        return [m for m in source
                if str(m.get("name", "")).strip().casefold() == want]

    def resolve_setlist_cid(self, name: str, *, strict: bool = True) -> Optional[int]:
        """Case-insensitively match a user setlist by ``name`` and return its
        ``cid_`` (the positive setlist container id), or ``None`` if no setlist
        with that name exists on the device.

        ``strict`` (default ``True``) is threaded straight through to
        ``list_setlists`` — a timeout or an undecodable listing raises
        :class:`HelixError` instead of silently reading as "no setlist named
        that" (backlog #39). Every auto-creating caller (``device setlist
        create``'s pre-check, ``duplicate``'s destination check, ``sync``'s
        resolve step, ``import-hss``) depends on this: with a lenient read, a
        network hiccup could make an *existing* setlist look absent, and the
        caller would then mint a second, duplicate-named one. ``None`` from
        this method now means "definitively absent" (a clean listing that
        genuinely doesn't contain ``name``) — never "couldn't tell". Pass
        ``strict=False`` only for a deliberately best-effort/retry lookup
        (e.g. re-resolving a cid moments after a create, where the caller
        already has its own retry loop and a documented fallback)."""
        matches = self.list_setlists_by_name(name, strict=strict)
        return matches[0].get("cid_") if matches else None

    @staticmethod
    def _hex_hash(h: Any) -> Optional[str]:
        """Normalize a device IR hash (raw 16 bytes) to a 32-char hex string
        (== helixgen's ``irhash``). The string branch shares the reconciled
        normalizer with ``sftp._addcontent_hash`` (#53: validate len 32 +
        lowercase)."""
        if isinstance(h, (bytes, bytearray)):
            return _irmd.irmd_to_irhash(h)
        if isinstance(h, str):
            return _irmd.normalize_hash_string(h)
        return None

    def list_irs(self, *, strict: bool = False, settle: bool = True,
                 include_unusable: bool = False) -> List[Dict[str, Any]]:
        """Return the device's user IRs: ``{cid_, name, hash, mono, posi}``.

        ``hash`` is normalized to the 32-hex Stadium IR hash (== helixgen
        ``irhash``).

        ``settle=True`` (the default) wraps the read in :meth:`mutating`,
        which holds a 2001 change-stream subscription for the duration. That
        was believed to make the lagging ``-11`` index catch up promptly
        (#38 Task 4); hardware observation 2026-07-27 (fw 1.3.2) disproved
        it — the listing cache is never invalidated by watched-dir imports,
        subscribed or not, and only an RPC content write refreshes it
        (``sftp.push_ir`` nudges the cache that way after registering). The
        subscription therefore buys no convergence; it is kept only because
        removing it is an untested behavior change (backlog #97).
        ``settle=False`` skips it.

        This listing is **not** authoritative about absence — nothing forces
        the stale cache to refresh. A caller that needs a definitive "is this
        hash on the device?" must cross-check the point lookup; see
        :meth:`device_ir_hashes`'s ``verify``.

        ``include_unusable=True`` keeps a row whose hash cannot be normalized
        (with ``hash`` set to ``None``) instead of dropping it — for a caller
        whose ABSENCE decision must not be fooled by a row that failed to
        decode (``sftp.push_ir``'s wedge check). The skip/keep is warned
        either way.
        """
        ctx = self.mutating() if settle else contextlib.nullcontext()
        with ctx:
            listing = self.list_container(Container.USER_IRS, strict=strict)
        irs = []
        for m in listing:
            hh = self._hex_hash(m.get("hash"))
            if hh is None:
                # never silent (#38 Task 4): a row we can't normalize drops out
                # of the listing, which under-reports exactly like the lag this
                # method's subscription exists to avoid — and `strict` promises
                # a partial read is loud rather than decoding as "not there"
                logger.warning(
                    "device IR listing entry %r (slot %s) has an unusable hash "
                    "%r — the IR is on the device but its hash cannot be read "
                    "from this listing",
                    m.get("name"), m.get("posi"), m.get("hash"))
                if not include_unusable:
                    continue
            m = dict(m)
            m["hash"] = hh
            irs.append(m)
        irs.sort(key=lambda m: m.get("posi", 1 << 30))
        return irs

    def device_ir_hashes(self, *, verify: Optional[Sequence[str]] = None) -> set:
        """The set of IR hashes (hex) present on the device.

        ``verify`` — hashes the caller is about to declare **missing**. Each
        one absent from the (lag-prone, #38 Task 4) container listing is
        re-checked against :meth:`ir_path_for_hash`, the authoritative point
        lookup that reflects an import immediately. A hash the point lookup
        resolves is present: it is added to the result and the stale listing
        is logged as a warning rather than silently believed.

        The point lookup answers "the backing file is on the device", which
        the **wedged** state (file + path index resolving, no ``-11``
        registry entry; see ``maintenance.delete_device_ir``'s
        ``force_wedge``) satisfies without the IR being usable by a preset —
        so each such hit is put to :func:`confirm_ir_listed` (#93): still
        absent from a listing taken after a CONFIRMED cache refresh means
        wedged, and the hash is reported **missing** so an auto-upload path
        re-pushes it (``sftp.push_ir`` detects the wedge itself, removes the
        orphaned file, and re-imports — the report is self-healing). An
        unconfirmable check keeps trusting the point lookup: the lag case's
        false "missing" is the commoner and more misleading failure, and it
        must not regress (the #38 trade).

        The listing is **strict** (#40): a dropped or truncated ``-11`` reply
        must not decode as "the device has no IRs" and send every referenced
        hash down the point-lookup path — if the transport dropped the listing
        it is likely to drop the lookups too, and the caller would then be told
        the preset's IRs are all missing. A failed listing raises instead; both
        call paths (``bridge.check_irs`` under ``_install_hsp_open``, and the
        CLI) already handle :class:`HelixError`.
        """
        hashes = {m["hash"] for m in self.list_irs(strict=True)}
        for hh in (verify or ()):
            if hh in hashes:
                continue
            try:
                path = self.ir_path_for_hash(hh, strict=True)
            except HelixError as exc:
                logger.warning(
                    "IR %s is missing from the device's IR listing and the "
                    "path lookup failed (%s) — reporting it missing "
                    "unverified; re-run to confirm before acting on it", hh, exc)
                continue
            if not path:
                continue
            if confirm_ir_listed(self, hh):
                logger.warning(
                    "IR %s is missing from the device's IR listing but "
                    "resolves to %s — the container index is stale; treating "
                    "the IR as present (backlog #38)", hh, path)
                hashes.add(hh)
            else:
                logger.warning(
                    "IR %s resolves to %s but stays absent from a freshly "
                    "refreshed IR listing — it is WEDGED (file present, not "
                    "registered) and unusable by a preset; reporting it "
                    "missing so a re-upload can heal it (device push-ir "
                    "removes the orphaned file and re-imports; backlog #93)",
                    hh, path)
        return hashes

    def ir_path_for_hash(self, hash_hex: str, *,
                         strict: bool = False) -> Optional[str]:
        """Return the device's on-disk path for an IR ``hash`` (hex), or ``None``
        if the device doesn't have it registered.

        This is the **reliable** registration check — it reflects a newly
        imported IR immediately, unlike ``list_irs``/``/GetContainerContents``
        (whose container listing lags after a write). Uses the editor's own
        ``/IrPathForHashGet`` (16-byte blob arg).

        ``strict`` (#40, same contract as :meth:`list_container`) raises
        :class:`HelixError` when the device answered nothing **usable** — no
        reply at all, or replies none of which carried a path (a truncated or
        undecodable frame) — instead of collapsing either into the same
        ``None`` that means "not registered". Callers that use this lookup to *overturn* a missing
        verdict must pass it: the flaky transport is exactly the condition the
        cross-check exists to survive, and a silent false "missing" there
        re-uploads an IR the device already has."""
        try:
            blob = _irmd.irhash_to_irmd(hash_hex)
        except ValueError:
            return None
        replies = self._rpc("/IrPathForHashGet", [("b", blob)])
        for _addr, args in replies:
            # reply /xxxIrxPathForHash1 [reqid, path]; empty path == not present
            if len(args) >= 2 and isinstance(args[1], str):
                return args[1] or None
        if strict:
            # No reply at all AND a reply that carried no decodable path are the
            # same thing to a caller overturning a "missing" verdict: neither
            # answers the question, and collapsing either into the ``None`` that
            # means "not registered" re-uploads an IR the device already has. A
            # truncated/undecodable frame is the *likelier* transport failure,
            # so it must raise too — not just the empty-reply case.
            raise HelixError(
                f"/IrPathForHashGet for {hash_hex} returned no usable reply "
                f"({len(replies)} frame(s), none carrying a path) — cannot "
                f"tell whether the device has the IR")
        return None

    def get_ref(self, cid: int) -> Optional[Dict[str, Any]]:
        for _addr, args in self._rpc("/GetContentRef", [("i", cid)]):
            for a in args:
                if isinstance(a, dict):
                    return a
        return None

    def find_by_pos(self, container: int, pos: int, *,
                    strict: bool = False) -> Optional[Dict[str, Any]]:
        """Return the item occupying ``pos`` in ``container``, or ``None``.

        ``strict=False`` (the default) keeps the legacy behavior of
        ``list_container`` — a timeout/undecodable listing silently reads as
        "container empty", so an occupied slot can look free.  That is fine
        for a best-effort lookup, but every real caller of this method uses
        it to gate a **write**: "is slot ``pos`` empty, so it is safe to
        ``/CreateContent``/``/SetContentData`` into it?" (``device
        install``/``save``/``push``/``slots restore``).
        Under the lenient default, a silently-truncated listing would make an
        **occupied** slot look empty and let the write through — a positional
        collision, the same failure class backlog #40 fixed in
        ``_lowest_empty_posi``. Every such call site passes ``strict=True``.
        The one caller that intentionally wants the lenient default is
        ``_find_by_pos_retry`` (post-write cid recovery, see below) — it
        already has its own retry loop and doesn't need a listing failure to
        raise.
        """
        for m in self.list_container(container, strict=strict):
            if m.get("posi") == pos:
                return m
        return None

    def get_edit_buffer(self, *, fast: bool = False) -> bytes:
        """Return the current edit buffer as a raw ``_sbepgsm`` content blob.

        ``fast=True`` returns as soon as the reply lands instead of also
        draining the 0.4 s settle window (it still waits the full RPC timeout
        for the reply itself) — for a live UI that re-reads on every snapshot
        switch."""
        kw = {"settle": 0.0} if fast else {}
        for _addr, args in self._rpc("/EditBufferStateGet", [], raw_blobs=True, **kw):
            for v in args:
                if isinstance(v, (bytes, bytearray)) and bytes(v[:8]) == _content.MAGIC:
                    return bytes(v)
        raise HelixError("no edit-buffer blob in /getEditBufferState reply")

    def read_edit_buffer(self, *, fast: bool = False) -> Any:
        """Decode the current edit buffer into a nested dict (4CC string keys).
        ``fast``: see :meth:`get_edit_buffer`."""
        return _content.decode_content(self.get_edit_buffer(fast=fast))

    def get_content(self, cid: int) -> bytes:
        """Return preset ``cid``'s stored content blob **without activating it**.

        Sends ``/GetContentData [reqid, cid]`` — the non-activating GET
        counterpart to ``/SetContentData [cid, blob]`` — and returns the raw
        content blob. Unlike :meth:`get_edit_buffer` (which reads only the
        *active* edit buffer, and so requires a preceding :meth:`load_preset`
        that changes the musician's live tone), this reads any preset by cid and
        does NOT change the device's active preset.

        The device returns the **stored** content form
        (``\\xff\\xff\\xff\\xffpgsm``); the ``.sbe`` consumers
        (``device push`` / ``device restore``) accept it unchanged via
        :func:`content.to_content_data`. The large (~14 KB) reply is reassembled
        over multiple socket frames by the same ``_rpc`` reply-reader that
        :meth:`get_edit_buffer` relies on.
        """
        for _addr, args in self._rpc(
                "/GetContentData", [("i", int(cid))], raw_blobs=True):
            for v in args:
                if isinstance(v, (bytes, bytearray)) and bytes(v[:8]) in (
                        _content.MAGIC, _content.CONTENT_DATA_MAGIC):
                    return bytes(v)
        raise HelixError(
            f"no content blob in /GetContentData reply for cid {cid}")

    def product_info(self) -> Dict[str, Any]:
        """Device identity + firmware + storage (``/ProductInfoGet``).

        Read-only and side-effect free (part of the editor's connect
        handshake). The reply is a 4CC-keyed map; the full decoded map is
        returned under ``"raw"`` alongside curated fields:

        ``model`` (device's own name, e.g. ``"stadium"``), ``device_id``
        (numeric — 2490368 = Stadium XL), ``helixgen_model`` (helixgen's
        chassis key when recognized), ``serial``, ``firmware``
        (``"major.minor.patch"``), ``firmware_build``, ``firmware_date``
        (ISO date), ``sd_total_bytes`` / ``sd_available_bytes``.
        """
        import datetime as _dt

        from helixgen.controllers import STADIUM_XL_DEVICE_IDS

        for addr, args in self._rpc("/ProductInfoGet", []):
            if addr != "/getProductInfo" or len(args) < 2 or not isinstance(args[1], dict):
                continue
            raw = _content._keys_to_str(args[1])
            host = raw.get("host")
            if not isinstance(host, dict):
                host = {}
            vers = host.get("vers")
            if not isinstance(vers, dict):
                vers = {}
            device_id = host.get("id__")
            fw = None
            if all(vers.get(k) is not None for k in ("majo", "mino", "patc")):
                fw = f"{vers.get('majo')}.{vers.get('mino')}.{vers.get('patc')}"
            fw_date = None
            if isinstance(vers.get("date"), int):
                fw_date = _dt.datetime.fromtimestamp(
                    vers["date"], _dt.timezone.utc).date().isoformat()
            return {
                "model": host.get("name"),
                "device_id": device_id,
                "helixgen_model": (
                    "stadium_xl" if device_id in STADIUM_XL_DEVICE_IDS else None),
                "serial": host.get("snum"),
                "firmware": fw,
                "firmware_build": vers.get("buld"),
                "firmware_date": fw_date,
                "sd_total_bytes": host.get("sdts"),
                "sd_available_bytes": host.get("sdas"),
                "raw": raw,
            }
        raise HelixError("no /getProductInfo reply from device")

    # -- global settings / properties (reads) ------------------------------
    def _property_blob(self, addr: str, reply: str, key: str) -> bytes:
        """Send ``addr [reqid, key]`` and return the blob from ``reply``."""
        for raddr, args in self._rpc(addr, [("s", key)], raw_blobs=True):
            if raddr == reply:
                for v in args:
                    if isinstance(v, (bytes, bytearray)):
                        if not v and addr == "/PropertyValueGet":
                            code = args[-1] if isinstance(args[-1], int) else None
                            if code == -21:
                                raise PropertyUnavailable(
                                    f"property {key!r} is not defined on this "
                                    "device's firmware (status -21)")
                            raise HelixError(
                                f"empty value blob for property {key!r} "
                                f"(status {code})")
                        return bytes(v)
            if raddr == "/error":
                raise HelixError(
                    f"device rejected {addr} for {key!r}: "
                    f"{args[-1] if args else '?'}")
        raise HelixError(f"no blob in {reply} reply for property {key!r}")

    def get_property(self, key: str) -> _settings.PropertyValue:
        """Read a property's **current** value (``/PropertyValueGet``)."""
        return _settings.decode_value_blob(
            self._property_blob("/PropertyValueGet", "/getPropertyValue", key))

    def get_mixer_state(self) -> dict:
        """Read the **Matrix Mixer** (``server.mixer.state``) and decode it into
        the normalized per-output-layer shape (see
        :func:`helixgen.device.mixer.decode_mixer_state`).

        Read-only: the monitor mix is the device-global per-output monitor mix,
        unrelated to preset content. The write path is unproven and not sent.
        Raises :class:`PropertyUnavailable` if this firmware doesn't define the
        key, :class:`HelixError` on a device error, ``ValueError`` on a bad blob.
        """
        return _mixer.decode_mixer_state(
            self._property_blob("/PropertyValueGet", "/getPropertyValue",
                                _mixer.MIXER_KEY))

    # per-output master-enable keys use the long "phones" spelling, not the
    # codec's "pho" output key.
    _GLOBALEQ_ENABLE = {"qtr": "global.eq.qtr.enable",
                        "xlr": "global.eq.xlr.enable",
                        "pho": "global.eq.phones.enable"}

    def get_globaleq_state(self) -> dict:
        """Read the device's **Global EQ** connect-time snapshot
        (``global.eq.sync``) and decode it (see
        :func:`helixgen.device.globaleq.decode_sync`), then overlay each output's
        **live** master-enable read.

        The band/level values come from ``global.eq.sync``, which is **static** —
        it does not reflect ``set_globaleq`` writes (hardware-confirmed), so it is
        the device's connect-time state, honestly a seed not live truth. The three
        per-output master enables *are* live-readable (``global.eq.*.enable``), so
        they are read fresh and overlaid. Raises :class:`PropertyUnavailable` if
        the firmware lacks ``global.eq.sync``.
        """
        state = _globaleq.decode_sync(
            self.get_property("global.eq.sync").value)
        for okey, ekey in self._GLOBALEQ_ENABLE.items():
            out = state["outputs"].get(okey)
            if out is None:
                continue
            try:
                out["enable"] = bool(self.get_property(ekey).value)
            except (HelixError, OSError):
                pass            # keep the snapshot's enab; a missing key is non-fatal
        return state

    def set_globaleq_enable(self, output: str, on: bool) -> bool:
        """Toggle one output's **master** Global EQ enable (the live-readable
        ``global.eq.{qtr,xlr,phones}.enable`` property, not a band). ``output`` ∈
        ``qtr``/``xlr``/``pho``."""
        ekey = self._GLOBALEQ_ENABLE.get(output)
        if ekey is None:
            raise ValueError(f"unknown output {output!r}; want one of "
                             f"{list(self._GLOBALEQ_ENABLE)}")
        return self.set_property(ekey, "i", 1 if on else 0)

    def get_property_def(self, key: str) -> _settings.PropertyDef:
        """Read a property's definition — name, type, range, enum, default
        (``/PropertyDefWithKeyGet``). Self-describing catalog straight from the
        device."""
        d = _settings.decode_property_def(
            self._property_blob(
                "/PropertyDefWithKeyGet", "/keyPropertyDefinition", key))
        # fw 1.4 answers an undefined key with an all-empty def (key '', id
        # 0). Raise here so `settings set` never writes to a key that isn't
        # there (an empty def decodes as a rangeless float that accepts any number).
        if not d.key or not d.id:
            raise PropertyUnavailable(
                f"property {key!r} is not defined on this device's firmware "
                "(empty definition)")
        return d

    # -- writes (proven commands) -----------------------------------------
    def set_property(self, key: str, typ: str, value: Any) -> bool:
        """Write a property value (``/PropertyValueSet [reqid, ctx=0, blob]``).

        ``typ`` is ``'f'``/``'i'`` (from the property's definition). Returns
        ``True`` when the device replies ``/success [reqid, 0]``. Refuses keys
        whose write would sever this control channel (see
        :data:`settings.DANGEROUS_KEYS`).
        """
        _settings.guard_key(key)
        blob = _settings.encode_value_blob(key, typ, value)
        for addr, args in self._rpc("/PropertyValueSet", [("i", 0), ("b", blob)]):
            # fw <=1.3.2 acks /success [reqid, 0]; fw 1.4 acks
            # /status [reqid, 0, dirty] (field 3 = edit-buffer dirty flag).
            if addr in ("/success", "/status"):
                return len(args) >= 2 and args[1] == 0
            if addr == "/error":
                raise HelixError(
                    f"device rejected /PropertyValueSet for {key!r}: "
                    f"{args[-1] if args else '?'}")
        return False

    def set_globaleq(self, output: str, band: str, param: str,
                     value: Any) -> bool:
        """Write one **Global EQ** band parameter over the network.

        ``output`` ∈ ``qtr``/``xlr``/``pho``; ``band`` ∈ the seven band names
        (or ``""`` with ``param="level"`` for the output level); ``param`` ∈
        ``enable``/``freq``/``gain``/``q``/``slope``/``level``. Sends the
        variant ``/PropertyValueSet`` blob (see :mod:`helixgen.device.globaleq`).
        Returns ``True`` on ``/success`` code 0.

        Global EQ is **write-only** over the network — the device does not answer
        ``/PropertyValueGet`` for ``dsp.globaleq.*`` keys, so there is no
        read-back.
        """
        blob = _globaleq.encode_value_blob(output, band, param, value)
        for addr, args in self._rpc(
                "/PropertyValueSet", [("i", 0), ("b", blob)]):
            # fw <=1.3.2 acks /success [reqid, 0]; fw 1.4 acks
            # /status [reqid, 0, dirty] (field 3 = edit-buffer dirty flag).
            if addr in ("/success", "/status"):
                return len(args) >= 2 and args[1] == 0
            if addr == "/error":
                raise HelixError(
                    f"device rejected Global EQ write "
                    f"{output}.{band}.{param}: {args[-1] if args else '?'}")
        return False

    # -- live edit-buffer control (args decoded from the 2026-07-14 capture) --
    # These mutate the CURRENTLY ACTIVE tone. `_rpc` prepends the request id, so
    # the wire is exactly the decoded `[cmd, …]` shape; these commands reply on
    # the 2001 PUB stream (not a reqid-correlated /status), so `_rpc` returns []
    # and we report best-effort success once the frame is sent.

    def activate_snapshot(self, index: int) -> bool:
        """Recall a snapshot (0-based, 0..7) on the live device.

        ``/activateSnapshot [reqid, index]`` — the index is absolute.
        """
        i = int(index)
        if not 0 <= i <= 7:
            raise ValueError(f"snapshot index {index} out of range 0..7")
        self._rpc("/activateSnapshot", [("i", i)])
        return True

    def set_snapshot_name(self, index: int, name: str) -> bool:
        """Rename snapshot ``index`` (0..7) on the live device.

        ``/SetSnapshotName [reqid, snapshotIndex, name]`` → ``/status``
        (opcode decoded 2026-11-22, helix-protocol.md §SNAPSHOT NAME). The reply
        is ``/status`` only — no 2001 name echo is documented — so a caller that
        needs the new name reflected re-reads the buffer (``rename_snapshot``
        does via ``load()``).
        """
        i = int(index)
        if not 0 <= i <= 7:
            raise ValueError(f"snapshot index {index} out of range 0..7")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("snapshot name must be a non-empty string")
        self._rpc("/SetSnapshotName", [("i", i), ("s", name)])
        return True

    def set_snapshot_color(self, index: int, color: int) -> bool:
        """Set snapshot ``index``'s colour on the live device.

        ``/SnapshotColorSet [reqid, snapshotIndex, colr]`` → ``/status`` (opcode
        decoded 2026-11-23 by probing the device: the device RPC is the
        CamelCase ``/SnapshotColorSet``, not the app-internal ``/setSnapshotColor``
        which answers ``NOT known``). ``colr`` is an int index into the shared
        preset-colour palette (``maintenance.PRESET_COLORS``) — the same ``colr``
        attr snapshots carry in ``cg__.entt.snps[]``. HW-verified: the stored
        ``colr`` reflects the written value; reply is ``/status`` only, so a
        caller that needs it reflected re-reads the buffer."""
        i = int(index)
        if not 0 <= i <= 7:
            raise ValueError(f"snapshot index {index} out of range 0..7")
        c = int(color)
        self._rpc("/SnapshotColorSet", [("i", i), ("i", c)])
        return True

    def assign_snap_param(self, path: int, block: int, pid: int,
                          value: float, sub: int = 0) -> int:
        """Put a block param under per-snapshot control ("Snapshot Ctrl" ON) in
        the live edit buffer and return the device-allocated target id.

        ``/assignSnapParam [reqid, dsp, grid_slot, sub, paramId, value:f]`` —
        opcode captured 2026-11-23 from the Stadium Debug app (frida app-MITM;
        see ``docs/.../2026-11-23-snapshot-param-control-re-findings.md``). The
        device seeds ``value`` into every snapshot's ``tamv`` for the param,
        allocates a ``cg__.entt.trgs`` target (``type 2``) and adds it to the
        snapshot-tracked set (``ctm_.stid``). The reply is
        ``/status [reqid, allocatedTargetId, 0]`` — field 2 is the NEW target
        id, not a status code (contrast :meth:`remove_snapshot_target`), so a
        plain :func:`_status0` check would misread it; the 2001 echo is
        ``/assignSnapshotParam`` with the target id appended. ``value`` is in
        the param's own 0..1-style stored units (the same units
        :meth:`set_param`/:meth:`edit_buffer_params` use). Raises
        :class:`HelixError` if the device did not return a target id."""
        replies = self._rpc(
            "/assignSnapParam",
            [("i", int(path)), ("i", _grid_slot(block)), ("i", int(sub)),
             ("i", int(pid)), ("f", float(value))])
        for addr, args in replies:
            if addr == "/error":
                raise HelixError(f"/assignSnapParam failed: {args}")
            # Reply is [reqid, allocatedTargetId, ok]; field 2 is the id.
            if addr == "/status" and len(args) >= 2:
                tid = args[1]
                if isinstance(tid, int) and not isinstance(tid, bool):
                    return tid
        raise HelixError("the device did not return a target id for "
                         "/assignSnapParam")

    def remove_snapshot_target(self, target_id: int) -> bool:
        """Remove a snapshot target (turn "Snapshot Ctrl" OFF for the param or
        block it belongs to) from the live edit buffer.

        ``/removeSnapshotTarget [reqid, targetId]`` → ``/status [reqid, code,
        dirty]`` (opcode seen in the ModelSet cascade, byte-framing pinned
        2026-11-23). ``target_id`` is the ``cg__.entt.trgs[].id__`` of the target
        — resolve it for a param with :meth:`snapshot_param_target`. Success is
        read from field 2 (the status code) via :meth:`_ok`, NOT the trailing
        field, which is the edit-buffer dirty flag a mutating op can set.

        When a controller (MIDI/EXP/FS) shares the param's target, this
        **untracks** it from the snapshot set (``ctm_.stid``) and leaves the
        ``trgs`` target and the controller intact — HW-confirmed 2026-11-23."""
        return self._ok(self._rpc("/removeSnapshotTarget",
                                  [("i", int(target_id))]))

    def snapshot_param_target(self, path: int, block: int, pid: int,
                              sub: int = 0, *,
                              doc: Optional[dict] = None) -> Optional[int]:
        """The snapshot target id (``trgs[].id__``) a param is under, or ``None``
        if it is not snapshot-controlled.

        Resolves the param's block device-instance id (``eID_ == 28*dsp +
        grid_slot``, the device's canonical id; see ``untranscode``) and finds
        the ``type 2`` target with that entity, ``pid`` and model slot that is
        in the snapshot-tracked set (``ctm_.stid``). Pass ``doc`` to resolve
        against an already-read buffer; otherwise this reads it."""
        d = doc if doc is not None else self.read_edit_buffer()
        entt = (d.get("cg__") or {}).get("entt") or {}
        eid = 28 * int(path) + _grid_slot(block)
        tracked = {t for t in (entt.get("ctm_") or {}).get("stid") or []
                   if isinstance(t, int) and not isinstance(t, bool)}
        for t in entt.get("trgs") or []:
            if not isinstance(t, dict):
                continue
            tid = t.get("id__")
            if (t.get("eID_") == eid and t.get("pid_") == int(pid)
                    and t.get("type") == 2
                    and (t.get("slot") or 0) == int(sub)
                    and tid in tracked):
                return tid
        return None

    def set_block_enable(self, path: int, block: int, enable: bool, *,
                         fast: bool = False) -> bool:
        """Bypass/enable a block in the live edit buffer.

        ``/BlockEnableSet [reqid, dsp, grid_slot, enable]``. ``path`` = DSP
        index (0/1), ``block`` = the grid slot printed by ``device blocks`` /
        :meth:`edit_buffer_blocks`, sent unchanged (see :func:`_grid_slot`
        for the 2026-07-15 indexing erratum).

        ``fast=True`` is the live-control path (see :meth:`set_param`): wait
        only for the device's ack, skip the settle drain, and return whether
        the ack arrived. The default keeps the legacy contract (always
        ``True``; the change is confirmed by its 2001 echo).
        """
        args = [("i", int(path)), ("i", _grid_slot(block)),
                ("i", 1 if enable else 0)]
        if fast:
            return self._ok(self._rpc_fast("/BlockEnableSet", args))
        self._rpc("/BlockEnableSet", args)
        return True

    def _rpc_fast(self, addr: str, args: Sequence) -> List[tuple]:
        """One RPC that returns as soon as OUR ack lands — no settle drain.

        The default :meth:`_rpc` keeps polling ``settle`` (0.4 s) after the
        reply in case more frames follow; a live write has exactly one reply,
        so that drain is pure latency (614 ms vs 10 ms per ``/ParamValueSet``,
        measured on a Stadium XL 2026-11-12). The ack is still consumed, so
        the DEALER receive buffer stays clean."""
        return self._rpc(addr, args,
                         first_wait=min(self.rpc_timeout, _FAST_ACK_WAIT),
                         settle=0.0)

    def save_edit_buffer(self, cid: int) -> bool:
        """Persist the live edit buffer into the EXISTING preset ``cid``, in
        place (``/SavePresetWithCID`` — what the hardware's Save does).

        Overwrites that preset's stored content with whatever the edit buffer
        holds now; nothing is created, renamed or moved. The caller decides
        WHICH cid: pass the active preset's (:meth:`active_preset`) and check
        it lives in the user pool first — this does not. Returns ``False``
        when the device refuses or does not answer.
        """
        return self._save_preset_with_cid(int(cid))

    def set_block_model(self, path: int, block: int, model_id: int,
                        sub: int = 0) -> bool:
        """Set a block's model in the live edit buffer.

        ``/ModelSet [reqid, dsp, grid_slot, sub, modelId]``. ``block`` is
        the grid slot printed by ``device blocks`` (sent unchanged; see
        :func:`_grid_slot`). ``model_id`` is the numeric model id (see
        :mod:`helixgen.device.defs`). ``sub`` is the model's sub-position
        within the block: ``0`` is the primary model; ``1`` addresses a
        **dual-cab 2nd cab** (HW-confirmed 2026-11-22 — placing a cab with
        ``sub=1`` at an existing cab block's slot makes it a dual cab). The
        device rejects a cross-category swap; the app also re-attaches
        controllers + pushes the new model's param defaults (not replayed here).
        """
        self._rpc("/ModelSet",
                  [("i", int(path)), ("i", _grid_slot(block)), ("i", int(sub)),
                   ("i", int(model_id))])
        return True

    def move_block(self, path: int, src: int, dst: int) -> bool:
        """Move the block at grid slot ``src`` to slot ``dst`` on DSP ``path``
        in the live edit buffer (``/doAgenda [{movb}]``). Grid slots are
        ``device blocks`` coordinates (lane A = 0..13, lane B = 14..27).

        HW-validated for a within-lane move on DSP 0, where ``movb`` relocates
        the block, **exchanging** it with whatever occupies ``dst`` (an empty
        ``dst`` is a plain move). ``path`` is sent as the agenda ``flow`` on both
        ends (``flow`` == DSP index is confirmed for flow 0 only). Moving across
        to lane B (14..27) without the matching ``spld``/``jono`` wiring leaves
        an orphan block, so for parallel routing build the full split agenda via
        :meth:`do_agenda`; and to exchange two blocks the ``swap`` op is more
        direct. The device echoes ``/setEditBuffer`` (no reload).

        Raises :class:`HelixError` if ``src`` or ``dst`` is an input/output slot
        (0, 13, 14, 27) — those are fixed and not movable.
        """
        src_s, dst_s = _grid_slot(src), _grid_slot(dst)
        io = {0, 13, 14, 27}
        if src_s in io or dst_s in io:
            raise HelixError(
                f"move_block: slots {sorted(io)} are fixed input/output blocks "
                f"and cannot be moved (got src={src}, dst={dst})")
        return self.do_agenda([_agenda.move(
            bl_s=src_s, bl_d=dst_s, fl_s=int(path), fl_d=int(path))])

    def move_block_into_split(self, path: int, src: int, split_col: int,
                              join_col: int) -> bool:
        """Move the lane-A block at grid slot ``src`` INTO an existing split's
        lane B, appending it to the parallel series (the editor's drag-a-block-
        onto-a-parallel-lane). ``split_col``/``join_col`` are the split and join
        nodes' lane-A grid slots.

        Unlike a bare :meth:`move_block` into lane B — which ORPHANS the block —
        this bundles the ``movb`` with the ``spld``/``jono`` wiring in one
        ``/doAgenda`` so the device commits it (HW-validated; see
        :func:`helixgen.device.agenda.move_into_split`). The device echoes
        ``/setEditBuffer``; the caller re-reads to confirm.

        Raises :class:`HelixError` unless ``src`` is a lane-A processing slot
        (1..12) and ``split_col`` is a lane-A node below ``join_col``. This is the
        low-level op builder; the live-edit session derives the split/join slots
        from the buffer and enforces the 1-wide / after-join preconditions."""
        src_s = _grid_slot(src)
        last = _agenda.LANE_A_LAST - 1            # 12 = last lane-A processing slot
        if not 1 <= src_s <= last:
            raise HelixError(
                f"move_block_into_split: src must be a lane-A processing slot "
                f"1..{last} (got {src})")
        if not 1 <= split_col < join_col <= last:
            raise HelixError(
                f"move_block_into_split: need a lane-A split below its join in "
                f"1..{last} (got split={split_col}, join={join_col})")
        return self.do_agenda(
            _agenda.move_into_split(src_s, split_col, join_col, flow=int(path)))

    #: Node categories that are routing/endpoint, not a removable processing
    #: block. ``remove_block`` refuses these so a direct caller (the CLI verb,
    #: a script) cannot null a split/join node and orphan a parallel lane, or a
    #: flow endpoint. Keep in step with ``liveedit.session._NOT_ADDABLE``.
    _UNREMOVABLE_CATEGORIES = frozenset(
        {"input", "output", "split", "join", "none", "harness"})

    def remove_block(self, path: int, block: int) -> bool:
        """Remove the block at grid slot ``block`` on DSP ``path`` from the live
        edit buffer (the Stadium app's block-delete). Grid slots are ``device
        blocks`` coordinates (lane A = 0..13, lane B = 14..27).

        The device has **no working ``clrb`` agenda op** (HW-disproven on a
        Stadium XL, fw 1.4.1, 2026-11-22 — see :data:`NULL_MODEL`); removal is a
        ``/ModelSet`` of the slot to the Null model, which drops the block from
        ``blks`` entirely, leaving a **hole** (nothing else shifts, matching the
        offline ``remove-block`` verb and the hardware). The ``/ModelSet`` reply
        is not a success gate; this method does not re-read — like
        :meth:`move_block`, the caller verifies from the buffer (the live
        editor's :meth:`~helixgen.liveedit.session.LiveSession.remove_block`
        does).

        Reads the live buffer and **refuses** (raising :class:`HelixError`)
        unless the removal is unambiguously safe: ``block`` is a fixed
        input/output slot (0, 13, 14, 27); DSP ``path`` is absent; there is no
        block at the slot; or the block is a routing/endpoint node (split, join,
        input, output, none, harness) — nulling one would orphan a parallel
        lane. This guard lives here (not only in the session) so the ``device
        remove-block`` CLI verb is safe too — removal nulls a slot from **any**
        category, so the usual cross-category ``/ModelSet`` rejection does not
        protect a split node.
        """
        slot = _grid_slot(block)
        io = {0, 13, 14, 27}
        if slot in io:
            raise HelixError(
                f"remove_block: slots {sorted(io)} are fixed input/output "
                f"blocks and cannot be removed (got {block})")
        p = int(path)
        eb = self.read_edit_buffer(fast=True)
        flow = (eb.get("sfg_") or {}).get("flow") if isinstance(eb, dict) else None
        if not (isinstance(flow, list) and 0 <= p < len(flow)):
            raise HelixError(f"remove_block: no DSP path {path} in the edit buffer")
        raw = next((b for s, b in self._blks_pairs(flow[p]) if s == slot), None)
        mdls = raw.get("mdls") if isinstance(raw, dict) else None
        m0 = mdls[0] if isinstance(mdls, list) and mdls else None
        mid = m0.get("id__") if isinstance(m0, dict) else None
        if not isinstance(mid, int) or isinstance(mid, bool):
            raise HelixError(
                f"remove_block: no block at path {path} slot {block} to remove")
        cat = _defs.category_for(mid)
        if cat in self._UNREMOVABLE_CATEGORIES:
            raise HelixError(
                f"remove_block: a {cat!r} node is a routing or endpoint block "
                f"and cannot be removed (path {path} slot {block})")
        self.set_block_model(p, slot, NULL_MODEL)
        return True

    # -- live controller assignment (MIDI CC -> param; HW-pinned 2026-11-22) --
    # Decoded/validated by send-observe on a Stadium XL (fw 1.4.1); see
    # docs/superpowers/specs/2026-11-22-live-controller-assign-re-findings.md.
    def attach_param_controller(self, path: int, block: int, pid: int,
                                sub: int = 0) -> int:
        """Create a (sourceless) parameter controller on a block param in the
        live edit buffer and return the device-allocated controller id (``cid_``).

        ``/attachParamController [reqid, dsp, grid_slot, sub, paramId]`` — the
        device allocates a ``cg__.entt.ctrl`` (type 3 = param) + ``trgs`` leaf
        and replies ``[reqid, cid_, 0]``. ``block`` is the grid slot (same
        coordinate as :meth:`set_block_model` / :meth:`set_param`); the device
        records the block's own entity id on the target, so a reordered buffer
        still resolves. A source (:meth:`add_midi_cc_source`) must follow or the
        controller drives nothing. Raises :class:`HelixError` if the device does
        not return a controller id."""
        replies = self._rpc("/attachParamController",
                            [("i", int(path)), ("i", _grid_slot(block)),
                             ("i", int(sub)), ("i", int(pid))])
        for addr, args in replies:
            if addr == "/error":
                raise HelixError(f"/attachParamController failed: {args}")
            # Reply is [reqid, cid_, status]; trust the id only on status 0.
            if (addr == "/attachParamController" and len(args) >= 2
                    and (len(args) < 3 or args[-1] == 0)):
                cid = args[1]
                if isinstance(cid, int) and not isinstance(cid, bool):
                    return cid
        raise HelixError("the device did not return a controller id for "
                         "/attachParamController")

    def add_midi_cc_source(self, controller_cid: int, cc: int) -> bool:
        """Bind MIDI CC ``cc`` (0..127) as the incoming source of controller
        ``controller_cid`` (from :meth:`attach_param_controller`).

        ``/ControllerMIDISourceAdd [reqid, cid, blob]`` — the CC# is a
        big-endian uint16 at **byte offset 12** of a 20-byte blob (parity
        findings §6). The channel is the device's global MIDI base channel (not
        on the wire). Replies ``/status``; returns whether the device confirmed."""
        c = int(cc)
        if not 0 <= c <= 127:
            raise ValueError(f"MIDI CC must be 0..127, got {cc}")
        blob = bytearray(20)
        struct.pack_into(">H", blob, 12, c)
        return _status0(self._rpc("/ControllerMIDISourceAdd",
                                  [("i", int(controller_cid)), ("b", bytes(blob))]))

    def remove_controller(self, controller_cid: int) -> bool:
        """Remove a controller binding whole (``/removeController [reqid, cid]``)
        from the live edit buffer — the ``ctrl`` leaf and its source. Replies
        ``/status``; returns whether the device confirmed."""
        return _status0(self._rpc("/removeController",
                                  [("i", int(controller_cid))]))

    def set_controller_source(self, controller_cid: int, locl: int, ctxt: int,
                              source_type: int = 1) -> bool:
        """Bind a LOCAL (non-MIDI) source — an expression pedal or footswitch —
        as the incoming source of controller ``controller_cid`` (from
        :meth:`attach_param_controller`).

        ``/ControllerSourceSet [reqid, cid, source_type, locl, ctxt]`` — opcode
        captured 2026-11-23 from the Stadium Debug app (frida app-MITM; see
        ``docs/.../2026-11-23-controller-source-create-re-findings.md``). This is
        the command the ModelSet cascade only ever *echoes* as
        ``/setControllerSource`` — the echo spelling is NOT the command (it
        answers ``NOT known``). ``source_type`` is 1 for a local controller;
        ``(locl, ctxt)`` is the device source code — map a ``.hsp`` controller
        source id to it with ``transcode._controller_locl_ctxt`` (e.g. EXP1 →
        ``(42, 0)``, FS1 → ``(25, 1)``). The reply on 2002 is NOT ``/status`` but
        ``/setControllerSource [reqid, cid, srcId]`` (this family answers with the
        echo spelling); returns whether a reply for our request came back."""
        replies = self._rpc("/ControllerSourceSet",
                            [("i", int(controller_cid)), ("i", int(source_type)),
                             ("i", int(locl)), ("i", int(ctxt))])
        for addr, args in replies:
            if addr == "/error":
                return False
            if addr == "/setControllerSource" and len(args) >= 2:
                return True
        return False

    def set_cid_behavior(self, controller_cid: int, behavior: int) -> bool:
        """Set controller ``controller_cid``'s behaviour enum (``ctrl.behv``) on
        the device.

        ``/CidBehaviorSet [reqid, cid, behv]`` (captured 2026-11-23). ``behv`` is
        the ``transcode._BEHV_INDEX`` value: ``2`` = continuous (an expression
        pedal), ``0`` = latching (a footswitch), ``1`` = momentary, ``3`` =
        toedown. The 2002 reply is ``/setCidBehavior [reqid, cid, behv, code]``
        (echo spelling); the trailing ``code`` mirrors the ``/status`` 0-is-ok
        convention (captured 0), so success requires it present and zero — a
        nonzero code is a device rejection, not a confirmation."""
        replies = self._rpc("/CidBehaviorSet",
                            [("i", int(controller_cid)), ("i", int(behavior))])
        for addr, args in replies:
            if addr == "/error":
                return False
            if addr == "/setCidBehavior" and len(args) >= 4 and args[-1] == 0:
                return True
        return False

    def remove_controller_source(self, controller_cid: int) -> bool:
        """Unbind a controller's source but keep the (now sourceless) controller
        (``/removeControllerSource [reqid, cid]`` → ``/status``). Captured
        2026-11-23 as the first step of the app's Controller Assign → "None".
        A full clear also calls :meth:`remove_controller`."""
        return _status0(self._rpc("/removeControllerSource",
                                  [("i", int(controller_cid))]))

    def attach_block_bypass_controller(self, path: int, block: int) -> int:
        """Create a (sourceless) BYPASS controller on a block in the live edit
        buffer and return the device-allocated controller id (``cid_``).

        ``/attachBlockBypassController [reqid, dsp, grid_slot, 1]`` — the block
        sibling of :meth:`attach_param_controller`: it targets the block's
        *bypass* rather than a param, so there is no param id. ``(path, block)``
        is the same ``(dsp, grid_slot)`` coordinate as :meth:`set_param` /
        :meth:`attach_param_controller`; the trailing ``1`` is the fixed bypass
        sub-index the app sends (captured constant — a block has exactly one
        bypass). The device allocates a ``cg__.entt.ctrl`` and replies
        ``[reqid, cid_, cid_]`` (the id twice, like :meth:`attach_command` — NOT
        :meth:`attach_param_controller`'s ``[reqid, cid_, status]``, so the
        trailing field is the id, not a 0-is-ok status). To finish a
        footswitch→bypass assignment, follow with :meth:`set_controller_source`
        (``(locl, ctxt)`` from ``transcode._controller_locl_ctxt``, e.g. FS1 →
        ``(25, 1)``) and :meth:`set_cid_behavior` (``0`` = latching, ``1`` =
        momentary) — the exact cascade the app's Controller Assign dialog runs.
        Clear it with :meth:`remove_controller_source` then
        :meth:`remove_controller`. Captured 2026-11-24 from the Stadium Debug
        app (frida app-MITM); see
        ``docs/superpowers/specs/2026-11-24-fs-bypass-assign-re-findings.md``.
        Raises :class:`HelixError` if the device does not return a controller
        id."""
        replies = self._rpc("/attachBlockBypassController",
                            [("i", int(path)), ("i", _grid_slot(block)),
                             ("i", 1)])
        for addr, args in replies:
            if addr == "/error":
                raise HelixError(
                    f"/attachBlockBypassController failed: {args}")
            # Reply is [reqid, cid_, cid_]; read the first field after reqid as
            # the id (both held it on the wire), consistent with attach_command.
            if addr == "/attachBlockBypassController" and len(args) >= 2:
                cid = args[1]
                if isinstance(cid, int) and not isinstance(cid, bool):
                    return cid
        raise HelixError("the device did not return a controller id for "
                         "/attachBlockBypassController")

    # -- Command Center authoring (captured 2026-11-23 from the Debug app) --
    # The app's command author/edit/clear flow: /attachCommandWithType creates
    # a command on a footswitch/Instant source (the device allocates the slot
    # and returns it), /setCommandParamVal writes one pvl int slot, and
    # /removeCommand clears a slot. See
    # docs/superpowers/specs/2026-11-23-command-authoring-re-findings.md.
    def attach_command(self, source_type: int, locl: int, ctxt: int,
                       family: int, subtype: int = 0) -> int:
        """Author a Command Center command on a footswitch/Instant source in the
        live edit buffer and return the device-allocated command **slot**.

        ``/attachCommandWithType [reqid, srcType, locl, ctxt, 0, family,
        subtype, blob]`` (frida app-MITM capture 2026-11-23). ``(source_type,
        locl, ctxt)`` is the command source — the SAME three ints
        ``transcode._command_locl_ctxt_type`` returns, reordered to the wire's
        ``(type, locl, ctxt)`` (a footswitch FS1 is ``(1, 25, 1)``, an Instant1
        ``(4, 0, 0)``). ``family`` is the device command class — the ``cg__``
        ``cmnd`` ``type``: ``1`` = Preset/Snapshot, ``6`` = MIDI (the other
        Command Center families — Song/Looper/Utility/ExtAmp/HotKey — are
        uncaptured). ``subtype`` is the family func (MIDI: ``0`` = Bank/Program,
        ``1`` = CC, ``2`` = Note, ``3`` = MMC) — it becomes the command's
        ``func`` (HW-confirmed 2026-11-23: attaching with ``subtype=1`` yields
        ``func=1``). The app always attaches at ``subtype=0`` and then switches
        via ``set_command_param(slot, 1, subtype)``, which also mirrors the
        subtype into pvl index 1; a caller wanting state byte-identical to the
        app's sets that too (``func`` is what the device and ``untranscode``
        honour, so it is not required for a working command). The fifth int is a
        reserved field (observed ``0``). An empty command blob is sent, as the
        app does.

        The device **appends** the command to the source's command list and
        returns the new slot in its reply ``/attachCommandWithType [reqid, slot,
        slot]`` (the 2001 echo ``/attachCommand`` carries it last too). The slot
        is an opaque handle for :meth:`set_command_param` / :meth:`remove_command`
        — do not assume a numbering; use what the device returns. Raises
        :class:`HelixError` if the device does not return a slot."""
        replies = self._rpc(
            "/attachCommandWithType",
            [("i", int(source_type)), ("i", int(locl)), ("i", int(ctxt)),
             ("i", 0), ("i", int(family)), ("i", int(subtype)), ("b", b"")])
        for addr, args in replies:
            if addr == "/error":
                raise HelixError(f"/attachCommandWithType failed: {args}")
            # Reply [reqid, slot, slot]: args[0] is the reqid, the slot follows
            # (observed at both args[1] and args[-1]). Read args[1] — the first
            # field after the reqid, consistent with attach_param_controller's
            # cid read — so a future trailing field can't displace it.
            if addr == "/attachCommandWithType" and len(args) >= 2:
                slot = args[1]
                if isinstance(slot, int) and not isinstance(slot, bool):
                    return slot
        raise HelixError("the device did not return a command slot for "
                         "/attachCommandWithType")

    def set_command_param(self, slot: int, pvl_index: int, value: int) -> bool:
        """Write one int slot of a command's ``pvl`` payload on the device.

        ``/setCommandParamVal [reqid, slot, pvlIndex, value]`` (captured
        2026-11-23) → ``/status [reqid, 0, 0]``. ``slot`` is the handle from
        :meth:`attach_command`; ``pvl_index`` is the position in the command's
        ``pvl`` array — ``transcode._command_payload``'s layout. **The indices
        depend on the source class** (``ctxt``): on a FOOTSWITCH (ctxt 1,
        HW-cross-checked on the wire) MIDI subtype = ``1``, channel = ``2``,
        CC# = ``6``, Value = ``7``; an INSTANT source (ctxt 0) uses the shifted
        Instant layout (channel = ``1``, CC# = ``5``, Value = ``6``, no subtype
        slot). Returns whether the device confirmed."""
        return self._ok(self._rpc(
            "/setCommandParamVal",
            [("i", int(slot)), ("i", int(pvl_index)), ("i", int(value))]))

    def remove_command(self, slot: int) -> bool:
        """Clear a command slot on the device (the app's command → ``None``).

        ``/removeCommand [reqid, slot]`` (captured 2026-11-23) → the echo
        ``/removeCommand [reqid, slot, 0]`` — this family answers with the echo
        spelling plus a **trailing** success code (the same shape as the
        ``/setControllerSource`` / ``/setCidBehavior`` echo replies, where the
        last arg is the code — NOT a plain ``/status``). ``slot`` is the handle
        from :meth:`attach_command`. Returns whether the device confirmed.
        (The trailing field read as a code here on fw 1.4.1; if a later firmware
        reuses it as the edit-buffer dirty flag this would need a HW re-check.)"""
        for addr, args in self._rpc("/removeCommand", [("i", int(slot))]):
            if addr == "/error":
                return False
            if addr == "/removeCommand" and len(args) >= 3 and args[-1] == 0:
                return True
        return False

    def add_split(self, path: int, block: int) -> bool:
        """Split the block at lane-A grid slot ``block`` onto a NEW parallel
        lane B — synthesized topology (the app's drag-down-to-parallel).

        Mirrors the app: the block moves to lane B (slot ``block+14``), a split
        node is inserted at ``block`` and a join at ``block+1``, and the lane-A
        blocks after it shift right by one to make room (``/doAgenda`` of
        ``movb``/``setm``/``spld``/``jono`` ops; HW-validated 2026-11-22). The
        device applies it in place and echoes ``/setEditBuffer`` — no reload.

        ``block`` must be a lane-A block in **1..11** (the join lands at
        ``block+1``, which must stay off the output at slot 13). add_split reads
        the live buffer and **refuses** (raising :class:`HelixError`) unless the
        split is unambiguously safe — no DSP flow ``path``; ``block`` out of
        1..11; no block at ``block``; a later block would be shifted onto the
        output; or, when a parallel section already exists, ``block`` is not
        strictly past the last join, or the lane-B slots it needs
        (``block+14``/``block+15``) are occupied. A SERIAL 2nd (or 3rd…) split
        IS allowed past the last join: the 2-row grid can't nest, but it holds
        several parallel sections in series, each branch keyed to its own column
        (``bblk = 14 + split_col``); ``split_out``'s geometry is correct for any
        column and leaves the earlier, lower-column sections untouched. After
        sending, it re-reads and confirms the block reached lane B — the 2002
        reply code is not a success gate — raising if the device did not apply
        it.
        """
        col = _grid_slot(block)
        # Valid lane-A columns: 1..11. 0/13 are I/O; 12 would put the join on the
        # output (slot 13); 14+ is lane B.
        if not 1 <= col <= _agenda.LANE_A_LAST - 2:
            raise HelixError(
                f"add_split needs a lane-A block in 1..{_agenda.LANE_A_LAST - 2} "
                f"(got slot {block}): 0/13 are I/O, 12 would collide with the "
                "output, 14+ is lane B")
        p = int(path)
        flow = self.read_edit_buffer().get("sfg_", {}).get("flow", [])
        if not (isinstance(flow, list) and 0 <= p < len(flow)):
            raise HelixError(f"no DSP flow {path} in the edit buffer")
        occupied = {s for s, _ in self._blks_pairs(flow[p])}
        if col not in occupied:
            raise HelixError(f"no block at path {path} slot {block} to split")
        # An existing parallel section is OK as long as this is a SERIAL 2nd
        # split PAST the last join: the 2-row grid can't nest, but it holds
        # several parallel sections in turn, each branch keyed to its own column
        # (bblk = 14 + split_col — the known-good multi-split rule the offline
        # transcoder uses). split_out's geometry is correct for any column and
        # never touches split1's lower-column lane-B blocks; the only unsafe
        # cases are splitting a block before/inside an existing section, or
        # landing on an occupied lane-B slot.
        def _model_at(raw: Any):
            m = raw.get("mdls") if isinstance(raw, dict) else None
            return (m[0].get("id__") if isinstance(m, list) and m
                    and isinstance(m[0], dict) else None)
        # ALL routing nodes (splits AND joins), not just joins: the new split
        # must sit past every existing section so (a) it can't nest and (b) the
        # +1 lane-A shift of later blocks never moves an existing split/join node
        # (which would break its bblk wiring). A split with no join — e.g. an
        # output split to two outputs — is caught here precisely because its
        # column is counted even though it has no join. Match by CATEGORY, not a
        # hardcoded id: the device has four split models (SplitDyn/Y/XOver/AB,
        # 474-477) — keying off 475 alone would miss the other three.
        nodes = sorted(s for s, raw in self._blks_pairs(flow[p])
                       if _defs.category_for(_model_at(raw)) in ("split", "join"))
        lane_b = col + _agenda.LANE_B_OFFSET
        if any(_agenda.LANE_B_OFFSET < s < 27 for s in occupied):   # a section exists
            if not nodes or col <= max(nodes):
                raise HelixError(
                    "a 2nd parallel split must come after the existing "
                    "section(s) — split a block past the last split/join on the "
                    "main path (the grid runs parallel sections in series, not "
                    "nested, and the shift must not disturb a routing node)")
            if lane_b in occupied or (lane_b + 1) in occupied:
                raise HelixError(
                    f"no room on lane B for the split (slots {lane_b}/"
                    f"{lane_b + 1} are occupied)")
        later = sorted(s for s in occupied if col < s < _agenda.LANE_A_LAST)
        # Later blocks shift +1 (to make room for the join); the highest must not
        # land on the output at slot 13.
        if later and max(later) >= _agenda.LANE_A_LAST - 1:
            raise HelixError(
                "not enough room on lane A: shifting the later blocks would "
                "reach the output block (slot 13)")
        lane_b = col + _agenda.LANE_B_OFFSET
        self.do_agenda(_agenda.split_out(col, later, flow=p))
        after = {s for s, _ in self._blks_pairs(
            self.read_edit_buffer()["sfg_"]["flow"][p])}
        if lane_b not in after:
            raise HelixError(
                f"add_split: the device did not apply the split (lane B slot "
                f"{lane_b} is still empty after the transaction)")
        return True

    def do_agenda(self, ops: Sequence[Dict[str, int]]) -> bool:
        """Apply a topology-edit transaction to the LIVE edit buffer.

        ``/doAgenda [reqid, msgpack(op-list)]`` — the device applies the ops in
        place and echoes ``/setEditBuffer`` on network 2001 (no
        ``/loadContentRef``, no CID change, no reload), exactly as the Helix
        Stadium app's move/split does. Build ``ops`` with the helpers in
        :mod:`helixgen.device.agenda` (``move``/``swap``/``set_model``/
        ``split``/``merge``/``clear``). Single-model placement/swap is NOT an
        agenda op — use :meth:`set_block_model` (``/ModelSet``), whose ``sub``
        arg addresses a dual-cab 2nd model.

        Decoded 2026-11-22 (frida MITM of the app's 2002 socket). Raises
        :class:`HelixError` only on an empty op list or a transport failure
        (from :meth:`_rpc`). The 2002 **reply code does NOT distinguish
        success** and is not gated on: HW saw ``/error [reqid, 0, ""]``,
        ``/error [reqid, 1, 1]`` AND ``/status [reqid, 1]`` all accompany an
        *applied* agenda (a synthesized split landed under ``/status 1``,
        2026-11-23). Like the other live-ops (``/ModelSet``), the authoritative
        confirmation is the 2001 ``/setEditBuffer`` echo; a True return means
        the device accepted the transaction, not that a re-read has confirmed
        it — callers that need that re-read :meth:`edit_buffer_blocks` or watch
        the 2001 subscriber.
        """
        ops = list(ops)
        if not ops:
            raise HelixError("do_agenda: empty op list")
        msgpack = self._load_msgpack()
        self._rpc("/doAgenda", [("b", msgpack.packb(ops))])
        return True

    @staticmethod
    def _blks_pairs(dsp: Any):
        """Yield ``(grid_slot, block_dict)`` pairs from a flow entry's
        ``blks``.

        On the wire ``blks`` is a FLAT alternating list ``[int, dict, …]``
        whose int is the block's **grid slot** (0..27 — NOT its list
        position; outputs sit at 13/27 with a gap before them). A dict-shaped
        ``blks`` (synthetic/decoded variants) yields its items as-is.
        """
        blks = dsp.get("blks") if isinstance(dsp, dict) else None
        if isinstance(blks, dict):
            yield from blks.items()
            return
        if not isinstance(blks, list):
            return
        i = 0
        while i + 1 < len(blks):
            key, b = blks[i], blks[i + 1]
            if isinstance(key, int) and isinstance(b, dict):
                yield key, b
                i += 2
            else:
                i += 1

    def edit_buffer_blocks(self) -> List[Dict[str, Any]]:
        """List the live edit buffer's modeled blocks as
        ``[{path, block, model_id, model, enabled}]`` — ``block`` is the DSP
        **grid slot** (the int paired with the block in ``blks``), the exact
        coordinate :meth:`set_block_enable` / :meth:`set_block_model` /
        :meth:`set_param` / :meth:`get_param` send on the wire."""
        eb = self.read_edit_buffer()
        flow = (eb.get("sfg_") or {}).get("flow") if isinstance(eb, dict) else None
        out: List[Dict[str, Any]] = []
        if not isinstance(flow, list):
            return out
        for path, dsp in enumerate(flow):
            for pos, b in self._blks_pairs(dsp):
                mdls = b.get("mdls")
                m0 = mdls[0] if isinstance(mdls, list) and mdls else {}
                mid = m0.get("id__") if isinstance(m0, dict) else None
                if not isinstance(mid, int):
                    continue
                out.append({
                    "path": path, "block": int(pos), "model_id": mid,
                    "model": _defs.model_name_for(mid),
                    "enabled": bool(b.get("enbl", 1))})
        return out

    def edit_buffer_params(self, path: int, block: int) -> Dict[str, Any]:
        """The params of one edit-buffer block, with their numeric pids.

        Returns ``{path, block, model_id, model, enabled, params}`` where
        ``params`` is a pid-sorted list of ``{pid, name, value, type, min,
        max, default}``: the union of the model's defs table (names/types/
        ranges from the vendored modeldefs) and the block's stored ``parm``
        entries (``value`` = the stored ``valu``, in the param's RAW units —
        dB/Hz/enum-int, the same units ``/ParamValueSet`` takes; ``None``
        when the buffer stores no explicit entry for that pid). A pid the
        defs don't know keeps ``name=None``.

        Raises :class:`HelixError` when no modeled block sits at
        ``(path, block)`` — coordinates come from :meth:`edit_buffer_blocks`.
        """
        slot = _grid_slot(block)
        eb = self.read_edit_buffer()
        flow = (eb.get("sfg_") or {}).get("flow") if isinstance(eb, dict) else None
        dsp = flow[path] if isinstance(flow, list) and 0 <= int(path) < len(flow) else None
        if dsp is None:
            raise HelixError(f"no DSP path {path} in the edit buffer")
        b = next((blk for pos, blk in self._blks_pairs(dsp)
                  if int(pos) == slot), None)
        mdls = b.get("mdls") if isinstance(b, dict) else None
        m0 = mdls[0] if isinstance(mdls, list) and mdls else None
        mid = m0.get("id__") if isinstance(m0, dict) else None
        if not isinstance(mid, int):
            raise HelixError(
                f"no block at path {path} block {slot} — use the coordinates "
                "printed by `device blocks`")
        stored: Dict[int, Any] = {}
        for p in (m0.get("parm") or []):
            if isinstance(p, dict) and isinstance(p.get("pid_"), int):
                stored[p["pid_"]] = p.get("valu")
        rows: Dict[int, Dict[str, Any]] = {}
        for name, meta in _defs.model_params_for(mid).items():
            pid = meta.get("id")
            if not isinstance(pid, int):
                continue
            rows[pid] = {"pid": pid, "name": name,
                         "value": stored.get(pid),
                         "type": meta.get("type"), "min": meta.get("min"),
                         "max": meta.get("max"), "default": meta.get("def")}
        for pid, valu in stored.items():
            rows.setdefault(pid, {"pid": pid, "name": None, "value": valu,
                                  "type": None, "min": None, "max": None,
                                  "default": None})
        return {"path": int(path), "block": slot, "model_id": mid,
                "model": _defs.model_name_for(mid),
                "enabled": bool(b.get("enbl", 1)),
                "params": [rows[k] for k in sorted(rows)]}

    def get_param(self, path: int, block: int, param_id: int) -> Any:
        """Read one edit-buffer param's CURRENT value, in RAW units.

        ``/ParamValueGet [reqid, dsp, grid_slot, 0, paramId]`` →
        ``/getParamValue [reqid, dsp, grid_slot, 0, paramId, value]``
        (live-verified 2026-07-15). A reply without the value field means no
        block/param answers at that coordinate — raises :class:`HelixError`.
        """
        replies = self._rpc(
            "/ParamValueGet",
            [("i", int(path)), ("i", _grid_slot(block)), ("i", 0),
             ("i", int(param_id))])
        for addr, args in replies:
            if addr == "/getParamValue" and len(args) >= 6:
                return args[5]
        raise HelixError(
            f"no value in /getParamValue reply for path {path} block {block} "
            f"pid {param_id} — is there a block with that pid at that "
            "coordinate? (see `device blocks` / `device params`)")

    def active_preset(self) -> Dict[str, Any]:
        """The device's ACTIVE preset: ``{cid, name, posi, slot, ccid}``.

        Reads the live device property ``server.active.preset.id`` (an int
        cid; see :data:`ACTIVE_PRESET_KEY`) and resolves it with the
        read-only ``/GetContentRef``. ``name``/``posi``/``slot``/``ccid``
        are ``None``/empty when the cid doesn't resolve to a content ref.
        Read-only — never touches presets or the edit buffer.
        """
        raw = self.get_property(ACTIVE_PRESET_KEY).value
        try:
            cid = int(raw)
        except (TypeError, ValueError) as e:
            raise HelixError(
                f"unexpected {ACTIVE_PRESET_KEY} value {raw!r} from the "
                "device (malformed property reply?)") from e
        ref = self.get_ref(cid) or {}
        return {"cid": cid, "name": ref.get("name"), "posi": ref.get("posi"),
                "slot": slot_label(ref.get("posi")), "ccid": ref.get("ccid")}

    def resolve_pool_cid(self, cid: int, ccid: Optional[int] = None) -> Optional[int]:
        """The user-POOL preset that holds the content behind ``cid``.

        A preset in the pool is itself. A tone loaded FROM A SETLIST is active
        under its setlist REFERENCE (``ccid`` = the setlist, ``rcid`` = the pool
        preset it points at — HW 2026-11-13: loading reference 1950 made
        ``server.active.preset.id`` 1950, not pool preset 1750); the content
        lives in the pool preset, so that is what an in-place save or a
        ``to-hsp`` must address. ``None`` when ``cid`` is neither — a factory
        preset, a reference to one, an id that does not resolve.

        Pass ``ccid`` when you already have it (``active_preset()`` returns
        it) to skip a lookup. Read-only.
        """
        pool = int(Container.POOL)
        ref: Optional[Dict[str, Any]] = None
        if ccid is None:
            ref = self.get_ref(int(cid)) or {}
            ccid = ref.get("ccid")
        if ccid == pool:
            return int(cid)
        if ref is None:
            ref = self.get_ref(int(cid)) or {}
        rcid = ref.get("rcid")
        if isinstance(rcid, int) and not isinstance(rcid, bool):
            if (self.get_ref(rcid) or {}).get("ccid") == pool:
                return rcid
        return None

    def preset_edited(self) -> bool:
        """Whether the live edit buffer holds UNSAVED changes — the device's
        own ``volatile.preset.edited`` flag (set by the first edit, cleared by
        a save or a preset load). Anything that loads a preset discards them.
        Read-only. (Not available through ``settings get``: the property has no
        definition record.)"""
        return bool(self.get_property("volatile.preset.edited").value)

    def load_preset(self, cid: int) -> bool:
        return self._ok(self._rpc("/LoadPresetWithCID", [("i", cid)]))

    def _create_copy(self, container: int, src_cids: Sequence[int], pos: int) -> bool:
        """Add preset(s) by CID into ``container`` at slot ``pos``
        (``/AddContentsToContainer``).

        WARNING: inside a setlist container this creates a **reference**
        (``cctp==1003``, ``rcid`` pointing at the pool preset), *not* a copy.
        Deleting the referenced pool preset while the reference is alive orphans
        it (device error ``-21``). Use :meth:`reference_into_setlist` /
        :meth:`remove_reference` for the model-correct reference lifecycle.
        """
        msgpack = self._load_msgpack()
        return self._ok(self._rpc(
            "/AddContentsToContainer",
            [("i", container), ("b", msgpack.packb(list(src_cids))),
             ("i", pos), ("i", 0), ("i", 0)]))

    def set_attrs(self, cid: int, attrs: Dict[str, Any]) -> bool:
        msgpack = self._load_msgpack()
        return self._ok(self._rpc(
            "/SetContentAttrs", [("i", cid), ("b", msgpack.packb(dict(attrs)))]))

    def rename(self, cid: int, name: str) -> bool:
        return self.set_attrs(cid, {"name": name})

    def _delete(self, container: int, cids: Sequence[int]) -> bool:
        msgpack = self._load_msgpack()
        return self._ok(self._rpc(
            "/RemoveContent", [("i", container), ("b", msgpack.packb(list(cids)))]))

    def reorder_container(self, container: int, moved_cids: Sequence[int],
                          new_pos: int) -> List[Dict[str, Any]]:
        """Move item(s) already inside ``container`` to ``new_pos``.

        ``/ReorderContainerContent [reqid, containerCID, msgpack[movedCIDs],
        newPos]`` (decoded 2026-07-14, e.g. ``[306, -2, [1206], 5]``). Works on
        a setlist's preset **references** (``container`` = the setlist's cid;
        ``moved_cids`` are the references' own cids, NOT the pool preset
        cids), the pool (``-2``) directly, and the setlists root (``-5``)
        itself (reordering the setlists) — the device dispatches on
        ``container`` alone, so the same op serves all three. See
        ``docs/superpowers/specs/2026-07-14-parity-capture-findings.md`` §1/§9.

        The device confirms with ``/updateContainerContent`` carrying the
        container's full re-ordered listing. A ``/error`` reply — or a
        ``/status`` whose code field is non-zero (the :meth:`_ok` convention)
        — raises :class:`HelixError` instead of being mistaken for the
        "confirmation landed on the 2001 PUB stream" case. When *some* reply
        arrived but none of it was the ``/updateContainerContent`` confirmation,
        the container is re-listed (non-strict — #40 audit) to recover the
        confirmed order, mirroring the "reply unreliable, re-list to confirm"
        pattern used elsewhere in this client (``_create_from``,
        ``create_setlist``, …); a reply frame having arrived at all means the
        device processed the request (the earlier ``/error``/non-zero-``/status``
        checks would have already raised otherwise), so this re-list is pure
        post-write bookkeeping, not a write gate. A **total** timeout (zero
        reply frames — the RPC-level ``/status``/``/error``/confirmation are
        all equally absent, so the write's actual outcome is genuinely
        unknown) is a *different* case and raises instead of silently reading
        as "it must have worked" (#40 review finding — the non-strict re-list
        alone can't distinguish a confirmed reorder from one the device never
        even received).
        """
        msgpack = self._load_msgpack()
        replies = self._rpc(
            "/ReorderContainerContent",
            [("i", int(container)),
             ("b", msgpack.packb([int(c) for c in moved_cids])),
             ("i", int(new_pos))])
        items: List[Dict[str, Any]] = []
        seen_update = False
        for addr, args in replies:
            if addr == "/error":
                raise HelixError(
                    f"device rejected /ReorderContainerContent for container "
                    f"{container}: {args[-1] if args else '?'}")
            if addr == "/status" and len(args) >= 2 and args[1] != 0:
                raise HelixError(
                    f"device refused to reorder container {container} "
                    f"(status {args[1:]})")
            if addr != "/updateContainerContent":
                continue
            seen_update = True
            for a in args:
                if isinstance(a, list):
                    items.extend(x for x in a if isinstance(x, dict))
                elif isinstance(a, dict):
                    items.append(a)
        if not seen_update:
            if not replies:
                # Total timeout: no /error, no /status, no confirmation — the
                # device may never have received/processed the request at
                # all. Unlike the "some reply, just not the confirmation
                # frame" case below, there is nothing here to indicate the
                # write happened, so raise rather than silently re-listing
                # and returning a possibly-unchanged order as if it were
                # confirmed (#40 review finding).
                raise HelixError(
                    f"no reply to /ReorderContainerContent for container "
                    f"{container} (timeout or connection drop); the reorder's "
                    "outcome is unknown — retry, and check `device list`/"
                    "`device setlist list` before assuming it didn't happen")
            # Some reply arrived (so the device did process the request — the
            # /error / non-zero-/status checks above would have already
            # raised otherwise) but none of it was the /updateContainerContent
            # confirmation. Deliberately non-strict re-list (#40 audit): this
            # is pure post-write bookkeeping to recover the confirmed order
            # for the return value, same as the post-write reference listing
            # #39 left lenient on the bulk path.
            items = self.list_container(container)
        items.sort(key=lambda m: m.get("posi", 1 << 30))
        return items

    @staticmethod
    def _param_arg(ptype: Optional[str], value: Any) -> Tuple[str, Any]:
        """The OSC arg for a param value of defs type ``ptype``. The device
        takes each param in ITS OWN OSC type — a float-encoded int or bool
        write is silently dropped (no ack, no change; HW 2026-11-13, fw
        1.4.1): ``i`` -> int32, ``b`` -> the ``T``/``F`` boolean tags,
        anything else -> float32."""
        if ptype == "b":
            return ("T" if value else "F", None)
        if ptype == "i":
            return ("i", int(round(float(value))))
        return ("f", float(value))

    def set_param(self, path: int, block: int, param_id: int, value: float,
                  *, force: bool = False, fast: bool = False,
                  ptype: Optional[str] = None, sub: int = 0) -> bool:
        """Set a param in the edit buffer:
        ``/ParamValueSet [_, path, grid_slot, sub, paramId, value, -1]``.

        ``sub`` is the model's sub-position within the block: ``0`` (default) is
        the primary model; ``1`` addresses a **dual-cab 2nd cab** (HW-confirmed
        2026-11-25: writing the 2nd cab's ``Angle`` pid 4 under ``sub=1`` landed
        and read back there while the 1st cab stayed put). The range check is
        sub-0 only, so a ``sub=1`` write must pass ``force=True`` with a ``ptype``
        (the caller range-checks against the 2nd model's own defs).

        ``block`` is the grid slot printed by ``device blocks`` (sent
        unchanged; see :func:`_grid_slot` for the 2026-07-15 indexing
        erratum); ``value`` is in the param's RAW units (e.g. dB for the
        output block's ``gain`` pid 2 — HW-proof 2026-07-15: slot 13 gain
        6.0→3.0→6.0, each write acked ``/status 0`` and read back via
        :meth:`get_param`), not normalized.

        The value is validated against the range :meth:`edit_buffer_params`
        advertises for that pid (one edit-buffer read per write) and rejected
        with :class:`HelixError` when outside it (hc-bgx: the device itself
        clamps nothing — a typo'd ``25`` on a ``[-120..20]`` gain lands and is
        faithfully applied, measured on hardware 2026-07-30). ``force=True``
        skips the check: the range comes from the vendored model defs, not
        from the firmware, so it can be narrower than what the hardware
        actually accepts.

        ``ptype`` is the param's defs type (``'f'`` / ``'i'`` / ``'b'``, as
        :meth:`edit_buffer_params` reports it) and decides the OSC encoding
        (see :meth:`_param_arg`) — it matters: an int/enum param sent as a
        float, or a bool sent as anything but ``T``/``F``, is silently
        dropped by the device. The range-checked path fills it in from the
        model defs; a ``force=True`` write looks it up with one edit-buffer
        read unless ``ptype`` is given or ``fast`` is set (a ``fast`` caller
        must pass it for a non-float param).

        ``fast=True`` is the live-control path (a knob UI issuing many writes
        a second): wait only for the device's ack instead of also draining the
        0.4 s settle window, and return ``False`` if no ack arrives within
        ~0.5 s (a write at a slot with no block is silently dropped). It does
        NOT skip the range check — pair it with ``force=True`` only when the
        caller has already clamped the value to the advertised range, since
        the check costs a full edit-buffer read per write.
        """
        slot = _grid_slot(block)
        if not force:
            checked = self._check_param_range(path, slot, param_id, value)
            if ptype is None:
                ptype = checked
        elif ptype is None and not fast:
            ptype = self._param_type(path, slot, param_id)
        args = [("i", path), ("i", slot), ("i", int(sub)), ("i", param_id),
                self._param_arg(ptype, value), ("i", -1)]
        if fast:
            return self._ok(self._rpc_fast("/ParamValueSet", args))
        return self._ok(self._rpc("/ParamValueSet", args))

    def set_harness_param(self, path: int, block: int, param_id: int,
                          value: Any, *, ptype: str = "b") -> bool:
        """Set a param on a block's fx-HARNESS node:
        ``/HarnessParamValueSet [_, path, grid_slot, paramId, value, -1]``.

        Same shape as ``/ParamValueSet`` but WITHOUT the ``sub`` field — the
        harness has no sub-position. Decoded from a frida capture of the Stadium
        app (2026-11-25) and HW-confirmed (writing harness pid 11 flipped it in
        the edit buffer and restored). The harness carries the per-block
        **Trails** control (pid 1, a bool); unlike model params, the Trails
        state is NOT surfaced in the live edit buffer (it is byte-identical
        on/off) and there is no ``/HarnessParamValueGet`` — so this is a
        write-only control from a live read's point of view. ``value`` is
        encoded by ``ptype`` (``'b'`` → the ``T``/``F`` boolean tags, the Trails
        case). The device sends NO reply (HW-observed: the RPC returns no
        frames), so this goes through the FAST path — like a live
        ``set_param(fast=True)`` — waiting only the brief ack window, not the
        full ``_rpc`` timeout + 0.4 s settle: ``set_trails`` holds the
        ``devlock`` across the call, and the longer wait would stall the live
        re-read loop and every concurrent device op. Returns ``True`` once the
        send completes; a genuine send failure (connection dropped) raises
        :class:`HelixError`, which ``set_trails`` surfaces as a 502."""
        slot = _grid_slot(block)
        args = [("i", int(path)), ("i", slot), ("i", int(param_id)),
                self._param_arg(ptype, value), ("i", -1)]
        self._rpc_fast("/HarnessParamValueSet", args)
        return True

    def _param_type(self, path: int, slot: int, param_id: int) -> Optional[str]:
        """Best-effort defs type of one param (one edit-buffer read); ``None``
        when it cannot be determined — the write then goes out as a float."""
        try:
            row = next((p for p in self.edit_buffer_params(path, slot)["params"]
                        if p["pid"] == param_id), None)
        except HelixError:
            return None
        return row.get("type") if row else None

    def _check_param_range(self, path: int, slot: int, param_id: int,
                           value: float) -> Optional[str]:
        """Raise :class:`HelixError` if ``value`` falls outside the range the
        model defs advertise for ``param_id`` (bounds inclusive).

        A pid with no advertised min/max — an unknown pid, or one the defs
        leave open — is not validated. Returns the param's defs type
        (``'f'``/``'i'``/``'b'``; ``None`` for an unknown pid) so the caller
        can encode the write correctly. A failed edit-buffer read propagates
        rather than being swallowed: silently skipping the check would turn a
        transient read failure into an unvalidated write.
        """
        row = next((p for p in self.edit_buffer_params(path, slot)["params"]
                    if p["pid"] == param_id), None)
        if row is None:
            return None
        lo, hi = row.get("min"), row.get("max")
        if (lo is not None and value < lo) or (hi is not None and value > hi):
            raise HelixError(
                f"value {value} is outside the range {row.get('name') or '?'} "
                f"(pid {param_id}) advertises: [{lo}..{hi}] — see `device "
                f"params {path} {slot}`. The device does NOT clamp, so an "
                "out-of-range write lands and is applied; pass --force if "
                "you mean it (the range is the vendored model defs', which "
                "can be narrower than the firmware's).")
        return row.get("type")

    def _find_by_pos_retry(self, container: int, pos: int,
                           tries: int = 4, delay: float = 0.25
                           ) -> Optional[Dict[str, Any]]:
        """find_by_pos with a few retries — the device may re-index the
        container slightly after a write lands.

        Deliberately calls ``find_by_pos`` with its lenient default
        (``strict=False``, #40 audit): this runs *after* the write it's
        recovering a cid for (``_create_from``'s ``/CreateContent`` already
        succeeded), so a transient listing failure here means "not yet
        re-indexed, keep polling" — exactly like a clean listing that doesn't
        have the entry yet — not "collision risk" (there's nothing left to
        gate)."""
        for i in range(tries):
            m = self.find_by_pos(container, pos)
            if m is not None:
                return m
            if i < tries - 1:
                time.sleep(delay)
        return None

    # convenience alias for the create-by-copy flow
    def _create_from(self, src_cid: int, container: int, pos: int) -> Optional[int]:
        """Copy ``src_cid`` into ``container`` at ``pos``; return the new CID."""
        if not self._create_copy(container, [src_cid], pos):
            return None
        m = self._find_by_pos_retry(container, pos)
        return m.get("cid_") if m else None

    # -- write current edit buffer to a new preset slot --------------------
    def _create_content_status(self, container: int, pos: int, name: str,
                               ctype: int = 2) -> tuple:
        """Send ``/CreateContent`` and return ``(allocated_cid, code)``.

        ``/CreateContent`` replies ``/status [reqid, newCid, code]`` — the new
        CID is in the **second** field, the ok-code in the **third** (unlike
        other writes). ``code == 0`` is OK.

        This returns **both** fields (``(None, None)`` if no ``/status`` frame
        came back) — but a non-zero ``code`` is NOT by itself a failure. Live
        A/B against a Stadium XL (fw 1.3.2/1340, 2026-07-19) established that
        field 3 tracks the device's **edit-buffer dirty flag** (``hist`` in
        ``/EditBufferStateGet``), not an error: with an edited active preset
        every create answers ``1`` while creating the content at the exact
        requested ``posi``; with a freshly loaded/saved preset the same code
        path answers ``0``. Callers must therefore decide by
        :meth:`_confirm_created` (re-list), never by this code alone — see
        :meth:`_create_content_checked`.

        Only the preset **pool** (``-2``) accepts /CreateContent; setlists reject
        it (device error ``-47``). Guard against the misuse up front.
        """
        if int(container) != int(Container.POOL):
            raise HelixError(
                "setlists reject CreateContent -> -47; use reference_into_setlist")
        msgpack = self._load_msgpack()
        for addr, args in self._rpc(
                "/CreateContent",
                [("i", container), ("i", pos), ("i", ctype),
                 ("b", msgpack.packb({"name": name}))]):
            if addr == "/status" and len(args) >= 3:
                return args[1], args[2]
        return None, None

    def _confirm_created(self, container: int, name: str, pos: int,
                         exclude_cids: Optional[set] = None,
                         ) -> Tuple[Optional[int], bool, bool, Optional[int]]:
        """Re-list ``container`` looking for the entry we just created (matched
        by ``name`` **and** ``posi == pos``).

        Returns ``(cid, listed_cleanly, saw_cidless_match, excluded_cid)``: the
        cid when the entry was found (``None`` otherwise), whether the
        **final** attempt got a clean listing back, and whether some attempt
        matched ``(name, pos)`` but carried no ``cid_``. All three matter — a
        ``(None, False, _, _)`` means "the last read of the container failed",
        which is NOT evidence the create failed, and ``saw_cidless_match``
        means the content WAS observed but its cid never resolved, so the
        error must not tell the user the listing never showed it (see
        :meth:`_create_status_error`).

        ``exclude_cids`` (the #94 pre-create snapshot) makes a ``(name, pos)``
        match whose cid predates the create count as **no match**: the device
        INSERTS at an occupied posi, so a landed create always allocates a new
        cid — a snapshot cid at ``(name, pos)`` is either the incumbent under
        a stale listing (the create landed, keep polling until the fresh cid
        surfaces) or the incumbent after a dropped create (nothing to find).
        Returning it would hand a ``--force`` restore-over-itself the
        incumbent's cid and falsely refuse a landed create. The last such
        skipped cid comes back as ``excluded_cid`` so the caller's error can
        name the occupant and say NOT to delete it.

        This is the authority on whether a ``/CreateContent`` landed — the
        status code is not (see :meth:`_create_content_status`). The match is
        the same one :meth:`_delete_created_stub` uses: the callers that create
        into a slot they checked was empty (``device save``/``push``/
        ``install``) can read a same-name entry now sitting at ``pos`` as
        unambiguously ours. ``slots restore --force`` deliberately skips that
        precheck, so there the match may be a pre-existing occupant — the #94
        attribution gate (:meth:`_create_attributed`) catches that case by
        checking the cid against a pre-create snapshot and refusing the write.
        The returned cid is the **listed** one; the create-reply cid stays
        documented-unreliable (see ``_pool_cid_by_name``).

        The listing is **strict** (#40): a timeout or truncated reply must not
        decode as "container empty" and count as a clean "not there". A failed
        listing is retried, never raised — the create already happened, so
        there is no write left to gate.

        Retries are bounded (``create_confirm_tries`` / ``create_confirm_delay``)
        because the container index is known to lag a just-completed write. The
        loop runs under :meth:`mutating` for the same reason ``list_irs`` does:
        the index only propagates promptly to a client holding a 2001
        subscription. Nesting is cheap, so the callers that already hold one
        pay nothing.
        """
        listed_cleanly = False
        saw_cidless = False
        excluded_cid: Optional[int] = None
        with self.mutating():
            for i in range(self.create_confirm_tries):
                try:
                    listing = self.list_container(container, strict=True)
                except HelixError:
                    listing = None
                # Deliberately NOT sticky: only the LAST attempt's outcome may
                # license the confident "it really did not land" diagnosis. A
                # clean-but-empty read early in the loop is the expected shape
                # of a lagging container index, so letting it latch True would
                # let one early read plus a run of dropped listings assert
                # absence for content that is on the device (the #38 failure
                # mode, just moved). See :meth:`_create_status_error`.
                listed_cleanly = listing is not None
                if listing is not None:
                    match = next(
                        (m for m in listing
                         if m.get("name") == name and m.get("posi") == pos), None)
                    if match is not None:
                        mcid = match.get("cid_")
                        if mcid is None:
                            saw_cidless = True
                        elif exclude_cids is not None and mcid in exclude_cids:
                            # pre-existing occupant, possibly under a stale
                            # listing — keep polling for the fresh cid
                            excluded_cid = mcid
                        else:
                            return mcid, True, saw_cidless, excluded_cid
                if i < self.create_confirm_tries - 1:
                    time.sleep(self.create_confirm_delay)
        return None, listed_cleanly, saw_cidless, excluded_cid

    def _create_content_checked(self, container: int, pos: int, name: str,
                                ctype: int = 2, *,
                                exclude_cids: Optional[set] = None,
                                ) -> Optional[int]:
        """``/CreateContent`` + **verify by re-list**; return the created cid.

        The status code alone can't tell success from failure (it reports the
        edit-buffer dirty flag, #38), so a non-zero code is resolved by
        :meth:`_confirm_created`:

        * content present → SUCCESS, returning the **re-listed** cid;
        * content genuinely absent after the bounded retries → raise
          :meth:`_create_status_error`, which deletes **nothing** (#38):
          cleanup belongs to the callers that created a stub and then failed
          to write into it, never to this path.

        ``code == 0`` keeps the historic fast path — the callers already
        re-list by name to recover the real cid — and returns the reply cid.
        Characterized and accepted (#96, live 2026-07-27, fw 1.3.2 b1340):
        15 code-0 creates (clean buffer; empty and occupied targets;
        including 10 back-to-back), every reply cid confirmed correct by a
        point ``/GetContentRef`` and a strict re-list — and no wrong cid has
        ever been observed in a **delivered** ``/status`` frame (the
        ``_pool_cid_by_name`` "unreliable" reputation is about replies that
        never arrive on the flaky transport, not lying ones). See
        ``docs/superpowers/specs/2026-07-27-createcontent-followups.md``.

        **No ``/status`` frame at all** (``code is None``) is resolved the same
        way as a non-zero code, not treated as failure: on the documented-flaky
        Stadium stack a dropped reply says nothing about whether the create
        landed, and returning ``None`` there made the callers report a silent
        failure for content that is really on the device (#38).
        """
        cid, code = self._create_content_status(container, pos, name, ctype)
        if code != 0:
            confirmed, listed_cleanly, saw_cidless, excluded_cid = \
                self._confirm_created(container, name, pos,
                                      exclude_cids=exclude_cids)
            if confirmed is not None:
                return confirmed
            if excluded_cid is not None:
                # #94: every (name, pos) match the retries saw was the slot's
                # PRE-EXISTING occupant (its cid was in the pre-create
                # snapshot). Whether the create was dropped or is landing late
                # against a lagging listing, nothing attributable exists to
                # write into — and the generic "delete the stub" advice below
                # would point at the occupant, a real preset.
                raise HelixError(
                    f"/CreateContent for {name!r} at slot {pos} could not be "
                    f"confirmed: the listing kept showing only cid "
                    f"{excluded_cid} at that slot, an entry that already "
                    f"existed before the create — the slot's pre-existing "
                    f"occupant, not our new entry (the device INSERTS at an "
                    f"occupied posi, so a landed create always allocates a "
                    f"new cid). Nothing was written, and the occupant must "
                    f"NOT be deleted — it predates this call. If the create "
                    f"landed late, an EMPTY stub named {name!r} will surface "
                    f"at slot {pos}, shifting the occupant down one — "
                    f"re-list, delete only the empty stub, and retry")
            raise self._create_status_error(
                name, pos, cid, code,
                listed_cleanly=listed_cleanly, saw_cidless=saw_cidless)
        return cid

    def _create_content(self, container: int, pos: int, name: str,
                        ctype: int = 2) -> Optional[int]:
        """Create an empty preset entry (`/CreateContent`); return its new CID,
        or ``None`` when the create genuinely didn't land.

        Low-level escape hatch (exposed as ``_raw.create_content``) that keeps
        the historic ``Optional[int]`` contract: it verifies by re-list like
        :meth:`_create_content_checked` but reports a genuine failure as
        ``None`` rather than raising.
        """
        cid, code = self._create_content_status(container, pos, name, ctype)
        if code != 0:
            return self._confirm_created(container, name, pos)[0]
        return cid

    def _delete_created_stub(self, container: int, name: str,
                             pos: int) -> Optional[int]:
        """Verify-before-delete cleanup for a just-attempted /CreateContent.

        The create-reply cid is unreliable (see ``_pool_cid_by_name``), so to
        remove a stub we just created we **re-list** ``container`` and match the
        entry by ``name`` **and** ``posi == pos`` (the slot was empty before our
        create, so a same-name entry now sitting at ``pos`` is unambiguously
        ours). We never blind-delete the create-reply cid, which could be stale
        or point at an unrelated preset. Returns the cid actually deleted, or
        ``None`` if nothing matched / the delete failed.

        Only for the genuine create-then-write-failed case — the confirmed-create
        path must never reach it (#38; see :meth:`_create_status_error`).

        A no-op is **reported**, never swallowed: the container index is known to
        lag, so "nothing matched" may well mean the stub is really there and just
        not listed yet. The old silence is why the orphan accounting looked
        clean while presets were being left behind.
        """
        def _no_op(why: str) -> None:
            logger.warning(
                "cleanup of the just-created entry %r at slot %d in container "
                "%s did not happen (%s) — the container index lags writes, so a "
                "stub may be left behind; re-list to check", name, pos,
                container, why)

        try:
            # strict (#40): a dropped or truncated reply must not decode as an
            # empty container and report as "no entry matched" — that reads as
            # "nothing to clean up" when the stub may well be sitting there
            listing = self.list_container(container, strict=True)
        except HelixError as exc:
            _no_op(f"the listing failed: {exc}")
            return None
        match = next(
            (m for m in listing
             if m.get("name") == name and m.get("posi") == pos), None)
        if match is None:
            _no_op("no entry matched (stale listing?)")
            return None
        cid = match.get("cid_")
        if cid is None:
            _no_op("the matching entry carried no cid")
            return None
        try:
            if self._delete(container, [cid]):
                return cid
            _no_op(f"the device refused to delete cid {cid}")
        except HelixError as exc:
            _no_op(f"the delete failed: {exc}")
        return None

    def _save_preset_with_cid(self, cid: int, block_count: int = 0) -> bool:
        """Persist the current edit buffer into an existing CID (`/SavePresetWithCID`)."""
        return self._ok(self._rpc(
            "/SavePresetWithCID", [("i", cid), ("i", 0), ("i", block_count)]))

    def _save_edit_buffer_to(self, container: int, pos: int, name: str, *,
                             prechecked_empty: bool = False) -> Optional[int]:
        """Save the current edit buffer as a new preset at ``pos``; return its CID.

        Mirrors the editor's "Save Preset As -> Save As New": CreateContent then
        SavePresetWithCID.

        The whole create → confirm → save → cleanup sequence runs under
        :meth:`mutating`: the confirming re-list is only prompt for a client
        holding a 2001 subscription, and ``device save``'s CLI path doesn't
        open one of its own (unlike ``device install``). Nesting is cheap for
        the callers that do.

        ``prechecked_empty`` gates the failed-save stub cleanup exactly as it
        gates :meth:`_push_to_slot`'s (#95) — see that docstring for why it
        defaults to False and what an unprechecked (name, pos) match may be.
        Without the precheck the create runs through the #94 attribution gate
        (:meth:`_create_attributed`).
        """
        with self.mutating():
            cid = self._create_attributed(
                container, pos, name, prechecked_empty=prechecked_empty)
            if cid is None:
                return None
            if not self._save_preset_with_cid(cid):
                self._after_failed_write(
                    container, pos, name, prechecked_empty=prechecked_empty,
                    cid=cid)
                return None
            return cid

    # -- push arbitrary content to a preset (restore / clone / author) ------
    def _set_content_data(self, cid: int, blob: bytes) -> bool:
        """Write preset content to an existing CID (`/SetContentData`).

        ``blob`` may be either an edit-buffer (`_sbepgsm`) blob or an already
        stored-content blob; it is converted as needed.
        """
        blob = _content.to_content_data(bytes(blob))
        return self._ok(self._rpc("/SetContentData", [("i", cid), ("b", blob)]))

    def _push_to_slot(self, container: int, pos: int, name: str,
                     blob: bytes, *,
                     prechecked_empty: bool = False) -> Optional[int]:
        """Create a new preset at ``pos`` and write ``blob`` into it (restore a
        backup / clone / install authored content).  Returns the new CID.

        Runs under :meth:`mutating` for the whole create → confirm → write →
        cleanup sequence — the confirming re-list needs a subscription to be
        prompt (see :meth:`_confirm_created`). Nesting is cheap for callers
        that already hold one (``install_into_pool``, ``device install``,
        ``slots restore``, ``setlist sync``).

        ``prechecked_empty`` says the caller confirmed ``pos`` was empty before
        calling, which is what makes a same-name entry at ``pos`` afterwards
        unambiguously **ours** and therefore safe to clean up on a failed write.
        It **defaults to False** — deleting is the destructive answer, so a
        caller has to opt in deliberately rather than inherit permission.
        ``slots restore --force`` skips the precheck (#25), so there the entry
        at ``pos`` may be a **pre-existing occupant** — the #94 attribution
        gate (:meth:`_create_attributed`) is what keeps the write out of it."""
        with self.mutating():
            cid = self._create_attributed(
                container, pos, name, prechecked_empty=prechecked_empty)
            if cid is None:
                return None
            if not self._set_content_data(cid, blob):
                self._after_failed_write(
                    container, pos, name, prechecked_empty=prechecked_empty,
                    cid=cid)
                return None
            return cid

    def _create_attributed(self, container: int, pos: int, name: str, *,
                           prechecked_empty: bool) -> Optional[int]:
        """``/CreateContent`` with an attribution guarantee (#94); returns
        the created cid.

        With ``prechecked_empty`` this is exactly
        :meth:`_create_content_checked` — the caller's emptiness precheck
        already makes a (name, pos) match ours by construction, and no extra
        listing is paid.

        Without it (``slots restore --force``; ``install_into_pool`` with a
        caller-supplied pos) the confirming re-list's (name, pos) match could
        be a PRE-EXISTING occupant. Hardware characterization (fw 1.3.2
        b1340, 2026-07-27, `docs/superpowers/specs/2026-07-27-createcontent-
        followups.md`) established that /CreateContent at an occupied posi
        **INSERTS** — the new entry lands at the requested posi and the
        incumbent shifts down one — so a create that LANDED always yields a
        cid that did not exist before it. The container's cids are therefore
        snapshotted (strict — a timeout, or a listing row carrying no cid,
        raises BEFORE the create) and fed to
        the confirming re-list as ``exclude_cids``: a snapshot cid at
        (name, pos) is skipped as the incumbent — possibly under a stale
        listing that hasn't caught the INSERT yet, so the retries keep
        polling for the fresh cid instead of refusing outright (the
        ``--force`` restore-over-itself case, where the incumbent shares the
        name). Exhausting the retries on only-incumbent sightings raises
        from :meth:`_create_content_checked` without writing. The remaining
        check here guards the ``code == 0`` fast path, whose reply cid skips
        the re-list (#96): a reply cid found in the snapshot cannot be ours.
        Any cid returned is therefore snapshot-proven fresh, which is what
        licenses :meth:`_after_failed_write` to delete it by cid.
        """
        snapshot = None
        if not prechecked_empty:
            snapshot = {m.get("cid_")
                        for m in self.list_container(container, strict=True)}
            if None in snapshot:
                # A row without a cid means the snapshot cannot prove any
                # later cid fresh — the missing one might be the incumbent's.
                # Same fail-before-write posture as a strict-listing timeout.
                raise HelixError(
                    f"cannot attribution-gate /CreateContent for {name!r} at "
                    f"slot {pos}: the pre-create listing of container "
                    f"{container} contained an entry with no cid, so a "
                    f"pre-existing occupant could not be told apart from a "
                    f"fresh create. Nothing was written — retry")
        cid = self._create_content_checked(container, pos, name,
                                           exclude_cids=snapshot)
        if cid is not None and snapshot is not None and cid in snapshot:
            raise HelixError(
                f"/CreateContent for {name!r} at slot {pos} cannot be "
                f"attributed: cid {cid} already existed in container "
                f"{container} before the create, so it is the slot's "
                f"pre-existing occupant, not our new entry (the device "
                f"INSERTS at an occupied posi, so a landed create always "
                f"allocates a new cid). Nothing was written into it. If the "
                f"create lands late, an EMPTY stub named {name!r} may appear "
                f"at slot {pos}, shifting the occupant down one — re-list, "
                f"delete the stub, and retry against a slot that is empty")
        return cid

    def _after_failed_write(self, container: int, pos: int, name: str, *,
                            prechecked_empty: bool, cid: int) -> None:
        """Shared aftermath for a create-then-write that failed at the write
        (:meth:`_push_to_slot` / :meth:`_save_edit_buffer_to`, #95): clean up
        the just-created stub, which is provably ours either way — the caller
        prechecked the slot empty (making the (name, pos) re-list match
        unambiguous), or the #94 pre-create snapshot proved ``cid`` fresh
        (:meth:`_create_attributed` raises before any write otherwise), so it
        is deletable directly with no re-list."""
        if prechecked_empty:
            # cleanup: delete the entry we just created by (name, pos) —
            # the create-reply cid is unreliable, so never blind-delete it
            self._delete_created_stub(container, name, pos)
            return
        try:
            if self._delete(container, [cid]):
                # /RemoveContent leaves a GAP at the deleted posi — it does
                # not shift entries back — so the INSERT's +1 displacement of
                # the occupant and everything after it is permanent.
                logger.warning(
                    "cleaned up the just-created entry %r at slot %d in "
                    "container %s, but the create had INSERTED there: the "
                    "previous occupant and every subsequent preset now sit "
                    "one posi lower, with a gap at slot %d (deletes do not "
                    "shift entries back) — use `helixgen device reorder` to "
                    "restore placement", name, pos, container, pos)
                return
            why = f"the device refused to delete cid {cid}"
        except HelixError as exc:
            why = f"the delete failed: {exc}"
        logger.warning(
            "cleanup of the just-created entry %r at slot %d in "
            "container %s did not happen (%s) — an empty stub may be "
            "left behind; re-list to check", name, pos, container, why)

    def _create_status_error(self, name: str, pos: int,
                             reply_cid: Optional[int], code: Optional[int], *,
                             what: str = "pool",
                             verify_cmd: str = "helixgen device list",
                             listed_cleanly: bool = True,
                             saw_cidless: bool = False,
                             entry_is_empty_stub: bool = True,
                             ) -> "HelixError":
        """Build the error for a ``/CreateContent`` that could not be confirmed.

        Reached **only** after :meth:`_confirm_created` exhausted its bounded
        retries without finding the content, i.e. the genuine not-created case.
        It therefore **must not delete anything** (#38): an entry that would
        show up in a listing taken after that point is the create landing late
        against a lagging container index, and removing it is exactly the
        data loss this path used to cause. Cleanup stays with the callers that
        genuinely created something and then failed to write into it
        (:meth:`_push_to_slot` / :meth:`_save_edit_buffer_to`).

        ``what``/``verify_cmd`` label the container kind for the message. The
        preset paths (via :meth:`_create_content_checked`) take the defaults;
        only ``create_setlist`` overrides them, since it reuses this error for
        the setlists root (#66 residual).

        ``listed_cleanly`` is :meth:`_confirm_created`'s second return value:
        ``False`` means the **final** confirming listing failed, so the newest
        answer we have is "unreadable". The message must say "could not verify"
        there rather than assert the content is absent — on the documented-flaky
        Stadium stack a run of dropped listings would otherwise produce a
        confident, wrong diagnosis for a write that landed. It is deliberately
        the last attempt and not "any attempt": the container index lags a
        just-completed write, so an early clean-but-empty read is the normal
        shape of a create still propagating, and only a clean read at the end
        of the retry budget is evidence of absence.

        ``saw_cidless`` means a listing DID show ``(name, pos)`` but without a
        cid, so the entry is on the device and only its cid is unresolved.
        Telling the user the listing "never showed it" there would send them to
        re-create an entry that is already present.

        ``entry_is_empty_stub`` says what such a surviving entry actually
        CONTAINS, which differs by caller and changes the advice materially.
        This error is raised from :meth:`_create_content_checked`, i.e. before
        ``_set_content_data``/``_save_preset_with_cid`` has run — so on the
        preset paths the entry is an **empty stub** and must be deleted before
        retrying, even though ``device list`` will happily show its name.
        Saying "the content is on the device, don't retry" there would leave an
        empty preset squatting the slot and the user believing the write
        succeeded. ``create_setlist`` passes ``False``: an empty setlist
        container IS its deliverable, so a surviving entry needs no cleanup.

        ``code`` is ``None`` when no ``/status`` frame came back at all; the
        message says so rather than printing "status code None".
        """
        if entry_is_empty_stub:
            survivor = (f"an EMPTY {what} entry named {name!r} is most likely "
                        f"sitting at slot {pos} with no content in it: the "
                        f"create landed but the content write never ran. "
                        f"`{verify_cmd}` WILL show the name — that is the stub, "
                        f"not a saved tone. Delete it before retrying, or the "
                        f"retry duplicates the name")
        else:
            survivor = (f"the {what} appears to be on the device, so do NOT "
                        f"retry blindly: check with `{verify_cmd}` first, or a "
                        f"retry may duplicate it")
        reported = (f"returned status code {code}" if code is not None
                    else "sent no /status reply")
        # only code 1 is the known-benign dirty-edit-buffer flag; the rest of
        # the non-zero taxonomy is uncatalogued (docs/helix-protocol.md §9), so
        # riding this note on every message would point the user at an
        # unrelated precondition for a genuine device-side rejection.
        dirty = (" A code of 1 on its own is not an error — it reports that "
                 "the active preset has unsaved edits (backlog #38)."
                 if code == 1 else "")
        if saw_cidless:
            return HelixError(
                f"/CreateContent for {name!r} at slot {pos} {reported}, and the "
                f"{what} listing DID show an entry at that slot but never "
                f"reported a cid for it "
                f"({self.create_confirm_tries} attempts) — {survivor}." + dirty)
        if not listed_cleanly:
            return HelixError(
                f"/CreateContent for {name!r} at slot {pos} {reported}, "
                f"and the {what} listing could not be read on the final attempt "
                f"({self.create_confirm_tries} attempts) — so "
                f"whether the entry was created is UNKNOWN. Do not assume it "
                f"failed: check with `{verify_cmd}` before retrying, or a retry "
                f"may duplicate an entry that is already there"
                + (f" (and anything `{verify_cmd}` does show at slot {pos} is "
                   f"an EMPTY stub, not a saved tone — delete it first)"
                   if entry_is_empty_stub else "")
                + "." + dirty)
        if reply_cid is not None:
            detail = (f"the device reported new cid {reply_cid} but the {what} "
                      f"listing never showed it — verify with `{verify_cmd}` "
                      f"and delete it manually if it does turn up")
        else:
            detail = (f"no cid was reported and the {what} listing never showed "
                      f"it — verify with `{verify_cmd}`")
        return HelixError(
            f"/CreateContent for {name!r} at slot {pos} {reported}, and the "
            f"{what} listing was read cleanly but never showed the entry "
            f"({self.create_confirm_tries} attempts) — so the create really "
            f"did not land; {detail}." + dirty)

    # -- mutating() context: activate prompt propagation for writes --------
    @contextlib.contextmanager
    def mutating(self):
        """Hold a 2001 subscription open for the duration of a write batch.

        The device only propagates external content changes promptly while a
        client is subscribed to its 2001 change stream (that activates its
        watched-index monitor; without it, writes land against a lagging
        container index). This is the ``push_ir`` pattern, generalized: open a
        :class:`~helixgen.device.subscribe.HelixSubscriber` on 2001, settle
        ~``mutate_settle`` s, yield, and close it on exit.

        Nesting is safe — only the outermost ``with`` opens/closes the
        subscriber; inner ops that also call ``mutating()`` just bump a depth
        counter. This lets a caller wrap a whole batch
        (``with client.mutating(): ...``) while individual model-correct ops
        still guarantee a subscription when called on their own.
        """
        if self._mutating > 0:
            self._mutating += 1
            try:
                yield self
            finally:
                self._mutating -= 1
            return
        from .subscribe import HelixSubscriber
        # The 2001 subscriber is a prompt-propagation optimization, not
        # correctness-critical: if the flaky device refuses the subscribe socket,
        # log and carry on rather than aborting the whole write batch. A dropped
        # MAIN socket mid-mutation still surfaces via _rpc's retry/raise.
        sub = None
        try:
            sub = HelixSubscriber(self.ip, ports=(2001,))
            sub.connect()
            if self.mutate_settle:
                time.sleep(self.mutate_settle)
        except Exception as exc:  # noqa: BLE001 - optimization, never fatal
            logger.warning(
                "could not open 2001 change-stream subscriber (%s); continuing "
                "without prompt propagation", exc)
            sub = None
        self._mutating += 1
        try:
            yield self
        finally:
            self._mutating -= 1
            if sub is not None:
                try:
                    sub.close()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("error closing 2001 subscriber (%s)", exc)

    # -- model-correct write surface (pool + reference lifecycle) ----------
    def _lowest_empty_posi(self, container: int) -> int:
        """Lowest ``posi`` not currently occupied in ``container``.

        Feeds ``install_into_pool``/``create_setlist`` whenever the caller
        doesn't pin an explicit ``pos`` — i.e. it picks the slot that the very
        next ``/CreateContent`` will target. Listed **strictly** (backlog
        #40): with the legacy non-strict default, a timed-out/undecodable
        listing reads as "container empty" and this would return posi 0 even
        when the container is full — the subsequent ``/CreateContent`` then
        targets an already-occupied slot, a *positional* collision distinct
        from the *name* duplication #39 fixed (that one made an existing
        setlist look absent by name; this one makes an existing occupant at a
        given posi look absent by position). A strict failure here raises
        ``HelixError`` before any create is attempted, so both callers abort
        cleanly instead of writing into a real occupant.

        What the device does on an actual posi collision is unconfirmed: the
        protocol's non-zero `/status` error taxonomy is uncatalogued (see
        ``docs/helix-protocol.md`` §9 "Known-unknowns / TODO"), and the one
        non-zero code caught live so far — #38's ``code == 1``
        (``docs/superpowers/specs/2026-07-15-createcontent-status1-findings.md``)
        — turned out **not** to be an error at all: field 3 is the edit-buffer
        dirty flag (root-caused 2026-07-19), which is why the reproduction
        attempt against a freshly loaded preset returned ``code == 0`` 5/5.
        So no non-zero code has ever been observed to *mean* a rejection, and
        nothing here assumes an occupied-slot write would surface as one.
        Either way, an actually-occupied posi is exactly what this strict
        listing now prevents from being chosen in the first place.
        """
        used = {m.get("posi") for m in self.list_container(container, strict=True)}
        p = 0
        while p in used:
            p += 1
        return p

    def _pool_cid_by_name(self, name: str, pos: Optional[int] = None) -> Optional[int]:
        """Recover a pool preset's real ``cid_`` by ``name`` (create replies
        return an unreliable cid). If ``pos`` is given and several presets share
        the name, prefer the one at that slot."""
        matches = [m for m in self.list_presets(Container.POOL)
                   if m.get("name") == name]
        if not matches:
            return None
        if pos is not None:
            for m in matches:
                if m.get("posi") == pos:
                    return m.get("cid_")
        return matches[0].get("cid_")

    def install_into_pool(self, blob: bytes, name: str, *,
                          template_blob: Optional[bytes] = None,
                          pos: Optional[int] = None) -> Optional[int]:
        """Install preset ``blob`` as a new preset in the POOL (``-2``).

        Creates an empty preset in the pool then SetContentData's ``blob`` into
        it. If ``pos`` is ``None`` the lowest empty pool slot is chosen. The cid
        in the create reply is unreliable, so the pool is re-listed **by name**
        to recover the true cid, which is returned (``None`` on failure). With
        an explicit ``pos`` the create runs unprechecked and can also raise
        :class:`HelixError` — from the #94 attribution gate (the slot's
        occupant cannot be told from our new entry) or from the strict
        pre-create snapshot listing (a timeout raises before the create).

        ``template_blob`` is accepted for call-site symmetry with the authoring
        flow but is unused here — ``blob`` is already the full content to write.
        """
        with self.mutating():
            prechecked = pos is None
            if pos is None:
                pos = self._lowest_empty_posi(Container.POOL)
            # only the self-chosen posi above is known-empty; a caller-supplied
            # ``pos`` was never checked here, so it must not authorize the
            # failed-write cleanup to delete by (name, pos) — that entry could
            # be a pre-existing occupant (#38).
            cid = self._push_to_slot(Container.POOL, pos, name, blob,
                                     prechecked_empty=prechecked)
            if cid is None:
                return None
            real = self._pool_cid_by_name(name, pos=pos)
            return real if real is not None else cid

    def reference_into_setlist(self, setlist_cid: int, pool_cid: int,
                               pos: int) -> Optional[int]:
        """Add a **reference** to pool preset ``pool_cid`` into setlist
        ``setlist_cid`` at slot ``pos`` (a ``cctp==1003`` entry whose ``rcid``
        points at the pool preset). The reference's own cid is recovered by
        re-listing the setlist (match ``rcid``/``posi``) and returned; ``None``
        on failure."""
        with self.mutating():
            if not self._create_copy(setlist_cid, [pool_cid], pos):
                return None
            refs = [m for m in self.list_container(setlist_cid)
                    if m.get("cctp") == Cctp.REFERENCE]
            # Prefer an exact (rcid, posi) match, then rcid, then posi.
            for m in refs:
                if m.get("rcid") == pool_cid and m.get("posi") == pos:
                    return m.get("cid_")
            for m in refs:
                if m.get("rcid") == pool_cid:
                    return m.get("cid_")
            for m in refs:
                if m.get("posi") == pos:
                    return m.get("cid_")
            return None

    def remove_reference(self, setlist_cid: int, ref_cid: int) -> bool:
        """Remove a setlist **reference** (``RemoveContent`` of ``ref_cid`` from
        ``setlist_cid``). ``ref_cid`` MUST be a reference cid — never a pool
        preset cid; removing the reference leaves the pool preset untouched."""
        with self.mutating():
            return self._delete(setlist_cid, [ref_cid])

    def delete_irs(self, cids: Sequence[int]) -> bool:
        """Delete user IRs by cid from the device (``/RemoveContent`` on the
        USER_IRS container ``-11`` — the same command preset delete uses).
        Callers resolve name/hash → cid first (``maintenance.resolve_device_ir``)."""
        with self.mutating():
            return self._delete(Container.USER_IRS, list(cids))

    def create_setlist(self, name: str, pos: Optional[int] = None) -> Optional[int]:
        """Create a new (empty) setlist on the device; return its cid.

        Sends ``/CreateContent`` under the setlists root ``-5`` with
        ``ctype=1003`` (live-verified 2026-07-14 — closes backlog #8). Like
        preset creation, the cid in the create reply can be unreliable, so the
        root is re-listed by name to recover the real cid.

        A **non-zero status code is not a failure** (#38, root-caused
        2026-07-19): field 3 of the ``/status`` reply carries the device's
        edit-buffer dirty flag, not an error code. It is resolved the same way
        the push/save paths resolve it — :meth:`_confirm_created` re-lists the
        setlists root, and only a setlist that is **genuinely absent** after
        the bounded retries raises. That path deletes **nothing**: the old
        self-cleaning cleanup is exactly what destroyed creates that had
        landed.
        """
        with self.mutating():
            if pos is None:
                pos = self._lowest_empty_posi(Container.SETLISTS_ROOT)
            msgpack = self._load_msgpack()
            reply_cid: Optional[int] = None
            code: Optional[int] = None
            for addr, args in self._rpc(
                    "/CreateContent",
                    [("i", int(Container.SETLISTS_ROOT)), ("i", int(pos)),
                     ("i", CTYPE_SETLIST), ("b", msgpack.packb({"name": name}))]):
                if addr == "/status" and len(args) >= 3:
                    reply_cid, code = args[1], args[2]
            created = reply_cid
            if code != 0:
                # #38: a non-zero code only reports the edit-buffer dirty flag,
                # so confirm by re-listing the setlists root before calling it
                # a failure — the container is usually right there. Only a
                # genuinely absent container raises, and that path deletes
                # nothing, matching _push_to_slot / _save_edit_buffer_to.
                # ``code is None`` (no /status frame at all) routes here too,
                # matching _create_content_checked: on the flaky Stadium stack
                # a dropped reply says nothing about whether the create landed,
                # and reporting failure for a setlist that IS on the device is
                # the same #38 false negative — worse here, because
                # `setlist duplicate`'s auto-create aborts on it without
                # cleanup and leaks the setlist it claims not to have made.
                created, listed_cleanly, saw_cidless, _ = self._confirm_created(
                    int(Container.SETLISTS_ROOT), name, int(pos))
                if created is None:
                    # _confirm_created matches on exact name AND posi, which is
                    # the right test for the preset paths (a slot the caller
                    # checked empty). Nothing live-verifies that a ctype=1003
                    # create lands at the requested posi, and setlist names are
                    # matched case-insensitively everywhere else, so fall back
                    # to the posi-agnostic, case-insensitive lookup the rest of
                    # this method already trusts before declaring a failure —
                    # raising for a setlist that IS on the device is the very
                    # #38 false negative this path exists to remove, and
                    # `setlist duplicate`'s auto-create leaks it.
                    created = self.resolve_setlist_cid(name, strict=False)
                if created is None:
                    raise self._create_status_error(
                        name, int(pos), reply_cid,
                        code, what="setlist",
                        verify_cmd="helixgen device setlists",
                        listed_cleanly=listed_cleanly, saw_cidless=saw_cidless,
                        # an empty setlist container is the deliverable here,
                        # unlike the preset paths' contentless stub
                        entry_is_empty_stub=False)
            if created is None:
                return None
            # The create-reply cid is unreliable (same as preset creation), so
            # the root is re-listed by name — with retries, since listings lag
            # briefly after a write. The reply cid is only a last-resort
            # fallback. This lookup is deliberately non-strict: we already KNOW
            # the device just accepted the create (status 0 above), so a
            # transient listing failure here means "not yet visible, keep
            # polling" — the same as a clean listing that doesn't have it yet
            # — not "duplicate risk" (there's nothing left to auto-create).
            for i in range(4):
                real = self.resolve_setlist_cid(name, strict=False)
                if real is not None:
                    return real
                if i < 3:
                    time.sleep(0.25)
            logger.warning(
                "setlist %r created but not yet listed under -5; falling back "
                "to the create-reply cid %s (unreliable — re-list to confirm)",
                name, created)
            return created

    def delete_setlist(self, cid: int) -> bool:
        """Delete a setlist container (``/RemoveContent`` from the root ``-5``).

        The setlist's references die with it; the pool presets they pointed at
        are untouched (live-verified — never-orphan holds). ``cid`` MUST be a
        setlist cid, never a pool preset cid.
        """
        with self.mutating():
            return self._delete(Container.SETLISTS_ROOT, [int(cid)])

    def duplicate_setlist_refs(self, src_cid: int, dst_cid: int) -> int:
        """Copy setlist ``src_cid``'s references into ``dst_cid`` (which must
        currently hold none), preserving order. Returns the number copied.

        References are copies of *pointers* (``rcid``) — the pool presets are
        shared, not duplicated. Raises :class:`HelixError` if the destination
        already has references (a partial merge is a different operation) or a
        copy fails partway.
        """
        with self.mutating():
            dst_refs = [m for m in self.list_container(dst_cid, strict=True)
                        if m.get("cctp") == Cctp.REFERENCE]
            if dst_refs:
                raise HelixError(
                    f"destination setlist cid {dst_cid} is not empty "
                    f"({len(dst_refs)} references); duplicate needs an empty "
                    "target")
            src_refs = [m for m in self.list_container(src_cid, strict=True)
                        if m.get("cctp") == Cctp.REFERENCE]
            src_refs.sort(key=lambda m: m.get("posi", 0))
            copied = 0
            for i, r in enumerate(src_refs):
                if self.reference_into_setlist(dst_cid, r.get("rcid"), i) is None:
                    raise HelixError(
                        f"failed to copy reference {r.get('name')!r} "
                        f"(rcid {r.get('rcid')}) at position {i}; destination "
                        "setlist is partially filled — delete it and retry")
                copied += 1
            return copied

    def mirror_setlist(self, setlist_cid: int,
                       ordered_pool_cids: Sequence[int]) -> Dict[str, list]:
        """Reconcile ``setlist_cid``'s references to exactly ``ordered_pool_cids``
        in order.

        Lists the current references (``cctp==1003``, with ``rcid`` + ``posi``),
        removes every reference whose ``(rcid, posi)`` isn't in the desired
        sequence, then adds the desired references at their target positions.
        Pool presets are NEVER deleted (no orphaning). Returns
        ``{"added": [ref_cid, ...], "removed": [ref_cid, ...]}``.

        STRICT listing (#39 audit): this is the add/remove reconciliation gate
        — a truncated/timed-out read would make a reference that's actually
        present look absent, and the "add" pass below would then create a
        **second** reference to the same pool preset at that position (a
        duplicate, the same failure class #39 fixed for setlist names).
        """
        with self.mutating():
            current = [m for m in self.list_container(setlist_cid, strict=True)
                       if m.get("cctp") == Cctp.REFERENCE]
            desired = list(enumerate(ordered_pool_cids))  # (pos, pool_cid)
            desired_set = {(pos, pool_cid) for pos, pool_cid in desired}
            keep: set = set()
            removed: list = []
            for m in current:
                key = (m.get("posi"), m.get("rcid"))
                if key in desired_set:
                    keep.add(key)
                else:
                    if self.remove_reference(setlist_cid, m.get("cid_")):
                        removed.append(m.get("cid_"))
            added: list = []
            for pos, pool_cid in desired:
                if (pos, pool_cid) in keep:
                    continue
                ref = self.reference_into_setlist(setlist_cid, pool_cid, pos)
                if ref is not None:
                    added.append(ref)
            return {"added": added, "removed": removed}


def confirm_ir_listed(client, hash_hex: str) -> bool:
    """Is ``hash_hex`` in the ``-11`` IR listing, forcing a cache refresh if
    needed? The shared wedge discriminator (#93), used by ``sftp.push_ir``'s
    "already on device" verdict and :meth:`HelixClient.device_ir_hashes`.

    The ``-11`` listing cache is not invalidated by watched-dir imports
    (hardware-observed 2026-07-27, fw 1.3.2 b1340), so absence alone proves
    nothing — a healthy IR imported by a non-nudging client is unlisted too.
    An RPC content write refreshes the cache, so a same-name rename of any
    listed row is a state-neutral nudge; only a hash still unlisted AFTER
    that confirmed refresh is truly wedged (file + path index resolving, no
    registry entry).

    Returns ``False`` only on that CONFIRMED absence. Everything
    unconfirmable returns ``True`` — a failed listing (flaky transport is
    the common case), no listed row with a usable ``(cid_, name)`` to rename
    (renaming to a missing/``None`` name would blank a real IR's display
    name; an EMPTY listing is the single-wedged-IR blind spot), a dropped
    rename reply (``False``, never an exception) — the caller then falls
    back to trusting the point lookup. A listed row whose hash could not be
    normalized (``None``) may BE this hash, so it vetoes the wedge verdict
    exactly like a match.
    """
    def _hits(rows):
        return any(m["hash"] in (hash_hex, None) for m in rows)

    try:
        rows = client.list_irs(strict=True, include_unusable=True)
        if _hits(rows):
            return True
        nudge = next(
            (r for r in rows
             if isinstance(r.get("cid_"), int)
             and isinstance(r.get("name"), str) and r["name"]), None)
        if nudge is not None and client.rename(nudge["cid_"], nudge["name"]):
            return _hits(client.list_irs(strict=True, include_unusable=True))
        return True
    except HelixError:
        return True
