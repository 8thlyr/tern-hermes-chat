do
	local paste = overrides.paste
	local paste_image = command_defs.paste_image.run

	-- Non-Hermes focus leaves Tern's paste alone.
	reset_world({ focused = 20, panes = { { pane = 20, block = "other" } } })
	assert_eq(paste(make_cx()), false, "non-Hermes paste is not claimed")
	assert_eq(#runs, 0, "no clipboard process outside Hermes")

	-- Local Ctrl+Shift+V prefers text and falls back to normal paste.
	reset_world()
	assert_eq(paste(make_cx()), true, "Hermes paste is claimed")
	assert_eq(#runs, 1, "one helper run")
	argv_is(runs[1], "10", "paste", "")
	finish_run(1, { status = "text" })
	assert_eq(#commands, 1, "text paste command")
	assert_eq(commands[1], "paste", "normal paste")
	assert_eq(#toasts, 0, "text paste is quiet")

	reset_world()
	paste(make_cx())
	finish_run(1, { status = "attached", path = "/tmp/clip" })
	assert_eq(#commands, 0, "attached image does not paste text")
	assert_eq(#toasts, 0, "attached image is quiet")

	reset_world()
	paste(make_cx())
	finish_run(1, { status = "no_image" })
	assert_eq(commands[1], "paste", "no image falls back to normal paste")

	reset_world()
	paste(make_cx())
	finish_run(1, { status = "error", message = "Clipboard image exceeds 10 MB." })
	assert_eq(#toasts, 1, "error is not silent")
	assert_eq(toasts[1].level, "error", "error toast")
	assert_eq(toasts[1].text, "Clipboard image exceeds 10 MB.", "safe message")
	assert_eq(commands[1], "paste", "normal paste still attempted")

	reset_world()
	paste(make_cx())
	finish_run(1, { status = "text" }, { timed_out = true })
	assert_eq(toasts[1].text, "Clipboard capture timed out.", "timeout message")
	assert_eq(commands[1], "paste", "timeout still allows native paste")

	reset_world()
	paste(make_cx())
	finish_run(1, { status = "text" }, { decode_error = true })
	assert_eq(#toasts, 1, "malformed output is not silent")
	assert_eq(commands[1], "paste", "malformed output falls back")

	reset_world()
	paste(make_cx())
	finish_run(1, { status = "text" }, { status = 1 })
	assert_eq(#toasts, 1, "nonzero exit is an error")
	assert_eq(commands[1], "paste", "nonzero exit falls back")

	-- Force image on a local host.
	reset_world()
	paste_image(make_cx())
	assert_eq(#runs, 1, "image helper run")
	argv_is(runs[1], "10", "image", "")
	finish_run(1, { status = "no_image" })
	assert_eq(#toasts, 1, "no image notice")
	assert_eq(toasts[1].level, "info", "no image is informational")
end

do
	local paste = overrides.paste
	local paste_image = command_defs.paste_image.run

	reset_world()
	paste_image(make_cx())
	finish_run(1, { status = "attached" })
	assert_eq(#toasts, 0, "attached force image is quiet")

	reset_world()
	paste_image(make_cx())
	finish_run(1, { status = "error", message = "Clipboard read timed out." })
	assert_eq(#toasts, 1, "force image error toast")
	assert_eq(toasts[1].text, "Clipboard read timed out.", "force image safe message")

	-- Remote upload requires an explicit, exact Tern host match and kind remote.
	local hosts = {
		{ id = 1, name = "local", kind = "local", state = "connected" },
		{ id = 2, name = "gateway", address = "gateway.example", kind = "remote", state = "connected" },
	}
	reset_world({ hosts = hosts, current_host_idx = 2, env = { HERMES_CHAT_GATEWAY_HOST = "gateway" } })
	assert_eq(paste(make_cx()), true, "remote paste claimed")
	argv_is(runs[1], "10", "paste", "gateway")
	finish_run(1, { status = "attached" })
	assert_eq(#commands, 0, "remote image attached")

	reset_world({ hosts = hosts, current_host_idx = 2, env = { HERMES_CHAT_GATEWAY_HOST = "gateway.example" } })
	paste_image(make_cx())
	argv_is(runs[1], "10", "image", "gateway.example")
	finish_run(1, { status = "attached" })

	-- Substring is not a match; image paste refuses without staging locally.
	reset_world({ hosts = hosts, current_host_idx = 2, env = { HERMES_CHAT_GATEWAY_HOST = "gate" } })
	paste_image(make_cx())
	assert_eq(#runs, 0, "mismatched alias does not run helper")
	assert_eq(#toasts, 1, "mismatched alias tells the user")
	assert_true(string.find(toasts[1].text, "does not match", 1, true) ~= nil, "mismatch message")

	reset_world({ hosts = hosts, current_host_idx = 2, env = { HERMES_CHAT_GATEWAY_HOST = "gate" } })
	paste(make_cx())
	assert_eq(#runs, 1, "paste probes text when alias mismatches")
	argv_is(runs[1], "10", "text", "")
	finish_run(1, { status = "text" })
	assert_eq(commands[1], "paste", "text still pastes normally")
	assert_eq(#toasts, 0, "text avoids mismatch toast")

	-- Remote host with no env: no silent local staging; text still works.
	reset_world({ hosts = hosts, current_host_idx = 2 })
	paste_image(make_cx())
	assert_eq(#runs, 0, "unconfigured remote image is refused")
	assert_eq(#toasts, 1, "unconfigured remote image toast")
	assert_true(string.find(toasts[1].text, "HERMES_CHAT_GATEWAY_HOST", 1, true) ~= nil, "config hint")

	reset_world({ hosts = hosts, current_host_idx = 2 })
	paste(make_cx())
	argv_is(runs[1], "10", "text", "")
	finish_run(1, { status = "no_text" })
	assert_eq(#toasts, 1, "no text on unconfigured remote explains image config")
	assert_eq(#commands, 0, "no native paste without text")

	-- Invalid alias is rejected before spawning.
	reset_world({ hosts = hosts, current_host_idx = 2, env = { HERMES_CHAT_GATEWAY_HOST = "bad host;" } })
	paste_image(make_cx())
	assert_eq(#runs, 0, "invalid alias not passed to helper")
	assert_eq(#toasts, 1, "invalid alias toast")
	assert_true(string.find(toasts[1].text, "not a valid SSH alias", 1, true) ~= nil, "validation message")

	reset_world({ hosts = hosts, current_host_idx = 2, env = { HERMES_CHAT_GATEWAY_HOST = "bad host;" } })
	paste(make_cx())
	argv_is(runs[1], "10", "text", "")
	finish_run(1, { status = "text" })
	assert_eq(commands[1], "paste", "text paste survives invalid alias config")
	assert_eq(#toasts, 0, "text paste is quiet")

	-- Local host never uploads over SSH even when env matches its name.
	local local_named = {
		{ id = 1, name = "gateway", kind = "local", state = "connected" },
	}
	reset_world({ hosts = local_named, current_host_idx = 1, env = { HERMES_CHAT_GATEWAY_HOST = "gateway" } })
	paste(make_cx())
	argv_is(runs[1], "10", "paste", "")
	finish_run(1, { status = "attached" })

	-- Callback guards: focus change discards stale result and clears in-flight state.
	reset_world()
	local first_cx = make_cx()
	paste(first_cx)
	assert_eq(#runs, 1, "in flight run")
	world.focused = 20
	world.panes = { { pane = 20, block = "hermes-chat.chat" } }
	finish_run(1, { status = "no_image" })
	assert_eq(#commands, 0, "stale focus does not paste")
	assert_eq(#toasts, 0, "stale focus is quiet")
	paste(make_cx())
	assert_eq(#runs, 2, "in-flight state cleared after stale result")
	finish_run(2, { status = "attached" })

	-- Callback guards: host switch discards stale result.
	local two_locals = {
		{ id = 1, name = "one", kind = "local", state = "connected" },
		{ id = 2, name = "two", kind = "local", state = "connected" },
	}
	reset_world({ hosts = two_locals, current_host_idx = 1 })
	paste(make_cx())
	world.current_host_idx = 2
	world.panes = { { pane = 10, block = "hermes-chat.chat" } }
	finish_run(1, { status = "no_image" })
	assert_eq(#commands, 0, "stale host does not paste")
	assert_eq(#toasts, 0, "stale host is quiet")

	-- Callback with nil cx is ignored.
	reset_world()
	paste(make_cx())
	finish_run(1, { status = "no_image" }, { nil_cx = true })
	assert_eq(#commands, 0, "nil callback context ignored")
	assert_eq(#toasts, 0, "nil callback context quiet")

	-- Coalesce repeated requests while one helper runs.
	reset_world()
	local cx = make_cx()
	assert_eq(paste(cx), true, "first paste claimed")
	assert_eq(paste(cx), true, "second paste claimed")
	assert_eq(#runs, 1, "duplicate paste coalesced")
	paste_image(cx)
	assert_eq(#runs, 1, "image command coalesced")
	assert_eq(#toasts, 0, "coalesced command is quiet")
	finish_run(1, { status = "attached" })
	paste(cx)
	assert_eq(#runs, 2, "new request after completion")
	finish_run(2, { status = "attached" })

	-- Spawn failures: override falls back to native paste, command shows error.
	reset_world()
	throw_run = true
	assert_eq(paste(make_cx()), false, "spawn failure releases paste")
	assert_eq(#toasts, 1, "spawn failure toast")
	assert_eq(toasts[1].text, "Could not start the clipboard helper.", "spawn failure message")
	reset_world()
	throw_run = true
	paste_image(make_cx())
	assert_eq(#toasts, 1, "image spawn failure toast")
end

do
	local open = command_defs.open.run

	-- Configured remote target ignores a Hermes block on the wrong host, switches,
	-- rechecks the host on the timer, then focuses an existing block there.
	local hosts = {
		{ id = 1, name = "local", kind = "local", state = "connected" },
		{ id = 2, name = "gateway", kind = "remote", state = "connected" },
	}
	reset_world({
		hosts = hosts,
		current_host_idx = 1,
		panes = { { pane = 10, block = "hermes-chat.chat" } },
		env = { HERMES_CHAT_GATEWAY_HOST = "gateway" },
	})
	open(make_cx())
	assert_eq(#layout_focus, 0, "wrong-host Hermes block not focused")
	assert_eq(#new_blocks, 0, "no block before host switch completes")
	assert_eq(#switches, 1, "switched to configured host")
	assert_eq(switches[1], 2, "switched to target host id")
	assert_eq(#timers, 1, "waits for host switch")

	-- Switch has not landed yet: timer callback must not open on the old host.
	world.switch_effect = "none"
	world.current_host_idx = 1
	fire_timer()
	assert_eq(#new_blocks, 0, "stale host switch does not open")
	assert_eq(#layout_focus, 0, "stale host switch does not focus")

	-- Switch landed and target already has a Hermes block: focus it, don't open.
	reset_world({
		hosts = hosts,
		current_host_idx = 1,
		panes = { { pane = 10, block = "hermes-chat.chat" } },
		env = { HERMES_CHAT_GATEWAY_HOST = "gateway" },
	})
	open(make_cx())
	world.panes = { { pane = 44, block = "hermes-chat.chat" } }
	fire_timer()
	assert_eq(#layout_focus, 1, "existing target block focused")
	assert_eq(layout_focus[1], 44, "focused target pane")
	assert_eq(#new_blocks, 0, "existing target block avoids a second block")

	-- Switch landed with no Hermes block: open one there, not before.
	reset_world({
		hosts = hosts,
		current_host_idx = 1,
		panes = { { pane = 10, block = "hermes-chat.chat" } },
		env = { HERMES_CHAT_GATEWAY_HOST = "gateway" },
	})
	open(make_cx())
	world.panes = {}
	fire_timer()
	assert_eq(#new_blocks, 1, "opened block on target")
	assert_eq(new_blocks[1], "hermes-chat.chat", "opened Hermes block")
	reset_world({
		hosts = hosts,
		current_host_idx = 1,
		panes = { { pane = 10, block = "hermes-chat.chat" } },
		env = { HERMES_CHAT_GATEWAY_HOST = "gateway" },
	})
	open(make_cx())
	world.panes = {}
	world.new_block_ok = false
	fire_timer()
	assert_eq(#new_blocks, 1, "attempted open")
	assert_eq(#toasts, 1, "open failure toast")
	assert_true(string.find(toasts[1].text, "on gateway", 1, true) ~= nil, "open failure names target host")

	-- Current host is already the configured target.
	reset_world({
		hosts = hosts,
		current_host_idx = 2,
		panes = { { pane = 55, block = "hermes-chat.chat" } },
		env = { HERMES_CHAT_GATEWAY_HOST = "gateway" },
	})
	open(make_cx())
	assert_eq(#switches, 0, "no switch when already on target")
	assert_eq(#layout_focus, 1, "focused existing block on target")
	assert_eq(layout_focus[1], 55, "target pane focused")

	-- No env: current host, existing block wins.
	reset_world({ panes = { { pane = 12, block = "hermes-chat.chat" } } })
	open(make_cx())
	assert_eq(#layout_focus, 1, "existing local block focused")
	assert_eq(layout_focus[1], 12, "local pane focused")
	assert_eq(#new_blocks, 0, "no new block needed")

	-- Not connected target refuses without switching.
	local offline = {
		{ id = 1, name = "local", kind = "local", state = "connected" },
		{ id = 2, name = "gateway", kind = "remote", state = "failed" },
	}
	reset_world({ hosts = offline, env = { HERMES_CHAT_GATEWAY_HOST = "gateway" } })
	open(make_cx())
	assert_eq(#switches, 0, "offline host not switched")
	assert_eq(#new_blocks, 0, "offline host not opened")
	assert_eq(#toasts, 1, "offline toast")
	assert_eq(toasts[1].text, "Not connected to gateway", "offline message")

	-- Missing target and invalid alias refuse cleanly.
	reset_world({ env = { HERMES_CHAT_GATEWAY_HOST = "ghost" } })
	open(make_cx())
	assert_eq(#new_blocks, 0, "missing host not opened")
	assert_eq(#toasts, 1, "missing host toast")
	assert_true(string.find(toasts[1].text, "No ghost host", 1, true) ~= nil, "missing host message")

	reset_world({ env = { HERMES_CHAT_GATEWAY_HOST = "bad host;" } })
	open(make_cx())
	assert_eq(#new_blocks, 0, "invalid alias not opened")
	assert_eq(#toasts, 1, "invalid alias open toast")

	-- Configured local host opens there locally (no upload involved).
	local named_local = { { id = 1, name = "gateway", kind = "local", state = "connected" } }
	reset_world({ hosts = named_local, panes = {}, env = { HERMES_CHAT_GATEWAY_HOST = "gateway" }, new_block_pane = 77 })
	open(make_cx())
	assert_eq(#new_blocks, 1, "named local target opened")
	assert_eq(#switches, 0, "named local already current")
end

print("PASS: window clipboard routing and Open Hermes host targeting")
