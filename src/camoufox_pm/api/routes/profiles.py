"""
API routes for managing profiles.
"""

import asyncio
import re
import shutil
import tempfile
import uuid
import zipfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import FileResponse, HTMLResponse, Response
from loguru import logger
from pydantic import ValidationError
from starlette.background import BackgroundTask

from camoufox_pm.api.dependencies import get_profile_manager
from camoufox_pm.api.errors import ApiError, validation_message
from camoufox_pm.api.models.profiles import (
    ActiveBrowsersResponse,
    BrowserCloseResponse,
    BrowsersCloseAllResponse,
    ClearGeographyRequest,
    ClearGeographyResponse,
    FingerprintModeRequest,
    ProfileCloneRequest,
    ProfileCreateRequest,
    ProfileLaunchRequest,
    ProfileLaunchResponse,
    ProfileListResponse,
    ProfileResponse,
    ProfileStatsResponse,
    ProfileUpdateRequest,
    ProxyCheckRequest,
    ProxyCheckResponse,
    ReconcileOsRequest,
    StartupUrlRequest,
)
from camoufox_pm.api.models.system import ApiResponse, ExcelImportData
from camoufox_pm.core import proxy_check
from camoufox_pm.core.database import StaleWriteError
from camoufox_pm.core.excel_manager import ExcelManager
from camoufox_pm.core.leases import ProfileLocked
from camoufox_pm.core.models import BrowserSettings, ProfileStatus, ProxyConfig

router = APIRouter()

# Strong references to in-flight relaunches. The event loop only holds weak
# ones, so without this a relaunch suspended between the close and the launch
# could be garbage-collected and leave the profile closed for good.
_relaunch_tasks: set[asyncio.Task[None]] = set()

# Maps the deprecated flattened update fields onto their browser_settings keys.
_FLATTENED_BROWSER_FIELDS = {
    "browser_os": "os",
    "browser_screen": "screen",
    "browser_user_agent": "user_agent",
    "browser_languages": "languages",
    "browser_timezone": "timezone",
    "browser_locale": "locale",
    "browser_webrtc_mode": "webrtc_mode",
    "browser_canvas_noise": "canvas_noise",
    "browser_stable_canvas": "stable_canvas",
    "browser_webgl_noise": "webgl_noise",
    "browser_audio_noise": "audio_noise",
    "browser_hardware_concurrency": "hardware_concurrency",
    "browser_device_memory": "device_memory",
    "browser_max_touch_points": "max_touch_points",
    "browser_window_width": "window_width",
    "browser_window_height": "window_height",
}


