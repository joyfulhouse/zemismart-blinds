"""Bounded, diagnostic-only observations of bridge UART handoffs."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from .config_models import MAX_REPEATS

if TYPE_CHECKING:
    from collections.abc import Mapping

    from .bridge_registry import BridgeRegistry

_MAX_COMMANDS: Final = 128
_PHASES: Final = ("action", "trailer", "stop")
type _Key = tuple[str, int, str]


@dataclass(slots=True)
class _Observation:
    requested: tuple[int, int, int]
    summary: dict[str, object] | None = None


def _parse(
    payload: Mapping[str, object], requested: tuple[int, int, int]
) -> dict[str, object] | None:
    """Require conserved, strictly typed tallies for the exact published body."""
    stamp = payload.get("t")
    terminal = payload.get("terminal")
    truncation = payload.get("truncation")
    if (
        type(stamp) is not int
        or not 0 <= stamp < 2**32
        or terminal not in ("completed", "displaced", "disarmed")
        or "truncation" not in payload
        or truncation not in (None, "deadline", "displaced", "disarmed")
        or "coprocessor_completions" in payload
        or "coprocessor_unknown" in payload
    ):
        return None
    result: dict[str, object] = {"t": stamp, "terminal": terminal, "truncation": truncation}
    for phase, expected in zip(_PHASES, requested, strict=True):
        total = payload.get(f"{phase}_requested")
        sent = payload.get(f"{phase}_handoffs")
        missed = payload.get(f"{phase}_not_handed_off")
        if (
            type(total) is not int
            or type(sent) is not int
            or type(missed) is not int
            or total != expected
            or min(sent, missed) < 0
            or total != sent + missed
            or (truncation is None and missed != 0)
        ):
            return None
        result[f"{phase}_requested"] = total
        result[f"{phase}_handoffs"] = sent
        result[f"{phase}_not_handed_off"] = missed
    if truncation is None:
        if terminal != "completed":
            return None
    elif truncation == "deadline":
        if not requested[2] or not (
            result["action_not_handed_off"] or result["trailer_not_handed_off"]
        ):
            return None
    elif truncation != terminal:
        return None
    if terminal == "completed" and result["stop_not_handed_off"]:
        return None
    result["evidence"] = "handoffs_complete" if truncation is None else "unknown"
    return result


class TxSummaries:
    """Only local publications allocate entries. MQTT replay never replaces a summary."""

    def __init__(self, registry: BridgeRegistry) -> None:
        self._registry = registry
        self._entries: dict[_Key, _Observation] = {}

    def expect(self, key: _Key, body: Mapping[str, object]) -> None:
        """Snapshot capability and phase demand at the final publish boundary."""
        bridge, boot, _ = key
        repeats = body.get("repeats")
        if (
            self._registry.summary_boot(bridge) != boot
            or type(repeats) is not int
            or not 1 <= repeats <= MAX_REPEATS
        ):
            return
        requested = (
            repeats,
            repeats if "trailer_raw" in body else 0,
            repeats if "stop_raw" in body else 0,
        )
        self._entries.setdefault(key, _Observation(requested))
        if len(self._entries) > _MAX_COMMANDS:
            del self._entries[next(iter(self._entries))]

    def observe(self, bridge: str, command: str, payload: Mapping[str, object]) -> bool:
        """Accept the first valid terminal report for a locally published command."""
        boot = payload.get("boot")
        if type(boot) is not int or self._registry.summary_boot(bridge) != boot:
            return False
        entry = self._entries.get((bridge, boot, command))
        if entry is None or entry.summary is not None:
            return False
        entry.summary = _parse(payload, entry.requested)
        return entry.summary is not None

    def diagnostics(self, bridge: object, boot: object, command: object) -> dict[str, object]:
        """Never link a report across a boot change or to uncorrelated cover state."""
        if (
            isinstance(bridge, str)
            and type(boot) is int
            and isinstance(command, str)
            and self._registry.summary_boot(bridge) == boot
            and (entry := self._entries.get((bridge, boot, command)))
            and entry.summary is not None
        ):
            return dict(entry.summary)
        return {"evidence": "unknown"}

    def clear(self) -> None:
        """Drop session-local observations when the hub shuts down."""
        self._entries.clear()
