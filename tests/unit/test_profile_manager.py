"""Cloning, deleting and launching: the operations that move data around.

CRUD over the API is covered in tests/integration; these are the parts of the
manager that touch the filesystem or a profile's identity.
"""

import shutil
from datetime import datetime
from pathlib import Path

import pytest

from camoufox_pm.core import fingerprint_store
from camoufox_pm.core import profile_manager as pm_module

PINNED = {
    "navigator.userAgent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:140.0) Gecko/20100101 Firefox/140.0",
    "navigator.platform": "Win32",
    "navigator.hardwareConcurrency": 12,
    "screen.width": 2560,
    "screen.height": 1440,
    "webGl:renderer": "NVIDIA GeForce RTX 3070",
}


async def pin(profile_manager, profile):
    """Give a profile a pinned machine, as its first launch would."""
    profile.fingerprint = dict(PINNED)
    await profile_manager.storage.update_profile(profile)
    return profile


# -- Cloning --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_clone_carries_the_browser_data_into_a_directory_of_its_own(
    profile_manager, tmp_path
):
    """Cloning exists to reuse a warmed-up profile, which is that directory."""
    source = await profile_manager.create_profile(name="warm")
    source_dir = Path(source.get_storage_path(str(profile_manager.profiles_dir)))
    (source_dir / "cookies.sqlite").write_bytes(b"logged in")

    clone = await profile_manager.clone_profile(source.id, "warm copy")

    assert clone is not None and clone.id != source.id
    clone_dir = Path(clone.get_storage_path(str(profile_manager.profiles_dir)))
    assert clone_dir != source_dir
    assert (clone_dir / "cookies.sqlite").read_bytes() == b"logged in"
    assert (source_dir / "cookies.sqlite").exists()


@pytest.mark.asyncio
async def test_a_clone_is_a_different_machine(profile_manager):
    """Regression: the pinned fingerprint was copied along with everything else.

    The clone then reported the same GPU, screen, core count and noise seeds as
    its source — two profiles that are provably one machine, which is the single
    thing this product exists to prevent.
    """
    source = await pin(profile_manager, await profile_manager.create_profile(name="source"))

    clone = await profile_manager.clone_profile(source.id, "copy")

    assert clone is not None
    assert clone.fingerprint is None
    assert (await profile_manager.get_profile(source.id)).fingerprint == PINNED


@pytest.mark.asyncio
async def test_a_clone_can_be_asked_to_keep_the_machine(profile_manager):
    """Deliberately the same computer — moving a profile between installs, say."""
    source = await pin(profile_manager, await profile_manager.create_profile(name="source"))

    clone = await profile_manager.clone_profile(source.id, "copy", regenerate_fingerprint=False)

    assert clone is not None
    assert clone.fingerprint == PINNED
    assert clone.browser_settings == source.browser_settings


@pytest.mark.asyncio
async def test_cloning_an_unknown_profile_returns_nothing(profile_manager):
    assert await profile_manager.clone_profile("nope", "copy") is None


# -- Deleting -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deleting_a_profile_removes_its_directory(profile_manager):
    profile = await profile_manager.create_profile(name="gone")
    directory = Path(profile.get_storage_path(str(profile_manager.profiles_dir)))
    (directory / "cookies.sqlite").write_bytes(b"session")

    assert await profile_manager.delete_profile(profile.id) is True
    assert not directory.exists()
    assert await profile_manager.get_profile(profile.id) is None


@pytest.mark.asyncio
async def test_the_data_can_be_kept_when_the_profile_is_deleted(profile_manager):
    """The record goes, the directory stays — for a manual backup before a purge."""
    profile = await profile_manager.create_profile(name="gone")
    directory = Path(profile.get_storage_path(str(profile_manager.profiles_dir)))
    (directory / "cookies.sqlite").write_bytes(b"session")

    await profile_manager.delete_profile(profile.id, remove_data=False)

    assert (directory / "cookies.sqlite").read_bytes() == b"session"


