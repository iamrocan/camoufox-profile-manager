"""The port a sticky launch drew is stored in a column the launch owns.

It is not part of ``proxy_config``: the form rebuilds that from the fields it
knows and the API replaces it whole, so a counter kept inside it would reset
every time the proxy is edited.
"""

from datetime import datetime

from camoufox_pm.core.database import StorageManager
from camoufox_pm.core.models import BrowserSettings, Profile, ProxyConfig


async def _profile(storage: StorageManager, proxy: ProxyConfig | None = None) -> Profile:
    profile = Profile(
        id="pf-sticky", name="sticky", browser_settings=BrowserSettings(), proxy=proxy
    )
    await storage.save_profile(profile)
    return profile


def _sticky() -> ProxyConfig:
    return ProxyConfig(type="http", host="h", port=10000, sticky=True)


async def test_the_drawn_port_round_trips_through_the_database(storage):
    profile = await _profile(storage, _sticky())

    await storage.set_launch_pin(profile.id, None, datetime.now(), sticky_port=13001)

    assert (await storage.get_profile(profile.id)).sticky_port == 13001


async def test_editing_the_proxy_does_not_reset_the_drawn_port(storage):
    # The anti-goal the design was built around: the form rebuilds proxy_config
    # from the fields it knows, so the counter must not live inside it.
    profile = await _profile(storage, _sticky())
    stale = await storage.get_profile(profile.id)  # the edit form opens here
    await storage.set_launch_pin(profile.id, None, datetime.now(), sticky_port=13001)

    stale.proxy = ProxyConfig(type="http", host="h", port=10000, sticky=True, username="nuevo")
    await storage.save_profile(stale)

    assert (await storage.get_profile(profile.id)).sticky_port == 13001


async def test_the_version_guarded_update_does_not_reset_the_drawn_port(storage):
    # update_profile is the other write path, and it too names only the columns
    # a save owns. The copy is read before the launch draws its port, as an edit
    # form is: row_version is unchanged by the draw, so the guarded write lands.
    profile = await _profile(storage, _sticky())
    stale = await storage.get_profile(profile.id)  # the edit form opens here
    await storage.set_launch_pin(profile.id, None, datetime.now(), sticky_port=13001)

    stale.proxy = ProxyConfig(type="http", host="h", port=10000, sticky=True, username="nuevo")
    await storage.update_profile(stale, stale.row_version)

    assert (await storage.get_profile(profile.id)).sticky_port == 13001


async def test_writing_the_drawn_port_does_not_bump_the_row_version(storage):
    profile = await _profile(storage)
    before = (await storage.get_profile(profile.id)).row_version

    await storage.set_launch_pin(profile.id, None, datetime.now(), sticky_port=10000)

    assert (await storage.get_profile(profile.id)).row_version == before


async def test_a_launch_that_drew_nothing_writes_null(storage):
    profile = await _profile(storage, _sticky())
    await storage.set_launch_pin(profile.id, None, datetime.now(), sticky_port=13001)

    await storage.set_launch_pin(profile.id, None, datetime.now())

    assert (await storage.get_profile(profile.id)).sticky_port is None
