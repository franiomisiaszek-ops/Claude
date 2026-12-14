# Aura Rush: the complete guide

This file is the full walkthrough for building, testing and launching **Aura Rush**, from
installing the tools to making the game public. It is updated after every phase, so it
always holds every step you need, in order.

## How to use this guide

- Do the steps **in order**. Each step is one action.
- **✅ Check** tells you what you should see when a step worked.
- **❌ If not** lists the most common problems and how to fix them.
- 🔶 **Not sure** marks a spot where Roblox may have renamed or moved a menu in a recent
  Studio or Creator Hub update. The step then tells you what to look for.
- Steps are numbered per phase (Step 0.7 = Phase 0, step 7), so you can tell me
  "Step 0.31 failed" and I'll know exactly where you are.
- When a phase is done, run its **test checklist** and tell me the results in chat. I
  won't start the next phase until you confirm the tests passed.

## Phase status

| Phase | What it covers | Status |
|---|---|---|
| 0 | Tools, project, Studio, sync test | **Ready for you to do** |
| 1 | Data, big numbers, movement, server validation, Aura, upgrades, zones, rebirth, Flow | Waiting for Phase 0 |
| 2 | Move unlocks, zone layouts (orbs, pads, hoops, shortcuts, treadmills) | Not started |
| 3 | Spirits, eggs, hatching, equipping, index | Not started |
| 4 | Gamepasses, Developer Products, purchases, PolicyService, odds UI | Not started |
| 5 | Stock shop, weather, races, live events, login calendar, quests, offline earnings, season pass | Not started |
| 6 | Shrine, Fusion Forge, Showcase Plot and Raids | Not started |
| 7 | Juice pass (sounds, effects, camera, UI animation) | Not started |
| 8 | Analytics, admin tools, balancing table, bug sweep | Not started |
| Launch | Launch checklist (end of this file) | Not started |

## Words you'll see (glossary)

| Word | What it means |
|---|---|
| **Roblox Studio** | The free Roblox program where games are built and tested. |
| **Experience** | Roblox's name for a game. One experience can contain several **places** (levels); Aura Rush uses one place. |
| **Creator Hub** | The website (create.roblox.com) where you manage your experience: settings, gamepasses, analytics. |
| **Luau** | The programming language Roblox games are written in (a faster, typed version of Lua). |
| **VS Code** | Visual Studio Code, a free code editor. You'll read and change the game's code here. |
| **Terminal** | A window where you type commands instead of clicking buttons. |
| **Git** | A program that tracks every change to the code and lets you download my updates. |
| **Repository (repo)** | The project folder stored on GitHub, with its full change history. |
| **Clone** | Download a copy of a repository to your computer. |
| **Branch** | A separate line of work inside a repository. I put the game on the branch `claude/exciting-carson-e8mqmo`. |
| **Pull** | Download the newest changes of your branch from GitHub. |
| **Rojo** | A tool that copies the code files from your computer into Roblox Studio, live, every time you save. |
| **Rokit** | A "toolchain manager": it installs the exact version of Rojo this project needs. |
| **Plugin** | An add-on for Roblox Studio. Rojo has a Studio plugin that receives the files. |
| **DataStore** | Roblox's cloud database. Player progress (Aura, Spirits, purchases) is saved there. |
| **API services** | Online Roblox features used by code (DataStores, MessagingService...). Studio can only use them when you allow it. |
| **ProfileStore** | A widely used free module that saves player data safely on top of DataStores. It's already included in the project. |
| **Server / Client** | The server is Roblox's computer running the game for everyone; the client is each player's own device. The server decides everything important (currency, purchases), so cheaters can't. |
| **Explorer / Output** | Two Studio windows. Explorer shows everything in the game as a tree; Output shows messages printed by scripts. |

---

# Phase 0: Set up your computer and the project

**Goal:** by the end you'll have Studio, VS Code, Git and Rojo installed; the Aura Rush
experience created and published (still private); data saving switched on; and proof that
code you save in VS Code appears in Studio.

