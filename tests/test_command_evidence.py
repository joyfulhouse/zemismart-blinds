"""Soak/bench evidence export for #19: observation only, redacted, window-scoped."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any

import pytest
from homeassistant.components import mqtt
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from custom_components.zemismart_blinds import (
    _handle_info,
    _handle_status,
    async_setup,
    async_setup_entry,
)
from custom_components.zemismart_blinds.command_evidence import (
    MAX_RECORDS,
    SETTLE_SECONDS,
    CommandEvidenceLog,
)
from custom_components.zemismart_blinds.const import DOMAIN, SERVICE_RESET_COMMAND_EVIDENCE
from custom_components.zemismart_blinds.diagnostics import async_get_config_entry_diagnostics
from custom_components.zemismart_blinds.models import BridgeRegistry, DomainRuntime, ZemismartHub
from tests.clocks import SteppableClocks
from tests.synthetic import TEST_PREFIX, TEST_REMOTE_ID
from tests.test_cover import attach_cover
from tests.test_init import add_to_manager, capture_mqtt_subscribe, config_entry, message
from tests.test_models import accepted, action_only_config, started
from tests.test_tx_summary import BRIDGE, COMPLETE, DEADLINE, INFO, KEY, WIRE

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

    from custom_components.zemismart_blinds.models import RemoteRuntime

_FORBIDDEN_WORDS = ("success", "delivered", "verified", "motor_ack", "confirmed")
_NOT_OBSERVED = {"status": "not_observed", "eligible_peers": 1, "matches": []}


def _log(clocks: SteppableClocks) -> CommandEvidenceLog:
    return CommandEvidenceLog(clocks.wall_now, clocks.monotonic_now)


def _publish(log: CommandEvidenceLog, command: str, **overrides: Any) -> None:
    fields: dict[str, Any] = {
        "bridge": "bridge-a",
        "boot": 7,
        "command_id": command,
        "remote_key": "a1b2c3:42",
        "channels": (1,),
        "kind": "movement",
        "stop_after_ms": None,
        "summary_capable": True,
        "peer": _NOT_OBSERVED,
    }
    fields.update(overrides)
    log.record_publish(**fields)


def _counts(export: dict[str, object]) -> dict[str, Any]:
    counts = export["counts"]
    assert isinstance(counts, dict)
    return counts


def test_counts_name_handoffs_without_heard_corroboration() -> None:
    """Each lifecycle and evidence combination lands in exactly one bucket."""
    clocks = SteppableClocks()
    log = _log(clocks)
    _publish(log, "heard")
    _publish(log, "summarised")
    _publish(log, "silent")
    _publish(log, "rejected")
    _publish(log, "in-flight", summary_capable=False, peer={"status": "unavailable"})
    for command in ("heard", "summarised", "silent"):
        log.record_lifecycle("bridge-a", command, "accepted")
        log.record_lifecycle("bridge-a", command, "handoff")
    log.record_lifecycle("bridge-a", "rejected", "rejected")
    log.record_peer("bridge-a", "heard", {"status": "observed", "eligible_peers": 1})
    log.record_summary("bridge-a", "summarised", {"evidence": "handoffs_complete"})

    counts = _counts(log.export(str))
    assert counts["published"] == 5
    assert counts["handoff_reported"] == 3
    assert counts["no_handoff_reported"] == 1
    assert counts["awaiting_status"] == 1
    assert counts["handoff_without_peer_observation"] == 2
    assert counts["handoff_without_any_corroboration"] == 1
    assert counts["tx_summary"] == {
        "handoffs_complete": 1,
        "truncated": 0,
        "missing": 0,
        "pending": 2,
        # A rejected command owes no summary, so it can never count as lost.
        "not_expected": 1,
        "unsupported": 1,
    }
    assert counts["peer_observation"] == {"observed": 1, "not_observed": 3, "unavailable": 1}
    assert counts["coprocessor_completion"] == {"unknown": 5}

    clocks.advance(SETTLE_SECONDS)
    settled = _counts(log.export(str))["tx_summary"]
    assert settled["missing"] == 2
    assert settled["not_expected"] == 1
    assert settled["pending"] == 0


@pytest.mark.parametrize(
    ("steps", "expected"),
    [
        (("rejected",), "not_expected"),
        (("ack_timeout",), "not_expected"),
        (("error",), "not_expected"),
        (("accepted", "start_timeout"), "missing"),
        (("accepted", "cancelled"), "missing"),
        (("displaced",), "missing"),
    ],
)
def test_a_scheduled_command_still_owes_its_summary(steps: tuple[str, ...], expected: str) -> None:
    """Only a command the bridge never scheduled is excused from a terminal summary."""
    clocks = SteppableClocks()
    log = _log(clocks)
    _publish(log, "cmd")
    for step in steps:
        log.record_lifecycle("bridge-a", "cmd", step)  # type: ignore[arg-type]
    before = _counts(log.export(str))
    assert before["no_handoff_reported"] == 1
    assert before["tx_summary"]["pending" if expected == "missing" else expected] == 1
    clocks.advance(SETTLE_SECONDS)
    assert _counts(log.export(str))["tx_summary"][expected] == 1


def test_a_late_summary_shows_a_handoff_the_lifecycle_never_reported() -> None:
    """A start timeout is HA giving up, not proof the bridge did nothing."""
    log = _log(SteppableClocks())
    _publish(log, "late")
    log.record_lifecycle("bridge-a", "late", "accepted")
    log.record_lifecycle("bridge-a", "late", "start_timeout")
    log.record_summary(
        "bridge-a",
        "late",
        {"evidence": "handoffs_complete", "action_handoffs": 3, "stop_handoffs": 0},
    )
    counts = _counts(log.export(str))
    assert counts["no_handoff_reported"] == 0
    assert counts["handoff_reported"] == 0
    assert counts["handoff_from_summary_only"] == 1
    assert counts["tx_summary"]["handoffs_complete"] == 1
    assert counts["handoff_without_peer_observation"] == 1
    assert counts["handoff_without_any_corroboration"] == 0


def test_a_timed_command_waits_for_its_stop_deadline_before_missing() -> None:
    """The STOP train ends at the deadline, so the summary cannot be overdue before it."""
    clocks = SteppableClocks()
    log = _log(clocks)
    _publish(log, "timed", stop_after_ms=600_000)
    log.record_lifecycle("bridge-a", "timed", "handoff")
    clocks.advance(SETTLE_SECONDS + 1)
    export = log.export(str)
    commands = export["commands"]
    assert isinstance(commands, list) and commands[0]["timed"] is True
    assert _counts(export)["tx_summary"]["pending"] == 1
    clocks.advance(600)
    assert _counts(log.export(str))["tx_summary"]["missing"] == 1


def test_evidence_is_first_wins_and_never_downgraded() -> None:
    """Replays and later failures cannot rewrite what was already learned."""
    log = _log(SteppableClocks())
    _publish(log, "one")
    log.record_lifecycle("bridge-a", "one", "handoff")
    log.record_lifecycle("bridge-a", "one", "cancelled")
    log.record_summary("bridge-a", "one", {"evidence": "unknown", "truncation": "deadline"})
    log.record_summary("bridge-a", "one", {"evidence": "handoffs_complete"})
    observed = {"status": "observed", "eligible_peers": 2, "matches": [{"bridge_id": "b"}]}
    log.record_peer("bridge-a", "one", observed)
    log.record_peer("bridge-a", "one", {"status": "unavailable"})
    log.record_peer("bridge-a", "one", _NOT_OBSERVED)
    # Unknown commands allocate nothing: MQTT input can only annotate.
    log.record_summary("bridge-a", "never-published", {"evidence": "handoffs_complete"})
    log.record_peer("bridge-b", "one", observed)
    log.record_lifecycle("bridge-b", "one", "handoff")

    export = log.export(str)
    commands = export["commands"]
    assert isinstance(commands, list) and len(commands) == 1
    record = commands[0]
    assert record["lifecycle"] == "handoff"
    assert record["tx_summary_status"] == "truncated"
    assert record["peer_observation"] == observed
    assert record["coprocessor_completion"] == "unknown"
    assert _counts(export)["handoff_reported"] == 1


def test_evicted_records_still_count_toward_the_window() -> None:
    """The listed commands are bounded; the window's totals are not."""
    clocks = SteppableClocks()
    log = _log(clocks)
    total = MAX_RECORDS + 10
    for index in range(total):
        bridge = "bridge-a" if index % 2 else "bridge-b"
        _publish(log, f"c{index}", bridge=bridge)
        log.record_lifecycle(bridge, f"c{index}", "handoff")
    export = log.export(str)
    commands = export["commands"]
    assert isinstance(commands, list) and len(commands) == MAX_RECORDS
    assert commands[0]["command_id"] == "c10"
    counts = _counts(export)
    assert counts["published"] == total
    assert counts["handoff_without_peer_observation"] == total
    # Evicted inside their settle time, they are folded as pending, not lost.
    assert counts["tx_summary"]["missing"] == 0
    assert counts["tx_summary"]["pending"] == total
    by_bridge = export["by_bridge"]
    assert isinstance(by_bridge, dict)
    assert by_bridge["bridge-a"]["published"] + by_bridge["bridge-b"]["published"] == total

    clocks.advance(SETTLE_SECONDS)
    for index in range(10):
        _publish(log, f"late{index}")
        log.record_lifecycle("bridge-a", f"late{index}", "handoff")
    # Settled records evicted now can never receive a summary: they are missing.
    late = _counts(log.export(str))["tx_summary"]
    assert late["missing"] == MAX_RECORDS
    assert late["pending"] == 20

    clocks.advance(30)
    log.reset()
    reset = log.export(str)
    assert reset["commands"] == []
    assert _counts(reset)["published"] == 0
    assert reset["window_seconds"] == 0.0
    assert reset["window_started"] == reset["generated_at"]


