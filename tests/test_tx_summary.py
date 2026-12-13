"""Observation-only UART summaries.

Fixture: joyfulhouse/esphome-rf433-mqtt-bridge@92e4592227f150c2509fd9a31dc5c904b9b64c91.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from homeassistant.components.cover import ATTR_POSITION
from homeassistant.helpers import entity_registry as er

from custom_components.zemismart_blinds import _handle_info, _handle_status
from custom_components.zemismart_blinds.const import DOMAIN
from custom_components.zemismart_blinds.diagnostics import async_get_config_entry_diagnostics
from custom_components.zemismart_blinds.models import BridgeRegistry, DomainRuntime, ZemismartHub
from custom_components.zemismart_blinds.peer_observation import PeerObservations
from custom_components.zemismart_blinds.tx_summary import TxSummaries
from tests.test_cover import attach_cover, attach_family, attach_kitchen_family, detach_family
from tests.test_init import add_to_manager, config_entry, message
from tests.test_models import accept_and_start, action_only_config

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

WIRE = json.loads((Path(__file__).parent / "fixtures/issue_19_wire_contract.json").read_text())
INFO = WIRE["info"]["payload"]
COMPLETE, DEADLINE = (item["payload"] for item in WIRE["tx_summaries"])
BRIDGE = INFO["bridge"]
KEY = (BRIDGE, INFO["boot"], COMPLETE["command_id"])
UNKNOWN = {"evidence": "unknown"}


@pytest.mark.asyncio
@pytest.mark.parametrize("topology", ["complete", "unmodelled", "missing", "interrupted"])
async def test_group_diagnostics_require_same_handoff_on_every_channel(
    hass: HomeAssistant, topology: str
) -> None:
    """Never attribute one member's observations to the rest of a group."""
    publications: list[str] = []
    frames: list[str] = []

    async def publish(topic: str, payload: str) -> None:
        publications.append(topic)
        body = json.loads(payload)
        frames.append(body["raw"])
        accept_and_start(hub, BRIDGE, body)

    registry = BridgeRegistry()
    registry.update_info(BRIDGE, {**INFO, "default": True})
    registry.update_availability(BRIDGE, "online")
    registry.update_info("listener", {"listen": True, "boot": 42})
    registry.update_availability("listener", "online")
    ids = iter((KEY[2], "leaf-stop"))
    hub = ZemismartHub(registry, publish, command_id_factory=lambda: next(ids))
    hass.data[DOMAIN] = DomainRuntime(hub=hub, unsubscribers=[])
    entry = config_entry("remote-entry")
    add_to_manager(hass, entry)
    names = (
        ("slider", "counter", "sink", "kitchen")
        if topology == "unmodelled"
        else ("channel_1", "channel_2", "both")
    )
    for name in names:
        er.async_get(hass).async_get_or_create(
            "cover", DOMAIN, name, config_entry=entry, suggested_object_id=name
        )
    family = (
        await attach_kitchen_family(hass, hub, travel=30)
        if topology == "unmodelled"
        else await attach_family(hass, hub, travel=30)
    )
    first, second, group = family[0], family[1], family[-1]

    async def snapshot() -> dict[str, dict[str, Any]]:
        dump = await async_get_config_entry_diagnostics(hass, entry)
        covers = dump["covers"]
        assert isinstance(covers, list)
        return {cover["entity_id"]: cover for cover in covers}

    def assert_withheld(cover: dict[str, Any]) -> None:
        assert cover["last_command_tx"] == "unknown"
        assert cover["last_command_id"] is None
        assert cover["last_command_bridge"] is None
        assert cover["last_command_boot"] is None
        assert cover["last_command_summary"] == UNKNOWN
        assert cover["last_command_peer_observation"] == {"status": "unavailable"}

    try:
        if topology == "missing":
            group._coordinator.unregister_leaf(second._cover_id)
        await group.async_close_cover()
        summary = {**COMPLETE, "action_requested": 2, "action_handoffs": 2}
        assert hub.handle_status(BRIDGE, summary)
        hub.handle_rx("listener", {"frame": frames[0], "t": 10, "boot": 42})
        await asyncio.sleep(0)
        rows = await snapshot()
        assert rows[first.entity_id]["last_command_summary"]["evidence"] == "handoffs_complete"
        assert rows[first.entity_id]["last_command_peer_observation"]["status"] == "observed"
        assert publications == [f"rf433/{BRIDGE}/tx"]
        if topology in {"unmodelled", "missing"}:
            assert_withheld(rows[group.entity_id])
            return
        for row in rows.values():
            assert row["last_command_id"] == KEY[2]
            assert row["last_command_summary"]["evidence"] == "handoffs_complete"
            assert row["last_command_peer_observation"]["status"] == "observed"
        if topology == "interrupted":
            leaf = hass.states.get(second.entity_id)
            assert leaf is not None
            for state, change in (
                ("unavailable", {}),
                ("unknown", {"last_command_tx": "unknown"}),
                (leaf.state, {"restored": True}),
                (leaf.state, {"last_command_boot": 124}),
                (leaf.state, {"last_command_bridge": "other"}),
                (leaf.state, {"channels": None}),
                (leaf.state, {"remote": "another-remote"}),
            ):
                hass.states.async_set(second.entity_id, state, {**leaf.attributes, **change})
                assert_withheld((await snapshot())[group.entity_id])
            hass.states.async_remove(second.entity_id)
            assert_withheld((await snapshot())[group.entity_id])
            assert publications == [f"rf433/{BRIDGE}/tx"]
            return
        registry.update_info(BRIDGE, {**INFO, "boot": 124})
        assert not hub.handle_status(BRIDGE, summary)
        for row in (await snapshot()).values():
            assert row["last_command_summary"] == UNKNOWN
            assert row["last_command_peer_observation"] == {"status": "unavailable"}
        registry.update_info(BRIDGE, INFO)
        await first.async_stop_cover()
        rows = await snapshot()
        assert rows[first.entity_id]["last_command_id"] == "leaf-stop"
        assert rows[second.entity_id]["last_command_id"] == KEY[2]
        assert rows[second.entity_id]["last_command_summary"]["evidence"] == "handoffs_complete"
        assert_withheld(rows[group.entity_id])
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert_withheld((await snapshot())[group.entity_id])
        assert publications == [f"rf433/{BRIDGE}/tx"] * 2
    finally:
        await detach_family(*family)
        hub.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", ["accepted", "started"])
