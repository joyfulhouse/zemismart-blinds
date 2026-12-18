"""Bounded, redacted per-command evidence for soak and bench reports (#19).

Each record is a snapshot of what Home Assistant learned about one published
command: whether the bridge reported a UART handoff, the bridge's terminal
``tx_summary``, which peer bridges heard the frame, and coprocessor completion
(not consumed yet, so always ``unknown``). The diagnostics download exports the
records and their counts so an operator can attach one file after a soak.

None of this is control input. Nothing here can publish, retry, reroute, change
repeats or alter a cover's position model, and none of it proves motor receipt.
The words used avoid any delivery claim: a handoff with no peer observation is
counted as exactly that, not as a failure.

Records copy their evidence when it arrives rather than joining the bounded
``TxSummaries`` and ``PeerObservations`` stores later. Those stores refuse to
answer once a bridge reboots, and a soak must still count evidence gathered
before the reboot. Records evicted from the bounded list are folded into the
window's counts first, so totals cover the whole window even when the listed
commands do not.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final, Literal

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

MAX_RECORDS: Final = 256
# A bridge publishes its terminal summary after the last copy, including a
# timed command's STOP train. Until then a missing summary is still pending.
SETTLE_SECONDS: Final = 120.0
SCHEMA_VERSION: Final = 1

type Lifecycle = Literal[
    "published",
    "accepted",
    "handoff",
    "rejected",
    "ack_timeout",
    "start_timeout",
    "cancelled",
    "error",
]
_NOT_HANDED_OFF: Final = frozenset(
    {"rejected", "ack_timeout", "start_timeout", "cancelled", "error"}
)
_COUNT_KEYS: Final = (
    "published",
    "handoff_reported",
    "not_handed_off",
    "awaiting_status",
    "tx_summary.handoffs_complete",
    "tx_summary.truncated",
    "tx_summary.missing",
    "tx_summary.pending",
    "tx_summary.unsupported",
    "peer_observation.observed",
    "peer_observation.not_observed",
    "peer_observation.unavailable",
    "coprocessor_completion.unknown",
    "handoff_without_peer_observation",
    "handoff_without_any_corroboration",
)


@dataclass(slots=True)
class _Record:
    bridge: str
    boot: int
    command_id: str
    published_at: float
    published_monotonic: float
    remote_key: str | None
    channels: tuple[int, ...]
    kind: str
    timed: bool
    summary_capable: bool
    lifecycle: Lifecycle = "published"
    summary: dict[str, object] | None = None
    peer: dict[str, object] = field(default_factory=lambda: {"status": "unavailable"})


def _summary_status(record: _Record, *, settled: bool) -> str:
    """Name the summary state without implying anything about the motor."""
    if not record.summary_capable:
        return "unsupported"
    if record.summary is not None:
        complete = record.summary.get("evidence") == "handoffs_complete"
        return "handoffs_complete" if complete else "truncated"
    return "missing" if settled else "pending"


def _classify(record: _Record, *, settled: bool) -> list[str]:
    """Return the count keys one record contributes."""
    keys = ["published", "coprocessor_completion.unknown"]
    summary = _summary_status(record, settled=settled)
    keys.append(f"tx_summary.{summary}")
    peer = str(record.peer.get("status"))
    keys.append(f"peer_observation.{peer}")
    if record.lifecycle == "handoff":
        keys.append("handoff_reported")
        if peer != "observed":
            keys.append("handoff_without_peer_observation")
            if summary != "handoffs_complete":
                keys.append("handoff_without_any_corroboration")
    elif record.lifecycle in _NOT_HANDED_OFF:
        keys.append("not_handed_off")
    else:
        keys.append("awaiting_status")
    return keys


def _nest(flat: Mapping[str, int]) -> dict[str, object]:
    """Turn ``tx_summary.missing`` style keys into nested sections."""
    result: dict[str, object] = {}
    for key in _COUNT_KEYS:
        value = flat.get(key, 0)
        section, _, name = key.partition(".")
        if name:
            nested = result.setdefault(section, {})
            assert isinstance(nested, dict)
            nested[name] = value
        else:
            result[key] = value
    return result


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, UTC).isoformat(timespec="seconds")


class CommandEvidenceLog:
    """Only local publications allocate records; MQTT input can only annotate them."""

    def __init__(self, now: Callable[[], float], monotonic_now: Callable[[], float]) -> None:
        """Start a window at construction time."""
        self._now = now
        self._monotonic_now = monotonic_now
        self._records: dict[tuple[str, str], _Record] = {}
        self._folded: dict[str, dict[str, int]] = {}
        self._window_started = now()
        self._window_started_monotonic = monotonic_now()

    def record_publish(
        self,
        *,
        bridge: str,
        boot: int,
        command_id: str,
        remote_key: str | None,
        channels: tuple[int, ...],
        kind: str,
        timed: bool,
        summary_capable: bool,
        peer: Mapping[str, object],
    ) -> None:
        """Allocate one record at the final publish boundary."""
        key = (bridge, command_id)
        if key in self._records:
            return
        self._records[key] = _Record(
            bridge=bridge,
            boot=boot,
            command_id=command_id,
            published_at=self._now(),
            published_monotonic=self._monotonic_now(),
            remote_key=remote_key,
            channels=channels,
            kind=kind,
            timed=timed,
            summary_capable=summary_capable,
            peer=dict(peer),
        )
        while len(self._records) > MAX_RECORDS:
            oldest = self._records.pop(next(iter(self._records)))
            counts = self._folded.setdefault(oldest.bridge, {})
            for count_key in _classify(oldest, settled=True):
                counts[count_key] = counts.get(count_key, 0) + 1

    def record_lifecycle(self, bridge: str, command_id: str, lifecycle: Lifecycle) -> None:
        """Advance a record; a later failure never erases a reported handoff."""
        record = self._records.get((bridge, command_id))
        if record is None or record.lifecycle == "handoff":
            return
        record.lifecycle = lifecycle

    def record_summary(self, bridge: str, command_id: str, summary: Mapping[str, object]) -> None:
        """Copy the first accepted summary; replays cannot replace it."""
        record = self._records.get((bridge, command_id))
        if record is not None and record.summary is None:
            record.summary = dict(summary)

    def record_peer(self, bridge: str, command_id: str, peer: Mapping[str, object]) -> None:
        """Keep the newest positive peer report, never downgrade one."""
        record = self._records.get((bridge, command_id))
        if record is not None and peer.get("status") == "observed":
            record.peer = dict(peer)

    def boot_of(self, bridge: str, command_id: str) -> int | None:
        """Return the publish boot of a retained record."""
        record = self._records.get((bridge, command_id))
        return record.boot if record is not None else None

    def reset(self) -> None:
        """Start a fresh soak window."""
        self._records.clear()
        self._folded.clear()
        self._window_started = self._now()
        self._window_started_monotonic = self._monotonic_now()

    def export(self, pseudonym: Callable[[str], str]) -> dict[str, object]:
        """Return the window's counts and retained commands, with no RF identity."""
        now = self._now()
        now_monotonic = self._monotonic_now()
        by_bridge: dict[str, dict[str, int]] = {
            bridge: dict(counts) for bridge, counts in self._folded.items()
        }
        commands: list[dict[str, object]] = []
        for record in self._records.values():
            age = max(0.0, now_monotonic - record.published_monotonic)
            settled = age >= SETTLE_SECONDS
            counts = by_bridge.setdefault(record.bridge, {})
            for count_key in _classify(record, settled=settled):
                counts[count_key] = counts.get(count_key, 0) + 1
            commands.append(
                {
                    "published_at": _iso(record.published_at),
                    "age_seconds": round(age, 1),
                    "bridge_id": record.bridge,
                    "boot": record.boot,
                    "command_id": record.command_id,
                    "remote": (
                        pseudonym(record.remote_key) if record.remote_key is not None else None
                    ),
                    "channels": list(record.channels),
                    "kind": record.kind,
                    "timed": record.timed,
                    "lifecycle": record.lifecycle,
                    "tx_summary_status": _summary_status(record, settled=settled),
                    "tx_summary": (
                        dict(record.summary)
                        if record.summary is not None
                        else {"evidence": "unknown"}
                    ),
                    "peer_observation": dict(record.peer),
                    "coprocessor_completion": "unknown",
                }
            )
        totals: dict[str, int] = {}
        for counts in by_bridge.values():
            for count_key, value in counts.items():
                totals[count_key] = totals.get(count_key, 0) + value
        return {
            "schema": SCHEMA_VERSION,
            "window_started": _iso(self._window_started),
            "window_seconds": round(max(0.0, now_monotonic - self._window_started_monotonic), 1),
            "generated_at": _iso(now),
            "retained_limit": MAX_RECORDS,
            "settle_seconds": SETTLE_SECONDS,
            "counts": _nest(totals),
            "by_bridge": {bridge: _nest(by_bridge[bridge]) for bridge in sorted(by_bridge)},
            "commands": commands,
        }