@pytest.mark.asyncio
async def test_a_profile_whose_directory_is_already_gone_still_deletes(profile_manager):
    """Otherwise a half-removed profile could never be cleared from the list."""
    profile = await profile_manager.create_profile(name="gone")
    shutil.rmtree(profile.get_storage_path(str(profile_manager.profiles_dir)))

    assert await profile_manager.delete_profile(profile.id) is True


@pytest.mark.asyncio
async def test_deleting_an_unknown_profile_reports_it_rather_than_raising(profile_manager):
    assert await profile_manager.delete_profile("nope") is False


# -- Groups ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deleting_a_group_ungroups_its_profiles_and_keeps_them(profile_manager):
    """A group is a label. Deleting one must never take the profiles with it."""
    group = await profile_manager.create_group("Social")
    first = await profile_manager.create_profile(name="a", group=group["id"])
    second = await profile_manager.create_profile(name="b", group=group["id"])

    assert await profile_manager.delete_group(group["id"]) is True

    remaining = await profile_manager.list_profiles()
    assert {p.id for p in remaining} == {first.id, second.id}
    assert [p.group for p in remaining] == [None, None]


@pytest.mark.asyncio
async def test_deleting_an_unknown_group_reports_it(profile_manager):
    assert await profile_manager.delete_group("nope") is False


@pytest.mark.asyncio
async def test_a_group_reports_how_many_profiles_it_holds(profile_manager):
    group = await profile_manager.create_group("Social", description="socials")
    await profile_manager.create_profile(name="a", group=group["id"])
    await profile_manager.create_profile(name="b")

    assert (await profile_manager.get_group(group["id"]))["profile_count"] == 1
    assert [g["profile_count"] for g in await profile_manager.list_groups()] == [1]


@pytest.mark.asyncio
async def test_bulk_update_counts_only_the_profiles_that_exist(profile_manager):
    first = await profile_manager.create_profile(name="a")
    second = await profile_manager.create_profile(name="b")

    updated = await profile_manager.bulk_update_profiles(
        [first.id, "missing", second.id], {"status": "inactive"}
    )

    assert updated == 2
    assert [p.status for p in await profile_manager.list_profiles()] == ["inactive", "inactive"]


# -- Launching ------------------------------------------------------------------


@pytest.fixture
def launches(profile_manager, monkeypatch):
    """Capture the launch options without starting a browser.

    Fingerprint resolution is stubbed out too: it reads the installed browser,
    which CI does not have and which would make these depend on the machine.
    """
    recorded: list[dict] = []

    class FakeSession:
        process_id = 4242

    async def fake_launch(profile_id, options, on_exit=None):
        recorded.append(options)
        profile_manager.browser_sessions.active_sessions[profile_id] = FakeSession()
        return FakeSession()

    monkeypatch.setattr(profile_manager.browser_sessions, "launch", fake_launch)
    monkeypatch.setattr(pm_module.fingerprint_store, "resolve", lambda *_args, **_kw: {})
    return recorded


@pytest.mark.asyncio
async def test_launching_an_unknown_profile_says_so(profile_manager, launches):
    with pytest.raises(ValueError, match="not found"):
        await profile_manager.launch_browser("nope")


@pytest.mark.asyncio
async def test_a_window_size_is_passed_as_the_pair_camoufox_expects(profile_manager, launches):
    profile = await profile_manager.create_profile(name="p")

    await profile_manager.launch_browser(profile.id, window_size="1600x900")

    assert launches[0]["window"] == (1600, 900)


@pytest.mark.asyncio
async def test_an_unreadable_window_size_is_ignored_rather_than_failing_the_launch(
    profile_manager, launches
):
    """Losing the requested size is a nuisance; refusing to open the browser is not."""
    profile = await profile_manager.create_profile(name="p", browser_settings={"os": "windows"})

    result = await profile_manager.launch_browser(profile.id, window_size="huge")

    assert result["status"] == "launched"
    assert launches[0]["window"] == (
        profile.browser_settings.window_width,
        profile.browser_settings.window_height,
    )


