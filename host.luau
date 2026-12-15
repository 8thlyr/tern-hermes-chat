--!strict
-- Hermes Chat: native Tern chat block synced 1:1 with the active Hermes Telegram DM thread.
-- Spawns hermes-bridge (JSON-lines over stdin/stdout) which attaches directly to the active
-- Telegram DM session via Hermes's canonical gateway WebSocket (~/.hermes/gateway.sock).

local ui = tern.ui
local Outbox = require("./outbox")

type ProfileEntry = {
	id: string,
	label: string,
}

type ProviderEntry = {
	slug: string,
	name: string,
	is_current: boolean?,
	models: { string },
}

type FlatModelEntry = {
	id: string,
	model: string,
	provider: string,
	provider_name: string,
	is_current_provider: boolean,
}

type ImageRef = {
	path: string?,
	data_b64: string?,
	mime: string,
	name: string,
}

type PendingAttachment = Outbox.Attachment

type LinkRef = {
	href: string,
	label: string,
}

type TurnPart = {
	kind: string,
	id: string?,
	name: string?,
	target: string?,
	status: string?,
	text: string?,
	images: { ImageRef }?,
	links: { LinkRef }?,
	at: number?,
	took: number?,
}

type NoticeItem = {
	id: string?,
	kind: string?,
	label: string?,
	detail: string?,
	status: string?,
	exit_code: number?,
	failed: boolean?,
	command: string?,
	output: string?,
}

type SystemNotice = {
	kind: string,
	tone: string?,
	icon: string?,
	title: string,
	meta: string?,
	subtitle: string?,
	body: string?,
	items: { NoticeItem }?,
}

type BgWorker = {
	id: string,
	kind: string,
	label: string,
	detail: string?,
	started_at: number?,
}

type Turn = {
	id: string,
	role: string,
	ts: number?,
	took_ms: number?,
	text: string?,
	notice: SystemNotice?,
	images: { ImageRef }?,
	links: { LinkRef }?,
	parts: { TurnPart }?,
}

type CompletionItem = {
	text: string?,
	display: string?,
	meta: string?,
	kind: string?,
}

type ApprovalItem = {
	prompt_id: string,
	execution_generation: number?,
	command: string,
	reason: string?,
}

type UndoEntry = {
	text: string,
	cursor: number,
}

type LiveTool = {
	id: string,
	name: string,
	target: string,
	status: string,
	started_at: number,
	took: number?,
}

type QueuedMsg = Outbox.Item

type SlashOutput = {
	id: string,
	command: string,
	output: string,
	ok: boolean,
	ts: number,
	after_turn_id: string,
}

type TurnRenderItem = {
	kind: string, -- "single" | "bg_group"
	turn: Turn?,
	key: string?,
	turns: { Turn }?,
	job_count: number?,
	failed_count: number?,
	tool_count: number?,
	thought_count: number?,
	first_ts: number?,
	last_ts: number?,
	noun: string?,
}

type State = {
	pane: number,
	cx: BlockCx,
	child: Child?,
	conn: string,
	conn_reason: string?,
	profile: string,
	label: string,
	profiles: { ProfileEntry },
	session_id: string,
	binding: string,
	generation: number?,
	bridge_id: number,
	model: string,
	provider: string,
	reasoning: string,
	context_used: number,
	context_max: number,
	model_providers: { ProviderEntry },
	running: boolean,
	turn_started_at: number?,
	working_run_id: number,
	working_age_ms: number,
	turns: { Turn },
	last_turn_id: string,
	respawn_delay_ms: number,
	unloaded: boolean,
	total: number,
	hidden: number,
	-- Live streaming turn state
	live_text: string,
	live_thinking: string,
	live_tools: { LiveTool },
	pending_user: string?,
	pending_user_notice: SystemNotice?,
	pending_images: { ImageRef },
	queued_msgs: { QueuedMsg },
	next_queue_id: number,
	compression_request: string?,
	bg_workers: { BgWorker },
	bg_expanded: boolean,
	bg_fold_open: { [string]: boolean },
	slash_outputs: { SlashOutput },
	next_slash_id: number,
	-- Composer state
	draft: string,
	cursor: number,
	anchor: number?,
	attachments: { PendingAttachment },
	next_att_id: number,
	blobs: { [string]: string },
	undo_stack: { UndoEntry },
	history: { string },
	history_idx: number?,
	history_saved: string,
	-- Slash completion & native pickers
	slash_catalog: { CompletionItem },
	completions: { CompletionItem },
	comp_idx: number,
	comp_open: boolean,
	comp_query: string,
	comp_dismissed_for: string?,
	active_picker: string?, -- "model" | "effort" | "profile" | nil
	picker_query: string,
	picker_selected: string,
	model_scope: string,
	-- Approvals & notices
	approvals: { ApprovalItem },
	error_msg: string?,
	notice_msg: string?,
}

-- Track all live block bridges so unload tears them down cleanly.
local active_children: { [number]: Child } = {}
local active_states: { [number]: State } = {}

--------------------------------------------------------------------------------
-- UTF-16 <-> UTF-8 helpers (Tern editor offsets are UTF-16 code units)
--------------------------------------------------------------------------------

local function utf16_len(s: string): number
	local n = 0
	for _, cp in utf8.codes(s) do
		n += if cp > 0xFFFF then 2 else 1
	end
	return n
end

local function utf16_to_byte(s: string, u16: number): number
	if u16 <= 0 then
		return 1
	end
	local acc = 0
	for pos, cp in utf8.codes(s) do
		if acc >= u16 then
			return pos
		end
		acc += if cp > 0xFFFF then 2 else 1
	end
	return #s + 1
end

local function prev_u16_step(s: string, u16: number): number
	if u16 <= 0 then
		return 0
	end
	local acc = 0
	local last = 0
	for _, cp in utf8.codes(s) do
		local w = if cp > 0xFFFF then 2 else 1
		if acc >= u16 then
			return last
		end
		last = acc
		acc += w
	end
	return last
end

local function next_u16_step(s: string, u16: number): number
	local acc = 0
	for _, cp in utf8.codes(s) do
		local w = if cp > 0xFFFF then 2 else 1
		acc += w
		if acc > u16 then
			return acc
		end
	end
	return acc
end

local function splice_u16(s: string, from_u16: number, to_u16: number, insert_text: string): (string, number)
	local len = utf16_len(s)
	local a = math.clamp(from_u16, 0, len)
	local b = math.clamp(to_u16, 0, len)
	if a > b then
		a, b = b, a
	end
	local ba = utf16_to_byte(s, a)
	local bb = utf16_to_byte(s, b)
	local out = string.sub(s, 1, ba - 1) .. insert_text .. string.sub(s, bb)
	return out, a + utf16_len(insert_text)
end

