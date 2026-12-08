# herdr-remote

Agent dashboard for [herdr](https://herdr.dev) -- menu bar, phone, Telegram. Zero config locally, free tunnel for remote.

**[Try the live demo](https://herdr-demo.pages.dev)**

## Install (10 seconds)

Download [Herdi.app](https://github.com/dcolinmorgan/herdr-remote/releases/latest) and drag to Applications.

Monitors all your local herdr agents automatically -- no relay, no config, no account.

```bash
curl -sL https://github.com/dcolinmorgan/herdr-remote/releases/download/v0.8.1/Herdi-0.8.1.dmg -o /tmp/Herdi.dmg && open /tmp/Herdi.dmg
```

## What you get

- **Live agent timeline** -- who worked when, who blocked, who finished
- **One-tap approvals** from phone, menu bar, or Telegram
- **Daily activity digest** -- `/digest` in Telegram shows working time + block count
- **Terminal interaction** -- read output, send commands, interrupt agents remotely
- **Notifications** -- know instantly when agents need you or finish
- **Light, dark, or system** -- the web app is Claude Code's own palette, following your phone's appearance or pinned either way in Settings

## Screenshots

| Menu Bar App | Settings |
|:--:|:--:|
| ![Menu bar](public/mac_main.png) | ![Settings](public/mac_settings.png) |

| Agent List | Terminal View |
|:--:|:--:|
| ![Agent list](public/herdr-remote-menu.png) | ![Terminal](public/herdr-remote-quick-menu.png) |

## Remote monitoring (phone/Telegram)

The Python relay, web dashboard, TUI, and Telegram client run on macOS, Linux, and Windows.

### macOS/Linux

For monitoring agents across machines or from your phone:

```bash
herdr plugin install dcolinmorgan/herdr-push
export HERDR_RELAY_TOKEN="$(openssl rand -hex 32)"
export HERDR_TUNNEL_MODE=temp
cd herdr-remote/relay && ./start.sh
```

`./start.sh` binds to `127.0.0.1:8375` with no public tunnel by default (and reads `~/.config/herdr-remote/config.env` plus `secrets.env` if installed). Set `HERDR_RELAY_TOKEN` before enabling `HERDR_TUNNEL_MODE=temp` or binding beyond loopback, then open the printed tunnel URL (or paste it with the token into [herdr-demo.pages.dev](https://herdr-demo.pages.dev)).

For a fixed address on your own domain, with a login page in front of the relay, see [REMOTE_ACCESS.md](REMOTE_ACCESS.md).

### Windows

With Git, [uv](https://docs.astral.sh/uv/), and `herdr` installed:

```powershell
git clone https://github.com/dcolinmorgan/herdr-remote
Set-Location herdr-remote

herdr plugin link .
herdr plugin list

./relay/start.ps1
```

The launcher starts a local-only relay on `127.0.0.1:8375` by default. Set
`HERDR_RELAY_TOKEN` before enabling a tunnel or binding beyond loopback. Use
`HERDR_REMOTES` for a comma-separated list of SSH targets and `HERDR_BIN` only
when `herdr` is not available on `PATH`.

For the desktop client -- a tray icon plus a capsule at the top of the screen, with
toast notifications you can approve or reply to inline -- build
[`herdi-win`](herdi-win/README.md) with the .NET 8 SDK:

```powershell
Set-Location herdi-win
./build.ps1
./dist/win-x64/Herdi.exe
```

### Security

The relay validates WebSocket origins to prevent drive-by attacks from malicious
webpages. On a tokenless loopback relay, only connections from `localhost` or
`127.0.0.1` origins are accepted. To allow additional origins (e.g., a Cloudflare
Access hostname), set `HERDR_TRUSTED_ORIGINS`:

```bash
export HERDR_TRUSTED_ORIGINS="https://herdr.example.com"
```

## Web appearance

In **Settings → Appearance**, Auto follows the system; Light and Dark pin the existing palette.
For a different palette, expand **Customize colors**, edit or paste the prefilled JSON, and choose
**Apply custom colors**. The Custom option then becomes available alongside the original choices.
Switching back to Auto, Light or Dark keeps the saved custom palette; **Reset custom colors**
removes it and returns to Auto if Custom was selected.

A palette contains a fixed native color scheme and exactly ten semantic colors, for example:

```json
{
  "colorScheme": "light",
  "colors": {
    "bg": "#f5f5f5", "surface": "#ffffff", "border": "#e5e5e5",
    "text": "#0a0a0a", "muted": "#5d5d5d",
    "green": "#006a29", "red": "#ac0010", "blue": "#005bb5",
    "orange": "#804a00", "on-accent": "#ffffff"
  }
}
```

Use `light` or `dark` for `colorScheme`, and `#RRGGBB` for every color. Text, muted text and
status colors must have at least 4.5:1 contrast against both backgrounds; `on-accent` is the text
on the four accent-colored buttons and must also meet that ratio. Invalid palettes leave the
active appearance unchanged. CSS, remote theme URLs and terminal color tokens are not accepted.

Custom colors apply to the web interface, including Conversation History, **not** the live terminal's
ANSI/truecolor output. Preferences stay in this browser, not on the relay or in the agent's settings.
If browser storage is unavailable, changes work for the current tab and a notice explains that they
cannot be saved. Copy the palette JSON to reuse it in another browser.

<details>
<summary>Color-theme examples</summary>

| Built-in Light (unchanged) | Custom warm light example | Custom cool dark example |
|:--:|:--:|:--:|
| <img src="public/web-theme-history-light.png" alt="Synthetic conversation history using the built-in Light palette" width="220"> | <img src="public/web-theme-history-custom.png" alt="The same synthetic history using a custom warm light palette" width="220"> | <img src="public/web-theme-history-custom-dark.png" alt="The same synthetic history using a custom cool dark palette" width="220"> |

<img src="public/web-theme-settings-custom.png" alt="Mobile Settings showing the Custom palette editor with synthetic preview data" width="300">

Browser-rendered previews using synthetic English data in a 390 × 844 viewport, not original
phone screenshots. The history comparisons use identical content and layout. The palettes are
configuration examples, not built-in presets; live terminal colors are unchanged.

</details>

## Telegram Bot

For an automatically restarting relay and Telegram bot:

```bash
cd relay
./install-service.sh
```

Choose Telegram setup when prompted. Create the bot with `@BotFather` using `/newbot`, send `/start` to the bot (or `/start@your_bot` in a private group), and select the discovered chat. Telegram connects to the relay over localhost, so this setup does **not** require Cloudflare Tunnel; the Mac only needs outbound internet access to Telegram.

The installer creates user services on macOS or Linux, enables relay authentication for new installs, and stores credentials in `~/.config/herdr-remote/secrets.env` with mode `0600`. On macOS:

```bash
launchctl print "gui/$(id -u)/com.herdr-remote.relay"
launchctl print "gui/$(id -u)/com.herdr-remote.telegram"
```

Manual foreground setup remains available:

```bash
export HERDR_TG_TOKEN="your-token"
export HERDR_TG_CHAT_ID="your-chat-id"
uv run relay/herdr_telegram.py
```

| Command | Action |
|---------|--------|
| `/start` | Show the clickable agent dashboard |
| `/agents` | List all with status |
| `/read` | Read agent output |
| `/reply` | Read + respond in one flow |
| `/send` | Send text to an agent |
| `/trust` | Trust all tools for blocked agent |
| `/interrupt` | Send Ctrl+C |
| `/digest` | Today's activity summary |

The `/start`, `/read`, `/reply`, `/send`, `/interrupt`, and `/trust` pickers keep every eligible agent reachable. Normal herds appear in one list; larger herds include Previous and Next buttons. Selecting an agent opens a reply prompt containing its recent output; reply to that prompt to send text safely to the pane.

Finished and blocked notifications include **Open output & reply**. You can also reply directly to the notification to send a follow-up without returning to the agent list. Blocked notifications retain their one-tap approval controls.

### Another computer, no SSH

`relay/herdr-tg` drives a session on the machine running the bot. Only outbound HTTPS is required. The pane name, the command, and the output are sealed with AES-256-GCM before they are given to Telegram, using a key you generate and copy out of band. Telegram can see that the chat exchanged a message, not what it said. This is not a Telegram secret chat — a bot cannot join one — so the seal is the encryption that matters.

The bot token stays on the herdr machine. The other computer logs in once as your Telegram user. A bot does not receive messages it sends itself, and a second program polling `getUpdates` would take the approval bot's messages, so the client is a user session.

On the herdr machine, generate a key, put it in `~/.config/herdr-remote/secrets.env` (or the bot's environment) as `HERDR_TG_LINK_KEY`, and keep `HERDR_TG_CHAT_ID` set. Envelopes are ignored until the chat id is set. Restart the bot after adding the key.

```bash
uv run relay/herdr_tg.py keygen
```

On the other computer, create an API id at [my.telegram.org](https://my.telegram.org) and:

```bash
export HERDR_TG_API_ID="12345" HERDR_TG_API_HASH="..."
export HERDR_TG_LINK_KEY="..." HERDR_TG_CHAT_ID="..." HERDR_TG_BOT="YourBot"
uv run relay/herdr_tg.py login
uv run relay/herdr_tg.py read my-project
uv run relay/herdr_tg.py send my-project "run the tests"
uv run relay/herdr_tg.py shell my-project
```

`send` submits an agent prompt, the same path as `/send`. Inside `shell`, `/read` fetches recent pane output and `/interrupt` sends Ctrl+C over a single persistent Telegram connection. It is not a PTY: full-screen programs and streaming logs are out of scope. The chat shows ciphertext on purpose.

## Iris Chat

Use [Iris Chat](https://irischat.org) for end-to-end encrypted agent notifications
and remote commands without signup, a phone number or email.
[Set up the optional Iris client](relay/IRIS.md).

## Conversation history

The web terminal's **History** panel reads Claude, Codex, Pi and Kimi transcripts.
Codex history is located by session UUID under `$CODEX_HOME/sessions` (default
`~/.codex/sessions`), including dated `YYYY/MM/DD/rollout-*.jsonl` files.
Set `HERDR_CODEX_ROOTS` to override the local session roots (comma-separated).
For Codex panes on an SSH host, set `HERDR_REMOTE_CODEX_ROOTS` when the remote
sessions are not under `$HOME/.codex/sessions`; the relay's local `CODEX_HOME`
is not used on the remote host. Only Claude and Codex currently support SSH
transcript reads. `HERDR_TRANSCRIPT=0` disables history for every agent.

## Architecture

```
                    ┌──────────────────────────────┐
                    │  macOS Menu Bar (Herdi.app)   │ <- zero config
                    └──────────────────────────────┘

┌──────────────┐  ┌──────────────┐  ┌──────────────┐
│  Web App     │  │  Telegram    │  │  TUI         │
│  (phone)     │  │  Bot         │  │  (terminal)  │
└──────┬───────┘  └──────┬───────┘  └──────┬───────┘
       │                  │                  │
       └───── WebSocket ──┴──────────────────┘
                   │
        ┌──────────┴──────────┐
        │   relay (:8375)     │  <- Cloudflare tunnel
        └──────────┬──────────┘
                   │
     ┌─────────────┼─────────────┐
     │ local poll  │ herdr-push  │
     │ (herdr CLI) │ (HTTP POST) │
     └──────┬──────┘──────┬──────┘
         ┌──┴──┐     ┌────┴────┐
         │herdr│     │herdr    │
         │local│     │remote   │
         └─────┘     └─────────┘
```

## Terminal TUI

```bash
uv run relay/herdr_tui.py
```

## Token Auth

`install-service.sh` generates and persists a relay token for new managed installs. For foreground use:

```bash
export HERDR_RELAY_TOKEN="$(openssl rand -hex 32)"
uv run relay/herdr_relay.py
```

On Windows PowerShell:

```powershell
$env:HERDR_RELAY_TOKEN = [guid]::NewGuid().ToString("N")
uv run relay/herdr_relay.py
```

## Requirements

- macOS 14+ (menu bar app)
- Windows 10 1809+ (tray app, relay/web/TUI/Telegram)
- Python 3.10+ with [uv](https://docs.astral.sh/uv/) (relay/TUI/bot)
- `cloudflared` (for remote access)
- herdr 0.7+ **or** [herdr-core (`hc`)](https://herdr.dev/core/) / Herdr Desktop App (`HERDR_BACKEND=auto` detects `hc` automatically when classic `herdr` is not running, or set `HERDR_BACKEND=hc` explicitly; live OSC 7501 status updates stream via `hc events` without needing `herdr-push`)
- Zero-dep plugin (classic `herdr` TUI only): [`herdr-push`](https://github.com/dcolinmorgan/herdr-push)

## Changelog

### v0.7.0

- **Notch panel** — Dynamic Island-style agent status in the MacBook notch; see working/waiting/blocked at a glance without switching windows

### v0.6.0

- **Workspace drill-down** — agents grouped by workspace/space; blocked "Needs you" agents hoisted to top of dashboard before workspace cards
- **Prettier cards** — shadcn-style: 12px radius, subtle borders, hover lift/shadow, `active:scale(0.99)`, cwd display, chevron navigation
- **Web Push (VAPID)** — subscribe in Settings; get notified when agents block even with tab closed; auto-clears when agent unblocks
- **Structured audit log** — all write actions (respond, send_text, send_keys) logged as JSONL to `~/Library/Logs/herdr-remote/audit.log`
- **Push collapse + TTL** — offline devices get only the latest notification (Topic: `herdr-herd`, TTL: 6h), not a burst of stale alerts
- **Count pills** — workspace cards show pane/tab counts at a glance

### v0.5.0

Telegram bot (`/agents /read /send /reply /trust /interrupt`), demo bot, linux setup script.