@pytest.mark.asyncio
async def test_wire_evidence_survives_a_reboot_and_never_drives_rf(hass: HomeAssistant) -> None:
    """Run the #19 wire fixture through a real cover into the diagnostics export."""
    publications: list[str] = []
    frames: list[str] = []
    clocks = SteppableClocks()

    async def publish(topic: str, payload: str) -> None:
        publications.append(topic)
        body = json.loads(payload)
        frames.append(body["raw"])
        assert hub.handle_status(BRIDGE, accepted(body))
        assert hub.handle_status(BRIDGE, started(body))

    hub = ZemismartHub(
        BridgeRegistry(), publish, command_id_factory=lambda: KEY[2], **clocks.as_kwargs()
    )
    runtime = DomainRuntime(hub=hub, unsubscribers=[])
    hass.data[DOMAIN] = runtime
    _handle_info(runtime, message(WIRE["info"]["topic"], json.dumps(INFO), retain=True))
    hub.registry.update_availability(BRIDGE, "online")
    hub.registry.update_info("listener", {"listen": True, "boot": 0})
    hub.registry.update_availability("listener", "online")
    entry = config_entry("evidence")
    add_to_manager(hass, entry)
    row = er.async_get(hass).async_get_or_create("cover", DOMAIN, "wire", config_entry=entry)
    entity = await attach_cover(hass, hub, config=action_only_config(), entity_id=row.entity_id)

    async def evidence() -> dict[str, Any]:
        dump = await async_get_config_entry_diagnostics(hass, entry)
        section = dump["command_evidence"]
        assert isinstance(section, dict)
        return section

    try:
        await entity.async_close_cover()
        state = hass.states.get(row.entity_id)
        assert state is not None
        section = await evidence()
        counts = section["counts"]
        assert counts["handoff_reported"] == 1
        assert counts["handoff_without_any_corroboration"] == 1
        record = section["commands"][0]
        assert record["bridge_id"] == BRIDGE
        assert record["boot"] == INFO["boot"]
        assert record["command_id"] == KEY[2]
        assert record["kind"] == "movement"
        assert record["peer_observation"] == _NOT_OBSERVED
        # The remote label is this dump's pseudonym, shared with the covers section.
        dump = await async_get_config_entry_diagnostics(hass, entry)
        covers = dump["covers"]
        assert isinstance(covers, list)
        assert record["remote"] == covers[0]["remote"] == "remote-1"

        hub.handle_rx("listener", {"frame": frames[0], "t": 20, "boot": 0})
        topic = WIRE["tx_summaries"][0]["topic"]
        _handle_status(runtime, message(topic, json.dumps(COMPLETE), retain=False))
        # A different command's summary never lands on this record.
        assert not hub.handle_status(BRIDGE, DEADLINE)
        # Reboot the transmitter: the per-cover fields go unknown, the soak keeps its copy.
        hub.registry.update_info(BRIDGE, {**INFO, "boot": 124})
        section = await evidence()
        record = section["commands"][0]
        assert record["tx_summary_status"] == "handoffs_complete"
        assert record["tx_summary"]["action_handoffs"] == 3
        assert record["peer_observation"]["status"] == "observed"
        assert section["counts"]["handoff_without_peer_observation"] == 0
        assert section["counts"]["coprocessor_completion"] == {"unknown": 1}

        text = json.dumps(section).lower()
        for word in _FORBIDDEN_WORDS:
            assert word not in text
        for secret in (
            f"{TEST_PREFIX:06x}",
            f"{TEST_PREFIX:06x}:{TEST_REMOTE_ID:02x}",
            frames[0].lower(),
        ):
            assert secret not in text
        # Evidence is annotation only: one command, one publication, cover state untouched.
        assert publications == [f"rf433/{BRIDGE}/tx"]
        assert hass.states.get(row.entity_id) is state
    finally:
        await entity.async_will_remove_from_hass()
        hub.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "lifecycle"),
    [
        ("rejected", "rejected"),
        (None, "ack_timeout"),
        ("accepted", "start_timeout"),
        ("displaced", "displaced"),
    ],
)
async def test_published_commands_that_never_hand_off_are_counted(
    status: str | None, lifecycle: str
) -> None:
    """Rejections and timeouts are listed as not handed off, never retried."""
    publications: list[str] = []

    async def publish(topic: str, payload: str) -> None:
        publications.append(topic)
        body = json.loads(payload)
        if status is not None:
            assert hub.handle_status(BRIDGE, {"status": status, "command_id": body["command_id"]})

    registry = BridgeRegistry()
    registry.update_info(BRIDGE, {**INFO, "default": True})
    registry.update_availability(BRIDGE, "online")
    hub = ZemismartHub(
        registry,
        publish,
        command_id_factory=lambda: "lost",
        ack_timeout=0.01,
        started_timeout=0.01,
    )
    try:
        with pytest.raises(RuntimeError):
            await hub.async_send_raw(BRIDGE, _raw_frame(), 1)
        section = hub.command_evidence.export(str)
        counts = section["counts"]
        assert isinstance(counts, dict)
        assert counts["no_handoff_reported"] == 1
        assert counts["handoff_reported"] == 0
        commands = section["commands"]
        assert isinstance(commands, list)
        assert commands[0]["lifecycle"] == lifecycle
        await asyncio.sleep(0)
        assert publications == [f"rf433/{BRIDGE}/tx"]
    finally:
        hub.close()


