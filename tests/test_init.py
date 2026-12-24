"""Real Home Assistant fixture tests for the shared integration runtime."""

from __future__ import annotations

import asyncio
import json
import secrets
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, cast

import pytest
import voluptuous as vol
from homeassistant.components import mqtt
from homeassistant.components.mqtt.models import ReceiveMessage
from homeassistant.config_entries import ConfigEntry, ConfigSubentryDataWithId
from homeassistant.exceptions import HomeAssistantError

import custom_components.zemismart_blinds as integration_module
from custom_components.zemismart_blinds import (
    async_migrate_entry,
    async_setup,
    async_setup_entry,
    async_unload_entry,
)
from custom_components.zemismart_blinds.codec import CommandBases, derive_bases_from_base
from custom_components.zemismart_blinds.const import (
    CONF_AIR_ARBITRATION_MODE,
    CONF_BASE_DOWN,
    CONF_BASE_STOP,
    CONF_BASE_UP,
    CONF_CHANNELS,
    CONF_COVER_ID,
    CONF_COVERS,
    CONF_NAME,
    CONF_REMOTE_ID,
    DOMAIN,
    MQTT_AVAILABILITY_TOPIC,
    MQTT_INFO_TOPIC,
    MQTT_RX_TOPIC,
    MQTT_STATUS_TOPIC,
    SERVICE_NEW_VIRTUAL_REMOTE,
    SERVICE_SEND_RAW,
)
from custom_components.zemismart_blinds.models import (
    BlindConfig,
    BridgeRegistry,
    CommandAck,
    DomainRuntime,
    RemoteRuntime,
    ZemismartHub,
)
from custom_components.zemismart_blinds.registry_compat import (
    device_subentry_ids,
    get_entry_device,
)
from custom_components.zemismart_blinds.state_sync import (
    HeardEvent,
    LedgerFrameSpec,
    frame_signature,
)
from tests.synthetic import TEST_BASES, TEST_CH12_UP_B0, TEST_PREFIX, TEST_REMOTE_ID

# The durable remote identity that keys the remote device (never the entry_id).
REMOTE_DEVICE_KEY = f"{TEST_PREFIX:06x}:{TEST_REMOTE_ID:02x}"

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.device_registry import DeviceEntry
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
    from homeassistant.helpers.entity_registry import RegistryEntry


def config_entry(entry_id: str) -> ConfigEntry[RemoteRuntime]:
    """Build one real remote-format ConfigEntry without invoking the flow manager."""
    return ConfigEntry(
        data={
            "name": f"Remote {entry_id}",
            "prefix": "a1b2c3",
            "remote_id": "42",
            "area_id": "living_room",
            "repeats": 5,
            "coalesce_window_ms": 150,
            "base_up": "f42a",
            "base_down": "bcf2",
            "base_stop": "dc12",
            "base_trailer": "",
        },
        discovery_keys=MappingProxyType({}),
        domain=DOMAIN,
        entry_id=entry_id,
        minor_version=1,
        options={},
        source="user",
        subentries_data=None,
        title=f"Remote {entry_id}",
        unique_id="a1b2c3:42",
        version=1,
    )


def legacy_config_entry(entry_id: str) -> ConfigEntry[RemoteRuntime]:
    """Build one retired per-blind entry kept only as migration reference."""
    return ConfigEntry(
        data={
            "name": f"Blind {entry_id}",
            "prefix": "a1b2c3",
            "remote_id": "42",
            "channels": [1],
            "travel_up": 14.0,
            "travel_down": 13.0,
            "area_id": "living_room",
            "repeats": 5,
            "base_up": "f42a",
            "base_down": "bcf2",
            "base_stop": "dc12",
        },
        discovery_keys=MappingProxyType({}),
        domain=DOMAIN,
        entry_id=entry_id,
        minor_version=1,
        options={},
        source="user",
        subentries_data=None,
        title=f"Blind {entry_id}",
        unique_id=f"a1b2c3:42:{entry_id}",
        version=1,
    )


def add_to_manager(hass: HomeAssistant, entry: ConfigEntry[RemoteRuntime]) -> None:
    """Register a hand-built entry so registries can link devices to it."""
    hass.config_entries._entries[entry.entry_id] = entry


def migration_config_entry(
    entry_id: str,
    *,
    subentries: list[tuple[str, str, dict[str, Any]]],
    covers: list[dict[str, Any]] | None = None,
    version: int = 1,
) -> ConfigEntry[RemoteRuntime]:
    """Build a remote entry with stable cover subentry ids for migration tests."""
    data = dict(config_entry("migration-template").data)
    if covers is not None:
        data[CONF_COVERS] = covers
    return ConfigEntry(
        data=data,
        discovery_keys=MappingProxyType({}),
        domain=DOMAIN,
        entry_id=entry_id,
        minor_version=1,
        options={},
        source="user",
        subentries_data=[
            ConfigSubentryDataWithId(
                data=subentry_data,
                subentry_id=cover_id,
                subentry_type="cover",
                title=title,
                unique_id=cover_id,
            )
            for cover_id, title, subentry_data in subentries
        ],
        title=f"Remote {entry_id}",
        unique_id=f"a1b2c3:42:{entry_id}",
        version=version,
    )


def stub_mqtt_subscribe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Accept every subscription without wiring a broker.

    The qos assertion is the point, not the plumbing: RX and status topics
    carry state the integration cannot afford to lose, so a subscription that
    quietly downgraded to qos 0 must fail the test that stubbed it.
    """

    async def subscribe(
        _hass: HomeAssistant,
        _topic: str,
        _callback: Callable[[ReceiveMessage], None],
        qos: int,
    ) -> Callable[[], None]:
        assert qos == 1
        return lambda: None

    monkeypatch.setattr(mqtt, "async_subscribe", subscribe)


def capture_mqtt_subscribe(
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Callable[[ReceiveMessage], None]]:
    """Accept subscriptions and hand back each topic's callback to drive by hand."""
    callbacks: dict[str, Callable[[ReceiveMessage], None]] = {}

    async def subscribe(
        _hass: HomeAssistant,
        topic: str,
        callback: Callable[[ReceiveMessage], None],
        qos: int,
    ) -> Callable[[], None]:
        assert qos == 1
        callbacks[topic] = callback
        return lambda: None

    monkeypatch.setattr(mqtt, "async_subscribe", subscribe)
    return callbacks


def stub_entry_setup_recording_covers(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    entry: ConfigEntry[RemoteRuntime],
) -> list[tuple[list[Any], dict[str, Any]]]:
    """Forward to the REAL cover platform, recording each batched add call.

    Returns the calls rather than the entities so a test can still assert how
    many there were: the platform must hand every cover over in one add, and a
    helper that flattened them would hide a regression back to one call per
    cover.
    """
    from custom_components.zemismart_blinds import cover as cover_module

    added: list[tuple[list[Any], dict[str, Any]]] = []

    def record_add(
        entities: list[Any],
        update_before_add: bool = False,
        **kwargs: Any,
    ) -> None:
        del update_before_add
        added.append((list(entities), kwargs))

    async def forward(_entry: ConfigEntry[RemoteRuntime], _platforms: list[Any]) -> None:
        await cover_module.async_setup_entry(
            hass,
            entry,
            cast("AddConfigEntryEntitiesCallback", record_add),
        )

    stub_mqtt_subscribe(monkeypatch)
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", forward)
    return added


