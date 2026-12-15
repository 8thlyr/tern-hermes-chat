-- Lightweight Tern host runtime stub for running host.luau tests in the Luau VM.
local captured_block_def: any = nil
local bridge_stdout_cb: ((string) -> ())? = nil
local sent_to_bridge: { string } = {}
local last_frames: { any } = {}
local last_status: { state: string, opts: any }? = nil
local render_count = 0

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
		spawn = function(_argv: { string }, hooks: any)
			bridge_stdout_cb = hooks.stdout
			return {
				write = function(_self: any, data: string)
					table.insert(sent_to_bridge, (string.gsub(data, "\n$", "")))
				end,
				close_stdin = function(_self: any) end,
				kill = function(_self: any, _sig: string?) end,
			}
		end,
	},
	timer = function(_ms: number, _cb: () -> ()) end,
	on = function(_ev: string, _cb: any) end,
	log = {
		debug = function(...) end,
		warn = function(...) end,
	},
	getenv = function(_k: string)
		return "/home/example"
	end,
	fs = {
		exists = function(_p: string)
			return false
		end,
		read = function(_p: string, _max: number?)
			return ""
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
