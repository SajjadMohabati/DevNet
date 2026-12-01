"""GitHub Releases version manager and one-click updater for DevNet on Linux.

Checks ``https://api.github.com/repos/SajjadMohabati/DevNet/releases/latest``
every few hours (and on demand), downloads the matching ``.deb`` or ``.rpm``
package with live progress, installs it via ``devnet-helper``, and restarts
DevNet into the new version.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Tuple

try:
    from gi.repository import GLib
except (ImportError, ModuleNotFoundError):
    GLib = None  # type: ignore

from . import app_info, privilege
from .shell import background, on_main, open_uri, which
from .storage import Settings

log = logging.getLogger(__name__)

GITHUB_REPO = "SajjadMohabati/DevNet"
RELEASES_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
CHECK_INTERVAL_SECONDS = 4 * 60 * 60  # 4 hours
STARTUP_DELAY_SECONDS = 15
USER_AGENT = f"DevNet/{app_info.VERSION} (Linux)"


def parse_version(value: str) -> Tuple[int, ...]:
    """Parse a version tag like ``v1.4.2`` or ``1.3.0`` into a comparable tuple."""
    cleaned = (value or "").strip().lstrip("vV")
    # Drop pre-release / build suffixes after '-' or '+' for numeric comparison.
    core = re.split(r"[-+]", cleaned, maxsplit=1)[0]
    parts: List[int] = []
    for token in core.split("."):
        if token.isdigit():
            parts.append(int(token))
        else:
            match = re.match(r"^(\d+)", token)
            parts.append(int(match.group(1)) if match else 0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def is_newer(remote: str, current: str) -> bool:
    return parse_version(remote) > parse_version(current)


@dataclass
class ReleaseAsset:
    name: str
    url: str
    size: int = 0


@dataclass
class ReleaseInfo:
    version: str
    tag: str
    html_url: str
    notes: str = ""
    assets: List[ReleaseAsset] = field(default_factory=list)

    @classmethod
    def from_github(cls, payload: dict) -> Optional["ReleaseInfo"]:
        tag = str(payload.get("tag_name") or "").strip()
        if not tag:
            return None
        version = tag.lstrip("vV")
        html_url = str(payload.get("html_url") or f"{app_info.REPO}/releases/latest")
        notes = str(payload.get("body") or "").strip()
        assets: List[ReleaseAsset] = []
        for item in payload.get("assets") or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "")
            url = str(item.get("browser_download_url") or "")
            if name and url.startswith("https://"):
                assets.append(
                    ReleaseAsset(name=name, url=url, size=int(item.get("size") or 0))
                )
        return cls(version=version, tag=tag, html_url=html_url, notes=notes, assets=assets)


def preferred_package_kind() -> str:
    """Return ``deb``, ``rpm``, or ``""`` depending on the host package manager."""
    if which("dpkg"):
        return "deb"
    if which("rpm"):
        return "rpm"
    return ""


def select_linux_asset(release: ReleaseInfo, kind: Optional[str] = None) -> Optional[ReleaseAsset]:
    """Pick the best package asset (.deb or .rpm) for this Linux distribution."""
    pkg_kind = preferred_package_kind() if kind is None else kind
    if not pkg_kind:
        return None
    suffix = f".{pkg_kind}"
    matches = [a for a in release.assets if a.name.lower().endswith(suffix)]
    if not matches:
        return None
    # Prefer an architecture-independent or explicitly devnet-named package.
    matches.sort(key=lambda a: (not a.name.lower().startswith("devnet"), a.name))
    return matches[0]


def fetch_latest_release(timeout: float = 12.0) -> ReleaseInfo:
    request = urllib.request.Request(
        RELEASES_API,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": USER_AGENT,
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read(512_000).decode("utf-8", "replace"))
    if not isinstance(payload, dict):
        raise ValueError("Unexpected response from GitHub.")
    info = ReleaseInfo.from_github(payload)
    if info is None:
        raise ValueError("Release metadata missing tag_name.")
    return info


class UpdateStore:
    """Observable GitHub Releases updater with periodic checks and one-click install."""

    def __init__(
        self,
        settings: Settings,
        *,
        on_notify: Optional[Callable[[ReleaseInfo], None]] = None,
        on_restart: Optional[Callable[[], None]] = None,
        autostart: bool = True,
    ) -> None:
        self.settings = settings
        self.current_version = app_info.VERSION
        self.latest: Optional[ReleaseInfo] = None
        self.state = "idle"  # idle | checking | available | up_to_date | downloading | installing | error
        self.progress = 0.0
        self.status_text = ""
        self.error: Optional[str] = None
        self.last_checked = float(settings.get("update_last_checked", 0) or 0)

        self._on_notify = on_notify
        self._on_restart = on_restart
        self._listeners: List[Callable[[], None]] = []
        self._notified_version = ""
        self._closed = False
        self._startup_source: Optional[int] = None
        self._periodic_source: Optional[int] = None
        self._reset_source: Optional[int] = None
        self._lock = threading.Lock()

        if autostart and GLib is not None:
            self._startup_source = GLib.timeout_add_seconds(
                STARTUP_DELAY_SECONDS, self._startup_check
            )
            self._periodic_source = GLib.timeout_add_seconds(
                CHECK_INTERVAL_SECONDS, self._periodic_check
            )

    # -- events -----------------------------------------------------------
    def subscribe(self, callback: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(callback)

        def unsubscribe() -> None:
            try:
                self._listeners.remove(callback)
            except ValueError:
                pass

        return unsubscribe

    def notify(self) -> None:
        for callback in list(self._listeners):
            try:
                callback()
            except Exception:
                log.exception("updater listener failed")

    def close(self) -> None:
        self._closed = True
        for attr in ("_startup_source", "_periodic_source", "_reset_source"):
            source = getattr(self, attr, None)
            if source is not None and GLib is not None:
                try:
                    GLib.source_remove(source)
                except Exception:
                    pass
                setattr(self, attr, None)
        self._listeners.clear()

    # -- properties -------------------------------------------------------
    @property
    def busy(self) -> bool:
        return self.state in {"checking", "downloading", "installing"}

    @property
    def available(self) -> bool:
        return self.latest is not None and is_newer(self.latest.version, self.current_version)

    # -- scheduled checks -------------------------------------------------
    def _startup_check(self) -> bool:
        self._startup_source = None
        if not self._closed:
            if time.time() - self.last_checked >= CHECK_INTERVAL_SECONDS:
                self.check(manual=False)
            elif self.latest is None:
                self.check(manual=False)
        return False

    def _periodic_check(self) -> bool:
        if self._closed:
            return False
        self.check(manual=False)
        return True

    # -- check for updates ------------------------------------------------
    def check(self, manual: bool = True) -> None:
        if self.busy or self._closed:
            return
        self.error = None
        if manual:
            self.state = "checking"
            self.status_text = "Checking for updates…"
            self.notify()
        background(lambda: self._check_worker(manual))

    def _check_worker(self, manual: bool) -> None:
        try:
            release = fetch_latest_release()
            on_main(lambda: self._finish_check(release, None, manual))
        except Exception as exc:
            log.info("update check failed: %s", exc)
            message = "Couldn’t reach GitHub to check for updates."
            if isinstance(exc, urllib.error.HTTPError) and exc.code == 404:
                message = "No GitHub releases published yet."
            on_main(lambda: self._finish_check(None, message, manual))

    def _finish_check(
        self, release: Optional[ReleaseInfo], error: Optional[str], manual: bool
    ) -> None:
        if self._closed:
            return
        if error:
            if manual:
                self.state = "error"
                self.error = error
                self.status_text = error
                self.notify()
            return
        assert release is not None
        self.last_checked = time.time()
        self.settings.set("update_last_checked", int(self.last_checked))
        self.latest = release
        self.error = None

        if is_newer(release.version, self.current_version):
            self.state = "available"
            self.status_text = f"DevNet {release.version} is available"
            self.notify()
            if self._notified_version != release.version:
                self._notified_version = release.version
                if self._on_notify is not None:
                    try:
                        self._on_notify(release)
                    except Exception:
                        log.exception("update notification callback failed")
        else:
            if manual:
                self.state = "up_to_date"
                self.status_text = f"Up to date ({self.current_version})"
                self.notify()
                self._schedule_idle_reset()
            else:
                self.state = "idle"
                self.status_text = ""
                self.notify()

    def _schedule_idle_reset(self) -> None:
        if GLib is None:
            return
        if self._reset_source is not None:
            try:
                GLib.source_remove(self._reset_source)
            except Exception:
                pass
        self._reset_source = GLib.timeout_add_seconds(5, self._reset_to_idle)

    def _reset_to_idle(self) -> bool:
        self._reset_source = None
        if self.state == "up_to_date":
            self.state = "idle"
            self.status_text = ""
            self.notify()
        return False

    # -- download & install -----------------------------------------------
    def install(self) -> None:
        if self.busy or self._closed or self.latest is None:
            return
        release = self.latest
        asset = select_linux_asset(release)
        if asset is None or not privilege.helper_installed():
            # Fallback: open the release page directly in the user's browser.
            open_uri(release.html_url)
            return
        self.error = None
        self.state = "downloading"
        self.progress = 0.0
        self.status_text = f"Downloading {release.version}…"
        self.notify()
        background(lambda: self._install_worker(release, asset))

    def _install_worker(self, release: ReleaseInfo, asset: ReleaseAsset) -> None:
        suffix = ".deb" if asset.name.lower().endswith(".deb") else ".rpm"
        tmp_path: Optional[str] = None
        try:
            fd, tmp_path = tempfile.mkstemp(prefix="devnet-update-", suffix=suffix)
            os.close(fd)
            os.chmod(tmp_path, 0o644)

            req = urllib.request.Request(asset.url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=30) as response, open(tmp_path, "wb") as out:
                total = asset.size or int(response.headers.get("Content-Length") or 0)
                downloaded = 0
                last_emit = 0.0
                while True:
                    chunk = response.read(65536)
                    if not chunk:
                        break
                    out.write(chunk)
                    downloaded += len(chunk)
                    now = time.monotonic()
                    if total > 0 and now - last_emit >= 0.1:
                        last_emit = now
                        frac = min(0.95, downloaded / total)
                        on_main(lambda f=frac: self._set_progress(f))

            on_main(lambda: self._set_installing(release.version))
            error = privilege.install_update(tmp_path)
            if error:
                on_main(lambda e=error: self._finish_install(e))
            else:
                on_main(lambda: self._finish_install(""))
        except Exception as exc:
            log.warning("update install failed: %s", exc)
            on_main(lambda e=f"Update failed: {exc}": self._finish_install(e))
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def _set_progress(self, fraction: float) -> None:
        if self.state == "downloading":
            self.progress = fraction
            self.notify()

    def _set_installing(self, version: str) -> None:
        self.state = "installing"
        self.progress = 1.0
        self.status_text = f"Installing {version}…"
        self.notify()

    def _finish_install(self, error: str) -> None:
        if self._closed:
            return
        if error:
            self.state = "available" if self.available else "error"
            self.error = error
            self.status_text = error
            self.progress = 0.0
            self.notify()
            return
        self.status_text = "Restarting DevNet…"
        self.notify()
        if self._on_restart is not None:
            self._on_restart()
        else:
            restart_self()


def restart_self() -> None:
    """Re-exec the updated DevNet binary cleanly."""
    executable = which("devnet")
    if executable:
        os.execv(executable, [executable, "--window"])
    os.execv(sys.executable, [sys.executable, "-m", "devnet", "--window"])


__all__ = [
    "CHECK_INTERVAL_SECONDS",
    "GITHUB_REPO",
    "ReleaseAsset",
    "ReleaseInfo",
    "UpdateStore",
    "fetch_latest_release",
    "is_newer",
    "parse_version",
    "preferred_package_kind",
    "restart_self",
    "select_linux_asset",
]
