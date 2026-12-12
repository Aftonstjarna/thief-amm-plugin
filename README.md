# Thief: The Dark Project Remastered — AMM Plugin Handler

A Manager Plugin for [Amethyst Mod Manager](https://github.com/ChrisDKN/Amethyst-Mod-Manager) (`>= 2.6.5`) that registers a Python game handler for **Thief: The Dark Project Remastered** (`Thief1Remastered.exe`, Steam App ID `4200960`).

> **Status:** Implemented and checked with isolated unit tests; full in-app deployment and launch testing inside Amethyst Mod Manager is pending confirmation.

## What this plugin adds

Compared to the standalone JSON custom game definition, this Python handler adds:

- **Automatic FM vs mod `.kpf` routing on install:** Inspects loose `.kpf` archives and places fan missions (`campaigninfo.json`, `fm.cfg`, or FM mission layouts) into `fms/`, while regular mods go into `mods/`.
- **`cam_user.cfg` `mod_path` syncing on deploy:** Automatically writes and orders deployed `mods/*.kpf` packs in `Saved Games/Nightdive Studios/Thief Remastered/cam_user.cfg` to match your AMM modlist priority (highest priority loads first). Stock retail packs (`t1rsfx`, `thiefee`, `t1fixed`, `ttm_hd`) and manual or disabled (`*`) entries are preserved, and undeploying restores the original `mod_path` cleanly while keeping any manual edits you made in-game.
- **`-local` launch argument check:** Checks Steam (`localconfig.vdf`) or Heroic launch options when mods deploy files into `local/` (such as MCM menus) and adds `-local` automatically when safe, or warns you if Steam is currently running.
- **Quick config shortcut & multi-instance support:** Adds a **Saved Games / Config** entry under **Open ▸** and supports separate configured instances with Proton prefix `cam_user.cfg` target tracking.
- **Root deployment & MCM detection:** Deploys `mods/`, `local/`, `res/`, and `fms/` cleanly with lowercase casing, hardlinks by default, vanilla file protection during restore, and Mod Configuration Menu (`local/menu/mcm.rml`) framework detection.

## Requirements

- **Amethyst Mod Manager** `2.6.5` or newer
- **Thief: The Dark Project Remastered** launched at least once so `cam_user.cfg` exists in the Proton/Wine prefix

## Switching from the JSON custom game handler

Amethyst requires game display names to be unique across built-in, custom JSON, and plugin handlers. If you previously installed `Thief__The_Dark_Project_Remastered.json` (`thief-amm-handler`), remove or move it out of your `custom_games` folder before restarting Amethyst so the plugin handler loads without a duplicate-name conflict:

- **Flatpak:**
  `~/.var/app/io.github.Amethyst.ModManager/config/AmethystModManager/custom_games/Thief__The_Dark_Project_Remastered.json`
- **Native:**
  `~/.config/AmethystModManager/custom_games/Thief__The_Dark_Project_Remastered.json`

Your existing staged mods, profiles, and game path settings stay intact. If you already configured paths under the JSON handler's folder name, copy or point Amethyst to your existing staging folder when re-selecting the game.

## Manual installation

Copy this plugin folder (`plugin.json`, `main.py`, and `games/`) into Amethyst's `Plugins/` directory as `thief_remastered_handler/`, then restart Amethyst:

- **Flatpak:**
  `~/.var/app/io.github.Amethyst.ModManager/config/AmethystModManager/Plugins/thief_remastered_handler/`
- **Native:**
  `~/.config/AmethystModManager/Plugins/thief_remastered_handler/`

You can open your local folder directly from Amethyst via **Plugins → Open Plugins Folder…**.

## Plugin settings

Configure options under **Plugins → Browse plugins… → Settings…**:

| Setting | Default | Behavior |
| --- | --- | --- |
| `manage_mod_path` | Enabled | Sync deployed `mods/*.kpf` packs into `cam_user.cfg` `mod_path` on deploy and restore on undeploy. |
| `auto_sort_kpf_on_install` | Enabled | Inspect loose `.kpf` files on install and route fan missions to `fms/` and mods to `mods/`. |
| `check_local_launch_arg` | Enabled | Check Steam/Heroic `-local` launch arguments whenever mods deploy files under `local/`. |

## Running tests

Run the isolated unit test suite from the repository root:

```bash
python3 -m unittest discover -s tests -v
```
