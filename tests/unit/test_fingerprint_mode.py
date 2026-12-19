"""Choosing between one machine for ever and a new one each launch.

The mode is the whole feature, so the cases that matter are the ones where it
silently does nothing: a value that does not survive the database, a draw that
returns the same hardware every time, and a stored pin quietly destroyed by
switching modes.
"""

import pytest

from camoufox_pm.core import fingerprint_store
from camoufox_pm.core.models import BrowserSettings, FingerprintMode, Profile
from camoufox_pm.core.profile_manager import _draw_random_machine


def make(mode, os_name="windows"):
    return Profile(
        name="p",
        storage_path="x",
        fingerprint_mode=mode,
        browser_settings=BrowserSettings(os=os_name),
    )


def test_pinned_is_the_default():
    """Every profile that existed before this feature keeps its machine."""
    assert Profile(name="p", storage_path="x").fingerprint_mode == FingerprintMode.PINNED


@pytest.mark.parametrize("mode", ["pinned", "random_os", "random_all"])
def test_mode_is_stored_as_its_value(mode):
    """A plain string, not 'FingerprintMode.RANDOM_ALL'.

    use_enum_values only applies at validation, so an enum assigned straight
    onto the model serialises as its member name. That round-trips back to an
    unknown value and falls back to pinned -- the setting appears to save and
    silently does not.
    """
    profile = make(mode)
    assert profile.fingerprint_mode == mode
    assert "FingerprintMode" not in str(profile.fingerprint_mode)


@pytest.mark.browser
def test_random_os_draws_different_machines_of_that_os():
    """Different hardware each time, same OS.

    Marked browser: resolving a device needs the browser installed.
    """
    profile = make(FingerprintMode.RANDOM_OS, "windows")
    drawn = [
        _draw_random_machine(profile, profile.to_camoufox_launch_options())
        for _ in range(6)
    ]
    assert all(d for d in drawn), "every draw should resolve"
    assert {fingerprint_store.pinned_os(d) for d in drawn} == {"windows"}
    shapes = {(d.get("screen.width"), d.get("webGl:renderer")) for d in drawn}
    # The point of the mode. One shape across six draws means it is not
    # randomising, which is how a generated fingerprint behaves.
    assert len(shapes) > 1


@pytest.mark.browser
def test_random_all_lets_the_os_vary():
    profile = make(FingerprintMode.RANDOM_ALL, "windows")
    seen = {
        fingerprint_store.pinned_os(
            _draw_random_machine(profile, profile.to_camoufox_launch_options())
        )
        for _ in range(25)
    }
    # 284 devices across three systems: 25 draws landing on one OS would mean
    # the profile's own OS is still constraining the draw.
    assert len(seen - {None}) > 1


@pytest.mark.browser
def test_drawing_does_not_touch_the_stored_pin():
    """Switching to random and back must return the profile to its machine."""
    profile = make(FingerprintMode.RANDOM_OS)
    profile.fingerprint = {"navigator.platform": "Win32", "marker": "la-de-siempre"}
    _draw_random_machine(profile, profile.to_camoufox_launch_options())
    assert profile.fingerprint["marker"] == "la-de-siempre"


def test_a_failed_draw_does_not_stop_a_launch(monkeypatch):
    """No device available is not a reason to refuse to open the browser."""
    monkeypatch.setattr(fingerprint_store, "random_preset", lambda os_name=None: None)
    profile = make(FingerprintMode.RANDOM_ALL)
    assert _draw_random_machine(profile, profile.to_camoufox_launch_options()) == {}


def test_preset_os_reads_the_platform():
    assert fingerprint_store.preset_os({"navigator": {"platform": "MacIntel"}}) == "macos"
    assert fingerprint_store.preset_os({"navigator": {"platform": "Win32"}}) == "windows"
    assert fingerprint_store.preset_os({"navigator": {}}) is None
    assert fingerprint_store.preset_os(None) is None
