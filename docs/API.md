# WebSocket API for your own dashboard

Everything the Lightstrips panel can do with colours is available to any page that talks to Home Assistant's
WebSocket API, for example with [`home-assistant-js-websocket`](https://github.com/home-assistant/home-assistant-js-websocket).

Segments are 0-based and `end` is inclusive. Colours are `rrggbb` strings without `#`.

## State: `switchbot_segments/subscribe`

```js
const unsubscribe = await connection.subscribeMessage(
  ({ api_version, strips }) => render(strips),
  { type: "switchbot_segments/subscribe" },
);
```

You get the complete state of all strips right away and again after every change, no matter where the change came
from (panel, automation, the SwitchBot light entity, the SwitchBot app). The subscription survives a reload of the
integration; while a strip is not loaded it is missing from `strips`.

| Field | Meaning |
|---|---|
| `entry_id` | Identifies the strip in all commands below |
| `title` | Name of the strip |
| `is_on` | Strip on/off, `null` = not known yet |
| `mode` | `segments`, `color` (whole strip one colour), `effect` or `null` = not known yet |
| `segment_count` | Number of segments |
| `shown_colors` | One colour per segment as the strip shows them, `null` = unknown (effect, or not read yet). Also filled while the strip is off: then it is what comes back when it is switched on |
| `colors` | The strip's segment memory; differs from `shown_colors` in `color` and `effect` mode. `null` = not read yet, see `read` |
| `layout` | `segment_count`, `start_direction` (`up`, `down`, `left`, `right`) and `corners` (`index`, `turn`: `left`/`right`) for drawing the strip as it hangs |
| `layout_saved` | `false` = nobody has set a layout yet, `layout` is a straight line |
| `presets` | Name → list of colours |
| `active_preset` | Preset the strip is showing right now, or `null` |
| `busy` | The panel is showing the corner calibration; colour commands are refused |
| `entities.light` | The SwitchBot light: on/off, brightness, single colour, effects |
| `entities.preset` | The preset select entity |
| `sections` | Section lights: `entity_id`, `name` (`null` = default name), `start`, `end` |

`api_version` is `1`. It only goes up when something existing changes; new fields can appear at any time.

## Commands

| `type` | Fields | Result |
|---|---|---|
| `switchbot_segments/apply_colors` | `entry_id`, `colors` (one per segment) | `{ frames }` |
| `switchbot_segments/apply_preset` | `entry_id`, `name` | strip info |
| `switchbot_segments/render_template` | `entry_id`, `template`, `colors` (1–8), optional `steps`, `accent_width`, `layout` | `{ colors }`, nothing is sent to the strip |
| `switchbot_segments/read` | `entry_id` | strip info, colours freshly read from the strip |
| `switchbot_segments/save_preset` (admin) | `entry_id`, `name` | strip info; saves `colors` |
| `switchbot_segments/delete_preset` (admin) | `entry_id`, `name` | strip info |

`template` is one of `sections`, `gradient`, `section_gradient`, `mirror`, `corner_accent`.

```js
// Preview a gradient, then put it on the strip
const { colors } = await connection.sendMessagePromise({
  type: "switchbot_segments/render_template",
  entry_id, template: "gradient", colors: ["ff0000", "0000ff"], steps: 8,
});
await connection.sendMessagePromise({ type: "switchbot_segments/apply_colors", entry_id, colors });

// Whole strip off, one section to 50 %
callService(connection, "light", "turn_off", { entity_id: strip.entities.light });
callService(connection, "light", "turn_on", { entity_id: strip.sections[0].entity_id, brightness_pct: 50 });
```

## Good to know

- **Permissions:** subscribing and colour commands work for every user who may see or control the SwitchBot light.
  Saving and deleting presets, layout and section settings are for admins.
- **Speed:** a command returns once the strip has confirmed everything. That can take several seconds, because the
  Bluetooth connection may have to be set up first. While a finger is painting, wait for the answer and then send
  only the latest state instead of queueing every step.
- **Colour commands switch the strip on** and end single-colour mode and effects.
- **Errors:** `strip_error` (strip not reachable or command not confirmed), `invalid_layout`, `unauthorized`,
  `invalid_format` and `home_assistant_error` (e.g. strip not loaded).
