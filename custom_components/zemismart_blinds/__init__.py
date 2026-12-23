"""Set up the Zemismart Blinds Home Assistant integration."""

from __future__ import annotations

import functools
import json
import logging
import secrets
from collections.abc import Mapping
from datetime import timedelta
from typing import TYPE_CHECKING, Final, cast

import voluptuous as vol
from homeassistant.core import callback
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers.event import async_track_time_interval

from .air import AirMode
from .bridge_registry import BridgeRegistry
from .codec import (
    _ACTION_COMMAND_HIGH,
    CommandBases,
    group_offset,
    synthesize_bases,
)
from .config_models import RemoteConfig
from .const import (
    ATTR_BRIDGE,
    ATTR_RAW,
    ATTR_REPEATS,
    CONF_AIR_ARBITRATION_MODE,
    CONF_BASE_DOWN,
    CONF_BASE_STOP,
    CONF_BASE_TRAILER,
    CONF_BASE_UP,
    CONF_CHANNELS,
    CONF_COVER_ID,
    CONF_COVERS,
    CONF_NAME,
    CONF_PREFIX,
    CONF_REMOTE_ID,
    DEFAULT_REPEATS,
    DOMAIN,
    MQTT_AVAILABILITY_TOPIC,
    MQTT_INFO_TOPIC,
    MQTT_ROOT,
    MQTT_RX_TOPIC,
    MQTT_STATUS_TOPIC,
    SERVICE_NEW_VIRTUAL_REMOTE,
    SERVICE_RESET_COMMAND_EVIDENCE,
    SERVICE_SEND_RAW,
)
from .registry_compat import device_subentry_ids, get_entry_device, unlink_device_subentry

if TYPE_CHECKING:
    from datetime import datetime

    from homeassistant.components.mqtt.models import ReceiveMessage
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse
    from homeassistant.helpers.typing import ConfigType

    from .transport import DomainRuntime, RemoteRuntime

    type ZemismartConfigEntry = ConfigEntry[RemoteRuntime]


_LOGGER = logging.getLogger(__name__)
_AIR_MODE_DATA_KEY = f"{DOMAIN}_air_arbitration_mode"
# Frequent enough that a held capture is classified while its heard_at is
# still meaningful, rare enough to be free: with nothing expired the sweep
# is a few empty scans.
MAINTENANCE_INTERVAL: Final = timedelta(seconds=15)
CONFIG_SCHEMA = vol.Schema(
    {
        vol.Optional(DOMAIN): vol.Schema(
            {
                vol.Optional(
                    CONF_AIR_ARBITRATION_MODE,
                    default=AirMode.ENFORCE.value,
                ): vol.In(tuple(mode.value for mode in AirMode)),
            }
        )
    },
    extra=vol.ALLOW_EXTRA,
)


def _bridge_id(topic: str, leaf: str) -> str | None:
    """Extract a bridge id from a <MQTT_ROOT>/<bridge>/<leaf> topic."""
    parts = topic.split("/")
    if len(parts) != 3 or parts[0] != MQTT_ROOT or parts[2] != leaf:
        return None
    return parts[1] or None


def _payload_text(payload: str | bytes | bytearray) -> str:
    """Normalize an MQTT payload received with or without text decoding."""
    return payload.decode() if isinstance(payload, bytes | bytearray) else payload


# The four MQTT handlers are @callback functions subscribed via
# functools.partial: HA's MQTT client infers the job type from the callable
# (unwrapping partials), and a plain lambda would be classified as an
# executor job — mutating the hub's asyncio futures from a worker thread.


@callback
def _handle_availability(runtime: DomainRuntime, message: ReceiveMessage) -> None:
    """Apply a retained bridge availability message."""
    try:
        payload = _payload_text(message.payload)
    except UnicodeDecodeError:
        return
    if bridge_id := _bridge_id(message.topic, "availability"):
        runtime.hub.registry.update_availability(
            bridge_id,
            payload,
        )
        runtime.hub.notify_bridge_change()