@pytest.mark.parametrize("wrong_boot", [124, True, 123.0, "123", None])
async def test_conflicting_status_boot_is_not_handoff_evidence(
    hass: HomeAssistant, conflict: str, wrong_boot: object
) -> None:
    """Do not attribute a first handoff to the published boot on contradictory evidence."""
    publications: list[str] = []

    async def publish(topic: str, payload: str) -> None:
        publications.append(topic)
        command = json.loads(payload)["command_id"]
        for status in ("accepted", "started"):
            boot = wrong_boot if status == conflict else KEY[1]
            hub.handle_status(BRIDGE, {"status": status, "command_id": command, "boot": boot})

    registry = BridgeRegistry()
    registry.update_info(BRIDGE, INFO)
    registry.update_availability(BRIDGE, "online")
    hub = ZemismartHub(registry, publish)
    entity = await attach_cover(hass, hub, config=action_only_config())
    try:
        await entity.async_close_cover()
        assert entity.is_closing
        assert entity.extra_state_attributes["last_command_tx"] == "unknown"
        assert entity.extra_state_attributes["last_command_id"] is None
        assert entity.extra_state_attributes["last_command_boot"] is None
        assert publications == [f"rf433/{BRIDGE}/tx"]
    finally:
        await entity.async_will_remove_from_hass()
        hub.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("capable", [False, True])
