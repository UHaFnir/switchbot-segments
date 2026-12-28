"""Steuerung eines Strips ueber das pySwitchbot-Geraet der Core-Integration.

Einziger Schreibweg zum Strip. Alle Auftraege laufen unter einem Lock, damit
Editor, Services und Presets sich nicht ueberholen; gesendet wird nur die
Differenz zum zuletzt bekannten Farbstand (protocol.plan_frames).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send

from . import protocol as p
from .const import signal_colors_updated

if TYPE_CHECKING:
    from switchbot import SwitchbotDevice

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class Transition:
    """Wisch-Uebergang fuer grosse Aenderungen (Optionen der Integration)."""

    per_frame: int = 8
    min_changed: int = 9  # darunter direkt -- Malen bleibt flott
    reverse: bool = False
    frame_delay: float = 0.0  # Sekunden zwischen zwei Frames


class StripError(HomeAssistantError):
    """Strip hat einen Befehl nicht bestaetigt."""


class StripController:
    """Farbstand, Lock und Versand fuer einen Strip."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        device_getter: Callable[[], SwitchbotDevice],
    ) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self._device_getter = device_getter
        self._lock = asyncio.Lock()
        self.status: p.StripStatus | None = None
        # Segmentspeicher des Strips. Ob er gerade zu sehen ist, sagen `is_on` und `mode`:
        # Aus und RGB-Modus lassen ihn unveraendert.
        self.colors: list[p.RGB] | None = None
        self.is_on: bool | None = None
        self.mode: int | None = None
        # Farbe im RGB-Modus; None = (noch) nicht bekannt.
        self.rgb: p.RGB | None = None

    @property
    def shows_segments(self) -> bool:
        """Strip ist an und zeigt den Segmentspeicher."""
        return self.is_on is True and self.mode == p.MODE_SEGMENTED

    @property
    def shown_colors(self) -> list[p.RGB] | None:
        """Was am leuchtenden Strip zu sehen ist; None = unbekannt (z.B. Effekt)."""
        if self.colors is None:
            return None
        if self.mode == p.MODE_SEGMENTED:
            return list(self.colors)
        if self.mode == p.MODE_RGB and self.rgb is not None:
            return [self.rgb] * len(self.colors)
        return None

    def _set_status(self, status: p.StripStatus) -> None:
        self.status = status
        self.is_on = status.is_on
        self.mode = status.mode
        self.rgb = status.rgb if status.mode == p.MODE_RGB else None

    @callback
    def async_core_state(
        self, is_on: bool | None, mode: int | None, rgb: p.RGB | None
    ) -> None:
        """Ein/Aus und Farbmodus aus der Core-Integration uebernehmen."""
        if is_on is None or mode is None:
            return
        state = (is_on, mode, rgb if mode == p.MODE_RGB else None)
        if state == (self.is_on, self.mode, self.rgb):
            return
        self.is_on, self.mode, self.rgb = state
        self._notify()

    async def _send(self, frame: str) -> bytes:
        response = await self._device_getter()._send_command(frame)
        if not response or response[0] != p.STATUS_OK:
            raise StripError(
                f"Strip hat {frame} nicht bestaetigt: {response.hex() if response else None}"
            )
        return response

    async def _read_locked(self) -> list[p.RGB]:
        self._set_status(p.parse_status(await self._send(p.CMD_STATUS)))
        colors: list[p.RGB] = []
        for expected, frame in p.read_colors_frames(self.status.segment_count):
            colors += p.parse_colors(await self._send(frame), expected)
        self.colors = colors
        return colors

    async def async_read(self) -> list[p.RGB]:
        """Status und alle Segmentfarben vom Strip lesen (nur Lese-Befehle)."""
        async with self._lock:
            colors = await self._read_locked()
        self._notify()
        return list(colors)

    async def async_apply(
        self, target: Sequence[p.RGB], transition: Transition | None = None
    ) -> int:
        """Strip auf `target` bringen; sendet nur Unterschiede. Rueckgabe: Anzahl Frames.

        Ein ausgeschalteter Strip geht dabei an, RGB-Modus und Effekte enden.
        Mit `transition` laufen grosse Aenderungen als Wisch-Uebergang den Strip entlang.
        """
        async with self._lock:
            current = (
                self.colors if self.colors is not None else await self._read_locked()
            )
            frames = await self._apply_locked(target, current, transition)
        self._notify()
        return frames

    async def async_modify(
        self,
        mutate: Callable[[list[p.RGB]], list[p.RGB] | None],
        transition: Transition | None = None,
    ) -> tuple[list[p.RGB], int]:
        """Ziel aus dem aktuellen Stand rechnen und senden -- beides unter dem Lock.

        So ueberholen sich gleichzeitige Teil-Aenderungen (z.B. mehrere Gruppen-Leuchten
        aus einer Szene) nicht gegenseitig. `mutate` bekommt, was der Strip zeigt; ist er
        aus oder zeigt er einen Effekt, den Segmentspeicher. Gibt es None zurueck, passiert
        nichts. Rueckgabe: Segmentspeicher vorher, Anzahl Frames.
        """
        async with self._lock:
            current = (
                self.colors if self.colors is not None else await self._read_locked()
            )
            before = list(current)
            shown = self.shown_colors if self.is_on else None
            target = mutate(list(before) if shown is None else shown)
            if target is None:
                return before, 0
            frames = await self._apply_locked(target, before, transition)
        self._notify()
        return before, frames

    async def _apply_locked(
        self,
        target: Sequence[p.RGB],
        current: Sequence[p.RGB | None],
        transition: Transition | None,
    ) -> int:
        if len(target) != len(current):
            raise HomeAssistantError(
                f"{len(target)} Farben fuer {len(current)} Segmente angegeben"
            )
        if self.is_on is False:
            await self._turn_on_locked()
        if self.mode not in (p.MODE_SEGMENTED, p.MODE_RGB):
            # Ob ein Effekt den Segmentspeicher stehen laesst, ist nicht gemessen: alles senden.
            current = [None] * len(target)
        changed = sum(1 for a, b in zip(target, current, strict=True) if a != b)
        wipe = transition is not None and changed >= transition.min_changed
        frames = (
            p.plan_wipe_frames(
                target, current, transition.per_frame, transition.reverse
            )
            if wipe
            else p.plan_frames(target, current)
        )
        if not frames and self.mode != p.MODE_SEGMENTED:
            # Speicher passt schon, ist aber nicht zu sehen -- ein Segment-Befehl
            # schaltet den Strip zurueck in den Segment-Modus.
            frames = p.set_segments_frames(target[0], [0])
        delay = transition.frame_delay if wipe else 0.0
        started = time.monotonic()
        try:
            for number, frame in enumerate(frames):
                if delay and number:
                    await asyncio.sleep(delay)
                self._set_status(p.parse_status(await self._send(frame)))
        except Exception:
            # Stand unklar -- beim naechsten Mal neu lesen statt falsch zu diffen.
            self.colors = None
            raise
        self.colors = list(target)
        _LOGGER.debug(
            "%s: %d Segmente, %d Frames in %.2f s",
            self.entry_id,
            changed,
            len(frames),
            time.monotonic() - started,
        )
        return len(frames)

    async def async_set_segments(
        self, assignments: Sequence[tuple[Sequence[int], p.RGB]]
    ) -> int:
        """Einzelne Segmente umfaerben, Rest unveraendert lassen."""

        def mutate(target: list[p.RGB]) -> list[p.RGB]:
            for indices, color in assignments:
                for index in indices:
                    if not 0 <= index < len(target):
                        raise HomeAssistantError(
                            f"Segment {index} gibt es nicht (0..{len(target) - 1})"
                        )
                    target[index] = color
            return target

        return (await self.async_modify(mutate))[1]

    async def _turn_on_locked(self) -> None:
        """Einschalten wie die Core-Leuchte -- so stimmt auch deren Zustand sofort."""
        await self._switch(self._device_getter().turn_on, True)

    async def async_turn_off(self) -> None:
        """Ganzen Strip ausschalten; der Segmentspeicher bleibt."""
        async with self._lock:
            await self._switch(self._device_getter().turn_off, False)
        self._notify()

    async def _switch(self, command: Callable[[], Awaitable[bool]], on: bool) -> None:
        name = "Einschalten" if on else "Ausschalten"
        try:
            confirmed = await command()
        except HomeAssistantError:
            raise
        except Exception as err:
            raise StripError(f"{name} fehlgeschlagen: {err}") from err
        if not confirmed:
            raise StripError(f"Strip hat {name} nicht bestaetigt")
        self.is_on = on

    @callback
    def _notify(self) -> None:
        async_dispatcher_send(self.hass, signal_colors_updated(self.entry_id))
