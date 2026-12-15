--!strict
-- Tern editor cursors count UTF-16 code units. Luau string operations use byte indices.
local function width(cp: number): number
	return if cp > 0xFFFF then 2 else 1
end

local function length(text: string): number
	local n = 0
	for _, cp in utf8.codes(text) do n += width(cp) end
	return n
end

local function previous(text: string, cursor: number): number
	local pos, prev = 0, 0
	for _, cp in utf8.codes(text) do
		if pos >= cursor then break end
		prev = pos
		pos += width(cp)
	end
	return prev
end

local function following(text: string, cursor: number): number
	local pos = 0
	for _, cp in utf8.codes(text) do
		pos += width(cp)
		if pos > cursor then break end
	end
	return pos
end

-- Find both ends in one traversal, clamping to character boundaries and the end of the draft.
local function splice(text: string, from: number, to: number, insert: string): (string, number)
	if from > to then from, to = to, from end
	local start: number? = nil
	local stop = #text + 1
	local pos = 0
	for byte, cp in utf8.codes(text) do
		if not start and pos >= from then
			start, from = byte, pos
		end
		if pos >= to then
			stop = byte
			break
		end
		pos += width(cp)
	end
	if not start then return text .. insert, pos + length(insert) end
	return string.sub(text, 1, start - 1) .. insert .. string.sub(text, stop), from + length(insert)
end

return { length = length, previous = previous, following = following, splice = splice }