async def test_wire_summary_is_diagnostic_only(hass: HomeAssistant, capable: bool) -> None:
    """Run the fixture through MQTT, real cover state and the diagnostics download."""
    publications: list[str] = []
    frames: list[str] = []

    async def publish(topic: str, payload: str) -> None:
        publications.append(topic)
        frames.append(json.loads(payload)["raw"])
        accept_and_start(hub, BRIDGE, json.loads(payload))

    hub = ZemismartHub(BridgeRegistry(), publish, command_id_factory=lambda: KEY[2])
    runtime = DomainRuntime(hub=hub, unsubscribers=[])
    hass.data[DOMAIN] = runtime
    info = dict(INFO)
    if not capable:
        del info["caps"]
    _handle_info(runtime, message(WIRE["info"]["topic"], json.dumps(info), retain=True))
    hub.registry.update_availability(BRIDGE, "online")
    hub.registry.update_info("listener", {"listen": True, "boot": 0})
    hub.registry.update_availability("listener", "online")
    entry = config_entry("wire-summary")
    add_to_manager(hass, entry)
    row = er.async_get(hass).async_get_or_create("cover", DOMAIN, "wire", config_entry=entry)
    entity = await attach_cover(hass, hub, config=action_only_config(), entity_id=row.entity_id)

    async def diagnostic(field: str = "last_command_summary") -> Any:
        dump = await async_get_config_entry_diagnostics(hass, entry)
        covers = dump["covers"]
        assert isinstance(covers, list)
        return covers[0][field]

    try:
        await entity.async_close_cover()
        before = hass.states.get(row.entity_id)
        assert before is not None and before.attributes["last_command_boot"] == KEY[1]
        assert await diagnostic() == UNKNOWN
        assert await diagnostic("position_feedback") == "none"
        assert await diagnostic("last_command_coprocessor_completion") == "unknown"
        field = "last_command_peer_observation"
        for peer, boot in ((BRIDGE, 123), ("listener", 1), ("unregistered", 0)):
            hub.handle_rx(peer, {"frame": frames[0], "t": 10, "boot": boot})
        assert await diagnostic(field) == {
            "status": "not_observed",
            "eligible_peers": 1,
            "matches": [],
        }
        for stamp in (20, 20, 21):
            hub.handle_rx("listener", {"frame": frames[0], "t": stamp, "boot": 0})
        assert await diagnostic(field) == {
            "status": "observed",
            "eligible_peers": 1,
            "matches": [{"bridge_id": "listener", "boot": 0, "buttons": ["DOWN"]}],
        }
        topic = WIRE["tx_summaries"][0]["topic"]
        _handle_status(runtime, message(topic, json.dumps(COMPLETE), retain=True))
        assert not hub.handle_status(BRIDGE, {**COMPLETE, "status": "completed"})
        assert await diagnostic() == UNKNOWN
        _handle_status(runtime, message(topic, json.dumps(COMPLETE), retain=False))
        report = await diagnostic()
        if capable:
            assert report["evidence"] == "handoffs_complete"
            assert report["action_handoffs"] == 3
            assert report["t"] == 123456
        else:
            assert report == UNKNOWN
        assert hass.states.get(row.entity_id) is before
        assert before.attributes["last_command_tx"] == "handoff_only"
        hub.registry.update_info(BRIDGE, {**INFO, "boot": 124})
        assert await diagnostic(field) == {"status": "unavailable"}
        assert await diagnostic() == UNKNOWN
        assert publications == [f"rf433/{BRIDGE}/tx"]
    finally:
        await entity.async_will_remove_from_hass()
        hub.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("capable", [False, True])
async def test_truncated_summary_never_controls_a_mixed_fleet(
    hass: HomeAssistant, capable: bool
) -> None:
    """After boot-aware routing, neither absence nor truncation changes the model."""
    publications: list[str] = []
    registry = BridgeRegistry()
    selected = dict(INFO)
    if not capable:
        del selected["caps"]
    registry.update_info(BRIDGE, selected)
    registry.update_info("a-bootless", {"area": INFO["area"]})
    registry.update_info("other", {**INFO, "bridge": "other", "area": "other", "boot": 44})
    for bridge in (BRIDGE, "a-bootless", "other"):
        registry.update_availability(bridge, "online")

    async def publish(topic: str, payload: str) -> None:
        publications.append(topic)
        accept_and_start(hub, BRIDGE, json.loads(payload))

    command = DEADLINE["command_id"]
    hub = ZemismartHub(registry, publish, command_id_factory=lambda: command)
    entity = await attach_cover(hass, hub, config=action_only_config(area_id=INFO["area"]))
    try:
        entity._position = 80
        entity._suspect = True
        await entity.async_set_cover_position(**{ATTR_POSITION: 20})
        state = hass.states.get(entity.entity_id)
        assert state is not None and state.attributes["position_confidence"] == "suspect"
        assert state.attributes["last_command_bridge"] == BRIDGE
        key = (BRIDGE, 123, command)
        assert hub.peer_observations.diagnostics(*key)["status"] == "not_observed"
        assert not hub.handle_status("other", {**DEADLINE, "boot": 44})
        assert hub.handle_status(BRIDGE, DEADLINE) is capable
        assert hub.tx_summaries.diagnostics(*key)["evidence"] == "unknown"
        assert hass.states.get(entity.entity_id) is state
        assert entity.position_confidence == "suspect"
        assert publications == [f"rf433/{BRIDGE}/tx"]
    finally:
        await entity.async_will_remove_from_hass()
        hub.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["completed", "displaced", "disarmed"])
