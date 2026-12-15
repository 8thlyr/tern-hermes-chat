-- Luau VM unit tests for hermes-chat host.luau background-job folding and /status slash output rendering.
-- Run via: tests/run_luau_tests.sh (concatenates tern_stub.luau + host.luau + test_host_fold.luau)

local harness = __tern_test
local block_def = harness.get_block_def()
assert(block_def ~= nil, "host.luau did not register block_def")

local function assert_eq(actual: any, expected: any, msg: string)
	if actual ~= expected then
		error(string.format("%s: expected %s, got %s", msg, tostring(expected), tostring(actual)), 2)
	end
end

local function head_to_text(head: any): string
	if type(head) == "string" then
		return head
	end
	if type(head) == "table" then
		local parts: { string } = {}
		for _, sp in head do
			if type(sp) == "table" and type(sp.text) == "string" then
				table.insert(parts, sp.text)
			elseif type(sp) == "string" then
				table.insert(parts, sp)
			end
		end
		return table.concat(parts, "")
	end
	return ""
end

local function has_err_span(head: any): boolean
	if type(head) ~= "table" then
		return false
	end
	for _, sp in head do
		if type(sp) == "table" and sp.cls == "err" then
			return true
		end
	end
	return false
end

local _tz_ref = os.time({ year = 2026, month = 12, day = 12, hour = 12, min = 0, sec = 0 })
local _tz_local = os.date("*t", _tz_ref) :: any
local _tz_offset_s = ((_tz_local.hour :: number) - 12) * 3600 + (_tz_local.min :: number) * 60

local function make_ts(hour: number, min: number): number
	-- Luau's os.time(table) interprets the table in UTC; adjust so os.date("%H:%M") formats HH:MM locally.
	return os.time({ year = 2026, month = 12, day = 12, hour = hour, min = min, sec = 0 }) - _tz_offset_s
end

local function make_bg_turn(id: string, title: string, hour: number, min: number, failed: boolean?): any
	local is_fail = failed == true
	return {
		id = id,
		role = "user",
		ts = make_ts(hour, min),
		notice = {
			kind = "process",
			tone = if is_fail then "error" else "muted",
			icon = if is_fail then "shield-alert" else "layers",
			title = title,
			meta = if is_fail then "exit 1" else "",
			items = {
				{
					id = "proc_" .. id,
					kind = "process",
					label = title,
					status = if is_fail then "exit 1" else "exit 0",
					failed = is_fail,
					command = "cmd_" .. id,
					output = if is_fail then "boom" else "",
				},
			},
		},
	}
end

local function make_work_turn(id: string, tool_count: number, hour: number, min: number, reply_text: string?): any
	local parts: { any } = {}
	local base_ms = make_ts(hour, min) * 1000
	for i = 1, tool_count do
		table.insert(parts, {
			kind = "tool",
			id = id .. "-tl-" .. tostring(i),
			name = "terminal",
			target = "echo " .. tostring(i),
			status = "done",
			at = base_ms + i * 2000,
			took = 2000,
		})
	end
	if reply_text ~= nil and #reply_text > 0 then
		table.insert(parts, {
			kind = "md",
			text = reply_text,
			at = base_ms + (tool_count + 1) * 2000,
		})
	end
	return {
		id = id,
		role = "assistant",
		ts = make_ts(hour, min),
		took_ms = tool_count * 2000,
		parts = parts,
	}
end

local function make_user_turn(id: string, text: string, hour: number, min: number): any
	return {
		id = id,
		role = "user",
		ts = make_ts(hour, min),
		text = text,
	}
end

local function new_state(): (any, any)
	local cx = harness.make_cx(1)
	local state = block_def.init(cx, {}, nil)
	return state, cx
end

