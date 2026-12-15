local world: any
local env: { [string]: string } = {}
local runs: { any } = {}
local timers: { any } = {}
local toasts: { any } = {}
local commands: { string } = {}
local layout_focus: { number } = {}
local new_blocks: { string } = {}
local switches: { number } = {}
local overrides: { [string]: any } = {}
local command_defs: { [string]: any } = {}
local throw_run = false
local decoded_next: any = nil
local decode_error_next = false

local function host_by_id(id: number, hosts: { any }): number?
	for index, host in hosts do
		if host.id == id then
			return index
		end
	end
	return nil
end

local function make_cx(): any
	local cx: any = {}
	cx.session = {
		focused = function(_self: any)
			return world.focused
		end,
		panes = function(_self: any)
			return world.panes
		end,
		block_types = function(_self: any)
			if world.has_block_type then
				return { { kind = "hermes-chat.chat" } }
			end
			return {}
		end,
	}
	cx.hosts = {
		current = function(_self: any)
			return world.hosts[world.current_host_idx]
		end,
		list = function(_self: any)
			return world.hosts
		end,
		switch = function(_self: any, id: number)
			table.insert(switches, id)
			if world.switch_effect == "apply" then
				local index = host_by_id(id, world.hosts)
				if index ~= nil then
					world.current_host_idx = index
				end
			elseif world.switch_effect == "other" then
				world.current_host_idx = world.other_host_idx
			end
		end,
	}
	cx.layout = {
		focus = function(_self: any, pane: number)
			table.insert(layout_focus, pane)
			world.focused = pane
		end,
	}
	cx.new_block = function(_self: any, kind: string, _args: any, _how: any, _opts: any)
		table.insert(new_blocks, kind)
		if world.new_block_ok then
			return world.new_block_pane
		end
		return nil
	end
	cx.toast = function(_self: any, level: string, text: string, sub: string?)
		table.insert(toasts, { level = level, text = text, sub = sub })
	end
	cx.command = function(_self: any, id: string)
		table.insert(commands, id)
	end
	return cx
end

local function reset_world(opts: any?)
	opts = opts or {}
	world = {
		hosts = opts.hosts or { { id = 1, name = "local", kind = "local", state = "connected" } },
		current_host_idx = opts.current_host_idx or 1,
		focused = if opts.focused ~= nil then opts.focused else 10,
		panes = opts.panes or { { pane = 10, block = "hermes-chat.chat" } },
		has_block_type = if opts.has_block_type ~= nil then opts.has_block_type else true,
		new_block_ok = if opts.new_block_ok ~= nil then opts.new_block_ok else true,
		new_block_pane = opts.new_block_pane or 99,
		switch_effect = opts.switch_effect or "apply",
		other_host_idx = opts.other_host_idx or 1,
	}
	env = {}
	if opts.env ~= nil then
		for key, value in opts.env do
			env[key] = value
		end
	end
	runs = {}
	timers = {}
	toasts = {}
	commands = {}
	layout_focus = {}
	new_blocks = {}
	switches = {}
	throw_run = false
	decoded_next = nil
	decode_error_next = false
end

local tern = {
	plugin = { dir = "/plugin/hermes-chat" },
	getenv = function(name: string)
		return env[name]
	end,
	json = {
		decode = function(_text: string): any
			if decode_error_next then
				error("bad json")
			end
			return decoded_next
		end,
	},
	process = {
		run = function(argv: { string }, opts: any, cb: any)
			if type(opts) == "function" then
				cb = opts
				opts = nil
			end
			if throw_run then
				throw_run = false
				error("spawn failed")
			end
			table.insert(runs, { argv = argv, opts = opts, cb = cb })
		end,
	},
	override = function(id: string, fn: any)
		overrides[id] = fn
	end,
	command = function(def: any)
		command_defs[def.id] = def
	end,
	timer = function(ms: number, fn: any)
		table.insert(timers, { ms = ms, fn = fn })
	end,
}

local function finish_run(index: number?, decoded: any, opts: any?)
	opts = opts or {}
	local run = runs[index or #runs]
	assert(run ~= nil and run.cb ~= nil, "no pending clipboard run")
	decoded_next = decoded
	decode_error_next = opts.decode_error == true
	local later = if opts.nil_cx then nil else (opts.cx or make_cx())
	local res = {
		status = opts.status or 0,
		stdout = opts.stdout or "{}",
		stderr = "",
		timed_out = opts.timed_out == true,
	}
	run.cb(res, later)
	decoded_next = nil
	decode_error_next = false
end

local function fire_timer(cx: any?)
	assert(#timers > 0, "no pending timer")
	local timer = table.remove(timers, 1)
	timer.fn(if cx ~= nil then cx else make_cx())
end

local function assert_eq(actual: any, expected: any, msg: string)
	if actual ~= expected then
		error(string.format("%s: expected %s, got %s", msg, tostring(expected), tostring(actual)), 2)
	end
end

local function assert_true(value: any, msg: string)
	if not value then
		error(msg, 2)
	end
end

local function argv_is(run: any, pane: string, mode: string, remote: string)
	local argv = run.argv
	assert_eq(argv[#argv - 2], pane, "target pane")
	assert_eq(argv[#argv - 1], mode, "text or image selection")
	assert_eq(argv[#argv], remote, "upload destination")
end
