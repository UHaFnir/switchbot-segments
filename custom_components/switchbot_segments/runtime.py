"""Laufzeitdaten je Strip und Lookup fuer WebSocket-API und Services."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady, ServiceValidationError
from homeassistant.helpers.dispatcher import async_dispatcher_send

from . import groups as g
from . import presets
from .const import (
    CONF_FRAME_DELAY_MS,
    CONF_SEGMENTS_PER_FRAME,
    CONF_TRANSITION,
    CONF_WIPE_FROM,
    CONF_WIPE_MIN_CHANGED,
    DEFAULT_OPTIONS,
    DEFAULT_SEGMENT_COUNT,
    DOMAIN,
    SNAPSHOT_BEFORE_CHANGE,
    TRANSITION_WIPE,
    WIPE_FROM_END,
    signal_groups_updated,
    signal_presets_updated,
)
from .layout import Layout
from .store import StripStore
from .strip import StripController, Transition

if TYPE_CHECKING:
    from switchbot import SwitchbotDevice

    from .protocol import RGB


@dataclass
class SegmentsRuntime:
    """Laufzeitdaten eines Strips."""

    hass: HomeAssistant
    entry_id: str
    switchbot_entry_id: str
    store: StripStore
    controller: StripController = field(init=False)
    # Farbstand vor der Kalibrier-Vorschau und Zahl offener Vorschau-Sitzungen.
    preview_backup: list[RGB] | None = None
    preview_sessions: int = 0
    # Strip war vor der Vorschau aus -> danach wieder ausschalten.
    preview_was_off: bool = False

    def __post_init__(self) -> None:
        self.controller = StripController(self.hass, self.entry_id, lambda: self.device)

    @property
    def device(self) -> SwitchbotDevice:
        """Das pySwitchbot-Geraet der Core-Integration.

        Nicht cachen: laedt die Core-Integration neu, gibt es ein neues Objekt.
        """
        core = self.hass.config_entries.async_get_entry(self.switchbot_entry_id)
        if core is None or core.state is not ConfigEntryState.LOADED:
            raise ConfigEntryNotReady("SwitchBot-Entry ist nicht geladen")
        return core.runtime_data.device

    @callback
    def async_watch_core(self) -> CALLBACK_TYPE:
        """Ein/Aus und Farbmodus der Core-Integration mitverfolgen. Rueckgabe: Abmelden.

        Zwei Quellen: Adverts (ohne Verbindung, aber ohne Farbe) und die Status-Abfrage,
        die pySwitchbot nach jedem Befehl und jeder Aenderung am Strip selbst macht.
        """
        core = self.hass.config_entries.async_get_entry(self.switchbot_entry_id)
        if core is None:
            return lambda: None
        unsubs: list[CALLBACK_TYPE] = []
        seen: tuple[Any, ...] | None = None

        def _state() -> tuple[bool | None, int | None, RGB | None]:
            data = core.runtime_data.device.parsed_data
            rgb = (data.get("r"), data.get("g"), data.get("b"))
            return (
                data.get("isOn"),
                data.get("color_mode"),
                None if None in rgb else rgb,
            )

        @callback
        def _polled() -> None:
            self.controller.async_core_state(*_state())

        @callback
        def _advertised() -> None:
            # Nur echte Neuigkeiten: der eigene letzte Befehl kann neuer sein als das Advert.
            nonlocal seen
            data = core.runtime_data.device.parsed_data
            is_on, mode, _ = _state()
            news = (is_on, mode, data.get("sequence_number"))
            if news == seen:
                return
            seen = news
            ctrl = self.controller
            if (is_on, mode) != (ctrl.is_on, ctrl.mode):
                # Die Farbe steht nicht im Advert, die gespeicherte kann alt sein.
                ctrl.async_core_state(is_on, mode, None)

        @callback
        def _detach() -> None:
            while unsubs:
                unsubs.pop()()

        @callback
        def _attach() -> None:
            # Laedt die Core-Integration neu, gibt es neue Objekte.
            nonlocal seen
            _detach()
            if core.state is not ConfigEntryState.LOADED:
                return
            coordinator = core.runtime_data
            unsubs.append(coordinator.device.subscribe(_polled))
            unsubs.append(coordinator.async_add_listener(_advertised))
            seen = None
            _advertised()

        _attach()
        unwatch = core.async_on_state_change(_attach)

        @callback
        def _stop() -> None:
            unwatch()
            _detach()

        return _stop

    @property
    def options(self) -> dict[str, Any]:
        """Optionen der Integration, fehlende mit Default -- bei jedem Zugriff frisch."""
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        return {**DEFAULT_OPTIONS, **(entry.options if entry else {})}

    def transition(self) -> Transition | None:
        opts = self.options
        if opts[CONF_TRANSITION] != TRANSITION_WIPE:
            return None
        return Transition(
            per_frame=int(opts[CONF_SEGMENTS_PER_FRAME]),
            min_changed=int(opts[CONF_WIPE_MIN_CHANGED]),
            reverse=opts[CONF_WIPE_FROM] == WIPE_FROM_END,
            frame_delay=int(opts[CONF_FRAME_DELAY_MS]) / 1000,
        )

    async def async_change(self, colors: Sequence[RGB]) -> int:
        """Strip auf `colors` bringen, vorher den bisherigen Stand sichern.

        Schreibweg fuer Panel, Presets und Services; die Kalibrier-Vorschau sichert selbst.
        """
        if self.preview_sessions:
            raise ServiceValidationError("Am Strip laeuft gerade die Kalibrier-Anzeige")
        before = self.controller.colors or await self.controller.async_read()
        if list(colors) != before:
            await self.store.async_save_snapshot(SNAPSHOT_BEFORE_CHANGE, before)
        return await self.controller.async_apply(colors, self.transition())

    async def async_modify(
        self, mutate: Callable[[list[RGB]], list[RGB] | None]
    ) -> int:
        """Teil-Aenderung (Gruppen-Leuchte): Ziel unter dem Lock aus dem Stand rechnen."""
        if self.preview_sessions:
            raise ServiceValidationError("Am Strip laeuft gerade die Kalibrier-Anzeige")
        before, frames = await self.controller.async_modify(mutate, self.transition())
        if frames:
            await self.store.async_save_snapshot(SNAPSHOT_BEFORE_CHANGE, before)
        return frames

    # --- Leuchten (Segment-Gruppen) --------------------------------------------

    def segment_count(self) -> int:
        if self.controller.status is not None:
            return self.controller.status.segment_count
        if self.controller.colors is not None:
            return len(self.controller.colors)
        if self.store.layout is not None:
            return self.store.layout.segment_count
        return DEFAULT_SEGMENT_COUNT

    def layout(self) -> Layout:
        return self.store.layout or Layout.default(self.segment_count())

    def light_groups(self) -> list[g.Group]:
        return g.build_groups(self.store.lights, self.layout())

    async def async_set_lights(self, lights: g.LightsConfig) -> None:
        lights.validate_for(self.segment_count())
        await self.store.async_set_lights(lights)
        async_dispatcher_send(self.hass, signal_groups_updated(self.entry_id))

    async def async_light_turn_on(
        self, group: g.Group, rgb: RGB | None, brightness: int | None
    ) -> None:
        """Gruppe einschalten. War der ganze Strip aus, leuchtet danach nur sie.

        Die Muster der anderen Gruppen werden dafuer gemerkt wie beim Ausschalten.
        """
        result: list[g.LightTarget] = []
        others: list[tuple[g.Group, g.LightTarget]] = []

        def mutate(colors: list[RGB]) -> list[RGB]:
            target = g.turn_on(
                _slice(colors, group),
                self.store.light_memory.get(group.key),
                rgb,
                brightness,
            )
            result.append(target)
            if self.controller.is_on is False:
                for other in self.light_groups():
                    if other.key == group.key or other.end >= len(colors):
                        continue
                    off = g.turn_off(
                        _slice(colors, other), self.store.light_memory.get(other.key)
                    )
                    if off is not None:
                        others.append((other, off))
                colors = [g.BLACK] * len(colors)
            return _splice(colors, group, target.colors)

        await self.async_modify(mutate)
        for other, off in others:
            await self.store.async_set_light_memory(other.key, off.base, off.brightness)
        await self.store.async_set_light_memory(
            group.key, result[0].base, result[0].brightness
        )

    async def async_light_turn_off(self, group: g.Group) -> None:
        result: list[g.LightTarget] = []

        def mutate(colors: list[RGB]) -> list[RGB] | None:
            if self.controller.is_on is False:
                return None  # schon aus -- der Strip soll dafuer nicht angehen
            target = g.turn_off(
                _slice(colors, group), self.store.light_memory.get(group.key)
            )
            if target is None:
                return colors
            result.append(target)
            return _splice(colors, group, target.colors)

        await self.async_modify(mutate)
        if result:
            await self.store.async_set_light_memory(
                group.key, result[0].base, result[0].brightness
            )

    async def async_apply_preset(self, name: str) -> int:
        colors = self.store.preset_colors(name)
        if colors is None:
            raise ServiceValidationError(f"Preset '{name}' gibt es nicht")
        return await self.async_change(colors)

    async def async_save_preset(self, name: str) -> None:
        """Aktuellen Stand des Strips als Preset speichern (ueberschreibt gleichen Namen)."""
        name = name.strip()
        if not name:
            raise ServiceValidationError("Preset braucht einen Namen")
        colors = self.controller.colors or await self.controller.async_read()
        await self.store.async_save_preset(name, colors)
        async_dispatcher_send(self.hass, signal_presets_updated(self.entry_id))

    async def async_delete_preset(self, name: str) -> None:
        await self.store.async_delete_preset(name)
        async_dispatcher_send(self.hass, signal_presets_updated(self.entry_id))

    async def async_render_template(
        self,
        template: str,
        palette: Sequence[RGB],
        steps: int,
        accent_width: int,
        layout: Layout | None = None,
    ) -> list[RGB]:
        """Farben einer Vorlage -- mit uebergebenem (Panel-Entwurf) oder gespeichertem Layout."""
        if layout is None:
            layout = self.store.layout
        if layout is None:
            colors = self.controller.colors or await self.controller.async_read()
            layout = Layout.default(len(colors))
        try:
            return presets.render(template, layout, palette, steps, accent_width)
        except presets.TemplateError as err:
            raise ServiceValidationError(str(err)) from err

    async def async_apply_template(
        self, template: str, palette: Sequence[RGB], steps: int, accent_width: int
    ) -> int:
        colors = await self.async_render_template(
            template, palette, steps, accent_width
        )
        return await self.async_change(colors)

    def active_preset(self) -> str | None:
        """Preset, das der Strip gerade zeigt (nicht aus, einfarbig oder Effekt)."""
        colors = self.controller.colors
        if colors is None or not self.controller.shows_segments:
            return None
        return next(
            (
                name
                for name in sorted(self.store.presets)
                if self.store.preset_colors(name) == colors
            ),
            None,
        )


def _slice(colors: list[RGB], group: g.Group) -> list[RGB]:
    if group.end >= len(colors):
        raise ServiceValidationError(
            f"Gruppe reicht bis Segment {group.end + 1}, der Strip hat {len(colors)}"
        )
    return colors[group.start : group.end + 1]


def _splice(colors: list[RGB], group: g.Group, part: list[RGB]) -> list[RGB]:
    return [*colors[: group.start], *part, *colors[group.end + 1 :]]


type SegmentsConfigEntry = ConfigEntry[SegmentsRuntime]


def get_runtime(hass: HomeAssistant, entry_id: str) -> SegmentsRuntime:
    """Geladenen Strip zu einer Entry-ID holen, sonst verstaendlicher Fehler."""
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.domain != DOMAIN:
        raise ServiceValidationError(f"Kein SwitchBot-Segments-Strip mit ID {entry_id}")
    if entry.state is not ConfigEntryState.LOADED:
        raise ServiceValidationError(f"Strip '{entry.title}' ist nicht geladen")
    return entry.runtime_data


def loaded_runtimes(hass: HomeAssistant) -> list[tuple[ConfigEntry, SegmentsRuntime]]:
    """Alle geladenen Strips."""
    return [
        (entry, entry.runtime_data)
        for entry in hass.config_entries.async_loaded_entries(DOMAIN)
    ]
