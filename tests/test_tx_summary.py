"""Observation-only UART summaries.

Fixture: joyfulhouse/esphome-rf433-mqtt-bridge@92e4592227f150c2509fd9a31dc5c904b9b64c91.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from homeassistant.helpers import entity_registry as er

from custom_components.zemismart_blinds import _handle_info, _handle_status
from custom_components.zemismart_blinds.const import DOMAIN
from custom_components.zemismart_blinds.diagnostics import async_get_config_entry_diagnostics
from custom_components.zemismart_blinds.models import BridgeRegistry, DomainRuntime, ZemismartHub
from custom_components.zemismart_blinds.tx_summary import TxSummaries
from tests.test_cover import attach_cover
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
@pytest.mark.parametrize("capable", [False, True])
async def test_wire_summary_is_diagnostic_only(hass: HomeAssistant, capable: bool) -> None:
    """Run the fixture through MQTT, real cover state and the diagnostics download."""
    publications: list[str] = []

    async def publish(topic: str, payload: str) -> None:
        publications.append(topic)
        accept_and_start(hub, BRIDGE, json.loads(payload))

    hub = ZemismartHub(BridgeRegistry(), publish, command_id_factory=lambda: KEY[2])
    runtime = DomainRuntime(hub=hub, unsubscribers=[])
    hass.data[DOMAIN] = runtime
    info = dict(INFO)
    if not capable:
        del info["caps"]
    _handle_info(runtime, message(WIRE["info"]["topic"], json.dumps(info), retain=True))
    hub.registry.update_availability(BRIDGE, "online")
    entry = config_entry("wire-summary")
    add_to_manager(hass, entry)
    row = er.async_get(hass).async_get_or_create("cover", DOMAIN, "wire", config_entry=entry)
    entity = await attach_cover(hass, hub, config=action_only_config(), entity_id=row.entity_id)

    async def summary() -> Any:
        dump = await async_get_config_entry_diagnostics(hass, entry)
        covers = dump["covers"]
        assert isinstance(covers, list)
        return covers[0]["last_command_summary"]

    try:
        await entity.async_close_cover()
        before = hass.states.get(row.entity_id)
        assert before is not None and before.attributes["last_command_boot"] == KEY[1]
        assert await summary() == UNKNOWN
        topic = WIRE["tx_summaries"][0]["topic"]
        _handle_status(runtime, message(topic, json.dumps(COMPLETE), retain=True))
        assert not hub.handle_status(BRIDGE, {**COMPLETE, "status": "completed"})
        assert await summary() == UNKNOWN
        _handle_status(runtime, message(topic, json.dumps(COMPLETE), retain=False))
        report = await summary()
        if capable:
            assert report["evidence"] == "handoffs_complete"
            assert report["action_handoffs"] == 3
            assert report["t"] == 123456
        else:
            assert report == UNKNOWN
        assert hass.states.get(row.entity_id) is before
        assert before.attributes["last_command_tx"] == "handoff_only"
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
