--!strict
--[[
	Version
	One place for the game's build number. The setup check prints it now; later the
	Settings menu shows it so you can tell which build a player is running.
	Bump Build every time you publish an update.
]]

local Version = {
	Game = "Aura Rush",
	Build = "0.0.1",
	Phase = 0,
}

return table.freeze(Version)