-- Test 1: Single standalone background job + work-only turn stays unfolded.
do
	local state, cx = new_state()
	harness.emit_bridge({
		type = "snapshot",
		profile = "default",
		label = "Hermes",
		running = false,
		turns = {
			make_bg_turn("u1", "Background process finished: watch", 22, 43, false),
			make_work_turn("a1", 3, 22, 43, nil),
		},
	})
	local view = block_def.view(state, cx)
	local nodes = view.main.c
	assert_eq(#nodes, 2, "single bg job should stay unfolded (notice card + work-fold)")
	assert_eq(nodes[1].p.role, "hermes-chat.notice", "first node is notice card")
	assert_eq(nodes[2].p.role, "hermes-chat.work-fold", "second node is work-fold")
	print("PASS: Test 1 - single standalone bg job stays unfolded")
end

-- Test 2: Exact screenshot scenario (5 alternating bg jobs, 1 failed, 4+2+5+3=14 tools, 22:43-22:59).
do
	local state, cx = new_state()
	harness.emit_bridge({
		type = "snapshot",
		profile = "default",
		label = "Hermes",
		running = false,
		turns = {
			make_bg_turn("u1", "Background process finished: inotifywait 1", 22, 43, false),
			make_work_turn("a1", 4, 22, 43, nil),
			make_bg_turn("u2", "Background process finished: inotifywait 2", 22, 44, false),
			make_work_turn("a2", 2, 22, 44, nil),
			make_bg_turn("u3", "Background process finished: RETURNED.md", 22, 49, false),
			make_work_turn("a3", 5, 22, 49, nil),
			make_bg_turn("u4", "Background process failed: TERN_DAEMON_SOCKET", 22, 58, true),
			make_work_turn("a4", 3, 22, 58, nil),
			make_bg_turn("u5", "Background process finished: guard_watch.py", 22, 59, false),
		},
	})
	local view = block_def.view(state, cx)
	local nodes = view.main.c
	assert_eq(#nodes, 1, "5 alternating bg jobs + 4 work runs should fold into 1 group node")
	local grp = nodes[1]
	assert_eq(grp.k, "section", "group node is a section")
	assert_eq(grp.p.key, "bg-fold-u1", "group key anchored to first turn")
	assert_eq(grp.p.role, "hermes-chat.bg-fold.error", "error role set when any job failed")
	assert_eq(grp.p.tone, "error", "error tone set when any job failed")
	assert_eq(grp.p.collapsible, true, "group is collapsible")
	assert_eq(grp.p.collapsed, true, "group starts collapsed")
	local header = head_to_text(grp.p.head)
	assert_eq(header, "5 background jobs (1 failed) · 14 tools · 22:43\u{2013}22:59", "summary header matches expected format")
	assert_eq(has_err_span(grp.p.head), true, "failure badge has err class")
	assert_eq(#grp.c, 9, "expanded body contains all 5 notice cards + 4 work-folds")
	assert_eq(grp.c[1].p.role, "hermes-chat.notice", "child 1 is notice card")
	assert_eq(grp.c[2].p.role, "hermes-chat.work-fold", "child 2 is work-fold")
	assert_eq(grp.c[7].p.role, "hermes-chat.notice.error", "child 7 is failed notice card")
	assert_eq(grp.c[9].p.role, "hermes-chat.notice", "child 9 is final notice card")

	-- Test 5 (toggle expand/collapse on this group):
	block_def.event(state, { ev = "toggle", key = "bg-fold-u1", collapsed = false }, cx)
	local view_open = block_def.view(state, cx)
	assert_eq(view_open.main.c[1].p.collapsed, false, "group expands on toggle collapsed=false")
	block_def.event(state, { ev = "toggle", key = "bg-fold-u1", collapsed = true }, cx)
	local view_closed = block_def.view(state, cx)
	assert_eq(view_closed.main.c[1].p.collapsed, true, "group collapses on toggle collapsed=true")
	print("PASS: Test 2 & 5 - 5 alternating bg jobs fold into 1 error-accented group and toggle cleanly")
end

-- Test 3: Assistant visible text reply breaks the group.
do
	local state, cx = new_state()
	harness.emit_bridge({
		type = "snapshot",
		profile = "default",
		label = "Hermes",
		running = false,
		turns = {
			make_bg_turn("u1", "Background process finished: job1", 22, 40, false),
			make_work_turn("a1", 2, 22, 40, nil),
			make_bg_turn("u2", "Background process finished: job2", 22, 41, false),
			make_work_turn("a2", 1, 22, 41, "Both jobs are done."),
			make_bg_turn("u3", "Background process finished: job3", 22, 42, false),
		},
	})
	local view = block_def.view(state, cx)
	local nodes = view.main.c
	-- Expected: [bg-fold(u1, a1, u2), a2 work-fold, a2 reply, u3 notice card]
	assert_eq(#nodes, 4, "assistant reply breaks the bg group")
	assert_eq(nodes[1].p.role, "hermes-chat.bg-fold", "first two bg jobs fold together")
	assert_eq(head_to_text(nodes[1].p.head), "2 background jobs · 2 tools · 22:40\u{2013}22:41", "first group header")
	assert_eq(nodes[2].p.role, "hermes-chat.work-fold", "reply turn's work-fold sits outside group")
	assert_eq(nodes[3].p.role, "omp.assistant", "visible assistant reply rendered outside group")
	assert_eq(nodes[4].p.role, "hermes-chat.notice", "trailing single bg job stays unfolded")
	print("PASS: Test 3 - visible assistant reply breaks the group")
end

-- Test 4: Human user message breaks the group into two separate groups.
do
	local state, cx = new_state()
	harness.emit_bridge({
		type = "snapshot",
		profile = "default",
		label = "Hermes",
		running = false,
		turns = {
			make_bg_turn("u1", "Background process finished: a", 22, 10, false),
			make_bg_turn("u2", "Background process finished: b", 22, 11, false),
			make_user_turn("u3", "Any update?", 22, 12),
			make_bg_turn("u4", "Background process finished: c", 22, 13, false),
			make_bg_turn("u5", "Background process finished: d", 22, 14, false),
		},
	})
	local view = block_def.view(state, cx)
	local nodes = view.main.c
	assert_eq(#nodes, 3, "user message splits into 2 folded groups + 1 user card")
	assert_eq(nodes[1].p.role, "hermes-chat.bg-fold", "first group folded")
	assert_eq(nodes[2].p.role, "omp.user", "human message stays a normal user card")
	assert_eq(nodes[3].p.role, "hermes-chat.bg-fold", "second group folded")
	print("PASS: Test 4 - human user message breaks the group")
end

-- Test 6: Live incoming background-job turn stays unfolded while running, then joins group on turn_complete.
do
	local state, cx = new_state()
	harness.emit_bridge({
		type = "snapshot",
		profile = "default",
		label = "Hermes",
		running = true,
		turns = {
			make_bg_turn("u1", "Background process finished: a", 22, 10, false),
			make_work_turn("a1", 1, 22, 10, nil),
			make_bg_turn("u2", "Background process finished: b", 22, 11, false),
			make_work_turn("a2", 2, 22, 11, nil),
			make_bg_turn("u3", "Background process finished: live-c", 22, 12, false),
		},
	})
	-- Open the settled group before live turn completes to verify open state survives!
	block_def.event(state, { ev = "toggle", key = "bg-fold-u1", collapsed = false }, cx)
	local view_live = block_def.view(state, cx)
	assert_eq(#view_live.main.c, 2, "settled group + unfolded live trailing bg notice")
	assert_eq(view_live.main.c[1].p.role, "hermes-chat.bg-fold", "settled 2 jobs folded")
	assert_eq(view_live.main.c[1].p.collapsed, false, "settled group stays expanded")
	assert_eq(view_live.main.c[2].p.role, "hermes-chat.notice", "active running bg job stays unfolded")

	-- Simulate a live tool + silent turn_complete -> u3 + work fold into bg-fold-u1
	harness.emit_bridge({ type = "tool_event", id = "t1", name = "terminal", target = "ls", status = "done" })
	harness.emit_bridge({ type = "turn_complete", text = "", silent = true })
	local view_done = block_def.view(state, cx)
	assert_eq(#view_done.main.c, 1, "completed live bg turn joins existing group")
	assert_eq(view_done.main.c[1].p.key, "bg-fold-u1", "same stable key")
	assert_eq(view_done.main.c[1].p.collapsed, false, "expanded state preserved when live job joins group")
	assert_eq(string.find(head_to_text(view_done.main.c[1].p.head), "3 background jobs", 1, true) ~= nil, true, "count incremented to 3")
	print("PASS: Test 6 - live bg job stays unfolded while running, then joins group preserving expand state")
end

-- Test 7: /status slash_result clears running/pending_user, renders expanded card, survives snapshot, and dismisses.
do
	local state, cx = new_state()
	harness.emit_bridge({
		type = "snapshot",
		profile = "default",
		label = "Hermes",
		running = false,
		turns = { make_user_turn("u1", "hello", 22, 00) },
	})
	block_def.event(state, { ev = "send", text = "/status" }, cx)
	assert_eq(state.running, false, "slash command does not invent a running turn")
	assert_eq(state.queued_msgs[1].text, "/status", "pending command visible")

	harness.emit_bridge({
		type = "slash_result", request_id = "1",
		command = "/status",
		output = "**Model:** `gpt-6.3-astra`",
		ok = true,
	})
	assert_eq(state.running, false, "slash_result clears optimistic running")
	assert_eq(state.pending_user, nil, "slash_result clears pending_user")

	local view = block_def.view(state, cx)
	assert_eq(#view.main.c, 2, "user turn + slash output card")
	assert_eq(view.main.c[2].p.role, "hermes-chat.slash-output", "slash output card role")
	assert_eq(view.main.c[2].p.head, "/status", "slash output card head")
	assert_eq(view.main.c[2].p.collapsed, false, "slash output card expanded by default")

	-- Survives a background snapshot refresh
	harness.emit_bridge({
		type = "snapshot",
		profile = "default",
		label = "Hermes",
		running = false,
		turns = { make_user_turn("u1", "hello", 22, 00) },
	})
	local view2 = block_def.view(state, cx)
	assert_eq(#view2.main.c, 2, "slash output card persists across snapshot refresh")

	-- Dismiss button removes it
	local slash_id = state.slash_outputs[1].id
	block_def.event(state, { ev = "action", act = "dismiss_slash", value = slash_id }, cx)
	local view3 = block_def.view(state, cx)
	assert_eq(#view3.main.c, 1, "dismiss_slash removes slash output card")
	print("PASS: Test 7 - /status slash_result renders cleanly, persists across snapshot, and dismisses")
end

do
	local state, cx = new_state()
	local emit = harness.emit_bridge
	emit({ type = "snapshot", session_id = "dm", running = true, generation = 7,
		turns = { make_user_turn("u1", "question", 10, 48) },
		pending_queue = { { id = "phone", status = "steered", text = "omarcy" } } })
	local frames = harness.get_frames()
	local before = #frames
	emit({ type = "turn_complete", text = "Omarchy reply" })
	local settled = block_def.view(state, cx).main.c
	assert_eq(settled[#settled].p.chatPart, "reply", "steer receipt must not follow the answer")
	emit({ type = "snapshot", session_id = "dm", running = false, hidden = 21, pending_queue = {},
		turns = { make_work_turn("later", 1, 11, 27, "later reply") } })
	local page = block_def.view(state, cx).main.c
	assert_eq(page[#page].p.key, "t-later-r-2", "expired steer must not float below newer history")
	emit({ type = "history", hidden = 0, turns = {
		make_user_turn("hex", "Hex dictation", 10, 49),
		make_user_turn("correction", "omarcy", 10, 51),
		make_work_turn("answer", 0, 10, 51, "Omarchy reply"),
	} })
	local full = block_def.view(state, cx).main.c
	assert_eq(#full, 5, "one prompt per steer, no archived receipt")
	assert_eq(full[2].c[1].p.text, "omarcy", "correction in history")
	assert_eq(full[3].c[1].p.text, "Omarchy reply", "persisted answer follows correction")
	emit({ type = "turn_start", generation = 8, user_text = "phone" })
	emit({ type = "turn_complete", text = "next answer" })
	assert_eq(#frames, before, "passive updates must not force a reader to the bottom")
	emit({ type = "snapshot", session_id = "dm", running = true, generation = 9, turns = {},
		pending_queue = { { id = "remote", status = "steered", text = "update" } } })
	emit({ type = "snapshot", session_id = "dm", running = false, pending_queue = {},
		turns = { make_work_turn("a", 0, 11, 30, "saved") } })
	assert_eq(#block_def.view(state, cx).main.c, 1, "missed completion leaves no dismiss row")
	emit({ type = "turn_start", generation = 10, user_text = "busy" })
	block_def.event(state, { ev = "send", text = "late" }, cx)
	emit({ type = "turn_complete", text = "finished" })
	emit({ type = "submitted", request_id = "1", status = "steered", generation = 10 })
	assert_eq(#state.queued_msgs, 0, "late confirmation cannot resurrect a finished steer")
	block_def.event(state, { ev = "send", text = "done" }, cx)
	emit({ type = "submitted", request_id = "2", status = "terminal" })
	emit({ type = "snapshot", session_id = "dm", running = false, turns = {
		make_work_turn("refreshed", 0, 11, 35, "done"),
	} })
	assert_eq(state.notice_msg, nil, "refresh receipt expires when history arrives")
	print("PASS: phone steers, pagination, passive scroll and missed completion")
end

do
	local state, cx = new_state()
	harness.emit_bridge({type = "snapshot", session_id = "compress", binding = "b", generation = 4, running = false, turns = {}})
	local function send(text: string)
		block_def.event(state, { ev = "send", text = text }, cx)
	end
	send("/compress here 2")
	local rid = tostring(state.next_queue_id)
	send("first")
	assert_eq(harness.get_sent()[#harness.get_sent()], "send:first:queue", "queue before compression receipt")
	harness.emit_bridge({type="submitted", request_id=rid, status="started", admission_id="comp"})
	harness.emit_bridge({type="turn_start", generation=5, admission_id="comp", user_text="/compress here 2"})
	send("second")
	assert_eq(harness.get_sent()[#harness.get_sent()], "send:second:queue", "queue during compression")
	harness.emit_bridge({type="slash_result", request_id=rid, command="/compress here 2", ok=true, output="done"})
	send("ordinary")
	assert_eq(harness.get_sent()[#harness.get_sent()], "send:ordinary", "normal steering returns")
	print("PASS: Enter queues before and during compression, then restores steering")
end

-- /q shortcut: busy sends body as queued FIFO (never steer), idle body literal, empty stays draft, recovery keeps intent.
do
	local state, cx = new_state()
	harness.emit_bridge({
		type = "snapshot", session_id = "q", binding = "b", generation = 4,
		running = true, turns = {},
	})
	local function send(text: string)
		block_def.event(state, { ev = "send", text = text }, cx)
	end
	local function sent_count()
		return #harness.get_sent()
	end

	local n = sent_count()
	send("steer now")
	assert_eq(sent_count(), n + 1, "plain Enter sends")
	assert_eq(harness.get_sent()[#harness.get_sent()], "send:steer now", "plain Enter stays a steer")
	assert_eq(state.queued_msgs[#state.queued_msgs].queue, nil, "plain Enter has no queue intent")

	n = sent_count()
	send("/q queued later")
	assert_eq(sent_count(), n + 1, "busy /q sends")
	assert_eq(harness.get_sent()[#harness.get_sent()], "send:queued later:queue", "busy /q sends body with queue flag")
	assert_eq(state.queued_msgs[#state.queued_msgs].text, "queued later", "queued body stripped of shortcut")

	n = sent_count()
	send("/Q\nline one\nline two")
	assert_eq(harness.get_sent()[#harness.get_sent()], "send:line one\nline two:queue", "multiline body preserved")
	assert_eq(state.queued_msgs[#state.queued_msgs].text, "line one\nline two", "multiline queued text")

	for _, ordinary in { "/quit now", "/query foo", "/qfoo" } do
		n = sent_count()
		send(ordinary)
		assert_eq(harness.get_sent()[#harness.get_sent()], "send:" .. ordinary, ordinary .. " is not captured by /q")
	end

	state.draft = "/q"
	state.cursor = 2
	n = sent_count()
	block_def.event(state, { ev = "send" }, cx)
	assert_eq(sent_count(), n, "empty /q does not send")
	assert_eq(state.draft, "/q", "empty /q stays editable")
	local composer = block_def.view(state, cx).dock.c[#block_def.view(state, cx).dock.c]
	local hint = false
	for _, child in composer.c do
		if child.p.role == "hermes-chat.queue-hint" then hint = true end
	end
	assert(hint, "empty /q shows a composer hint")

	n = sent_count()
	send("/q retry queued")
	local qid = state.queued_msgs[#state.queued_msgs].id
	harness.emit_bridge({ type = "submit_error", request_id = qid, uncertain = true, message = "Delivery unknown." })
	assert_eq(state.queued_msgs[#state.queued_msgs].status, "unknown", "queued failure visible")
	block_def.event(state, { ev = "action", act = "restore", value = qid }, cx)
	assert_eq(state.draft, "/q retry queued", "restored draft retains queue intent")

	harness.emit_bridge({
		type = "snapshot", session_id = "q", binding = "b", generation = 4,
		running = false, turns = {},
	})
	n = sent_count()
	send("/q idle body")
	assert_eq(harness.get_sent()[#harness.get_sent()], "send:idle body:queue", "idle /q sends body for normal admission")
	print("PASS: /q queue shortcut parsing, busy routing, empty draft, recovery and idle")
end

print("ALL LUAU FOLD & SLASH TESTS PASSED")

do
	local state, cx = new_state()
	local function emit(message: any)
		harness.emit_bridge(message)
	end
	local function send(text: string)
		block_def.event(state, { ev = "send", text = text }, cx)
	end
	local function action(act: string, value: string)
		block_def.event(state, { ev = "action", act = act, value = value }, cx)
	end
	emit({ type = "snapshot", session_id = "s", generation = 4, binding = "b", running = false, turns = {} })
	send("question")
	emit({ type = "submitted", request_id = "1", status = "queued", admission_id = "a" })
	emit({ type = "turn_start", generation = 5, admission_id = "a" })
	assert_eq(state.pending_user, "question", "owner starts without echoing user text")
	emit({ type = "delta", text = "partial" })
	emit({ type = "tool_event", id = "call", name = "read", status = "running" })
	emit({ type = "tool_event", id = "call", name = "read", status = "done" })
	send("same")
	send("same")
	emit({ type = "pending_queue", items = {} })
	emit({ type = "submitted", request_id = "3", status = "steered", generation = 5 })
	emit({ type = "submit_error", request_id = "2", message = "refused" })
	assert_eq(state.live_text, "partial", "failed follow-up preserved stream")
	assert_eq(#state.live_tools, 1, "tool completion updates one call")
	assert_eq(state.live_tools[1].status, "done", "tool settled")
	assert_eq(state.queued_msgs[1].id, "3", "same text receipts remain distinct")
	assert_eq(state.queued_msgs[2].status, "failed", "failure by request")
	local view = block_def.view(state, cx)
	assert(view.dock and view.main, "stream and recovery render")
	local accepted, failed = false, false
	for _, card in view.main.c do
		if card.p.key == "live-q-1-3" then
			assert_eq(#card.c, 1, "no accepted steer header")
			assert_eq(card.c[1].p.text, "same", "preserve steer text")
			accepted = true
		elseif card.p.key == "live-q-2-2" then
			assert_eq(card.c[1].p.role, "hermes-chat.steer-head", "retain failure controls")
			failed = true
		end
	end
	assert(accepted and failed, "both prompts remain visible")
	emit({ type = "turn_complete", text = "final" })
	emit({ type = "history", hidden = 0, turns = { make_user_turn("old", "earlier", 11, 20) } })
	assert_eq(state.turns[1].id, "old", "prepend history")
	assert_eq(state.turns[#state.turns].parts[2].text, "final", "retain final, not partial")
	assert_eq(state.turns[#state.turns - 1].text, "same", "accepted correction precedes answer until sync")
	action("restore", "2")
	assert_eq(state.draft, "same", "failed text recoverable")
	action("profile", "other")
	assert_eq(state.profile, "default", "draft cannot cross profiles")
	send("again")
	emit({ type = "conn", state = "reconnecting" })
	send("offline")
	assert_eq(state.draft, "offline", "offline draft retained")
	emit({ type = "snapshot", session_id = "s", binding = "new", pending_queue = {}, turns = {} })
	assert_eq(state.queued_msgs[1].status, "unknown", "no resend on reconnect")
	action("discard", "4")
	block_def.key(state, { name = "c", ctrl = true }, cx)
	action("profile", "other")
	assert_eq(state.profile, "other", "switch profile")
	assert_eq(#state.history, 0, "old recall cleared")
	assert_eq(#state.slash_outputs, 0, "old outputs cleared")
	emit({ type = "snapshot", profile = "default", turns = { make_user_turn("old", "foreign", 1, 0) } })
	assert_eq(#state.turns, 0, "foreign snapshot ignored")
	print("PASS: native block stream, tool, steer, recovery, history, reconnect and profile isolation")
end

do
	local state, cx = new_state()
	harness.emit_bridge({ type = "snapshot", session_id = "s", turns = {}, running = false })
	local function editor()
		local dock = block_def.view(state, cx).dock
		local composer = dock.c[#dock.c]
		local bar = composer.c[#composer.c]
		for _, node in bar.c do
			assert(node.p.label ~= "Refresh", "history sync needs no button")
			for _, child in node.c do
				assert(child.k ~= "icon" or child.p.name ~= "image", "paste stays on keyboard")
			end
		end
		return composer.c[#composer.c - 1].p
	end
	assert_eq(editor().cursor, 0, "start of empty draft")
	assert_eq(editor().placeholder, nil, "blank composer")
	block_def.key(state, { name = "a", text = "a" }, cx)
	block_def.event(state, { ev = "edit", from = 1, to = 1, text = "bc", cursor = 3, len = 1 }, cx)
	assert_eq(editor().text, "abc", "typing appends in order")
	assert_eq(editor().cursor, 3, "caret follows typed text")
	block_def.key(state, { name = "home" }, cx)
	block_def.key(state, { name = "x", text = "x" }, cx)
	assert_eq(editor().text, "xabc", "Home starts at the first character")
	print("PASS: empty composer, typing order, caret and toolbar")
end

do
	local state, cx = new_state()
	local profiles = { { id = "default", label = "Hermes" }, { id = "work", label = "Work" } }
	local function composer()
		local dock = block_def.view(state, cx).dock
		return dock.c[#dock.c]
	end
	harness.emit_bridge({ type = "snapshot", profile = "default", profiles = profiles, turns = {} })
	local box = composer()
	local action = nil
	for _, node in box.c[#box.c].c do
		for _, child in node.c do
			assert(child.p.text ~= "Hermes", "no profile text in toolbar")
		end
		if node.p.key == "profile" then action = node.p.actions.click end
	end
	block_def.event(state, { ev = "action", act = action }, cx)
	assert_eq(state.active_picker, "profile", "color switch opens picker")
	block_def.event(state, { ev = "action", act = "profile", value = "work" }, cx)
	harness.emit_bridge({ type = "snapshot", profile = "work", profiles = profiles, turns = {} })
	assert(composer().p.tone ~= box.p.tone, "profile switch changes the chat box tint")
	print("PASS: profile tint and picker without toolbar label")
end