async def test_deadline_is_unknown_even_when_terminal_is_completed(terminal: str) -> None:
    """A summary racing the lifecycle cannot resolve it or suppress a STOP."""
    command = DEADLINE["command_id"]
    publications: list[str] = []

    async def publish(topic: str, payload: str) -> None:
        publications.append(topic)
        assert hub.handle_status(BRIDGE, {**DEADLINE, "terminal": terminal})
        accept_and_start(hub, BRIDGE, json.loads(payload))

    registry = BridgeRegistry()
    registry.update_info(BRIDGE, INFO)
    registry.update_availability(BRIDGE, "online")
    hub = ZemismartHub(registry, publish, command_id_factory=lambda: command)
    try:
        await hub.async_transmit(action_only_config(), "DOWN", stop_after_ms=1000)
        result = hub.tx_summaries.diagnostics(BRIDGE, 123, command)
        assert hub.peer_observations.diagnostics(BRIDGE, 123, command) == {"status": "unavailable"}
        assert result["evidence"] == "unknown"
        assert result["terminal"] == terminal
        assert result["truncation"] == "deadline"
        assert result["action_handoffs"] == 2
        assert result["stop_handoffs"] == 3
        assert not hub.was_displaced(command)
        assert publications == [f"rf433/{BRIDGE}/tx"]
    finally:
        hub.close()


@pytest.mark.parametrize(
    "override",
    [
        {"v": 2},
        {"v": "3"},
        {"v": 3.0},
        {"v": 4},
        {"bridge": "different"},
        {"caps": None},
        {"caps": {"tx_summary": 1}},
        {"caps": {"tx_summary": True, "a0_complete": 0}},
        {"caps": {"tx_summary": "1", "a0_complete": 0}},
        {"caps": {"tx_summary": 1, "a0_complete": False}},
        {"caps": {"tx_summary": 1, "a0_complete": 1}},
    ],
)
def test_capability_must_be_present_at_publish(override: dict[str, object]) -> None:
    registry = BridgeRegistry()
    ledger = TxSummaries(registry)
    registry.update_info(BRIDGE, {**INFO, **override})
    ledger.expect(KEY, {"repeats": 3})
    registry.update_info(BRIDGE, INFO)
    assert not ledger.observe(BRIDGE, KEY[2], COMPLETE)
    assert ledger.diagnostics(*KEY) == UNKNOWN


@pytest.mark.parametrize(
    "override",
    [
        {"boot": 124},
        {"boot": 123.0},
        {"t": True},
        {"t": -1},
        {"t": 2**32},
        {"terminal": []},
        {"terminal": "delivered"},
        {"terminal": "disarmed"},
        {"truncation": {}},
        {"truncation": "deadline"},
        {"truncation": "displaced"},
        {"action_requested": 4, "action_handoffs": 4},
        {"action_handoffs": 2},
        {"action_handoffs": 2, "action_not_handed_off": 1},
        {"action_handoffs": 4, "action_not_handed_off": -1},
        {"trailer_handoffs": False},
        {"trailer_requested": 3, "trailer_handoffs": 3},
        {"stop_requested": 1, "stop_handoffs": 1},
        {"stop_not_handed_off": "0"},
        {"coprocessor_completions": 3},
    ],
)
def test_malformed_or_mismatched_summary_stays_unknown(override: dict[str, object]) -> None:
    registry = BridgeRegistry()
    registry.update_info(BRIDGE, INFO)
    ledger = TxSummaries(registry)
    ledger.expect(KEY, {"repeats": 3})
    assert not ledger.observe(BRIDGE, KEY[2], {**COMPLETE, **override})
    assert ledger.diagnostics(*KEY) == UNKNOWN