def stub_entry_setup(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stub MQTT transport and platform forwarding for entry setup tests."""

    async def forward(_entry: ConfigEntry[RemoteRuntime], _platforms: list[Any]) -> None:
        return

    stub_mqtt_subscribe(monkeypatch)
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", forward)


def register_migration_state(
    hass: HomeAssistant,
    entry: ConfigEntry[RemoteRuntime],
    cover_ids: list[str],
    *,
    disabled_id: str | None = None,
) -> tuple[DeviceEntry, dict[str, RegistryEntry]]:
    """Register the shared device and pre-migration entity rows."""
    from homeassistant.helpers import area_registry as ar
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers import label_registry as lr

    device_registry = dr.async_get(hass)
    device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        config_subentry_id=None,
        identifiers={(DOMAIN, entry.entry_id)},
        name=entry.title,
    )
    entity_registry = er.async_get(hass)
    entities: dict[str, RegistryEntry] = {}
    # Before 2026.8 the device is linked to every cover subentry at once. Newer releases
    # convert that stored row to a device linked to the first one only.
    single_owner = hasattr(device_registry, "async_get_device_by_identifier")
    for cover_id in cover_ids[:1] if single_owner else cover_ids:
        device_registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            config_subentry_id=cover_id,
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
        )
    for cover_id in cover_ids:
        entity = entity_registry.async_get_or_create(
            "cover",
            DOMAIN,
            cover_id,
            config_entry=entry,
            config_subentry_id=cover_id,
            device_id=device.id,
            disabled_by=(er.RegistryEntryDisabler.USER if cover_id == disabled_id else None),
            original_name=cover_id,
        )
        entities[cover_id] = entity_registry.async_update_entity(
            entity.entity_id,
            area_id=ar.async_get(hass).async_create(f"Area {cover_id}").id,
            icon=f"mdi:{cover_id}",
            labels={lr.async_get(hass).async_create(f"Label {cover_id}").label_id},
            name=f"Custom {cover_id}",
        )
    return device, entities


def entity_identity(entry: RegistryEntry) -> tuple[object, ...]:
    """Return registry fields migration must preserve byte-identically."""
    return (
        entry.id,
        entry.entity_id,
        entry.unique_id,
        entry.area_id,
        entry.labels,
        entry.options,
        entry.name,
        entry.icon,
        entry.disabled_by,
    )


def message(
    topic: str,
    payload: str,
    *,
    retain: bool,
    timestamp: float = 1.0,
) -> ReceiveMessage:
    """Build one actual MQTT ReceiveMessage for a wildcard subscription."""
    return ReceiveMessage(
        topic=topic,
        payload=payload,
        qos=1,
        retain=retain,
        subscribed_topic=topic,
        timestamp=timestamp,
    )


@pytest.mark.parametrize("mode", ("enforce", "shadow"))
@pytest.mark.asyncio
async def test_global_air_arbitration_mode_configures_domain_hub(
    hass: HomeAssistant,
    mode: str,
) -> None:
    """The one installation-wide YAML escape selects the shared hub mode."""
    config = {DOMAIN: {CONF_AIR_ARBITRATION_MODE: mode}}
    assert integration_module.CONFIG_SCHEMA(config) == config
    assert await async_setup(hass, config)
    runtime = integration_module._create_domain_runtime(hass)
    try:
        assert runtime.hub.air_shadow_stats()["mode"] == mode
    finally:
        runtime.hub.close()


def test_global_air_arbitration_mode_rejects_unknown_policy() -> None:
    """Invalid YAML cannot silently select a safety policy."""
    with pytest.raises(vol.Invalid):
        integration_module.CONFIG_SCHEMA({DOMAIN: {CONF_AIR_ARBITRATION_MODE: "off"}})


@pytest.mark.asyncio
async def test_missing_area_does_not_block_remote_setup(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deleted HA area must not be assigned to a new device or erase its routing hint."""
    from homeassistant.helpers import area_registry as ar
    from homeassistant.helpers import device_registry as dr

    stub_entry_setup(hass, monkeypatch)
    entry = config_entry("stale-area")
    add_to_manager(hass, entry)
    ar.async_get(hass).async_delete("living_room")
    assert await async_setup_entry(hass, entry)
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert device is not None
    assert device.area_id is None
    assert entry.runtime_data.remote.area_id == "living_room"


@pytest.mark.asyncio
@pytest.mark.parametrize("override", ["pantry", None])
async def test_orphaned_device_keeps_user_area_after_entry_removal(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, override: str | None
) -> None:
    """Remove the registry binding, including HA's orphaning step, then re-add."""
    from homeassistant.helpers import device_registry as dr

    stub_entry_setup(hass, monkeypatch)
    first = config_entry("first")
    add_to_manager(hass, first)
    assert await async_setup_entry(hass, first)
    registry = dr.async_get(hass)
    (original,) = dr.async_entries_for_config_entry(registry, first.entry_id)
    assert original is not None
    assert original.area_id == "living_room"
    registry.async_update_device(original.id, area_id=override)
    assert await async_unload_entry(hass, first)
    registry.async_clear_config_entry(first.entry_id)
    del hass.config_entries._entries[first.entry_id]
    assert registry.async_get(original.id) is None

    second = config_entry("second")
    add_to_manager(hass, second)
    assert await async_setup_entry(hass, second)
    (restored,) = dr.async_entries_for_config_entry(registry, second.entry_id)
    assert restored is not None
    assert restored.id == original.id
    assert restored.area_id == override


@pytest.mark.asyncio
async def test_remote_format_entry_sets_up_with_no_entities(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A remote-centric entry loads the shared runtime and adds no covers yet."""
    from homeassistant import config_entries as ha_config_entries

    from custom_components.zemismart_blinds.models import (
        RemoteConfig,
        RemoteIdentity,
        RemoteRuntime,
    )

    remote = RemoteConfig(
        name="Kitchen remote",
        remote=RemoteIdentity(TEST_PREFIX, TEST_REMOTE_ID, TEST_BASES),
        area_id="kitchen",
        repeats=5,
    )
    entry = ConfigEntry(
        data=remote.as_dict(),
        discovery_keys=MappingProxyType({}),
        domain=DOMAIN,
        entry_id="remote-entry-1",
        minor_version=1,
        options={},
        source=ha_config_entries.SOURCE_USER,
        subentries_data=None,
        title=remote.name,
        unique_id=remote.key,
        version=1,
    )

    stub_entry_setup(hass, monkeypatch)
    add_to_manager(hass, entry)
    assert await async_setup_entry(hass, entry)

    runtime = entry.runtime_data
    assert isinstance(runtime, RemoteRuntime)
    assert runtime.remote == remote
    assert [state for state in hass.states.async_all("cover")] == []


def test_rx_handler_drops_retained_and_malformed_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a live JSON-object RX message reaches the synchronous hub callback."""

    async def publish(_topic: str, _payload: str) -> None:
        return

    hub = ZemismartHub(BridgeRegistry(), publish)
    runtime = DomainRuntime(hub=hub, unsubscribers=[])
    handled: list[tuple[str, Mapping[str, object]]] = []

    def handle_rx(
        bridge_id: str,
        payload: Mapping[str, object],
    ) -> None:
        handled.append((bridge_id, payload))

    monkeypatch.setattr(hub, "handle_rx", handle_rx)
    payload = json.dumps({"frame": TEST_CH12_UP_B0, "t": 1, "boot": 1})

    integration_module._handle_rx(
        runtime,
        message("rf433/bridge-a/rx", payload, retain=True),
    )
    integration_module._handle_rx(
        runtime,
        message("rf433/bridge-a/rx", "{malformed", retain=False),
    )
    integration_module._handle_rx(
        runtime,
        message("rf433/bridge-a/rx", payload, retain=False),
    )

    assert handled == [
        (
            "bridge-a",
            {"frame": TEST_CH12_UP_B0, "t": 1, "boot": 1},
        )
    ]


def test_rx_handler_uses_hub_monotonic_clock_for_confirmed_echo() -> None:
    """The MQTT message timestamp cannot classify the hub's RF ledger time."""

    async def publish(_topic: str, _payload: str) -> None:
        return

    wall_time = 1_700_000_000.0
    monotonic_time = 50_000.0
    mqtt_timestamp = 12_345.67
    hub = ZemismartHub(
        BridgeRegistry(),
        publish,
        now=lambda: wall_time,
        monotonic_now=lambda: monotonic_time,
    )
    runtime = DomainRuntime(hub=hub, unsubscribers=[])
    signature = frame_signature(TEST_CH12_UP_B0)
    assert signature is not None
    remote_key, channels, button = signature
    hub._ledger.register_pending(
        "command-1",
        "bridge-a",
        tuple(channels),
        button,
        [LedgerFrameSpec(signature, offset_ms=0, airtime_ms=500)],
    )
    hub._ledger.confirm("command-1", monotonic_time)
    events: list[HeardEvent] = []
    hub.register_rx_listener(remote_key, channels, events.append)
    payload = json.dumps({"frame": TEST_CH12_UP_B0, "t": 1, "boot": 1})

    integration_module._handle_rx(
        runtime,
        message(
            "rf433/bridge-b/rx",
            payload,
            retain=False,
            timestamp=mqtt_timestamp,
        ),
    )

    assert events == []
    assert hub.was_emission_proven("command-1")


@pytest.mark.asyncio
async def test_concurrent_setup_and_unload_share_one_runtime(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent entries install exactly four subscriptions/services and release them once."""
    callbacks: dict[str, Callable[[ReceiveMessage], None]] = {}
    unsubscribed: list[str] = []
    runtime_visible_before_subscribe: list[bool] = []

    async def subscribe(
        _hass: HomeAssistant,
        topic: str,
        callback: Callable[[ReceiveMessage], None],
        qos: int,
    ) -> Callable[[], None]:
        assert qos == 1
        runtime_visible_before_subscribe.append(DOMAIN in hass.data)
        await asyncio.sleep(0)
        callbacks[topic] = callback
        return lambda: unsubscribed.append(topic)

    async def publish(
        _hass: HomeAssistant,
        _topic: str,
        _payload: str,
        *,
        qos: int,
        retain: bool,
    ) -> None:
        assert qos == 1
        assert not retain

    async def forward(_entry: ConfigEntry[RemoteRuntime], _platforms: list[Any]) -> None:
        await asyncio.sleep(0)

    async def unload(_entry: ConfigEntry[RemoteRuntime], _platforms: list[Any]) -> bool:
        await asyncio.sleep(0)
        return True

    monkeypatch.setattr(mqtt, "async_subscribe", subscribe)
    monkeypatch.setattr(mqtt, "async_publish", publish)
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", forward)
    monkeypatch.setattr(hass.config_entries, "async_unload_platforms", unload)
    first = config_entry("one")
    second = config_entry("two")
    add_to_manager(hass, first)
    add_to_manager(hass, second)

    assert await async_setup(hass, {})
    setup_results = await asyncio.gather(
        async_setup_entry(hass, first),
        async_setup_entry(hass, second),
    )
    assert len(setup_results) == 2
    assert all(setup_results)

    runtime = hass.data[DOMAIN]
    assert isinstance(runtime, DomainRuntime)
    assert runtime.loaded_entries == {"one", "two"}
    assert set(callbacks) == {
        MQTT_AVAILABILITY_TOPIC,
        MQTT_INFO_TOPIC,
        MQTT_RX_TOPIC,
        MQTT_STATUS_TOPIC,
    }
    assert runtime_visible_before_subscribe == [True, True, True, True]
    assert hass.services.has_service(DOMAIN, SERVICE_SEND_RAW)
    assert hass.services.has_service(DOMAIN, SERVICE_NEW_VIRTUAL_REMOTE)

    unload_results = await asyncio.gather(
        async_unload_entry(hass, first),
        async_unload_entry(hass, second),
    )
    assert len(unload_results) == 2
    assert all(unload_results)

    assert DOMAIN not in hass.data
    assert sorted(unsubscribed) == sorted(callbacks)
    # Domain services persist for the integration's lifetime so the virtual
    # remote workflow works before/after any entry exists.
    assert hass.services.has_service(DOMAIN, SERVICE_SEND_RAW)
    assert hass.services.has_service(DOMAIN, SERVICE_NEW_VIRTUAL_REMOTE)


@pytest.mark.asyncio
async def test_setup_waiter_survives_final_unload_generation(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Final unload cannot clean a runtime while a setup user waits for its lock."""
    subscribe_count = 0
    unsubscribed = 0
    unload_entered = asyncio.Event()
    release_unload = asyncio.Event()

    async def subscribe(
        _hass: HomeAssistant,
        _topic: str,
        _callback: Callable[[ReceiveMessage], None],
        qos: int,
    ) -> Callable[[], None]:
        nonlocal subscribe_count, unsubscribed
        assert qos == 1
        subscribe_count += 1

        def unsubscribe() -> None:
            nonlocal unsubscribed
            unsubscribed += 1

        return unsubscribe

    async def forward(_entry: ConfigEntry[RemoteRuntime], _platforms: list[Any]) -> None:
        return

    async def unload(entry: ConfigEntry[RemoteRuntime], _platforms: list[Any]) -> bool:
        if entry.entry_id == "one":
            unload_entered.set()
            await release_unload.wait()
        return True

    monkeypatch.setattr(mqtt, "async_subscribe", subscribe)
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", forward)
    monkeypatch.setattr(hass.config_entries, "async_unload_platforms", unload)
    first = config_entry("one")
    second = config_entry("two")
    add_to_manager(hass, first)
    add_to_manager(hass, second)
    await async_setup_entry(hass, first)
    runtime: DomainRuntime = hass.data[DOMAIN]

    unloading = asyncio.create_task(async_unload_entry(hass, first))
    await unload_entered.wait()
    setting_up = asyncio.create_task(async_setup_entry(hass, second))
    await asyncio.sleep(0)
    assert runtime.setup_users == 1

    release_unload.set()
    assert await unloading
    assert await setting_up

    assert hass.data[DOMAIN] is runtime
    assert runtime.loaded_entries == {"two"}
    assert subscribe_count == 4
    assert unsubscribed == 0

    assert await async_unload_entry(hass, second)
    assert DOMAIN not in hass.data
    assert unsubscribed == 4


@pytest.mark.asyncio
async def test_final_unload_defers_hub_close_while_disarms_pend(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A relearn's background disarm keeps the shared hub alive past unload.

    Closing the hub with the retry pending would cancel it and leave the old
    identity's fail-safe STOP armed on the bridge; the last resolving disarm
    finishes the deferred cleanup instead.
    """
    unsubscribed = 0

    async def subscribe(
        _hass: HomeAssistant,
        _topic: str,
        _callback: Callable[[ReceiveMessage], None],
        qos: int,
    ) -> Callable[[], None]:
        assert qos == 1

        def unsubscribe() -> None:
            nonlocal unsubscribed
            unsubscribed += 1

        return unsubscribe

    async def forward(_entry: ConfigEntry[RemoteRuntime], _platforms: list[Any]) -> None:
        return

    async def unload(_entry: ConfigEntry[RemoteRuntime], _platforms: list[Any]) -> bool:
        return True

    async def publish(*_args: Any, **_kwargs: Any) -> None:
        return

    monkeypatch.setattr(mqtt, "async_subscribe", subscribe)
    monkeypatch.setattr(mqtt, "async_publish", publish)
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", forward)
    monkeypatch.setattr(hass.config_entries, "async_unload_platforms", unload)
    entry = config_entry("one")
    add_to_manager(hass, entry)
    await async_setup_entry(hass, entry)
    runtime: DomainRuntime = hass.data[DOMAIN]

    request = runtime.hub._start_disarm_request(
        "bridge-a",
        "cmd-live",
        runtime.hub._now() + 30.0,
    )

    assert await async_unload_entry(hass, entry)
    # Cleanup deferred: the runtime stays adoptable, subscriptions stay alive
    # (the disarm ack arrives through them).
    assert hass.data[DOMAIN] is runtime
    assert unsubscribed == 0
    assert runtime.hub.has_pending_disarms is True

    runtime.hub.on_disarmed("bridge-a", "cmd-live")
    assert request.task is not None
    await asyncio.wait_for(request.task, timeout=1.0)
    assert DOMAIN not in hass.data
    assert unsubscribed == 4


@pytest.mark.asyncio
async def test_retained_discovery_order_and_status_ack_filtering(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Info/availability commute, while retained or malformed statuses never ack TX."""
    published: list[tuple[str, dict[str, Any]]] = []
    published_event = asyncio.Event()

    async def publish(
        _hass: HomeAssistant,
        topic: str,
        payload: str,
        *,
        qos: int,
        retain: bool,
    ) -> None:
        assert qos == 1
        assert not retain
        published.append((topic, json.loads(payload)))
        published_event.set()

    async def forward(_entry: ConfigEntry[RemoteRuntime], _platforms: list[Any]) -> None:
        return

    callbacks = capture_mqtt_subscribe(monkeypatch)
    monkeypatch.setattr(mqtt, "async_publish", publish)
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", forward)
    entry = config_entry("one")
    add_to_manager(hass, entry)
    await async_setup_entry(hass, entry)
    runtime: DomainRuntime = hass.data[DOMAIN]

    callbacks[MQTT_INFO_TOPIC](
        message(
            "rf433/bridge-a/info",
            '{"area":"living_room","default":true,"boot":7}',
            retain=True,
        )
    )
    callbacks[MQTT_AVAILABILITY_TOPIC](
        message("rf433/bridge-a/availability", "online", retain=True)
    )
    bridge = runtime.hub.registry.resolve("living_room")
    assert bridge.area_id == "living_room"
    assert bridge.online
    assert bridge.is_default

    callbacks[MQTT_INFO_TOPIC](message("rf433/bridge-a/info", "{bad", retain=True))
    callbacks[MQTT_AVAILABILITY_TOPIC](
        message("rf433/bridge-a/availability", "online", retain=True)
    )
    assert runtime.hub.registry.resolve("living_room") == bridge

    transmit_config = BlindConfig(
        name="Blind one",
        remote=entry.runtime_data.remote.remote,
        channels=(1,),
        travel_up=14.0,
        travel_down=13.0,
        area_id="living_room",
        repeats=5,
    )
    transmit = asyncio.create_task(entry.runtime_data.hub.async_transmit(transmit_config, "UP"))
    await published_event.wait()
    body = published[0][1]
    status_payload = json.dumps(
        {
            "status": "accepted",
            "command_id": body["command_id"],
        }
    )
    callbacks[MQTT_STATUS_TOPIC](message("rf433/bridge-a/status", status_payload, retain=True))
    callbacks[MQTT_STATUS_TOPIC](message("rf433/bridge-a/status", "not-json", retain=False))
    await asyncio.sleep(0)
    assert not transmit.done()

    callbacks[MQTT_STATUS_TOPIC](message("rf433/bridge-a/status", status_payload, retain=False))
    await asyncio.sleep(0)
    assert not transmit.done()
    callbacks[MQTT_STATUS_TOPIC](
        message(
            "rf433/bridge-a/status",
            json.dumps({"status": "started", "command_id": body["command_id"]}),
            retain=False,
        )
    )
    ack = await transmit
    assert isinstance(ack, CommandAck)
    assert ack.bridge.bridge_id == "bridge-a"


@pytest.mark.asyncio
async def test_virtual_remote_keeps_known_family_prefix(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Virtual identities randomize the low prefix bits, remote byte, and calibration seed."""

    stub_entry_setup(hass, monkeypatch)
    values = iter((0x1234, 0x56, 0x2B))
    monkeypatch.setattr(secrets, "randbelow", lambda _limit: next(values))
    assert await async_setup(hass, {})
    entry_one = config_entry("one")
    add_to_manager(hass, entry_one)
    await async_setup_entry(hass, entry_one)

    response = await hass.services.async_call(
        DOMAIN,
        SERVICE_NEW_VIRTUAL_REMOTE,
        {},
        blocking=True,
        return_response=True,
    )

    assert response is not None
    assert response["prefix"] == "0x5c1234"
    assert response["remote_id"] == "0x56"

    base_up = int(str(response["base_up"]), 16)
    base_down = int(str(response["base_down"]), 16)
    base_stop = int(str(response["base_stop"]), 16)
    assert all(0 <= value <= 0xFFFF for value in (base_up, base_down, base_stop))

    # The returned UP base alone must reconstruct the whole calibration, so the
    # response is directly usable in the manual config flow's direct-base path.
    assert derive_bases_from_base("UP", base_up, 0x56) == CommandBases(
        base_up, base_down, base_stop
    )


@pytest.mark.asyncio
async def test_send_raw_service_rejects_malformed_input_before_mqtt(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Malformed service input is rejected on the real HA service path before publication."""
    published: list[str] = []

    async def publish(
        _hass: HomeAssistant,
        _topic: str,
        payload: str,
        *,
        qos: int,
        retain: bool,
    ) -> None:
        published.append(payload)

    async def forward(_entry: ConfigEntry[RemoteRuntime], _platforms: list[Any]) -> None:
        return

    callbacks = capture_mqtt_subscribe(monkeypatch)
    monkeypatch.setattr(mqtt, "async_publish", publish)
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", forward)
    assert await async_setup(hass, {})
    entry_one = config_entry("one")
    add_to_manager(hass, entry_one)
    await async_setup_entry(hass, entry_one)
    callbacks[MQTT_AVAILABILITY_TOPIC](
        message("rf433/bridge-a/availability", "online", retain=True)
    )

    with pytest.raises(HomeAssistantError) as rejected:
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SEND_RAW,
            {"bridge": "bridge-a", "raw": "AAB0GG55", "repeats": 1},
            blocking=True,
        )

    assert rejected.value.translation_key == "send_raw_invalid_frame"
    # No placeholder: the reason goes to the log, not into a translated string.
    # Requiring the English word "hex" in a user-facing message was the test
    # actively holding the #37 violation in place.
    assert not rejected.value.translation_placeholders
    assert published == []


@pytest.mark.asyncio
async def test_migration_folds_subentries_into_data_preserving_identity(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Migration stages every cover and re-homes registry rows without recreation."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    first_data = {
        CONF_CHANNELS: [1],
        "travel_up": 14.0,
        "travel_down": 13.0,
        "future_calibration": {"offset": 7},
    }
    second_data = {
        CONF_CHANNELS: [2, 3],
        "travel_up": 16.0,
        "travel_down": 15.0,
    }
    entry = migration_config_entry(
        "migration-full",
        subentries=[
            ("cover-one", "Living room", first_data),
            ("cover-two", "Dining room", second_data),
        ],
    )
    add_to_manager(hass, entry)
    device, before_entities = register_migration_state(
        hass,
        entry,
        ["cover-one", "cover-two"],
        disabled_id="cover-two",
    )
    before_identity = {
        cover_id: entity_identity(reg_entry) for cover_id, reg_entry in before_entities.items()
    }
    expected_covers = [
        {CONF_COVER_ID: "cover-one", CONF_NAME: "Living room", **first_data},
        {CONF_COVER_ID: "cover-two", CONF_NAME: "Dining room", **second_data},
    ]
    stub_entry_setup(hass, monkeypatch)

    assert await async_migrate_entry(hass, entry)
    assert await async_setup_entry(hass, entry)

    assert entry.version == 3
    assert entry.data[CONF_COVERS] == expected_covers
    assert not entry.subentries
    entity_registry = er.async_get(hass)
    for cover_id, before in before_entities.items():
        after = entity_registry.async_get(before.entity_id)
        assert after is not None
        assert entity_identity(after) == before_identity[cover_id]
        assert after.config_subentry_id is None
    migrated_device = dr.async_get(hass).async_get(device.id)
    assert isinstance(migrated_device, dr.DeviceEntry)
    assert not device_subentry_ids(dr.async_get(hass), migrated_device, entry.entry_id)
    # device_id is the thing automations target, so it must survive the
    # migration AND the durable-key re-identification that setup performs.
    # Asserting only that the device still EXISTS would miss a recreate.
    assert migrated_device.id == device.id
    # Setup re-keys the entry-id identifier onto the durable remote identity,
    # in place — the row is re-identified, never replaced.
    assert device.identifiers == {(DOMAIN, entry.entry_id)}
    assert migrated_device.identifiers == {(DOMAIN, REMOTE_DEVICE_KEY)}

    await async_unload_entry(hass, entry)


@pytest.mark.asyncio
async def test_migration_is_idempotent_on_v2(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second migration and setup leave the converged v2 state unchanged."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    cover_data = {
        CONF_CHANNELS: [4],
        "travel_up": 11.0,
        "travel_down": 10.0,
    }
    entry = migration_config_entry(
        "migration-idempotent",
        subentries=[("cover-four", "Office", cover_data)],
    )
    add_to_manager(hass, entry)
    device, entities = register_migration_state(hass, entry, ["cover-four"])
    stub_entry_setup(hass, monkeypatch)
    assert await async_migrate_entry(hass, entry)
    assert await async_setup_entry(hass, entry)

    registry_entry = er.async_get(hass).async_get(entities["cover-four"].entity_id)
    assert registry_entry is not None
    migrated_device = dr.async_get(hass).async_get(device.id)
    assert isinstance(migrated_device, dr.DeviceEntry)
    before = (
        entry.data,
        entry.subentries,
        entity_identity(registry_entry),
        registry_entry.config_subentry_id,
        device_subentry_ids(dr.async_get(hass), migrated_device, entry.entry_id),
    )

    assert await async_migrate_entry(hass, entry)
    assert await async_setup_entry(hass, entry)

    registry_entry = er.async_get(hass).async_get(entities["cover-four"].entity_id)
    assert registry_entry is not None
    migrated_device = dr.async_get(hass).async_get(device.id)
    assert isinstance(migrated_device, dr.DeviceEntry)
    assert (
        entry.data,
        entry.subentries,
        entity_identity(registry_entry),
        registry_entry.config_subentry_id,
        device_subentry_ids(dr.async_get(hass), migrated_device, entry.entry_id),
    ) == before

    await async_unload_entry(hass, entry)


@pytest.mark.asyncio
async def test_migration_resumes_after_partial_cleanup(hass: HomeAssistant) -> None:
    """A retry uses the staged list after one subentry was already removed."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    first_data = {
        CONF_CHANNELS: [5],
        "travel_up": 12.0,
        "travel_down": 11.0,
    }
    second_data = {
        CONF_CHANNELS: [6],
        "travel_up": 13.0,
        "travel_down": 12.0,
    }
    staged_covers = [
        {CONF_COVER_ID: "cover-five", CONF_NAME: "Bedroom", **first_data},
        {CONF_COVER_ID: "cover-six", CONF_NAME: "Guest room", **second_data},
    ]
    entry = migration_config_entry(
        "migration-partial",
        covers=staged_covers,
        subentries=[
            ("cover-five", "Bedroom", first_data),
            ("cover-six", "Guest room", second_data),
        ],
    )
    add_to_manager(hass, entry)
    device, entities = register_migration_state(
        hass,
        entry,
        ["cover-five", "cover-six"],
    )
    entity_registry = er.async_get(hass)
    entity_registry.async_update_entity(
        entities["cover-five"].entity_id,
        config_subentry_id=None,
    )
    # The device is still linked to the cover that has not been migrated yet. Releases
    # before 2026.8 already link it to both.
    registry = dr.async_get(hass)
    if hasattr(registry, "async_get_device_by_identifier"):
        registry.async_update_device(device.id, new_config_subentry_id="cover-six")
    assert hass.config_entries.async_remove_subentry(entry, "cover-five")
    assert list(entry.subentries) == ["cover-six"]

    assert await async_migrate_entry(hass, entry)

    assert entry.version == 3
    assert entry.data[CONF_COVERS] == staged_covers
    assert not entry.subentries
    for entity in entities.values():
        after = entity_registry.async_get(entity.entity_id)
        assert after is not None
        assert after.config_subentry_id is None
    migrated_device = dr.async_get(hass).async_get(device.id)
    assert isinstance(migrated_device, dr.DeviceEntry)
    assert not device_subentry_ids(dr.async_get(hass), migrated_device, entry.entry_id)


@pytest.mark.asyncio
async def test_migration_passes_legacy_entries_through_untouched(
    hass: HomeAssistant,
) -> None:
    """Legacy entry data remains the setup refusal's byte-identical reference."""
    from homeassistant.exceptions import ConfigEntryError

    entry = legacy_config_entry("migration-legacy")
    add_to_manager(hass, entry)
    original_data = entry.data

    assert await async_migrate_entry(hass, entry)

    assert entry.version == 3
    assert entry.data is original_data
    assert CONF_COVERS not in entry.data
    with pytest.raises(ConfigEntryError, match="legacy_entry_format"):
        await async_setup_entry(hass, entry)


@pytest.mark.asyncio
@pytest.mark.parametrize("all_channel_cover_first", [True, False])
async def test_v2_straddle_bases_renormalize_independent_of_cover_order(
    hass: HomeAssistant,
    all_channel_cover_first: bool,
) -> None:
    """A carry-straddle v2 entry migrates to the same bases whatever the order.

    Shaped like the live remote that exposed the carry bug (2026-08-06): the
    legacy 16-bit formula carried this DOWN base's low-byte overflow into the
    opcode byte on small channel groups, so its single-channel cover never
    moved while its all-channel cover worked. The candidate renormalizations
    disagree across the two covers, and cover order carries no evidence of
    which channel set the calibration was captured on — the action's tabled
    opcode byte breaks the tie, so both orders converge on the bases that
    reproduce the field-captured commands.
    """
    from custom_components.zemismart_blinds.codec import CommandBases, make_payload

    covers = [
        {
            CONF_COVER_ID: "cover-all",
            CONF_NAME: "All",
            CONF_CHANNELS: [1, 2, 3, 4, 5, 6],
        },
        {CONF_COVER_ID: "cover-one", CONF_NAME: "One", CONF_CHANNELS: [1]},
    ]
    if not all_channel_cover_first:
        covers.reverse()
    entry = migration_config_entry(
        f"migration-straddle-{all_channel_cover_first}",
        subentries=[],
        covers=covers,
        version=2,
    )
    add_to_manager(hass, entry)
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_REMOTE_ID: "fd",
            CONF_BASE_UP: "f368",
            CONF_BASE_DOWN: "bc30",
            CONF_BASE_STOP: "db50",
        },
    )

    assert await async_migrate_entry(hass, entry)

    assert entry.version == 3
    assert entry.data[CONF_BASE_UP] == "f468"
    assert entry.data[CONF_BASE_DOWN] == "bc30"
    assert entry.data[CONF_BASE_STOP] == "dc50"
    bases = CommandBases(up=0xF468, down=0xBC30, stop=0xDC50)
    # The all-channel DOWN the entry was validated on stays byte-identical...
    assert make_payload(0xA1B2C3, 0xFD, range(1, 7), "DOWN", bases=bases) & 0xFFFF == 0xBCEC
    # ...and the single-channel DOWN now matches the field-captured command.
    assert make_payload(0xA1B2C3, 0xFD, [1], "DOWN", bases=bases) & 0xFFFF == 0xBC2A


@pytest.mark.asyncio
async def test_v2_migration_drops_an_ambiguous_trailer_base(
    hass: HomeAssistant,
) -> None:
    """A straddling OEM trailer has no tabled opcode to break the tie: dropped.

    A wrong trailer is worse than none (action frames are live-proven to work
    without one), and refusing the whole migration would strand the entry in
    MIGRATION_ERROR where no flow can repair it.
    """
    entry = migration_config_entry(
        "migration-trailer-straddle",
        subentries=[],
        covers=[
            {
                CONF_COVER_ID: "cover-all",
                CONF_NAME: "All",
                CONF_CHANNELS: [1, 2, 3, 4, 5, 6],
            },
            {CONF_COVER_ID: "cover-one", CONF_NAME: "One", CONF_CHANNELS: [1]},
        ],
        version=2,
    )
    add_to_manager(hass, entry)
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_REMOTE_ID: "fd",
            CONF_BASE_UP: "f368",
            CONF_BASE_DOWN: "bc30",
            CONF_BASE_STOP: "db50",
            "base_trailer": "bb30",
        },
    )

    assert await async_migrate_entry(hass, entry)

    assert entry.version == 3
    assert entry.data["base_trailer"] == ""
    assert entry.data[CONF_BASE_DOWN] == "bc30"


