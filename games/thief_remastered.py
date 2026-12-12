"""
thief_remastered.py
Amethyst Mod Manager Python game handler for Thief: The Dark Project Remastered.

Features beyond the JSON custom game definition:
  1. Smart loose .kpf routing on install (fms/ for fan missions vs mods/ for mods).
  2. Automatic cam_user.cfg mod_path load-order synchronization mapped to AMM profile
     priority, preserving stock retail packs (t1rsfx, thiefee, t1fixed, ttm_hd) and
     manual/disabled (*) entries, with clean restore on undeploy.
  3. Automatic -local launch option check (Steam localconfig.vdf / Heroic) gated on
     whether deployed files include anything under local/.
  4. Multi-instance opt-in declaring the Proton prefix cam_user.cfg write target.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import zipfile
from pathlib import Path

from Games.base_game import BaseGame
from Utils.config_paths import get_profiles_dir
from Utils.deployment import (
    CustomRule,
    LinkMode,
    RestoreWhitelistRule,
    cleanup_custom_deploy_dirs,
    deploy_custom_rules,
    deploy_filemap_to_root,
    expand_separator_deploy_paths,
    expand_separator_link_modes,
    expand_separator_raw_deploy,
    load_per_mod_strip_prefixes,
    load_separator_deploy_paths,
    restore_custom_rules,
    restore_filemap_from_root,
)
from Utils.mods.modlist import read_modlist
from Utils.vfs import ProfileVFSGameMixin

PLUGIN_DIR = Path(__file__).resolve().parent.parent

SETTINGS_DEFAULTS: dict[str, bool] = {
    "manage_mod_path": True,
    "auto_sort_kpf_on_install": True,
    "check_local_launch_arg": True,
}

RETAIL_MOD_SLUGS = frozenset({"t1rsfx", "thiefee", "t1fixed", "ttm_hd"})
CAM_USER_CFG_REL = Path(
    "drive_c/users/steamuser/Saved Games/Nightdive Studios/Thief Remastered/cam_user.cfg"
)
CAM_SAVED_GAMES_TEMPLATE = (
    "{prefix}/drive_c/users/steamuser/Saved Games/Nightdive Studios/Thief Remastered"
)
MOD_PATH_STATE_FILENAME = "thief_mod_path_state.json"

_MISS_FILE_RE = re.compile(r"^miss(\d+)\.mis$", re.IGNORECASE)
_MOD_PATH_LINE_RE = re.compile(r"^\s*mod_path(?:\s+(.*))?$", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Plugin settings & atomic file helpers
# ---------------------------------------------------------------------------

def load_plugin_settings(plugin_dir: Path | None = None) -> dict[str, bool]:
    """Read boolean plugin settings from settings.json with safe defaults."""
    resolved = dict(SETTINGS_DEFAULTS)
    base_dir = PLUGIN_DIR if plugin_dir is None else plugin_dir
    settings_file = base_dir / "settings.json"
    try:
        raw = json.loads(settings_file.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return resolved
    if not isinstance(raw, dict):
        return resolved
    for key, default in SETTINGS_DEFAULTS.items():
        val = raw.get(key, default)
        if isinstance(val, bool):
            resolved[key] = val
    return resolved


def _read_text_preserve_newlines(path: Path) -> str:
    """Read UTF-8 text without translating CRLF line endings."""
    with path.open("r", encoding="utf-8", errors="replace", newline="") as handle:
        return handle.read()


def _atomic_write_text(path: Path, text: str) -> None:
    """Write UTF-8 text atomically in the target directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------------------
# Smart .kpf classification & install hook (mods/ vs fms/)
# ---------------------------------------------------------------------------

def classify_kpf(kpf_path: Path) -> str:
    """Return 'fms' for fan missions or 'mods' for regular mod .kpf packs."""
    try:
        with zipfile.ZipFile(kpf_path, "r") as zf:
            names = [
                n.replace("\\", "/").strip("/")
                for n in zf.namelist()
                if n and not n.endswith("/")
            ]
    except (OSError, zipfile.BadZipFile):
        return "mods"

    basenames = {name.rsplit("/", 1)[-1].lower() for name in names}
    if "modinfo.json" in basenames:
        return "mods"
    if "campaigninfo.json" in basenames or "fm.cfg" in basenames:
        return "fms"

    mission_nums: list[int] = []
    for base in basenames:
        match = _MISS_FILE_RE.fullmatch(base)
        if match:
            mission_nums.append(int(match.group(1)))

    if any(num >= 17 for num in mission_nums):
        return "fms"
    if mission_nums and "missflag.str" in basenames:
        return "fms"
    return "mods"