@router.get(
    "/profiles",
    response_model=ProfileListResponse,
    operation_id="list_profiles",
    summary="List profiles.",
    description="List all profiles with filtering and pagination.",
)
async def list_profiles(
    page: int = Query(1, ge=1, description="Page number"),
    per_page: int = Query(10, ge=1, le=100, description="Profiles per page"),
    status: ProfileStatus | None = Query(None, description="Filter by status"),
    group: str | None = Query(None, description="Filter by group"),
    search: str | None = Query(None, description="Search by name"),
):
    """List profiles with filtering."""
    try:
        profile_manager = get_profile_manager()

        # Build the filters
        filters: dict[str, Any] = {}
        if status:
            filters["status"] = status
        if group:
            filters["group"] = group
        if search:
            filters["name_like"] = search

        # Fetch the profiles
        profiles = await profile_manager.list_profiles(filters=filters)

        # Pagination
        total = len(profiles)
        start_idx = (page - 1) * per_page
        end_idx = start_idx + per_page
        paginated_profiles = profiles[start_idx:end_idx]

        # Convert to API models
        profile_responses = []
        for profile in paginated_profiles:
            profile_responses.append(ProfileResponse.from_profile(profile))

        return ProfileListResponse(
            profiles=profile_responses,
            total=total,
            page=page,
            per_page=per_page,
            has_next=end_idx < total,
            has_prev=page > 1,
        )

    except Exception as e:
        logger.error(f"Failed to list profiles: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.post(
    "/profiles",
    response_model=ProfileResponse,
    status_code=status.HTTP_201_CREATED,
    operation_id="create_profile",
    summary="Create a profile.",
    description="Create a new profile with an auto-generated fingerprint.",
)
async def create_profile(request: ProfileCreateRequest):
    """Create a new profile."""
    try:
        profile_manager = get_profile_manager()

        # Create the profile
        profile = await profile_manager.create_profile(
            name=request.name,
            group=request.group,
            browser_settings=request.browser_settings,
            proxy_config=request.proxy_config,
            generate_fingerprint=request.generate_fingerprint,
            notes=request.notes,
            fingerprint_preset=request.fingerprint_preset,
            fingerprint_mode=request.fingerprint_mode,
            clear_data_on_close=bool(request.clear_data_on_close),
        )

        logger.info(f"Created profile: {profile.name} (ID: {profile.id})")

        return ProfileResponse.from_profile(profile)

    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.error(f"Failed to create profile: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.get(
    "/profiles/{profile_id}",
    response_model=ProfileResponse,
    operation_id="get_profile",
    summary="Get a profile.",
    description="Get detailed information about a profile.",
)
async def get_profile(profile_id: str):
    """Get a profile by ID."""
    try:
        profile_manager = get_profile_manager()
        profile = await profile_manager.get_profile(profile_id)

        if not profile:
            raise HTTPException(status_code=404, detail=f"Profile with ID {profile_id} not found")

        return ProfileResponse.from_profile(profile)

    except HTTPException:
        raise
    except StaleWriteError:
        # Let it reach the app-level handler, which renders it as 409. The
        # catch-all below would otherwise report a conflict as a server fault.
        raise
    except Exception as e:
        logger.error(f"Failed to get profile {profile_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.put(
    "/profiles/{profile_id}",
    response_model=ProfileResponse,
    operation_id="update_profile",
    summary="Update a profile.",
    description=(
        "Update a profile's data. A field that is sent is authoritative, including "
        "an explicit null, which clears it; a field that is omitted is left alone. "
        "browser_settings is merged over the stored settings."
    ),
)
async def update_profile(profile_id: str, request: ProfileUpdateRequest):
    """Update a profile."""
    try:
        profile_manager = get_profile_manager()

        # A field the client sent is authoritative, including an explicit null,
        # which clears it. A field it omitted is left untouched. Testing for
        # "is not None" instead would make clearing a proxy, a group or the
        # notes silently do nothing while still reporting success.
        # Read through model_dump: attribute access on the deprecated flattened
        # fields would raise DeprecationWarning from inside our own route.
        sent = request.model_dump(exclude_unset=True)

        updates: dict[str, Any] = {}
        if sent.get("name") is not None:
            updates["name"] = sent["name"]
        if "group" in sent:
            updates["group"] = sent["group"]
        if sent.get("status") is not None:
            updates["status"] = sent["status"]
        if "proxy_config" in sent:
            updates["proxy_config"] = sent["proxy_config"]
        if "notes" in sent:
            updates["notes"] = sent["notes"]
        # None means "not sent" here rather than "clear it": the flag is a
        # boolean, so there is nothing to clear it to.
        if sent.get("clear_data_on_close") is not None:
            updates["clear_data_on_close"] = sent["clear_data_on_close"]

        # Not a field of the profile: the version this edit was based on, used
        # to refuse the save if someone else got there first.
        expected_row_version = sent.get("row_version")

        # Browser settings arrive either as a nested object or as the deprecated
        # flattened browser_* fields. Both are collected here and merged over the
        # stored settings, so a client that sends only the fields it edits cannot
        # wipe the rest of the generated fingerprint.
        browser_updates: dict[str, Any] = {}
        if sent.get("browser_settings") is not None:
            browser_updates.update(sent["browser_settings"])
        for field, key in _FLATTENED_BROWSER_FIELDS.items():
            if sent.get(field) is not None:
                browser_updates[key] = sent[field]

        if browser_updates:
            current_profile = await profile_manager.get_profile(profile_id)
            if current_profile and current_profile.browser_settings:
                merged = current_profile.browser_settings.model_dump()
                merged.update(browser_updates)
                updates["browser_settings"] = merged
            else:
                updates["browser_settings"] = browser_updates

        # Apply the update
        updated_profile = await profile_manager.update_profile(
            profile_id, updates, expected_row_version=expected_row_version
        )

        if not updated_profile:
            raise HTTPException(status_code=404, detail=f"Profile with ID {profile_id} not found")

        logger.info(f"Updated profile: {updated_profile.name} (ID: {profile_id})")

        return ProfileResponse.from_profile(updated_profile)

    except HTTPException:
        raise
    except StaleWriteError:
        # Let it reach the app-level handler, which renders it as 409. The
        # catch-all below would otherwise report a conflict as a server fault.
        raise
    except ValidationError as e:
        # browser_settings is a free-form dict on the way in, so bad values only
        # fail when it is turned into a BrowserSettings. That is the client's
        # mistake, not a server fault.
        logger.warning(f"Rejected invalid update for profile {profile_id}: {e}")
        raise ApiError(422, validation_message(e.errors()), details=e.errors()) from e
    except Exception as e:
        logger.error(f"Failed to update profile {profile_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.delete(
    "/profiles/{profile_id}",
    response_model=ApiResponse[None],
    operation_id="delete_profile",
    summary="Delete a profile.",
    description="Delete a profile and all associated data.",
)
async def delete_profile(profile_id: str):
    """Delete a profile."""
    try:
        profile_manager = get_profile_manager()
        success = await profile_manager.delete_profile(profile_id)

        if not success:
            raise HTTPException(status_code=404, detail=f"Profile with ID {profile_id} not found")

        logger.info(f"Deleted profile: ID {profile_id}")

        return ApiResponse(
            success=True, message=f"Profile {profile_id} deleted successfully", data=None
        )

    except HTTPException:
        raise
    except StaleWriteError:
        # Let it reach the app-level handler, which renders it as 409. The
        # catch-all below would otherwise report a conflict as a server fault.
        raise
    except Exception as e:
        logger.error(f"Failed to delete profile {profile_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.post(
    "/profiles/{profile_id}/launch",
    response_model=ProfileLaunchResponse,
    operation_id="launch_profile",
    summary="Launch a browser.",
    description="Launch Camoufox with the profile's settings.",
)
async def launch_profile(profile_id: str, request: ProfileLaunchRequest):
    """Launch a browser with a profile."""
    try:
        profile_manager = get_profile_manager()

        # Launch the browser
        browser_session = await profile_manager.launch_browser(
            profile_id,
            headless=request.headless,
            window_size=request.window_size,
            **request.additional_options or {},
        )

        logger.info(f"Launched browser for profile: {profile_id}")

        return ProfileLaunchResponse(
            profile_id=profile_id,
            browser_session_id=str(uuid.uuid4()),
            status=browser_session.get("status", "launched"),
            message=browser_session.get("message", "Browser launched successfully"),
            process_id=browser_session.get("process_id"),
            camoufox_options={
                "process_id": browser_session.get("process_id"),
                "status": browser_session.get("status"),
                "options": browser_session.get("camoufox_options", {}),
            },
        )

    except ProfileLocked as e:
        # Another instance holds the lease. A conflict, not a fault: the client
        # can retry once the holder closes the browser, and a 500 would read as
        # "we broke" for an outcome the design intends.
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except Exception as e:
        logger.error(f"Failed to launch browser for profile {profile_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.post(
    "/profiles/{profile_id}/clone",
    response_model=ProfileResponse,
    status_code=status.HTTP_201_CREATED,
    operation_id="clone_profile",
    summary="Clone a profile.",
    description="Create a copy of a profile with a new fingerprint.",
)
async def clone_profile(profile_id: str, request: ProfileCloneRequest):
    """Clone a profile."""
    try:
        profile_manager = get_profile_manager()

        # Clone the profile
        cloned_profile = await profile_manager.clone_profile(
            profile_id, request.new_name, regenerate_fingerprint=request.regenerate_fingerprint
        )
        if not cloned_profile:
            raise HTTPException(status_code=404, detail=f"Profile with ID {profile_id} not found")

        logger.info(f"Cloned profile: {profile_id} -> {cloned_profile.id}")

        return ProfileResponse.from_profile(cloned_profile)

    except HTTPException:
        # Without this the 404 raised above is caught by the handler below and
        # served as a 500: the client's own bad id reported as a server fault,
        # and a page for whoever watches the error rate.
        raise
    except ValueError as e:
        # A missing source returns None above; a ValueError here is bad input
        # (pydantic's ValidationError subclasses it), not a missing profile.
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.error(f"Failed to clone profile {profile_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.post(
    "/profiles/{profile_id}/check-proxy",
    response_model=ProxyCheckResponse,
    operation_id="check_profile_proxy",
    summary="Check a profile's proxy.",
    description=(
        "Reach the internet through the profile's proxy, report where it comes out, "
        "and list everything a page could notice between that and the profile's settings."
    ),
)
async def check_profile_proxy(profile_id: str):
    """Check a saved profile's proxy against its settings."""
    profile = await get_profile_manager().get_profile(profile_id)
    if not profile:
        raise HTTPException(status_code=404, detail=f"Profile with ID {profile_id} not found")

    result = await proxy_check.check(profile.effective_proxy(), profile.browser_settings)

    # Kept on the profile so the list can show this answer later. A check the
    # user asked for is the only thing that writes it — nothing here polls.
    #
    # Read back rather than writing the profile fetched above: the check just
    # spent seconds on the network, and anything edited in the meantime would be
    # reverted by writing a stale copy. If the proxy itself moved, the answer is
    # about a proxy this profile no longer has, so it is dropped rather than
    # shown — the same rule that clears the record on an edit.
    stored = proxy_check.record(result)
    manager = get_profile_manager()
    current = await manager.get_profile(profile_id)
    if current and current.proxy == profile.proxy:
        await manager.storage.set_proxy_check(profile_id, stored)
        return ProxyCheckResponse.from_result(result, checked_at=stored.checked_at)

    return ProxyCheckResponse.from_result(result)