@pytest.mark.asyncio
async def test_v2_migration_leaves_unparseable_bases_for_setup_to_refuse(
    hass: HomeAssistant,
) -> None:
    """A junk base migrates byte-identical; setup's parser owns the error.

    Refusing here would strand the entry in MIGRATION_ERROR — unrecoverable
    from the UI — while setup already refuses the same value with an
    actionable config error the user can repair.
    """
    entry = migration_config_entry(
        "migration-bad-base",
        subentries=[],
        covers=[{CONF_COVER_ID: "cover-one", CONF_NAME: "One", CONF_CHANNELS: [1]}],
        version=2,
    )
    add_to_manager(hass, entry)
    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, CONF_BASE_DOWN: "not-hex"},
    )

    assert await async_migrate_entry(hass, entry)

    assert entry.version == 3
    assert entry.data[CONF_BASE_DOWN] == "not-hex"
    # The parseable siblings still renormalized (base_stop dc12 is
    # carry-uniform for this remote id, so it is unchanged byte-identical).
    assert entry.data["base_stop"] == "dc12"


@pytest.mark.asyncio
async def test_v2_migration_reads_int_typed_fields_like_setup_does(
    hass: HomeAssistant,
) -> None:
    """Int-typed stored values parse via parse_hex, not a hex re-read of str().

    parse_hex accepts an int as the already-parsed value (config-entry data
    round-trips through JSON, which a hand-migrated install may have stored as
    numbers), so remote_id 0x42 stored as the int 66 must not be re-read as
    hex 0x66.
    """
    entry = migration_config_entry(
        "migration-int-fields",
        subentries=[],
        covers=[{CONF_COVER_ID: "cover-one", CONF_NAME: "One", CONF_CHANNELS: [1]}],
        version=2,
    )
    add_to_manager(hass, entry)
    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, CONF_REMOTE_ID: 0x42, CONF_BASE_DOWN: 0xBCF2},
    )

    assert await async_migrate_entry(hass, entry)

    assert entry.version == 3
    # Same result as the canonical string-typed template entry: remote 0x42,
    # base low 0xF2 carries on channel 1, so the legacy ch-1 frames (0xBD31)
    # are preserved byte-identical by the single-candidate path.
    assert entry.data[CONF_BASE_DOWN] == "bdf2"


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [0, 4])
async def test_migration_refuses_unknown_and_future_versions(
    hass: HomeAssistant,
    version: int,
) -> None:
    """An unrecognised or downgraded-from-newer entry is refused, not accepted."""
    entry = migration_config_entry(
        f"migration-version-{version}",
        subentries=[],
        version=version,
    )
    add_to_manager(hass, entry)
    original_data = entry.data

    assert not await async_migrate_entry(hass, entry)

    assert entry.version == version
    assert entry.data is original_data