@pytest.mark.asyncio
async def test_a_second_launch_does_not_open_a_second_browser(profile_manager, launches):
    profile = await profile_manager.create_profile(name="p")

    await profile_manager.launch_browser(profile.id)
    again = await profile_manager.launch_browser(profile.id)

    assert again["status"] == "already_running"
    assert len(launches) == 1


@pytest.mark.asyncio
async def test_a_pinned_machine_is_replayed_on_every_launch(profile_manager, launches):
    profile = await pin(profile_manager, await profile_manager.create_profile(name="p"))

    await profile_manager.launch_browser(profile.id)

    assert launches[0]["config"]["webGl:renderer"] == PINNED["webGl:renderer"]
    assert launches[0]["config"]["screen.width"] == 2560


@pytest.mark.asyncio
async def test_the_profiles_own_settings_still_beat_the_pin(profile_manager, launches, monkeypatch):
    """A pin is the hardware; timezone and geolocation follow the proxy, and the
    profile's explicit values have to survive the merge."""
    profile = await profile_manager.create_profile(
        name="p", browser_settings={"timezone": "Asia/Tokyo", "hardware_concurrency": 4}
    )
    await pin(profile_manager, profile)
    monkeypatch.setattr(
        pm_module.fingerprint_store,
        "resolve",
        lambda *_a, **_k: {"navigator.hardwareConcurrency": 12},
    )

    await profile_manager.launch_browser(profile.id)

    assert launches[0]["config"]["timezone"] == "Asia/Tokyo"
    assert launches[0]["config"]["navigator.hardwareConcurrency"] == 4


@pytest.mark.asyncio
async def test_the_first_launch_pins_the_machine_it_resolved(profile_manager, monkeypatch):
    resolved = {"navigator.platform": "Win32", "screen.width": 1920}

    async def fake_launch(profile_id, options, on_exit=None):
        profile_manager.browser_sessions.active_sessions[profile_id] = object()
        return type("S", (), {"process_id": None})()

    monkeypatch.setattr(profile_manager.browser_sessions, "launch", fake_launch)
    monkeypatch.setattr(pm_module.fingerprint_store, "resolve", lambda *_a, **_k: resolved)
    profile = await profile_manager.create_profile(name="p")

    await profile_manager.launch_browser(profile.id)

    stored = await profile_manager.get_profile(profile.id)
    assert stored.fingerprint == resolved
    assert stored.last_used is not None


@pytest.mark.asyncio
async def test_closing_a_browser_that_is_not_running_says_so(profile_manager):
    result = await profile_manager.close_browser("nope")

    assert result["status"] == "not_running"


@pytest.mark.asyncio
async def test_rotating_the_fingerprint_drops_the_pinned_machine(profile_manager):
    profile = await pin(profile_manager, await profile_manager.create_profile(name="p"))

    rotated = await profile_manager.rotate_profile_fingerprint(profile.id)

    assert rotated is not None and rotated.fingerprint is None


@pytest.mark.asyncio
async def test_refreshing_a_browser_version_without_a_pin_says_to_launch_first(profile_manager):
    profile = await profile_manager.create_profile(name="p")

    with pytest.raises(ValueError, match="no pinned machine"):
        await profile_manager.refresh_browser_version(profile.id)


