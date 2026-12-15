<div align="center">

# tern-hermes-chat

**Start a conversation in Telegram. Pick it up in Tern.**

[![License: MIT](https://img.shields.io/badge/license-MIT-111827?style=flat-square)](LICENSE)
[![Tern 0.9.57](https://img.shields.io/badge/Tern-0.9.57-111827?style=flat-square)](#quickstart)
[![Hermes Agent](https://img.shields.io/badge/Hermes%20Agent-Telegram%20DM-0284c7?style=flat-square)](#requirements)
[![Tested with Hermes](https://img.shields.io/badge/tested-1.0.0%20%7C%201.0.4-16a34a?style=flat-square)](#development)
[![Runtime: Luau and Python](https://img.shields.io/badge/runtime-Luau%20%2B%20Python-334155?style=flat-square)](#architecture)

[Quickstart](#quickstart) · [Shortcuts](#shortcuts-and-commands) · [Remote hosts](#remote-hosts) · [Architecture](#architecture) · [Security](#security)

<br>

<img src="assets/composer.png" alt="Hermes Chat composer in Tern with model, reasoning effort and profile controls" width="735">

</div>

---

`tern-hermes-chat` opens your [Hermes Agent](https://hermes-agent.nousresearch.com/docs/)
conversation beside your terminal. You can read a reply on your phone, paste a screenshot from
your desktop and follow the next tool call without switching threads.

While Hermes is working, press **Enter** to correct the current turn or start a message with
**`/q `** to save it for the next one. Completed tool calls and agent responses fold up so you
can skim the conversation and expand the details you need.

## Quickstart

Start your Hermes gateway and send the bot a Telegram DM first. On the machine running Hermes:

```sh
tern plugin install github.com/8thlyr/tern-hermes-chat
tern plugin list
```

Choose **Open Hermes** in the Tern command palette. The command focuses an existing chat or
opens one beside the current pane. Try `/status` to check the session and model.

> **Check the thread before sending.** A fresh bridge opens the most recently active Telegram
> DM for the selected profile. A running bridge follows that DM when its session rotates, even if
> someone else messages the bot. If several people use the same bot, use a dedicated profile.

The colored strip next to the reasoning control opens the profile picker. Gold identifies the
default profile. The most recent 24 turns load first. Choose **Load earlier** to read older turns.

## Shortcuts and commands

| Action | Result |
|---|---|
| `Enter` | Send a prompt, or steer the current response with text. Images go in a separate turn. |
| `Shift+Enter` | Insert a line break. |
| `/q <message>` | Queue a separate turn. Hermes processes queued messages in order. |
| `Esc` or `Ctrl+C` during a turn | Stop the turn and hold queued prompts until the next send. |
| `Ctrl+V` | Ask the host to read a clipboard image. |
| `Ctrl+Shift+V` | Paste text, or attach an image if there is no text. |
| `Ctrl+Alt+V` | Attach a clipboard image even when the clipboard also contains text. |
| `/help` | List available commands. Type `/` to search in the composer. |
| `/status`, `/usage`, `/context` | Inspect the session, token usage or remaining context. |
| `/compress here 2 --preview` | Preview compression while keeping the last two exchanges. |
| `/compress` or `/compact` | Compress an idle thread. New prompts queue while compression runs. |

**Not sent** means you can restore and edit the draft. **Delivery unknown** means Hermes might
already have it. Check the thread before trying again. Resolve failed sends before closing the
block. Tern saves the profile and draft text, but not attachments or recovery controls.

## Remote hosts

Install the plugin on both machines: the host running Hermes and the computer showing the Tern
window. Connect to the host in Tern and choose **Open Hermes** there. Text chat needs no extra
SSH setup.

To open a specific host automatically and send clipboard images to it, set
`HERMES_CHAT_GATEWAY_HOST` in the Tern **window** environment. Use a trusted SSH alias that
matches the connected host's name or address. The alias must work without an interactive prompt.

| Variable | Where to set it | When to use it |
|---|---|---|
| `HERMES_CHAT_GATEWAY_HOST` | Window | Select a remote Tern host and enable clipboard uploads over SSH. |
| `HERMES_CHAT_CLIPBOARD_HOST` | Headless host | Let `Ctrl+V` read a specific desktop's clipboard over SSH. Leave unset for window-side paste. |
| `HERMES_CHAT_SOURCE` | Host | Point to a Hermes checkout outside `$HERMES_HOME/hermes-agent`. |
| `HERMES_CHAT_PYTHON` | Host | Supply the absolute path to the Python executable in a custom Hermes environment. |

The window reads the desktop app's environment. The host reads the Tern daemon's environment.
Setting a variable in an already open shell does not change either process.

## Architecture

```text
Tern window                         Tern host
  Open Hermes, clipboard               Native chat block (Luau)
            |                            |  draft, history, tool cards, approvals
            +--------------------------> |  JSON lines over stdin and stdout
                                         v
                                       Python bridge
                                         |-- read-only SQLite: DM route and history changes
                                         |-- local gateway RPC: resume, steer, queue, stop
                                         v
                                       Hermes Agent gateway <--> Telegram DM
```

The plugin joins the existing session. It does not start another gateway or poll Telegram.
A send belongs to one session, and a steer belongs to one running turn. If the connection drops,
the bridge reloads the conversation instead of automatically resending a prompt.

## Requirements

- Linux with [Tern plugin support](https://docs.stencil.so/tern/guides/distribution.html), Bash and Git.
- A running Hermes Agent gateway with a Telegram DM. The bridge uses the Python environment
  selected by Hermes PM and reads the gateway's local session database.
- For clipboard images: Python 3.10+ and [wl-clipboard](https://github.com/bugaevc/wl-clipboard) on
  the Wayland desktop. You can also paste an existing image path on the host.

## Security

- The plugin runs with your account's access to the local Hermes gateway. It needs no copy of
  your Telegram bot token or model provider credentials.
- Only approve commands you recognize. The available choices come from Hermes. Answer requests
  for clarification in Telegram.
- Clipboard images are staged under `~/.cache/tern/hermes-clip/` with owner-only permissions.
  When you open a block, it removes cached images more than 24 hours old. The limit is 10 MiB
  per image. SSH clipboard access is opt-in.
- Review each attachment before sending it. If a file changes after you attach it, the plugin
  refuses to send it. Remove it and attach the new version to see the updated preview.
- Tern and Hermes can retain conversation history, drafts or images independently. Removing the
  plugin does not erase your chat history.

## Update or remove

Finish active turns and close chat blocks first. Installing or removing a plugin reloads Tern's
plugins. Repeat the command on each machine where you installed it.

```sh
tern plugin install github.com/8thlyr/tern-hermes-chat --force  # update
tern plugin remove hermes-chat                                  # uninstall
```

## Development

```sh
git clone https://github.com/8thlyr/tern-hermes-chat.git && cd tern-hermes-chat
./check
```

`./check` uses Tern to generate SDK types and [mise](https://mise.jdx.dev/) to run Luau and
its language server. It exercises the block callbacks and Python bridge, then starts a temporary
Hermes gateway with synthetic Telegram history. No Telegram account or provider keys are required
for the checks.

To work on a local copy, use `tern plugin link "$PWD"` instead of `install`. Remove the link with
`tern plugin unlink hermes-chat`.

## License

MIT. See [LICENSE](LICENSE).
