"""Dark Reader, for the half of dark mode a preference cannot do.

``color_scheme="dark"`` tells a site the user prefers a dark theme, which only
helps on a site that *has* one. Everything else stays as light as it was, and
"dark mode" meaning "most of the web, sometimes" is not what anyone asks for.
Dark Reader recolours the page itself, so a site with no dark theme gets one.

Fetched from addons.mozilla.org on first use and kept in ``data/addons`` next
to the profile database. That is ours rather than the launcher's: camoucat
bundles its own addons inside each browser build now and no longer downloads
any, so it has neither a shared addons directory nor a download helper to
borrow. Downloading it here with the standard library leaves nothing to break
the next time upstream moves its own addons around.

The cost is real and worth stating: this is a second extension in the browser,
it is visible to a page that goes looking -- it stamps ``data-darkreader-*``
attributes on ``<html>`` -- and it changes what every page renders. That is the
trade this makes in exchange for actually being dark, and it is why it rides on
a per-profile switch rather than being always on.
"""

from __future__ import annotations

import io
import shutil
import urllib.request
import zipfile
from pathlib import Path

from loguru import logger

# The AMO "latest" endpoint, so the extension tracks its own releases rather
# than a version pinned in here.
DARK_READER_XPI = "https://addons.mozilla.org/firefox/downloads/latest/darkreader/latest.xpi"
ADDON_NAME = "DARKREADER"

# Beside the profile database, which is "data/profiles.db" relative to the
# working directory the manager is started in; the launchers set that to the
# install. Same convention, same folder, nothing new to back up.
ADDONS_DIR = Path("data") / "addons"

# A .xpi is a zip, and an addon Playwright can load is an extracted directory
# with a manifest in it. Capped because this writes to disk from the network.
MAX_ADDON_BYTES = 64 * 1024 * 1024

_failed = False


def _extract(blob: bytes, destino: Path) -> None:
    """Unpack the .xpi, refusing any member that would escape the directory."""
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        total = 0
        for member in archive.infolist():
            total += member.file_size
            if total > MAX_ADDON_BYTES:
                raise ValueError("the extension unpacks to more than the cap allows")
            # A member named ../../x would otherwise be written outside destino.
            target = (destino / member.filename).resolve()
            if not str(target).startswith(str(destino.resolve())):
                raise ValueError(f"the archive holds a path outside itself: {member.filename}")
        archive.extractall(destino)


def ensure_dark_reader() -> str | None:
    """Path to the extracted extension, or None if it cannot be had.

    None is an ordinary answer, not an error: no network on a first launch, a
    download that dies, a disk that will not take it. The caller falls back to
    the colour-scheme preference alone, which is worse than the full thing and
    much better than refusing to start the browser.

    Once a download has failed in this process it is not retried, so a machine
    that is offline pays the timeout once rather than on every launch.
    """
    global _failed
    if _failed:
        return None

    path = ADDONS_DIR / ADDON_NAME
    manifest = path / "manifest.json"

    # A bare directory is not enough: a failed download leaves one behind, and
    # Playwright rejects an addon directory without its manifest.
    if manifest.is_file():
        return str(path.resolve())

    try:
        logger.info("Downloading Dark Reader (first launch with dark mode on)")
        path.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(DARK_READER_XPI, timeout=60) as response:
            blob = response.read(MAX_ADDON_BYTES + 1)
        if len(blob) > MAX_ADDON_BYTES:
            raise ValueError("the extension is larger than the cap allows")
        _extract(blob, path)
    except Exception as exc:  # noqa: BLE001 - never block a launch over this
        # Drop the partial directory so the next launch re-downloads rather
        # than finding one that looks installed and is not.
        shutil.rmtree(path, ignore_errors=True)
        _failed = True
        logger.warning(f"Could not install Dark Reader, dark mode will be preference-only: {exc}")
        return None

    if not manifest.is_file():
        _failed = True
        shutil.rmtree(path, ignore_errors=True)
        logger.warning("Dark Reader unpacked without a manifest; ignoring it")
        return None

    resolved = str(path.resolve())
    logger.info(f"Dark Reader ready at {resolved}")
    return resolved
