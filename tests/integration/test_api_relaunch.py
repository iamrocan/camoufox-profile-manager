"""The relaunch endpoint and the auto-wipe flag over the API."""

import pytest

from camoufox_pm.api.dependencies import get_profile_manager


@pytest.mark.asyncio
async def test_the_flag_survives_a_create_and_an_edit(client):
    created = await client.post(
        "/api/profiles", json={"name": "wipes", "clear_data_on_close": True}
    )
    assert created.status_code == 201
    body = created.json()
    assert body["clear_data_on_close"] is True
    assert body["wipe_pending"] is False

    profile_id = body["id"]
    turned_off = await client.put(
        f"/api/profiles/{profile_id}", json={"clear_data_on_close": False}
    )
    assert turned_off.status_code == 200
    assert turned_off.json()["clear_data_on_close"] is False


@pytest.mark.asyncio
async def test_a_profile_is_not_wiped_unless_it_asked(client):
    created = await client.post("/api/profiles", json={"name": "keeps"})
    assert created.json()["clear_data_on_close"] is False


@pytest.mark.asyncio
async def test_an_edit_that_omits_the_flag_leaves_it_alone(client):
    """The form sends only the fields it knows; the rest must not be reset."""
    created = await client.post(
        "/api/profiles", json={"name": "wipes", "clear_data_on_close": True}
    )
    profile_id = created.json()["id"]

    renamed = await client.put(f"/api/profiles/{profile_id}", json={"name": "renamed"})
    assert renamed.status_code == 200
    assert renamed.json()["clear_data_on_close"] is True


@pytest.mark.asyncio
async def test_relaunching_an_unknown_profile_is_a_404(client):
    """Checked inline, before anything is closed, so the caller can read it."""
    answer = await client.post("/api/profiles/does-not-exist/relaunch")
    assert answer.status_code == 404


@pytest.mark.asyncio
async def test_relaunch_answers_without_waiting_for_the_browser(client, monkeypatch):
    """The caller is the button inside the browser this is about to kill.

    Starlette can cancel a handler when the client disconnects, so the work
    runs detached and the endpoint answers 202 straight away.
    """
    created = await client.post("/api/profiles", json={"name": "relaunch-me"})
    profile_id = created.json()["id"]

    calls: list[str] = []
    manager = get_profile_manager()

    async def fake_relaunch(pid):
        calls.append(pid)
        return {"status": "launched"}

    monkeypatch.setattr(manager, "relaunch_profile", fake_relaunch)

    answer = await client.post(f"/api/profiles/{profile_id}/relaunch")
    assert answer.status_code == 202
    assert answer.json()["success"] is True

    # The task is detached, so give the loop a turn to run it.
    import asyncio

    for _ in range(10):
        if calls:
            break
        await asyncio.sleep(0)
    assert calls == [profile_id]


@pytest.mark.asyncio
async def test_a_relaunch_that_fails_does_not_surface_as_a_500(client, monkeypatch):
    """By the time it fails the caller is gone; the log is where it goes."""
    created = await client.post("/api/profiles", json={"name": "doomed"})
    profile_id = created.json()["id"]

    manager = get_profile_manager()

    async def boom(pid):
        raise ValueError("no browser build installed")

    monkeypatch.setattr(manager, "relaunch_profile", boom)

    answer = await client.post(f"/api/profiles/{profile_id}/relaunch")
    assert answer.status_code == 202