def sort_loose_kpfs(dest_root: Path, mod_name: str, log_fn=None) -> None:
    """Route top-level loose .kpf files in staging into fms/ or mods/."""
    _log = log_fn or (lambda _m: None)
    if not load_plugin_settings().get("auto_sort_kpf_on_install", True):
        return

    root = Path(dest_root)
    if not root.is_dir():
        return

    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return

    for entry in entries:
        if entry.is_symlink() or not entry.is_file():
            continue
        if entry.suffix.lower() != ".kpf":
            continue
        bucket = classify_kpf(entry)
        target_dir = root / bucket
        target_dir.mkdir(parents=True, exist_ok=True)
        dest_file = target_dir / entry.name
        if dest_file.exists():
            _log(
                f"Thief Remastered: skipped moving {entry.name} for {mod_name} "
                f"({bucket}/{entry.name} already exists)."
            )
            continue
        shutil.move(str(entry), str(dest_file))
        _log(f"Thief Remastered: routed {entry.name} -> {bucket}/ ({mod_name})")


# ---------------------------------------------------------------------------
# cam_user.cfg mod_path management
# ---------------------------------------------------------------------------

def resolve_prefix_root(prefix: Path | None) -> Path | None:
    """Normalize a Proton/Wine prefix path to the directory containing drive_c."""
    if prefix is None:
        return None
    if (prefix / "drive_c").is_dir():
        return prefix
    if (prefix / "pfx" / "drive_c").is_dir():
        return prefix / "pfx"
    return prefix


def resolve_cam_user_cfg(prefix: Path | None) -> Path | None:
    """Return the cam_user.cfg path inside a Proton/Wine prefix, or None."""
    root = resolve_prefix_root(prefix)
    if root is None:
        return None
    return root / CAM_USER_CFG_REL


def extract_mod_slug(token: str) -> str | None:
    """Extract lowercase mod slug from a cam_user.cfg mod_path token."""
    cleaned = token.strip()
    if cleaned.startswith("*"):
        cleaned = cleaned[1:].strip()
    cleaned = cleaned.replace("\\", "/")
    lower = cleaned.lower()
    prefix = "kpf:/mods/"
    if not lower.startswith(prefix):
        return None
    remainder = cleaned[len(prefix):].strip("/")
    if not remainder or "/" in remainder:
        return None
    if remainder.lower().endswith(".kpf"):
        remainder = remainder[:-4]
    return remainder.lower() or None


def parse_mod_path_line(text: str) -> tuple[int | None, str | None, list[str]]:
    """Find the active mod_path line index, raw stripped line, and split tokens."""
    lines = text.splitlines(keepends=True)
    for idx, line in enumerate(lines):
        stripped = line.rstrip("\r\n")
        lead = stripped.lstrip()
        if not lead or lead.startswith(";") or lead.startswith("//"):
            continue
        match = _MOD_PATH_LINE_RE.match(stripped)
        if match:
            raw_val = (match.group(1) or "").strip()
            tokens = [tok.strip() for tok in raw_val.split("+") if tok.strip()]
            return idx, stripped, tokens
    return None, None, []


def merge_mod_path_tokens(
    existing_tokens: list[str],
    managed_slugs: list[str],
    previous_managed_slugs: set[str] | frozenset[str] = (),
) -> list[str]:
    """Merge AMM-priority mod slugs ahead of stock retail and manual entries."""
    new_managed: list[str] = []
    seen_new: set[str] = set()
    for slug in managed_slugs:
        norm = slug.strip().lower()
        if not norm or norm in RETAIL_MOD_SLUGS or norm in seen_new:
            continue
        seen_new.add(norm)
        new_managed.append(slug.strip())

    prev_lower = {
        s.strip().lower()
        for s in previous_managed_slugs
        if s.strip() and s.strip().lower() not in RETAIL_MOD_SLUGS
    }
    drop_lower = seen_new | prev_lower

    preserved: list[str] = []
    seen_preserved: set[str] = set()
    for tok in existing_tokens:
        tok_slug = extract_mod_slug(tok)
        if tok_slug is not None and tok_slug in drop_lower:
            continue
        dedupe_key = tok_slug if tok_slug is not None else tok.strip().lower()
        if dedupe_key in seen_preserved:
            continue
        seen_preserved.add(dedupe_key)
        preserved.append(tok.strip())

    return [f"kpf:/mods/{slug}" for slug in new_managed] + preserved