@pytest.mark.asyncio
async def test_refreshing_reads_the_operating_system_from_the_pin(profile_manager, monkeypatch):
    """The OS dropdown can be changed after the machine was pinned; following it
    would put a macOS user agent onto Windows hardware."""
    profile = await profile_manager.create_profile(name="p", browser_settings={"os": "macos"})
    await pin(profile_manager, profile)
    asked: list[str] = []

    def record(options, preset=None):
        asked.append(options["os"])
        return {"navigator.userAgent": "rv:141.0"}

    monkeypatch.setattr(pm_module.fingerprint_store, "resolve", record)

    await profile_manager.refresh_browser_version(profile.id)

    assert asked == ["windows"]
    assert (
        fingerprint_store.browser_major((await profile_manager.get_profile(profile.id)).fingerprint)
        == 141
    )


STICKY = {"type": "http", "host": "gw.dataimpulse.com", "port": 10000, "sticky": True}


@pytest.fixture
def proxy_wiring(profile_manager, monkeypatch):
    """Stand in for the two network-touching steps and record what they were given.

    The real relay binds a socket nothing closes, and the geoip fill makes a
    request through the proxy. What matters here is which proxy reaches them.
    """
    seen: dict[str, list] = {"geoip": [], "relay": []}

    async def fake_fill(proxy, options):
        seen["geoip"].append(proxy)

    async def fake_start(profile_id, upstream, paused=False):
        seen["relay"].append(upstream)
        return 54321

    monkeypatch.setattr(pm_module.proxy_check, "fill_what_geoip_would_have", fake_fill)
    monkeypatch.setattr(profile_manager.local_proxies, "start", fake_start)
    return seen


@pytest.mark.asyncio
async def test_an_incremental_profile_walks_its_range_one_launch_at_a_time(
    profile_manager, launches, proxy_wiring
):
    profile = await profile_manager.create_profile(name="p", proxy_config=STICKY)

    await profile_manager.launch_browser(profile.id)
    assert (await profile_manager.get_profile(profile.id)).sticky_port == 10000

    # The fake session would otherwise report the profile as already running.
    profile_manager.browser_sessions.active_sessions.clear()
    await profile_manager.launch_browser(profile.id)
    assert (await profile_manager.get_profile(profile.id)).sticky_port == 10001


@pytest.mark.asyncio
async def test_a_random_profile_draws_inside_its_range(
    profile_manager, launches, proxy_wiring
):
    profile = await profile_manager.create_profile(
        name="p", proxy_config={**STICKY, "port_mode": "random"}
    )

    await profile_manager.launch_browser(profile.id)

    assert 10000 <= (await profile_manager.get_profile(profile.id)).sticky_port <= 19999


@pytest.mark.asyncio
async def test_a_rotating_profile_never_has_a_port_drawn_for_it(
    profile_manager, launches, proxy_wiring
):
    profile = await profile_manager.create_profile(
        name="p", proxy_config={"type": "http", "host": "h", "port": 823}
    )

    await profile_manager.launch_browser(profile.id)

    assert (await profile_manager.get_profile(profile.id)).sticky_port is None


@pytest.mark.asyncio
async def test_a_sticky_socks_profile_hands_the_drawn_port_to_the_browser(
    profile_manager, launches, proxy_wiring
):
    """A sticky SOCKS profile still gets the drawn port: SOCKS skips the local relay, so this is the other path.

    The start of the range is the first draw, so one launch cannot tell a drawn
    port from the configured one. The second launch can: 13001 is not configured.
    """
    profile = await profile_manager.create_profile(
        name="p", proxy_config={**STICKY, "type": "socks5", "port": 13000}
    )

    await profile_manager.launch_browser(profile.id)
    profile_manager.browser_sessions.active_sessions.clear()
    await profile_manager.launch_browser(profile.id)

    assert launches[0]["proxy"]["server"] == "socks5://gw.dataimpulse.com:13000"
    assert launches[1]["proxy"]["server"] == "socks5://gw.dataimpulse.com:13001"