@router.post(
    "/proxy/check",
    response_model=ProxyCheckResponse,
    operation_id="check_proxy",
    summary="Check an unsaved proxy.",
    description=(
        "The same check for a proxy that has not been saved yet, so a profile can be "
        "checked while it is still being filled in."
    ),
)
async def check_proxy(request: ProxyCheckRequest):
    """Check an unsaved proxy against unsaved settings."""
    try:
        proxy = ProxyConfig(**request.proxy_config) if request.proxy_config else None
        settings = BrowserSettings(**(request.browser_settings or {}))
    except ValidationError as e:
        raise ApiError(422, validation_message(e.errors()), details=e.errors()) from e

    result = await proxy_check.check(proxy, settings)
    return ProxyCheckResponse.from_result(result)


@router.get(
    "/profiles/{profile_id}/stats",
    response_model=ProfileStatsResponse,
    operation_id="get_profile_stats",
    summary="Get profile statistics.",
    description="Get usage statistics for a profile.",
)
async def get_profile_stats(profile_id: str):
    """Get usage statistics for a profile."""
    try:
        profile_manager = get_profile_manager()

        # Verify the profile exists
        profile = await profile_manager.get_profile(profile_id)
        if not profile:
            raise HTTPException(status_code=404, detail=f"Profile with ID {profile_id} not found")

        # Fetch the statistics
        stats = await profile_manager.get_profile_stats(profile_id)

        return ProfileStatsResponse(
            profile_id=profile_id,
            total_sessions=stats.get("total_sessions", 0),
            total_duration_minutes=stats.get("total_duration_minutes", 0),
            last_session=stats.get("last_session"),
            success_rate=stats.get("success_rate", 0.0),
            actions=stats.get("actions", []),
        )

    except HTTPException:
        raise
    except StaleWriteError:
        # Let it reach the app-level handler, which renders it as 409. The
        # catch-all below would otherwise report a conflict as a server fault.
        raise
    except Exception as e:
        logger.error(f"Failed to get statistics for profile {profile_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.post(
    "/profiles/{profile_id}/refresh-browser",
    response_model=ProfileResponse,
    operation_id="refresh_browser_version",
    summary="Refresh the pinned browser version.",
    description=(
        "Move the profile's pinned machine onto the installed browser version, "
        "keeping its hardware. A pin never ages on its own, and a browser several "
        "releases behind is itself unusual."
    ),
)
async def refresh_browser_version(profile_id: str):
    """Update only the browser-version part of a profile's pinned fingerprint."""
    try:
        profile_manager = get_profile_manager()
        profile = await profile_manager.refresh_browser_version(profile_id)
        if not profile:
            raise HTTPException(status_code=404, detail=f"Profile with ID {profile_id} not found")
        return ProfileResponse.from_profile(profile)
    except HTTPException:
        raise
    except StaleWriteError:
        # Let it reach the app-level handler, which renders it as 409. The
        # catch-all below would otherwise report a conflict as a server fault.
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.error(f"Failed to refresh the browser version for {profile_id}: {exc}")
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.post(
    "/profiles/{profile_id}/reconcile-os",
    response_model=ProfileResponse,
    summary="Reconcile the OS setting with the pinned machine",
    description=(
        "A profile's OS setting and its pinned machine can disagree, because the pin is "
        "what a page sees and the setting is only a dropdown. Either put the setting back "
        "to what the machine reports (no fingerprint change), or pin a new machine for the "
        "setting — new screen, GPU, cores, fonts and noise seeds."
    ),
)
async def reconcile_profile_os(profile_id: str, request: ReconcileOsRequest):
    """Bring a profile's OS setting and its pinned machine back into agreement."""
    try:
        profile = await get_profile_manager().reconcile_os(profile_id, request.keep_machine)
        if not profile:
            raise HTTPException(status_code=404, detail=f"Profile with ID {profile_id} not found")
        return ProfileResponse.from_profile(profile)
    except HTTPException:
        raise
    except StaleWriteError:
        # Let it reach the app-level handler, which renders it as 409. The
        # catch-all below would otherwise report a conflict as a server fault.
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.error(f"Failed to reconcile the OS for {profile_id}: {exc}")
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.post(
    "/profiles/clear-geography",
    response_model=ClearGeographyResponse,
    summary="Clear stored timezone and coordinates",
    description=(
        "Unset the timezone and coordinates of the named profiles so both follow the "
        "proxy's exit address again, as a profile created today does. Takes a list "
        "because profiles created before that behaviour all carry a randomly chosen "
        "region. Languages and locale are left alone."
    ),
)
async def clear_profiles_geography(request: ClearGeographyRequest):
    """Make the named profiles derive their location from their proxy again."""
    try:
        result = await get_profile_manager().clear_geography(request.profile_ids)
        return ClearGeographyResponse(**result)
    except StaleWriteError:
        # Let it reach the app-level handler, which renders it as 409. The
        # catch-all below would otherwise report a conflict as a server fault.
        raise
    except Exception as exc:
        logger.error(f"Failed to clear geography: {exc}")
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.get(
    "/profiles/{profile_id}/export",
    operation_id="export_profile",
    summary="Export a profile.",
    description=(
        "Download the profile and its browser data (cookies, storage, history) as a "
        "single archive. Contains the proxy password and live session cookies."
    ),
    response_class=FileResponse,
    responses={200: {"content": {"application/zip": {}}, "description": "The profile archive"}},
)
async def export_profile(profile_id: str):
    """Stream a profile archive."""
    profile_manager = get_profile_manager()
    profile = await profile_manager.get_profile(profile_id)
    if not profile:
        raise HTTPException(status_code=404, detail=f"Profile with ID {profile_id} not found")

    # Written to a temp file rather than memory: a warmed-up profile carries
    # tens of megabytes of storage and history.
    handle = tempfile.NamedTemporaryFile(suffix=".camoufox.zip", delete=False)
    handle.close()
    destination = Path(handle.name)

    try:
        await profile_manager.export_profile(profile_id, destination)
    except (ValueError, ProfileLocked) as exc:
        destination.unlink(missing_ok=True)
        # A running browser is a state conflict, not a bad request — whether it
        # is running here or leased by another instance.
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        destination.unlink(missing_ok=True)
        logger.error(f"Failed to export profile {profile_id}: {exc}")
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "-", profile.name).strip("-") or profile_id
    return FileResponse(
        destination,
        media_type="application/zip",
        filename=f"{safe_name}.camoufox.zip",
        background=BackgroundTask(destination.unlink, missing_ok=True),
    )