@pytest.mark.asyncio
async def test_v2_setup_repair_converges_registry_skew(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """V2 setup repairs registry links even when the subentry no longer exists."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    cover_id = "cover-stale"
    cover_data = {
        CONF_CHANNELS: [7],
        "travel_up": 9.0,
        "travel_down": 8.0,
    }
    entry = migration_config_entry(
        "migration-dirty-v2",
        covers=[{CONF_COVER_ID: cover_id, CONF_NAME: "Nursery", **cover_data}],
        subentries=[(cover_id, "Nursery", cover_data)],
        version=2,
    )
    add_to_manager(hass, entry)
    device, entities = register_migration_state(hass, entry, [cover_id])
    object.__setattr__(entry, "subentries", MappingProxyType({}))
    before_identity = entity_identity(entities[cover_id])
    stub_entry_setup(hass, monkeypatch)

    def forbidden_remove_subentry(
        _entry: ConfigEntry[RemoteRuntime],
        _subentry_id: str,
    ) -> bool:
        raise AssertionError("v2 setup repair must not remove config subentries")

    monkeypatch.setattr(
        hass.config_entries,
        "async_remove_subentry",
        forbidden_remove_subentry,
    )

    assert await async_setup_entry(hass, entry)

    repaired_entity = er.async_get(hass).async_get(entities[cover_id].entity_id)
    assert repaired_entity is not None
    assert entity_identity(repaired_entity) == before_identity
    assert repaired_entity.config_subentry_id is None
    repaired_device = dr.async_get(hass).async_get(device.id)
    assert isinstance(repaired_device, dr.DeviceEntry)
    assert not device_subentry_ids(dr.async_get(hass), repaired_device, entry.entry_id)

    await async_unload_entry(hass, entry)


@pytest.mark.asyncio
async def test_legacy_entry_fails_setup_and_keeps_data(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retired per-blind entry never loads; its data stays for migration."""
    from homeassistant.exceptions import ConfigEntryError

    stub_mqtt_subscribe(monkeypatch)
    entry = legacy_config_entry("legacy-one")
    add_to_manager(hass, entry)
    original = dict(entry.data)
    with pytest.raises(ConfigEntryError, match="legacy_entry_format"):
        await async_setup_entry(hass, entry)
    assert dict(entry.data) == original
    assert DOMAIN not in hass.data  # no shared runtime was leaked


@pytest.mark.asyncio
async def test_remote_entry_data_builds_leaf_entities_and_devices(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Entry-data rows become cover-id entities sharing the remote's device."""
    from homeassistant.helpers import device_registry as dr

    entry = ConfigEntry(
        data={
            **config_entry("ignored").data,
            CONF_COVERS: [
                {
                    CONF_COVER_ID: "cover-slider",
                    "name": "Slider",
                    "channels": [1, 2, 3],
                    "travel_up": 12.0,
                    "travel_down": 12.0,
                },
                {
                    CONF_COVER_ID: "cover-sink",
                    "name": "Sink",
                    "channels": [5],
                    "travel_up": 9.0,
                    "travel_down": 9.0,
                },
                {
                    CONF_COVER_ID: "cover-all",
                    "name": "Kitchen shades",
                    "channels": [1, 2, 3, 4, 5, 6],
                    "travel_up": "",
                    "travel_down": "",
                },
            ],
        },
        discovery_keys=MappingProxyType({}),
        domain=DOMAIN,
        entry_id="remote-topology",
        minor_version=1,
        options={},
        source="user",
        subentries_data=None,
        title="Kitchen remote",
        unique_id="a1b2c3:42",
        version=1,
    )
    add_to_manager(hass, entry)

    added = stub_entry_setup_recording_covers(hass, monkeypatch, entry)

    # A per-cover child device left behind by the pre-0.3.1 layout.
    registry = dr.async_get(hass)
    stale = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "stale-child-subentry")},
        name="Old child device",
    )

    assert await async_setup_entry(hass, entry)

    # One entity per data row, all attached directly to the remote entry and
    # handed over in a single batched add call.
    assert len(added) == 1
    assert all(kwargs == {} for _entities, kwargs in added)
    from custom_components.zemismart_blinds.cover import ZemismartAggregateCover

    aggregate_cover_id = "cover-all"
    entities_by_id: dict[str, Any] = {}
    batch, _kwargs = added[0]
    assert len(batch) == 3
    for entity in batch:
        entities_by_id[entity.unique_id] = entity
        assert entity._config.area_id == "living_room"  # inherited from remote
        assert entity._config.repeats == 5
        # Covers are entities INSIDE the remote's device, carrying their own
        # unprefixed name (deployed friendly names must stay byte-stable).
        assert entity.device_info == dr.DeviceInfo(identifiers={(DOMAIN, REMOTE_DEVICE_KEY)})
        assert entity.has_entity_name is False
        assert entity.name == entity._config.name
        if entity.unique_id == aggregate_cover_id:
            assert isinstance(entity, ZemismartAggregateCover)
        else:
            assert not isinstance(entity, ZemismartAggregateCover)
    assert set(entities_by_id) == {"cover-slider", "cover-sink", "cover-all"}
    runtime_data = entry.runtime_data
    assert runtime_data.coordinator is not None
    assert runtime_data.coordinator.members == {aggregate_cover_id: ("cover-slider", "cover-sink")}

    # The stale pre-0.3.1 child device was pruned; only the remote remains.
    assert registry.async_get(stale.id) is None
    entry_devices = dr.async_entries_for_config_entry(registry, entry.entry_id)
    assert [device.identifiers for device in entry_devices] == [{(DOMAIN, REMOTE_DEVICE_KEY)}]

    # Remote device exists with the remote's area; reload keeps a user override.
    parent = get_entry_device(registry, (DOMAIN, REMOTE_DEVICE_KEY), entry.entry_id)
    assert parent is not None
    assert parent.area_id == "living_room"
    registry.async_update_device(parent.id, area_id="pantry")
    integration_module._ensure_remote_device(hass, entry)
    parent_after = get_entry_device(registry, (DOMAIN, REMOTE_DEVICE_KEY), entry.entry_id)
    assert parent_after is not None
    assert parent_after.area_id == "pantry"

    await async_unload_entry(hass, entry)