def _raw_frame() -> str:
    """Build one valid B0 frame from the shared action-only test identity."""
    from custom_components.zemismart_blinds.codec import encode_b0, make_payload

    config = action_only_config()
    assert config.remote.bases is not None
    payload = make_payload(
        config.remote.prefix, config.remote.remote_id, (1,), "DOWN", bases=config.remote.bases
    )
    return encode_b0(payload)


@pytest.mark.asyncio
async def test_reset_service_starts_a_new_window_without_mqtt(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The admin reset clears the soak window and publishes nothing."""
    published: list[str] = []

    async def publish(
        _hass: HomeAssistant, topic: str, _payload: str, *, qos: int, retain: bool
    ) -> None:
        published.append(topic)

    async def forward(_entry: ConfigEntry[RemoteRuntime], _platforms: list[Any]) -> None:
        return

    capture_mqtt_subscribe(monkeypatch)
    monkeypatch.setattr(mqtt, "async_publish", publish)
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", forward)
    assert await async_setup(hass, {})
    with pytest.raises(HomeAssistantError) as unloaded:
        await hass.services.async_call(DOMAIN, SERVICE_RESET_COMMAND_EVIDENCE, {}, blocking=True)
    assert unloaded.value.translation_key == "no_runtime_loaded"

    entry = config_entry("one")
    add_to_manager(hass, entry)
    await async_setup_entry(hass, entry)
    runtime = hass.data[DOMAIN]
    assert isinstance(runtime, DomainRuntime)
    _publish(runtime.hub.command_evidence, "before-reset")
    assert _counts(runtime.hub.command_evidence.export(str))["published"] == 1

    await hass.services.async_call(DOMAIN, SERVICE_RESET_COMMAND_EVIDENCE, {}, blocking=True)

    assert _counts(runtime.hub.command_evidence.export(str))["published"] == 0
    assert published == []


@pytest.mark.asyncio
async def test_a_failed_broker_publish_is_not_left_awaiting_status() -> None:
    """The record exists at the publish boundary, so a broker error still classifies it."""

    async def publish(_topic: str, _payload: str) -> None:
        msg = "broker unavailable"
        raise ConnectionError(msg)

    registry = BridgeRegistry()
    registry.update_info(BRIDGE, {**INFO, "default": True})
    registry.update_availability(BRIDGE, "online")
    hub = ZemismartHub(registry, publish, command_id_factory=lambda: "broker")
    try:
        with pytest.raises(OSError, match="broker unavailable"):
            await hub.async_send_raw(BRIDGE, _raw_frame(), 1)
        section = hub.command_evidence.export(str)
        counts = section["counts"]
        assert isinstance(counts, dict)
        assert counts["awaiting_status"] == 0
        assert counts["no_handoff_reported"] == 1
        commands = section["commands"]
        assert isinstance(commands, list)
        assert commands[0]["lifecycle"] == "error"
    finally:
        hub.close()
