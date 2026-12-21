"""relaunch_profile: what it checks, and that it checks before it closes.

The whole point of the pre-flight is that closing in order to then discover
the browser cannot open loses the user's window for nothing.
"""

import tempfile
from pathlib import Path

import pytest

from camoufox_pm.core.database import StorageManager
from camoufox_pm.core.leases import ProfileLocked
from camoufox_pm.core.models import BrowserSettings, Profile
from camoufox_pm.core.profile_manager import ProfileManager


@pytest.fixture
async def storage():
    with tempfile.TemporaryDirectory() as tmp:
        s = StorageManager(str(Path(tmp) / "t.db"))
        await s.initialize()
        yield s
        await s.close()


class _Manager:
    """ProfileManager's relaunch_profile over a storage and two spies."""

    def __init__(self, storage):
        self.storage = storage
        self.lease_holder = "test-holder"
        self.closed: list[str] = []
        self.launched: list[str] = []
        self.relaunch_profile = ProfileManager.relaunch_profile.__get__(self)

    async def get_profile(self, profile_id):
        return await self.storage.get_profile(profile_id)

    async def close_browser(self, profile_id):
        self.closed.append(profile_id)
        return {"status": "closed"}

    async def launch_browser(self, profile_id):
        self.launched.append(profile_id)
        return {"status": "launched"}


async def _profile(storage) -> Profile:
    profile = Profile(name="p", browser_settings=BrowserSettings(os="windows"))
    await storage.save_profile(profile)
    return profile


async def test_an_unknown_profile_closes_nothing(storage):
    manager = _Manager(storage)

    with pytest.raises(ValueError):
        await manager.relaunch_profile("nope")

    assert manager.closed == []
    assert manager.launched == []


async def test_it_closes_then_launches(storage):
    profile = await _profile(storage)
    manager = _Manager(storage)

    result = await manager.relaunch_profile(profile.id)

    assert manager.closed == [profile.id]
    assert manager.launched == [profile.id]
    assert result == {"status": "launched"}


async def test_a_lease_held_elsewhere_closes_nothing(storage):
    """Another instance is running it, so this one must not kill its browser."""
    profile = await _profile(storage)
    await storage.acquire_lease(profile.id, "some-other-machine", 300)
    manager = _Manager(storage)

    with pytest.raises(ProfileLocked):
        await manager.relaunch_profile(profile.id)

    assert manager.closed == [], "the other instance's browser must survive"
    assert manager.launched == []


async def test_our_own_lease_does_not_block_us(storage):
    """A running profile is the normal case: the button lives inside its browser."""
    profile = await _profile(storage)
    await storage.acquire_lease(profile.id, "test-holder", 300)
    manager = _Manager(storage)

    await manager.relaunch_profile(profile.id)

    assert manager.closed == [profile.id]
    assert manager.launched == [profile.id]


async def test_no_installed_browser_closes_nothing(storage, monkeypatch):
    """Closing to then fail to open is the one outcome worth a pre-check."""
    profile = await _profile(storage)
    manager = _Manager(storage)

    import camoucat.multiversion

    monkeypatch.setattr(camoucat.multiversion, "get_active_path", lambda: None)

    with pytest.raises(ValueError, match="Nothing was closed"):
        await manager.relaunch_profile(profile.id)

    assert manager.closed == []
    assert manager.launched == []


async def test_an_unanswerable_build_check_still_relaunches(storage, monkeypatch):
    """Not being able to ask is not a refusal: let the launch report its own error."""
    profile = await _profile(storage)
    manager = _Manager(storage)

    def explode():
        raise RuntimeError("camoucat moved its modules again")

    import camoucat.multiversion

    monkeypatch.setattr(camoucat.multiversion, "get_active_path", explode)

    await manager.relaunch_profile(profile.id)

    assert manager.closed == [profile.id]
    assert manager.launched == [profile.id]


def test_the_extension_deploys_with_the_profiles_id(tmp_path):
    """The config carries the id and nothing else.

    No profile state goes in: the button asks the manager to relaunch and the
    manager reads the profile itself, so a stale copy of a setting cannot
    reach the browser.
    """
    import json

    from camoufox_pm.core.profile_manager import _prepare_relaunch_extension

    profile = Profile(name="p", browser_settings=BrowserSettings(os="windows"))
    profile.storage_path = str(tmp_path / "profile")

    deployed = _prepare_relaunch_extension(profile)

    assert deployed is not None
    root = Path(deployed)
    assert (root / "manifest.json").is_file()
    assert (root / "background.js").is_file()
    assert (root / "icon.png").is_file()

    cfg = json.loads((root / "config.json").read_text(encoding="utf-8"))
    assert cfg["profile_id"] == profile.id
    assert set(cfg) == {"profile_id", "manager_url"}


def test_the_extension_path_is_absolute(tmp_path):
    """Camoufox passes it through an env var to a process with another CWD."""
    from camoufox_pm.core.profile_manager import _prepare_relaunch_extension

    profile = Profile(name="p", browser_settings=BrowserSettings(os="windows"))
    profile.storage_path = str(tmp_path / "profile")

    assert Path(_prepare_relaunch_extension(profile)).is_absolute()


def test_its_button_is_pinned_to_the_toolbar():
    """Behind the puzzle piece it reads as a feature that did not load."""
    import json

    from camoufox_pm.core.toolbar import with_pinned_addons

    relaunch = str(Path("src/camoufox_pm/_bundled_ext/relaunch").resolve())
    options: dict = {"addons": [relaunch]}
    with_pinned_addons(options)

    state = json.loads(next(iter(options["firefox_user_prefs"].values())))
    assert "relaunch_camoufox-pm-browser-action" in state["placements"]["nav-bar"], (
        "the widget id is the addon id lowercased with non-[a-z0-9_-] replaced; hyphens survive"
    )