def _read_mod_path_state(state_path: Path) -> dict | None:
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def sync_cam_user_cfg(
    cfg_path: Path | None,
    state_path: Path,
    managed_slugs: list[str],
    log_fn=None,
) -> bool:
    """Update cam_user.cfg mod_path cleanly while backing up prior state."""
    _log = log_fn or (lambda _m: None)
    if cfg_path is None or not cfg_path.is_file():
        _log(
            "Thief Remastered: cam_user.cfg not found in prefix - skipping mod_path sync "
            "(launch the game once so Nightdive creates cam_user.cfg)."
        )
        return False

    prior_state = _read_mod_path_state(state_path)
    prev_managed = set(prior_state.get("managed_slugs", [])) if prior_state else set()

    raw_text = _read_text_preserve_newlines(cfg_path)
    eol = "\r\n" if "\r\n" in raw_text else "\n"
    lines = raw_text.splitlines(keepends=True)
    line_idx, orig_line, existing_tokens = parse_mod_path_line(raw_text)

    if not managed_slugs and not prev_managed:
        return False

    merged_tokens = merge_mod_path_tokens(existing_tokens, managed_slugs, prev_managed)
    if not merged_tokens:
        if prior_state is not None:
            return restore_cam_user_cfg(cfg_path, state_path, log_fn=_log)
        return False

    new_line = "mod_path " + "+".join(merged_tokens)
    if line_idx is not None:
        line_ending = eol if lines[line_idx].endswith(("\r", "\n")) else ""
        lines[line_idx] = new_line + line_ending
    else:
        if lines and not lines[-1].endswith(("\r", "\n")):
            lines[-1] = lines[-1] + eol
        lines.append(new_line + eol)

    updated_text = "".join(lines)
    if updated_text != raw_text:
        _atomic_write_text(cfg_path, updated_text)

    recorded_orig = prior_state.get("original_line") if prior_state is not None else orig_line
    new_managed_lower: list[str] = []
    seen: set[str] = set()
    for slug in managed_slugs:
        norm = slug.strip().lower()
        if not norm or norm in RETAIL_MOD_SLUGS or norm in seen:
            continue
        seen.add(norm)
        new_managed_lower.append(norm)

    state_payload = {
        "original_line": recorded_orig,
        "managed_slugs": new_managed_lower,
        "last_written_line": new_line,
    }
    _atomic_write_text(state_path, json.dumps(state_payload, indent=2) + "\n")
    _log(
        f"Thief Remastered: synced cam_user.cfg mod_path ({len(new_managed_lower)} AMM mod(s))."
    )
    return True


def restore_cam_user_cfg(
    cfg_path: Path | None,
    state_path: Path,
    log_fn=None,
) -> bool:
    """Restore cam_user.cfg mod_path while respecting any external edits."""
    _log = log_fn or (lambda _m: None)
    if not state_path.is_file():
        return False

    state = _read_mod_path_state(state_path)
    if state is None:
        state_path.unlink(missing_ok=True)
        return False

    if cfg_path is not None and cfg_path.is_file():
        raw_text = _read_text_preserve_newlines(cfg_path)
        eol = "\r\n" if "\r\n" in raw_text else "\n"
        lines = raw_text.splitlines(keepends=True)
        line_idx, current_line, existing_tokens = parse_mod_path_line(raw_text)

        if line_idx is not None:
            orig_line = state.get("original_line")
            last_written = state.get("last_written_line")
            managed_set = {
                s.lower()
                for s in state.get("managed_slugs", [])
                if isinstance(s, str) and s.lower() not in RETAIL_MOD_SLUGS
            }

            if last_written is not None and current_line == last_written:
                if orig_line is None:
                    del lines[line_idx]
                else:
                    line_ending = eol if lines[line_idx].endswith(("\r", "\n")) else ""
                    lines[line_idx] = orig_line + line_ending
                updated_text = "".join(lines)
                if updated_text != raw_text:
                    _atomic_write_text(cfg_path, updated_text)
                _log("Thief Remastered: restored original cam_user.cfg mod_path.")
            else:
                remaining = [
                    tok
                    for tok in existing_tokens
                    if (slug := extract_mod_slug(tok)) is None or slug not in managed_set
                ]
                if not remaining and orig_line is None:
                    del lines[line_idx]
                else:
                    line_ending = eol if lines[line_idx].endswith(("\r", "\n")) else ""
                    rebuilt = "mod_path " + "+".join(remaining) if remaining else "mod_path"
                    lines[line_idx] = rebuilt + line_ending
                updated_text = "".join(lines)
                if updated_text != raw_text:
                    _atomic_write_text(cfg_path, updated_text)
                _log(
                    "Thief Remastered: removed AMM mods from cam_user.cfg while preserving manual edits."
                )

    state_path.unlink(missing_ok=True)
    return True