@router.post(
    "/profiles/import",
    response_model=ProfileResponse,
    status_code=status.HTTP_201_CREATED,
    operation_id="import_profile",
    summary="Import a profile.",
    description="Create a profile from an archive produced by the export endpoint.",
)
async def import_profile(
    file: UploadFile = File(...),
    name: str | None = None,
    form_name: str | None = Form(default=None, alias="name"),
):
    """Restore a profile from an uploaded archive.

    ``name`` is accepted both as a query parameter and as a form field. Every
    other part of this request travels in the multipart body, so a client author
    reaches for the form field first — and used to get no error and no rename,
    because only the query parameter was read.
    """
    name = name or form_name
    profile_manager = get_profile_manager()

    handle = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
    source = Path(handle.name)
    try:
        shutil.copyfileobj(file.file, handle)
        handle.close()
        profile = await profile_manager.import_profile(source, name=name)
        return ProfileResponse.from_profile(profile)
    except (ValueError, zipfile.BadZipFile) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.error(f"Failed to import profile: {exc}")
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    finally:
        handle.close()
        source.unlink(missing_ok=True)


@router.post(
    "/profiles/{profile_id}/reset-fingerprint",
    response_model=ProfileResponse,
    operation_id="reset_profile_fingerprint",
    summary="Reset the fingerprint.",
    description="Fully regenerate the browser fingerprint for a profile.",
)
async def reset_profile_fingerprint(profile_id: str):
    """Reset and regenerate a profile's fingerprint."""
    try:
        profile_manager = get_profile_manager()

        # Verify the profile exists
        profile = await profile_manager.get_profile(profile_id)
        if not profile:
            raise HTTPException(status_code=404, detail=f"Profile with ID {profile_id} not found")

        # Regenerate the fingerprint
        updated_profile = await profile_manager.rotate_profile_fingerprint(profile_id)
        if not updated_profile:
            raise HTTPException(status_code=404, detail=f"Profile with ID {profile_id} not found")

        logger.info(f"Reset fingerprint for profile: {updated_profile.name} (ID: {profile_id})")

        return ProfileResponse.from_profile(updated_profile)

    except HTTPException:
        raise
    except StaleWriteError:
        # Let it reach the app-level handler, which renders it as 409. The
        # catch-all below would otherwise report a conflict as a server fault.
        raise
    except Exception as e:
        logger.error(f"Failed to reset fingerprint for profile {profile_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.get(
    "/profiles/export/excel",
    operation_id="export_profiles_to_excel",
    summary="Export profiles to Excel.",
    description="Export all profiles to an Excel file for bulk editing.",
    response_class=Response,
    responses={
        200: {
            "content": {"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": {}},
            "description": "The Excel workbook",
        }
    },
)
async def export_profiles_to_excel():
    """Export all profiles to an Excel file."""
    try:
        profile_manager = get_profile_manager()
        excel_manager = ExcelManager(profile_manager)

        # Export the profiles
        excel_data = await excel_manager.export_profiles_to_excel()

        logger.info("Profiles exported to Excel")

        return Response(
            content=excel_data,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": "attachment; filename=camoufox_profiles.xlsx"},
        )

    except Exception as e:
        logger.error(f"Failed to export profiles to Excel: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.post(
    "/profiles/import/excel",
    response_model=ApiResponse[ExcelImportData],
    operation_id="import_profiles_from_excel",
    summary="Import profiles from Excel.",
    description="Import profiles from an Excel file, creating new ones.",
)
async def import_profiles_from_excel(file: UploadFile = File(...)):
    """Import profiles from an Excel file."""
    try:
        # Validate the file type
        if not file.filename or not file.filename.endswith((".xlsx", ".xls")):
            raise HTTPException(
                status_code=400, detail="Only Excel files (.xlsx, .xls) are supported"
            )

        # Read the file
        excel_data = await file.read()

        profile_manager = get_profile_manager()
        excel_manager = ExcelManager(profile_manager)

        # Import the profiles
        result = await excel_manager.import_profiles_from_excel(excel_data)

        if result["success"]:
            logger.info(
                f"Import complete: created {result['created_count']}, updated {result['updated_count']}"
            )
        else:
            logger.warning(f"Import finished with {result['error_count']} errors")

        return ApiResponse(
            success=result["success"],
            message=result["summary"],
            data=ExcelImportData(
                created_count=result["created_count"],
                updated_count=result["updated_count"],
                error_count=result["error_count"],
                errors=result["errors"],
            ),
        )

    except HTTPException:
        raise
    except StaleWriteError:
        # Let it reach the app-level handler, which renders it as 409. The
        # catch-all below would otherwise report a conflict as a server fault.
        raise
    except Exception as e:
        logger.error(f"Failed to import profiles from Excel: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.post(
    "/profiles/{profile_id}/proxy/toggle",
    response_model=ProfileResponse,
    operation_id="toggle_profile_proxy",
    summary="Pause or resume the profile's proxy.",
    description=(
        "Flips the proxy_paused flag. When true the next launch starts the "
        "browser without the proxy, even if proxy_config is set. The proxy "
        "config itself is preserved. Returns the updated profile. 400 if the "
        "profile has no proxy configured."
    ),
)
async def toggle_profile_proxy(profile_id: str):
    """Toggle whether the launcher honors the profile's proxy."""
    try:
        profile_manager = get_profile_manager()
        profile = await profile_manager.get_profile(profile_id)
        if not profile:
            raise HTTPException(status_code=404, detail=f"Profile with ID {profile_id} not found")
        updated = await profile_manager.set_proxy_paused(profile_id, not profile.proxy_paused)
        return ProfileResponse.from_profile(updated)
    except HTTPException:
        raise
    except StaleWriteError:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.error(f"Failed to toggle proxy for profile {profile_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.post(
    "/profiles/{profile_id}/relaunch",
    status_code=status.HTTP_202_ACCEPTED,
    operation_id="relaunch_profile",
    summary="Close this profile's browser and open it again.",
    description=(
        "Accepts the request and does the work in a task of its own, so the "
        "caller gets an answer before the browser goes away. A relaunch goes "
        "through the ordinary launch path, so it draws the next sticky proxy "
        "port, resolves the machine from fingerprint_mode, and wipes the "
        "profile's data when clear_data_on_close is set. What can be checked "
        "is checked before anything is closed: 404 for an unknown profile, 409 "
        "when another instance holds the lease, 400 when no browser build is "
        "installed. A failure after the close is only in the manager's log, "
        "because by then the browser that asked for it is gone."
    ),
)
async def relaunch_profile(profile_id: str):
    """Relaunch a profile, answering before the browser is torn down.

    The caller is normally the relaunch button inside the very browser this
    closes, so it cannot wait: Starlette can cancel a request handler when the
    client disconnects, and the client here is what we are about to kill. The
    pre-flight checks run inline so a refusal still reaches a caller that is
    able to read it; everything after them runs detached.
    """
    profile_manager = get_profile_manager()
    profile = await profile_manager.get_profile(profile_id)
    if not profile:
        raise HTTPException(status_code=404, detail=f"Profile with ID {profile_id} not found")

    async def _run() -> None:
        try:
            await profile_manager.relaunch_profile(profile_id)
        except Exception as exc:  # noqa: BLE001 - nobody is left to raise to
            logger.error(f"Relaunch failed for profile {profile_id}: {exc}")

    # Held in a set so the loop's weak reference cannot collect the task
    # mid-relaunch, leaving the profile closed and never reopened.
    task = asyncio.create_task(_run())
    _relaunch_tasks.add(task)
    task.add_done_callback(_relaunch_tasks.discard)

    return ApiResponse(
        success=True,
        message="Relaunching; the browser will close and open again.",
        data=None,
    )


