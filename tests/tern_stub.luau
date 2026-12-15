-- Lightweight Tern host runtime stub for running host.luau tests in the Luau VM.
local captured_block_def: any = nil
local bridge_stdout_cb: ((string) -> ())? = nil
local sent_to_bridge: { string } = {}
local last_frames: { any } = {}
local last_status: { state: string, opts: any }? = nil
local render_count = 0

local fs_files: { [string]: any } = {}
local fs_read_counts: { [string]: number } = {}
local spawns: { any } = {}
local timers: { { ms: number, cb: () -> () } } = {}

local function make_node(k: string, p: any?, c: any?): any
	return {
		k = k,
		p = p or {},
		c = c or {},
	}
end

local ui = {
	node = make_node,
	span = function(text: string, cls: string?)
		return { text = text, cls = cls }
	end,
	text = function(val: any)
		return make_node("text", { text = val }, {})
	end,
	md = function(text: string)
		return make_node("md", { text = text }, {})
	end,
	code = function(text: string, lang: string?)
		return make_node("code", { text = text, lang = lang }, {})
	end,
	row = function(children: { any })
		return make_node("row", {}, children)
	end,
	col = function(children: { any })
		return make_node("col", {}, children)
	end,
	button = function(label: string, props: any?)
		local p = if type(props) == "table" then table.clone(props) else {}
		p.label = label
		return make_node("button", p, {})
	end,
	card = function(head: any, children: { any }, props: any?)
		local p = if type(props) == "table" then table.clone(props) else {}
		p.head = head
		return make_node("card", p, children)
	end,
}

-- Minimal JSON encoder/decoder sufficient for test bridge payloads (tables passed directly via hook)
local next_msg_id = 0
local staged_msgs: { [string]: any } = {}

local __tern_test = {
	get_block_def = function()
		return captured_block_def
	end,
	emit_bridge = function(tbl: any)
		assert(bridge_stdout_cb ~= nil, "bridge stdout callback not registered")
		next_msg_id += 1
		local token = "MSG:" .. tostring(next_msg_id)
		staged_msgs[token] = tbl
		bridge_stdout_cb(token)
	end,
	set_file = function(path: string, data: any)
		fs_files[path] = data
		fs_read_counts[path] = 0
	end,
	clear_files = function()
		fs_files = {}
		fs_read_counts = {}
	end,
	get_read_count = function(path: string?): number
		if path ~= nil then
			return fs_read_counts[path] or 0
		end
		local total = 0
		for _, n in fs_read_counts do
			total += n
		end
		return total
	end,
	get_last_spawn = function()
		return spawns[#spawns]
	end,
	get_spawn_count = function()
		return #spawns
	end,
	emit_exit = function(status: number, stderr: string?)
		assert(#spawns > 0, "no child spawned")
		local hooks = spawns[#spawns].hooks
		assert(hooks.exit ~= nil, "spawn has no exit hook")
		hooks.exit({ pid = 1234, status = status, stderr = stderr or "" })
	end,
	get_timers = function()
		return timers
	end,
	run_timers = function()
		local pending = timers
		timers = {}
		for _, timer in pending do
			timer.cb()
		end
	end,
	get_sent = function()
		return sent_to_bridge
	end,
	get_frames = function()
		return last_frames
	end,
	get_status = function()
		return last_status
	end,
	get_render_count = function()
		return render_count
	end,
	make_cx = function(pane_id: number)
		return {
			pane = pane_id,
			render = function(_self: any)
				render_count += 1
			end,
			frame = function(_self: any, cmds: any)
				table.insert(last_frames, cmds)
			end,
			status = function(_self: any, st: string, opts: any)
				last_status = { state = st, opts = opts }
			end,
			blob = function(_self: any, _bytes: string, _mime: string)
				return "blob-1"
			end,
		}
	end,
}

local tern = {
	ui = ui,
	plugin = { dir = "/tmp/hermes-chat-test" },
	json = {
		encode = function(val: any): string
			if type(val) == "table" and val.op ~= nil then
				if val.op == "approve" then
					local out = "approve:" .. tostring(val.prompt_id or "") .. ":" .. tostring(val.choice or "")
					if val.execution_generation ~= nil then
						out ..= ":" .. tostring(val.execution_generation)
					end
					return out
				end
				local out = tostring(val.op) .. ":" .. tostring(val.text or "")
				if val.queue then out ..= ":queue" end
				return out
			end
			return "{}"
		end,
		decode = function(line: string): any
			local hit = staged_msgs[line]
			if hit ~= nil then
				staged_msgs[line] = nil
				return hit
			end
			error("unknown json line: " .. line)
		end,
	},
	process = {
		spawn = function(argv: { string }, hooks: any)
			bridge_stdout_cb = hooks.stdout
			local child = {
				closed_stdin = false,
				killed = false,
				write = function(_self: any, data: string)
					table.insert(sent_to_bridge, (string.gsub(data, "\n$", "")))
				end,
				close_stdin = function(self: any)
					self.closed_stdin = true
				end,
				kill = function(self: any, _sig: string?)
					self.killed = true
				end,
			}
			table.insert(spawns, { argv = argv, hooks = hooks, child = child })
			return child
		end,
	},
	timer = function(ms: number, cb: () -> ())
		table.insert(timers, { ms = ms, cb = cb })
	end,
	on = function(_ev: string, _cb: any) end,
	log = {
		debug = function(...) end,
		warn = function(...) end,
	},
	getenv = function(_k: string)
		return "/home/example"
	end,
	fs = {
		exists = function(p: string)
			return fs_files[p] ~= nil
		end,
		read = function(p: string, _max: number?)
			fs_read_counts[p] = (fs_read_counts[p] or 0) + 1
			local v = fs_files[p]
			if v == false then
				error("read failed: " .. p)
			end
			return if type(v) == "string" then v else ""
		end,
	},
	base64 = {
		decode = function(s: string)
			return s
		end,
	},
	sha256 = function(s: string)
		return s
	end,
	block = {
		define = function(_id: string, def: any)
			captured_block_def = def
		end,
	},
}
