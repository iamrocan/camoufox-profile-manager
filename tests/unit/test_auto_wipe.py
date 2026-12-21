"""The auto-wipe on close, and the pending mark that survives a dead manager.

Covers the thing the design was built around: the wipe must happen on *every*
route a browser can leave by, and a wipe that could not finish must still be
owed afterwards rather than lost.
"""

import asyncio
import tempfile
from pathlib import Path

import pytest

from camoufox_pm.core.database import StorageManager
from camoufox_pm.core.models import BrowserSettings, Profile


@pytest.fixture
async def storage():
    with tempfile.TemporaryDirectory() as tmp:
        s = StorageManager(str(Path(tmp) / "t.db"))
        await s.initialize()
        yield s
        await s.close()


async def _profile(storage, **kwargs) -> Profile:
    profile = Profile(name="p", browser_settings=BrowserSettings(os="windows"), **kwargs)
    await storage.save_profile(profile)
    return profile


async def test_the_flag_round_trips(storage):
    profile = await _profile(storage, clear_data_on_close=True)
    assert (await storage.get_profile(profile.id)).clear_data_on_close is True


async def test_a_profile_from_before_the_column_keeps_its_data(storage):
    """The default has to be off: an existing profile never asked to be wiped."""
    profile = await _profile(storage)
    assert (await storage.get_profile(profile.id)).clear_data_on_close is False
    assert (await storage.get_profile(profile.id)).wipe_pending is False


async def test_an_edit_cannot_clear_a_wipe_that_is_still_owed(storage):
    """The reason wipe_pending is not in _profile_columns.

    The form rebuilds a profile from the fields it knows, so a save built on a
    copy read before the close would put wipe_pending back to False and hand
    the next session the previous one's cookies.
    """
    profile = await _profile(storage, clear_data_on_close=True)
    stale = await storage.get_profile(profile.id)

    await storage.set_wipe_pending(profile.id, True)

    stale.notes = "edited while a wipe was owed"
    await storage.save_profile(stale)

    assert (await storage.get_profile(profile.id)).wipe_pending is True


async def test_marking_a_wipe_does_not_bump_the_row_version(storage):
    """Finishing a close is not an edit, so it must not make an editor go stale."""
    profile = await _profile(storage, clear_data_on_close=True)
    before = (await storage.get_profile(profile.id)).row_version

    await storage.set_wipe_pending(profile.id, True)

    assert (await storage.get_profile(profile.id)).row_version == before


class _Manager:
    """The smallest thing that exercises _wipe_if_asked's own logic.

    The real ProfileManager needs a browser, a lease holder and a proxy pool to
    construct; what is under test here is the order of the mark and the retry,
    so clear_profile_data is the only collaborator that has to be real-shaped.
    """

    def __init__(self, storage, profile, failures=0):
        from camoufox_pm.core.profile_manager import ProfileManager

        self.storage = storage
        self._profile = profile
        self._failures = failures
        self.attempts = 0
        self.marks: list[bool] = []
        self._wipe_if_asked = ProfileManager._wipe_if_asked.__get__(self)

    async def get_profile(self, profile_id):
        return await self.storage.get_profile(profile_id)

    async def clear_profile_data(self, profile_id):
        self.attempts += 1
        if self.attempts <= self._failures:
            raise OSError("[WinError 32] the file is in use by another process")
        return {"status": "cleared"}


@pytest.fixture
def record_marks(storage, monkeypatch):
    marks: list[bool] = []
    original = storage.set_wipe_pending

    async def spy(profile_id, pending):
        marks.append(pending)
        await original(profile_id, pending)

    monkeypatch.setattr(storage, "set_wipe_pending", spy)
    return marks


async def test_a_profile_that_did_not_ask_is_left_alone(storage, record_marks):
    profile = await _profile(storage)
    manager = _Manager(storage, profile)

    assert await manager._wipe_if_asked(profile.id) is True
    assert manager.attempts == 0, "nothing should have been wiped"
    assert record_marks == [], "and nothing should have been marked"


async def test_the_mark_goes_up_before_the_wipe_and_down_after(storage, record_marks):
    """The order is the whole mechanism.

    Marking first is what lets a manager killed mid-wipe leave the mark
    standing without anything having to write it on the way out -- which
    --desktop makes real, since closing the window can kill the process before
    its shutdown runs.
    """
    profile = await _profile(storage, clear_data_on_close=True)
    manager = _Manager(storage, profile)

    assert await manager._wipe_if_asked(profile.id) is True
    assert record_marks == [True, False]
    assert (await storage.get_profile(profile.id)).wipe_pending is False


async def test_a_locked_file_is_retried_and_then_succeeds(storage):
    """The normal Windows case: a file still held for a moment after Firefox exits."""
    profile = await _profile(storage, clear_data_on_close=True)
    manager = _Manager(storage, profile, failures=2)

    assert await manager._wipe_if_asked(profile.id, attempts=4, delay=0) is True
    assert manager.attempts == 3


async def test_a_wipe_that_never_succeeds_stays_owed(storage):
    """Reported as failed, and the mark left up so the next launch finishes it."""
    profile = await _profile(storage, clear_data_on_close=True)
    manager = _Manager(storage, profile, failures=99)

    assert await manager._wipe_if_asked(profile.id, attempts=3, delay=0) is False
    assert manager.attempts == 3
    assert (await storage.get_profile(profile.id)).wipe_pending is True


async def test_a_pending_wipe_is_finished_even_without_the_flag(storage):
    """Turning the checkbox off does not cancel a wipe already owed.

    The data from the session that asked for it is still on disk, so the
    promise was made and has to be kept.
    """
    profile = await _profile(storage, clear_data_on_close=False)
    await storage.set_wipe_pending(profile.id, True)
    manager = _Manager(storage, profile)

    assert await manager._wipe_if_asked(profile.id) is True
    assert manager.attempts == 1
    assert (await storage.get_profile(profile.id)).wipe_pending is False


async def test_the_retry_waits_between_attempts(storage):
    """Without a wait the retries all land inside the same locked moment."""
    profile = await _profile(storage, clear_data_on_close=True)
    manager = _Manager(storage, profile, failures=99)

    slept: list[float] = []
    real_sleep = asyncio.sleep

    async def spy(seconds):
        slept.append(seconds)
        await real_sleep(0)

    import camoufox_pm.core.profile_manager as pm_module

    original = pm_module.asyncio.sleep
    pm_module.asyncio.sleep = spy
    try:
        await manager._wipe_if_asked(profile.id, attempts=3, delay=0.5)
    finally:
        pm_module.asyncio.sleep = original

    assert slept == [0.5, 0.5], "a wait after every attempt but the last"


async def test_a_clone_does_not_inherit_a_pending_wipe(storage):
    """The mark belongs to the source's directory; the copy gets a fresh one.

    The setting itself is inherited, which is right: a copy of a profile that
    wipes itself should wipe itself too.
    """
    source = await _profile(storage, clear_data_on_close=True)
    await storage.set_wipe_pending(source.id, True)

    data = (await storage.get_profile(source.id)).model_dump()
    data.pop("id")
    data["name"] = "copy"
    data["sticky_port"] = None
    data["wipe_pending"] = False
    copy = Profile(**data)
    await storage.save_profile(copy)

    stored = await storage.get_profile(copy.id)
    assert stored.wipe_pending is False
    assert stored.clear_data_on_close is True, "the setting travels, the mark does not"
