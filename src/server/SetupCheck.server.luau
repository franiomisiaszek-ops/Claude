--!strict
--[[
	SetupCheck (server) - Phase 0 self-test. Runs only inside Roblox Studio.

	When you press Play it checks:
	  1. Rojo sync works: this script exists in Studio and runs.
	  2. Shared code is reachable: it loads ReplicatedStorage > Shared > Version.
	  3. ProfileStore loads.
	  4. DataStores work: it writes one test value. That needs the place to be published
	     AND "Enable Studio Access to API Services" to be on.

	It prints a PASS/FAIL report in the Output window and shares the DataStore result
	with the client script, which shows it on screen. Replaced in Phase 1.
]]

local DataStoreService = game:GetService("DataStoreService")
local ReplicatedStorage = game:GetService("ReplicatedStorage")
local RunService = game:GetService("RunService")

if not RunService:IsStudio() then
	return
end

local LINE = string.rep("=", 64)
local TEST_STORE_NAME = "AuraRush_SetupCheck"

-- The client reads this attribute to show the result on screen.
ReplicatedStorage:SetAttribute("SetupCheck_DataStore", "Checking")

local function pass(text: string)
	print("[PASS] " .. text)
end

local function fail(text: string)
	warn("[FAIL] " .. text)
end

local Version = require(ReplicatedStorage:WaitForChild("Shared"):WaitForChild("Version"))
local profileStoreOk, profileStoreError = pcall(function()
	require(script.Parent:WaitForChild("Vendor"):WaitForChild("ProfileStore"))
end)

-- Writes one value to a test DataStore and turns the result into a state name.
local function testDataStore(): (string, string?)
	local ok, err = pcall(function()
		DataStoreService:GetDataStore(TEST_STORE_NAME):SetAsync("ping", os.time())
	end)
	if ok then
		return "Access", nil
	end
	local message = tostring(err)
	if string.find(message, "must publish", 1, true) then
		return "NotPublished", message
	elseif string.find(message, "StudioAccessToApisNotAllowed", 1, true) or string.find(message, "403", 1, true) then
		return "NoAccess", message
	elseif string.find(message, "ConnectFail", 1, true) then
		return "NoInternet", message
	end
	return "Error", message
end

local state, errorMessage = testDataStore()

print(LINE)
print(`AURA RUSH SETUP CHECK  (build {Version.Build}, phase {Version.Phase})`)
pass("Rojo sync: the server script from VS Code is running in Studio")
pass("Shared code: ReplicatedStorage > Shared > Version loaded")

if profileStoreOk then
	pass("ProfileStore: module loaded")
else
	fail(`ProfileStore: failed to load - {tostring(profileStoreError)}`)
end

if state == "Access" then
	pass("DataStores: Studio can save player data")
elseif state == "NotPublished" then
	fail("DataStores: this place is not published yet.")
	warn("       Fix: File > Publish to Roblox (GUIDE.md Steps 0.25-0.26), then press Play again.")
elseif state == "NoAccess" then
	fail("DataStores: Studio is NOT allowed to save data.")
	warn("       Fix: File > Game Settings (or Experience Settings) > Security > turn ON")
	warn("            'Enable Studio Access to API Services', click Save, press Play again.")
elseif state == "NoInternet" then
	fail("DataStores: Studio has no internet connection. Check your network and try again.")
else
	fail("DataStores: unexpected error. Send this whole line to Claude:")
	warn(`       {errorMessage}`)
end
print(LINE)

ReplicatedStorage:SetAttribute("SetupCheck_DataStore", state)
