# Hermes Chat for Tern

Open your Hermes Agent conversation in a native Tern block. Messages sent from Telegram appear in the same thread. You can steer a running turn, queue the next prompt, or load older replies without leaving the terminal.

**Check the conversation before sending.** When the bridge starts, it picks the most recently updated Telegram DM for the selected Hermes profile. It follows that route across session changes. A new bridge can pick a different DM. Use a dedicated profile if several people message your bot.

## Install

You need Tern with plugin support, Bash, Python 3 and a running Hermes Agent gateway with a Telegram DM. Start a conversation in Telegram first. The bridge needs access to the Hermes installation and the profile's session database. It does not start the gateway.

On the machine running Hermes, close any existing Hermes Chat blocks, then run:

```sh
git clone https://github.com/8thlyr/tern-hermes-chat.git
cd tern-hermes-chat
tern plugin link "$PWD"
tern plugin list --json
```

Look for `hermes-chat` with status `ready`. Choose **Open Hermes** in the Tern palette on that host. Check the history and try `/status` before sending a message.

The bridge looks for the Hermes source in `$HERMES_HOME/hermes-agent` (normally `~/.hermes/hermes-agent`). For a different installation, set `HERMES_CHAT_SOURCE` and `HERMES_CHAT_PYTHON` in the host process environment to the source directory and the Python interpreter with Hermes installed.

### Remote windows and clipboard access

If your Tern window runs on another machine, link the same revision there too. By default the command opens on the current host and clipboard images stay local. Image paste requires Wayland and `wl-paste`.

To switch hosts automatically and upload pasted images over SSH, set `GATEWAY_HOST` in the window's `window.luau` to a trusted SSH alias matching the Tern host name or address. The connection must work without a password prompt. The window stages images under `~/.cache/tern/hermes-clip` by pane. The bridge saves attachments under `~/.cache/tern/pastes`. These files can contain private data.

For a headless bridge that needs to read a remote clipboard directly, set `HERMES_CHAT_CLIPBOARD_HOST` to the trusted desktop's SSH alias. Leave it unset unless you need this access.

## Chat controls

- **Enter** sends a prompt. During a turn it steers the current response. During compression it queues the prompt instead.
- **`/q ` followed by a prompt** queues a separate turn. Queued prompts run in order.
- **Esc** or **Ctrl+C** stops the turn and holds queued prompts until the next send.
- **Ctrl+Alt+V** attaches a clipboard image. **Ctrl+Shift+V** also accepts text.
- Click the color strip beside the effort control to switch profiles. **Load earlier** shows turns before the latest 24.

If delivery is uncertain, check history before resending. Resolve failed sends before closing the block. Recovery controls do not survive a reload.

## Development

Run `./check` with Tern, mise, Luau, Python 3 and a Hermes PM installation. It generates temporary Tern types, checks Luau, runs the block and bridge tests, and starts a disposable Hermes owner with synthetic history. It needs no Telegram or provider credentials.

To remove the plugin, finish active turns, close the blocks and run `tern plugin unlink hermes-chat` on each machine where you linked it.