@pytest.mark.asyncio
async def test_update_listener_schedules_one_reload_per_mutation(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Entry updates and native subentry mutations each reload exactly once."""
    from types import MappingProxyType as _MPT

    from homeassistant.config_entries import ConfigSubentry

    reloads: list[str] = []

    def schedule_reload(entry_id: str) -> None:
        reloads.append(entry_id)

    stub_entry_setup(hass, monkeypatch)
    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", schedule_reload)
    entry = config_entry("one")
    add_to_manager(hass, entry)
    await async_setup_entry(hass, entry)

    # Entry data mutation -> exactly one scheduled reload.
    hass.config_entries.async_update_entry(entry, data={**entry.data, "repeats": 9})
    await hass.async_block_till_done()
    assert reloads == ["one"]

    # Native subentry addition -> exactly one more.
    hass.config_entries.async_add_subentry(
        entry,
        ConfigSubentry(
            data=_MPT({"name": "Sink", "channels": [5], "travel_up": 9.0, "travel_down": 9.0}),
            subentry_type="cover",
            title="Sink",
            unique_id="5",
        ),
    )
    await hass.async_block_till_done()
    assert reloads == ["one", "one"]

    # A no-op update fires nothing.
    hass.config_entries.async_update_entry(entry, data=dict(entry.data))
    await hass.async_block_till_done()
    assert reloads == ["one", "one"]

    await async_unload_entry(hass, entry)


@pytest.mark.asyncio
async def test_underivable_cover_skips_without_failing_entry(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A demoted aggregate without travel loses its entity, not the entry."""
    from custom_components.zemismart_blinds import cover as cover_module

    entry = ConfigEntry(
        data={
            **config_entry("ignored").data,
            CONF_COVERS: [
                {
                    # Former aggregate, members deleted: no travel stored,
                    # and no contained cover left to make it an aggregate.
                    CONF_COVER_ID: "cover-orphan",
                    "name": "Orphan",
                    "channels": [1, 2],
                    "travel_up": "",
                    "travel_down": "",
                },
                {
                    CONF_COVER_ID: "cover-solo",
                    "name": "Solo",
                    "channels": [5],
                    "travel_up": 9.0,
                    "travel_down": 9.0,
                },
            ],
        },
        discovery_keys=MappingProxyType({}),
        domain=DOMAIN,
        entry_id="remote-demoted",
        minor_version=1,
        options={},
        source="user",
        subentries_data=None,
        title="Kitchen remote",
        unique_id="a1b2c3:42",
        version=1,
    )
    add_to_manager(hass, entry)

    # An upgrading install: the demoted cover still owns its pre-0.3.1 child
    # device, and its live entity registration still points at it. The stale-
    # device prune must not delete either (deleting the device would delete
    # the entity registry row with it).
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    orphan_cover_id = "cover-orphan"
    device_registry = dr.async_get(hass)
    legacy_device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, orphan_cover_id)},
        name="Orphan",
    )
    entity_registry = er.async_get(hass)
    orphan_entity = entity_registry.async_get_or_create(
        "cover",
        DOMAIN,
        orphan_cover_id,
        config_entry=entry,
        device_id=legacy_device.id,
        original_name="Orphan",
    )

    added: list[Any] = []

    def record_add(
        entities: list[Any],
        update_before_add: bool = False,
        *,
        config_subentry_id: str | None = None,
    ) -> None:
        del update_before_add, config_subentry_id
        added.extend(entities)

    async def forward(_entry: Any, _platforms: list[Any]) -> None:
        await cover_module.async_setup_entry(
            hass,
            entry,
            cast("AddConfigEntryEntitiesCallback", record_add),
        )

    stub_mqtt_subscribe(monkeypatch)
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", forward)
    assert await async_setup_entry(hass, entry)
    assert [entity._config.name for entity in added] == ["Solo"]

    # The skipped cover's registry row and its legacy device both survive the
    # stale-device prune; they re-home only once the cover gains travel times.
    assert entity_registry.async_get(orphan_entity.entity_id) is not None
    assert device_registry.async_get(legacy_device.id) is not None

    await async_unload_entry(hass, entry)


