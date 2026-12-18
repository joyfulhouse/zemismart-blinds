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
# timed command's STOP train. A record waits this long after publication, plus
# its own STOP deadline, before a summary that never came counts as missing.
SETTLE_SECONDS: Final = 120.0
SCHEMA_VERSION: Final = 1

type Lifecycle = Literal[
    "published",
    "accepted",
    "handoff",
    "rejected",
    "ack_timeout",
    "start_timeout",
    "displaced",
    "cancelled",
    "error",
]
# Home Assistant stopped waiting without a `started` status. That is not proof
# the bridge never handed the command off: a late summary can still show it.
_NO_HANDOFF_REPORTED: Final = frozenset(
    {"rejected", "ack_timeout", "start_timeout", "displaced", "cancelled", "error"}
)
_COUNT_KEYS: Final = (
    "published",
    "handoff_reported",
    "handoff_from_summary_only",
    "no_handoff_reported",
    "awaiting_status",
    "tx_summary.handoffs_complete",
    "tx_summary.truncated",
    "tx_summary.missing",
    "tx_summary.pending",
    "tx_summary.not_expected",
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
    stop_after_ms: int | None
    summary_capable: bool
    lifecycle: Lifecycle = "published"
    # The bridge scheduled this command (`accepted`, or displaced after
    # scheduling), so a capable bridge owes a terminal summary even if
    # `started` never arrived.
    scheduled: bool = False
    summary: dict[str, object] | None = None
    peer: dict[str, object] = field(default_factory=lambda: {"status": "unavailable"})

    @property
    def settle_seconds(self) -> float:
        """Allow a timed command's STOP deadline before a summary is overdue."""
        return SETTLE_SECONDS + (self.stop_after_ms or 0) / 1_000


def _summary_handoffs(record: _Record) -> int:
    """Count the UART handoffs an accepted summary reports, in every phase."""
    if record.summary is None:
        return 0
    return sum(
        value
        for phase in ("action", "trailer", "stop")
        if type(value := record.summary.get(f"{phase}_handoffs")) is int
    )


def _summary_status(record: _Record, *, settled: bool) -> str:
    """Name the summary state without implying anything about the motor."""
    if not record.summary_capable:
        return "unsupported"
    if record.summary is not None:
        complete = record.summary.get("evidence") == "handoffs_complete"
        return "handoffs_complete" if complete else "truncated"
    if record.lifecycle in _NO_HANDOFF_REPORTED and not record.scheduled:
        # Rejected, never acknowledged or never published: the bridge did not
        # schedule the command, so it owes no summary.
        return "not_expected"
    owed = record.lifecycle in _NO_HANDOFF_REPORTED or record.lifecycle == "handoff"
    return "missing" if settled and owed else "pending"


def _classify(record: _Record, *, settled: bool) -> list[str]:
    """Return the count keys one record contributes."""
    keys = ["published", "coprocessor_completion.unknown"]
    summary = _summary_status(record, settled=settled)
    keys.append(f"tx_summary.{summary}")
    peer = str(record.peer.get("status"))
    keys.append(f"peer_observation.{peer}")
    if record.lifecycle == "handoff":
        keys.append("handoff_reported")
    elif _summary_handoffs(record):
        keys.append("handoff_from_summary_only")
    elif record.lifecycle in _NO_HANDOFF_REPORTED:
        keys.append("no_handoff_reported")
        return keys
    else:
        keys.append("awaiting_status")
        return keys
    if peer != "observed":
        keys.append("handoff_without_peer_observation")
        if summary != "handoffs_complete":
            keys.append("handoff_without_any_corroboration")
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
        stop_after_ms: int | None,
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
            stop_after_ms=stop_after_ms,
            summary_capable=summary_capable,
            peer=dict(peer),
        )
        while len(self._records) > MAX_RECORDS:
            oldest = self._records.pop(next(iter(self._records)))
            counts = self._folded.setdefault(oldest.bridge, {})
            # No later summary can reach an evicted record, but one still inside
            # its settle time is reported as pending rather than lost.
            age = self._monotonic_now() - oldest.published_monotonic
            for count_key in _classify(oldest, settled=age >= oldest.settle_seconds):
                counts[count_key] = counts.get(count_key, 0) + 1

    def record_lifecycle(self, bridge: str, command_id: str, lifecycle: Lifecycle) -> None:
        """Advance a record; a later failure never erases a reported handoff."""
        record = self._records.get((bridge, command_id))
        if record is None or record.lifecycle == "handoff":
            return
        if lifecycle in ("accepted", "displaced"):
            record.scheduled = True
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
            settled = age >= record.settle_seconds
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
                    "timed": record.stop_after_ms is not None,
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
