--!strict
-- Requests belong to this pane. Admissions belong to the gateway; never match by text.
export type Attachment = {
	id: string, path: string, mime: string, name: string, size: number, blob: string?,
}
export type Item = {
	id: string, text: string, status: string, admission: string?,
	attachments: { Attachment }?, generation: number?, queue: boolean?,
}

local function take(items: { Item }, id: string): Item?
	for i, item in items do
		if item.id == id then
			return table.remove(items, i)
		end
	end
	return nil
end

local function start(items: { Item }, admission: string?): Item?
	if not admission or admission == "" then return nil end
	for i, item in items do
		if item.admission == admission then
			return table.remove(items, i)
		end
	end
	return nil
end

local function disconnect(items: { Item })
	for _, item in items do
		if item.status == "sending" then item.status = "unknown" end
	end
end

local function reconcile(items: { Item }, pending: { any }, held: boolean): { Item }
	local result: { Item } = {}
	local byAdmission: { [string]: Item } = {}
	for _, item in items do
		if item.admission then
			byAdmission[item.admission] = item
		else
			table.insert(result, item)
		end
	end
	for _, row in pending do
		local aid = tostring(row.id or "")
		local item: Item = byAdmission[aid] or {
			id = "remote-" .. aid, admission = aid, text = tostring(row.text), status = "queued",
		}
		item.status = if held then "held" else tostring(row.status or "queued")
		table.insert(result, item)
	end
	return result
end

return { take = take, start = start, disconnect = disconnect, reconcile = reconcile }
