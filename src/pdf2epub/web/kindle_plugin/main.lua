--[[--
Library sync wake-up, installed by the PDF to EPUB app on the computer.

While the Kindle sleeps, this wakes it every few hours (KOReader's own wake-up scheduler, the one AutoSuspend uses),
leaving the screen as it is. It makes sure Wi-Fi is on and keeps the Kindle from going back to sleep for up to a
few minutes, so the app can reach it over SSH and sync the book library. When the app is done it leaves
/tmp/library-sync-done; then (or when the time is up) the next wake-up is scheduled and the Kindle sleeps again.

Settings come from librarysync.conf next to this file (written by the app). A short log is kept in
/mnt/us/koreader/librarysync.log. Removing this folder removes the plugin.
--]]--

local Device = require("device")
local logger = require("logger")

if not (Device.isKindle and Device:isKindle()) then
    return { disabled = true, }
end

local UIManager = require("ui/uimanager")
local WidgetContainer = require("ui/widget/container/widgetcontainer")

local PLUGIN_DIR = "/mnt/us/koreader/plugins/librarysync.koplugin"
local LOG = "/mnt/us/koreader/librarysync.log"
local DONE = "/tmp/library-sync-done"

local function readConf()
    local conf = { interval_minutes = 180, window_seconds = 180, }
    local f = io.open(PLUGIN_DIR .. "/librarysync.conf", "r")
    if f then
        for line in f:lines() do
            local key, value = line:match("^%s*([%w_]+)%s*=%s*(%d+)")
            if key and conf[key] ~= nil then
                conf[key] = tonumber(value)
            end
        end
        f:close()
    end
    return conf
end

local function note(message)
    pcall(function()
        local size = 0
        local f = io.open(LOG, "r")
        if f then
            size = f:seek("end") or 0
            f:close()
        end
        f = io.open(LOG, size > 65536 and "w" or "a")
        if f then
            f:write(os.date("%Y-%m-%d %H:%M:%S "), message, "\n")
            f:close()
        end
    end)
    logger.info("LibrarySync:", message)
end

local function exists(path)
    local f = io.open(path, "r")
    if f then
        f:close()
        return true
    end
    return false
end

local function lipcGet(service, property)
    local p = io.popen("lipc-get-prop " .. service .. " " .. property .. " 2>/dev/null")
    if not p then return nil end
    local out = p:read("*a") or ""
    p:close()
    return (out:gsub("%s+$", ""))
end

local function deferSuspend(seconds)
    -- powerd only accepts this while it is getting ready to suspend; otherwise it says "invalid state", harmlessly.
    os.execute("lipc-set-prop -i com.lab126.powerd deferSuspend " .. seconds .. " >/dev/null 2>&1")
end

-- Module state, shared by the file manager's and the reader's copy of the plugin: one wake-up at a time.
local window = nil
local wake -- the scheduled task (one function, so it can be found and removed again)

local function scheduleNext()
    if not Device.wakeup_mgr then return end
    Device.wakeup_mgr:removeTasks(nil, wake)
    local conf = readConf()
    if conf.interval_minutes > 0 then
        Device.wakeup_mgr:addTask(conf.interval_minutes * 60, wake)
    end
end

local function finish(reason)
    if not window then return end
    window = nil
    note("back to sleep: " .. reason)
    -- Nothing else to do: powerd suspends the Kindle as soon as nobody defers it any more. The next wake-up was
    -- scheduled when this one began, so the chain survives even if the Kindle fell asleep early.
end

local function tick()
    if not window then return end
    local ok, err = pcall(function()
        if lipcGet("com.lab126.powerd", "state") == "active" then
            window = nil -- woken by hand; onResume takes it from here
            note("woken by hand during the sync window")
            return
        end
        if exists(DONE) then
            return finish("synced")
        end
        if os.time() >= window.deadline then
            return finish("the computer did not sync in time")
        end
        if not window.connected and lipcGet("com.lab126.wifid", "cmState") == "CONNECTED" then
            window.connected = true
            note("Wi-Fi connected after " .. (os.time() - window.started) .. " s")
        end
        deferSuspend(20)
        UIManager:scheduleIn(5, tick)
    end)
    if not ok then
        window = nil
        note("error: " .. tostring(err))
    end
end

wake = function()
    local ok, err = pcall(function()
        local conf = readConf()
        -- The next wake-up first. Only add it: WakeupMgr removes this task itself once we return.
        if Device.wakeup_mgr and conf.interval_minutes > 0 then
            Device.wakeup_mgr:addTask(conf.interval_minutes * 60, wake)
        end
        os.remove(DONE)
        window = { started = os.time(), deadline = os.time() + conf.window_seconds, connected = false, }
        local cm = lipcGet("com.lab126.wifid", "cmState")
        note("woke up to sync (Wi-Fi " .. tostring(cm) .. ")")
        if cm == "CONNECTED" then
            window.connected = true
        elseif lipcGet("com.lab126.cmd", "wirelessEnable") ~= "1" then
            os.execute("lipc-set-prop com.lab126.cmd wirelessEnable 1 >/dev/null 2>&1")
        end
        deferSuspend(20)
        UIManager:scheduleIn(5, tick)
    end)
    if not ok then
        window = nil
        note("error: " .. tostring(err))
    end
end

local LibrarySync = WidgetContainer:extend{
    name = "librarysync",
    is_doc_only = false,
}

function LibrarySync:onSuspend()
    local ok, err = pcall(scheduleNext)
    if not ok then note("could not schedule a wake-up: " .. tostring(err)) end
end

function LibrarySync:onResume()
    pcall(function()
        if Device.wakeup_mgr then
            Device.wakeup_mgr:removeTasks(nil, wake)
        end
    end)
    window = nil
end

return LibrarySync
