"""Open the live chain editor in a standalone, chromeless app window instead
of the user's default browser (hgc-yoq).

When an installed Chromium-family browser is found, we launch it in app mode
(``--app=<url>``) against a dedicated ``--user-data-dir`` under the helixgen
home, so no 127.0.0.1 URL lands in the user's real browser profile or
history, and the window has no tabs or address bar. Pure subprocess — no new
dependency. Callers fall back to ``webbrowser.open`` when :func:`launch`
returns ``None``.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import threading
from urllib.parse import urlsplit

from helixgen import home

logger = logging.getLogger("helixgen.liveedit")

# macOS app-bundle executables, in preference order.
_MAC_BINARIES = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
]
# PATH names for Linux / other platforms.
_PATH_NAMES = [
    "google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
    "brave-browser", "microsoft-edge", "microsoft-edge-stable",
]


def find_chromium(*, is_macos=None, exists=os.path.exists, which=shutil.which):
    """Path to an installed Chromium-family browser, or ``None``.

    ``exists``/``which`` are injectable so discovery is testable without
    touching the real filesystem or PATH.
    """
    if is_macos is None:
        is_macos = sys.platform == "darwin"
    if is_macos:
        for path in _MAC_BINARIES:
            if exists(path):
                return path
    for name in _PATH_NAMES:
        found = which(name)
        if found:
            return found
    return None


def user_data_dir(url: str) -> str:
    """Dedicated, isolated browser profile dir under the helixgen home, keyed
    on the editor's HTTP port (each ``device live`` binds its own) so two
    concurrent editors never share one Chromium profile. Sharing it means the
    second launch hits the profile's SingletonLock, Chromium forwards the
    ``--app`` to the FIRST window and the new process exits at once, whose
    ``on_exit`` then kills the second editor's server (hgc-yoq)."""
    port = urlsplit(url).port or "default"
    return str(home.helixgen_home() / "live-window" / str(port))


def app_command(binary: str, url: str, data_dir: str) -> list[str]:
    """argv for a chromeless, profile-isolated app window.

    The fresh per-port ``--user-data-dir`` means Chrome treats every launch as
    a first run — hence ``--no-first-run`` (skip the welcome flow) and
    ``--no-default-browser-check`` (skip the "make Chrome your default?"
    nag), neither of which the app window should ever raise.

    ``--window-size`` opens the window wide enough for the four-pane Stadium
    shell (page.html turns it on above 1340px; Chromium's default app-window
    size is narrower, so without this the user always sees the single-column
    fallback). It applies to a window with no saved bounds yet; a profile that
    has already stored a narrower placement for this port may reopen at that
    size, in which case the user widens the window once and it sticks."""
    return [binary, f"--app={url}", f"--user-data-dir={data_dir}",
            "--no-first-run", "--no-default-browser-check",
            "--window-size=1440,900"]


def launch(url: str, *, on_exit=None, binary=None):
    """Open ``url`` in a Chromium app window. Returns the ``Popen`` child, or
    ``None`` if no Chromium-family browser is installed (caller then falls
    back to the default browser). When ``on_exit`` is given, a daemon thread
    calls it once the window closes, so the caller can stop the server."""
    binary = binary or find_chromium()
    if not binary:
        return None
    data_dir = user_data_dir(url)
    os.makedirs(data_dir, exist_ok=True)
    proc = subprocess.Popen(app_command(binary, url, data_dir),  # noqa: S603
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    if on_exit is not None:
        def _watch():
            try:
                proc.wait()
            except Exception:  # noqa: BLE001 — a reaped child must still stop us
                logger.debug("live editor: app-window wait failed", exc_info=True)
            on_exit()
        threading.Thread(target=_watch, daemon=True).start()
    return proc


def terminate(proc) -> bool:
    """Close a still-running app-window child, if any.

    Ctrl-C stops the editor's server but leaves the chromeless app window open
    showing a dead ``127.0.0.1`` (hgc-a7h) — the server's own close path can't
    reach the browser child. The ``device live`` command calls this when the
    server stops. Returns ``True`` if it terminated a running window, ``False``
    if the proc was ``None`` or had already exited (e.g. the user closed the
    window, which is what stopped the server). Never raises."""
    if proc is None:
        return False
    try:
        if proc.poll() is None:
            proc.terminate()
            return True
    except Exception:  # noqa: BLE001 — teardown is best-effort
        logger.debug("live editor: app-window terminate failed", exc_info=True)
    return False
