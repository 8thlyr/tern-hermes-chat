--!strict
-- Leave empty for the current host. Remote image upload requires an explicit SSH alias.

local KIND = "hermes-chat.chat"
local GATEWAY_HOST: string = ""
assert(GATEWAY_HOST == "" or string.match(GATEWAY_HOST, "^[%w][%w_.%-]*$"), "Invalid gateway host")
local BLOCK_RATIO = 0.42

local function has_kind(cx: WindowCx): boolean
	for _, t in cx.session:block_types() do
		if t.kind == KIND then
			return true
		end
	end
	return false
end

local function open_here(cx: WindowCx)
	if cx:new_block(KIND, nil, "beside", { ratio = BLOCK_RATIO }) ~= nil then
		return
	end
	local host = cx.hosts:current()
	cx:toast(
		"error",
		"Hermes Chat is not loaded on " .. host.name,
		if has_kind(cx) then "Tern refused the block." else "Run `tern plugin list` on " .. host.name .. "; hermes-chat must be ready there."
	)
end

local function open_hermes(cx: WindowCx)
	for _, pane in cx.session:panes() do
		if pane.block == KIND then
			cx.layout:focus(pane.pane)
			return
		end
	end
	local current = cx.hosts:current()
	if GATEWAY_HOST == "" or current.name == GATEWAY_HOST or current.address == GATEWAY_HOST then
		open_here(cx)
		return
	end
	for _, h in cx.hosts:list() do
		if h.name == GATEWAY_HOST or h.address == GATEWAY_HOST then
			if h.state ~= "connected" then
				cx:toast("error", "Not connected to " .. h.name, "Its state is " .. h.state .. ".")
				return
			end
			cx.hosts:switch(h.id)
			tern.timer(150, function(later: WindowCx?)
				if later then
					open_here(later)
				end
			end)
			return
		end
	end
	cx:toast("error", "No " .. GATEWAY_HOST .. " host in this window", "Add it under Settings › Hosts.")
end

local function is_hermes_focused(cx: WindowCx): boolean
	local focused = cx.session:focused()
	if focused == nil then
		return false
	end
	for _, pane in cx.session:panes() do
		if pane.pane == focused and pane.block == KIND then
			return true
		end
	end
	return false
end

local function clipboard_image_script(prefer_text: boolean, pane: number): string
	local skip_if_text = if prefer_text
		then 'if printf "%s\\n" "$TYPES" | grep -qiE "^text/plain"; then echo "NO_IMAGE"; exit 0; fi; '
		else ""
	return 'umask 077; set -o pipefail; WD="${WAYLAND_DISPLAY:-$(ls /run/user/$(id -u) 2>/dev/null | grep -m1 "^wayland-[0-9]$")}"; '
		.. 'if [ -z "$WD" ]; then echo "NO_IMAGE"; exit 0; fi; '
		.. 'TYPES="$(WAYLAND_DISPLAY="$WD" wl-paste --list-types 2>/dev/null || true)"; '
		.. skip_if_text
		.. 'MIME=""; EXT=""; '
		.. 'for cand in image/png:png image/jpeg:jpg image/webp:webp image/gif:gif; do '
		.. '  m="${cand%%:*}"; e="${cand##*:}"; '
		.. '  if printf "%s\\n" "$TYPES" | grep -qix "$m"; then MIME="$m"; EXT="$e"; break; fi; '
		.. 'done; '
		.. 'if [ -z "$MIME" ]; then echo "NO_IMAGE"; exit 0; fi; '
		.. 'NAME="clip-$(date +%s%N)-$$.$EXT"; '
		.. 'if [ -z "' .. GATEWAY_HOST .. '" ] || [ "$(hostname -s)" = "' .. GATEWAY_HOST .. '" ]; then '
		.. '  mkdir -p "$HOME/.cache/tern/hermes-clip/' .. tostring(pane) .. '"; '
		.. '  WAYLAND_DISPLAY="$WD" wl-paste --type "$MIME" > "$HOME/.cache/tern/hermes-clip/' .. tostring(pane) .. '/.$NAME" && mv "$HOME/.cache/tern/hermes-clip/' .. tostring(pane) .. '/.$NAME" "$HOME/.cache/tern/hermes-clip/' .. tostring(pane) .. '/$NAME" && echo "ATTACHED:$NAME"; '
		.. 'else '
		.. '  WAYLAND_DISPLAY="$WD" wl-paste --type "$MIME" | ssh -o BatchMode=yes -o ConnectTimeout=3 ' .. GATEWAY_HOST .. ' "umask 077; mkdir -p ~/.cache/tern/hermes-clip/' .. tostring(pane) .. ' && cat > ~/.cache/tern/hermes-clip/' .. tostring(pane) .. '/.$NAME && mv ~/.cache/tern/hermes-clip/' .. tostring(pane) .. '/.$NAME ~/.cache/tern/hermes-clip/' .. tostring(pane) .. '/$NAME" && echo "ATTACHED:$NAME"; '
		.. 'fi'
end

local function paste_clipboard_image(cx: WindowCx)
	local pane = cx.session:focused()
	if not pane or not is_hermes_focused(cx) then return end
	local host = cx.hosts:current()
	if GATEWAY_HOST ~= "" and host.name ~= GATEWAY_HOST and host.address ~= GATEWAY_HOST then return end
	tern.process.run({ "bash", "-lc", clipboard_image_script(false, pane) }, function(res: ProcessResult, later: WindowCx?)
		local out = res.stdout or ""
		if string.find(out, "ATTACHED:", 1, true) ~= nil then
			return
		end
		if later then
			later:toast("info", "No image in clipboard", "Copy a screenshot or image first, then press Ctrl+Shift+V or Ctrl+Alt+V.")
		end
	end)
end

-- When Hermes Chat is focused and the user presses Ctrl+Shift+V (Tern's paste command),
-- attach clipboard images directly; fall back to Tern's normal text paste otherwise.
tern.override("paste", function(cx: WindowCx): boolean?
	local pane = cx.session:focused()
	if not pane or not is_hermes_focused(cx) then
		return false
	end
	local host = cx.hosts:current()
	if GATEWAY_HOST ~= "" and host.name ~= GATEWAY_HOST and host.address ~= GATEWAY_HOST then return false end
	tern.process.run({ "bash", "-lc", clipboard_image_script(true, pane) }, function(res: ProcessResult, later: WindowCx?)
		local out = res.stdout or ""
		if string.find(out, "ATTACHED:", 1, true) ~= nil then
			return
		end
		if later and later.session:focused() == pane then
			later:command("paste")
		end
	end)
	return true
end)

tern.command({ id = "open", title = "Open Hermes", icon = "agent", run = open_hermes })
tern.command({
	id = "paste_image",
	title = "Paste Clipboard Image to Hermes",
	icon = "image",
	keys = { "ctrl+alt+v" },
	run = paste_clipboard_image,
})
