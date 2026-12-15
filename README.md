# GUInteract

Allows agents to maneuver and interact with your screen.

GUInteract is an MCP server that lets Claude Code see and control a **GNOME / Wayland**
desktop: screenshots, mouse moves, clicks, drags, scrolling, typing and key chords.
**Press Ctrl+Esc on your physical keyboard at any time to end the interaction.**

## How it works

| Piece | Mechanism |
|---|---|
| Mouse & keyboard | GNOME's `org.gnome.Mutter.RemoteDesktop` API; falls back to `org.freedesktop.portal.RemoteDesktop` on other desktops |
| Screen capture | The session's ScreenCast PipeWire stream, read with GStreamer |
| Kill switch | Passive read of every physical keyboard in `/dev/input` (via `evdev`) |

On GNOME, the server uses Mutter's own remote-desktop API, which shows no permission
dialog. (The portal API mis-checks pointer positions under fractional scaling and can't
reach the right and bottom of the screen.) On other desktops it uses the portal, which
asks for permission once and saves the approval in `~/.local/state/guinteract/`. Either
way, GNOME's top bar shows the screen-sharing indicator while Claude has control, and the
session is released after 120 s without any action.

The pointer **glides** to each move, click, drag or scroll target, with easing, so you can
see where it's heading before anything happens. A move across the whole screen takes about
0.6 s, and short moves are quicker. The kill switch is checked on every step.

### The Ctrl+Esc kill switch

* Pressing **Ctrl+Esc** on a physical keyboard while a session is active immediately releases held keys and
  buttons, closes the remote-control session, shows a desktop notification, and makes
  every later tool call fail with a "TERMINATED, do not retry" message.
* A Ctrl+Esc that Claude sends itself goes through the remote-desktop API, not the kernel keyboard, so
  it never triggers the kill switch.
* A plain Esc does nothing, so you can keep using it normally. Ctrl can be on a different
  keyboard than Esc (either Ctrl key works).
* The keys are not grabbed, so the focused app still receives them.
* To check it works: `.venv/bin/python -m guinteract.killswitch`, then press Ctrl+Esc.
* Clicking **Stop** on GNOME's screen-sharing indicator has the same effect.
* Control stays disabled until you reconnect the server (`/mcp` → guinteract →
  Reconnect) or restart Claude Code.
* The server **refuses to act if it can't read the keyboard** (see setup).

## Setup

```bash
sudo apt install python3-gi gir1.2-gstreamer-1.0 gstreamer1.0-pipewire wl-clipboard  # usually preinstalled on Ubuntu
./setup.sh
sudo usermod -aG input $USER      # lets the kill switch read the keyboard, then LOG OUT AND BACK IN
```

Register with Claude Code. Either use the project's `.mcp.json` (it's active automatically
when you run `claude` in this repo), or register it for every project:

```bash
claude mcp add --scope user guinteract -- "$PWD/.venv/bin/python" -m guinteract
```

## Tools

`screenshot`, `zoom` (high-res crop for small text), `click`, `move_mouse`, `drag`,
`scroll`, `type_text` (ASCII), `paste_text` (any text, via the clipboard), `key`
(e.g. `ctrl+shift+t`, `alt+Tab`, `Return`), `wait`, `status`.

All coordinates are pixels in the screenshot image; the server maps them to the real
screen, including under fractional scaling. Action tools take `screenshot: true` to
return a screenshot of the result in the same call.

## Configuration (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `GUINTERACT_GLIDE` | `0.6` | Seconds to glide across the full screen diagonal (`0` = jump instantly; drags still move smoothly) |
| `GUINTERACT_BACKEND` | `auto` | `mutter`, `portal`, or `auto` (Mutter when available) |
| `GUINTERACT_IDLE_TIMEOUT` | `120` | Seconds of inactivity before the portal session is released |
| `GUINTERACT_MAX_LONG_EDGE` | `1568` | Max screenshot long edge, in px |
| `GUINTERACT_MAX_PIXELS` | `1150000` | Max screenshot pixel count |
| `GUINTERACT_ALLOW_NO_KILLSWITCH` | unset | `1` = run even if the keyboard can't be read (**not recommended**) |
| `GUINTERACT_LOG` | `INFO` | Log level (logs go to stderr) |

## Limitations

* Captures a single monitor (the primary one with Mutter; chosen in the dialog with the portal).
* The glide starts from where *Claude* last put the pointer. If you moved the mouse since,
  the pointer jumps back to that spot before gliding.
* `type_text` sends key symbols, and GNOME drops symbols that aren't on the active
  layout, so it only accepts ASCII. Use `paste_text` for anything else; it overwrites
  the clipboard.
* Membership in the `input` group lets any of your processes read keyboard input. That's
  the tradeoff for a kill switch that works on Wayland.