local function push_undo(state: State)
	local stack = state.undo_stack
	local top = stack[#stack]
	if top and top.text == state.draft and top.cursor == state.cursor then
		return
	end
	table.insert(stack, { text = state.draft, cursor = state.cursor })
	if #stack > 50 then
		table.remove(stack, 1)
	end
end

local function format_time(ts: number?): string?
	if ts == nil or ts <= 0 then
		return nil
	end
	return os.date("%H:%M", math.floor(ts))
end

local function format_duration(ms: number?): string?
	if ms == nil or ms < 1000 then
		return nil
	end
	local total_s = math.floor(ms / 1000)
	local mins = math.floor(total_s / 60)
	local secs = total_s % 60
	if mins > 0 then
		return string.format("%dm %02ds", mins, secs)
	end
	return string.format("%ds", secs)
end

local function trim(s: string): string
	return (string.gsub(s, "^%s*(.-)%s*$", "%1"))
end

-- `/q <message>` (or `/Q`) queues the body for the next turn instead of steering.
-- It only matches the exact token: `/quit`, `/query` and `/qfoo` stay ordinary input.
local function parse_queue_shortcut(raw: string): (string?, boolean)
	local text = trim(raw)
	local token = string.sub(text, 1, 2)
	if token ~= "/q" and token ~= "/Q" then
		return nil, false
	end
	local rest = string.sub(text, 3)
	if rest == "" then
		return "", true
	end
	if string.match(rest, "^%s") == nil then
		return nil, false
	end
	return trim(rest), true
end

local EFFORT_LEVELS: { { id: string, label: string, detail: string } } = {
	{ id = "off", label = "Off", detail = "No extended reasoning" },
	{ id = "minimal", label = "Minimal", detail = "Fastest light pass" },
	{ id = "low", label = "Low", detail = "Brief reasoning" },
	{ id = "medium", label = "Medium", detail = "Balanced speed and depth" },
	{ id = "high", label = "High", detail = "Deep multi-step reasoning" },
	{ id = "xhigh", label = "Xhigh", detail = "Maximum reasoning budget" },
}

local function normalize_effort(raw: string?): string
	if raw == nil or raw == "" then
		return "high"
	end
	local s = string.lower(trim(raw))
	if s == "none" or s == "off" or s == "false" or s == "0" then
		return "off"
	end
	if s == "minimal" or s == "low" or s == "medium" or s == "high" or s == "xhigh" or s == "max" then
		return if s == "max" then "xhigh" else s
	end
	return "high"
end

local function effort_label(level: string): string
	for _, e in EFFORT_LEVELS do
		if e.id == level then
			return e.label
		end
	end
	return "High"
end

local function format_tokens_short(n: number): string
	if n >= 1000000 then
		local m = n / 1000000
		if math.abs(m - math.floor(m + 0.5)) < 0.05 then
			return tostring(math.floor(m + 0.5)) .. "M"
		end
		return string.format("%.1fM", m)
	end
	if n >= 1000 then
		return tostring(math.floor(n / 1000 + 0.5)) .. "K"
	end
	return tostring(math.floor(n))
end

local function short_model_label(model: string): string
	local slash = string.find(model, "/", 1, true)
	if slash ~= nil then
		return string.sub(model, slash + 1)
	end
	return model
end

local function build_filtered_models(state: State): { FlatModelEntry }
	local out: { FlatModelEntry } = {}
	local q = string.lower(trim(state.picker_query))
	local scope = state.model_scope
	-- Put current provider first when viewing "all"
	local ordered: { ProviderEntry } = {}
	for _, p in state.model_providers do
		if p.is_current then
			table.insert(ordered, p)
		end
	end
	for _, p in state.model_providers do
		if not p.is_current then
			table.insert(ordered, p)
		end
	end
	for _, p in ordered do
		if q ~= "" or scope == "all" or scope == "" or scope == p.slug then
			for _, m in p.models do
				local hay = string.lower(m .. " " .. p.slug .. " " .. p.name)
				if q == "" or string.find(hay, q, 1, true) ~= nil then
					table.insert(out, {
						id = p.slug .. "::" .. m,
						model = m,
						provider = p.slug,
						provider_name = p.name,
						is_current_provider = p.is_current == true,
					})
				end
			end
		end
	end
	return out
end

--------------------------------------------------------------------------------
-- Image blobs & attachment helpers
--------------------------------------------------------------------------------

local MAX_IMAGE_BYTES = 10 * 1024 * 1024

local IMAGE_MIMES: { [string]: string } = {
	png = "image/png",
	jpg = "image/jpeg",
	jpeg = "image/jpeg",
	gif = "image/gif",
	webp = "image/webp",
}

local function mime_for_path(path: string): string?
	local ext = string.match(path, "%.([%w]+)$")
	if ext == nil then
		return nil
	end
	return IMAGE_MIMES[string.lower(ext)]
end

local function basename(path: string): string
	return string.match(path, "([^/]+)$") or path
end

local function load_image_blob(state: State, img: ImageRef): string?
	local cache_key: string? = nil
	if img.path ~= nil and #img.path > 0 then
		cache_key = "p:" .. img.path
	elseif img.data_b64 ~= nil and #img.data_b64 > 0 then
		cache_key = "b:" .. tern.sha256(img.data_b64)
	end
	if cache_key == nil then
		return nil
	end
	local cached = state.blobs[cache_key]
	if cached ~= nil then
		return cached
	end

	local bytes: string? = nil
	if img.path ~= nil and #img.path > 0 then
		local ok, data = pcall(tern.fs.read, img.path, MAX_IMAGE_BYTES)
		if ok and type(data) == "string" and #data > 0 then
			bytes = data
		end
	elseif img.data_b64 ~= nil and #img.data_b64 > 0 then
		local ok, data = pcall(tern.base64.decode, img.data_b64)
		if ok and type(data) == "string" and #data > 0 then
			bytes = data
		end
	end
	if bytes == nil then
		return nil
	end

	local bok, blob_id = pcall(function()
		return state.cx:blob(bytes, img.mime)
	end)
	if bok and type(blob_id) == "string" and #blob_id > 0 then
		state.blobs[cache_key] = blob_id
		return blob_id
	end
	return nil
end

local function unescape_shell_path(raw: string): string
	local s = trim(raw)
	if string.sub(s, 1, 7) == "@image:" then
		s = trim(string.sub(s, 8))
	elseif string.sub(s, 1, 1) == "@" then
		s = trim(string.sub(s, 2))
	end
	if (#s >= 2 and string.sub(s, 1, 1) == "'" and string.sub(s, #s, #s) == "'")
		or (#s >= 2 and string.sub(s, 1, 1) == '"' and string.sub(s, #s, #s) == '"')
	then
		s = string.sub(s, 2, #s - 1)
	else
		s = (string.gsub(s, "\\(.)", "%1"))
	end
	if string.sub(s, 1, 7) == "file://" then
		s = string.sub(s, 8)
		s = (string.gsub(s, "%%20", " "))
	end
	if string.sub(s, 1, 2) == "~/" then
		local home = tern.getenv("HOME")
		if home ~= nil and #home > 0 then
			s = home .. string.sub(s, 2)
		end
	end
	return s
end

-- Parses a pasted string that consists strictly of 1+ existing local image paths.
-- Returns nil if any token is not an existing local image file.
local function parse_pasted_image_paths(raw: string): { string }?
	local s = trim(raw)
	if s == "" then
		return nil
	end
	-- First try the entire trimmed string as a single path (handles unquoted paths with spaces).
	local whole = unescape_shell_path(s)
	if string.sub(whole, 1, 1) == "/" and mime_for_path(whole) ~= nil then
		local ok, exists = pcall(tern.fs.exists, whole)
		if ok and exists then
			return { whole }
		end
	end
	-- Otherwise split by lines (multi-file drag/paste).
	local paths: { string } = {}
	for line in string.gmatch(s, "[^\r\n]+") do
		local cand = unescape_shell_path(line)
		if string.sub(cand, 1, 1) ~= "/" or mime_for_path(cand) == nil then
			return nil
		end
		local ok, exists = pcall(tern.fs.exists, cand)
		if not ok or not exists then
			return nil
		end
		table.insert(paths, cand)
	end
	if #paths == 0 then
		return nil
	end
	return paths
end

local function stage_image_paths(state: State, paths: { string }): boolean
	local added = false
	for _, p in paths do
		local mime = mime_for_path(p)
		if mime ~= nil then
			local ok, bytes = pcall(tern.fs.read, p, MAX_IMAGE_BYTES)
			if ok and type(bytes) == "string" and #bytes > 0 then
				local blob_id = load_image_blob(state, { path = p, mime = mime, name = basename(p) })
				state.next_att_id += 1
				table.insert(state.attachments, {
					id = "att-" .. tostring(state.next_att_id),
					path = p,
					mime = mime,
					name = basename(p),
					size = #bytes,
					blob = blob_id,
				})
				added = true
			end
		end
	end
	return added
end

local function append_image_nodes(out: { Node }, state: State, images: { ImageRef }?, key_prefix: string)
	if images == nil or #images == 0 then
		return
	end
	local img_nodes: { Node } = {}
	for j, img in images do
		local blob_id = load_image_blob(state, img)
		if blob_id ~= nil then
			table.insert(img_nodes, ui.node("image", {
				key = key_prefix .. "-img-" .. tostring(j),
				blob = blob_id,
				alt = img.name,
				max = { h = "18lines" },
			}))
		end
	end
	if #img_nodes == 1 then
		table.insert(out, img_nodes[1])
	elseif #img_nodes > 1 then
		table.insert(out, ui.node("row", { key = key_prefix .. "-imgs", role = "hermes-chat.images", wrap = true }, img_nodes))
	end
end

--------------------------------------------------------------------------------
-- Bridge IPC
--------------------------------------------------------------------------------

local function focus_composer(cx: BlockCx)
	cx:frame({ { "focus", "dock.composer.editor" } })
end

local function is_omp_relay(text: string): boolean
	return string.sub(text, 1, 13) == "Message from "
end

local function parse_cron_delivery(text: string): (string?, string)
	local header, rest = string.match(text, "^%[Cron delivery:%s*([^%]\r\n]+)%]%s*\r?\n?(.*)$")
	if header == nil or trim(header) == "" then
		return nil, text
	end
	return trim(header), trim(rest or "")
end

local function is_bg_notice_turn(turn: Turn): boolean
	if turn.role ~= "user" then
		return false
	end
	if turn.notice ~= nil then
		return true
	end
	local text = turn.text or ""
	if text == "" then
		return false
	end
	if is_omp_relay(text) then
		return true
	end
	local cron_name = parse_cron_delivery(text)
	return cron_name ~= nil
end

local function is_work_only_assistant_turn(turn: Turn): boolean
	if turn.role ~= "assistant" then
		return false
	end
	local parts = turn.parts
	if parts == nil or #parts == 0 then
		return false
	end
	local has_work = false
	for _, part in parts do
		if part.kind == "md" and ((part.text ~= nil and #part.text > 0) or (part.images ~= nil and #part.images > 0)) then
			return false
		end
		if part.kind == "tool" or (part.kind == "thinking" and part.text ~= nil and #part.text > 0) then
			has_work = true
		end
	end
	return has_work
end

local function partition_turn_groups(turns: { Turn }, running: boolean, has_pending_user: boolean): { TurnRenderItem }
	local out: { TurnRenderItem } = {}
	local n = #turns
	if n == 0 then
		return out
	end

	-- If a live turn is running and its incoming background-job notice was already
	-- persisted as the trailing turn in `turns`, keep that live turn unfolded.
	local foldable_end = n
	if running and not has_pending_user and is_bg_notice_turn(turns[n]) then
		foldable_end = n - 1
	end

	local i = 1
	while i <= foldable_end do
		local t = turns[i]
		if not is_bg_notice_turn(t) then
			table.insert(out, { kind = "single", turn = t })
			i += 1
		else
			local run_turns: { Turn } = { t }
			local notice_turns = 1
			local j = i + 1
			while j <= foldable_end and (is_bg_notice_turn(turns[j]) or is_work_only_assistant_turn(turns[j])) do
				table.insert(run_turns, turns[j])
				if is_bg_notice_turn(turns[j]) then
					notice_turns += 1
				end
				j += 1
			end

			if notice_turns >= 2 then
				local job_count = 0
				local failed_count = 0
				local tool_count = 0
				local thought_count = 0
				local first_ts: number? = nil
				local last_ts: number? = nil
				local all_cron = true
				local all_relay = true

				for _, rt in run_turns do
					if rt.ts ~= nil and rt.ts > 0 then
						if first_ts == nil or rt.ts < first_ts then
							first_ts = rt.ts
						end
						if last_ts == nil or rt.ts > last_ts then
							last_ts = rt.ts
						end
					end
					if is_bg_notice_turn(rt) then
						if rt.notice ~= nil then
							all_cron = false
							if rt.notice.kind ~= "relay" then
								all_relay = false
							end
							local items = rt.notice.items
							if items ~= nil and #items > 0 then
								job_count += #items
								local item_fails = 0
								for _, it in items do
									if it.failed then
										item_fails += 1
									end
								end
								if item_fails > 0 then
									failed_count += item_fails
								elseif rt.notice.tone == "error" then
									failed_count += 1
								end
							else
								job_count += 1
								if rt.notice.tone == "error" then
									failed_count += 1
								end
							end
						else
							local txt = rt.text or ""
							if is_omp_relay(txt) then
								all_cron = false
							else
								all_relay = false
							end
							job_count += 1
						end
					elseif rt.parts ~= nil then
						for _, part in rt.parts do
							if part.kind == "tool" then
								tool_count += 1
							elseif part.kind == "thinking" and part.text ~= nil and #part.text > 0 then
								thought_count += 1
							end
						end
					end
				end

				local noun = if all_cron then "cron deliveries" elseif all_relay then "agent updates" else "background jobs"
				table.insert(out, {
					kind = "bg_group",
					key = "bg-fold-" .. run_turns[1].id,
					turns = run_turns,
					job_count = job_count,
					failed_count = failed_count,
					tool_count = tool_count,
					thought_count = thought_count,
					first_ts = first_ts,
					last_ts = last_ts,
					noun = noun,
				})
			else
				for _, rt in run_turns do
					table.insert(out, { kind = "single", turn = rt })
				end
			end
			i = j
		end
	end

	for k = foldable_end + 1, n do
		table.insert(out, { kind = "single", turn = turns[k] })
	end

	return out
end

local function compute_tail_id(state: State): string?
	if state.error_msg ~= nil and state.error_msg ~= "" then
		return "main.err-row"
	end
	if state.notice_msg ~= nil and state.notice_msg ~= "" then
		return "main.notice"
	end
	if #state.queued_msgs > 0 then
		local q = state.queued_msgs[#state.queued_msgs]
		return "main.live-q-" .. tostring(#state.queued_msgs) .. "-" .. q.id
	end
	if state.live_text ~= "" then
		return "main.live-reply"
	end
	if state.live_thinking ~= "" then
		return "main.live-thought-wrap"
	end
	if #state.live_tools > 0 then
		return "main.live-tool-" .. tostring(#state.live_tools)
	end
	if state.pending_user ~= nil or state.pending_user_notice ~= nil or #state.pending_images > 0 then
		return "main.live-user"
	end
	local last_turn = state.turns[#state.turns]
	if #state.slash_outputs > 0 then
		local last_so = state.slash_outputs[#state.slash_outputs]
		if last_turn == nil or last_so.after_turn_id == "" or last_so.after_turn_id == last_turn.id then
			return "main.slash-" .. last_so.id
		end
	end
	if last_turn == nil then
		return nil
	end
	local has_pending = state.pending_user ~= nil or state.pending_user_notice ~= nil or #state.pending_images > 0
	local groups = partition_turn_groups(state.turns, state.running, has_pending)
	local last_grp = groups[#groups]
	if last_grp ~= nil and last_grp.kind == "bg_group" and last_grp.key ~= nil then
		return "main." .. last_grp.key
	end
	local prefix = "t-" .. last_turn.id
	if last_turn.role == "user" then
		return "main." .. prefix
	end
	local parts = last_turn.parts
	if parts == nil or #parts == 0 then
		return nil
	end
	local last_md_idx = 0
	local last_work_start = 0
	local in_work = false
	for i, part in parts do
		if part.kind == "md" and ((part.text and #part.text > 0) or (part.images and #part.images > 0)) then
			last_md_idx = i
			in_work = false
		elseif part.kind == "tool" or (part.kind == "thinking" and part.text and #part.text > 0) then
			if not in_work then
				last_work_start = i
				in_work = true
			end
		end
	end
	if in_work and last_work_start > 0 then
		return "main." .. prefix .. "-wf-" .. tostring(last_work_start)
	end
	if last_md_idx > 0 then
		return "main." .. prefix .. "-r-" .. tostring(last_md_idx)
	end
	return nil
end

local function reveal_tail(state: State)
	local target = compute_tail_id(state)
	if target ~= nil and target ~= "" then
		state.cx:frame({ { "reveal", target, "end" } })
	end
end

local function focus_if_idle(state: State)
	if state.active_picker == nil then
		focus_composer(state.cx)
	end
end
local function send_bridge(state: State, payload: { [string]: any }): boolean
	local child = state.child
	if child == nil or state.conn ~= "connected" then
		state.error_msg = "Not connected. Your draft is still here."
		return false
	end
	payload.binding = state.binding
	payload.generation = state.generation
	payload.running = state.running
	local ok = pcall(function()
		child:write(tern.json.encode(payload) .. "\n")
	end)
	if not ok then
		state.error_msg = "Bridge write failed. Wait for reconnection before sending."
	end
	return ok
end

local function format_bg_waiting_label(workers: { BgWorker }): string
	local n = #workers
	if n == 0 then
		return ""
	end
	local all_sub = true
	local all_proc = true
	for _, w in workers do
		if w.kind ~= "subagent" then
			all_sub = false
		end
		if w.kind ~= "process" then
			all_proc = false
		end
	end
	local singular = if all_sub then "subagent" elseif all_proc then "background process" else "background task"
	local plural = if all_sub then "subagents" elseif all_proc then "background processes" else "background tasks"
	if n == 1 then
		local lbl = workers[1].label or ""
		if lbl ~= "" then
			return "Waiting for 1 " .. singular .. " · " .. lbl
		end
		return "Waiting for 1 " .. singular
	end
	return "Waiting for " .. tostring(n) .. " " .. plural
end

local function sync_status(state: State)
	local cx = state.cx
	if #state.approvals > 0 then
		cx:status("blocked", { kind = "permission", msg = "Approval needed" })
	elseif state.running then
		local msg = "Thinking"
		local last_tool = state.live_tools[#state.live_tools]
		if last_tool and last_tool.status == "running" then
			msg = last_tool.name
		end
		cx:status("working", { msg = msg })
	elseif state.conn == "reconnecting" then
		cx:status("error", { msg = "Reconnecting to Hermes" })
	elseif state.conn == "connected" and #state.bg_workers > 0 then
		cx:status("working", { msg = format_bg_waiting_label(state.bg_workers) })
	else
		cx:status("idle")
	end
end

local function update_local_slash_completions(state: State)
	local text = state.draft
	if state.comp_dismissed_for ~= nil and state.comp_dismissed_for == text then
		state.comp_open = false
		return
	end
	state.comp_dismissed_for = nil
	if string.sub(text, 1, 1) ~= "/" or string.find(text, "\n", 1, true) ~= nil then
		state.comp_open = false
		state.comp_query = ""
		state.completions = {}
		state.comp_idx = 1
		return
	end
	-- If there is a space, ask the gateway for argument completions
	if string.find(text, " ", 1, true) ~= nil then
		if text ~= state.comp_query then
			state.comp_query = text
			send_bridge(state, { op = "complete", text = text })
		end
		return
	end
	-- Instant local filtering against pre-fetched slash catalog
	local q = string.lower(string.sub(text, 2))
	if #state.slash_catalog > 0 then
		local prefix_hits: { CompletionItem } = {}
		local sub_hits: { CompletionItem } = {}
		for _, item in state.slash_catalog do
			local cmd_raw = item.text or (if item.display then string.gsub(item.display, "^/", "") else "")
			local cmd_l = string.lower(cmd_raw)
			local meta_l = string.lower(item.meta or "")
			if q == "" or string.sub(cmd_l, 1, #q) == q then
				table.insert(prefix_hits, item)
			elseif string.find(cmd_l, q, 1, true) ~= nil or string.find(meta_l, q, 1, true) ~= nil then
				table.insert(sub_hits, item)
			end
		end
		local merged: { CompletionItem } = {}
		for _, it in prefix_hits do
			table.insert(merged, it)
			if #merged >= 16 then
				break
			end
		end
		if #merged < 16 then
			for _, it in sub_hits do
				table.insert(merged, it)
				if #merged >= 16 then
					break
				end
			end
		end
		state.completions = merged
		state.comp_open = #merged > 0
		state.comp_idx = math.clamp(state.comp_idx, 1, math.max(1, #merged))
		state.comp_query = text
		return
	end
	if text ~= state.comp_query then
		state.comp_query = text
		send_bridge(state, { op = "complete", text = text })
	end
end

local function request_completions(state: State)
	update_local_slash_completions(state)
end

local function apply_completion(state: State, item: CompletionItem)
	local cmd = item.display or (if item.text then "/" .. item.text else "")
	if cmd == "" then
		return
	end
	-- If completing an argument (draft already has a space), replace the last token
	local sp = string.find(state.draft, " ", 1, true)
	push_undo(state)
	if sp ~= nil and string.sub(cmd, 1, 1) ~= "/" then
		local head = string.sub(state.draft, 1, sp)
		state.draft = head .. cmd .. " "
	else
		state.draft = cmd .. " "
	end
	state.cursor = utf16_len(state.draft)
	state.anchor = nil
	state.comp_open = false
	state.completions = {}
	state.comp_query = ""
	state.comp_idx = 1
end

local function submit_prompt(state: State, raw_text: string)
	local text = trim(raw_text)
	local queue_body, queue_shortcut = parse_queue_shortcut(raw_text)
	local queue_intent = false
	if queue_shortcut then
		if queue_body == nil or queue_body == "" then
			-- Keep the empty shortcut in the composer so it stays editable.
			state.cx:render()
			return
		end
		text = queue_body
		queue_intent = true
	end
	-- If the draft itself is just pasted local image path(s), convert them to attachments.
	local inline_imgs = parse_pasted_image_paths(text)
	if inline_imgs ~= nil then
		if stage_image_paths(state, inline_imgs) then
			text = ""
		end
	end

	if text == "" and #state.attachments == 0 then
		return
	end
	state.error_msg = nil
	state.notice_msg = nil
	state.comp_open = false
	state.active_picker = nil
	state.picker_query = ""
	state.completions = {}
	state.comp_query = ""
	state.comp_idx = 1

	-- Record in input history
	if text ~= "" and state.history[#state.history] ~= text then
		table.insert(state.history, text)
		if #state.history > 80 then
			table.remove(state.history, 1)
		end
	end
	state.history_idx = nil
	state.history_saved = ""

	local img_paths: { string } = {}
	for _, att in state.attachments do
		table.insert(img_paths, att.path)
	end
	state.next_queue_id += 1
	local id = tostring(state.next_queue_id)
	local payload: { [string]: any } = { op = "send", request_id = id, text = text }
	if #img_paths > 0 then payload.images = img_paths end
	local token = string.lower(string.match(text, "^%S+") or "")
	local compression = not queue_intent and (token == "/compress" or token == "/compact")
	-- Arm on submit, before the owner can send a start or admission receipt.
	if state.compression_request and string.sub(text, 1, 1) ~= "/" then queue_intent = true end
	if queue_intent then payload.queue = true end
	if not send_bridge(state, payload) then
		state.draft = raw_text
		state.cursor = utf16_len(raw_text)
		state.cx:render()
		return
	end
	if compression and not state.compression_request then state.compression_request = id end
	local item: QueuedMsg = { id = id, text = text, status = "sending", attachments = state.attachments, queue = if queue_intent then true else nil }
	table.insert(state.queued_msgs, item)
	state.attachments = {}
	state.draft = ""
	state.cursor = 0
	state.anchor = nil
	state.undo_stack = {}

	sync_status(state)
	state.cx:render()
	reveal_tail(state)
end

local function clear_live(state: State)
	state.live_text = ""
	state.live_thinking = ""
	state.live_tools = {}
	state.pending_user = nil
	state.pending_user_notice = nil
	state.pending_images = {}
	state.approvals = {}
end

-- Receipts belong to one generation, not the persistent slash-command log.
-- Until resume replaces the provisional turns, show corrections before the answer.
local function settle_steers(state: State, provisional: boolean)
	local i = 1
	while i <= #state.queued_msgs do
		local q = state.queued_msgs[i]
		if q.status == "steered" then
			if provisional then
				local id = "pending-steer-" .. tostring(state.working_run_id) .. "-" .. q.id
				table.insert(state.turns, { id = id, role = "user", text = q.text })
				state.last_turn_id = id
			end
			table.remove(state.queued_msgs, i)
		else
			i += 1
		end
	end
end

local REFRESHING_HISTORY = "Message completed. Refreshing history."

local function handle_bridge_message(state: State, msg: { [string]: any })
	local mtype = msg.type
	if mtype == "conn" then
		state.conn = tostring(msg.state or "connecting")
		state.conn_reason = if type(msg.reason) == "string" then msg.reason else nil
		if state.conn == "connected" then
			state.error_msg = nil
			state.respawn_delay_ms = 2000
		elseif state.conn == "reconnecting" or state.conn == "disconnected" then
			state.running = false
			state.turn_started_at = nil
			state.bg_workers = {}
			state.bg_expanded = false
			state.approvals = {}
			Outbox.disconnect(state.queued_msgs)
		end
		sync_status(state)
		state.cx:render()
		return
	end

	if mtype == "history" then
		local earlier: { Turn } = msg.turns
		for _, turn in state.turns do table.insert(earlier, turn) end
		state.turns = earlier
		state.hidden = msg.hidden
		state.cx:render()
		return
	end

	if mtype == "snapshot" then
		if msg.profile ~= nil and msg.profile ~= state.profile then return end
		local changed = state.session_id ~= "" and msg.session_id ~= state.session_id
		if changed then
			state.queued_msgs = {}
			state.slash_outputs = {}
			state.bg_fold_open = {}
			state.history = {}
			state.history_idx = nil
			state.undo_stack = {}
			state.notice_msg = "Session changed. Review your draft before sending."
		end
		if changed or state.generation ~= msg.generation or not msg.running then
			clear_live(state)
			settle_steers(state, false)
		end
		if state.notice_msg == REFRESHING_HISTORY then
			state.notice_msg = nil
		end
		if state.binding ~= tostring(msg.binding or "") then state.compression_request = nil end
		state.binding = tostring(msg.binding or "")
		state.generation = msg.generation
		state.conn_reason = nil
		state.respawn_delay_ms = 2000
		if type(msg.approvals) == "table" then state.approvals = msg.approvals end
		local prev_last_id = state.last_turn_id
		local was_running = state.running
		state.conn = "connected"
		state.profile = tostring(msg.profile or state.profile)
		state.label = tostring(msg.label or "Hermes")
		if type(msg.profiles) == "table" then
			state.profiles = msg.profiles :: { ProfileEntry }
		end
		state.session_id = tostring(msg.session_id or "")
		state.model = tostring(msg.model or "")
		if type(msg.provider) == "string" then
			state.provider = msg.provider
		end
		if type(msg.reasoning) == "string" and #msg.reasoning > 0 then
			state.reasoning = normalize_effort(msg.reasoning)
		end
		if type(msg.context_used) == "number" then
			state.context_used = msg.context_used
		end
		if type(msg.context_max) == "number" then
			state.context_max = msg.context_max
		end
		state.running = msg.running == true
		if not state.running then
			if was_running then state.compression_request = nil end
			state.turn_started_at = nil
		elseif not was_running then
			state.turn_started_at = os.time()
			state.working_run_id += 1
			state.working_age_ms = 0
		elseif state.turn_started_at == nil then
			state.turn_started_at = os.time()
		end
		state.total = if type(msg.total) == "number" then msg.total else 0
		state.hidden = if type(msg.hidden) == "number" then msg.hidden else 0
		if type(msg.turns) == "table" then
			state.turns = msg.turns :: { Turn }
		else
			state.turns = {}
		end
		if type(msg.bg_workers) == "table" then
			state.bg_workers = msg.bg_workers :: { BgWorker }
			if #state.bg_workers == 0 then
				state.bg_expanded = false
			end
		end
		local last_turn = state.turns[#state.turns]
		local new_last_id = if last_turn ~= nil then last_turn.id else ""
		state.last_turn_id = new_last_id
		if type(msg.pending_queue) == "table" then
			state.queued_msgs = Outbox.reconcile(state.queued_msgs, msg.pending_queue, msg.held == true)
		end
		if last_turn ~= nil and last_turn.role == "user" and state.pending_user ~= nil then
			if trim(last_turn.text or "") == trim(state.pending_user) then
				state.pending_user = nil
				state.pending_images = {}
			end
		end
		sync_status(state)
		state.cx:render()
		-- Inline Tern scrollback follows the bottom natively. A forced reveal on
		-- every phone update also drags a reader out of earlier history.
		if new_last_id ~= "" and (changed or prev_last_id == "") then
			reveal_tail(state)
		end
		if prev_last_id == "" then
			focus_if_idle(state)
		end
		return
	end

	if mtype == "submitted" or mtype == "submit_error" then
		if state.compression_request == tostring(msg.request_id) and (mtype == "submit_error" or msg.status == "terminal") then state.compression_request = nil end
		local q = Outbox.take(state.queued_msgs, tostring(msg.request_id))
		if not q then return end
		if mtype == "submit_error" then
			q.status = if msg.uncertain then "unknown" else "failed"
			state.error_msg = tostring(msg.message or "Send failed.")
		elseif msg.status == "voice stopped" then
			state.notice_msg = "Voice stopped."
		elseif msg.status == "terminal" then
			state.notice_msg = REFRESHING_HISTORY
		elseif msg.status == "steered" and (not state.running or msg.generation ~= state.generation) then
			-- The completion or next generation arrived ahead of the RPC receipt.
			state.cx:render()
			return
		else
			q.status = tostring(msg.status)
			q.admission = msg.admission_id
			q.generation = msg.generation
		end
		if msg.status ~= "voice stopped" and msg.status ~= "terminal" then
			table.insert(state.queued_msgs, q)
		end
		state.cx:render()
		return
	end

	if mtype == "pending_queue" then
		state.queued_msgs = Outbox.reconcile(state.queued_msgs, msg.items or {}, msg.held == true)
		state.cx:render()
		return
	end

	if mtype == "bg_workers" then
		if type(msg.workers) == "table" then
			state.bg_workers = msg.workers :: { BgWorker }
		else
			state.bg_workers = {}
		end
		if #state.bg_workers == 0 then
			state.bg_expanded = false
		end
		sync_status(state)
		state.cx:render()
		return
	end

	if mtype == "turn_start" then
		settle_steers(state, false)
		clear_live(state)
		state.generation = msg.generation
		local started = string.lower(string.match(tostring(msg.user_text or ""), "^%S+") or "")
		if started == "/compress" or started == "/compact" then
			state.compression_request = state.compression_request or "remote"
		elseif started ~= "" then
			state.compression_request = nil
		end
		local sent = Outbox.start(state.queued_msgs, msg.admission_id)
		if sent then
			state.pending_user = sent.text
			if sent.attachments then
				for _, att in sent.attachments do
					table.insert(state.pending_images, { path = att.path, name = att.name, mime = att.mime })
				end
			end
		end
		local was_running = state.running
		state.running = true
		if not was_running or state.turn_started_at == nil then
			state.turn_started_at = os.time()
			state.working_run_id += 1
			state.working_age_ms = 0
		end
		state.notice_msg = nil
		if type(msg.user_notice) == "table" then
			state.pending_user = nil
			state.pending_user_notice = msg.user_notice :: SystemNotice
		else
			state.pending_user_notice = nil
			local utext = if type(msg.user_text) == "string" and #msg.user_text > 0 then msg.user_text else nil
			if utext ~= nil then
				local last_turn = state.turns[#state.turns]
				if last_turn == nil or last_turn.role ~= "user" or trim(last_turn.text or "") ~= trim(utext) then
					state.pending_user = utext
				end
			end
		end
		sync_status(state)
		state.cx:render()
		return
	end

	if mtype == "delta" then
		local chunk = if type(msg.text) == "string" then msg.text else ""
		if chunk ~= "" then
			if not state.running then
				state.running = true
				state.turn_started_at = os.time()
				state.working_run_id += 1
				state.working_age_ms = 0
				sync_status(state)
			end
			state.live_text ..= chunk
			state.cx:render()
		end
		return
	end

	if mtype == "delta_break" then
		if state.live_text ~= "" and string.sub(state.live_text, -2) ~= "\n\n" then
			state.live_text ..= "\n\n"
			state.cx:render()
		end
		return
	end

	if mtype == "thinking_delta" then
		local chunk = if type(msg.text) == "string" then msg.text else ""
		if chunk ~= "" then
			if not state.running then
				state.running = true
				state.turn_started_at = os.time()
				state.working_run_id += 1
				state.working_age_ms = 0
				sync_status(state)
			end
			state.live_thinking ..= chunk
			state.cx:render()
		end
		return
	end

	if mtype == "interim" then
		local text = if type(msg.text) == "string" then msg.text else ""
		if text ~= "" and state.live_text == "" then
			state.live_text = text
			state.cx:render()
		end
		return
	end

	if mtype == "tool_event" then
		if not state.running then
			state.running = true
			state.turn_started_at = os.time()
			state.working_run_id += 1
			state.working_age_ms = 0
		end
		local id = tostring(msg.id or "")
		local name = tostring(msg.name or "tool")
		local target = tostring(msg.target or "")
		local status = tostring(msg.status or "running")
		local updated = false
		if id ~= "" then
			for _, t in state.live_tools do
				if t.id == id then
					t.status = status
					if target ~= "" then
						t.target = target
					end
					if status ~= "running" and t.took == nil then
						t.took = math.max(100, os.time() * 1000 - t.started_at)
					end
					updated = true
					break
				end
			end
		end
		local now_ms = os.time() * 1000
		if not updated and status ~= "running" then
			-- Match the latest running tool with the same name
			for i = #state.live_tools, 1, -1 do
				local t = state.live_tools[i]
				if t.name == name and t.status == "running" then
					t.status = status
					t.took = math.max(100, now_ms - t.started_at)
					updated = true
					break
				end
			end
		end
		if not updated then
			table.insert(state.live_tools, {
				id = if id ~= "" then id else ("live-" .. tostring(#state.live_tools + 1)),
				name = name,
				target = target,
				status = status,
				started_at = now_ms,
				took = if status == "running" then nil else 100,
			})
		end
		sync_status(state)
		state.cx:render()
		return
	end

	if mtype == "turn_complete" then
		state.compression_request = nil
		local started_at = state.turn_started_at
		local took_ms: number? = if started_at ~= nil then math.max(0, (os.time() - started_at) * 1000) else nil
		state.running = false
		state.turn_started_at = nil
		local is_silent = msg.silent == true
		local final_text = if type(msg.text) == "string" then msg.text else ""
		local final_imgs: { ImageRef }? = if type(msg.images) == "table" then msg.images :: { ImageRef } else nil
		local final_links: { LinkRef }? = if type(msg.links) == "table" then msg.links :: { LinkRef } else nil
		local warn = if type(msg.warning) == "string" and #msg.warning > 0 then msg.warning else nil
		if state.pending_user_notice ~= nil then
			local pu_id = "pending-u-" .. tostring(state.working_run_id)
			table.insert(state.turns, {
				id = pu_id,
				role = "user",
				ts = os.time(),
				notice = state.pending_user_notice,
			})
			state.last_turn_id = pu_id
			state.pending_user_notice = nil
			state.pending_user = nil
			state.pending_images = {}
		elseif state.pending_user ~= nil or #state.pending_images > 0 then
			local pu_id = "pending-u-" .. tostring(state.working_run_id)
			table.insert(state.turns, {
				id = pu_id,
				role = "user",
				ts = os.time(),
				text = state.pending_user or "",
				images = if #state.pending_images > 0 then state.pending_images else nil,
			})
			state.last_turn_id = pu_id
			state.pending_user = nil
			state.pending_images = {}
		end
		settle_steers(state, true)
		local parts: { TurnPart } = {}
		for _, t in state.live_tools do
			table.insert(parts, {
				kind = "tool",
				id = t.id,
				name = t.name,
				target = t.target,
				status = if t.status == "running" then "done" else t.status,
				at = t.started_at,
				took = t.took,
			})
		end
		if state.live_thinking ~= "" then
			table.insert(parts, {
				kind = "thinking",
				text = state.live_thinking,
			})
		end
		local body: string = if is_silent then "" elseif final_text ~= "" then final_text else state.live_text
		if body ~= "" or (final_imgs ~= nil and #final_imgs > 0) then
			local md_part: TurnPart = {
				kind = "md",
				text = if #body > 0 then body else nil,
				images = final_imgs,
				links = final_links,
			}
			table.insert(parts, md_part)
		end
		local has_visible_parts = (not is_silent and #parts > 0) or (is_silent and #state.live_tools > 0)
		if has_visible_parts then
			local pa_id = "pending-a-" .. tostring(state.working_run_id)
			table.insert(state.turns, {
				id = pa_id,
				role = "assistant",
				ts = os.time(),
				took_ms = if took_ms ~= nil and took_ms >= 1000 then took_ms else nil,
				parts = parts,
			})
			state.last_turn_id = pa_id
		end
		state.live_text = ""
		state.live_thinking = ""
		state.live_tools = {}
		state.approvals = {}
		state.notice_msg = warn
		if #state.bg_workers > 0 then
			sync_status(state)
		else
			state.cx:status("done")
		end
		state.cx:render()
		return
	end

	if mtype == "slash_catalog" then
		local items = if type(msg.items) == "table" then msg.items :: { CompletionItem } else {}
		state.slash_catalog = items
		if string.sub(state.draft, 1, 1) == "/" then
			update_local_slash_completions(state)
			state.cx:render()
		end
		return
	end

	if mtype == "model_options" then
		if type(msg.model) == "string" and #msg.model > 0 then
			state.model = msg.model
		end
		if type(msg.provider) == "string" and #msg.provider > 0 then
			state.provider = msg.provider
		end
		if type(msg.providers) == "table" then
			state.model_providers = msg.providers :: { ProviderEntry }
			if state.model_scope == "" then
				state.model_scope = "all"
			end
		end
		state.cx:render()
		return
	end

	if mtype == "completions" then
		local q = tostring(msg.text or "")
		if q == state.draft and string.sub(q, 1, 1) == "/" then
			local items = if type(msg.items) == "table" then msg.items :: { CompletionItem } else {}
			state.completions = items
			state.comp_open = #items > 0
			state.comp_idx = 1
			state.cx:render()
		end
		return
	end

	if mtype == "approval_request" then
		local pid = tostring(msg.prompt_id or "")
		if pid ~= "" then
			table.insert(state.approvals, {
				prompt_id = pid,
				execution_generation = if type(msg.execution_generation) == "number" then msg.execution_generation else nil,
				command = tostring(msg.command or "Action requires approval"),
				reason = if type(msg.reason) == "string" and #msg.reason > 0 then msg.reason else nil,
			})
			sync_status(state)
			state.cx:render()
		end
		return
	end

	if mtype == "approval_settled" then
		local pid = tostring(msg.prompt_id or "")
		local kept: { ApprovalItem } = {}
		for _, a in state.approvals do
			if a.prompt_id ~= pid then
				table.insert(kept, a)
			end
		end
		state.approvals = kept
		sync_status(state)
		state.cx:render()
		focus_if_idle(state)
		return
	end

	if mtype == "meta" then
		local changed = false
		if type(msg.model) == "string" and #msg.model > 0 then
			state.model = msg.model
			changed = true
		end
		if type(msg.provider) == "string" and #msg.provider > 0 then
			state.provider = msg.provider
			changed = true
		end
		if type(msg.reasoning) == "string" and #msg.reasoning > 0 then
			state.reasoning = normalize_effort(msg.reasoning)
			changed = true
		end
		if type(msg.context_used) == "number" then
			state.context_used = msg.context_used
			changed = true
		end
		if type(msg.context_max) == "number" and msg.context_max > 0 then
			state.context_max = msg.context_max
			changed = true
		end
		if changed then
			state.cx:render()
		end
		return
	end

	if mtype == "attach_image" then
		local p = if type(msg.path) == "string" then msg.path else ""
		if p ~= "" then
			if stage_image_paths(state, { p }) then
				state.notice_msg = nil
				state.error_msg = nil
				state.cx:render()
			else
				state.notice_msg = "Could not load clipboard image."
				state.cx:render()
			end
		end
		return
	end

	if mtype == "slash_result" then
		if state.compression_request == tostring(msg.request_id) then state.compression_request = nil end
		local cmd = tostring(msg.command or "")
		local out_text = tostring(msg.output or "")
		local ok_flag = msg.ok ~= false
		Outbox.take(state.queued_msgs, tostring(msg.request_id))
		state.next_slash_id += 1
		local after_id = if #state.turns > 0 then state.turns[#state.turns].id else ""
		table.insert(state.slash_outputs, {
			id = tostring(state.next_slash_id),
			command = if cmd ~= "" then cmd else "/command",
			output = out_text,
			ok = ok_flag,
			ts = os.time(),
			after_turn_id = after_id,
		})
		if #state.slash_outputs > 20 then
			table.remove(state.slash_outputs, 1)
		end
		sync_status(state)
		state.cx:render()
		reveal_tail(state)
		return
	end

	if mtype == "notice" then
		state.notice_msg = tostring(msg.text or "")
		state.cx:render()
		return
	end

	if mtype == "error" then
		state.error_msg = tostring(msg.message or "Unknown error")
		state.cx:render()
		return
	end
end

local function spawn_bridge(state: State)
	local script = tern.plugin.dir .. "/hermes-bridge"
	state.bridge_id += 1
	local bridge_id = state.bridge_id
	local child = tern.process.spawn({ script, state.profile, tostring(state.pane) }, {
		stdout = function(line: string)
			if state.unloaded or state.bridge_id ~= bridge_id then return end
			local ok, decoded = pcall(tern.json.decode, line)
			if not ok or type(decoded) ~= "table" then
				return
			end
			handle_bridge_message(state, decoded)
		end,
		stderr = function(_line: string) end,
		exit = function(res: SpawnExit)
			if state.unloaded or state.bridge_id ~= bridge_id then return end
			Outbox.disconnect(state.queued_msgs)
			state.approvals = {}
			if state.child ~= nil and active_children[state.pane] == state.child then
				active_children[state.pane] = nil
				state.child = nil
			end
			state.running = false
			state.turn_started_at = nil
			state.conn = "reconnecting"
			state.conn_reason = "bridge exited (" .. tostring(res.status) .. "); restarting..."
			sync_status(state)
			state.cx:render()
			if not state.unloaded then
				local delay = state.respawn_delay_ms
				state.respawn_delay_ms = math.min(delay * 2, 15000)
				tern.timer(delay, function()
					if not state.unloaded and state.child == nil then
						spawn_bridge(state)
					end
				end)
			end
		end,
	})
	state.child = child
	active_children[state.pane] = child
end

--------------------------------------------------------------------------------
-- View builders
--------------------------------------------------------------------------------

type CronStyle = {
	kind: string,
	icon: string,
	badge: string,
	tone: string,
}

local function classify_cron(name: string): CronStyle
	local low = string.lower(name)
	if string.find(low, "inbox", 1, true) ~= nil then
		return { kind = "inbox", icon = "inbox", badge = "Inbox zero", tone = "info" }
	end
	if string.find(low, "mail", 1, true) ~= nil or string.find(low, "email", 1, true) ~= nil then
		return { kind = "mail", icon = "bell", badge = "Mail watch", tone = "info" }
	end
	if string.find(low, "morning", 1, true) ~= nil then
		return { kind = "brief", icon = "sun", badge = "Morning brief", tone = "warning" }
	end
	if string.find(low, "evening", 1, true) ~= nil and string.find(low, "cash", 1, true) == nil then
		return { kind = "brief", icon = "moon", badge = "Evening brief", tone = "warning" }
	end
	if string.find(low, "brief", 1, true) ~= nil or string.find(low, "summary", 1, true) ~= nil then
		return { kind = "brief", icon = "newspaper", badge = "Brief", tone = "warning" }
	end
	if string.find(low, "cash", 1, true) ~= nil
		or string.find(low, "money", 1, true) ~= nil
		or string.find(low, "finance", 1, true) ~= nil
		or string.find(low, "stripe", 1, true) ~= nil
		or string.find(low, "tax", 1, true) ~= nil
		or string.find(low, "rollup", 1, true) ~= nil
	then
		return { kind = "finance", icon = "chart", badge = "Finance", tone = "success" }
	end
	if string.find(low, "watchdog", 1, true) ~= nil
		or string.find(low, "alert", 1, true) ~= nil
		or string.find(low, "watch", 1, true) ~= nil
		or string.find(low, "syncthing", 1, true) ~= nil
		or string.find(low, "health", 1, true) ~= nil
		or string.find(low, "reminder", 1, true) ~= nil
		or string.find(low, "approver", 1, true) ~= nil
	then
		return { kind = "alert", icon = "shield-alert", badge = "Watch", tone = "error" }
	end
	return { kind = "generic", icon = "clock", badge = "Cron", tone = "accent" }
end

local function build_system_notice_card(key: string, notice: SystemNotice, time_str: string?): Node
	local meta_parts: { string } = {}
	if notice.meta ~= nil and notice.meta ~= "" then
		table.insert(meta_parts, notice.meta)
	end
	if time_str ~= nil and time_str ~= "" then
		table.insert(meta_parts, time_str)
	end

	local body_nodes: { Node } = {}
	if notice.subtitle ~= nil and notice.subtitle ~= "" then
		table.insert(body_nodes, ui.text(ui.span(notice.subtitle, "muted")))
	end
	local items = notice.items
	if items ~= nil and #items > 0 then
		for idx, it in items do
			local sub_parts: { string } = {}
			if #items > 1 and it.label ~= nil and it.label ~= "" then
				table.insert(sub_parts, it.label)
			end
			if it.id ~= nil and it.id ~= "" then
				table.insert(sub_parts, it.id)
			end
			if it.status ~= nil and it.status ~= "" then
				table.insert(sub_parts, it.status)
			end
			if #items > 1 and it.detail ~= nil and it.detail ~= "" then
				table.insert(sub_parts, it.detail)
			end
			if #sub_parts > 0 then
				local tone_cls = if it.failed then "err" else "muted"
				table.insert(body_nodes, ui.text(ui.span(table.concat(sub_parts, " · "), tone_cls)))
			end
			if it.command ~= nil and it.command ~= "" then
				table.insert(body_nodes, ui.code(it.command, "sh"))
			end
			if it.output ~= nil and it.output ~= "" then
				table.insert(body_nodes, ui.code(it.output, "text"))
			elseif #items == 1 then
				table.insert(body_nodes, ui.text(ui.span("No command output.", "muted")))
			end
		end
	elseif notice.body ~= nil and notice.body ~= "" then
		table.insert(body_nodes, ui.md(notice.body))
	else
		table.insert(body_nodes, ui.text(ui.span(notice.title, "muted")))
	end

	local card_props: { [string]: any } = {
		key = key,
		role = if notice.tone == "error" then "hermes-chat.notice.error" else "hermes-chat.notice",
		icon = notice.icon or "info",
		head = notice.title,
		collapsible = true,
		collapsed = true,
	}
	if notice.tone == "error" then
		card_props.tone = "error"
	end
	if #meta_parts > 0 then
		card_props.meta = table.concat(meta_parts, " · ")
	end
	return ui.node("card", card_props, body_nodes)
end

local function append_turn_nodes(out: { Node }, state: State, turn: Turn)
	local time_str = format_time(turn.ts)
	local dur_str = format_duration(turn.took_ms)
	local prefix = "t-" .. turn.id
	if turn.role == "user" then
		if turn.notice ~= nil then
			table.insert(out, build_system_notice_card(prefix, turn.notice, time_str))
			return
		end
		local text = turn.text or ""
		local cron_name, cron_body = parse_cron_delivery(text)
		if cron_name ~= nil then
			local style = classify_cron(cron_name)
			local badge_key = "cron-badge"
			local cron_children: { Node } = {
				ui.node("badge", {
					key = badge_key,
					text = style.badge,
					tone = style.tone,
				}),
			}
			append_image_nodes(cron_children, state, turn.images, prefix)
			if cron_body ~= "" then
				table.insert(cron_children, ui.md(cron_body))
			end
			local card_props: { [string]: any } = {
				key = prefix,
				role = "hermes-chat.cron." .. style.kind,
				tone = style.tone,
				icon = style.icon,
				head = cron_name,
				["end"] = "main." .. prefix .. "." .. badge_key,
			}
			if time_str ~= nil then
				card_props.meta = time_str
			end
			table.insert(out, ui.node("card", card_props, cron_children))
			return
		end
		local user_body: { Node } = {}
		local is_relay = is_omp_relay(text)
		if is_relay then
			local fallback_notice: SystemNotice = {
				kind = "relay",
				tone = "muted",
				icon = "agent",
				title = "Agent update",
				body = text,
			}
			table.insert(out, build_system_notice_card(prefix, fallback_notice, time_str))
			return
		end
		append_image_nodes(user_body, state, turn.images, prefix)
		if text ~= "" then
			table.insert(user_body, ui.md(text))
		end
		if #user_body == 0 then
			return
		end
		table.insert(out, ui.node("card", {
			key = prefix,
			role = "omp.user",
			chatPart = "prompt",
		}, user_body))
		return
	end

	-- Collapse each contiguous run of tool calls and thoughts in settled turns into a
	-- single collapsible section so zero trailing tool/thought rows leak above the reply.
	local parts = turn.parts
	if not parts then
		return
	end

	local last_md_idx = 0
	local work_run_count = 0
	local counting_work = false
	for i, part in parts do
		if part.kind == "md" and ((part.text and #part.text > 0) or (part.images and #part.images > 0)) then
			last_md_idx = i
			counting_work = false
		elseif part.kind == "tool" or (part.kind == "thinking" and part.text and #part.text > 0) then
			if not counting_work then
				work_run_count += 1
				counting_work = true
			end
		end
	end

	local work_nodes: { Node } = {}
	local work_tools = 0
	local work_thoughts = 0
	local work_single_thought: string? = nil
	local work_took_sum = 0
	local work_first_at: number? = nil
	local work_last_end: number? = nil
	local work_start_idx = 0

	local function flush_work_run(next_at: number?)
		if #work_nodes == 0 then
			return
		end
		local run_ms: number? = nil
		if work_first_at ~= nil then
			local end_ms = work_last_end or work_first_at
			if next_at ~= nil and next_at > end_ms then
				end_ms = next_at
			end
			local span = end_ms - work_first_at
			if span >= 1000 and span < 3600000 then
				run_ms = span
			end
		end
		if run_ms == nil and work_took_sum >= 1000 then
			run_ms = work_took_sum
		end
		if run_ms == nil and work_run_count == 1 and turn.took_ms ~= nil then
			run_ms = turn.took_ms
		end
		local run_dur = format_duration(run_ms)

		local head_label: string
		if work_tools == 0 and work_thoughts > 0 then
			head_label = if run_dur ~= nil then "Thought for " .. run_dur else "Thinking"
			if work_thoughts > 1 then
				head_label ..= " · " .. tostring(work_thoughts) .. " steps"
			end
		else
			local head_parts: { string } = {}
			if run_dur ~= nil then
				table.insert(head_parts, "Worked for " .. run_dur)
			else
				table.insert(head_parts, "Worked")
			end
			table.insert(head_parts, tostring(work_tools) .. (if work_tools == 1 then " tool" else " tools"))
			if work_thoughts > 0 then
				table.insert(
					head_parts,
					tostring(work_thoughts) .. (if work_thoughts == 1 then " thought" else " thoughts")
				)
			end
			head_label = table.concat(head_parts, " · ")
		end

		local body_children: { Node } = work_nodes
		if work_tools == 0 and work_thoughts == 1 and work_single_thought ~= nil then
			body_children = { ui.md(work_single_thought) }
		end

		table.insert(out, ui.node("section", {
			key = prefix .. "-wf-" .. tostring(work_start_idx),
			role = "hermes-chat.work-fold",
			head = { ui.span(head_label, "muted") },
			collapsible = true,
			collapsed = true,
		}, body_children))

		work_nodes = {}
		work_tools = 0
		work_thoughts = 0
		work_single_thought = nil
		work_took_sum = 0
		work_first_at = nil
		work_last_end = nil
		work_start_idx = 0
	end

	for i, part in parts do
		if part.kind == "thinking" and part.text and #part.text > 0 then
			if work_start_idx == 0 then
				work_start_idx = i
			end
			work_thoughts += 1
			if work_thoughts == 1 then
				work_single_thought = part.text
			else
				work_single_thought = nil
			end
			if part.at ~= nil then
				local start_ms = part.at - (part.took or 0)
				if work_first_at == nil or start_ms < work_first_at then
					work_first_at = start_ms
				end
				if work_last_end == nil or part.at > work_last_end then
					work_last_end = part.at
				end
			end
			if part.took ~= nil and part.took > 0 then
				work_took_sum += part.took
			end
			local th_dur = format_duration(part.took)
			local th_label = if th_dur ~= nil then "Thought for " .. th_dur else "Thinking"
			local sec_props: { [string]: any } = {
				key = "th-" .. tostring(i),
				role = "omp.thinking",
				head = { ui.span(th_label, "muted") },
				collapsible = true,
				collapsed = true,
			}
			if part.took ~= nil then
				sec_props.took = part.took
			end
			table.insert(work_nodes, ui.node("section", sec_props, {
				ui.md(part.text),
			}))
		elseif part.kind == "tool" then
			if work_start_idx == 0 then
				work_start_idx = i
			end
			work_tools += 1
			if part.at ~= nil then
				local start_ms = part.at - (part.took or 0)
				if work_first_at == nil or start_ms < work_first_at then
					work_first_at = start_ms
				end
				if work_last_end == nil or part.at > work_last_end then
					work_last_end = part.at
				end
			end
			if part.took ~= nil and part.took > 0 then
				work_took_sum += part.took
			end
			local tool_props: { [string]: any } = {
				key = "tl-" .. tostring(i),
				name = part.name or "tool",
				title = part.name or "tool",
				target = part.target or "",
				targetKind = if part.name == "terminal" then "command" else "path",
				status = part.status or "done",
				collapsible = true,
				collapsed = true,
			}
			if part.at ~= nil then
				tool_props.at = part.at
			end
			if part.took ~= nil then
				tool_props.took = part.took
			end
			table.insert(work_nodes, ui.node("tool", tool_props))
		elseif part.kind == "md" and ((part.text and #part.text > 0) or (part.images and #part.images > 0)) then
			flush_work_run(part.at)
			local reply_children: { Node } = {}
			append_image_nodes(reply_children, state, part.images, prefix .. "-p" .. tostring(i))
			if part.text and #part.text > 0 then
				table.insert(reply_children, ui.md(part.text))
			end
			if i == last_md_idx then
				local footer: string? = nil
				if dur_str ~= nil and time_str ~= nil then
					footer = dur_str .. " · " .. time_str
				elseif dur_str ~= nil then
					footer = dur_str
				elseif time_str ~= nil then
					footer = time_str
				end
				if footer ~= nil then
					table.insert(reply_children, ui.node("row", {
						key = "usage",
						role = "omp.turn.usage",
					}, {
						ui.node("icon", { name = "clock" }),
						ui.text(footer),
					}))
				end
			end
			local reply_props: { [string]: any } = {
				key = prefix .. "-r-" .. tostring(i),
				role = "omp.assistant",
				chatPart = "reply",
				gap = "none",
			}
			if part.at ~= nil then
				reply_props.at = part.at
			end
			table.insert(out, ui.node("col", reply_props, reply_children))
		end
	end

	flush_work_run(nil)
end

local function build_bg_fold_section(state: State, grp: TurnRenderItem): Node
	local group_key = grp.key or "bg-fold"
	local job_count = grp.job_count or 0
	local failed_count = grp.failed_count or 0
	local tool_count = grp.tool_count or 0
	local thought_count = grp.thought_count or 0
	local noun = grp.noun or "background jobs"

	local tail_parts: { string } = {}
	if tool_count > 0 then
		table.insert(tail_parts, tostring(tool_count) .. (if tool_count == 1 then " tool" else " tools"))
	elseif thought_count > 0 then
		table.insert(tail_parts, tostring(thought_count) .. (if thought_count == 1 then " thought" else " thoughts"))
	end
	local first_time = format_time(grp.first_ts)
	local last_time = format_time(grp.last_ts)
	if first_time ~= nil then
		if last_time ~= nil and last_time ~= first_time then
			table.insert(tail_parts, first_time .. "\u{2013}" .. last_time)
		else
			table.insert(tail_parts, first_time)
		end
	end

	local base_label = tostring(job_count) .. " " .. noun
	local head_spans: { Span } = {}
	if failed_count > 0 then
		table.insert(head_spans, ui.span(base_label .. " ", "muted"))
		table.insert(head_spans, ui.span("(" .. tostring(failed_count) .. " failed)", "err"))
		if #tail_parts > 0 then
			table.insert(head_spans, ui.span(" · " .. table.concat(tail_parts, " · "), "muted"))
		end
	else
		local full = if #tail_parts > 0 then (base_label .. " · " .. table.concat(tail_parts, " · ")) else base_label
		table.insert(head_spans, ui.span(full, "muted"))
	end

	local body_children: { Node } = {}
	if grp.turns ~= nil then
		for _, rt in grp.turns do
			append_turn_nodes(body_children, state, rt)
		end
	end

	local sec_props: { [string]: any } = {
		key = group_key,
		role = if failed_count > 0 then "hermes-chat.bg-fold.error" else "hermes-chat.bg-fold",
		head = head_spans,
		collapsible = true,
		collapsed = state.bg_fold_open[group_key] ~= true,
	}
	if failed_count > 0 then
		sec_props.tone = "error"
	end
	return ui.node("section", sec_props, body_children)
end

local function build_slash_output_card(entry: SlashOutput): Node
	local card_key = "slash-" .. entry.id
	local dismiss_key = "dismiss"
	local body_nodes: { Node } = {
		ui.button("Dismiss", {
			key = dismiss_key,
			variant = "quiet",
			size = "sm",
			actions = { click = "dismiss_slash=" .. entry.id },
		}),
		ui.md(entry.output),
	}
	local card_props: { [string]: any } = {
		key = card_key,
		role = if entry.ok then "hermes-chat.slash-output" else "hermes-chat.slash-output.error",
		icon = if entry.ok then "terminal" else "shield-alert",
		head = entry.command,
		["end"] = "main." .. card_key .. "." .. dismiss_key,
		collapsible = true,
		collapsed = false,
	}
	local time_str = format_time(entry.ts)
	if time_str ~= nil then
		card_props.meta = time_str
	end
	if not entry.ok then
		card_props.tone = "error"
	end
	return ui.node("card", card_props, body_nodes)
end

local function render_main(state: State): Node
	local children: { Node } = {}

	if state.hidden > 0 then
		table.insert(children, ui.node("row", { key = "load-more-row", role = "hermes-chat.load-more" }, {
			ui.button("Load earlier (" .. tostring(state.hidden) .. " hidden)", {
				key = "load-more",
				variant = "quiet",
				actions = { click = "load_more" },
			}),
		}))
	end

	if #state.turns == 0 and #state.slash_outputs == 0 and state.pending_user == nil and not state.running then
		local title = if state.conn == "connected" then state.label else "Connecting to Hermes"
		local desc = if state.conn == "connected"
			then "Synced with your Telegram DM thread."
			else (state.conn_reason or "Attaching to the Hermes gateway...")
		table.insert(children, ui.node("card", {
			key = "welcome",
			role = "omp.welcome",
			chatPart = "welcome",
			head = { ui.span(title, "strong") },
		}, {
			ui.text(ui.span(desc, "muted")),
		}))
	end

	local rendered_slash: { [string]: boolean } = {}
	local function append_anchored_slashes(after_id: string)
		if #state.slash_outputs == 0 then
			return
		end
		for _, so in state.slash_outputs do
			if so.after_turn_id == after_id and not rendered_slash[so.id] then
				rendered_slash[so.id] = true
				table.insert(children, build_slash_output_card(so))
			end
		end
	end

	local has_pending = state.pending_user ~= nil or state.pending_user_notice ~= nil or #state.pending_images > 0
	local groups = partition_turn_groups(state.turns, state.running, has_pending)
	for _, grp in groups do
		if grp.kind == "bg_group" then
			table.insert(children, build_bg_fold_section(state, grp))
			if grp.turns ~= nil then
				for _, rt in grp.turns do
					append_anchored_slashes(rt.id)
				end
			end
		elseif grp.turn ~= nil then
			append_turn_nodes(children, state, grp.turn)
			append_anchored_slashes(grp.turn.id)
		end
	end

	for _, so in state.slash_outputs do
		if not rendered_slash[so.id] then
			rendered_slash[so.id] = true
			table.insert(children, build_slash_output_card(so))
		end
	end

	if state.pending_user_notice ~= nil then
		table.insert(children, build_system_notice_card("live-user", state.pending_user_notice, format_time(os.time())))
	elseif state.pending_user ~= nil or #state.pending_images > 0 then
		local live_u_body: { Node } = {}
		append_image_nodes(live_u_body, state, state.pending_images, "live-u")
		if state.pending_user ~= nil and state.pending_user ~= "" then
			table.insert(live_u_body, ui.md(state.pending_user))
		end
		if #live_u_body > 0 then
			table.insert(children, ui.node("card", {
				key = "live-user",
				role = "omp.user",
				chatPart = "prompt",
			}, live_u_body))
		end
	end

	if state.running or state.live_text ~= "" or #state.live_tools > 0 or state.live_thinking ~= "" then
		local now_ms = os.time() * 1000
		for i, t in state.live_tools do
			local tool_props: { [string]: any } = {
				key = "live-tool-" .. tostring(i),
				name = t.name,
				title = t.name,
				target = t.target,
				targetKind = if t.name == "terminal" then "command" else "path",
				status = t.status,
				at = t.started_at,
				collapsible = true,
				collapsed = t.status ~= "running",
			}
			if t.status == "running" then
				tool_props.age = math.max(0, now_ms - t.started_at)
			elseif t.took ~= nil then
				tool_props.took = t.took
			end
			table.insert(children, ui.node("tool", tool_props))
		end
		if state.live_thinking ~= "" then
			table.insert(children, ui.node("col", {
				key = "live-thought-wrap",
				role = "omp.assistant",
				chatPart = "reply",
				gap = "none",
			}, {
				ui.node("section", {
					key = "live-thought",
					role = if state.running then "omp.thinking.live" else "omp.thinking",
					head = { ui.span("Thinking", "muted") },
					collapsible = true,
					collapsed = false,
					chatPart = "thought",
					live = state.running,
				}, {
					ui.md(state.live_thinking),
				}),
			}))
		end
		if state.live_text ~= "" then
			table.insert(children, ui.node("col", {
				key = "live-reply",
				role = "omp.assistant",
				chatPart = "reply",
				gap = "none",
			}, {
				ui.node("md", {
					text = state.live_text,
					stream = state.running,
				}),
			}))
		end
	end

	for i, q in state.queued_msgs do
		local failed = q.status == "failed" or q.status == "unknown"
		local labels: { [string]: string } = {
			sending = "Sending…", queued = "Queued for the next turn", started = "Starting…",
			held = "Paused until your next send",
			failed = "Not sent", unknown = "Delivery unknown. Check history first.",
		}
		local head: { Node } = {
			ui.text(ui.span(labels[q.status] or q.status, if failed then "err" else "muted")),
		}
		if failed then
			table.insert(head, ui.button("Restore draft", { key = "restore", variant = "quiet", actions = { click = "restore=" .. q.id } }))
			table.insert(head, ui.button("Dismiss", { key = "drop", variant = "quiet", actions = { click = "discard=" .. q.id } }))
		end
		local body: { Node } = {}
		if q.status ~= "steered" then
			table.insert(body, ui.node("row", { key = "meta", role = "hermes-chat.steer-head", gap = "sm" }, head))
		end
		if q.text ~= "" then table.insert(body, ui.md(q.text)) end
		if q.attachments then
			for _, att in q.attachments do table.insert(body, ui.text(att.name)) end
		end
		table.insert(children, ui.node("card", {
			key = "live-q-" .. tostring(i) .. "-" .. q.id, role = "omp.user", chatPart = "prompt",
		}, body))
	end

	for idx, a in state.approvals do
		local body: { Node } = {
			ui.code(a.command, "sh"),
		}
		if a.reason then
			table.insert(body, ui.text(ui.span(a.reason, "muted")))
		end
		table.insert(body, ui.row({
			ui.button("Allow once", {
				key = "allow-" .. tostring(idx),
				variant = "primary",
				actions = { click = "approve=" .. a.prompt_id .. ":once" },
			}),
			ui.button("Always allow", {
				key = "always-" .. tostring(idx),
				variant = "default",
				actions = { click = "approve=" .. a.prompt_id .. ":always" },
			}),
			ui.button("Deny", {
				key = "deny-" .. tostring(idx),
				variant = "danger",
				actions = { click = "approve=" .. a.prompt_id .. ":deny" },
			}),
		}))
		table.insert(children, ui.card(
			{ ui.span("Approval required", "warn strong") },
			body,
			{ key = "approval-" .. tostring(idx) .. "-" .. a.prompt_id }
		))
	end

	if state.notice_msg ~= nil and state.notice_msg ~= "" then
		table.insert(children, ui.node("row", { key = "notice", role = "omp.notice.info", chatPart = "notice" }, {
			ui.text(ui.span(state.notice_msg, "muted")),
		}))
	end

	if state.error_msg ~= nil and state.error_msg ~= "" then
		table.insert(children, ui.node("row", { key = "err-row", role = "omp.notice.error", chatPart = "notice" }, {
			ui.text(ui.span(state.error_msg, "err")),
			ui.button("Dismiss", {
				key = "dismiss-err",
				variant = "quiet",
				actions = { click = "dismiss_error" },
			}),
		}))
	end

	return ui.node("col", { gap = "none" }, children)
end

local function render_dock(state: State): Node
	local dock_children: { Node } = {}

	if state.conn == "connected" and #state.bg_workers > 0 then
		local now_s = os.time()
		local oldest_s: number? = nil
		for _, w in state.bg_workers do
			local st = w.started_at
			if st ~= nil and st > 0 and (oldest_s == nil or st < oldest_s) then
				oldest_s = st
			end
		end
		local wait_label = format_bg_waiting_label(state.bg_workers)
		local head_children: { Node } = {}
		if not state.running then
			table.insert(head_children, ui.node("spinner", { key = "bg-sp", style = "starburst" }))
			table.insert(head_children, ui.node("shimmer", {
				key = "bg-lbl",
				role = "omp.working.label",
				text = wait_label,
			}))
		else
			table.insert(head_children, ui.node("icon", { name = "agent" }))
			table.insert(head_children, ui.text(ui.span(wait_label, "muted")))
		end
		if oldest_s ~= nil then
			local age_ms = math.max(0, (now_s - math.floor(oldest_s)) * 1000)
			table.insert(head_children, ui.node("elapsed", {
				key = "bg-el-" .. tostring(math.floor(oldest_s)),
				age = age_ms,
			}))
		end
		table.insert(head_children, ui.node("icon", { name = "chev" }))

		local bg_nodes: { Node } = {
			ui.node("row", {
				key = "bg-head",
				role = if state.bg_expanded then "hermes-chat.bg-wait.head.open" else "hermes-chat.bg-wait.head",
				gap = "sm",
				align = "center",
				actions = { click = "toggle_bg_workers" },
				title = if state.bg_expanded then "Hide active subagents" else "Show active subagents",
			}, head_children),
		}

		if state.bg_expanded then
			local item_nodes: { Node } = {}
			for _, w in state.bg_workers do
				local row_kids: { Node } = {
					ui.text(w.label),
				}
				if w.detail ~= nil and w.detail ~= "" then
					table.insert(row_kids, ui.text(ui.span(w.detail, "muted")))
				end
				if w.started_at ~= nil and w.started_at > 0 then
					local w_age_ms = math.max(0, (now_s - math.floor(w.started_at)) * 1000)
					table.insert(row_kids, ui.node("elapsed", {
						key = "bg-w-el-" .. w.id,
						age = w_age_ms,
					}))
				end
				table.insert(item_nodes, ui.node("row", {
					key = "bg-w-" .. w.id,
					role = "hermes-chat.bg-wait.item",
					gap = "sm",
					align = "center",
				}, row_kids))
			end
			table.insert(bg_nodes, ui.node("col", {
				key = "bg-list",
				role = "hermes-chat.bg-wait.list",
				gap = "xs",
			}, item_nodes))
		end

		table.insert(dock_children, ui.node("col", {
			key = "bg-wait",
			role = "hermes-chat.bg-wait",
			gap = "none",
		}, bg_nodes))
	end

	if state.running and state.conn == "connected" then
		local active_msg = state.label .. " is working"
		local last_tool = state.live_tools[#state.live_tools]
		if last_tool and last_tool.status == "running" then
			active_msg = "Running " .. last_tool.name
		elseif state.live_text ~= "" then
			active_msg = state.label .. " is responding"
		elseif state.live_thinking ~= "" then
			active_msg = state.label .. " is thinking"
		end
		local work_children: { Node } = {
			ui.node("spinner", { key = "sp", style = "starburst" }),
			ui.text(active_msg),
		}
		if state.turn_started_at ~= nil then
			table.insert(work_children, ui.node("elapsed", {
				key = "el-" .. tostring(state.working_run_id),
				age = state.working_age_ms,
			}))
		end
		table.insert(dock_children, ui.node("row", {
			key = "working",
			role = "omp.working",
			chatPart = "working",
			gap = "sm",
			align = "center",
		}, work_children))
	end

	-- Composer bar items (styled by Tern's built-in chat & composer skins)
	local bar_children: { Node } = {}

	if state.model ~= "" then
		table.insert(bar_children, ui.node("row", {
			key = "model",
			role = "omp.composer.model",
			composerPart = "model",
			actions = { click = "open_model_picker" },
			title = "Switch model (" .. state.model .. ")",
		}, {
			ui.text(short_model_label(state.model)),
			ui.node("icon", { name = "chev" }),
		}))
	end

	local eff = normalize_effort(state.reasoning)
	table.insert(bar_children, ui.node("row", {
		key = "effort",
		role = "omp.composer.effort",
		composerPart = "effort",
		actions = { click = "open_effort_picker" },
		title = "Thinking effort: " .. effort_label(eff),
	}, {
		ui.node("effort", { key = "glyph", level = eff }),
		ui.text(effort_label(eff)),
	}))

	local profile_tone = "warning"
	if state.profile ~= "default" then
		local colors = { "accent", "success", "info", "user" }
		local index = 0
		for _, profile in state.profiles do
			if profile.id ~= "default" and profile.id < state.profile then index += 1 end
		end
		profile_tone = colors[index % #colors + 1]
	end
	if #state.profiles > 1 then
		table.insert(bar_children, ui.node("row", {
			key = "profile",
			role = "hermes-chat.profile",
			actions = { click = "open_profile_picker" },
			title = "Switch profile (" .. state.label .. ")",
		}, { ui.text("━") }))
	end

	if state.conn ~= "connected" then
		table.insert(bar_children, ui.node("row", {
			key = "conn",
			role = "omp.composer.mode",
		}, {
			ui.text(state.conn),
		}))
	end
	if state.running then
		table.insert(bar_children, ui.node("row", {
			key = "stop",
			role = "omp.composer.stop",
			actions = { click = "stop" },
			title = "Stop (Esc)",
		}, {
			ui.text("Stop"),
		}))
		if trim(state.draft) ~= "" or #state.attachments > 0 then
			local _, is_queue = parse_queue_shortcut(state.draft)
			local label = if #state.attachments > 0 then "Queue images" elseif is_queue then "Queue" elseif string.sub(state.draft, 1, 1) == "/" then "Run" else "Steer"
			table.insert(bar_children, ui.button(label, { key = "send", actions = { click = "send" } }))
		end
	else
		local can_send = state.conn == "connected" and (trim(state.draft) ~= "" or #state.attachments > 0)
		local send_props: { [string]: any } = {
			key = "send",
			role = "omp.composer.send",
			actions = { click = "send" },
			title = "Send (Enter)",
		}
		if not can_send then
			send_props.tone = "muted"
		end
		table.insert(bar_children, ui.node("row", send_props, {
			ui.node("kbd", { keys = { "↵" } }),
		}))
	end

	local composer_children: { Node } = {}
	if state.context_max > 0 then
		local ratio = math.clamp(state.context_used / state.context_max, 0, 1)
		local pct = tostring(math.floor(ratio * 100 + 0.5)) .. "%"
		local total_lbl = format_tokens_short(state.context_max)
		table.insert(composer_children, ui.node("meter", {
			key = "context",
			role = "omp.composer.context",
			value = ratio,
			label = pct,
			total = total_lbl,
			thresholds = { warn = 0.75, bad = 0.90 },
			title = string.format("%s / %s context tokens", format_tokens_short(state.context_used), total_lbl),
		}))
	end

	if #state.attachments > 0 then
		local att_nodes: { Node } = {}
		for _, att in state.attachments do
			local props: { [string]: any } = {
				key = att.id,
				variant = "tile",
				name = att.name,
				mime = att.mime,
				size = att.size,
				path = att.path,
				removable = true,
			}
			if att.blob ~= nil then
				props.blob = att.blob
			end
			table.insert(att_nodes, ui.node("attachment", props))
		end
		table.insert(composer_children, ui.node("row", {
			key = "attachments",
			role = "omp.composer.chips",
			composerPart = "attachments",
			wrap = true,
		}, att_nodes))
	end

	local queue_draft_body, is_queue_draft = parse_queue_shortcut(state.draft)
	if is_queue_draft and queue_draft_body == "" then
		table.insert(composer_children, ui.node("row", {
			key = "queue-hint",
			role = "hermes-chat.queue-hint",
		}, {
			ui.text(ui.span("Write a message after /q to queue it for the next turn.", "muted")),
		}))
	end
	table.insert(composer_children, ui.node("editor", {
		key = "editor",
		text = state.draft,
		cursor = state.cursor,
		anchor = state.anchor,
		maxLines = 10,
		markdown = true,
		sendable = state.conn == "connected",
	}))
	table.insert(composer_children, ui.node("row", {
		key = "bar",
		role = "omp.composer.bar",
		composerPart = "bar",
		responsive = true,
	}, bar_children))

	local composer_props: { [string]: any } = {
		key = "composer",
		role = "omp.editor",
		composerPart = "composer",
		tone = profile_tone,
		foldUnfocused = false,
	}
	local composer = ui.node("col", composer_props, composer_children)

	table.insert(dock_children, composer)
	return ui.col(dock_children)
end

local function apply_model_selection(state: State, item_id: string)
	local prov, mod = string.match(item_id, "^([^:]*)::(.+)$")
	if mod == nil or mod == "" then
		return
	end
	state.active_picker = nil
	state.picker_query = ""
	state.model = mod
	if prov ~= nil and prov ~= "" then
		state.provider = prov
	end
	send_bridge(state, { op = "set_model", model = mod, provider = prov or "" })
end

local function apply_effort_selection(state: State, level: string)
	local norm = normalize_effort(level)
	state.reasoning = norm
	send_bridge(state, { op = "set_reasoning", effort = norm })
end

local function apply_profile_selection(state: State, prof_id: string)
	state.active_picker = nil
	state.picker_query = ""
	if prof_id == state.profile then return end
	if state.draft ~= "" or #state.attachments > 0 then
		state.error_msg = "Finish or clear your draft before switching profiles."
		return
	end
	for _, item in state.queued_msgs do
		if not item.admission then
			state.error_msg = "Resolve pending messages before switching profiles."
			return
		end
	end
	state.bridge_id += 1
	if state.child then state.child:kill() end
	state.child = nil
	state.profile = prof_id
	state.label = prof_id
	state.conn = "connecting"
	state.session_id = ""
	state.compression_request = nil
	state.binding = ""
	state.generation = nil
	state.turns = {}
	state.last_turn_id = ""
	state.running = false
	state.turn_started_at = nil
	clear_live(state)
	state.queued_msgs = {}
	state.history = {}
	state.history_saved = ""
	state.history_idx = nil
	state.undo_stack = {}
	state.blobs = {}
	state.bg_workers = {}
	state.bg_expanded = false
	state.bg_fold_open = {}
	state.slash_outputs = {}
	state.model_providers = {}
	state.slash_catalog = {}
	state.completions = {}
	state.comp_open = false
	state.model = ""
	state.provider = ""
	state.reasoning = ""
	state.context_used = 0
	state.context_max = 0
	state.hidden = 0
	state.notice_msg = nil
	state.error_msg = nil
	spawn_bridge(state)
	sync_status(state)
end

local function render_model_picker(state: State): Node
	local filtered = build_filtered_models(state)
	local scopes: { any } = {}
	local total_models = 0
	for _, p in state.model_providers do
		total_models += #p.models
	end
	table.insert(scopes, { id = "all", label = "All", icon = "sparkle", count = total_models })
	for _, p in state.model_providers do
		if p.is_current then
			table.insert(scopes, {
				id = p.slug,
				label = p.name,
				mark = { icon = "provider:" .. p.slug, text = p.name },
				count = #p.models,
			})
		end
	end
	for _, p in state.model_providers do
		if not p.is_current then
			table.insert(scopes, {
				id = p.slug,
				label = p.name,
				mark = { icon = "provider:" .. p.slug, text = p.name },
				count = #p.models,
			})
		end
	end

	local items: { any } = {}
	local order: { any } = {}
	local active_ids: { string } = {}
	local grouped: { [string]: { FlatModelEntry } } = {}
	local group_order: { string } = {}
	local group_names: { [string]: string } = {}

	for _, entry in filtered do
		if grouped[entry.provider] == nil then
			grouped[entry.provider] = {}
			table.insert(group_order, entry.provider)
			group_names[entry.provider] = entry.provider_name
		end
		table.insert(grouped[entry.provider], entry)
	end

	local q_lower = string.lower(trim(state.picker_query))
	local sel_valid = false
	for _, slug in group_order do
		local list = grouped[slug]
		table.insert(order, { group = slug, label = group_names[slug], count = #list })
		for _, entry in list do
			local item_hits: { { number } }? = nil
			if q_lower ~= "" then
				local s_idx = string.find(string.lower(entry.model), q_lower, 1, true)
				if s_idx ~= nil then
					item_hits = { { s_idx - 1, s_idx - 1 + #q_lower } }
				end
			end
			local is_cur = entry.model == state.model
				and (state.provider == "" or entry.provider == state.provider)
			if is_cur then
				table.insert(active_ids, entry.id)
			end
			if entry.id == state.picker_selected then
				sel_valid = true
			end
			table.insert(items, {
				id = entry.id,
				label = entry.model,
				detail = if state.model_scope == "all" then entry.provider_name else nil,
				mono = true,
				icon = "model",
				hits = item_hits,
			})
			table.insert(order, entry.id)
		end
	end

	local selected = if sel_valid then state.picker_selected else (if #active_ids > 0 then active_ids[1] else (if #filtered > 0 then filtered[1].id else ""))
	local eff = normalize_effort(state.reasoning)
	local level_steps: { { id: string, label: string } } = {}
	for _, e in EFFORT_LEVELS do
		table.insert(level_steps, { id = e.id, label = e.label })
	end

	return ui.node("picker", {
		key = "model-picker",
		size = "md",
		anchor = "composer",
		preview = "none",
		title = "Model",
		placeholder = "Filter models...",
		query = state.picker_query,
		scopes = if #scopes > 2 then scopes else nil,
		scope = if state.model_scope ~= "" then state.model_scope else "all",
		items = items,
		order = order,
		selected = selected,
		current = active_ids,
		level = {
			label = "Thinking",
			value = eff,
			steps = level_steps,
		},
		actions = {
			{ id = "close", label = "Close", keys = { "esc" } },
			{ id = "pick", label = "Use model", keys = { "enter" }, primary = true },
		},
	})
end

local function render_effort_picker(state: State): Node
	local cur = normalize_effort(state.reasoning)
	local items: { any } = {}
	local order: { string } = {}
	for _, e in EFFORT_LEVELS do
		table.insert(items, {
			id = "effort:" .. e.id,
			label = e.label,
			detail = e.detail,
			icon = "sparkle",
		})
		table.insert(order, "effort:" .. e.id)
	end
	local selected = if state.picker_selected ~= "" then state.picker_selected else ("effort:" .. cur)
	return ui.node("picker", {
		key = "effort-picker",
		size = "md",
		layout = "tiles",
		anchor = "composer",
		preview = "none",
		title = "Thinking effort",
		search = "none",
		items = items,
		order = order,
		selected = selected,
		current = { "effort:" .. cur },
	})
end

local function render_profile_picker(state: State): Node
	local items: { any } = {}
	local order: { string } = {}
	for _, p in state.profiles do
		table.insert(items, {
			id = "profile:" .. p.id,
			label = p.label,
			detail = if p.id == state.profile then "Current Telegram DM thread" else "Switch to Telegram DM thread",
			icon = "hermes",
		})
		table.insert(order, "profile:" .. p.id)
	end
	local selected = if state.picker_selected ~= "" then state.picker_selected else ("profile:" .. state.profile)
	return ui.node("picker", {
		key = "profile-picker",
		size = "md",
		anchor = "composer",
		preview = "none",
		title = "Hermes profile",
		search = "none",
		items = items,
		order = order,
		selected = selected,
		current = { "profile:" .. state.profile },
	})
end

local function render_layer(state: State): Node?
	if state.active_picker == "model" then
		return ui.col({ render_model_picker(state) })
	end
	if state.active_picker == "effort" then
		return ui.col({ render_effort_picker(state) })
	end
	if state.active_picker == "profile" and #state.profiles > 1 then
		return ui.col({ render_profile_picker(state) })
	end
	if not state.comp_open or #state.completions == 0 then
		return nil
	end
	local items: { any } = {}
	local order: { string } = {}
	local q_lower = string.lower(string.sub(state.draft, 2))
	for i, c in state.completions do
		local raw_display = c.display or (if c.text then "/" .. c.text else "")
		local label = (string.gsub(raw_display, "^/", ""))
		local item_hits: { { number } }? = nil
		if q_lower ~= "" and not string.find(q_lower, " ", 1, true) then
			local s_idx = string.find(string.lower(label), q_lower, 1, true)
			if s_idx ~= nil then
				item_hits = { { s_idx - 1, s_idx - 1 + #q_lower } }
			end
		end
		local id = "slash:" .. tostring(i)
		table.insert(items, {
			id = id,
			label = label,
			detail = c.meta or "",
			icon = "slash",
			hits = item_hits,
		})
		table.insert(order, id)
	end
	return ui.col({
		ui.node("picker", {
			key = "slash-picker",
			size = "md",
			anchor = "composer",
			modal = false,
			preview = "none",
			search = "none",
			items = items,
			order = order,
			selected = "slash:" .. tostring(math.clamp(state.comp_idx, 1, #state.completions)),
		}),
	})
end

--------------------------------------------------------------------------------
-- Block definition
--------------------------------------------------------------------------------

local block_def: BlockDef<State> = {
	mode = "inline",
	chat = true,
	font = "sans",
	features = { "edit", "undo", "send" } :: { "edit" | "undo" | "send" },

	init = function(cx: BlockCx, args: { string }, saved: any): State
		local initial_profile = "default"
		if args[1] ~= nil and #args[1] > 0 then
			initial_profile = args[1]
		elseif type(saved) == "table" and type(saved.profile) == "string" then
			initial_profile = saved.profile
		end
		local saved_draft = if type(saved) == "table" and type(saved.draft) == "string" then saved.draft else ""

		local state: State = {
			pane = cx.pane,
			cx = cx,
			child = nil,
			conn = "connecting",
			conn_reason = nil,
			profile = initial_profile,
			label = if initial_profile == "default" then "Hermes" else string.upper(string.sub(initial_profile, 1, 1)) .. string.sub(initial_profile, 2),
			profiles = {},
			session_id = "",
			binding = "",
			generation = nil,
			bridge_id = 0,
			model = "",
			provider = "",
			reasoning = "high",
			context_used = 0,
			context_max = 0,
			model_providers = {},
			running = false,
			turn_started_at = nil,
			working_run_id = 0,
			working_age_ms = 0,
			turns = {},
			last_turn_id = "",
			respawn_delay_ms = 2000,
			unloaded = false,
			total = 0,
			hidden = 0,
			live_text = "",
			live_thinking = "",
			live_tools = {},
			pending_user = nil,
			pending_user_notice = nil,
			pending_images = {},
			queued_msgs = {},
			next_queue_id = 0,
			bg_workers = {},
			bg_expanded = false,
			bg_fold_open = {},
			slash_outputs = {},
			next_slash_id = 0,
			draft = saved_draft,
			cursor = utf16_len(saved_draft),
			anchor = nil,
			attachments = {},
			next_att_id = 0,
			blobs = {},
			undo_stack = {},
			history = {},
			history_idx = nil,
			history_saved = "",
			slash_catalog = {},
			completions = {},
			comp_idx = 1,
			comp_open = false,
			comp_query = "",
			comp_dismissed_for = nil,
			active_picker = nil,
			picker_query = "",
			picker_selected = "",
			model_scope = "all",
			approvals = {},
			error_msg = nil,
			notice_msg = nil,
		}
		active_states[cx.pane] = state
		spawn_bridge(state)
		tern.timer(60, function()
			focus_composer(cx)
		end)
		return state
	end,

	title = function(state: State): string?
		if state.profile == "default" then
			return "Hermes"
		end
		return "Hermes · " .. state.label
	end,

	view = function(state: State, _cx: BlockCx): BlockView
		return {
			main = render_main(state),
			dock = render_dock(state),
			layer = render_layer(state),
		}
	end,

	save = function(state: State): any
		return {
			profile = state.profile,
			draft = state.draft,
		}
	end,

	event = function(state: State, ev: UiEvent, cx: BlockCx)
		local kind = ev.ev
		if kind == "toggle" then
			local raw_key = if type(ev.key) == "string" and #ev.key > 0
				then ev.key
				elseif type(ev.id) == "string" then string.match(ev.id, "([^%.]+)$")
				else nil
			if raw_key ~= nil and string.sub(raw_key, 1, 8) == "bg-fold-" then
				if type(ev.collapsed) == "boolean" then
					state.bg_fold_open[raw_key] = not ev.collapsed
				else
					state.bg_fold_open[raw_key] = state.bg_fold_open[raw_key] ~= true
				end
			end
			return
		end

		if kind == "focus" then
			if state.active_picker == nil then
				focus_composer(cx)
			end
			return
		end
		if kind == "edit" then
			local expected_len = ev.len
			if type(expected_len) == "number" and expected_len ~= utf16_len(state.draft) then
				return
			end
			local from_u16 = if type(ev.from) == "number" then ev.from else state.cursor
			local to_u16 = if type(ev.to) == "number" then ev.to else state.cursor
			local ins = if type(ev.text) == "string" then ev.text else ""
			local new_cursor = if type(ev.cursor) == "number" then ev.cursor else nil

			if from_u16 ~= to_u16 or ins ~= "" then
				-- If a native paste inserted existing local image path(s), stage them as attachments.
				if #ins > 4 then
					local pasted_imgs = parse_pasted_image_paths(ins)
					if pasted_imgs ~= nil and stage_image_paths(state, pasted_imgs) then
						return
					end
				end
				push_undo(state)
				local updated, calc_cursor = splice_u16(state.draft, from_u16, to_u16, ins)
				state.draft = updated
				state.cursor = if new_cursor ~= nil then new_cursor else calc_cursor
				state.anchor = nil
				state.history_idx = nil
				request_completions(state)
			elseif new_cursor ~= nil then
				state.cursor = math.clamp(new_cursor, 0, utf16_len(state.draft))
				state.anchor = nil
			end
			return
		end

		if kind == "undo" then
			local prev = table.remove(state.undo_stack)
			if prev ~= nil then
				state.draft = prev.text
				state.cursor = prev.cursor
				state.anchor = nil
				request_completions(state)
			end
			return
		end

		if kind == "send" then
			local text = if type(ev.text) == "string" then ev.text else state.draft
			submit_prompt(state, text)
			return
		end

		if kind == "activate" or kind == "select" then
			local item = if type(ev.item) == "string" then ev.item else nil
			if item ~= nil then
				if state.active_picker == "model" then
					state.picker_selected = item
					if kind == "activate" then
						apply_model_selection(state, item)
						focus_composer(cx)
					end
					return
				elseif state.active_picker == "effort" then
					local eff_id = string.match(item, "^effort:(.+)$")
					if eff_id ~= nil then
						state.picker_selected = item
						apply_effort_selection(state, eff_id)
						state.active_picker = nil
						focus_composer(cx)
					end
					return
				elseif state.active_picker == "profile" then
					local prof_id = string.match(item, "^profile:(.+)$")
					if prof_id ~= nil then
						apply_profile_selection(state, prof_id)
						focus_composer(cx)
					end
					return
				end
				if state.comp_open then
					local s_num = string.match(item, "^slash:(%d+)$")
					local idx = tonumber(s_num or item)
					if idx ~= nil and state.completions[idx] ~= nil then
						state.comp_idx = idx
						apply_completion(state, state.completions[idx])
						focus_composer(cx)
					end
					return
				end
			end
			return
		end

		if kind == "action" then
			local act = ev.act
			if act == "open_model_picker" then
				if state.active_picker == "model" then
					state.active_picker = nil
					focus_composer(cx)
				else
					state.active_picker = "model"
					state.picker_query = ""
					state.picker_selected = if state.provider ~= "" and state.model ~= "" then (state.provider .. "::" .. state.model) else ""
					state.model_scope = "all"
					state.comp_open = false
					if #state.model_providers == 0 then
						send_bridge(state, { op = "load_models" })
					end
				end
				return
			elseif act == "open_effort_picker" then
				if state.active_picker == "effort" then
					state.active_picker = nil
					focus_composer(cx)
				else
					state.active_picker = "effort"
					state.picker_query = ""
					state.picker_selected = "effort:" .. normalize_effort(state.reasoning)
					state.comp_open = false
				end
				return
			elseif act == "open_profile_picker" then
				if state.active_picker == "profile" then
					state.active_picker = nil
					focus_composer(cx)
				else
					state.active_picker = "profile"
					state.picker_query = ""
					state.picker_selected = "profile:" .. state.profile
					state.comp_open = false
				end
				return
			elseif act == "close" then
				if state.active_picker ~= nil then
					state.active_picker = nil
					state.picker_query = ""
					focus_composer(cx)
				end
				return
			elseif act == "clear" and state.active_picker == "model" then
				state.picker_query = ""
				return
			elseif act == "scope" and state.active_picker == "model" and type(ev.value) == "string" then
				state.model_scope = if ev.value == state.model_scope then "all" else ev.value
				state.picker_selected = ""
				return
			elseif act == "level" and type(ev.value) == "string" then
				apply_effort_selection(state, ev.value)
				return
			elseif act == "pick" and state.active_picker == "model" then
				local target = state.picker_selected
				if target == "" then
					local filtered = build_filtered_models(state)
					if #filtered > 0 then
						target = filtered[1].id
					end
				end
				if target ~= "" then
					apply_model_selection(state, target)
					focus_composer(cx)
				end
				return
			end
			if act == "remove" and type(ev.id) == "string" then
				local att_key = string.match(ev.id, "([^%.]+)$")
				if att_key ~= nil then
					local kept: { PendingAttachment } = {}
					for _, att in state.attachments do
						if att.id ~= att_key then
							table.insert(kept, att)
						end
					end
					state.attachments = kept
				end
			elseif act == "send" then
				submit_prompt(state, state.draft)
			elseif act == "load_more" then
				send_bridge(state, { op = "load_more" })
			elseif act == "toggle_bg_workers" then
				state.bg_expanded = not state.bg_expanded
			elseif act == "stop" then
				send_bridge(state, { op = "interrupt" })
			elseif act == "profile" and type(ev.value) == "string" then
				apply_profile_selection(state, ev.value)
			elseif (act == "restore" or act == "discard") and type(ev.value) == "string" then
				if act == "restore" and (state.draft ~= "" or #state.attachments > 0) then
					state.error_msg = "Clear the current draft before restoring another."
					return
				end
				local q = Outbox.take(state.queued_msgs, ev.value)
				if q and act == "restore" then
					local restored = if q.queue then "/q " .. q.text else q.text
					state.draft = restored
					state.cursor = utf16_len(restored)
					state.anchor = nil
					state.attachments = q.attachments or {}
					focus_composer(cx)
				end
				state.error_msg = nil
			elseif act == "approve" and type(ev.value) == "string" then
				local pid, choice = string.match(ev.value, "^([^:]+):(.+)$")
				if pid and choice then
					local gen: number? = nil
					for _, a in state.approvals do
						if a.prompt_id == pid then
							gen = a.execution_generation
							break
						end
					end
					send_bridge(state, {
						op = "approve",
						prompt_id = pid,
						choice = choice,
						execution_generation = gen,
					})
				end
			elseif act == "dismiss_slash" and type(ev.value) == "string" then
				local kept_so: { SlashOutput } = {}
				for _, so in state.slash_outputs do
					if so.id ~= ev.value then
						table.insert(kept_so, so)
					end
				end
				state.slash_outputs = kept_so
			elseif act == "dismiss_error" then
				state.error_msg = nil
			end
		end
	end,

	key = function(state: State, key: Key, cx: BlockCx): boolean?
		local name = key.name

		-- Modal picker keyboard handling (model / effort / profile)
		if state.active_picker ~= nil then
			if name == "escape" then
				state.active_picker = nil
				state.picker_query = ""
				focus_composer(cx)
				return true
			end
			if state.active_picker == "model" then
				local filtered = build_filtered_models(state)
				local cur_idx = 1
				for i, entry in filtered do
					if entry.id == state.picker_selected then
						cur_idx = i
						break
					end
				end
				if name == "up" and #filtered > 0 then
					local nxt = if cur_idx > 1 then cur_idx - 1 else #filtered
					state.picker_selected = filtered[nxt].id
					return true
				elseif name == "down" and #filtered > 0 then
					local nxt = if cur_idx < #filtered then cur_idx + 1 else 1
					state.picker_selected = filtered[nxt].id
					return true
				elseif (name == "enter" or name == "return") and #filtered > 0 then
					apply_model_selection(state, filtered[cur_idx].id)
					focus_composer(cx)
					return true
				elseif name == "backspace" then
					if #state.picker_query > 0 then
						local prev = prev_u16_step(state.picker_query, utf16_len(state.picker_query))
						local updated = splice_u16(state.picker_query, prev, utf16_len(state.picker_query), "")
						state.picker_query = updated
						state.picker_selected = ""
					end
					return true
				elseif key.text ~= nil and #key.text > 0 and not key.ctrl and not key.meta and not key.alt then
					state.picker_query ..= key.text
					state.picker_selected = ""
					return true
				end
				return true
			elseif state.active_picker == "effort" then
				local cur_idx = 1
				local cur_id = if state.picker_selected ~= "" then state.picker_selected else ("effort:" .. normalize_effort(state.reasoning))
				for i, e in EFFORT_LEVELS do
					if "effort:" .. e.id == cur_id then
						cur_idx = i
						break
					end
				end
				if name == "left" or name == "up" then
					local nxt = if cur_idx > 1 then cur_idx - 1 else #EFFORT_LEVELS
					state.picker_selected = "effort:" .. EFFORT_LEVELS[nxt].id
					return true
				elseif name == "right" or name == "down" then
					local nxt = if cur_idx < #EFFORT_LEVELS then cur_idx + 1 else 1
					state.picker_selected = "effort:" .. EFFORT_LEVELS[nxt].id
					return true
				elseif name == "enter" or name == "return" then
					apply_effort_selection(state, EFFORT_LEVELS[cur_idx].id)
					state.active_picker = nil
					focus_composer(cx)
					return true
				end
				return true
			elseif state.active_picker == "profile" then
				local cur_idx = 1
				local cur_id = if state.picker_selected ~= "" then state.picker_selected else ("profile:" .. state.profile)
				for i, p in state.profiles do
					if "profile:" .. p.id == cur_id then
						cur_idx = i
						break
					end
				end
				if (name == "up" or name == "left") and #state.profiles > 0 then
					local nxt = if cur_idx > 1 then cur_idx - 1 else #state.profiles
					state.picker_selected = "profile:" .. state.profiles[nxt].id
					return true
				elseif (name == "down" or name == "right") and #state.profiles > 0 then
					local nxt = if cur_idx < #state.profiles then cur_idx + 1 else 1
					state.picker_selected = "profile:" .. state.profiles[nxt].id
					return true
				elseif (name == "enter" or name == "return") and #state.profiles > 0 then
					apply_profile_selection(state, state.profiles[cur_idx].id)
					focus_composer(cx)
					return true
				end
				return true
			end
		end

		if key.ctrl and not key.alt and not key.meta and name == "v" then
			send_bridge(state, { op = "paste_clipboard_image" })
			return true
		end

		if name == "paste" and key.text ~= nil then
			local pasted_imgs = parse_pasted_image_paths(key.text)
			if pasted_imgs ~= nil and stage_image_paths(state, pasted_imgs) then
				return true
			end
			push_undo(state)
			local from_u16 = state.anchor or state.cursor
			local updated, cur = splice_u16(state.draft, from_u16, state.cursor, key.text)
			state.draft = updated
			state.cursor = cur
			state.anchor = nil
			state.history_idx = nil
			request_completions(state)
			return true
		end

		if name == "escape" then
			if state.comp_open then
				state.comp_open = false
				state.comp_dismissed_for = state.draft
				return true
			end
			if state.running then
				send_bridge(state, { op = "interrupt" })
				return true
			end
			return false
		end

		if key.ctrl and name == "c" then
			if state.running then
				send_bridge(state, { op = "interrupt" })
				return true
			end
			if state.draft ~= "" then
				push_undo(state)
				state.draft = ""
				state.cursor = 0
				state.anchor = nil
				state.comp_open = false
				return true
			end
			return false
		end

		if name == "tab" and state.comp_open and #state.completions > 0 then
			local picked = state.completions[state.comp_idx] or state.completions[1]
			if picked then
				apply_completion(state, picked)
				return true
			end
		end

		if name == "enter" or name == "return" then
			if key.shift or key.alt or key.ctrl then
				push_undo(state)
				local from_u16 = state.anchor or state.cursor
				local updated, cur = splice_u16(state.draft, from_u16, state.cursor, "\n")
				state.draft = updated
				state.cursor = cur
				state.anchor = nil
				state.comp_open = false
				return true
			end
			if state.comp_open and #state.completions > 0 and not string.find(state.draft, " ", 1, true) then
				local picked = state.completions[state.comp_idx] or state.completions[1]
				if picked then
					local disp = picked.display or (if picked.text then "/" .. picked.text else "")
					if disp ~= "" and string.lower(trim(state.draft)) ~= string.lower(disp) then
						apply_completion(state, picked)
						return true
					end
				end
			end
			submit_prompt(state, state.draft)
			return true
		end

		if name == "up" then
			if state.comp_open and #state.completions > 0 then
				state.comp_idx = if state.comp_idx > 1 then state.comp_idx - 1 else #state.completions
				return true
			end
			if #state.history > 0 then
				if state.history_idx == nil then
					state.history_saved = state.draft
					state.history_idx = #state.history
				elseif state.history_idx > 1 then
					state.history_idx -= 1
				end
				state.draft = state.history[state.history_idx :: number] or ""
				state.cursor = utf16_len(state.draft)
				state.anchor = nil
				request_completions(state)
				return true
			end
			return false
		end

		if name == "down" then
			if state.comp_open and #state.completions > 0 then
				state.comp_idx = if state.comp_idx < #state.completions then state.comp_idx + 1 else 1
				return true
			end
			if state.history_idx ~= nil then
				if state.history_idx < #state.history then
					state.history_idx += 1
					state.draft = state.history[state.history_idx :: number] or ""
				else
					state.history_idx = nil
					state.draft = state.history_saved
				end
				state.cursor = utf16_len(state.draft)
				state.anchor = nil
				request_completions(state)
				return true
			end
			return false
		end

		if name == "backspace" then
			if state.anchor ~= nil and state.anchor ~= state.cursor then
				push_undo(state)
				local updated, cur = splice_u16(state.draft, state.anchor, state.cursor, "")
				state.draft = updated
				state.cursor = cur
				state.anchor = nil
				request_completions(state)
				return true
			end
			if state.cursor > 0 then
				push_undo(state)
				local prev = prev_u16_step(state.draft, state.cursor)
				local updated, cur = splice_u16(state.draft, prev, state.cursor, "")
				state.draft = updated
				state.cursor = cur
				request_completions(state)
				return true
			end
			return false
		end

		if name == "delete" then
			local len = utf16_len(state.draft)
			if state.anchor ~= nil and state.anchor ~= state.cursor then
				push_undo(state)
				local updated, cur = splice_u16(state.draft, state.anchor, state.cursor, "")
				state.draft = updated
				state.cursor = cur
				state.anchor = nil
				request_completions(state)
				return true
			end
			if state.cursor < len then
				push_undo(state)
				local nxt = next_u16_step(state.draft, state.cursor)
				local updated, cur = splice_u16(state.draft, state.cursor, nxt, "")
				state.draft = updated
				state.cursor = cur
				request_completions(state)
				return true
			end
			return false
		end

		if name == "left" and not key.meta then
			state.anchor = nil
			state.cursor = prev_u16_step(state.draft, state.cursor)
			return true
		end

		if name == "right" and not key.meta then
			state.anchor = nil
			state.cursor = next_u16_step(state.draft, state.cursor)
			return true
		end

		if name == "home" or (key.ctrl and name == "a") then
			state.anchor = nil
			state.cursor = 0
			return true
		end

		if name == "end" or (key.ctrl and name == "e") then
			state.anchor = nil
			state.cursor = utf16_len(state.draft)
			return true
		end

		if key.ctrl and name == "u" then
			if state.cursor > 0 then
				push_undo(state)
				local updated, cur = splice_u16(state.draft, 0, state.cursor, "")
				state.draft = updated
				state.cursor = cur
				state.anchor = nil
				request_completions(state)
				return true
			end
			return false
		end

		if key.text ~= nil and #key.text > 0 and not key.ctrl and not key.meta and not key.alt then
			push_undo(state)
			local from_u16 = state.anchor or state.cursor
			local updated, cur = splice_u16(state.draft, from_u16, state.cursor, key.text)
			state.draft = updated
			state.cursor = cur
			state.anchor = nil
			state.history_idx = nil
			request_completions(state)
			return true
		end

		return false
	end,
}

tern.block.define("chat", block_def)

tern.on("pane_exited", function(ev: { pane: number, status: number })
	local st = active_states[ev.pane]
	if st then
		st.unloaded = true
		active_states[ev.pane] = nil
	end
	local child = active_children[ev.pane]
	if child then
		active_children[ev.pane] = nil
		pcall(function()
			child:close_stdin()
			child:kill("terminate")
		end)
	end
end)

tern.on("unload", function()
	for pane, st in active_states do
		st.unloaded = true
		active_states[pane] = nil
	end
	for pane, child in active_children do
		active_children[pane] = nil
		pcall(function()
			child:close_stdin()
			child:kill("terminate")
		end)
	end
end)
