"""Browser profile manager."""

import asyncio
import json
import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

from loguru import logger

from camoufox_pm.config import get_settings

from . import fingerprint_store, local_proxy, profile_archive, proxy_check
from .browser_session import BrowserSessionManager
from .database import StaleWriteError, StorageManager
from .fingerprint_generator import FingerprintGenerator
from .leases import ProfileLocked, lease_expired, make_lease_holder
from .models import (
    BrowserSettings,
    FingerprintMode,
    Profile,
    ProfileGroup,
    ProfileStatus,
    UsageStats,
    generate_profile_id,
    next_sticky_port,
    normalise_startup_url,
)


def _draw_random_machine(profile: Profile, options: dict[str, Any]) -> dict[str, Any]:
    """A fresh real device for this launch, or {} if none could be drawn.

    Presets rather than generated fingerprints: camoucat derives the machine
    from the host, so repeated launches on one computer present the same GPU
    and core count. Measured before building this -- four launches in a row
    returned the identical machine, with only the screen varying, and only
    across processes. The captured devices are what actually changes.

    Returning {} launches the profile as it otherwise would. Refusing to start
    a browser because a random draw failed would be the worse answer.
    """
    solo_su_so = profile.fingerprint_mode == FingerprintMode.RANDOM_OS
    preset = fingerprint_store.random_preset(
        profile.browser_settings.os if solo_su_so else None
    )
    if preset is None:
        logger.warning(
            f"{profile.id} randomises its machine but no device could be drawn; "
            "launching with its usual settings"
        )
        return {}

    # The constraints have to follow the device BEFORE it is resolved, not
    # after. Left alone they carry the profile's own OS and whatever hardware
    # override it has, and those win over the preset: drawing macOS devices
    # while asking for Windows returned Windows every time, with the host's
    # core count, which is the opposite of randomising.
    drawn_os = fingerprint_store.preset_os(preset)
    if drawn_os:
        options["os"] = drawn_os
    constraints = dict(options)
    config = dict(constraints.get("config") or {})
    config.pop("navigator.hardwareConcurrency", None)
    if config:
        constraints["config"] = config
    else:
        constraints.pop("config", None)

    drawn = fingerprint_store.resolve(constraints, preset=preset)
    if not drawn:
        logger.warning(f"{profile.id} could not resolve the drawn device; launching as usual")
        return {}
    logger.info(
        f"{profile.id} launching on a random device "
        f"({profile.fingerprint_mode}): {drawn_os or 'unknown OS'}"
    )
    return drawn


