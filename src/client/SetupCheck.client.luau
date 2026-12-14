--!strict
--[[
	SetupCheck (client) - Phase 0 self-test. Runs only inside Roblox Studio.

	Shows a small panel at the top of the screen proving that:
	  - the client script from VS Code is running,
	  - your latest edit reached Studio (SYNC_TEST_MESSAGE below),
	  - DataStores are working (result sent by the server SetupCheck).
	Replaced in Phase 1.
]]

local Players = game:GetService("Players")
local ReplicatedStorage = game:GetService("ReplicatedStorage")
local RunService = game:GetService("RunService")

if not RunService:IsStudio() then
	return
end

-- SYNC TEST: change the text between the quotes, save the file (Ctrl+S / Cmd+S),
-- then press Play again in Studio. The new text should appear on screen.
local SYNC_TEST_MESSAGE = "Hello from VS Code!"

local Version = require(ReplicatedStorage:WaitForChild("Shared"):WaitForChild("Version"))

local GREEN = Color3.fromRGB(90, 230, 120)
local RED = Color3.fromRGB(255, 95, 95)
local YELLOW = Color3.fromRGB(255, 215, 90)
local WHITE = Color3.fromRGB(255, 255, 255)

local player = Players.LocalPlayer
local playerGui = player:WaitForChild("PlayerGui")

print(`[PASS] Client script running (build {Version.Build}). Sync test message: "{SYNC_TEST_MESSAGE}"`)

local gui = Instance.new("ScreenGui")
gui.Name = "SetupCheck"
gui.ResetOnSpawn = false
gui.ZIndexBehavior = Enum.ZIndexBehavior.Sibling

local panel = Instance.new("Frame")
panel.Name = "Panel"
panel.AnchorPoint = Vector2.new(0.5, 0)
panel.Position = UDim2.new(0.5, 0, 0, 12)
panel.Size = UDim2.new(0.9, 0, 0, 150)
panel.BackgroundColor3 = Color3.fromRGB(20, 18, 40)
panel.BackgroundTransparency = 0.15
panel.Parent = gui

local sizeLimit = Instance.new("UISizeConstraint")
sizeLimit.MaxSize = Vector2.new(520, 150)
sizeLimit.Parent = panel

local corner = Instance.new("UICorner")
corner.CornerRadius = UDim.new(0, 14)
corner.Parent = panel

local stroke = Instance.new("UIStroke")
stroke.Color = Color3.fromRGB(170, 120, 255)
stroke.Thickness = 2
stroke.Parent = panel

local list = Instance.new("UIListLayout")
list.Padding = UDim.new(0, 4)
list.HorizontalAlignment = Enum.HorizontalAlignment.Center
list.VerticalAlignment = Enum.VerticalAlignment.Center
list.SortOrder = Enum.SortOrder.LayoutOrder
list.Parent = panel

local function makeLine(order: number, text: string, color: Color3, bold: boolean): TextLabel
	local label = Instance.new("TextLabel")
	label.LayoutOrder = order
	label.Size = UDim2.new(1, -24, 0, 28)
	label.BackgroundTransparency = 1
	label.Font = if bold then Enum.Font.GothamBlack else Enum.Font.GothamBold
	label.TextScaled = true
	label.TextColor3 = color
	label.Text = text
	label.Parent = panel
	return label
end

makeLine(1, `AURA RUSH - SETUP CHECK - build {Version.Build}`, Color3.fromRGB(200, 170, 255), true)
makeLine(2, SYNC_TEST_MESSAGE, WHITE, false)
makeLine(3, "Rojo sync: OK", GREEN, false)
local dataLine = makeLine(4, "DataStores: checking...", YELLOW, false)

local function showDataStoreState()
	local state = ReplicatedStorage:GetAttribute("SetupCheck_DataStore")
	if state == "Access" then
		dataLine.Text = "DataStores: OK - data can be saved"
		dataLine.TextColor3 = GREEN
	elseif state == nil or state == "Checking" then
		dataLine.Text = "DataStores: checking..."
		dataLine.TextColor3 = YELLOW
	else
		dataLine.Text = "DataStores: NOT WORKING - read the Output window"
		dataLine.TextColor3 = RED
	end
end

ReplicatedStorage:GetAttributeChangedSignal("SetupCheck_DataStore"):Connect(showDataStoreState)
showDataStoreState()

gui.Parent = playerGui