def test_only_first_correlated_summary_is_kept() -> None:
    registry = BridgeRegistry()
    registry.update_info(BRIDGE, INFO)
    registry.update_info("peer", {**INFO, "bridge": "peer"})
    hub = ZemismartHub(registry, _unexpected_publish)
    ledger = hub.tx_summaries
    assert not hub.handle_status(BRIDGE, COMPLETE)
    ledger.expect(KEY, {"repeats": 3})
    assert not hub.handle_status("peer", COMPLETE)
    assert not hub.handle_status(BRIDGE, {**COMPLETE, "command_id": "other"})
    for field in COMPLETE:
        incomplete = {key: val for key, val in COMPLETE.items() if key != field}
        assert not hub.handle_status(BRIDGE, incomplete)
    registry.update_info(BRIDGE, {**INFO, "boot": 124})
    assert not hub.handle_status(BRIDGE, COMPLETE)
    assert not hub.handle_status(BRIDGE, {**COMPLETE, "boot": 124})
    registry.update_info(BRIDGE, INFO)
    assert hub.handle_status(BRIDGE, COMPLETE)
    assert not hub.handle_status(BRIDGE, COMPLETE)
    assert not hub.handle_status(BRIDGE, {**COMPLETE, "t": 9})
    assert ledger.diagnostics(*KEY)["t"] == 123456
    assert ledger.diagnostics(BRIDGE, 123, "newer") == UNKNOWN
    registry.update_info(BRIDGE, {})
    assert ledger.diagnostics(*KEY) == UNKNOWN
    hub.close()


async def _unexpected_publish(_topic: str, _payload: str) -> None:
    pytest.fail("telemetry must not publish")


def test_peer_observations_are_session_scoped_and_bounded() -> None:
    registry = BridgeRegistry()
    registry.update_info(BRIDGE, INFO)
    for peer, listen in (("one", True), ("two", True), ("silent", False)):
        registry.update_info(peer, {"boot": 7, "listen": listen})
        registry.update_availability(peer, "online")
    peers = PeerObservations(registry)
    peers.expect(*KEY)
    registry.update_info("one", {"boot": 8, "listen": True})
    for peer, boot in (("one", 7), ("one", 8), ("silent", 7), ("two", 7)):
        peers.observe(BRIDGE, KEY[2], peer, boot, "DOWN")
    assert peers.diagnostics(*KEY) == {
        "status": "observed",
        "eligible_peers": 2,
        "matches": [{"bridge_id": "two", "boot": 7, "buttons": ["DOWN"]}],
    }
    unavailable = {"status": "unavailable"}
    assert peers.diagnostics("other", KEY[1], KEY[2]) == unavailable
    assert peers.diagnostics(BRIDGE, KEY[1], "other") == unavailable
    assert peers.diagnostics(BRIDGE, 124, KEY[2]) == unavailable
    for index in range(128):
        peers.expect(BRIDGE, KEY[1], str(index))
    peers.observe(BRIDGE, KEY[2], "two", 7, "DOWN")
    assert peers.diagnostics(*KEY) == unavailable
    peers.clear()
    assert peers.diagnostics(BRIDGE, 123, "127") == unavailable


def test_trailer_and_retirement_accounting_is_bounded() -> None:
    registry = BridgeRegistry()
    registry.update_info(BRIDGE, INFO)
    ledger = TxSummaries(registry)
    ledger.expect(KEY, {"repeats": 3, "trailer_raw": "fixture"})
    assert not ledger.observe(BRIDGE, KEY[2], COMPLETE)
    stopped = {
        **COMPLETE,
        "terminal": "disarmed",
        "truncation": "disarmed",
        "trailer_requested": 3,
        "trailer_handoffs": 1,
        "trailer_not_handed_off": 2,
    }
    assert ledger.observe(BRIDGE, KEY[2], stopped)
    assert ledger.diagnostics(*KEY)["evidence"] == "unknown"
    for index in range(128):
        ledger.expect((BRIDGE, 123, str(index)), {"repeats": 3})
    assert ledger.diagnostics(*KEY) == UNKNOWN
    assert not ledger.observe(BRIDGE, KEY[2], stopped)
