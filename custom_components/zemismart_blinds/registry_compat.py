"""Device registry calls that differ across the supported Home Assistant range.

Since 2026.8 a device belongs to exactly one config entry and one subentry. The
global identifier lookup and the per-entry subentry map are deprecated there, and
clearing a subentry REMOVES its device instead of unlinking it. That would take the
device_id automations target with it, so a device has to be moved off first.
Releases before 2026.8 only have the older calls.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from homeassistant.helpers.device_registry import DeviceEntry, DeviceRegistry


def _single_owner(registry: DeviceRegistry) -> bool:
    """Tell whether this Home Assistant gives a device one entry and one subentry."""
    return hasattr(registry, "async_get_device_by_identifier")


def get_entry_device(
    registry: DeviceRegistry,
    identifier: tuple[str, str],
    entry_id: str,
) -> DeviceEntry | None:
    """Return the device with this identifier, scoped to the entry where possible."""
    if _single_owner(registry):
        return registry.async_get_device_by_identifier(identifier, entry_id)
    return registry.async_get_device(identifiers={identifier})


def device_subentry_ids(
    registry: DeviceRegistry,
    device: DeviceEntry,
    entry_id: str,
) -> set[str]:
    """Return the entry's subentries this device is still linked to."""
    linked = (
        {device.config_subentry_id}
        if _single_owner(registry)
        else device.config_entries_subentries.get(entry_id, set())
    )
    return {subentry_id for subentry_id in linked if subentry_id is not None}


def unlink_device_subentry(
    registry: DeviceRegistry,
    device: DeviceEntry,
    entry_id: str,
    subentry_id: str,
) -> None:
    """Move a device from a subentry to its entry, keeping the device_id."""
    if _single_owner(registry):
        registry.async_update_device(device.id, new_config_subentry_id=None)
    else:
        registry.async_clear_config_subentry(entry_id, subentry_id)