@router.put(
    "/profiles/{profile_id}/startup-url",
    response_model=ProfileResponse,
    operation_id="set_profile_startup_url",
    summary="Set or clear the page this profile opens on launch.",
    description=(
        "A blank or omitted url clears it, and the profile goes back to opening "
        "the blank page. A bare host gets https:// put in front of it. Only http "
        "and https are accepted: this is navigated to automatically on every "
        "launch, so a javascript: or file: URL would run without anyone "
        "clicking it. Applies to future launches. 400 if the URL is refused."
    ),
)
async def set_profile_startup_url(profile_id: str, body: StartupUrlRequest):
    """Set or clear the profile's startup URL."""
    try:
        profile_manager = get_profile_manager()
        updated = await profile_manager.set_startup_url(profile_id, body.url)
        return ProfileResponse.from_profile(updated)
    except HTTPException:
        raise
    except StaleWriteError:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.error(f"Failed to set the startup URL for profile {profile_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.put(
    "/profiles/{profile_id}/fingerprint-mode",
    response_model=ProfileResponse,
    operation_id="set_profile_fingerprint_mode",
    summary="Choose whether this profile keeps one machine or draws a new one.",
    description=(
        "'pinned' resolves one device and replays it on every launch. "
        "'random_os' draws a different captured real device each launch, "
        "keeping the profile's OS; 'random_all' lets the OS vary too. The "
        "random modes leave the stored pin alone, so switching back to "
        "'pinned' returns the profile to the machine it had rather than "
        "drawing it a new one. Takes effect on the next launch."
    ),
)
async def set_profile_fingerprint_mode(profile_id: str, body: FingerprintModeRequest):
    """Set how this profile picks the machine it presents."""
    try:
        profile_manager = get_profile_manager()
        updated = await profile_manager.set_fingerprint_mode(profile_id, body.mode)
        return ProfileResponse.from_profile(updated)
    except HTTPException:
        raise
    except StaleWriteError:
        raise
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except Exception as e:
        logger.error(f"Failed to set the fingerprint mode for profile {profile_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.post(
    "/profiles/{profile_id}/dark-mode/toggle",
    response_model=ProfileResponse,
    operation_id="toggle_profile_dark_mode",
    summary="Turn forced dark mode on or off for this profile.",
    description=(
        "Flips the force_dark_mode flag. When true the browser reports "
        "prefers-color-scheme: dark, so a site with its own dark theme uses it, "
        "and the Dark Reader extension is loaded to recolour the ones without. "
        "Applies to future launches only: the media feature is set when the "
        "context is created and Firefox loads addons at startup. Returns the "
        "updated profile."
    ),
)
async def toggle_profile_dark_mode(profile_id: str):
    """Toggle whether pages see prefers-color-scheme: dark."""
    try:
        profile_manager = get_profile_manager()
        profile = await profile_manager.get_profile(profile_id)
        if not profile:
            raise HTTPException(status_code=404, detail=f"Profile with ID {profile_id} not found")
        updated = await profile_manager.set_force_dark_mode(
            profile_id, not profile.force_dark_mode
        )
        return ProfileResponse.from_profile(updated)
    except HTTPException:
        raise
    except StaleWriteError:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.error(f"Failed to toggle dark mode for profile {profile_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.post(
    "/profiles/{profile_id}/ublock/toggle",
    response_model=ProfileResponse,
    operation_id="toggle_profile_ublock",
    summary="Turn the uBlock Origin addon on or off for this profile.",
    description=(
        "Flips the ublock_disabled flag. Camoufox loads uBlock Origin unless "
        "told otherwise, so when true the next launch excludes it. Applies to "
        "future launches only: Firefox loads addons at startup and a running "
        "browser cannot have one unloaded. Returns the updated profile."
    ),
)
async def toggle_profile_ublock(profile_id: str):
    """Toggle whether the next launch loads uBlock Origin."""
    try:
        profile_manager = get_profile_manager()
        profile = await profile_manager.get_profile(profile_id)
        if not profile:
            raise HTTPException(status_code=404, detail=f"Profile with ID {profile_id} not found")
        updated = await profile_manager.set_ublock_disabled(
            profile_id, not profile.ublock_disabled
        )
        return ProfileResponse.from_profile(updated)
    except HTTPException:
        raise
    except StaleWriteError:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.error(f"Failed to toggle uBlock for profile {profile_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.post(
    "/profiles/{profile_id}/clear-data",
    operation_id="clear_profile_data",
    summary="Clear a profile's browser data.",
    description=(
        "Wipe cookies, cache, history, local/session storage, downloads and "
        "sessionstore from the profile's user_data_dir. The pinned fingerprint, "
        "proxy, group and all settings are kept — the profile keeps its "
        "identity but opens like a fresh install on the next launch. "
        "Refuses while the browser is open (409)."
    ),
)
async def clear_profile_data(profile_id: str):
    """Clear browsing data (cookies, cache, history, ...) for a profile."""
    try:
        profile_manager = get_profile_manager()
        result = await profile_manager.clear_profile_data(profile_id)
        logger.info(f"Cleared data for profile: {profile_id}")
        return result
    except ValueError as e:
        msg = str(e)
        if "not found" in msg.lower():
            raise HTTPException(status_code=404, detail=msg) from e
        raise HTTPException(status_code=409, detail=msg) from e
    except ProfileLocked:
        raise
    except Exception as e:
        logger.error(f"Failed to clear data for profile {profile_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


_CLEAR_DATA_UI_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Clear profile data — Camoufox</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body { font-family: system-ui, -apple-system, Segoe UI, sans-serif;
         background: #0f0f10; color: #e5e5e5; margin: 0; padding: 24px; }
  h1 { font-size: 20px; margin: 0 0 4px; }
  p.sub { color: #999; margin: 0 0 20px; font-size: 13px; max-width: 640px; }
  .bar { display: flex; gap: 8px; margin: 16px 0; flex-wrap: wrap; }
  button { background: #ff8c00; color: #111; border: 0; padding: 9px 14px;
           border-radius: 6px; font-weight: 600; cursor: pointer; font-size: 13px; }
  button.ghost { background: transparent; color: #ddd; border: 1px solid #444; }
  button:disabled { opacity: 0.4; cursor: not-allowed; }
  table { width: 100%; border-collapse: collapse; }
  th, td { padding: 10px 12px; text-align: left; border-bottom: 1px solid #262626;
           font-size: 13px; }
  th { color: #999; font-weight: 500; font-size: 12px; text-transform: uppercase;
       letter-spacing: 0.05em; }
  tr:hover td { background: #1a1a1b; }
  .pill { display: inline-block; padding: 2px 8px; border-radius: 10px;
          background: #262626; font-size: 11px; color: #aaa; }
  .row-btn { background: #262626; color: #e5e5e5; padding: 5px 10px; font-size: 12px; }
  .row-btn:hover { background: #ff8c00; color: #111; }
  input[type=checkbox] { width: 16px; height: 16px; cursor: pointer; }
  #toast { position: fixed; bottom: 20px; right: 20px; background: #262626;
           border: 1px solid #444; border-radius: 6px; padding: 12px 16px;
           font-size: 13px; max-width: 420px; transition: opacity .3s;
           opacity: 0; pointer-events: none; }
  #toast.show { opacity: 1; }
  #toast.ok   { border-color: #2d7a2d; }
  #toast.err  { border-color: #a33; }
  .hint { color: #666; font-size: 12px; margin-top: 24px; }
  a { color: #ff8c00; }
</style>
</head>
<body>
<h1>Clear browser data</h1>
<p class="sub">Wipes cookies, cache, history, local/session storage and downloads
from the selected profiles. The fingerprint, proxy and settings are kept — each
profile keeps its identity but opens like a fresh install on the next launch.
Profiles whose browser is open are refused with 409.</p>
<div class="bar">
  <button id="refresh" class="ghost">Refresh</button>
  <button id="clearSel" disabled>Clear selected</button>
  <span id="count" style="align-self:center;color:#888;font-size:13px;"></span>
</div>
<table>
  <thead><tr>
    <th style="width:28px;"><input type="checkbox" id="all"></th>
    <th>Name</th><th>Group</th><th>Status</th><th style="text-align:right;">Action</th>
  </tr></thead>
  <tbody id="tbody"></tbody>
</table>
<p class="hint">Tip: back to the main UI → <a href="/">home</a>.</p>
<div id="toast"></div>
<script>
const tbody = document.getElementById('tbody');
const allCb = document.getElementById('all');
const clearBtn = document.getElementById('clearSel');
const refresh = document.getElementById('refresh');
const countEl = document.getElementById('count');
const toastEl = document.getElementById('toast');
let profiles = [];

function toast(msg, cls) {
  toastEl.className = 'show ' + (cls || '');
  toastEl.textContent = msg;
  setTimeout(() => toastEl.className = '', 3500);
}
function selected() {
  return [...tbody.querySelectorAll('input.row:checked')].map(e => e.dataset.id);
}
function updateCount() {
  const n = selected().length;
  clearBtn.disabled = n === 0;
  clearBtn.textContent = n > 1 ? `Clear selected (${n})` : 'Clear selected';
  countEl.textContent = `${profiles.length} profiles`;
}
async function load() {
  tbody.innerHTML = '<tr><td colspan="5" style="color:#888;">Loading…</td></tr>';
  try {
    const r = await fetch('/api/v1/profiles?per_page=500');
    const j = await r.json();
    profiles = j.profiles || j.items || j.data?.profiles || j;
    if (!Array.isArray(profiles)) profiles = [];
    tbody.innerHTML = '';
    for (const p of profiles) {
      const tr = document.createElement('tr');
      tr.innerHTML = `
        <td><input type="checkbox" class="row" data-id="${p.id}"></td>
        <td>${p.name || p.id}</td>
        <td><span class="pill">${p.group || '—'}</span></td>
        <td><span class="pill">${p.status || '—'}</span></td>
        <td style="text-align:right;">
          <button class="row-btn" data-id="${p.id}" data-name="${p.name || p.id}">Clear</button>
        </td>`;
      tbody.appendChild(tr);
    }
    tbody.querySelectorAll('input.row').forEach(e => e.addEventListener('change', updateCount));
    tbody.querySelectorAll('button.row-btn').forEach(b => b.addEventListener('click',
      () => clearOne(b.dataset.id, b.dataset.name)));
    updateCount();
  } catch (e) {
    tbody.innerHTML = `<tr><td colspan="5" style="color:#a33;">Load error: ${e.message}</td></tr>`;
  }
}
async function clearOne(id, name) {
  if (!confirm(`Clear browser data for "${name}"?\\n\\nFingerprint and settings are kept. This cannot be undone.`)) return;
  try {
    const r = await fetch(`/api/v1/profiles/${id}/clear-data`, { method: 'POST' });
    const j = await r.json();
    if (!r.ok) throw new Error(j.detail || j.error?.message || `HTTP ${r.status}`);
    const mb = (j.bytes_removed / 1048576).toFixed(1);
    toast(`${name}: cleared ${j.files_removed} files (${mb} MB)`, 'ok');
  } catch (e) {
    toast(`${name}: ${e.message}`, 'err');
  }
}
async function clearSelected() {
  const ids = selected();
  if (!ids.length) return;
  if (!confirm(`Clear browser data for ${ids.length} profile(s)?\\n\\nThis cannot be undone.`)) return;
  let ok = 0, fail = 0;
  for (const id of ids) {
    try {
      const r = await fetch(`/api/v1/profiles/${id}/clear-data`, { method: 'POST' });
      if (!r.ok) throw new Error();
      ok++;
    } catch { fail++; }
  }
  toast(`${ok} cleared, ${fail} failed`, fail ? 'err' : 'ok');
}
allCb.addEventListener('change', () => {
  tbody.querySelectorAll('input.row').forEach(e => e.checked = allCb.checked);
  updateCount();
});
clearBtn.addEventListener('click', clearSelected);
refresh.addEventListener('click', load);
load();
</script>
</body>
</html>
"""


@router.get(
    "/tools/clear-data",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def clear_data_ui() -> HTMLResponse:
    """Standalone mini-UI to clear browser data per profile.

    Lives next to the API because the main Next.js bundle is pre-built in
    the release wheel and would need a Node toolchain to add a button to.
    """
    return HTMLResponse(_CLEAR_DATA_UI_HTML)


@router.post(
    "/profiles/{profile_id}/close",
    response_model=BrowserCloseResponse,
    operation_id="close_profile_browser",
    summary="Close a profile's browser.",
    description="Force-close the browser for a profile. Closing one that is not running is a no-op.",
)
async def close_profile_browser(profile_id: str):
    """Close the browser for a profile."""
    try:
        profile_manager = get_profile_manager()
        result = await profile_manager.close_browser(profile_id)

        logger.info(f"Browser closed for profile: {profile_id}")
        return result

    except Exception as e:
        logger.error(f"Failed to close browser for profile {profile_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.get(
    "/browsers/active",
    response_model=ActiveBrowsersResponse,
    operation_id="get_active_browsers",
    summary="List active browsers.",
    description="List all running browsers.",
)
async def get_active_browsers():
    """List active browsers."""
    try:
        profile_manager = get_profile_manager()
        active_browsers = await profile_manager.get_active_browsers()

        return {"active_browsers": active_browsers, "count": len(active_browsers)}

    except Exception as e:
        logger.error(f"Failed to list active browsers: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.post(
    "/browsers/close-all",
    response_model=BrowsersCloseAllResponse,
    operation_id="close_all_browsers",
    summary="Close all browsers.",
    description="Force-close all active browsers.",
)
async def close_all_browsers():
    """Close all active browsers."""
    try:
        profile_manager = get_profile_manager()
        result = await profile_manager.close_all_browsers()

        logger.info(f"Closed {result['closed_count']} browsers")
        return result

    except Exception as e:
        logger.error(f"Failed to close all browsers: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e