class ProfileManager:
    """Manage browser profiles: CRUD, cloning, export/import, groups."""

    def __init__(self, storage_manager: StorageManager, data_dir: str = "data"):
        self.storage = storage_manager
        self.data_dir = Path(data_dir)
        self.profiles_dir = self.data_dir / "profiles"
        self.fingerprint_generator = FingerprintGenerator()

        # Active browser sessions are owned by a dedicated manager, which also
        # renews this process's leases for as long as its browsers are open.
        self.lease_holder = make_lease_holder()
        self.browser_sessions = BrowserSessionManager(storage_manager, self.lease_holder)

        # One loopback relay per running browser, so its upstream proxy can be
        # switched off and on without a restart. See core/local_proxy.py.
        self.local_proxies = local_proxy.LocalProxyManager()

        self.profiles_dir.mkdir(parents=True, exist_ok=True)
        logger.info(f"Initialized ProfileManager with data directory: {self.data_dir}")

    async def initialize(self):
        """Initialize the profile manager and its database."""
        await self.storage.initialize()
        self.browser_sessions.start_heartbeat()
        logger.info("ProfileManager initialized")

    async def create_profile(
        self,
        name: str,
        group: str | None = None,
        browser_settings: dict[str, Any] | BrowserSettings | None = None,
        proxy_config: dict[str, Any] | None = None,
        generate_fingerprint: bool = True,
        notes: str | None = None,
        fingerprint_preset: str | None = None,
        fingerprint_mode: FingerprintMode | str = FingerprintMode.PINNED,
        status: ProfileStatus | str | None = None,
        clear_data_on_close: bool = False,
    ) -> Profile:
        """Create a new profile.

        ``fingerprint_preset`` is an id from :func:`fingerprint_store.list_presets`.
        When given, the profile is pinned to that captured real device instead of
        waiting for its first launch to generate a synthetic one.
        """
        logger.info(f"Creating new profile: {name}")

        # Notes belong to the user; the creation time is already in created_at,
        # so it is not stamped into the field the user types into.
        profile = Profile(
            name=name, group=group, notes=notes,
            fingerprint_mode=FingerprintMode(fingerprint_mode),
            clear_data_on_close=clear_data_on_close,
        )
        if status:
            # Raises for an unknown value rather than falling back to active: a
            # bulk import is where a typo would otherwise reactivate a fleet of
            # profiles their owner had deliberately parked.
            profile.status = ProfileStatus(status)

        # Generate a browser fingerprint if requested
        if generate_fingerprint:
            fingerprint = await self.fingerprint_generator.generate_fingerprint(browser_settings)
            profile.browser_settings = fingerprint

        # Apply user-provided browser settings over the generated fingerprint.
        if browser_settings:
            if isinstance(browser_settings, BrowserSettings):
                profile.browser_settings = browser_settings
            elif isinstance(browser_settings, dict):
                # Rebuild through the model rather than setattr, so values are
                # validated and enums coerced (a raw "webrtc_mode" string would
                # otherwise survive as str and trip serialization). Keys the
                # caller omitted keep their generated value; an explicit null
                # clears one, which is how "geolocation from the proxy IP" works.
                merged = profile.browser_settings.model_dump()
                merged.update(browser_settings)
                profile.browser_settings = BrowserSettings(**merged)

        # Configure the proxy if provided
        if proxy_config:
            from .models import ProxyConfig

            profile.proxy = ProxyConfig(**proxy_config)

        # Pin a real device now, if one was chosen. Otherwise the first launch
        # pins a generated fingerprint instead.
        if fingerprint_preset:
            preset = fingerprint_store.get_preset(fingerprint_preset)
            if preset is None:
                raise ValueError(f"Unknown fingerprint preset: {fingerprint_preset}")
            # The catalogue can be read without the browser, but pinning a device
            # cannot. Say so instead of quietly creating the profile and letting
            # its first launch generate a different machine than the one chosen.
            if not fingerprint_store.can_resolve():
                raise ValueError(
                    "The Camoufox browser is required to pin a device preset. "
                    "Run 'camoufox fetch', then create the profile."
                )

            # A preset carries its own OS; keep the profile's setting in step so
            # the two cannot describe different machines.
            preset_os = fingerprint_preset.split(":", 1)[0]
            if preset_os in ("windows", "macos", "linux"):
                profile.browser_settings.os = preset_os

            # The preset *is* the hardware, so generated values must not override
            # it â€” an explicit hardware_concurrency wins over the preset's own and
            # would give the profile a CPU count the real device never had. Values
            # the caller asked for are still honoured.
            asked_for = set(browser_settings) if isinstance(browser_settings, dict) else set()
            described = fingerprint_store.describe_preset(preset)
            if "hardware_concurrency" not in asked_for:
                profile.browser_settings.hardware_concurrency = None
            if "screen" not in asked_for and described.get("screen"):
                profile.browser_settings.screen = described["screen"]

            profile.fingerprint = fingerprint_store.resolve(
                profile.to_camoufox_launch_options(), preset=preset
            )
            # can_resolve() only rules out a missing browser; resolution can still
            # fail for other reasons. Check the result, not a proxy for it â€”
            # otherwise the profile is created unpinned and its first launch
            # quietly assigns a generated machine instead of the chosen device.
            if not profile.fingerprint:
                raise ValueError(
                    f"Could not pin the device for preset {fingerprint_preset}. "
                    "The profile was not created; see the server log for the cause."
                )

        # Create the profile data directory
        profile_dir = Path(profile.get_storage_path(str(self.profiles_dir)))
        profile_dir.mkdir(parents=True, exist_ok=True)

        # Save the profile to the database
        await self.storage.save_profile(profile)

        # Log profile creation
        await self.storage.log_usage(
            UsageStats(
                profile_id=profile.id,
                action="create_profile",
                details={"name": name, "group": group},
            )
        )

        logger.info(f"Profile '{name}' created with ID: {profile.id}")
        return profile

    async def get_profile(self, profile_id: str) -> Profile | None:
        """Get a profile by ID."""
        profile = await self.storage.get_profile(profile_id)
        if profile:
            logger.debug(f"Loaded profile: {profile.name} ({profile_id})")
        else:
            logger.warning(f"Profile with ID {profile_id} not found")
        return profile

    async def update_profile(
        self,
        profile_id: str,
        updates: dict[str, Any],
        expected_row_version: int | None = None,
    ) -> Profile | None:
        """Update a profile, refusing to overwrite a save we did not see.

        ``expected_row_version`` is the version the *caller* read â€” a client
        that loaded an edit form minutes ago passes the version it was shown,
        and a save that landed since makes this raise ``StaleWriteError``
        instead of reverting it. Omitted, the guard falls back to the version
        read here, which still catches two requests interleaving but cannot
        know about the edit the client never saw.
        """
        logger.info(f"Updating profile {profile_id}")

        profile = await self.get_profile(profile_id)
        if not profile:
            return None
        guard = profile.row_version if expected_row_version is None else expected_row_version
        if guard != profile.row_version:
            # Stale before a single field is applied: the client is editing a
            # version of this profile that no longer exists.
            raise StaleWriteError(profile_id, expected_row_version)

        proxy_before = profile.proxy

        # Update profile fields
        for key, value in updates.items():
            # Map proxy_config -> proxy for API compatibility
            if key == "proxy_config":
                key = "proxy"

            if hasattr(profile, key):
                # Coerce status string to enum
                if key == "status" and isinstance(value, str):
                    value = ProfileStatus(value)
                # Coerce proxy dict to ProxyConfig
                elif key == "proxy" and value is not None:
                    if isinstance(value, dict):
                        from camoufox_pm.core.models import ProxyConfig

                        value = ProxyConfig(**value)
                elif key == "proxy" and value is None:
                    value = None
                # Coerce browser_settings dict to BrowserSettings
                elif key == "browser_settings" and value is not None:
                    if isinstance(value, dict):
                        from camoufox_pm.core.models import BrowserSettings, WebRTCMode

                        # Coerce webrtc_mode string to enum
                        if "webrtc_mode" in value and isinstance(value["webrtc_mode"], str):
                            try:
                                value["webrtc_mode"] = WebRTCMode(value["webrtc_mode"])
                            except ValueError:
                                value["webrtc_mode"] = WebRTCMode.REPLACE
                        value = BrowserSettings(**value)
                setattr(profile, key, value)

        # An answer from the proxy that was there says nothing about the one that
        # is there now â€” including "no proxy at all", which is a different exit
        # address, not the absence of one. Drop it rather than show it as current.
        if "proxy_config" in updates or "proxy" in updates:
            if profile.proxy != proxy_before:
                profile.proxy_check = None

        # Changing the OS of a pinned profile is not refused: the setting is not
        # what a page sees while a pin exists, so nothing breaks, and refusing
        # would block a legitimate edit made on the way to regenerating. But it
        # does leave the profile saying two things, so it is worth a line in the
        # log; the profile response reports it as os_mismatch for the UI.
        if "browser_settings" in updates and profile.fingerprint:
            pinned_os = fingerprint_store.pinned_os(profile.fingerprint)
            if pinned_os and pinned_os != profile.browser_settings.os:
                logger.warning(
                    f"Profile {profile_id} is now set to {profile.browser_settings.os} "
                    f"while its pinned machine is {pinned_os}; the setting has no effect "
                    "until the machine is regenerated"
                )

        profile.updated_at = datetime.now()

        # Version-checked: a save that landed while this edit was being made
        # must surface as a conflict, not quietly replace the other one.
        await self.storage.update_profile(profile, expected_row_version=guard)

        # Log the update
        await self.storage.log_usage(
            UsageStats(
                profile_id=profile_id,
                action="update_profile",
                details={"updated_fields": list(updates.keys())},
            )
        )

        logger.info(f"Profile {profile_id} updated")
        return profile

    async def delete_profile(self, profile_id: str, remove_data: bool = True) -> bool:
        """Delete a profile."""
        logger.info(f"Deleting profile {profile_id}")

        profile = await self.get_profile(profile_id)
        if not profile:
            return False

        # Remove the profile data directory if requested
        if remove_data and profile.storage_path:
            profile_path = Path(profile.storage_path)
            if profile_path.exists():
                shutil.rmtree(profile_path)
                logger.debug(f"Removed profile directory: {profile_path}")

        # Remove from the database
        success = await self.storage.delete_profile(profile_id)

        if success:
            # Log the deletion
            await self.storage.log_usage(
                UsageStats(
                    profile_id=profile_id,
                    action="delete_profile",
                    details={"name": profile.name, "data_removed": remove_data},
                )
            )
            logger.info(f"Profile {profile_id} deleted")
        else:
            logger.error(f"Failed to delete profile {profile_id}")

        return success

    async def list_profiles(
        self,
        group: str | None = None,
        status: ProfileStatus | None = None,
        filters: dict[str, Any] | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[Profile]:
        """List profiles with optional filtering."""
        # Merge the legacy parameters with the filters dict
        combined_filters = {}
        if group:
            combined_filters["group"] = group
        if status:
            combined_filters["status"] = status
        if filters:
            combined_filters.update(filters)

        profiles = await self.storage.list_profiles(combined_filters, limit, offset)
        logger.debug(f"Loaded {len(profiles)} profiles")
        return profiles

    async def clone_profile(
        self, source_id: str, new_name: str, regenerate_fingerprint: bool = True
    ) -> Profile | None:
        """Clone a profile."""
        logger.info(f"Cloning profile {source_id} -> {new_name}")

        source_profile = await self.get_profile(source_id)
        if not source_profile:
            return None

        # Create a copy of the profile
        profile_data = source_profile.model_dump()
        profile_data.pop("id")  # Drop the ID so a new one is generated
        profile_data["name"] = new_name
        profile_data["created_at"] = datetime.now()
        profile_data["updated_at"] = datetime.now()
        profile_data["last_used"] = None
        profile_data["storage_path"] = None
        # The copy shares the source's proxy, so the answer would still be true â€”
        # but it would read as "this profile was checked", and it never was.
        profile_data["proxy_check"] = None
        # The port the source last drew is the source's exit, not the copy's.
        profile_data["sticky_port"] = None
        # A wipe owed on the source is owed on the source's directory. The copy
        # starts with a fresh one, so inheriting the mark would make its first
        # launch try to clear a directory that was never dirty -- and the
        # clear_data_on_close setting is inherited, which is right: a copy of a
        # profile that wipes itself should wipe itself too.
        profile_data["wipe_pending"] = False

        new_profile = Profile(**profile_data)

        # Generate a new fingerprint if requested
        if regenerate_fingerprint:
            fingerprint = await self.fingerprint_generator.generate_fingerprint()
            new_profile.browser_settings = fingerprint
            # And drop the pinned machine, which the copy above brought along.
            # Without this the clone reported the same GPU, screen, core count
            # and noise seeds as its source for the rest of its life: two
            # profiles that are provably one computer. The next launch pins a new
            # one, exactly as it does for a profile that has never run.
            new_profile.fingerprint = None

        # Create the directory for the new profile
        profile_dir = Path(new_profile.get_storage_path(str(self.profiles_dir)))
        profile_dir.mkdir(parents=True, exist_ok=True)

        # Copy the source profile data if it exists
        source_path = Path(source_profile.get_storage_path(str(self.profiles_dir)))
        if source_path.exists():
            try:
                shutil.copytree(source_path, profile_dir, dirs_exist_ok=True)
                logger.debug(f"Copied profile data from {source_path} to {profile_dir}")
            except Exception as e:
                logger.warning(f"Failed to copy profile data: {e}")

        # Save the new profile
        await self.storage.save_profile(new_profile)

        # Log the clone
        await self.storage.log_usage(
            UsageStats(
                profile_id=new_profile.id,
                action="clone_profile",
                details={"source_id": source_id, "new_name": new_name},
            )
        )

        logger.info(f"Profile cloned: {new_profile.id}")
        return new_profile

    async def rotate_profile_fingerprint(self, profile_id: str) -> Profile | None:
        """Rotate a profile's fingerprint."""
        logger.info(f"Rotating fingerprint for profile {profile_id}")

        profile = await self.get_profile(profile_id)
        if not profile:
            return None

        # Generate a new fingerprint
        new_fingerprint = await self.fingerprint_generator.generate_fingerprint()
        profile.browser_settings = new_fingerprint
        # Drop the pinned machine too, otherwise the profile would keep the old
        # hardware forever and only its high-level settings would change. The
        # next launch resolves and pins a new one.
        profile.fingerprint = None
        profile.updated_at = datetime.now()

        # Persist the change
        # Version-checked for the same reason an edit is: this reads the row,
        # changes it and writes it back, so a save that lands in between would
        # otherwise be reverted without a word.
        await self.storage.update_profile(profile, expected_row_version=profile.row_version)

        # Log the rotation
        await self.storage.log_usage(
            UsageStats(
                profile_id=profile_id,
                action="rotate_fingerprint",
                details={
                    "new_ua": new_fingerprint.user_agent[:50] + "..."
                    if new_fingerprint.user_agent
                    else None
                },
            )
        )

        logger.info(f"Fingerprint for profile {profile_id} rotated")
        return profile

    async def get_profile_stats(self, profile_id: str) -> dict[str, Any]:
        """Get usage statistics for a profile."""
        profile = await self.get_profile(profile_id)
        if not profile:
            return {}

        stats = await self.storage.get_profile_usage_stats(profile_id)

        # The keys here are the ones ProfileStatsResponse reads. They used to be
        # named differently â€” total_usage_time against total_duration_minutes,
        # and no last_session or actions at all â€” so the endpoint fell back to
        # its defaults and reported every profile as never used.
        return {
            "profile_id": profile_id,
            "name": profile.name,
            "status": profile.status,
            "created_at": profile.created_at,
            "last_used": profile.last_used,
            "total_sessions": len([s for s in stats if s.action == "launch_browser"]),
            # Nothing records a duration yet, so this stays 0 until something does.
            "total_duration_minutes": sum(s.duration or 0 for s in stats) // 60,
            "last_session": profile.last_used,
            "success_rate": len([s for s in stats if s.success]) / len(stats) if stats else 0,
            "actions": [
                {
                    "action": s.action,
                    "timestamp": s.timestamp.isoformat(),
                    "success": s.success,
                }
                for s in stats
            ],
        }

    async def bulk_update_profiles(self, profile_ids: list[str], updates: dict[str, Any]) -> int:
        """Update many profiles at once."""
        logger.info(f"Bulk-updating {len(profile_ids)} profiles")

        updated_count = 0
        for profile_id in profile_ids:
            try:
                result = await self.update_profile(profile_id, updates)
                if result:
                    updated_count += 1
            except Exception as e:
                logger.error(f"Failed to update profile {profile_id}: {e}")

        logger.info(f"Updated {updated_count} of {len(profile_ids)} profiles")
        return updated_count

    # Profile group operations

    async def create_group(self, name: str, description: str | None = None) -> dict[str, Any]:
        """Create a new profile group."""
        logger.info(f"Creating new group: {name}")

        group = ProfileGroup(name=name, description=description)

        await self.storage.save_profile_group(group)

        logger.info(f"Group '{name}' created with ID: {group.id}")
        return {
            "id": group.id,
            "name": group.name,
            "description": group.description,
            "created_at": group.created_at,
        }

    async def get_group(self, group_id: str) -> dict[str, Any] | None:
        """Get a group by ID."""
        groups = await self.storage.list_profile_groups()
        group = next((g for g in groups if g.id == group_id), None)
        if not group:
            return None

        # Count the profiles in the group
        profiles = await self.list_profiles(filters={"group": group_id})

        return {
            "id": group.id,
            "name": group.name,
            "description": group.description,
            "profile_count": len(profiles),
            "created_at": group.created_at,
        }

    async def list_groups(self) -> list[dict[str, Any]]:
        """List all groups."""
        groups = await self.storage.list_profile_groups()

        # Include the profile count for each group
        result = []
        for group in groups:
            profiles = await self.list_profiles(filters={"group": group.id})
            result.append(
                {
                    "id": group.id,
                    "name": group.name,
                    "description": group.description,
                    "profile_count": len(profiles),
                    "created_at": group.created_at,
                }
            )

        return result

    async def update_group(self, group_id: str, updates: dict[str, Any]) -> dict[str, Any] | None:
        """Update a group."""
        logger.info(f"Updating group {group_id}")

        groups = await self.storage.list_profile_groups()
        group = next((g for g in groups if g.id == group_id), None)
        if not group:
            return None

        # Update the group fields
        for key, value in updates.items():
            if hasattr(group, key):
                setattr(group, key, value)

        await self.storage.save_profile_group(group)

        # Count the profiles in the group
        profiles = await self.list_profiles(filters={"group": group_id})

        logger.info(f"Group {group_id} updated")
        return {
            "id": group.id,
            "name": group.name,
            "description": group.description,
            "profile_count": len(profiles),
            "created_at": group.created_at,
        }

    async def delete_group(self, group_id: str) -> bool:
        """Delete a group."""
        logger.info(f"Deleting group {group_id}")

        # Verify the group exists
        groups = await self.storage.list_profile_groups()
        group = next((g for g in groups if g.id == group_id), None)
        if not group:
            return False

        # Ungroup the profiles that belonged to this group
        profiles = await self.list_profiles(filters={"group": group_id})
        for profile in profiles:
            await self.update_profile(profile.id, {"group": None})

        # Delete the group
        success = await self.storage.delete_profile_group(group_id)

        if success:
            logger.info(f"Group {group_id} deleted")
        else:
            logger.error(f"Failed to delete group {group_id}")

        return success

    async def refresh_browser_version(self, profile_id: str) -> Profile | None:
        """Move a profile's pinned machine onto the installed browser version.

        A pin never ages: a profile kept for months keeps advertising the browser
        it was created with, and a version several releases behind is itself
        unusual. This replaces only the browser-version part of the pin and keeps
        the hardware, which is what a real computer looks like after an update.
        """
        profile = await self.get_profile(profile_id)
        if not profile:
            return None
        if not profile.fingerprint:
            # Nothing pinned yet, so there is nothing to age. The first launch
            # will resolve against the current browser anyway.
            raise ValueError("This profile has no pinned machine yet; launch it once first.")

        # Resolve for the OS the *pin* describes, not the profile's current
        # setting. The two can disagree â€” someone may have changed the OS dropdown
        # after the machine was pinned â€” and taking the user agent from the
        # setting would then put, say, a macOS browser on Windows hardware.
        options = profile.to_camoufox_launch_options()
        pinned_os = fingerprint_store.pinned_os(profile.fingerprint)
        if pinned_os:
            options["os"] = pinned_os

        resolved = fingerprint_store.resolve(options)
        if not resolved:
            raise ValueError(
                "Could not read the installed browser to refresh from. "
                "Check that Camoufox is installed ('camoufox fetch')."
            )

        before = fingerprint_store.browser_major(profile.fingerprint)
        profile.fingerprint = fingerprint_store.refresh_browser_version(
            profile.fingerprint, resolved
        )
        after = fingerprint_store.browser_major(profile.fingerprint)
        profile.updated_at = datetime.now()
        # Version-checked for the same reason an edit is: this reads the row,
        # changes it and writes it back, so a save that lands in between would
        # otherwise be reverted without a word.
        await self.storage.update_profile(profile, expected_row_version=profile.row_version)

        await self.storage.log_usage(
            UsageStats(
                profile_id=profile_id,
                action="refresh_browser_version",
                details={"from": before, "to": after},
            )
        )
        logger.info(f"Profile {profile_id} browser version refreshed: {before} -> {after}")
        return profile

    async def reconcile_os(self, profile_id: str, keep_machine: bool) -> Profile | None:
        """Put a profile's OS setting and its pinned machine back in agreement.

        The two can drift apart because a pin describes the machine forever while
        the setting is a dropdown: change it after the first launch and nothing
        objects, because the pin is what a page actually sees. There are only two
        honest ways out and they cost very different amounts.

        ``keep_machine`` puts the setting back to the OS the pin describes and
        touches nothing else â€” the profile is the computer it has always been.
        Otherwise the setting wins and a new machine is pinned for it: new screen,
        GPU, cores, fonts and noise seeds. For a warmed-up account that is a real
        cost, which is why it is never the automatic answer.
        """
        profile = await self.get_profile(profile_id)
        if not profile:
            return None
        if not profile.fingerprint:
            raise ValueError("This profile has no pinned machine yet, so nothing can disagree.")

        pinned_os = fingerprint_store.pinned_os(profile.fingerprint)
        if not pinned_os:
            raise ValueError("Cannot tell which operating system this profile's machine describes.")
        if pinned_os == profile.browser_settings.os:
            # Regenerating hardware is irreversible for an account, so refuse
            # rather than let a stale UI fire this at a profile that agrees.
            raise ValueError(f"This profile is already set to {pinned_os}.")

        was = profile.browser_settings.os
        if keep_machine:
            profile.browser_settings.os = pinned_os
        else:
            resolved = fingerprint_store.resolve(profile.to_camoufox_launch_options())
            if not resolved:
                raise ValueError(
                    "Could not resolve a machine for this operating system. "
                    "Check that Camoufox is installed ('camoufox fetch')."
                )
            profile.fingerprint = resolved
            # The stored screen described the machine that has just been replaced.
            width, height = resolved.get("screen.width"), resolved.get("screen.height")
            if width and height:
                profile.browser_settings.screen = f"{width}x{height}"

        profile.updated_at = datetime.now()
        # Version-checked for the same reason an edit is: this reads the row,
        # changes it and writes it back, so a save that lands in between would
        # otherwise be reverted without a word.
        await self.storage.update_profile(profile, expected_row_version=profile.row_version)
        await self.storage.log_usage(
            UsageStats(
                profile_id=profile_id,
                action="reconcile_os",
                details={
                    "kept": "machine" if keep_machine else "setting",
                    "from": was,
                    "to": profile.browser_settings.os,
                },
            )
        )
        logger.info(
            f"Profile {profile_id} reconciled to {profile.browser_settings.os} "
            f"by keeping the {'machine' if keep_machine else 'setting'}"
        )
        return profile

    async def clear_geography(self, profile_ids: list[str]) -> dict[str, list[str]]:
        """Drop the stored timezone and coordinates so the proxy supplies both.

        Until recently every new profile was given the timezone and coordinates of
        a randomly chosen region, so an old profile can claim Shanghai and be
        handed a German proxy. Those profiles were deliberately not migrated â€”
        rewriting a stored fingerprint under a live account is worse than leaving
        it â€” so this is the offer instead: the same change, made deliberately.

        Clearing the coordinates is the part that matters beyond tidiness. Their
        presence turns Camoufox's IP lookup off, and that lookup is also what
        fills the timezone and the WebRTC address; without them the profile is
        back to deriving all three from where its proxy comes out, exactly as a
        profile created today does.
        """
        cleared: list[str] = []
        unchanged: list[str] = []
        not_found: list[str] = []

        for profile_id in profile_ids:
            profile = await self.get_profile(profile_id)
            if not profile:
                not_found.append(profile_id)
                continue
            if not profile.browser_settings.clear_geography():
                unchanged.append(profile_id)
                continue
            profile.updated_at = datetime.now()
            # Version-checked for the same reason an edit is: this reads the
            # row, changes it and writes it back, so a save that lands in
            # between would otherwise be reverted without a word.
            await self.storage.update_profile(profile, expected_row_version=profile.row_version)
            await self.storage.log_usage(
                UsageStats(profile_id=profile_id, action="clear_geography", details={})
            )
            cleared.append(profile_id)

        logger.info(f"Cleared the geography of {len(cleared)} of {len(profile_ids)} profiles")
        return {"cleared": cleared, "unchanged": unchanged, "not_found": not_found}

    async def set_proxy_paused(self, profile_id: str, paused: bool) -> Profile:
        """Toggle whether the launcher ignores the profile's proxy_config.

        The proxy itself is kept, so resuming is a one-click put-back. Only
        affects *future* launches: a browser already open on this profile
        keeps whatever proxy it started with (that is what the in-browser
        extension is for â€” flipping the live session without a restart).
        """
        profile = await self.get_profile(profile_id)
        if not profile:
            raise ValueError(f"Profile with ID {profile_id} not found")
        if not profile.proxy:
            raise ValueError("This profile has no proxy to pause")

        if profile.proxy_paused == paused:
            return profile  # no-op, no bump

        profile.proxy_paused = paused
        profile.updated_at = datetime.now()
        # Version-checked: a save that lands in between would otherwise be
        # reverted â€” same rationale as clear_geography above.
        await self.storage.update_profile(profile, expected_row_version=profile.row_version)

        # If a browser is open on this profile, its loopback relay is what
        # decides where the traffic goes, so flip that too and the change
        # lands without a restart. set_paused drops the open tunnels, so the
        # next request takes the new route.
        live = self.local_proxies.set_paused(profile_id, paused)

        await self.storage.log_usage(
            UsageStats(
                profile_id=profile_id,
                action="proxy_paused" if paused else "proxy_resumed",
                details={"applied_live": live},
            )
        )
        logger.info(
            f"Proxy {'paused' if paused else 'resumed'} for profile {profile_id}"
            f"{' (applied to the running browser)' if live else ''}"
        )
        return profile

    async def set_ublock_disabled(self, profile_id: str, disabled: bool) -> Profile:
        """Toggle whether the next launch loads the uBlock Origin addon.

        Camoufox loads it unless told otherwise, so this adds exclude_addons
        rather than adding an addon. Only affects *future* launches: Firefox
        loads its addons at startup and Playwright cannot unload one from a
        running browser, so unlike the proxy there is no live half to flip.

        Worth knowing before turning it off: a browser with no content blocker
        is the commoner configuration, and uBlock is itself detectable -- it
        changes what a page can see. Neither answer is the private one, so the
        choice belongs per profile rather than in a global setting.
        """
        profile = await self.get_profile(profile_id)
        if not profile:
            raise ValueError(f"Profile with ID {profile_id} not found")

        if profile.ublock_disabled == disabled:
            return profile  # no-op, no bump

        profile.ublock_disabled = disabled
        profile.updated_at = datetime.now()
        # Version-checked, same rationale as set_proxy_paused above.
        await self.storage.update_profile(profile, expected_row_version=profile.row_version)

        await self.storage.log_usage(
            UsageStats(
                profile_id=profile_id,
                action="ublock_disabled" if disabled else "ublock_enabled",
            )
        )
        logger.info(
            f"uBlock {'disabled' if disabled else 'enabled'} for profile {profile_id} "
            "(applies on the next launch)"
        )
        return profile

    async def set_fingerprint_mode(self, profile_id: str, mode: FingerprintMode) -> Profile:
        """Choose whether this profile keeps one machine or draws a new one.

        Future launches only, and the stored pin is deliberately kept rather
        than cleared: a profile put back on "pinned" returns to the machine it
        had instead of being handed a new one, which for a warmed-up account is
        the difference between a setting and a reset.
        """
        profile = await self.get_profile(profile_id)
        if not profile:
            raise ValueError(f"Profile with ID {profile_id} not found")

        if profile.fingerprint_mode == FingerprintMode(mode).value:
            return profile  # no-op, no bump

        # El valor, no el enum: use_enum_values solo actua al validar, y un
        # enum asignado a pelo se serializa como 'FingerprintMode.X', que al
        # releer no coincide y vuelve a 'pinned' sin decir nada.
        # El ignore de abajo: el campo se declara como el enum y aqui se le
        # asigna su valor a proposito, por la razon de arriba.
        profile.fingerprint_mode = FingerprintMode(mode).value  # type: ignore[assignment]
        profile.updated_at = datetime.now()
        # Version-checked, same rationale as set_proxy_paused above.
        await self.storage.update_profile(profile, expected_row_version=profile.row_version)

        await self.storage.log_usage(
            UsageStats(profile_id=profile_id, action=f"fingerprint_mode_{mode}")
        )
        logger.info(
            f"Fingerprint mode for {profile_id} set to {mode} (applies on the next launch)"
        )
        return profile

    async def set_force_dark_mode(self, profile_id: str, enabled: bool) -> Profile:
        """Toggle whether every site opens dark.

        Two mechanisms, because neither covers the web on its own. The
        ``prefers-color-scheme: dark`` preference gets a site to use the dark
        theme its own designers built, which is always the better-looking
        answer; Dark Reader recolours the sites that have no such theme, which
        is most of them.

        Future launches only, on both halves: the media feature is set when the
        persistent context is created, and Firefox loads its addons at startup.
        """
        profile = await self.get_profile(profile_id)
        if not profile:
            raise ValueError(f"Profile with ID {profile_id} not found")

        if profile.force_dark_mode == enabled:
            return profile  # no-op, no bump

        profile.force_dark_mode = enabled
        profile.updated_at = datetime.now()
        # Version-checked, same rationale as set_proxy_paused above.
        await self.storage.update_profile(profile, expected_row_version=profile.row_version)

        await self.storage.log_usage(
            UsageStats(
                profile_id=profile_id,
                action="dark_mode_enabled" if enabled else "dark_mode_disabled",
            )
        )
        logger.info(
            f"Forced dark mode {'enabled' if enabled else 'disabled'} for profile "
            f"{profile_id} (applies on the next launch)"
        )
        return profile

    async def clear_profile_data(self, profile_id: str) -> dict[str, Any]:
        """Wipe a profile's browser data (cookies, cache, history, storage,
        session, downloads, ...) while leaving the profile's identity intact.

        Preserved:
          * The pinned fingerprint, group, proxy, browser_settings, notes â€”
            all of which live in the SQLite database, not in storage_path.

        Removed: everything inside storage_path (the Firefox user_data_dir).
        Firefox recreates whatever it needs on the next launch, so the
        profile keeps its name, id and machine but opens like a fresh install
        â€” no logged-in sites, no history, no cache.

        Refuses while the browser is open (local session OR a fleet-wide
        lease held by another instance), by the same reasoning as
        export_profile: wiping files mid-write corrupts the running session.
        """
        profile = await self.get_profile(profile_id)
        if not profile:
            raise ValueError(f"Profile with ID {profile_id} not found")

        if self.browser_sessions.is_running(profile_id):
            raise ValueError("Close the browser before clearing this profile's data")

        lease = await self.storage.get_lease(profile_id)
        if lease is not None and lease[0] not in (None, self.lease_holder):
            if not lease_expired(lease[1]):
                raise ProfileLocked(profile_id, lease[0])

        data_dir = Path(profile.get_storage_path(str(self.profiles_dir)))

        bytes_removed = 0
        files_removed = 0
        if data_dir.exists():
            for entry in data_dir.rglob("*"):
                if entry.is_file():
                    try:
                        bytes_removed += entry.stat().st_size
                        files_removed += 1
                    except OSError:
                        pass
            shutil.rmtree(data_dir, ignore_errors=False)

        # Recreate the directory empty so the next launch has a valid
        # user_data_dir and does not race with Camoufox trying to mkdir it.
        data_dir.mkdir(parents=True, exist_ok=True)

        await self.storage.log_usage(
            UsageStats(
                profile_id=profile_id,
                action="clear_profile_data",
                details={"bytes_removed": bytes_removed, "files_removed": files_removed},
            )
        )
        logger.info(
            f"Cleared browser data for profile {profile_id} "
            f"({files_removed} files, {bytes_removed} bytes)"
        )
        return {
            "profile_id": profile_id,
            "profile_name": profile.name,
            "bytes_removed": bytes_removed,
            "files_removed": files_removed,
        }

    # -- Portability --------------------------------------------------------

    async def export_profile(self, profile_id: str, destination: Path) -> Path:
        """Write a profile and its browser data to an archive.

        Refuses while the browser is open â€” here or on any other instance â€”
        because the databases would be copied mid-write and the restored
        profile could come back corrupted.
        """
        profile = await self.get_profile(profile_id)
        if not profile:
            raise ValueError(f"Profile with ID {profile_id} not found")
        if self.browser_sessions.is_running(profile_id):
            raise ValueError("Close the browser before exporting this profile")
        # The lease is the fleet-wide half of that check: active_sessions only
        # knows about browsers this process started, so without it an export on
        # one machine would copy the databases of a profile running on another,
        # mid-write. An expired lease reads as free â€” that machine is gone.
        lease = await self.storage.get_lease(profile_id)
        if lease is not None and lease[0] not in (None, self.lease_holder):
            if not lease_expired(lease[1]):
                raise ProfileLocked(profile_id, lease[0])

        data_dir = Path(profile.get_storage_path(str(self.profiles_dir)))
        profile_archive.export_profile(profile, data_dir, destination)

        await self.storage.log_usage(
            UsageStats(profile_id=profile_id, action="export_profile", details={})
        )
        return destination

    async def import_profile(self, source: Path, name: str | None = None) -> Profile:
        """Create a profile from an archive, with a new id of its own."""
        record = profile_archive.read_archive(source)

        profile = Profile(**{**record, "name": name or record.get("name") or "Imported profile"})
        # A fresh id and storage path: the archive may well be restored next to
        # the profile it came from.
        profile.id = generate_profile_id()
        profile.storage_path = None
        # The group id belongs to the source instance and would dangle here; the
        # user can reassign the profile to a local group.
        profile.group = None
        # The archive may carry a proxy check made on another machine, on another
        # network, at some point in the past. Whatever it said, it did not say it
        # here â€” same reasoning as a clone, and stronger.
        profile.proxy_check = None
        # A port drawn on the machine the archive came from says nothing here.
        profile.sticky_port = None
        # Same for a wipe the exporting machine still owed: this is a new
        # directory. The setting itself travels with the archive.
        profile.wipe_pending = False
        data_dir = Path(profile.get_storage_path(str(self.profiles_dir)))

        # Extraction writes into the directory before it can fail, and a profile
        # is only real once it is in the database. Without this, every refused
        # import (a bomb, a bad zip, an I/O error) would strand a directory that
        # nothing references and nothing ever deletes.
        try:
            profile_archive.extract_data(source, data_dir)
            await self.storage.save_profile(profile)
        except Exception:
            shutil.rmtree(data_dir, ignore_errors=True)
            raise

        await self.storage.log_usage(
            UsageStats(
                profile_id=profile.id, action="import_profile", details={"name": profile.name}
            )
        )
        logger.info(f"Imported profile '{profile.name}' as {profile.id}")
        return profile

    # -- Browser control (delegated to BrowserSessionManager) ---------------

    async def launch_browser(
        self,
        profile_id: str,
        headless: bool = False,
        window_size: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Launch a Camoufox browser for a profile.

        The lease is taken first and is the authority on "is this profile
        already running". ``active_sessions`` below is only a fast local path:
        it cannot see the web UI running beside this CLI, or the instance on
        another machine, and two of those answering "free" at once is the whole
        problem (see core/leases.py).
        """
        acquired = await self.storage.acquire_lease(
            profile_id, self.lease_holder, get_settings().lease_ttl
        )
        if not acquired:
            # The acquire is a conditional UPDATE, so it reports the same "no
            # rows changed" for a profile that is leased and for one that does
            # not exist. get_lease tells them apart: None means no such row,
            # and that is a 404, not a conflict.
            lease = await self.storage.get_lease(profile_id)
            if lease is None:
                raise ValueError(f"Profile with ID {profile_id} not found")
            raise ProfileLocked(profile_id, lease[0])

        # Everything from here to a launched browser runs on that lease, and if
        # any of it raises the lease has to go back before the error escapes.
        # Otherwise the profile is locked for a full TTL with no browser running
        # anywhere â€” worse than having no leases at all.
        #
        # On success it is deliberately kept: the session owns it until the
        # browser closes (or the process exits, where the API lifespan calls
        # release_all_leases).
        try:
            profile = await self.get_profile(profile_id)
            if not profile:
                raise ValueError(f"Profile with ID {profile_id} not found")

            if self.browser_sessions.is_running(profile_id):
                # Our own process, so the acquire above re-took our own lease
                # and the running browser still owns it. Returning here must
                # not release: that would open a window for another instance
                # while our browser is alive.
                session = self.browser_sessions.active_sessions[profile_id]
                return {
                    "status": "already_running",
                    "profile_id": profile_id,
                    "message": "Browser is already running for this profile",
                    "process_id": session.process_id,
                }

            # Finish a wipe that a previous close could not. The mark survives
            # a manager killed mid-wipe, which --desktop makes real: the server
            # runs in a daemon thread and closing the window can take the
            # process down before the shutdown runs. Opening with the remnants
            # would hand this session the previous one's cookies, which is the
            # one thing the setting exists to prevent, so a wipe that still
            # cannot complete stops the launch instead of opening anyway.
            if profile.wipe_pending:
                if not await self._wipe_if_asked(profile_id):
                    raise ValueError(
                        "A previous close could not finish wiping this profile's data. "
                        "Something is still holding its files -- close anything reading "
                        "them and launch again."
                    )
                profile.wipe_pending = False

            # Draw before anything reads the proxy: the launch options, the geoip
            # fill and the relay all go through effective_proxy(). None means
            # "nothing to draw" and keeps the old value, so a profile resumes
            # where it left off when sticky is switched off and on again.
            profile.sticky_port = (
                next_sticky_port(profile.proxy, profile.sticky_port) or profile.sticky_port
            )

            options = profile.to_camoufox_launch_options()
            options["headless"] = headless
            if window_size:
                # Camoufox expects a (width, height) tuple, not a "1280x720" string.
                try:
                    width, height = (int(part) for part in window_size.lower().split("x"))
                    options["window"] = (width, height)
                except ValueError:
                    logger.warning(f"Ignoring invalid window_size {window_size!r} (expected WxH)")
            options.update(kwargs)

            # Pin the machine on the first launch and replay it on every one after,
            # so the profile is the same computer each session instead of new
            # hardware every time. The profile's own overrides still win, and geo,
            # timezone and WebRTC stay dynamic so they follow the proxy.
            if profile.fingerprint_mode == FingerprintMode.PINNED:
                pinned = profile.fingerprint
                if not pinned:
                    # resolve() can do network I/O (it fetches the uBlock addon on
                    # a fresh install). It used to have to stay synchronous,
                    # because the whole Profile was written back afterwards and an
                    # await here would let a concurrent rename be reverted. The
                    # write below now names only the columns a launch owns, so
                    # there is nothing left for an await to clobber; moving this
                    # off the event loop is a separate change, and this comment is
                    # the note that it is safe.
                    pinned = fingerprint_store.resolve(options)
                    if pinned:
                        profile.fingerprint = pinned
            else:
                # A different real device every launch, and the stored pin is
                # left untouched so turning this off returns the profile to the
                # machine it had rather than drawing it a new one.
                pinned = _draw_random_machine(profile, options)

            if pinned:
                options["config"] = {**pinned, **options.get("config", {})}

            # A targeted write of the two columns a launch owns, not a whole
            # Profile: writing the row back would revert anything edited while
            # the fingerprint above was being resolved, and would bump a version
            # a concurrent editor is holding. Starting a browser is not an edit.
            profile.last_used = datetime.now()
            profile.updated_at = profile.last_used
            await self.storage.set_launch_pin(
                profile_id, profile.fingerprint, profile.last_used, sticky_port=profile.sticky_port
            )

            await self.storage.log_usage(
                UsageStats(
                    profile_id=profile_id, action="launch_browser", details={"headless": headless}
                )
            )

            # After the write on purpose: this only touches the launch options, so it
            # cannot clobber the row, and it is the first await that is allowed to run
            # between reading the profile and saving it.
            await proxy_check.fill_what_geoip_would_have(profile.effective_proxy(), options)

            # Route through a loopback proxy we control, so the upstream can
            # be switched off and back on while the browser runs. Playwright
            # sets Firefox's proxy below the WebExtension layer, so nothing
            # inside the browser can do this — both proxy.settings and
            # proxy.onRequest were measured against a live page and neither
            # could override it. Giving Playwright a local address instead
            # moves the decision somewhere we can still reach.
            #
            # Credentials stop at this process as a side effect: the browser
            # is handed a loopback address with no auth on it.
            upstream = local_proxy.upstream_from_config(profile.effective_proxy())
            if upstream is not None:
                port = await self.local_proxies.start(
                    profile_id, upstream, paused=bool(profile.proxy_paused)
                )
                options["proxy"] = {"server": f"http://127.0.0.1:{port}"}
                # The relay owns the paused/active decision now, so the
                # "turn the proxy off" prefs that to_camoufox_launch_options
                # adds for a paused profile have to go: leaving them would
                # bypass the relay entirely and resuming would do nothing.
                prefs = options.get("firefox_user_prefs")
                if prefs:
                    for key in list(prefs):
                        if key.startswith("network.proxy."):
                            del prefs[key]
                    if not prefs:
                        options.pop("firefox_user_prefs", None)
                logger.info(
                    f"Routing {profile_id} through local proxy 127.0.0.1:{port} "
                    f"({'paused' if profile.proxy_paused else 'upstream'})"
                )
            elif profile.proxy is not None and not profile.proxy_paused:
                # SOCKS (or an unparseable server): hand it to Playwright as
                # before. Everything works except flipping it while running.
                logger.info(
                    f"{profile_id} uses a proxy the local relay cannot carry "
                    "(SOCKS?); live pause will not be available"
                )

            # Attach the proxy-toggle WebExtension. Its button now just calls
            # the manager's toggle endpoint, which flips the local proxy.
            if profile.proxy is not None:
                ext_dir = _prepare_proxy_toggle_extension(profile)
                if ext_dir:
                    addons = list(options.get("addons") or [])
                    addons.append(ext_dir)
                    options["addons"] = addons
                    logger.info(
                        f"proxy-toggle extension attached for {profile_id}: {ext_dir}"
                    )
                else:
                    logger.warning(
                        f"proxy-toggle extension NOT attached for {profile_id} "
                        "(template missing or deploy failed — see earlier warning)"
                    )

            # The relaunch button. Unconditional, unlike the proxy toggle: a
            # profile with no proxy still benefits from closing and reopening in
            # one click, and the launch it goes through is what redraws the
            # machine and wipes the data when the profile asks for those.
            relaunch_dir = _prepare_relaunch_extension(profile)
            if relaunch_dir:
                addons = list(options.get("addons") or [])
                addons.append(relaunch_dir)
                options["addons"] = addons
                logger.info(f"relaunch extension attached for {profile_id}: {relaunch_dir}")
            else:
                logger.warning(
                    f"relaunch extension NOT attached for {profile_id} "
                    "(template missing or deploy failed — see earlier warning)"
                )

            # Last, because it has to see every addon: the proxy toggle above,
            # the relaunch button, Dark Reader from to_camoufox_launch_options,
            # and anything else that got attached. Without it their buttons sit
            # behind the puzzle piece, which for these two reads as a feature
            # that did not load.
            from camoufox_pm.core.toolbar import with_pinned_addons

            with_pinned_addons(options)

            session = await self.browser_sessions.launch(
                profile_id, options, on_exit=self._on_browser_exit
            )
            if profile.startup_url:
                # Fire and forget. The browser is already usable, and a slow
                # site -- or a proxy that is answering slowly today -- must not
                # hold up the response that tells the UI the launch worked.
                asyncio.create_task(
                    self._open_startup_url(profile_id, session, profile.startup_url)
                )
        except (Exception, asyncio.CancelledError):
            # CancelledError is a BaseException, not an Exception: an HTTP client
            # that disconnects mid-launch cancels this coroutine, and a lease must
            # never outlive a launch that produced no browser. Re-raised below, as
            # cancellation semantics require.
            #
            # Guarded on is_live because the lease is keyed by a process-wide
            # holder id: a second concurrent launch of the same profile holds the
            # very same lease, so releasing on this one's failure would unlock the
            # other one's live browser. Only a failure that leaves nothing running
            # may hand the lease back.
            if not self.browser_sessions.is_live(profile_id):
                await self._release_lease_quietly(profile_id)
            raise
        return {
            "status": "launched",
            "profile_id": profile_id,
            "message": "Browser launched successfully",
            "process_id": session.process_id,
            "camoufox_options": {"process_id": session.process_id, "options": options},
        }

    async def _open_startup_url(self, profile_id: str, session: Any, url: str) -> None:
        """Point the first tab at the profile's startup URL.

        Firefox's own homepage preference does not work here: Playwright opens
        about:blank regardless, because it drives startup below the layer prefs
        act on -- measured, not assumed. Navigating the page it opened is the
        way that does work.

        Every failure is swallowed deliberately. The browser has launched; a
        site that is down, a proxy that is refusing, or a window the user closed
        in the first second are all ordinary, and none of them is a reason to
        report the launch as failed after the fact.
        """
        try:
            context = session.camoufox
            browser = getattr(context, "browser", None) or context
            pages = getattr(browser, "pages", None)
            page = pages[0] if pages else await browser.new_page()
            # "commit" returns as soon as the response starts arriving rather
            # than when the page finishes loading, so a heavy page does not keep
            # this task alive long after the tab is already showing it.
            await page.goto(url, wait_until="commit", timeout=30000)
            logger.info(f"Opened startup URL for {profile_id}: {url}")
        except Exception as exc:  # noqa: BLE001 - never escalate past the launch
            logger.warning(f"Could not open the startup URL for {profile_id}: {exc}")

    async def set_startup_url(self, profile_id: str, url: str | None) -> Profile:
        """Set or clear the page a profile opens on launch.

        Validated here rather than at the edge so the same rules apply to the
        API, a script and an import. Takes effect on the next launch.
        """
        profile = await self.get_profile(profile_id)
        if not profile:
            raise ValueError(f"Profile with ID {profile_id} not found")

        cleaned = normalise_startup_url(url)
        if profile.startup_url == cleaned:
            return profile  # no-op, no bump

        profile.startup_url = cleaned
        profile.updated_at = datetime.now()
        await self.storage.update_profile(profile, expected_row_version=profile.row_version)

        await self.storage.log_usage(
            UsageStats(
                profile_id=profile_id,
                action="startup_url_set" if cleaned else "startup_url_cleared",
            )
        )
        logger.info(
            f"Startup URL {'set to ' + cleaned if cleaned else 'cleared'} for {profile_id}"
        )
        return profile

    async def _wipe_if_asked(
        self, profile_id: str, *, attempts: int = 4, delay: float = 0.5
    ) -> bool:
        """Wipe a profile's data when it asked for that, or when one is owed.

        The one implementation of the auto-wipe, called from every route a
        browser can leave by: ``close_browser``, ``close_all_browsers`` (the
        manager's own shutdown and ``/system/restart`` go through it) and
        ``_on_browser_exit`` (the window's X, a crash, the process watchdog).
        Those are three separate paths -- ``close()`` pops the session before
        terminating it, so a later ``_handle_exit`` returns early and never
        reaches ``on_exit`` -- and a hook in only one of them would skip two.

        ``wipe_pending`` is set *before* the first attempt and cleared only
        once the directory is gone, so a process that dies mid-wipe leaves the
        mark standing without anything having to write it on the way out.

        Retries because on Windows a file is routinely still locked for a
        moment after Firefox exits, and ``clear_profile_data`` deliberately
        does not ignore errors. When the retries run out the mark stays and the
        caller is told: the next launch finishes the job before opening, so the
        wipe is owed rather than lost.

        Returns True when nothing was owed or the wipe completed.
        """
        profile = await self.get_profile(profile_id)
        if not profile:
            return True
        if not (profile.clear_data_on_close or profile.wipe_pending):
            return True

        try:
            await self.storage.set_wipe_pending(profile_id, True)
        except Exception as exc:  # noqa: BLE001 - teardown must not break
            logger.warning(f"Could not mark a pending wipe on {profile_id}: {exc}")

        last: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                await self.clear_profile_data(profile_id)
                await self.storage.set_wipe_pending(profile_id, False)
                logger.info(f"Wiped {profile_id} on close")
                return True
            except Exception as exc:  # noqa: BLE001 - every failure path is a retry
                last = exc
                if attempt < attempts:
                    await asyncio.sleep(delay)

        logger.warning(
            f"Could not wipe {profile_id} after {attempts} attempts: {last}. "
            "The wipe stays pending and the next launch will finish it."
        )
        return False

    async def relaunch_profile(self, profile_id: str) -> dict[str, Any]:
        """Close a profile's browser and open it again, obeying its settings.

        No new proxy or fingerprint logic: ``launch_browser`` already draws the
        sticky port and resolves the machine from ``fingerprint_mode`` on every
        launch, so going through it is what makes a relaunch a genuinely new
        session rather than a cosmetic restart. The wipe is not done here
        either -- ``close_browser`` does it through the shared step -- so the
        button obeys the checkbox by construction and no wipe can race a launch.

        What can be checked is checked *before* closing: closing in order to
        then discover the browser cannot open loses the user's window for
        nothing. What fails after the close is logged, because by then the
        browser that could have shown it is gone.
        """
        profile = await self.get_profile(profile_id)
        if not profile:
            raise ValueError(f"Profile with ID {profile_id} not found")

        lease = await self.storage.get_lease(profile_id)
        if lease is not None and lease[0] not in (None, self.lease_holder):
            if not lease_expired(lease[1]):
                raise ProfileLocked(profile_id, lease[0])

        # Imported here rather than at module scope, the way scripts/prelaunch.py
        # does it. A build that is absent means the launch after the close would
        # fail, so the close must not happen. Not being able to *check* is a
        # different thing: let the launch try and report its own error instead
        # of refusing over a question we could not ask.
        try:
            from camoucat.multiversion import get_active_path

            no_build = get_active_path() is None
        except Exception as exc:  # noqa: BLE001 - an unanswerable check is not a refusal
            logger.warning(f"Could not check for an installed browser build: {exc}")
            no_build = False
        if no_build:
            raise ValueError(
                "No usable browser build is installed, so this profile could not be "
                "reopened. Nothing was closed. Run `camoucat fetch` and try again."
            )

        await self.close_browser(profile_id)
        result = await self.launch_browser(profile_id)
        await self.storage.log_usage(UsageStats(profile_id=profile_id, action="relaunch"))
        return result

    async def _on_browser_exit(self, profile_id: str) -> None:
        """Record usage when a browser exits on its own (e.g. the user closes it)."""
        try:
            await self.local_proxies.stop(profile_id)
        except Exception as exc:  # noqa: BLE001 - teardown must not break
            logger.warning(f"Failed to stop the local proxy for {profile_id}: {exc}")
        try:
            await self.storage.log_usage(
                UsageStats(profile_id=profile_id, action="close_browser", details={"forced": False})
            )
        except Exception as exc:  # noqa: BLE001 - logging must never break teardown
            logger.warning(f"Failed to log browser exit for {profile_id}: {exc}")
        try:
            await self._wipe_if_asked(profile_id)
        except Exception as exc:  # noqa: BLE001 - teardown must not break
            logger.warning(f"Auto-wipe failed for {profile_id}: {exc}")

    async def close_browser(self, profile_id: str) -> dict[str, Any]:
        """Close the browser running for a profile, and hand its lease back."""
        await self.local_proxies.stop(profile_id)
        closed = await self.browser_sessions.close_and_release(profile_id)
        if not closed:
            return {
                "status": "not_running",
                "profile_id": profile_id,
                "message": "Browser is not running for this profile",
            }
        await self.storage.log_usage(
            UsageStats(profile_id=profile_id, action="close_browser", details={"forced": True})
        )
        # close_and_release does not go through _handle_exit, so on_exit never
        # fires on this path: the wipe has to be asked for here as well.
        await self._wipe_if_asked(profile_id)
        return {
            "status": "closed",
            "profile_id": profile_id,
            "message": "Browser closed successfully",
        }

    async def get_active_browsers(self) -> list[dict[str, Any]]:
        """Return summaries of the browsers currently running."""
        return self.browser_sessions.list_active()

    async def close_all_browsers(self) -> dict[str, Any]:
        """Close every active browser.

        The ids are taken before closing because ``close_all`` answers with a
        count and empties ``active_sessions`` on the way, so afterwards there is
        nothing left to say which profiles these were. The wipe runs per profile
        for the same reason it runs in ``close_browser``: this path reaches
        ``close_and_release`` directly and never fires ``on_exit``, and the
        manager's own shutdown and ``/system/restart`` both come through here.
        """
        profile_ids = list(self.browser_sessions.active_sessions.keys())
        count = await self.browser_sessions.close_all()
        for profile_id in profile_ids:
            try:
                await self._wipe_if_asked(profile_id)
            except Exception as exc:  # noqa: BLE001 - one profile must not stop the rest
                logger.warning(f"Auto-wipe failed for {profile_id}: {exc}")
        return {
            "status": "completed",
            "closed_count": count,
            "errors": [],
            "message": f"Closed {count} browsers",
        }

    async def _release_lease_quietly(self, profile_id: str) -> None:
        """Release a lease without letting the release's own failure surface.

        Called on paths that are already handling an error, where a second
        exception would replace the first and hide what actually went wrong.
        """
        try:
            await self.storage.release_lease(profile_id, self.lease_holder)
        except Exception as exc:  # noqa: BLE001 - never mask the original failure
            logger.warning(f"Failed to release the lease on {profile_id}: {exc}")

    async def release_all_leases(self) -> None:
        """Hand back every lease this process holds â€” the exit counterpart to launch.

        Without it a clean shutdown leaves leases standing for their full TTL,
        locking this instance's profiles against the whole fleet, including
        against itself after a restart. Guarded on the holder id, so another
        instance's lease is never touched, and it never raises: one stuck
        profile must not keep the rest locked.
        """
        try:
            holders = await self.storage.get_lease_holders()
        except Exception as exc:  # noqa: BLE001 - shutdown must not raise
            logger.warning(f"Could not enumerate leases to release on shutdown: {exc}")
            return
        for entry in holders:
            if entry.get("locked_by") != self.lease_holder:
                continue
            # A browser still up owns its lease: releasing it here would let
            # another instance take an identity this process is still driving.
            if self.browser_sessions.is_live(entry["id"]):
                continue
            await self._release_lease_quietly(entry["id"])


# --- Proxy-toggle WebExtension ---------------------------------------------
#
# Deploys a per-launch copy of the proxy-toggle extension into the profile's
# user_data_dir, with a config.json carrying the profile's id and current
# proxy_paused flag. The copy exists so that two browsers running at once
# cannot step on each other's config.json; it is replaced every launch and
# does not survive a `clear_profile_data` (which is fine — the next launch
# just rebuilds it).

def _bundled_extension_dir() -> Path | None:
    """Find the template directory of the proxy-toggle extension.

    An env var wins, then the per-install copy inside the package.
    """
    override = os.environ.get("CPM_PROXY_TOGGLE_EXT_DIR")
    if override and Path(override).is_dir():
        return Path(override)
    guess = Path(__file__).resolve().parent.parent / "_bundled_ext" / "proxy-toggle"
    return guess if guess.is_dir() else None


def _relaunch_extension_dir() -> Path | None:
    """Find the template directory of the relaunch extension.

    An env var wins, then the per-install copy inside the package -- the same
    order as the proxy toggle's, so an override behaves the same for both.
    """
    override = os.environ.get("CPM_RELAUNCH_EXT_DIR")
    if override and Path(override).is_dir():
        return Path(override)
    guess = Path(__file__).resolve().parent.parent / "_bundled_ext" / "relaunch"
    return guess if guess.is_dir() else None


def _prepare_relaunch_extension(profile) -> str | None:
    """Copy the relaunch extension into the profile and inject its config.

    Same shape as the proxy toggle's, including the absolute path: Camoufox
    passes it through an env var the browser process reads, and that process
    does not inherit the launcher's CWD.

    The config carries no profile state beyond the id. The button asks the
    manager to relaunch and the manager reads the profile itself, so a stale
    copy of a setting cannot reach the browser.
    """
    template = _relaunch_extension_dir()
    if template is None:
        logger.warning("relaunch template not found in package; skipping")
        return None
    storage = Path(profile.get_storage_path()).resolve()
    storage.mkdir(parents=True, exist_ok=True)
    dst = (storage / "_relaunch_ext").resolve()
    try:
        if dst.exists():
            shutil.rmtree(dst, ignore_errors=True)
        shutil.copytree(template, dst)
        cfg = {
            "profile_id": profile.id,
            "manager_url": os.environ.get("CPM_MANAGER_URL", "http://127.0.0.1:8000"),
        }
        (dst / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        return str(dst)
    except Exception as exc:  # noqa: BLE001 - never block a launch over this
        logger.warning(f"Could not deploy relaunch extension: {exc}")
        return None


def _prepare_proxy_toggle_extension(profile) -> str | None:
    """Copy the extension template into the profile and inject its config.

    Returns an ABSOLUTE path to pass as a Camoufox addon, or None if the
    template is not deployed (apply_patch.ps1 skipped, or dev install).

    Absolute is deliberate: Camoufox serializes the path through an env var
    the browser process reads, and that process does not inherit the
    launcher's CWD, so a relative path like "data/profiles/..." silently
    resolves to the browser's own working directory and finds no manifest.
    """
    template = _bundled_extension_dir()
    if template is None:
        logger.warning("proxy-toggle template not found in package; skipping")
        return None
    storage = Path(profile.get_storage_path()).resolve()
    storage.mkdir(parents=True, exist_ok=True)
    dst = (storage / "_proxy_toggle_ext").resolve()
    try:
        if dst.exists():
            shutil.rmtree(dst, ignore_errors=True)
        shutil.copytree(template, dst)
        cfg = {
            "profile_id": profile.id,
            "manager_url": os.environ.get("CPM_MANAGER_URL", "http://127.0.0.1:8000"),
            "proxy_paused": bool(getattr(profile, "proxy_paused", False)),
        }
        (dst / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        return str(dst)
    except Exception as exc:  # noqa: BLE001 - never block a launch over this
        logger.warning(f"Could not deploy proxy-toggle extension: {exc}")
        return None