@pytest.mark.asyncio
async def test_a_paused_sticky_profile_still_advances_its_port(
    profile_manager, launches, proxy_wiring
):
    """Intended: a paused launch burns a port on purpose.

    The relay exists so the proxy can be switched on while the browser runs, so
    a launch that starts paused can become a proxied session minutes later. If
    it skipped the draw, effective_proxy() would still carry the previous
    launch's port and resuming would put this session on the previous session's
    exit IP, which is exactly what sticky ports exist to prevent. One wasted
    port in ten thousand is the price. Do not "fix" this.
    """
    profile = await profile_manager.create_profile(name="p", proxy_config=STICKY)
    await profile_manager.launch_browser(profile.id)  # 10000
    await profile_manager.set_proxy_paused(profile.id, True)

    profile_manager.browser_sessions.active_sessions.clear()
    await profile_manager.launch_browser(profile.id)

    assert (await profile_manager.get_profile(profile.id)).sticky_port == 10001


@pytest.mark.asyncio
async def test_the_geoip_fill_and_the_relay_are_given_the_drawn_port(
    profile_manager, launches, proxy_wiring
):
    """The proxy a launch checks and relays to is the one with the drawn port.

    Both read effective_proxy(); a regression to profile.proxy would hand them
    the configured start of the range instead, silently.
    """
    profile = await profile_manager.create_profile(
        name="p", proxy_config={**STICKY, "port": 13000}
    )

    await profile_manager.launch_browser(profile.id)
    profile_manager.browser_sessions.active_sessions.clear()
    await profile_manager.launch_browser(profile.id)

    assert [p.server for p in proxy_wiring["geoip"]] == [
        "gw.dataimpulse.com:13000",
        "gw.dataimpulse.com:13001",
    ]
    assert [u["port"] for u in proxy_wiring["relay"]] == [13000, 13001]


@pytest.mark.asyncio
async def test_a_profile_resumes_its_walk_after_sticky_is_switched_off_and_on(
    profile_manager, launches, proxy_wiring
):
    profile = await profile_manager.create_profile(name="p", proxy_config=STICKY)
    await profile_manager.launch_browser(profile.id)  # 10000

    await profile_manager.update_profile(
        profile.id, {"proxy_config": {**STICKY, "sticky": False}}
    )
    profile_manager.browser_sessions.active_sessions.clear()
    await profile_manager.launch_browser(profile.id)
    assert (await profile_manager.get_profile(profile.id)).sticky_port == 10000

    await profile_manager.update_profile(profile.id, {"proxy_config": STICKY})
    profile_manager.browser_sessions.active_sessions.clear()
    await profile_manager.launch_browser(profile.id)
    assert (await profile_manager.get_profile(profile.id)).sticky_port == 10001


async def give_a_drawn_port(profile_manager, profile, port=13001):
    await profile_manager.storage.set_launch_pin(
        profile.id, None, datetime.now(), sticky_port=port
    )
    return await profile_manager.get_profile(profile.id)


@pytest.mark.asyncio
async def test_a_clone_does_not_inherit_the_ports_its_source_drew(profile_manager):
    """The proxy-port analogue of the pinned-fingerprint copy above.

    The copy has launched nothing, so it has drawn nothing: reporting the
    source's port would show an exit the clone never used.
    """
    source = await give_a_drawn_port(
        profile_manager, await profile_manager.create_profile(name="source")
    )
    assert source.sticky_port == 13001

    clone = await profile_manager.clone_profile(source.id, "copy")

    assert clone is not None
    assert clone.sticky_port is None
    assert (await profile_manager.get_profile(clone.id)).sticky_port is None


@pytest.mark.asyncio
async def test_an_imported_profile_does_not_inherit_the_port_it_drew_elsewhere(
    profile_manager, tmp_path
):
    source = await give_a_drawn_port(
        profile_manager, await profile_manager.create_profile(name="source")
    )
    archive = await profile_manager.export_profile(source.id, tmp_path / "p.zip")

    imported = await profile_manager.import_profile(archive, "restored")

    assert imported.sticky_port is None
    assert (await profile_manager.get_profile(imported.id)).sticky_port is None
