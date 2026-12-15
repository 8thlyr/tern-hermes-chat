--!strict
-- Only an explicit SSH alias matching the active remote host permits uploads.
local KIND = "hermes-chat.chat"
local active: { [string]: boolean } = {}

local function gateway(): (string?, string?)
	local alias = tern.getenv("HERMES_CHAT_GATEWAY_HOST")
	if not alias or alias == "" then return nil, nil end
	if #alias > 255 or not string.match(alias, "^%w[%w_.%-]*$") then
		return nil, "HERMES_CHAT_GATEWAY_HOST is not a valid SSH alias."
	end
	return alias, nil
end

local function matches(host: ManagedHost, alias: string): boolean
	return host.name == alias or host.address == alias
end

local function open_here(cx: WindowCx)
	for _, pane in cx.session:panes() do
		if pane.block == KIND then
			cx.layout:focus(pane.pane)
			return
		end
	end
	if not cx:new_block(KIND, nil, "beside", { ratio = 0.42 }) then
		local name = cx.hosts:current().name
		cx:toast("error", "Could not open Hermes Chat on " .. name, "Check `tern plugin list` on " .. name .. ".")
	end
end

local function open_hermes(cx: WindowCx)
	local alias, err = gateway()
	if err then
		cx:toast("error", err)
		return
	end
	if not alias or matches(cx.hosts:current(), alias) then
		open_here(cx)
		return
	end
	for _, host in cx.hosts:list() do
		if not matches(host, alias) then continue end
		if host.state ~= "connected" then
			cx:toast("error", "Not connected to " .. host.name, "Its state is " .. host.state .. ".")
			return
		end
		local target = host.id
		cx.hosts:switch(target)
		tern.timer(150, function(later: WindowCx?)
			if later and later.hosts:current().id == target then open_here(later) end
		end)
		return
	end
	cx:toast("error", "No " .. alias .. " host in this window", "Add it under Settings › Hosts.")
end

local function focused_chat(cx: WindowCx): number?
	local focused = cx.session:focused()
	for _, pane in cx.session:panes() do
		if pane.pane == focused and pane.block == KIND then return focused end
	end
	return nil
end

local function target(host: ManagedHost): (string?, string?)
	if host.kind == "local" then return "", nil end
	local alias, err = gateway()
	if not alias then
		return nil, err or "Set HERMES_CHAT_GATEWAY_HOST to upload clipboard images to " .. host.name .. "."
	end
	if not matches(host, alias) then
		return nil, "HERMES_CHAT_GATEWAY_HOST does not match " .. host.name .. "."
	end
	return alias, nil
end

local function result(res: ProcessResult): (string, string?)
	if res.timed_out then return "error", "Clipboard capture timed out." end
	local ok, reply = pcall(tern.json.decode, res.stdout or "")
	if not ok or type(reply) ~= "table" then return "error", "Could not read the clipboard response." end
	if res.status ~= 0 or reply.status == "error" then
		return "error", reply.message or "Clipboard image capture failed."
	end
	return reply.status, nil
end

local function paste(cx: WindowCx, force_image: boolean): boolean
	local pane = focused_chat(cx)
	if not pane then return false end
	local host = cx.hosts:current()
	local remote, err = target(host)
	if err and force_image then
		cx:toast("error", err)
		return true
	end
	-- A text-only probe lets ordinary paste work when SSH uploads are disabled.
	local mode = if force_image then "image" elseif remote then "paste" else "text"
	local key = tostring(host.id) .. ":" .. tostring(pane)
	if active[key] then return true end
	active[key] = true
	local argv = { "python3", "-B", tern.plugin.dir .. "/bridge/chat_clipboard.py", tostring(pane), mode, remote or "" }
	local ok = pcall(function()
		tern.process.run(argv, { timeout_ms = 30000 }, function(res: ProcessResult, later: WindowCx?)
			active[key] = nil
			if not later or later.hosts:current().id ~= host.id or focused_chat(later) ~= pane then return end
			local status, message = result(res)
			if status == "attached" then return end
			if status == "no_text" and err then
				later:toast("error", err)
				return
			end
			if message then later:toast("error", message) end
			if not force_image then
				later:command("paste") -- Tern's built-in command bypasses overrides.
			elseif status == "no_image" then
				later:toast("info", "No image in clipboard", "Copy a screenshot or image first.")
			end
		end)
	end)
	if not ok then
		active[key] = nil
		cx:toast("error", "Could not start the clipboard helper.")
	end
	return ok
end

tern.override("paste", function(cx: WindowCx): boolean
	return paste(cx, false)
end)
tern.command({ id = "open", title = "Open Hermes", icon = "agent", run = open_hermes })
tern.command({
	id = "paste_image", title = "Paste Clipboard Image to Hermes", icon = "image", keys = { "ctrl+alt+v" },
	run = function(cx: WindowCx) paste(cx, true) end,
})