def has_local_files(root: Path | None) -> bool:
    """Return True when root contains any file inside a local/ folder."""
    if root is None or not root.is_dir():
        return False
    try:
        candidates = [
            child
            for child in root.iterdir()
            if child.is_dir() and child.name.lower() == "local"
        ]
    except OSError:
        return False

    for local_dir in candidates:
        for _dirpath, _dirnames, filenames in os.walk(local_dir):
            if filenames:
                return True
    return False


# ---------------------------------------------------------------------------
# Concrete AMM Game Handler
# ---------------------------------------------------------------------------

class ThiefRemasteredGame(ProfileVFSGameMixin, BaseGame):
    """Native AMM game handler for Thief: The Dark Project Remastered."""

    supports_game_instances = True
    mod_data_path = ""
    mod_data_root = "game"

    extra_open_locations = (
        ("Saved Games / Config", CAM_SAVED_GAMES_TEMPLATE),
    )

    profile_overridable_settings = (
        *BaseGame.profile_overridable_settings,
        *ProfileVFSGameMixin.vfs_profile_setting_keys,
    )

    def __init__(self) -> None:
        self._game_path: Path | None = None
        self._prefix_path: Path | None = None
        self._deploy_mode: LinkMode = LinkMode.HARDLINK
        self._staging_path: Path | None = None
        self.load_paths()

    # -----------------------------------------------------------------------
    # Identity
    # -----------------------------------------------------------------------

    @property
    def name(self) -> str:
        return "Thief: The Dark Project Remastered"

    @property
    def game_id(self) -> str:
        return "thief_the_dark_project_remastered"

    @property
    def exe_name(self) -> str:
        return "Thief1Remastered.exe"

    @property
    def steam_id(self) -> str:
        return "4200960"

    @property
    def nexus_game_domain(self) -> str:
        return "thiefthedarkprojectremastered"

    @property
    def default_deploy_mode(self) -> str:
        return "hardlink"

    @property
    def default_launch_args(self) -> list[str]:
        return ["-local"]

    @property
    def frameworks(self) -> dict[str, str]:
        return {
            "Mod Configuration Menu (MCM)": "local/menu/mcm.rml",
        }

    # -----------------------------------------------------------------------
    # Mod installation, routing, casing, and restore rules
    # -----------------------------------------------------------------------

    @property
    def mod_required_top_level_folders(self) -> set[str]:
        return {"mods", "local", "res", "fms"}

    @property
    def mod_auto_strip_until_required(self) -> bool:
        return True

    @property
    def mod_required_file_types(self) -> set[str]:
        return {".kpf"}

    @property
    def mod_install_as_is_if_no_match(self) -> bool:
        return True

    @property
    def restore_before_deploy(self) -> bool:
        return True

    @property
    def normalize_folder_case(self) -> bool:
        return True

    @property
    def filemap_casing(self) -> str:
        return "lower"

    @property
    def filemap_casing_pins(self) -> dict[str, str]:
        return {
            "mods": "mods",
            "local": "local",
            "res": "res",
            "fms": "fms",
        }

    @property
    def excluded_loose_filenames(self) -> set[str]:
        return {"*.txt", "*.md", "*.png", "*.jpg", "*.jpeg"}

    @property
    def conflict_detection_ignore_filenames(self) -> set[str]:
        return {"*read*.md", "*read*.txt"}

    @property
    def additional_install_logic(self) -> list:
        return [sort_loose_kpfs]

    @property
    def custom_routing_rules(self) -> list[CustomRule]:
        return [
            CustomRule(
                rule_id="thief_the_dark_project_remastered:loose_kpf",
                dest="mods",
                extensions=[".kpf"],
                loose_only=True,
                flatten=True,
            ),
            CustomRule(
                rule_id="thief_the_dark_project_remastered:loose_dll",
                dest="",
                filenames=["*-windows-x86_64.dll"],
                loose_only=True,
                flatten=True,
            ),
        ]

    @property
    def restore_whitelist(self) -> list[RestoreWhitelistRule]:
        return super().restore_whitelist + [
            RestoreWhitelistRule(
                path="mods",
                filenames=["t1rsfx.kpf", "thiefee.kpf", "t1fixed.kpf", "ttm_hd.kpf"],
            ),
            RestoreWhitelistRule(
                path="",
                filenames=["base.kpf", "thief.kpf", "t1vault.kpf", "cam_mod.ini"],
            ),
        ]

    # -----------------------------------------------------------------------
    # Paths & instance targets
    # -----------------------------------------------------------------------

    def get_game_path(self) -> Path | None:
        return self._game_path

    def get_mod_data_path(self) -> Path | None:
        return self._game_path

    def get_mod_staging_path(self) -> Path:
        if self._staging_path is not None:
            return self._staging_path / "mods"
        return get_profiles_dir() / self.name / "mods"

    def set_staging_path(self, path: "Path | str | None") -> None:
        self._staging_path = Path(path) if path else None
        self.save_paths()

    def get_prefix_path(self) -> Path | None:
        return self._prefix_path

    def set_prefix_path(self, path: "Path | str | None") -> None:
        self._prefix_path = Path(path) if path else None
        self.save_paths()

    def get_deploy_mode(self) -> LinkMode:
        return self._deploy_mode

    def set_deploy_mode(self, mode: LinkMode) -> None:
        self._deploy_mode = mode
        self.save_paths()

    def get_instance_write_targets(self) -> list[tuple[str, Path | None]]:
        return [
            *super().get_instance_write_targets(),
            ("Thief Remastered config", resolve_cam_user_cfg(self.get_prefix_path())),
        ]

    # -----------------------------------------------------------------------
    # Deployment & restore
    # -----------------------------------------------------------------------

    def _ordered_mod_kpfs(
        self,
        profile_dir: Path,
        exclude_mods: "set[str] | None" = None,
    ) -> list[str]:
        """Return deployed mods/*.kpf stems ordered by profile priority (winner first)."""
        from Utils.filegraph.deploy import legacy_rows

        mods = [
            entry.name
            for entry in read_modlist(profile_dir / "modlist.txt")
            if entry.enabled and not entry.is_separator
        ]
        rank = {name: idx for idx, name in enumerate(mods)}
        rank["[Overwrite]"] = -1
        unranked = len(mods)

        excluded = exclude_mods or set()
        best: dict[str, tuple[int, str]] = {}
        for rel, mod in legacy_rows():
            rl = rel.lower()
            if not rl.endswith(".kpf") or mod in excluded:
                continue
            if "/" not in rel:
                stem = Path(rel).stem
            elif rl.startswith("mods/") and "/" not in rel[len("mods/"):]:
                stem = Path(rel[len("mods/"):]).stem
            else:
                continue
            if not stem or stem.lower() in RETAIL_MOD_SLUGS:
                continue
            mod_rank = rank.get(mod, unranked)
            current = best.get(stem.lower())
            if current is None or mod_rank < current[0]:
                best[stem.lower()] = (mod_rank, stem)

        return [
            stem
            for _rank, stem in sorted(best.values(), key=lambda item: (item[0], item[1].lower()))
        ]

    def _sync_deployed_mod_path(
        self,
        filemap: Path,
        profile_dir: Path,
        exclude_mods: "set[str] | None",
        log_fn,
    ) -> None:
        if not load_plugin_settings().get("manage_mod_path", True):
            return
        cfg_path = resolve_cam_user_cfg(self.get_prefix_path())
        state_path = filemap.parent / MOD_PATH_STATE_FILENAME
        slugs = self._ordered_mod_kpfs(profile_dir, exclude_mods=exclude_mods)
        sync_cam_user_cfg(cfg_path, state_path, slugs, log_fn=log_fn)

    def deploy(
        self,
        log_fn=None,
        mode: LinkMode = LinkMode.HARDLINK,
        profile: str = "default",
        progress_fn=None,
    ) -> None:
        _log = log_fn or (lambda _m: None)
        if self._game_path is None:
            raise RuntimeError("Game path is not configured.")

        game_root = self._game_path
        filemap = self.get_effective_filemap_path()
        staging = self.get_effective_mod_staging_path()

        from Utils.filegraph.deploy import input_ready

        if not input_ready():
            raise RuntimeError(
                f"filemap.txt not found: {filemap}\n"
                "Run 'Build Filemap' before deploying."
            )

        profile_dir = self.get_profile_root() / "profiles" / profile
        _sep_deploy = load_separator_deploy_paths(profile_dir)
        _sep_entries = read_modlist(profile_dir / "modlist.txt") if _sep_deploy else []
        per_mod_raw = expand_separator_raw_deploy(_sep_deploy, _sep_entries) or None

        excluded_for_mod_path: set[str] = set(per_mod_raw or ())
        if _sep_deploy:
            excluded_for_mod_path.update(
                expand_separator_deploy_paths(_sep_deploy, _sep_entries)
            )

        if self.vfs_launch_enabled:
            self._deploy_vfs(
                profile=profile,
                filemap=filemap,
                staging=staging,
                log_fn=_log,
                progress_fn=progress_fn,
            )
            try:
                self._sync_deployed_mod_path(
                    filemap, profile_dir, excluded_for_mod_path or None, _log
                )
            except Exception as exc:
                _log(f"WARN: cam_user.cfg mod_path sync skipped: {exc}")
            return

        per_mod_strip = load_per_mod_strip_prefixes(profile_dir)
        per_mod_modes = expand_separator_link_modes(_sep_deploy, _sep_entries) or None

        projected = bool(getattr(self, "root_deploy_uses_filegraph_destinations", False))
        custom_rules = [] if projected else self.effective_custom_routing_rules
        custom_exclude: set[str] = set()
        if custom_rules:
            _log("Routing loose Thief files via custom rules ...")
            custom_exclude = deploy_custom_rules(
                filemap,
                game_root,
                staging,
                rules=custom_rules,
                mode=mode,
                strip_prefixes=self.mod_folder_strip_prefixes,
                per_mod_strip_prefixes=per_mod_strip,
                per_mod_link_modes=per_mod_modes,
                raw_mods=per_mod_raw,
                log_fn=_log,
                prefix_root=self.get_prefix_path(),
            )

        _log(f"Transferring mod files into game root ({mode.name}) ...")
        linked_mod, _ = deploy_filemap_to_root(
            filemap,
            game_root,
            staging,
            mode=mode,
            strip_prefixes=self.mod_folder_strip_prefixes,
            per_mod_strip_prefixes=per_mod_strip,
            log_fn=_log,
            progress_fn=progress_fn,
            exclude=custom_exclude or None,
            game=self,
            projected_destinations=projected,
        )

        try:
            self._sync_deployed_mod_path(
                filemap, profile_dir, excluded_for_mod_path or None, _log
            )
        except Exception as exc:
            _log(f"WARN: cam_user.cfg mod_path sync skipped: {exc}")

        _log(f"Deploy complete. {linked_mod} mod file(s) placed in game root.")

    def _has_deployed_local_files(self) -> bool:
        if self._game_path is None:
            return False
        root = self._game_path
        if self.vfs_launch_enabled:
            try:
                from Utils.vfs import effective_shadow_root

                root = effective_shadow_root(self)
            except RuntimeError:
                return False
        return has_local_files(root)

    def _external_launch_missing_local(self, _log) -> str | None:
        try:
            from Utils.executables.launch import (
                effective_steam_id,
                game_is_heroic_install,
                game_is_steam_install,
                heroic_app_names_for_launch,
            )

            if game_is_steam_install(self):
                from Utils.launchers.steam import (
                    add_steam_launch_option,
                    steam_launch_options,
                )

                sid = effective_steam_id(self) or self.steam_id
                missing = [
                    arg
                    for arg in self.default_launch_args
                    if arg not in steam_launch_options(sid).split()
                ]
                if not missing:
                    return None
                results = {arg: add_steam_launch_option(sid, arg) for arg in missing}
                added = [arg for arg in missing if results[arg] == "added"]
                if added:
                    _log(
                        f"Thief Remastered: added {' '.join(added)} to Steam Launch Options "
                        "- applies the next time Steam starts."
                    )
                local_res = results.get("-local")
                if local_res in (None, "added", "already"):
                    return None
                if local_res == "steam_running":
                    return (
                        "Launch Thief: The Dark Project Remastered with -local so mods under "
                        "local/ (such as MCM) load. Steam is running and would overwrite Launch "
                        "Options on exit - add -local in Properties -> Launch Options, or close "
                        "Steam and deploy again."
                    )
                return (
                    "Launch Thief: The Dark Project Remastered with -local so mods under "
                    "local/ load. Add -local in Steam Properties -> Launch Options."
                )

            if game_is_heroic_install(self):
                from Utils.launchers.heroic import (
                    add_heroic_launcher_arg,
                    heroic_launcher_args,
                )

                names = heroic_app_names_for_launch(self)
                existing = (heroic_launcher_args(names) or "").split()
                missing = [arg for arg in self.default_launch_args if arg not in existing]
                if not missing:
                    return None
                results = {arg: add_heroic_launcher_arg(names, arg) for arg in missing}
                added = [arg for arg in missing if results[arg]]
                if added:
                    _log(
                        f"Thief Remastered: added {' '.join(added)} to Heroic Game Arguments."
                    )
                if results.get("-local", True):
                    return None
                return (
                    "Launch Thief: The Dark Project Remastered with -local so mods under "
                    "local/ load. Add -local to Heroic Game Arguments (Settings -> Advanced)."
                )
        except Exception as exc:
            _log(f"Thief Remastered: -local launch-options check skipped ({exc})")
        return None

    def post_deploy(self, log_fn=None) -> None:
        _log = log_fn or (lambda _m: None)
        if not load_plugin_settings().get("check_local_launch_arg", True):
            return
        if not self._has_deployed_local_files():
            return
        warn = self._external_launch_missing_local(_log)
        if warn:
            _log(f"Thief Remastered: {warn}")
            if not self.deploy_launch_pending:
                self.add_deploy_warning(warn)

    def _restore_mod_path_state(self, filemap: Path, log_fn) -> None:
        state_path = filemap.parent / MOD_PATH_STATE_FILENAME
        cfg_path = resolve_cam_user_cfg(self.get_prefix_path())
        try:
            restore_cam_user_cfg(cfg_path, state_path, log_fn=log_fn)
        except Exception as exc:
            log_fn(f"WARN: cam_user.cfg mod_path restore failed: {exc}")

    def restore(self, log_fn=None, progress_fn=None) -> None:
        _log = log_fn or (lambda _m: None)
        if self._game_path is None:
            raise RuntimeError("Game path is not configured.")

        filemap = self.get_effective_filemap_path()
        game_root = self._game_path

        _profile_dir = self._active_profile_dir
        _entries = read_modlist(_profile_dir / "modlist.txt") if _profile_dir else []
        cleanup_custom_deploy_dirs(_profile_dir, _entries, log_fn=_log, game=self)

        _log("Restore: removing custom-routed files ...")
        restore_custom_rules(
            filemap,
            game_root,
            rules=[],
            log_fn=_log,
            prefix_root=self.get_prefix_path(),
        )

        self._restore_mod_path_state(filemap, _log)

        from Utils.vfs import cleanup_deployment, has_deployment_state

        if has_deployment_state(self):
            cleanup_deployment(self, preserve_upper=True, log_fn=_log)
            physical_state = (
                (filemap.parent / "filemap_deployed.txt").is_file()
                or (filemap.parent / "filemap_backup").is_dir()
            )
            if not physical_state:
                _log("Restore complete.")
                return
            _log("Restore: a physical deployment also remains; restoring it now ...")

        _log("Restore: removing mod files and restoring vanilla files ...")
        removed = restore_filemap_from_root(
            filemap,
            game_root,
            log_fn=_log,
            restore_whitelist=self.restore_whitelist_matcher(),
        )
        _log(f"Restore complete. {removed} mod file(s) removed from game root.")

    def post_clean_game_folder(self, log_fn=None) -> None:
        _log = log_fn or (lambda _m: None)
        filemap = self.get_effective_filemap_path()
        self._restore_mod_path_state(filemap, _log)