**Time:** about 45-60 minutes the first time.

**Before you start:** you need a Windows 10/11 PC or a Mac, an internet connection, a Roblox
account and a GitHub account (you already have one, since the project repository is yours).

## 0.A Accounts

**Step 0.1.** Log in to your Roblox account at https://www.roblox.com.
- ✅ Check: your avatar name shows in the top-right corner.

**Step 0.2.** Turn on 2-Step Verification for Roblox: click the gear icon (top right) >
**Settings** > **Security** > turn on **2-Step Verification**.
- Why: your game will earn Robux. If someone steals your account, they get the game and the
  earnings. This is strongly recommended, not technically required for this guide.
- ✅ Check: the Security page shows 2-Step Verification as on.

## 0.B Install the programs

**Step 0.3.** Install Roblox Studio: go to https://create.roblox.com and click the button to
download Studio. 🔶 Not sure of the button's exact label; it says something like
**Start Creating** or **Download Studio**. Run the file it downloads.
- ✅ Check: Studio opens and shows a login screen or a start page.
- ❌ If not: on Mac, open the downloaded `.dmg` file and drag Roblox Studio into
  Applications, then open it from Applications.

**Step 0.4.** Log in to Studio with your Roblox account.
- ✅ Check: the Studio start page shows your name or avatar.

**Step 0.5.** Install VS Code: go to https://code.visualstudio.com, click the big
**Download** button for your system, and run the installer.
- Windows: keep the default options. Make sure **Add to PATH** stays ticked (it is by default).
- Mac: open the downloaded file and drag **Visual Studio Code** into Applications.
- ✅ Check: VS Code opens with a Welcome tab.

**Step 0.6.** Install Git.
- **Windows:** go to https://git-scm.com/download/win, download **Git for Windows**,
  run the installer and click **Next** on every screen (the defaults are fine), then **Install**.
- **Mac:** open the **Terminal** app (press `Cmd + Space`, type `Terminal`, press Enter),
  type `git --version` and press Enter. If Git is missing, macOS shows a popup offering to
  install the "command line developer tools": click **Install** and wait for it to finish.
- ✅ Check: see Step 0.8.

**Step 0.7.** Open a terminal.
- **Windows:** click Start, type `PowerShell`, click **Windows PowerShell**.
- **Mac:** press `Cmd + Space`, type `Terminal`, press Enter.

**Step 0.8.** Type this and press Enter:
```
git --version
```
- ✅ Check: you see something like `git version 2.47.1`. Any version number is fine.
- ❌ If not (`git is not recognized` / `command not found`): close the terminal, open a new
  one (Step 0.7) and try again. On Windows, if it still fails, restart the computer. If that
  still fails, run the Git installer from Step 0.6 again.

**Step 0.9.** Install **Rokit** by pasting **one** of these commands into the terminal and
pressing Enter. (Rokit is the tool that installs the right version of Rojo for this project.)
- **Windows (PowerShell):**
  ```
  Invoke-RestMethod https://raw.githubusercontent.com/rojo-rbx/rokit/main/scripts/install.ps1 | Invoke-Expression
  ```
- **Mac (Terminal):**
  ```
  curl -sSf https://raw.githubusercontent.com/rojo-rbx/rokit/main/scripts/install.sh | bash
  ```
- ✅ Check: it finishes with a message saying Rokit was installed. It may ask you to restart
  your terminal.
- ❌ If not:
  - Windows antivirus blocked it: download `rokit` for Windows from
    https://github.com/rojo-rbx/rokit/releases/latest (the file with `windows` in its name),
    unzip it and **double-click** `rokit.exe`. That installs it too.
  - `curl: command not found` on Mac: very rare. Tell me, and include the full error.

**Step 0.10.** Close **all** terminal windows, then open a new one (Step 0.7) and type:
```
rokit --version
```
- ✅ Check: you see `rokit 1.2.0` or a newer number.
- ❌ If not (`not recognized` / `command not found`): the terminal hasn't picked up the new
  program yet. Close every terminal **and** VS Code, open a terminal again and retry. On
  Windows, if it still fails, sign out of Windows and back in (or restart). On Mac, type
  `source ~/.zshrc` and retry.

