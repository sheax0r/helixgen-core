"""Bounded connect-retry primitive (timeout class only) — hgc connect-retry.

The Stadium LAN is flaky; a transient *timeout* at connect time should be
ridden out with bounded backoff, while a deterministic failure (refused /
local-network denial) must fail fast. These tests drive a fake probe so no
socket or real sleep is touched.
"""
from __future__ import annotations

from helixgen.device import discovery


def _fake_probe(results):
    """Return a _connect_probe stand-in yielding the given (reason, retryable)
    tuples in order, recording how many times it was called."""
    calls = {"n": 0}
    seq = list(results)

    def probe(ip, port, *, timeout):
        i = calls["n"]
        calls["n"] += 1
        return seq[min(i, len(seq) - 1)]

    return probe, calls


def test_retries_timeout_then_succeeds(monkeypatch):
    timeout = ("TCP connect timed out after 2s — ...", True)
    ok = (None, False)
    probe, calls = _fake_probe([timeout, timeout, ok])
    sleeps = []
    monkeypatch.setattr(discovery, "_connect_probe", probe)
    monkeypatch.setattr(discovery.time, "sleep", lambda s: sleeps.append(s))

    why = discovery.connect_retry("1.2.3.4", 2002, attempts=4,
                                  base_delay=0.5, max_delay=4.0, timeout=2.0)

    assert why is None
    assert calls["n"] == 3
    assert len(sleeps) == 2


def test_refused_does_not_retry(monkeypatch):
    refused = ("connection refused — ...", False)
    probe, calls = _fake_probe([refused])
    sleeps = []
    monkeypatch.setattr(discovery, "_connect_probe", probe)
    monkeypatch.setattr(discovery.time, "sleep", lambda s: sleeps.append(s))

    why = discovery.connect_retry("1.2.3.4", 2002, attempts=4,
                                  base_delay=0.5, max_delay=4.0, timeout=2.0)

    assert why == "connection refused — ..."
    assert calls["n"] == 1
    assert sleeps == []


def test_attempts_one_disables(monkeypatch):
    timeout = ("TCP connect timed out — ...", True)
    probe, calls = _fake_probe([timeout])
    sleeps = []
    monkeypatch.setattr(discovery, "_connect_probe", probe)
    monkeypatch.setattr(discovery.time, "sleep", lambda s: sleeps.append(s))

    why = discovery.connect_retry("1.2.3.4", 2002, attempts=1,
                                  base_delay=0.5, max_delay=4.0, timeout=2.0)

    assert why == "TCP connect timed out — ..."
    assert calls["n"] == 1
    assert sleeps == []


def test_exhausts_and_returns_last_reason(monkeypatch):
    timeout = ("TCP connect timed out — ...", True)
    probe, calls = _fake_probe([timeout])
    sleeps = []
    monkeypatch.setattr(discovery, "_connect_probe", probe)
    monkeypatch.setattr(discovery.time, "sleep", lambda s: sleeps.append(s))

    why = discovery.connect_retry("1.2.3.4", 2002, attempts=3,
                                  base_delay=0.5, max_delay=4.0, timeout=2.0)

    assert why == "TCP connect timed out — ..."
    assert calls["n"] == 3
    assert len(sleeps) == 2


def test_backoff_capped(monkeypatch):
    timeout = ("TCP connect timed out — ...", True)
    probe, _ = _fake_probe([timeout])
    sleeps = []
    monkeypatch.setattr(discovery, "_connect_probe", probe)
    monkeypatch.setattr(discovery.time, "sleep", lambda s: sleeps.append(s))

    discovery.connect_retry("1.2.3.4", 2002, attempts=6,
                            base_delay=0.5, max_delay=4.0, timeout=2.0)

    assert sleeps, "expected backoff sleeps"
    assert all(s <= 4.0 for s in sleeps)


def test_attempts_capped_to_avoid_hang(monkeypatch):
    """A pathological `attempts` must not loop thousands of times (hours of
    real probes) nor overflow `2**n`. connect_retry caps the try count."""
    timeout = ("TCP connect timed out — ...", True)
    probe, calls = _fake_probe([timeout])
    monkeypatch.setattr(discovery, "_connect_probe", probe)
    monkeypatch.setattr(discovery.time, "sleep", lambda s: None)

    why = discovery.connect_retry("1.2.3.4", 2002, attempts=1000,
                                  base_delay=0.5, max_delay=4.0, timeout=2.0)

    assert why is not None
    assert calls["n"] <= 20


def test_connect_error_contract_preserved(monkeypatch):
    """connect_error still returns just the reason string (delegates to probe)."""
    probe, _ = _fake_probe([("connection refused — ...", False)])
    monkeypatch.setattr(discovery, "_connect_probe", probe)
    assert discovery.connect_error("1.2.3.4", 2002) == "connection refused — ..."
