"""HelixClient.connect() rides the configurable connect-retry backoff."""
from __future__ import annotations

from helixgen.device import discovery
from helixgen.device.client import HelixClient
from helixgen.preferences import ConnectRetry


def test_connect_uses_connect_retry_with_client_values(monkeypatch):
    recorded = {}

    def fake_retry(ip, port, *, attempts, base_delay, max_delay, timeout):
        recorded.update(ip=ip, port=port, attempts=attempts,
                        base_delay=base_delay, max_delay=max_delay, timeout=timeout)
        return None

    monkeypatch.setattr(discovery, "connect_retry", fake_retry)
    h = HelixClient("1.2.3.4")
    monkeypatch.setattr(h, "_open_socket", lambda: None)

    h.connect(verify=False)

    assert recorded["ip"] == "1.2.3.4"
    assert recorded["attempts"] == 4
    assert recorded["base_delay"] == 0.5
    assert recorded["max_delay"] == 4.0


def test_connect_retry_attempts_forwarded(monkeypatch):
    recorded = {}

    def fake_retry(ip, port, *, attempts, base_delay, max_delay, timeout):
        recorded["attempts"] = attempts
        return None

    monkeypatch.setattr(discovery, "connect_retry", fake_retry)
    h = HelixClient("1.2.3.4", connect_retry_attempts=1)
    monkeypatch.setattr(h, "_open_socket", lambda: None)

    h.connect(verify=False)

    assert recorded["attempts"] == 1


def test_client_defaults_match_preferences():
    """Client's baked defaults must not drift from the preference defaults."""
    h = HelixClient("1.2.3.4")
    cr = ConnectRetry()
    assert (h.connect_retry_attempts,
            h.connect_retry_base_delay,
            h.connect_retry_max_delay) == (cr.attempts, cr.base_delay, cr.max_delay)