@callback
def _handle_info(runtime: DomainRuntime, message: ReceiveMessage) -> None:
    """Apply retained bridge area/default metadata."""
    bridge_id = _bridge_id(message.topic, "info")
    if bridge_id is None:
        return
    try:
        text = _payload_text(message.payload)
    except UnicodeDecodeError:
        return
    if not text.strip():
        # Retained-topic deletion: clear the stale area/default metadata.
        runtime.hub.registry.update_info(bridge_id, {})
        runtime.hub.notify_bridge_change()
        return
    try:
        decoded: object = json.loads(text)
    except json.JSONDecodeError:
        return
    if isinstance(decoded, Mapping):
        info = {str(key): value for key, value in decoded.items()}
        runtime.hub.registry.update_info(bridge_id, info)
        runtime.hub.notify_bridge_change()


@callback
def _handle_status(runtime: DomainRuntime, message: ReceiveMessage) -> None:
    """Apply only live, correlated bridge lifecycle statuses."""
    if message.retain:
        return
    bridge_id = _bridge_id(message.topic, "status")
    if bridge_id is not None:
        runtime.hub.handle_status(bridge_id, message.payload)


@callback
def _handle_rx(runtime: DomainRuntime, message: ReceiveMessage) -> None:
    """Forward one live, well-formed bridge capture to the RX consumer."""
    if message.retain:
        return
    bridge_id = _bridge_id(message.topic, "rx")
    if bridge_id is None:
        return
    # Two single-exception blocks, like _handle_info above, rather than one
    # multi-exception clause: the bare PEP 758 form the formatter normalizes to
    # is a SyntaxError below Python 3.14, so a manual (non-HACS) install onto
    # an older core would fail at import with no version message, and
    # manifest.json has no version floor to prevent that.
    try:
        text = _payload_text(message.payload)
    except UnicodeDecodeError:
        return
    try:
        decoded: object = json.loads(text)
    except json.JSONDecodeError:
        return
    if not isinstance(decoded, Mapping):
        return
    payload = {str(key): value for key, value in decoded.items()}
    runtime.hub.handle_rx(bridge_id, payload)


@callback
def _handle_maintenance(runtime: DomainRuntime, _now: datetime) -> None:
    """Drive the hub's periodic RX maintenance from HA's clock."""
    runtime.hub.maintain()


def _create_domain_runtime(hass: HomeAssistant) -> DomainRuntime:
    """Construct the shared runtime synchronously before any setup await."""
    from homeassistant.components import mqtt

    from .transport import DomainRuntime, ZemismartHub

    async def async_publish(topic: str, payload: str) -> None:
        await mqtt.async_publish(hass, topic, payload, qos=1, retain=False)

    return DomainRuntime(
        hub=ZemismartHub(
            BridgeRegistry(),
            async_publish,
            air_mode=cast("AirMode", hass.data.get(_AIR_MODE_DATA_KEY, AirMode.ENFORCE)),
        ),
        unsubscribers=[],
    )


async def _async_initialize_domain_runtime(
    hass: HomeAssistant,
    runtime: DomainRuntime,
) -> None:
    """Install the four shared subscriptions and services exactly once."""
    from homeassistant.components import mqtt
    from homeassistant.exceptions import ConfigEntryNotReady

    # The MQTT integration being loaded does not mean its client is ready to
    # accept subscriptions on cold startup; HA requires MQTT-dependent
    # integrations to wait before subscribing.
    if not await mqtt.async_wait_for_mqtt_client(hass):
        msg = "MQTT client is not available"
        raise ConfigEntryNotReady(msg)

    subscriptions = (
        (MQTT_AVAILABILITY_TOPIC, functools.partial(_handle_availability, runtime)),
        (MQTT_INFO_TOPIC, functools.partial(_handle_info, runtime)),
        (MQTT_STATUS_TOPIC, functools.partial(_handle_status, runtime)),
        (MQTT_RX_TOPIC, functools.partial(_handle_rx, runtime)),
    )
    try:
        for topic, handler in subscriptions:
            runtime.unsubscribers.append(await mqtt.async_subscribe(hass, topic, handler, qos=1))
        # The RX consumer's TTL sweep otherwise runs ONLY when a capture
        # arrives or a command resumes its holds, so a held capture whose
        # command never resumes waits for unrelated RF traffic before it is
        # classified -- and is then dispatched with an arbitrarily old
        # heard_at. In a quiet house that is hours (#42). The consumer stays
        # deliberately loop-free with an injected clock, so the timer lives
        # here, in the HA layer, and is released with the subscriptions.
        runtime.unsubscribers.append(
            async_track_time_interval(
                hass,
                functools.partial(_handle_maintenance, runtime),
                MAINTENANCE_INTERVAL,
            )
        )
    except BaseException:
        _clear_domain_registrations(hass, runtime)
        raise
    runtime.initialized = True