@pytest.mark.asyncio
async def test_cleared_device_area_survives_reload(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user's explicit no-area choice is never re-assigned on reload."""
    from homeassistant.helpers import device_registry as dr

    stub_entry_setup(hass, monkeypatch)
    entry = config_entry("one")
    add_to_manager(hass, entry)
    await async_setup_entry(hass, entry)

    registry = dr.async_get(hass)
    parent = get_entry_device(registry, (DOMAIN, REMOTE_DEVICE_KEY), entry.entry_id)
    assert parent is not None
    assert parent.area_id == "living_room"
    registry.async_update_device(parent.id, area_id=None)

    integration_module._ensure_remote_device(hass, entry)
    parent_after = get_entry_device(registry, (DOMAIN, REMOTE_DEVICE_KEY), entry.entry_id)
    assert parent_after is not None
    assert parent_after.area_id is None

    await async_unload_entry(hass, entry)


def _rekey_entry(entry_id: str) -> ConfigEntry[RemoteRuntime]:
    """Build one remote entry whose unique_id is the durable remote key."""
    return ConfigEntry(
        data={
            **config_entry("ignored").data,
            CONF_COVERS: [
                {
                    CONF_COVER_ID: "cover-slider",
                    "name": "Slider",
                    "channels": [1, 2, 3],
                    "travel_up": 12.0,
                    "travel_down": 12.0,
                },
            ],
        },
        discovery_keys=MappingProxyType({}),
        domain=DOMAIN,
        entry_id=entry_id,
        minor_version=1,
        options={},
        source="user",
        subentries_data=None,
        title="Kitchen remote",
        unique_id=REMOTE_DEVICE_KEY,
        version=1,
    )


@pytest.mark.asyncio
async def test_remote_device_rekeys_in_place_preserving_device_id(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An entry_id-keyed device is re-identified in place, keeping its device_id.

    Re-keying to the durable remote identity must NEVER recreate the device:
    a new device_id would break every automation targeting it, which is the
    exact breakage this change exists to stop happening again.
    """
    from homeassistant.helpers import device_registry as dr

    entry = _rekey_entry("rekey-entry")
    add_to_manager(hass, entry)
    remote_key = entry.unique_id
    assert remote_key is not None

    added = stub_entry_setup_recording_covers(hass, monkeypatch, entry)

    # The deployed pre-re-key device, carrying a user's area override.
    registry = dr.async_get(hass)
    legacy = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        config_subentry_id=None,
        identifiers={(DOMAIN, entry.entry_id)},
        name="Kitchen remote",
    )
    registry.async_update_device(legacy.id, area_id="pantry")
    legacy_device_id = legacy.id

    assert await async_setup_entry(hass, entry)

    # Same registry row, re-identified — not a replacement.
    rekeyed = get_entry_device(registry, (DOMAIN, remote_key), entry.entry_id)
    assert rekeyed is not None
    assert rekeyed.id == legacy_device_id
    assert rekeyed.identifiers == {(DOMAIN, remote_key)}
    # The stale identifier is gone, so nothing resolves it twice.
    assert get_entry_device(registry, (DOMAIN, entry.entry_id), entry.entry_id) is None
    # A user's area override survives the re-key.
    assert rekeyed.area_id == "pantry"
    # Exactly one device for the entry: the re-key did not leave a duplicate,
    # and _prune_stale_cover_devices did not eat the newly-keyed remote.
    entry_devices = dr.async_entries_for_config_entry(registry, entry.entry_id)
    assert [device.identifiers for device in entry_devices] == [{(DOMAIN, remote_key)}]

    # Cover entities attach to the durable identity.
    assert added
    for entities, _kwargs in added:
        for entity in entities:
            assert entity.device_info == dr.DeviceInfo(identifiers={(DOMAIN, remote_key)})

    await async_unload_entry(hass, entry)


@pytest.mark.asyncio
async def test_remote_device_survives_entry_delete_and_readd(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Re-adding a remote under a NEW entry_id reuses the same device row.

    Keying on entry_id made delete-and-re-add mint a brand-new device while
    entity_ids returned intact — a silent device_id churn indistinguishable
    from the reported breakage. The durable key must remove that failure mode.
    """
    from homeassistant.helpers import device_registry as dr

    from custom_components.zemismart_blinds import cover as cover_module

    stub_mqtt_subscribe(monkeypatch)

    def make_forward(target: ConfigEntry[RemoteRuntime]) -> Any:
        async def forward(
            _entry: ConfigEntry[RemoteRuntime],
            _platforms: list[Any],
        ) -> None:
            await cover_module.async_setup_entry(
                hass,
                target,
                cast("AddConfigEntryEntitiesCallback", lambda *a, **k: None),
            )

        return forward

    first = _rekey_entry("entry-before-readd")
    add_to_manager(hass, first)
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", make_forward(first))
    assert await async_setup_entry(hass, first)
    registry = dr.async_get(hass)
    remote_key = first.unique_id
    assert remote_key is not None
    original = get_entry_device(registry, (DOMAIN, remote_key), first.entry_id)
    assert original is not None
    original_device_id = original.id
    registry.async_update_device(original.id, area_id="pantry")
    await async_unload_entry(hass, first)
    # Drive the device through HA's deleted_devices table, exactly as removing
    # the config entry would. Without this the second entry would simply adopt
    # a still-ACTIVE row, which is a different code path and would pass even if
    # restoration-by-identifier did not work at all.
    registry.async_clear_config_entry(first.entry_id)
    del hass.config_entries._entries[first.entry_id]
    assert get_entry_device(registry, (DOMAIN, remote_key), first.entry_id) is None

    # Same physical remote, re-added: a different entry_id entirely.
    second = _rekey_entry("entry-after-readd")
    add_to_manager(hass, second)
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", make_forward(second))
    assert await async_setup_entry(hass, second)

    readded = get_entry_device(registry, (DOMAIN, remote_key), second.entry_id)
    assert readded is not None
    # The point of the durable key: HA restores the deleted row by identifier,
    # so the device_id every automation targets survives a delete-and-re-add.
    assert readded.id == original_device_id
    # A RESTORED row is not a creation. HA's DeletedDeviceEntry deliberately
    # carries area_id, name_by_user and labels across a delete and replays them
    # on restore, so the user's override is still there when we get the row
    # back -- re-applying the configured area would be us overwriting it, not
    # HA failing to keep it. The configured area seeds a NEW device only.
    assert readded.area_id == "pantry"

    await async_unload_entry(hass, second)


@pytest.mark.asyncio
async def test_cleared_area_survives_entry_delete_and_readd(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user's explicit NO-area choice also survives a delete-and-re-add.

    The sharp case for restore detection. A restored row that the user had
    cleared comes back with ``area_id is None`` -- indistinguishable, by that
    field alone, from a freshly minted device. Anything keying off "the area
    looks unset" would re-home this device into the configured area and
    silently undo the user's choice, so restore must be detected by asking
    the registry whether it still holds the row, not by inspecting the row.
    """
    from homeassistant.helpers import device_registry as dr

    from custom_components.zemismart_blinds import cover as cover_module

    stub_mqtt_subscribe(monkeypatch)

    def make_forward(target: ConfigEntry[RemoteRuntime]) -> Any:
        async def forward(
            _entry: ConfigEntry[RemoteRuntime],
            _platforms: list[Any],
        ) -> None:
            await cover_module.async_setup_entry(
                hass,
                target,
                cast("AddConfigEntryEntitiesCallback", lambda *a, **k: None),
            )

        return forward

    first = _rekey_entry("entry-before-cleared-readd")
    add_to_manager(hass, first)
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", make_forward(first))
    assert await async_setup_entry(hass, first)
    registry = dr.async_get(hass)
    remote_key = first.unique_id
    assert remote_key is not None
    original = get_entry_device(registry, (DOMAIN, remote_key), first.entry_id)
    assert original is not None
    assert original.area_id == "living_room"
    registry.async_update_device(original.id, area_id=None)
    await async_unload_entry(hass, first)
    registry.async_clear_config_entry(first.entry_id)
    del hass.config_entries._entries[first.entry_id]

    second = _rekey_entry("entry-after-cleared-readd")
    add_to_manager(hass, second)
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", make_forward(second))
    assert await async_setup_entry(hass, second)

    readded = get_entry_device(registry, (DOMAIN, remote_key), second.entry_id)
    assert readded is not None
    assert readded.id == original.id
    assert readded.area_id is None

    await async_unload_entry(hass, second)


def test_send_raw_repeats_default_matches_the_schema() -> None:
    """The UI default and the schema default put the same frame count on air.

    services.yaml advertised 5 while the schema applied DEFAULT_REPEATS = 3, so
    a UI call and the identical YAML call with the field omitted transmitted
    different numbers of repeats. The number is hand-maintained in two places;
    this pins them together.
    """
    import pathlib

    from homeassistant.util.yaml import parse_yaml

    from custom_components.zemismart_blinds.const import ATTR_REPEATS, DEFAULT_REPEATS

    services_yaml = (pathlib.Path(integration_module.__file__).parent / "services.yaml").read_text()
    services = cast("dict[str, Any]", parse_yaml(services_yaml))

    assert services[SERVICE_SEND_RAW]["fields"][ATTR_REPEATS]["default"] == DEFAULT_REPEATS


def test_every_module_parses_on_pythons_older_than_the_syntax_floor() -> None:
    """No module carries syntax that only Python 3.14 can parse.

    PEP 758's unparenthesised ``except A, B:`` needs 3.14+, and manifest.json
    cannot declare a Home Assistant floor -- HA's Manifest TypedDict has no
    minimum-version key; that is a HACS concept. So a manual or zip install onto
    an older core failed at import with a bare SyntaxError and no version
    message.

    Every module, not just __init__.py: it imports models.py, so one bad site
    anywhere in the package breaks the whole integration. Scoping this to a
    single file is what let nine sites survive in config_flow.py and one in
    models.py while the test stayed green (#43).

    Note the fix is NOT to parenthesise: `ruff format` at this project's
    target-version rewrites `except (A, B):` straight back to the bare form.
    The sites bind their tuples to `_COERCION_ERRORS` / `_PAYLOAD_ERRORS`
    instead, which the formatter leaves alone.
    """
    import ast
    import pathlib

    package = pathlib.Path(integration_module.__file__).parent
    modules = sorted(package.glob("*.py"))
    assert len(modules) >= 10, "the package should have more modules than this"

    for module in modules:
        try:
            ast.parse(module.read_text(), feature_version=(3, 13))
        except SyntaxError as err:  # pragma: no cover - the assertion is the report
            pytest.fail(f"{module.name}:{err.lineno} needs Python 3.14 to parse: {err.msg}")


def test_every_raised_translation_key_exists_and_both_catalogues_agree() -> None:
    """Exception messages are translated, and the two catalogues stay identical.

    Nine raise sites used to pass raw English literals and strings.json had no
    exceptions block at all, so a non-English user saw all of them in English.
    """
    import json
    import pathlib
    import re

    package = pathlib.Path(integration_module.__file__).parent
    strings = json.loads((package / "strings.json").read_text())
    english = json.loads((package / "translations" / "en.json").read_text())

    assert strings == english

    # Only the exception raise sites: selectors carry translation keys too.
    raised = {
        match.group(1)
        for source in package.glob("*.py")
        for match in re.finditer(
            r'translation_domain=DOMAIN,\s*translation_key="([a-z_]+)"',
            source.read_text(),
        )
    }
    # Plus the keys chosen at runtime by _failure_translation_key: each defined
    # transport failure gets its own message rather than having str(exc)
    # interpolated into a shared one, so these never appear as literals at a
    # raise site and a purely textual scan would call them orphans (#37).
    from custom_components.zemismart_blinds.cover import (
        _DEFAULT_FAILURE_KEY,
        _TRANSPORT_FAILURE_KEYS,
    )

    raised |= set(_TRANSPORT_FAILURE_KEYS.values()) | {_DEFAULT_FAILURE_KEY}

    # Every raised key has a message, and no message goes unraised.
    assert raised == set(strings["exceptions"])
    for key in raised:
        assert strings["exceptions"][key]["message"]


@pytest.mark.asyncio
async def test_setup_registers_and_releases_the_maintenance_timer(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The RX maintenance sweep has a production caller, and it is released.

    `ZemismartHub.maintain()` shipped with a docstring saying HA drives it
    periodically, but nothing did -- the only callers were tests, so a held
    capture whose command never resumed stayed parked until unrelated RF traffic
    happened to arrive (#42). A test that calls maintain() by hand cannot see
    that the lifecycle wiring is missing, which is exactly how this survived.

    Asserts the registration rather than firing HA's clock: what was missing was
    the wiring, and the callback is invoked here directly to prove it does the
    work it claims to.
    """
    registered: list[tuple[Any, Any]] = []
    released: list[None] = []
    maintained: list[None] = []

    def track_time_interval(
        _hass: HomeAssistant,
        action: Any,
        interval: Any,
        *_args: Any,
        **_kwargs: Any,
    ) -> Callable[[], None]:
        registered.append((action, interval))
        return lambda: released.append(None)

    async def unload(_entry: ConfigEntry[RemoteRuntime], _platforms: list[Any]) -> bool:
        return True

    stub_entry_setup(hass, monkeypatch)
    monkeypatch.setattr(hass.config_entries, "async_unload_platforms", unload)
    monkeypatch.setattr(integration_module, "async_track_time_interval", track_time_interval)
    monkeypatch.setattr(ZemismartHub, "maintain", lambda _self: maintained.append(None))

    entry = config_entry("maintenance-timer")
    add_to_manager(hass, entry)
    assert await async_setup_entry(hass, entry)

    assert len(registered) == 1, "setup must register exactly one maintenance timer"
    action, interval = registered[0]
    assert interval == integration_module.MAINTENANCE_INTERVAL

    # The callback does the work it exists for.
    action(None)
    assert maintained, "the timer callback must reach hub.maintain()"

    assert await async_unload_entry(hass, entry)
    assert released, "the timer must be cancelled when the last entry unloads"


@pytest.mark.asyncio
async def test_setup_registers_entry_bases_before_forwarding_platforms(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The entry's calibration is known to the hub before any cover exists.

    `runtime.initialized` becomes true once the MQTT subscriptions are up, which
    is BEFORE the cover platform is forwarded -- so `send_raw` is callable while
    no RX listener carries the bases yet (#30).

    Asserted at the seam that actually matters: the registration is observed
    from INSIDE the platform forward, and released through the entry's own
    unload. A hub-level test that calls `register_remote_bases` by hand passes
    with the production registration deleted.
    """
    seen_during_forward: list[object] = []

    async def forward(entry_arg: ConfigEntry[RemoteRuntime], _platforms: list[Any]) -> None:
        runtime = cast("DomainRuntime", hass.data[DOMAIN])
        key = entry_arg.runtime_data.remote.key
        seen_during_forward.append(runtime.hub._resolve_remote_bases(key))

    async def unload(_entry: ConfigEntry[RemoteRuntime], _platforms: list[Any]) -> bool:
        return True

    stub_mqtt_subscribe(monkeypatch)
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", forward)
    monkeypatch.setattr(hass.config_entries, "async_unload_platforms", unload)

    entry = config_entry("bases-window")
    add_to_manager(hass, entry)
    assert await async_setup_entry(hass, entry)

    assert seen_during_forward and seen_during_forward[0] is not None, (
        "the bases must be registered BEFORE the cover platform is forwarded"
    )

    runtime = cast("DomainRuntime", hass.data[DOMAIN])
    key = entry.runtime_data.remote.key
    assert runtime.hub._resolve_remote_bases(key) is not None

    assert await async_unload_entry(hass, entry)
    # HA runs the entry's on-unload callbacks after async_unload_entry returns;
    # calling our function alone does not, so drive them the way the config
    # entry machinery does.
    await entry._async_process_on_unload(hass)
    assert runtime.hub._resolve_remote_bases(key) is None, (
        "unload must release the registration through entry.async_on_unload"
    )
