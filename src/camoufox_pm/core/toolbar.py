"""Keep the side-loaded extension buttons on the toolbar.

Since Firefox 109 an extension's button goes into the unified-extensions panel
-- the puzzle piece -- instead of the toolbar, and a side-loaded one stays
there. The addons camoucat bundles in the build are placed on the toolbar for
us; the ones this project attaches at launch are not.

That matters most for the proxy-toggle extension, whose entire purpose is a
button to press: hidden behind the puzzle piece it is two clicks deep and reads
as a feature that did not load. Dark Reader lands in the same place.

The fix is `browser.uiCustomization.state`, which names which widget sits in
which area. Only the two areas that matter are declared; Firefox fills the rest
of the toolbar from its defaults, so this does not go stale when a release adds
or removes a button -- measured: a state naming six widgets came back with
`sidebar-button`, both springs, `fxa-toolbar-menu-button` and
`reset-pbm-toolbar-button` restored.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from loguru import logger

PREF = "browser.uiCustomization.state"

# The toolbar entries that have to be named for the widgets to sit among them.
# Deliberately short: everything left out is restored by Firefox.
_NAV_BAR_BASE = [
    "back-button",
    "forward-button",
    "stop-reload-button",
    "urlbar-container",
    "downloads-button",
    "unified-extensions-button",
]


def widget_id(addon_dir: str | Path) -> str | None:
    """The widget id Firefox will give that extension's button, or None.

    None when the manifest cannot be read, when it declares no id -- Firefox
    then generates one per launch and there is nothing stable to pin -- or when
    the extension has no button at all.

    The rule is Firefox's own, checked against it rather than assumed: lowercase
    the id, then replace every character outside [a-z0-9_-]. Hyphens survive,
    which a tidier-looking rule gets wrong: `proxy-toggle@camoufox-pm` becomes
    `proxy-toggle_camoufox-pm`, not `proxy_toggle_camoufox_pm`.
    """
    manifest_path = Path(addon_dir) / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.debug(f"No manifest to read at {manifest_path}: {exc}")
        return None

    settings = manifest.get("browser_specific_settings") or manifest.get("applications") or {}
    addon_id = (settings.get("gecko") or {}).get("id")
    if not addon_id:
        return None
    if "browser_action" not in manifest and "action" not in manifest:
        return None

    return re.sub(r"[^a-z0-9_-]", "_", str(addon_id).lower()) + "-browser-action"


def pin_addons_pref(addon_dirs: Iterable[str | Path]) -> dict[str, Any]:
    """`{PREF: state}` placing those extensions' buttons on the toolbar.

    Empty when none of them has a button to pin, so the caller can merge it
    unconditionally and change nothing.
    """
    widgets = [w for w in (widget_id(d) for d in addon_dirs) if w]
    if not widgets:
        return {}

    state = {
        "placements": {
            "nav-bar": [*_NAV_BAR_BASE, *widgets],
            # Emptied on purpose: anything left here stays behind the puzzle
            # piece, which is the thing being fixed.
            "unified-extensions-area": [],
        }
    }
    return {PREF: json.dumps(state)}


def with_pinned_addons(options: dict[str, Any]) -> dict[str, Any]:
    """Add the pin to `options`, merging into any prefs already set.

    Called once the addons are final, since it has to see all of them. Leaves
    an existing uiCustomization state alone: a caller that set one meant it.
    """
    addons = options.get("addons") or []
    if not addons:
        return options

    prefs = options.get("firefox_user_prefs") or {}
    if PREF in prefs:
        return options

    pin = pin_addons_pref(addons)
    if not pin:
        return options

    options["firefox_user_prefs"] = {**prefs, **pin}
    return options
