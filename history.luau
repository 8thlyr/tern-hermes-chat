--!strict
-- Entries point into the original transcript. A fold never copies its turns or
-- swallows a user prompt, an assistant reply, or an in-progress notification.
export type ImageRef = { path: string?, data_b64: string?, mime: string, name: string }
export type LinkRef = { href: string, label: string }
export type TurnPart = {
	kind: string, id: string?, name: string?, target: string?, status: string?, text: string?,
	images: { ImageRef }?, links: { LinkRef }?, at: number?, took: number?,
}
type NoticeItem = {
	id: string?, kind: string?, label: string?, detail: string?, status: string?,
	exit_code: number?, failed: boolean?, command: string?, output: string?,
}
export type SystemNotice = {
	kind: string, title: string, tone: string?, icon: string?, meta: string?,
	subtitle: string?, body: string?, items: { NoticeItem }?,
}
export type Turn = {
	id: string, role: string, ts: number?, took_ms: number?, text: string?, notice: SystemNotice?,
	images: { ImageRef }?, links: { LinkRef }?, parts: { TurnPart }?,
}
export type Group = {
	kind: "bg_group", key: string, first: number, last: number, noun: string,
	job_count: number, failed_count: number, tool_count: number, thought_count: number,
	first_ts: number?, last_ts: number?,
}
type Entry = Group | { kind: "single", turn: Turn }

local function trim(s: string): string
	return (string.gsub(s, "^%s*(.-)%s*$", "%1"))
end

local function is_relay(text: string): boolean
	local sender = string.match(text, "^Message from ([^:\r\n]+):")
	return sender ~= nil and trim(sender) ~= ""
end

local function cron(text: string): (string?, string)
	local header, rest = string.match(text, "^%[Cron delivery:%s*([^%]\r\n]+)%]%s*\r?\n?(.*)$")
	if not header or trim(header) == "" then return nil, text end
	return trim(header), trim(rest or "")
end

local function is_notice(turn: Turn): boolean
	if turn.role ~= "user" then return false end
	if turn.notice then return true end
	local text = turn.text or ""
	return is_relay(text) or cron(text) ~= nil
end

local function work_only(turn: Turn): boolean
	if turn.role ~= "assistant" or not turn.parts then return false end
	local work = false
	for _, part in turn.parts do
		if part.kind == "md" and ((part.text and #part.text > 0) or (part.images and #part.images > 0)) then
			return false
		end
		if part.kind == "tool" or (part.kind == "thinking" and part.text and #part.text > 0) then
			work = true
		end
	end
	return work
end

local function summarize(turns: { Turn }, first: number, last: number): Group
	local group: Group = {
		kind = "bg_group", key = "bg-fold-" .. turns[first].id, first = first, last = last,
		noun = "background jobs", job_count = 0, failed_count = 0, tool_count = 0, thought_count = 0,
	}
	local all_cron, all_relay = true, true
	for i = first, last do
		local turn = turns[i]
		local ts = turn.ts
		if ts and ts > 0 then
			group.first_ts = math.min(group.first_ts or ts, ts)
			group.last_ts = math.max(group.last_ts or ts, ts)
		end
		if turn.role == "assistant" and turn.parts then
			for _, part in turn.parts do
				if part.kind == "tool" then
					group.tool_count += 1
				elseif part.kind == "thinking" and part.text and #part.text > 0 then
					group.thought_count += 1
				end
			end
			continue
		end
		local notice = turn.notice
		local relay = if notice then notice.kind == "relay" else is_relay(turn.text or "")
		all_relay = all_relay and relay
		all_cron = all_cron and not relay and not notice
		local items = notice and notice.items
		local failures = 0
		if items and #items > 0 then
			group.job_count += #items
			for _, item in items do
				if item.failed then failures += 1 end
			end
		else
			group.job_count += 1
		end
		if failures == 0 and notice and notice.tone == "error" then failures = 1 end
		group.failed_count += failures
	end
	if all_cron then group.noun = "cron deliveries" end
	if all_relay then group.noun = "agent updates" end
	return group
end

local function groups(turns: { Turn }, running: boolean, has_pending_user: boolean): { Entry }
	local entries: { Entry } = {}
	local limit = #turns
	if running and not has_pending_user and limit > 0 and is_notice(turns[limit]) then
		limit -= 1
	end
	local i = 1
	while i <= #turns do
		local first = i
		local notices = 0
		while i <= limit do
			if is_notice(turns[i]) then
				notices += 1
			elseif notices == 0 or not work_only(turns[i]) then
				break
			end
			i += 1
		end
		if notices >= 2 then
			table.insert(entries, summarize(turns, first, i - 1))
		else
			if i == first then i += 1 end
			for j = first, i - 1 do
				table.insert(entries, { kind = "single", turn = turns[j] } :: Entry)
			end
		end
	end
	return entries
end

return { groups = groups, cron = cron, is_relay = is_relay }