def new_virtual_remote_identity(hass: HomeAssistant) -> tuple[int, int, CommandBases]:
    """Allocate an unused remote identity with a synthesized calibration.

    Shared by the ``new_virtual_remote`` service and the config flow's
    virtual-remote path so both produce identical, collision-checked
    identities. A virtual remote is never captured over the air, so any
    internally consistent calibration works — the motor learns whatever the
    virtual remote transmits during pairing.
    """
    used = _known_remote_pairs(hass)
    while True:
        pair = (0x5C0000 | secrets.randbelow(1 << 16), secrets.randbelow(1 << 8))
        if pair not in used:
            break
    return pair[0], pair[1], synthesize_bases(pair[1], secrets.randbelow(1 << 8))


def _known_remote_pairs(hass: HomeAssistant) -> set[tuple[int, int]]:
    """Return remote identities already stored in config entries."""
    from .models import parse_hex

    pairs: set[tuple[int, int]] = set()
    for entry in hass.config_entries.async_entries(DOMAIN):
        try:
            pairs.add(
                (
                    parse_hex(entry.data.get(CONF_PREFIX), CONF_PREFIX, 24),
                    parse_hex(entry.data.get(CONF_REMOTE_ID), CONF_REMOTE_ID, 8),
                )
            )
        except ValueError:
            continue
    return pairs


