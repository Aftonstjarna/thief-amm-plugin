# Thief: The Dark Project Remastered — AMM Plugin Handler

A Manager Plugin for [Amethyst Mod Manager](https://github.com/ChrisDKN/Amethyst-Mod-Manager) (`>= 2.6.5`) that registers a Python game handler for **Thief: The Dark Project Remastered** (`Thief1Remastered.exe`, Steam App ID `4200960`).

> **Status:** Implemented and verified with isolated unit tests; full in-app deployment and launch testing inside Amethyst Mod Manager is pending human confirmation.
>
> *Developed with AI coding assistance.*

## What this plugin adds

Compared to the standalone JSON custom game definition, this Python handler adds:

- **Automatic FM vs mod `.kpf` routing on install:** Inspects loose `.kpf` archives and places fan missions (`campaigninfo.json`, `fm.cfg`, or FM mission layouts) into `fms/`, while regular mods go into `mods/`.
- **Authoritative `cam_mod.ini` + `cam_user.cfg` syncing:** Writes and orders deployed `mods/*.kpf` packs in both `cam_mod.ini` and `cam_user.cfg` inside `Saved Games/Nightdive Studios/Thief Remastered/` (checking `steamuser` first, then other non-system Wine/GOG user folders in the prefix) to match your AMM modlist priority. Mods enabled in AMM load right away without opening **Extras → Mods** in-game, while stock retail packs (`t1rsfx`, `thiefee`, `t1fixed`, `ttm_hd`), Workshop items, and manual entries are preserved. Undeploying restores the original configuration while keeping any manual edits you made in-game.
- **VIP (`uber_mod_path`) priority via separators:** Mods placed under a `[VIP]` separator in AMM are promoted into `uber_mod_path` ahead of `./res+kpf:/ubermod` so their assets override the active fan mission. On deploy, VIP `.kpf` archives are scanned for `.dml` patches and `.nut` Squirrel scripts and emit a warning if any are present, since KEX scans both `mod_path` and `uber_mod_path`.
- **Per-campaign profiles & shared Lua hook (`local/menu/lua/modscript.lua`):** Mods placed under `[Campaign: <name>]` or `[VIP: <name>]` separators are registered disabled (`*kpf:/mods/<slug>`) on boot and toggled automatically when switching campaigns in-game. The hook uses a bounded `AMM_THIEF_CONTEXT_BEGIN` / `AMM_THIEF_CONTEXT_END` marker block in `local/menu/lua/modscript.lua` so third-party `modscript.lua` code and MCM (`local/menu/main.rml`, `mcm_store.lua`) continue working together cleanly.
- **`-local` launch argument check:** Checks Steam (`localconfig.vdf`) or Heroic launch options when mods or the shared Lua hook deploy files under `local/`, adding `-local` automatically when safe or warning if Steam is currently running. Heroic caches `GamesConfig/*.json` in memory while open, so restart Heroic (or re-save the game's settings in Heroic) before launching if Heroic was already running when AMM added `-local`. Standalone GOG installs (`Galaxy64.dll` / `goggame-*.info`) show a reminder to pass `-local` via GOG Galaxy (**Configure → Custom executables / arguments**) or the shortcut Target.
- **Quick config shortcut & multi-instance support:** Adds a **Saved Games / Config** entry under **Open ▸** and tracks Proton prefix `cam_mod.ini` and `cam_user.cfg` targets per instance.
- **Root deployment & MCM detection:** Deploys `mods/`, `local/`, `res/`, and `fms/` with lowercase casing, hardlinks by default, vanilla file protection during restore, and Mod Configuration Menu (`local/menu/mcm.rml`) detection.

## AMM separator conventions

Organize your AMM modlist using standard separators to assign VIP or campaign scopes:

| Separator name | Effect |
| --- | --- |
| Any standard separator (e.g. `Graphics`) | Mods load normally in `mod_path` for every campaign. |
| `[VIP]` (or `VIP Mods`, `VIP Overrides`) | Mods load in `uber_mod_path` above fan missions across all campaigns. |
| `[Campaign: <name>]` (or `FM: <name>`) | Mods stay `*` disabled until you select `<name>` (filename, stem, `fms/<name>`, title, or `workshop:<id>`) in-game. |
| `[VIP: <name>]` (or `Campaign VIP: <name>`) | Mods load in `uber_mod_path` only while `<name>` is active. |

## Shared Lua hook contract (`thief._vip_providers`)

When VIP or campaign separators are active, the injected block initializes a cooperative provider table on the persistent `thief` object so multiple Lua integrations (AMM, standalone VIP bridges, or MCM toggles) can contribute VIP entries without overwriting each other's `uber_mod_path`:

- `thief._vip_register_provider(id, fn)` — Registers a callback `fn(campaign_name, rows)` that returns a list of VIP paths (such as `{"kpf:/mods/my_pack"}` or `{"./ubermods/my_pack"}`).
- `thief._vip_apply(campaign_name, rows_opt)` — Gathers paths from all registered providers in order, confirms each `.kpf` or `workshop:<id>` entry is enabled in `shock2_mods`, appends `./res` and `kpf:/ubermod`, and updates `uber_mod_path` via `kex.execute`.

On restore or folder clean, only the `AMM_THIEF_CONTEXT` marker block is stripped from `local/menu/lua/modscript.lua`, leaving any external Lua code intact.

## Requirements

- **Amethyst Mod Manager** `2.6.5` or newer
- **Thief: The Dark Project Remastered** launched at least once so `cam_mod.ini` and `cam_user.cfg` exist in the Proton/Wine prefix

## Switching from the JSON custom game handler

Amethyst requires game display names to be unique across built-in, custom JSON, and plugin handlers. If you previously installed `Thief__The_Dark_Project_Remastered.json` (`thief-amm-handler`), remove or move it out of your `custom_games` folder before restarting Amethyst so the plugin handler loads cleanly:

- **Flatpak:**
  `~/.var/app/io.github.Amethyst.ModManager/config/AmethystModManager/custom_games/Thief__The_Dark_Project_Remastered.json`
- **Native:**
  `~/.config/AmethystModManager/custom_games/Thief__The_Dark_Project_Remastered.json`

Your existing staged mods, profiles, and game path settings stay intact. If you already configured paths under the JSON handler's folder name, copy or point Amethyst to your existing staging folder when re-selecting the game.

## Manual installation

Extract `thief_remastered_handler-0.1.0.zip` directly into Amethyst's `Plugins/` directory so `Plugins/thief_remastered_handler/plugin.json` exists (or copy `plugin.json`, `main.py`, `LICENSE`, `README.md`, and `games/` from source into `Plugins/thief_remastered_handler/`), then restart Amethyst:

- **Flatpak:**
  `~/.var/app/io.github.Amethyst.ModManager/config/AmethystModManager/Plugins/thief_remastered_handler/`
- **Native:**
  `~/.config/AmethystModManager/Plugins/thief_remastered_handler/`

You can open your local folder directly from Amethyst via **Plugins → Open Plugins Folder…**.

## Plugin settings

Configure options under **Plugins → Browse plugins… → Settings…**:

| Setting | Default | Behavior |
| --- | --- | --- |
| `manage_mod_path` | Enabled | Sync deployed `mods/*.kpf` packs into `cam_mod.ini` and `cam_user.cfg` `mod_path` on deploy and restore on undeploy. |
| `manage_vip_uber_mod_path` | Enabled | Promote `[VIP]` separator mods into `cam_mod.ini` `uber_mod_path` and scan VIP archives for `.dml`/`.nut` scripts. |
| `manage_campaign_lua_hook` | Enabled | Maintain the non-destructive `local/menu/lua/modscript.lua` block for campaign profile switching and `thief._vip_providers`. |
| `auto_sort_kpf_on_install` | Enabled | Inspect loose `.kpf` files on install and route fan missions to `fms/` and mods to `mods/`. |
| `check_local_launch_arg` | Enabled | Check Steam/Heroic `-local` launch arguments whenever mods or hooks deploy files under `local/`. |

## Credits & Contributors

- **[RicViper](https://github.com/ricviper)** — Creator of [Thief VIP Mod Manager (VMM)](https://github.com/ricviper/Thief-VIP-Mod-Manager/) (MIT License), whose `ContextRuntime.lua` / `uber_mod_path` and in-game `shock2_mods` campaign synchronization design inspired the VIP priority and shared `modscript.lua` hook integration.

## Changelog

### v0.1.0
- Initial release of the Python game handler plugin for Amethyst Mod Manager (`>= 2.6.5`).
- Smart loose `.kpf` routing into `fms/` or `mods/` on install.
- Authoritative `cam_mod.ini` + `cam_user.cfg` `mod_path` syncing preserving stock retail packs (`t1rsfx`, `thiefee`, `t1fixed`, `ttm_hd`), Workshop entries, and manual edits.
- `[VIP]` `uber_mod_path` priority syncing with `.dml`/`.nut` double-execution risk checks and per-campaign `local/menu/lua/modscript.lua` switching (`thief._vip_providers`, compatible with MCM).
- Steam/Heroic `-local` launch-option management (including a Heroic restart reminder when `-local` is added while Heroic may be running).
- GOG compatibility: checks non-`steamuser` Wine/GOG user folders under `drive_c/users/` for `Saved Games/Nightdive Studios/Thief Remastered/` and reminds standalone GOG installs to pass `-local`.

## Running tests

Run the isolated unit test suite from the repository root:

```bash
python3 -m unittest discover -s tests -v
```