## 0.C Get the project files

**Step 0.11.** Open VS Code. If a folder is already open, close it with
**File > Close Folder**.

**Step 0.12.** Click the **Source Control** icon in the left-hand bar (it looks like three
dots joined by lines; shortcut `Ctrl + Shift + G` on Windows, `Cmd + Shift + G` on Mac).
Then click the **Clone Repository** button.
- ❌ If you see a **Download Git** button instead: Git isn't installed or VS Code was
  opened before Git was installed. Quit VS Code completely, redo Step 0.6, reopen VS Code.

**Step 0.13.** In the box that appears at the top of the window, click **Clone from GitHub**.
- If VS Code asks to sign in to GitHub, click **Allow**, sign in to GitHub in the browser
  window that opens, click **Authorize** (or **Continue**), then return to VS Code.
- ✅ Check: a list of your GitHub repositories appears.

**Step 0.14.** Type `Claude` and choose **franiomisiaszek-ops/Claude** from the list.

**Step 0.15.** A folder window opens. Pick where the project should live, for example your
**Documents** folder, and click **Select as Repository Destination**. VS Code creates a folder
called `Claude` there.

**Step 0.16.** When VS Code asks "Would you like to open the cloned repository?", click
**Open**. If it asks "Do you trust the authors of the files in this folder?", click
**Yes, I trust the authors** (it's your own repository; the extensions need this to work).

**Step 0.17.** Switch to the game's branch: click the **branch name** in the bottom-left
corner of VS Code (it probably says `main`). In the list that opens at the top, click
**origin/claude/exciting-carson-e8mqmo** (careful: there's another branch starting with
`claude/`; pick this exact name).
- ✅ Check: the bottom-left corner now says `claude/exciting-carson-e8mqmo`, and the
  Explorer panel (top icon in the left bar) shows `src`, `GUIDE.md`, `rokit.toml` and
  `default.project.json`.
- ❌ If not: the branch isn't in the list. Click the **...** menu at the top of the Source
  Control panel > **Fetch**, then retry this step.

**Step 0.18.** Open VS Code's built-in terminal: top menu **Terminal > New Terminal**.
- ✅ Check: a terminal panel opens at the bottom, already inside the project folder (the
  path ends in `Claude`). **From now on, "the terminal" means this one.**

## 0.D Install Rojo

**Step 0.19.** In the terminal, type:
```
rokit install
```
Rokit reads `rokit.toml` (the file listing the project's tools) and asks
`Trust rojo-rbx/rojo?`. Type `y` and press Enter.
- ✅ Check: it finishes without red error text.
- ❌ If not:
  - `rokit: command not found` / `not recognized`: VS Code was open before you installed
    Rokit. Quit VS Code completely (File > Exit on Windows, Code > Quit on Mac), reopen it,
    and redo Step 0.18.
  - An error mentioning `rate limit`: GitHub limits anonymous downloads. Wait an hour and
    try again.

**Step 0.20.** Type:
```
rojo --version
```
- ✅ Check: you see `Rojo 7.7.1`.
- ❌ If not: close the terminal (trash-can icon on the terminal panel), open a new one
  (Terminal > New Terminal) and retry.

## 0.E VS Code extensions

**Step 0.21.** Click the **Extensions** icon in the left bar (four squares; shortcut
`Ctrl + Shift + X` / `Cmd + Shift + X`). Search for **Luau Language Server** (by
JohnnyMorganz) and click **Install**. This extension gives you colors, autocomplete and red
underlines on mistakes in Luau code.
- If VS Code shows a popup "Do you want to install the recommended extensions?", you can
  click **Install** there instead. It installs this extension plus the Rojo extension (the
  Rojo extension is optional: it adds Rojo buttons to VS Code, but this guide uses the
  terminal).
- If Luau Language Server asks about installing a companion **Studio plugin**, you can skip
  it; it's optional.

**Step 0.22.** In the Explorer panel, open `src` > `server` > `SetupCheck.server.luau`.
- ✅ Check: the code is colored, and there are no red wavy underlines.
- ❌ If not (everything is plain white): reload VS Code with `Ctrl + Shift + P` /
  `Cmd + Shift + P`, type `Reload Window`, press Enter.

## 0.F Install the Rojo plugin in Studio

**Step 0.23.** **Close Roblox Studio** if it's open. Then in the terminal type:
```
rojo plugin install
```
- ✅ Check: it finishes without an error.
- ❌ If not: install it from the Creator Store instead. Open
  https://www.roblox.com/library/13916111004/Rojo (the official "Rojo" plugin, made by
  the Rojo team; it opens in the Creator Store) and click the button to get or install it. Use only one of the two methods,
  otherwise you'll see the plugin twice.

## 0.G Create and publish the experience

**Step 0.24.** Open Roblox Studio. On the start page, create a new experience from the
**Baseplate** template. 🔶 Not sure of the exact label in your Studio version: click
**New Experience**, or open the **Templates** section and double-click **Baseplate**.
- ✅ Check: a flat grey baseplate with a spawn point opens.

**Step 0.25.** Open the **File** menu (top left) and click **Publish to Roblox**
(shortcut `Alt + P` on Windows, `Option + Cmd + P` on Mac).

**Step 0.26.** In the publish window, choose to create a **new experience** and fill in:
- **Name:** `Aura Rush` (you can rename it later).
- **Description:** `Run, jump and dash to build your Aura!` (placeholder; we'll write the
  real one at launch).
- **Creator:** **yourself**. 🔶 Moving an experience from a person to a group later may not
  be possible (I'm not certain how Roblox handles this today), so if you already run a Roblox
  group that should own the game, choose that group now.
- **Genre:** leave the default for now.
- **Devices:** tick **Computer, Phone, Tablet and Console** if you're asked.

Then click **Create**.
- ✅ Check: the window closes and Studio's title or tab now says **Aura Rush**.
- ❌ If not: a "please verify" message means Roblox wants your email verified first. Do that
  on roblox.com (Settings > Account Info), then retry.
- Publishing does **not** make the game public. It stays private (only you can play it)
  until the Launch Checklist.

## 0.H Turn on data saving in Studio

**Step 0.27.** Open the game's settings window: **File > Game Settings**. 🔶 Not sure:
newer Studio versions call it **Experience Settings**, and it may also be a button on the
**Home** tab. Look for a window with tabs on its left side such as Basic Info, Permissions,
Monetization, Security...

**Step 0.28.** Click the **Security** tab on the left side of that window.

**Step 0.29.** Turn **on** the switch **Enable Studio Access to API Services**. Leave the
other switches as they are (**Allow HTTP Requests** and **Allow Third Party Sales** should
stay off; we don't need them).

**Step 0.30.** Click **Save** (bottom right).
- ✅ Check: open the window again (Step 0.27) > **Security**: the switch is still on.
- ❌ If not:
  - The switch is greyed out: the place isn't published yet. Do Steps 0.25-0.26 first.
  - Saving fails: only the experience's owner can change this. Make sure Studio is logged
    in with the account that owns the game.

## 0.I Connect VS Code to Studio with Rojo

**Step 0.31.** In VS Code's terminal, type:
```
rojo serve
```
- ✅ Check: you see something like
  ```
  Rojo server listening:
    Address: localhost
    Port:    34872
  ```
  **Leave this terminal running** while you work. Closing it stops the sync.
- ❌ If not:
  - "port already in use" or similar: another Rojo is still running. Close the other
    terminals (or restart VS Code) and retry.
  - Windows asks whether to allow access through the firewall: click **Allow** for
    private networks.

**Step 0.32.** In Studio, click the **Plugins** tab at the top, then click the **Rojo**
button. 🔶 In the newest Studio interface, plugin buttons can be moved to other tabs; if
there's no Plugins tab, look for the red Rojo logo on the other tabs.
- ✅ Check: a Rojo panel opens with an address (`localhost`), a port (`34872`) and a
  **Connect** button.
- ❌ If there's no Rojo button: Studio was open during Step 0.23. Close Studio completely,
  reopen it, open Aura Rush (start page > **My Experiences** or **Recent**) and retry.

**Step 0.33.** Click **Connect** in the Rojo panel. If Rojo shows a list of the changes it
wants to make, click **Accept**.
- ✅ Check: the panel says it's connected to the project **AuraRush**.
- ❌ If not: "Couldn't connect": the terminal from Step 0.31 is not running. Start it again.

**Step 0.34.** Open the **Explorer** window if it isn't visible (**View** tab > **Explorer**;
🔶 in the newest Studio it may be under a **Window** menu). Expand the folders and check that
you can see:

| In Studio (Explorer) | Comes from this folder in VS Code |
|---|---|
| ReplicatedStorage > **Shared** > Version | `src/shared/` (code used by both server and players) |
| ServerScriptService > **Server** > SetupCheck, Vendor > ProfileStore | `src/server/` (server-only code) |
| StarterPlayer > StarterPlayerScripts > **Client** > SetupCheck | `src/client/` (code that runs on each player's device) |

- ✅ Check: all of these exist.

**Step 0.35.** Save the place to Roblox: **File > Save to Roblox** (`Ctrl + S` / `Cmd + S`
in Studio).
- "Save to Roblox" stores your work in the cloud but **doesn't** change the live game.
  "Publish to Roblox" makes it live for players. You'll publish at launch.

## 0.J Test that everything works

**Step 0.36.** Open the **Output** window: **View** tab > **Output** (🔶 or the **Window**
menu in the newest Studio).

**Step 0.37.** Press **Play**: the ▶ button on the **Home** or **Test** tab, or `F5`
(on a Mac laptop you may need `fn + F5`).

**Step 0.38.** Look at the Output window.
- ✅ Check: after a few seconds you see a report like this:
  ```
  ================================================================
  AURA RUSH SETUP CHECK  (build 0.0.1, phase 0)
  [PASS] Rojo sync: the server script from VS Code is running in Studio
  [PASS] Shared code: ReplicatedStorage > Shared > Version loaded
  [PASS] ProfileStore: module loaded
  [PASS] DataStores: Studio can save player data
  ================================================================
  [PASS] Client script running (build 0.0.1). Sync test message: "Hello from VS Code!"
  ```
  You may also see a line from ProfileStore itself, such as
  `[ProfileStore]: Roblox API services available - data will be saved`.
- ❌ If you see `[FAIL] DataStores: this place is not published yet`: do Steps 0.25-0.26,
  stop the game and press Play again.
- ❌ If you see `[FAIL] DataStores: Studio is NOT allowed to save data`: redo Steps
  0.27-0.30 (the API services switch), stop the game and press Play again.
- ❌ If you see `[FAIL] DataStores: unexpected error`: send me the orange line below it.
- ❌ If you see **nothing** from Aura Rush: the scripts aren't in the place. Check Step
  0.34. If they're missing, reconnect Rojo (Steps 0.31-0.33).

**Step 0.39.** Look at the game screen.
- ✅ Check: a dark panel at the top shows **AURA RUSH - SETUP CHECK - build 0.0.1**,
  **Hello from VS Code!**, a green **Rojo sync: OK** and a green
  **DataStores: OK - data can be saved**.

**Step 0.40.** Stop the game: the red ■ **Stop** button, or `Shift + F5`.

**Step 0.41.** Live sync test: in VS Code, open `src/client/SetupCheck.client.luau`. Find the
line `local SYNC_TEST_MESSAGE = "Hello from VS Code!"` and change the text between the
quotes to `My first sync!`.

**Step 0.42.** Save the file in VS Code: `Ctrl + S` / `Cmd + S`.

**Step 0.43.** In Studio, press **Play** again (Step 0.37).
- ✅ Check: the panel now shows **My first sync!**. That proves Rojo copies your saved
  changes into Studio.
- ❌ If not: look at the Rojo panel in Studio; it must still say connected. If it
  disconnected, click Connect again and press Play again.

**Step 0.44.** Stop the game (Step 0.40).

**Step 0.45.** Undo your test edit so it doesn't clash with my next update: in VS Code,
click the **Source Control** icon, right-click `SetupCheck.client.luau` in the list of
changes, click **Discard Changes** and confirm.
- ✅ Check: the Source Control panel shows no changes. Rojo puts the original text back
  in Studio automatically.

## 0.K Send me what I need for Phase 1

**Step 0.46.** Find your Roblox **UserId** (the number that identifies your account; admin
commands will be locked to it): go to https://www.roblox.com, click your avatar name to open
your profile, and look at the address bar: `roblox.com/users/`**`123456789`**`/profile`. The
number is your UserId.

**Step 0.47.** Reply to me in chat with:
1. the result of the Phase 0 test checklist below (all passed, or which step failed and the
   exact error text),
2. your UserId,
3. your answers to the open decisions in my latest message.

## Phase 0 test checklist

| # | How to test | What you should see |
|---|---|---|
| 1 | Terminal: `rokit --version` | `rokit 1.2.0` or newer |
| 2 | Terminal (in the project): `rojo --version` | `Rojo 7.7.1` |
| 3 | Terminal: `rojo serve` | `Rojo server listening` with port `34872` |
| 4 | Studio: Rojo panel > Connect | Connected to **AuraRush** |
| 5 | Studio: Play (`F5`) | Output: four `[PASS]` lines plus the client `[PASS]` line |
| 6 | Studio: game screen during Play | Panel with green **Rojo sync: OK** and green **DataStores: OK** |
| 7 | Edit `SYNC_TEST_MESSAGE` in VS Code, save, Play | The panel shows your new text |
| 8 | Discard the edit in Source Control | Source Control shows no changes |

## Every time you work on the game (daily routine)

1. Open VS Code (it reopens the project).
2. Get my latest code: in the **Source Control** panel click **...** > **Pull** (or click
   the circular-arrows icon next to the branch name in the bottom-left corner).
   Do this only when Source Control shows no changes of your own; discard test edits first.
3. In the terminal: `rojo serve`.
4. Open Studio > **Aura Rush** (start page > My Experiences or Recent).
5. Rojo panel > **Connect** (and **Accept** if it asks).
6. When you're done: in Studio **File > Save to Roblox**; in the terminal press `Ctrl + C`
   to stop Rojo.

## Golden rules

1. **Never edit scripts inside Studio that live in the Shared, Server or Client folders.**
   Rojo owns them and will overwrite your change the next time it syncs. Change code in
   VS Code only.
2. Things you build by hand in Studio (map decorations, models in Workspace) are **not** in
   the repository; they're saved in the place itself. Rojo leaves them alone. Save to
   Roblox regularly; Roblox keeps a version history of the place.
3. "Save to Roblox" = private draft. "Publish to Roblox" = players get it.
4. All tuning numbers (prices, speeds, odds) will live in config files under
   `src/shared/Config/`. Never hard-code a number somewhere else.

## About ProfileStore (already installed)

You don't need to install ProfileStore. I included an unmodified copy at
`src/server/Vendor/ProfileStore.luau` (Studio: ServerScriptService > Server > Vendor >
ProfileStore). It's free to use under the Apache 2.0 license, whose text is in
`third_party/ProfileStore/LICENSE`. It handles loading and saving player data, prevents two
servers from editing the same player's data at once (which is how item duplication bugs
happen), and auto-saves.

---

# Phase 1: Core loop (coming next)

Data layer, big numbers, movement controller, server movement validation, Aura from
distance, upgrades, zones and gates, rebirth, Flow. The **before** and **after** steps and the
test checklist will appear here once Phase 0 is confirmed.

# Phase 2: Moves and zone layouts (not started)

# Phase 3: Spirits, eggs, hatching, index (not started)

# Phase 4: Monetization (not started)

You'll create the gamepasses and Developer Products in Creator Hub in this phase. The exact
list (names, prices, descriptions) will be here before any code is written.

# Phase 5: Stock shop, weather, races, events, calendar, quests, offline earnings, season pass (not started)

# Phase 6: Shrine, Fusion Forge, Showcase Plot and Raids (not started)

# Phase 7: Juice pass (not started)

# Phase 8: Analytics, admin tools, balancing, bug sweep (not started)

---

# Launch Checklist

Do this after Phase 8 is finished and tested. It's here now so you can see the finish line;
I'll refine it as the game takes shape. 🔶 Creator Hub is redesigned often; where a menu
name may have changed, the step says what to look for.

## L.A Final build

**Step L.1.** In VS Code, open `src/shared/Version.luau` and set `Build` to `1.0.0`. Save.

**Step L.2.** In VS Code, open the admin config (added in Phase 8) and check that the only
UserId listed is yours.

**Step L.3.** In Studio, play the full tutorial once as a fresh player (Phase 8 adds an admin
command that resets your data). Every tutorial step should complete.

## L.B Final multiplayer test

**Step L.4.** In Studio, open the **Test** tab. In the **Clients and Servers** section, set
the player count to **3** and click **Start**. 🔶 In the newest Studio this may be a
dropdown next to Play labelled something like "Server & Clients". Studio opens one server
window and three player windows.
- ✅ Check: in each player window you can see the other two players moving, and races,
  raids, weather and announcements work across all three.

**Step L.5.** Stop the test with **Cleanup** / **Stop** on the Test tab (in the server
window).

**Step L.6.** On your phone, install the Roblox app, log in with your account and open
Aura Rush (as the owner you can play it while it's private; find it under your Creations,
or open the game link). Play for 10 minutes.
- ✅ Check: buttons are big enough to press, text is readable, and the game runs smoothly.

## L.C Content maturity questionnaire

**Step L.7.** Go to https://create.roblox.com > **Creations** > click **Aura Rush**.

**Step L.8.** Open the maturity/compliance questionnaire. 🔶 Look in the left menu for a
section named something like **Audience** > **Maturity & Compliance** (older name:
"Experience Questionnaire" or "Experience Guidelines").

**Step L.9.** Answer every question honestly. For Aura Rush as designed: no violence beyond
harmless tagging, no blood, no realistic weapons, no romance, no gambling for real money,
no free-form user-created content. **Do** answer yes to anything asking about paid random
items (eggs, wheel spins and luck items bought with Robux). Submit.
- ✅ Check: the page shows a maturity label (most likely **Minimal** or **Mild**).
- Roblox restricts unrated experiences, so don't skip this.

## L.D Icon and thumbnails

**Step L.10.** Make the **icon**: a square image, 512 × 512 pixels, PNG or JPG.
🔶 Check the size the upload page asks for. What makes icons get clicked:
- One big subject: a glowing Spirit, or a runner with a huge colorful aura and trail.
- Bright, saturated colors on a simple background; strong contrast.
- No text, or at most one huge word.
- Readable when shrunk to the size of a fingernail: test it at 100 × 100 pixels on your phone.
- Nothing misleading: no fake "free Robux", no Roblox logos, no other games' characters.

**Step L.11.** Make **3-5 thumbnails**: 1920 × 1080 pixels (16:9), PNG or JPG. Show the most
exciting real moments: a player at top speed with speed lines and a sonic-boom ring, a huge
number popup, a Legendary hatch with light beams, a crowded race start, the Shrine glowing.
Keep important things in the middle, since edges can be cropped.

**Step L.12.** Upload them: Creator Hub > **Creations** > **Aura Rush** > look for
**Places** > your place > **Icon**, and the experience's **Thumbnails** section. 🔶 Exact
menu names may differ. With several thumbnails uploaded, Roblox can rotate them and show
which performs best; look for thumbnail performance or personalization options.

## L.E Title and description

**Step L.13.** Title: short and clear, for example `Aura Rush`. Later, add an update tag in
front during updates, like `[RACES] Aura Rush`. 🔶 Check Roblox's current rules on emoji
and symbols in titles before adding any.

**Step L.14.** Description: the first two lines matter most (they show before "read more").
Example:
```
Run, jump, slide and dash to build your AURA! The faster you move, the faster you grow.
Collect weird Spirits, race the whole server and become the fastest player alive!

- 8 zones to unlock
- 5 moves: Double Jump, Dash, Slide, Ground Pound, Triple Jump
- Spirits with Golden, Rainbow, Shiny and Void mutations
- Server races every 5 minutes
- New stock every 5 minutes, weather events and weekly live events
Like the game for codes!
```
Every claim must be true in the game.

## L.F Genre, devices and server size

**Step L.15.** In the experience's settings in Creator Hub (🔶 look for **Configure** /
**Basic Settings** or similar), set the **genre** to Simulation and the closest subgenre
(🔶 the list changes; pick the one closest to "incremental / simulator").

**Step L.16.** Devices: tick **Computer, Phone, Tablet, Console**. Leave VR off.

**Step L.17.** Server size (max players per server): **20**. Races and raids need a full
server, but more than ~24 players makes busy zones laggy on phones. 🔶 This setting is
usually per place (Places > your place > look for "Server Size" / "Max Players").

**Step L.18.** Studio: **File > Game Settings > Security**: confirm **Allow Third Party Sales**
is off.

## L.G Publish and go public

**Step L.19.** In Studio, with Rojo connected and synced, **File > Publish to Roblox**.
- ✅ Check: no error, and Creator Hub shows a new place version.

**Step L.20.** Make the game public: Creator Hub > **Creations** > **Aura Rush** > find the
**Public / Private** switch (🔶 often on the experience's overview page or in the **...**
menu on its tile). Switch it to **Public**.
- ✅ Check: log out (or use a friend's account) and search for the game, or open its link:
  it's playable.

**Step L.21.** When you publish updates after launch, use the option to move players to the
new version (🔶 look for **Migrate to Latest Update** or **Restart Servers for Updates** in the
place's **...** menu in Creator Hub). "Migrate" moves players with less disruption than
shutting servers down.

## L.H Watching analytics after launch

Creator Hub > **Creations** > **Aura Rush** > **Analytics** (🔶 sections are named something
like Overview, Engagement, Retention, Monetization, Acquisition, Economy, Funnels, Custom
Events, Performance). Data can take several hours to a day to appear.

Look at these first, in this order. The targets are rough rules of thumb for simulators,
not official Roblox numbers:

| Number | What it means | Rough target | If it's low |
|---|---|---|---|
| **Funnel: tutorial steps** (from Phase 8) | % of new players who finish each tutorial step | 70%+ finish the tutorial | Fix the step with the biggest drop first. |
| **D1 retention** | % of new players who come back the next day | 15-25%+ | First 10 minutes not exciting enough; check the funnel. |
| **Average session length** | Minutes per visit | 15+ min | Milestones too slow, or Flow not fun. |
| **D7 / D30 retention** | Come back after a week / month | 5%+ / 2%+ | Not enough to come back for: login rewards, events, Shrine. |
| **Thumbnail / icon click rate** (impressions vs. plays) | How appealing the icon is | Compare your icons against each other | Try a new icon. |
| **Payer conversion** | % of daily players who buy anything | 1-3% | Offers badly timed or Starter Pack too weak. |
| **ARPDAU** | Average Robux earned per daily player | Watch the trend | Rising = monetization is improving. |
| **Custom events: offers** | Each offer's shown → clicked → bought | Compare offers | Drop or move offers that are shown a lot but rarely bought. |
| **Economy: sources vs. sinks** | Aura earned vs. spent | Sinks keep up with sources | Aura piles up = upgrades too cheap. |
| **Performance** | Crashes, memory, frame rate, especially on phones | Low crash rate | Turn on more low-graphics defaults for phones. |

Make one change at a time and compare a week before against a week after.
