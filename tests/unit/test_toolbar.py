"""Pinning the side-loaded extension buttons to the toolbar.

The widget ids below are not invented: each one is what Firefox actually wrote
into browser.uiCustomization.state when the extension was loaded, read back out
of the profile. The rule is easy to get subtly wrong -- a tidier regex eats the
hyphens -- and wrong means the pin names a widget that does not exist and
silently does nothing.
"""

import json

import pytest

from camoufox_pm.core import toolbar


def build_addon(root, addon_id, *, action="browser_action", manifest=True):
    directory = root / (addon_id.replace("@", "_at_") if addon_id else "sin-id")
    directory.mkdir(parents=True)
    if not manifest:
        return directory
    data = {"manifest_version": 2, "name": "x", "version": "1.0"}
    if addon_id:
        data["browser_specific_settings"] = {"gecko": {"id": addon_id}}
    if action:
        data[action] = {}
    (directory / "manifest.json").write_text(json.dumps(data), encoding="utf-8")
    return directory


@pytest.mark.parametrize(
    ("addon_id", "expected"),
    [
        # Measured against Firefox 159 for each of these.
        ("proxy-toggle@camoufox-pm", "proxy-toggle_camoufox-pm-browser-action"),
        ("addon@darkreader.org", "addon_darkreader_org-browser-action"),
        ("support@capsolver.com", "support_capsolver_com-browser-action"),
        ("Test-ID@Example.COM", "test-id_example_com-browser-action"),
    ],
)
def test_widget_id_matches_what_firefox_writes(tmp_path, addon_id, expected):
    assert toolbar.widget_id(build_addon(tmp_path, addon_id)) == expected


def test_hyphens_survive(tmp_path):
    """The case that catches a regex written from memory.

    `[^a-zA-Z0-9_]` looks right and turns proxy-toggle into proxy_toggle, so
    the pin names a widget that does not exist and quietly does nothing.
    """
    got = toolbar.widget_id(build_addon(tmp_path, "proxy-toggle@camoufox-pm"))
    assert "proxy-toggle_" in got
    assert "proxy_toggle_" not in got


@pytest.mark.parametrize(
    "kwargs",
    [
        {"addon_id": None},  # no id: Firefox makes one up per launch
        {"addon_id": "x@y", "action": None},  # no button to pin
        {"addon_id": "x@y", "manifest": False},  # unreadable
    ],
)
def test_nothing_to_pin_is_not_an_error(tmp_path, kwargs):
    assert toolbar.widget_id(build_addon(tmp_path, **kwargs)) is None


def test_pref_places_every_button_on_the_toolbar(tmp_path):
    dirs = [
        build_addon(tmp_path, "proxy-toggle@camoufox-pm"),
        build_addon(tmp_path, "addon@darkreader.org"),
    ]
    state = json.loads(toolbar.pin_addons_pref(dirs)[toolbar.PREF])["placements"]

    assert state["unified-extensions-area"] == []
    assert "proxy-toggle_camoufox-pm-browser-action" in state["nav-bar"]
    assert "addon_darkreader_org-browser-action" in state["nav-bar"]
    # The urlbar has to be named too, or the toolbar comes back without it.
    assert "urlbar-container" in state["nav-bar"]


def test_pref_is_empty_when_there_is_nothing_to_pin(tmp_path):
    assert toolbar.pin_addons_pref([build_addon(tmp_path, None)]) == {}


def test_merges_into_existing_prefs(tmp_path):
    options = {
        "addons": [str(build_addon(tmp_path, "proxy-toggle@camoufox-pm"))],
        "firefox_user_prefs": {"network.proxy.type": 0},
    }
    toolbar.with_pinned_addons(options)

    # The proxy prefs are load-bearing: losing them is how a paused proxy
    # starts routing again.
    assert options["firefox_user_prefs"]["network.proxy.type"] == 0
    assert toolbar.PREF in options["firefox_user_prefs"]


def test_leaves_a_state_the_caller_already_set(tmp_path):
    options = {
        "addons": [str(build_addon(tmp_path, "proxy-toggle@camoufox-pm"))],
        "firefox_user_prefs": {toolbar.PREF: "lo-que-puso-el-llamador"},
    }
    toolbar.with_pinned_addons(options)
    assert options["firefox_user_prefs"][toolbar.PREF] == "lo-que-puso-el-llamador"


def test_does_nothing_without_addons():
    options = {"os": "windows"}
    toolbar.with_pinned_addons(options)
    assert "firefox_user_prefs" not in options
