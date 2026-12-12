"""Diagnostic matches between peer captures and local command windows."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from .bridge_registry import BridgeRegistry

_MAX_COMMANDS: Final = 128


@dataclass(slots=True)
class _Window:
    boot: int
    listeners: dict[str, int]
    matches: dict[str, set[str]] = field(default_factory=dict)


class PeerObservations:
    """Only local publications allocate windows; RX cannot add arbitrary peer IDs."""

    def __init__(self, registry: BridgeRegistry) -> None:
        self._registry = registry
        self._windows: dict[tuple[str, str], _Window] = {}

    def expect(self, bridge: str, boot: int, command: str) -> None:
        """Snapshot potential listeners independently of terminal-summary support."""
        listeners = {
            peer.bridge_id: peer.boot
            for peer in self._registry.bridges
            if peer.bridge_id != bridge
            and peer.online
            and peer.listen is True
            and peer.boot is not None
            and 0 <= peer.boot < 2**32
        }
        self._windows[bridge, command] = _Window(boot, listeners)
        if len(self._windows) > _MAX_COMMANDS:
            del self._windows[next(iter(self._windows))]

    def observe(self, bridge: str, command: str, peer: str, boot: int, button: str) -> None:
        """Deduplicate matching buttons, never infer a count of physical transmissions."""
        window = self._windows.get((bridge, command))
        if (
            window is not None
            and window.listeners.get(peer) == boot
            and self._registry.matches_boot(peer, boot)
            and self._registry.matches_boot(bridge, window.boot)
        ):
            window.matches.setdefault(peer, set()).add(button)

    def diagnostics(self, bridge: object, boot: object, command: object) -> dict[str, object]:
        """Expose only evidence for the cover's current command and transmitter boot."""
        if (
            not isinstance(bridge, str)
            or type(boot) is not int
            or not isinstance(command, str)
            or not self._registry.matches_boot(bridge, boot)
            or (window := self._windows.get((bridge, command))) is None
            or window.boot != boot
            or not window.listeners
        ):
            return {"status": "unavailable"}
        return {
            "status": "observed" if window.matches else "not_observed",
            "eligible_peers": len(window.listeners),
            "matches": [
                {"bridge_id": peer, "boot": window.listeners[peer], "buttons": sorted(buttons)}
                for peer, buttons in sorted(window.matches.items())
            ],
        }

    def clear(self) -> None:
        """Forget every observation when its hub closes."""
        self._windows.clear()