def _whole_repeats(value: object) -> int:
    """Reject fractional service repeats instead of truncating them."""
    from .models import whole_number

    return whole_number(value, ATTR_REPEATS)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register domain services for the lifetime of the integration."""
    domain_config = config.get(DOMAIN)
    raw_mode = (
        domain_config.get(CONF_AIR_ARBITRATION_MODE, AirMode.ENFORCE.value)
        if isinstance(domain_config, Mapping)
        else AirMode.ENFORCE.value
    )
    hass.data[_AIR_MODE_DATA_KEY] = AirMode(str(raw_mode))
    from homeassistant.core import SupportsResponse
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers.service import async_register_admin_service

    async def async_send_raw(call: ServiceCall) -> None:
        runtime = cast("DomainRuntime | None", hass.data.get(DOMAIN))
        if runtime is None or not runtime.initialized:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="no_runtime_loaded",
            )
        try:
            await runtime.hub.async_send_raw(
                str(call.data[ATTR_BRIDGE]),
                str(call.data[ATTR_RAW]),
                int(call.data[ATTR_REPEATS]),
            )
        # Frame validation, routing, rejection, and timeout errors are
        # user-actionable service failures, not tracebacks. The two classes are
        # split HERE because the hub's own exceptions carry no translation keys,
        # so this boundary is the last place that still knows which kind of
        # failure it was.
        #
        # The detail is LOGGED, not interpolated. Being an admin-only debug
        # service does not make an English sentence inside a translated message
        # acceptable -- the placeholder is still rendered to whatever locale the
        # user runs, and #37 applies to every raise site, not just the pretty
        # ones. The admin who needs the exact rejection has it one line away in
        # the log, which is also where it is useful across repeated attempts.
        except ValueError as exc:
            _LOGGER.warning("send_raw rejected the frame: %s", exc)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="send_raw_invalid_frame",
            ) from exc
        except RuntimeError as exc:
            _LOGGER.warning("send_raw could not transmit: %s", exc)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="send_raw_transport_failed",
            ) from exc

    async def async_new_virtual_remote(_call: ServiceCall) -> ServiceResponse:
        prefix, remote_id, bases = new_virtual_remote_identity(hass)
        # Returning the UP base lets the config flow's manual path accept
        # this identity directly (prefix + remote id + UP calibration base).
        return {
            CONF_PREFIX: f"0x{prefix:06x}",
            CONF_REMOTE_ID: f"0x{remote_id:02x}",
            CONF_BASE_UP: f"0x{bases.up:04x}",
            CONF_BASE_DOWN: f"0x{bases.down:04x}",
            CONF_BASE_STOP: f"0x{bases.stop:04x}",
        }

    async def async_reset_command_evidence(_call: ServiceCall) -> None:
        runtime = cast("DomainRuntime | None", hass.data.get(DOMAIN))
        if runtime is None or not runtime.initialized:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="no_runtime_loaded",
            )
        # Diagnostic bookkeeping only: no MQTT, no RF, no cover state.
        runtime.hub.command_evidence.reset()

    # send_raw can physically operate ANY blind reachable from any bridge:
    # admin-only, like other raw hardware escape hatches.
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_SEND_RAW,
        async_send_raw,
        schema=vol.Schema(
            {
                vol.Required(ATTR_BRIDGE): str,
                vol.Required(ATTR_RAW): str,
                vol.Optional(ATTR_REPEATS, default=DEFAULT_REPEATS): vol.All(
                    _whole_repeats,
                    vol.Range(min=1, max=20),
                ),
            }
        ),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_NEW_VIRTUAL_REMOTE,
        async_new_virtual_remote,
        schema=vol.Schema({}),
        supports_response=SupportsResponse.ONLY,
    )
    # Admin-only like send_raw: discarding the soak window is an operator act.
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_RESET_COMMAND_EVIDENCE,
        async_reset_command_evidence,
        schema=vol.Schema({}),
    )
    return True


async def _async_entry_updated(hass: HomeAssistant, entry: ZemismartConfigEntry) -> None:
    """Reload once for any entry-data mutation.

    The sole reload scheduler: every flow terminator uses non-reloading
    update helpers, so each mutation produces exactly one reload.
    """
    hass.config_entries.async_schedule_reload(entry.entry_id)


# The fixed per-action opcode bytes of the codec's empirical table, used ONLY
# to break a migration ambiguity that at most one real remote per straddle can
# resolve. Never used to refuse an untabled remote: #26 proved remotes outside
# the table exist and work. Derived, not copied, so a future table correction
# cannot leave the migration voting for a stale byte.
_MIGRATION_TABLED_OPCODES: Final[dict[str, int]] = {
    CONF_BASE_UP: _ACTION_COMMAND_HIGH["UP"],
    CONF_BASE_DOWN: _ACTION_COMMAND_HIGH["DOWN"],
    CONF_BASE_STOP: _ACTION_COMMAND_HIGH["STOP"],
}


def _renormalized_base_field(
    base: int,
    remote_id: int,
    references: tuple[tuple[int, ...], ...],
    tabled_opcode: int | None,
) -> int | None:
    """Re-derive one stored v2 base under the fixed-opcode command model.

    The v2 command formula carried a low-byte overflow into the opcode high
    byte; the OEM provably does not (PROTOCOL.md, live-validated 2026-08-06).
    Evaluating the legacy formula at a configured channel set and re-recovering
    the base under the corrected formula keeps the frames the entry was
    validated on byte-identical: the low byte round-trips unchanged, and the
    high byte becomes the opcode the legacy formula put on air for that set.

    Every configured cover's channel set is a candidate reference, because the
    capture the base was measured from could have used any of them and cover
    ORDER carries no evidence. When all candidates agree — every remote whose
    carries are uniform across its configured sets — the choice is exact, and
    it preserves what the motor experienced even for opcodes outside the table
    (an untabled #26 remote, or a virtual remote whose motor learned this
    integration's own legacy frames during pairing). When they disagree, the
    entry is a carry-straddle: the legacy formula provably transmitted a wrong
    opcode on one side, so at most one candidate is real, and the one carrying
    the action's tabled opcode byte is the 10-of-11 prior. Returns None when
    candidates disagree and no tabled opcode can break the tie (the OEM
    trailer has no table entry; an untabled straddle has no tabled candidate).
    """
    candidates = {
        ((base + remote_id - group_offset(reference)) & 0xFF00) | (base & 0xFF)
        for reference in references
    }
    if len(candidates) == 1:
        return candidates.pop()
    tabled = [value for value in candidates if value >> 8 == tabled_opcode]
    if len(tabled) != 1:
        return None
    return tabled[0]


def _renormalize_v2_bases(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate one v2 entry's command bases to the corrected protocol model.

    This never refuses the migration: a v1 entry's subentry folding has
    already committed by the time this runs, and a refused migration strands
    the entry in MIGRATION_ERROR where no flow can repair it. A value this
    step cannot parse is left byte-identical instead — setup reads every field
    through the same width-validated parsers and surfaces its own actionable
    error for it. Only genuine renormalization ambiguity changes behavior, and
    each such resolution is logged.
    """
    from .config_models import parse_channels, parse_hex

    data = dict(entry.data)
    try:
        remote_id = parse_hex(data.get(CONF_REMOTE_ID), CONF_REMOTE_ID, 8)
    except ValueError:
        _LOGGER.warning(
            "Config entry %s has no parseable remote id; storing its bases "
            "unchanged for setup to validate",
            entry.entry_id,
        )
        hass.config_entries.async_update_entry(entry, version=3)
        return True
    # Ordered dedup: the set of candidates is order-free, but the untabled
    # straddle fallback below deliberately preserves the FIRST cover's frames.
    references_list: list[tuple[int, ...]] = []
    for cover in data.get(CONF_COVERS, ()):
        try:
            channels = parse_channels(cover.get(CONF_CHANNELS))
        except ValueError:
            continue
        if channels not in references_list:
            references_list.append(channels)
    references = tuple(references_list) or ((1, 2, 3, 4, 5, 6),)
    for key in (CONF_BASE_UP, CONF_BASE_DOWN, CONF_BASE_STOP, CONF_BASE_TRAILER):
        value = data.get(key)
        if value in (None, ""):
            continue
        try:
            base = parse_hex(value, key, 16)
        except ValueError:
            _LOGGER.warning(
                "Config entry %s base %s=%r is not parseable; leaving it "
                "unchanged for setup to validate",
                entry.entry_id,
                key,
                value,
            )
            continue
        renormalized = _renormalized_base_field(
            base,
            remote_id,
            references,
            _MIGRATION_TABLED_OPCODES.get(key),
        )
        if renormalized is None and key == CONF_BASE_TRAILER:
            # An ambiguous OEM trailer has no tabled opcode to resolve it, and
            # a wrong trailer is worse than none: repeated action frames are
            # live-proven to work without one (PROTOCOL.md).
            _LOGGER.warning(
                "Config entry %s OEM trailer base %s straddles its covers' "
                "channel sets ambiguously; dropping the trailer",
                entry.entry_id,
                value,
            )
            data[key] = ""
            continue
        if renormalized is None:
            # An untabled carry-straddle: never observed in the field. Keep
            # the first configured cover's frames byte-identical and say so.
            fallback = _renormalized_base_field(base, remote_id, references[:1], None)
            _LOGGER.warning(
                "Config entry %s base %s=%r straddles its covers' channel sets "
                "with no tabled opcode to resolve it; preserving the frames of "
                "channels %s — recalibrate this remote if an action stopped "
                "responding",
                entry.entry_id,
                key,
                value,
                references[0],
            )
            renormalized = fallback
        if renormalized is not None:
            data[key] = f"{renormalized:04x}"
    hass.config_entries.async_update_entry(entry, data=data, version=3)
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate entry data: v1 folds cover subentries in, v2 renormalizes bases."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    # An explicit ladder, not `!= 1: return True`: a version this code has never
    # seen — a v4 entry written by a newer integration and then downgraded —
    # would otherwise report "migrated successfully" and load with data this
    # code cannot interpret. A downgrade is exactly when refusing cleanly
    # matters most.
    if entry.version > 3:
        _LOGGER.error(
            "Config entry version %s is newer than this integration supports; "
            "downgrade is not supported",
            entry.version,
        )
        return False
    if entry.version == 3:
        return True
    if entry.version not in (1, 2):
        return False
    if entry.version == 1 and CONF_CHANNELS not in entry.data:
        # Phase A: stage the covers list while subentries are still intact.
        if CONF_COVERS not in entry.data:
            covers = [
                {CONF_COVER_ID: subentry_id, CONF_NAME: subentry.title, **subentry.data}
                for subentry_id, subentry in entry.subentries.items()
                if subentry.subentry_type == "cover"
            ]
            hass.config_entries.async_update_entry(
                entry,
                data={**entry.data, CONF_COVERS: covers},
            )
        # Phase B: resumable cleanup driven by the STAGED list, never subentries.
        ent_reg = er.async_get(hass)
        dev_reg = dr.async_get(hass)
        for row in entry.data[CONF_COVERS]:
            cover_id = row[CONF_COVER_ID]
            for reg_entry in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
                if reg_entry.config_subentry_id == cover_id:
                    ent_reg.async_update_entity(
                        reg_entry.entity_id,
                        config_subentry_id=None,
                    )
            # Before the removal: since 2026.8 it deletes a device still linked.
            for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
                if cover_id in device_subentry_ids(dev_reg, device, entry.entry_id):
                    unlink_device_subentry(dev_reg, device, entry.entry_id, cover_id)
            if cover_id in entry.subentries:
                hass.config_entries.async_remove_subentry(entry, cover_id)
        # Phase C: commit.
        if entry.subentries:
            msg = f"unstaged subentries survived migration of {entry.entry_id}"
            raise ValueError(msg)
        hass.config_entries.async_update_entry(entry, version=2)
    # Shared v2 -> v3 tail. Legacy per-blind reference entries pass through
    # byte-identical: setup refuses them, so their bases are historical
    # reference data, never transmitted.
    if CONF_CHANNELS in entry.data:
        hass.config_entries.async_update_entry(entry, version=3)
        return True
    return _renormalize_v2_bases(hass, entry)


def _repair_v2_registry_skew(
    hass: HomeAssistant,
    entry: ZemismartConfigEntry,
) -> None:
    """Re-home registry rows left attached to removed v1 subentries."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    ent_reg = er.async_get(hass)
    for reg_entry in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        if reg_entry.config_subentry_id is not None:
            ent_reg.async_update_entity(
                reg_entry.entity_id,
                config_subentry_id=None,
            )

    dev_reg = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
        for stale_id in device_subentry_ids(dev_reg, device, entry.entry_id):
            unlink_device_subentry(dev_reg, device, entry.entry_id, stale_id)


def _ensure_remote_device(hass: HomeAssistant, entry: ZemismartConfigEntry) -> None:
    """Create the remote's device; every cover entity attaches to it.

    The configured area SEEDS a genuinely new device and nothing else: a user's
    later device-page override must survive reloads, re-keys and a full
    delete-and-re-add, so neither an existing nor a restored device is ever
    re-homed.
    """
    from homeassistant.helpers import area_registry as ar
    from homeassistant.helpers import device_registry as dr

    remote = entry.runtime_data.remote
    registry = dr.async_get(hass)
    identifier = (DOMAIN, remote.key)
    # Pre-0.5.2 devices were keyed on the ENTRY id, which is not durable: a
    # delete-and-re-add mints a new entry_id and therefore a whole new device,
    # silently breaking every automation targeting the old device_id while
    # entity_ids return intact. Re-identify the existing row IN PLACE so the
    # device_id itself — the thing automations actually target — survives.
    existing = get_entry_device(registry, identifier, entry.entry_id)
    if existing is None:
        legacy = get_entry_device(registry, (DOMAIN, entry.entry_id), entry.entry_id)
        if legacy is not None:
            registry.async_update_device(
                legacy.id,
                new_identifiers={identifier},
            )
    # Only HA can distinguish a new device from an orphan restored after entry
    # removal. Suggest an existing area by name so HA seeds new devices only.
    area = ar.async_get(hass).async_get_area(remote.area_id)
    registry.async_get_or_create(
        suggested_area=area.name if area is not None else None,
        config_entry_id=entry.entry_id,
        identifiers={identifier},
        manufacturer="Zemismart",
        model="RF433 remote",
        name=remote.name,
    )


def _prune_stale_cover_devices(hass: HomeAssistant, entry: ZemismartConfigEntry) -> None:
    """Drop per-cover child devices left behind by pre-0.3.1 layouts.

    Must run after platform setup: covers added this cycle have re-homed onto
    the remote's shared device by then. A cover SKIPPED this cycle (demotion
    guard) still keeps its registry row on the old child device, and removing
    that device would delete the row — so a device holding any entity
    registration is kept until its cover re-homes on a later reload.
    """
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
    remote_identifier = (DOMAIN, entry.runtime_data.remote.key)
    for device in dr.async_entries_for_config_entry(device_registry, entry.entry_id):
        # Both the durable key and the retired entry-id key protect the remote:
        # a prune racing ahead of _ensure_remote_device's re-identification
        # must not mistake the not-yet-re-keyed remote for a stale child.
        if (
            remote_identifier in device.identifiers
            or (DOMAIN, entry.entry_id) in device.identifiers
        ):
            continue
        if er.async_entries_for_device(entity_registry, device.id, include_disabled_entities=True):
            continue
        device_registry.async_remove_device(device.id)


def _clear_domain_registrations(hass: HomeAssistant, runtime: DomainRuntime) -> None:
    """Release registrations while leaving the runtime available for setup retry."""
    del hass
    for unsubscribe in runtime.unsubscribers:
        unsubscribe()
    runtime.unsubscribers.clear()
    runtime.initialized = False


def _cleanup_domain_runtime(hass: HomeAssistant, runtime: DomainRuntime) -> None:
    """Release the final shared runtime after every setup/unload user leaves."""
    _clear_domain_registrations(hass, runtime)
    runtime.hub.close()
    if hass.data.get(DOMAIN) is runtime:
        hass.data.pop(DOMAIN)


def _release_domain_runtime(hass: HomeAssistant, runtime: DomainRuntime) -> None:
    """Clean up now, or defer until pending bridge disarms resolve.

    A relearn's disarm retries deliberately outlive the flow's bounded wait;
    closing the hub with them pending would cancel the retries and leave the
    old identity's fail-safe STOP armed on the bridge. The runtime therefore
    stays adoptable in hass.data — the reload this flow triggered picks it up
    with its MQTT subscriptions intact (disarm acks arrive through them). If
    nothing adopts it, the last resolving disarm finishes the cleanup.
    """
    if not runtime.hub.has_pending_disarms:
        _cleanup_domain_runtime(hass, runtime)
        return

    def _finish() -> None:
        if runtime.loaded_entries or runtime.setup_users:
            return
        if hass.data.get(DOMAIN) is not runtime:
            return
        _cleanup_domain_runtime(hass, runtime)

    runtime.hub.set_disarm_idle_callback(_finish)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ZemismartConfigEntry,
) -> bool:
    """Set up one blind/group entry and the shared MQTT runtime."""
    from homeassistant.const import Platform

    from .transport import RemoteRuntime

    if CONF_CHANNELS in entry.data:
        # Rev 4: legacy per-blind entries are kept only as migration
        # reference data — they never load. See the deployment runbook.
        raise ConfigEntryError(
            translation_domain=DOMAIN,
            translation_key="legacy_entry_format",
        )
    if entry.version >= 2:
        _repair_v2_registry_skew(hass, entry)
    while True:
        candidate = _create_domain_runtime(hass)
        runtime = cast("DomainRuntime", hass.data.setdefault(DOMAIN, candidate))
        runtime.setup_users += 1
        failed = True
        retry = False
        try:
            async with runtime.lifecycle_lock:
                if hass.data.get(DOMAIN) is not runtime:
                    retry = True
                    continue
                if not runtime.initialized:
                    await _async_initialize_domain_runtime(hass, runtime)
                entry.runtime_data = RemoteRuntime(
                    remote=RemoteConfig.from_entry(entry.data),
                    hub=runtime.hub,
                )
                if entry.entry_id in runtime.loaded_entries:
                    failed = False
                    return True
                entry.async_on_unload(entry.add_update_listener(_async_entry_updated))
                # BEFORE the platform forward: runtime.initialized is already
                # true, so send_raw is callable while no cover has registered
                # its listener yet, and a raw command in that gap would resolve
                # no bases at all.
                entry.async_on_unload(
                    runtime.hub.register_remote_bases(
                        entry.runtime_data.remote.key,
                        entry.runtime_data.remote.remote.bases,
                    )
                )
                _ensure_remote_device(hass, entry)
                await hass.config_entries.async_forward_entry_setups(entry, [Platform.COVER])
                _prune_stale_cover_devices(hass, entry)
                runtime.loaded_entries.add(entry.entry_id)
                failed = False
                return True
        finally:
            runtime.setup_users -= 1
            if failed and not retry and not runtime.loaded_entries and runtime.setup_users == 0:
                _release_domain_runtime(hass, runtime)


async def async_unload_entry(
    hass: HomeAssistant,
    entry: ZemismartConfigEntry,
) -> bool:
    """Unload one entry and release shared subscriptions after the final entry."""
    from homeassistant.const import Platform

    runtime = cast("DomainRuntime | None", hass.data.get(DOMAIN))
    if runtime is not None:
        # Entry-scoped drain BEFORE platform unload: this entry's
        # queued-unpublished commands must never transmit after it is gone,
        # while other entries' queued commands stay untouched.
        runtime.hub.drain_owner(entry.entry_id)
    if runtime is None:
        return bool(await hass.config_entries.async_unload_platforms(entry, [Platform.COVER]))
    async with runtime.lifecycle_lock:
        if not await hass.config_entries.async_unload_platforms(entry, [Platform.COVER]):
            return False
        runtime.loaded_entries.discard(entry.entry_id)
        if not runtime.loaded_entries and runtime.setup_users == 0:
            _release_domain_runtime(hass, runtime)
        return True
