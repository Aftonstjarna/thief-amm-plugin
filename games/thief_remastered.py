"""
thief_remastered.py
Amethyst Mod Manager Python game handler for Thief: The Dark Project Remastered.

Features beyond the JSON custom game definition:
  1. Smart loose .kpf routing on install (fms/ for fan missions vs mods/ for mods).
  2. Authoritative cam_mod.ini + cam_user.cfg mod_path and [VIP] uber_mod_path syncing
     mapped to AMM profile priority, preserving stock retail packs (t1rsfx, thiefee,
     t1fixed, ttm_hd) and manual/disabled (*) entries, with clean restore on undeploy.
  3. Non-destructive shared local/menu/lua/modscript.lua campaign & VIP switcher hook
     with cooperative thief._vip_providers sharing and MCM compatibility.
  4. Automatic -local launch option check (Steam localconfig.vdf / Heroic) gated on
     whether deployed files include anything under local/.
  5. Multi-instance opt-in declaring the Proton prefix cam_mod.ini and cam_user.cfg
     write targets.
"""

from __future__ import annotations

import hashlib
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
    "manage_vip_uber_mod_path": True,
    "manage_campaign_lua_hook": True,
    "auto_sort_kpf_on_install": True,
    "check_local_launch_arg": True,
}

RETAIL_MOD_SLUGS = frozenset({"t1rsfx", "thiefee", "t1fixed", "ttm_hd"})
SAVED_GAMES_REL = Path("drive_c/users/steamuser/Saved Games/Nightdive Studios/Thief Remastered")
CAM_USER_CFG_REL = SAVED_GAMES_REL / "cam_user.cfg"
CAM_MOD_INI_REL = SAVED_GAMES_REL / "cam_mod.ini"
CAM_SAVED_GAMES_TEMPLATE = (
    "{prefix}/drive_c/users/steamuser/Saved Games/Nightdive Studios/Thief Remastered"
)
MOD_PATH_STATE_FILENAME = "thief_mod_path_state.json"
CAM_MOD_INI_STATE_FILENAME = "thief_cam_mod_ini_state.json"
LUA_HOOK_REL = Path("local/menu/lua/modscript.lua")
LUA_HOOK_STATE_FILENAME = "thief_lua_hook_state.json"
LUA_HOOK_BEGIN = "-- >>> AMM_THIEF_CONTEXT_BEGIN >>>"
LUA_HOOK_END = "-- <<< AMM_THIEF_CONTEXT_END <<<"
UBER_MOD_BASE_TOKENS = ("./res", "kpf:/ubermod")
KEX_COMBINED_PATH_LIMIT = 63
BASE_CAMPAIGN_ALIASES = (
    "thief: the dark project",
    "the dark project",
    "thief",
    "thief.kpf",
    "base",
)

_MISS_FILE_RE = re.compile(r"^miss(\d+)\.mis$", re.IGNORECASE)
_MOD_PATH_LINE_RE = re.compile(r"^\s*mod_path(?:\s+(.*))?$", re.IGNORECASE)
_UBER_MOD_PATH_LINE_RE = re.compile(r"^\s*uber_mod_path(?:\s+(.*))?$", re.IGNORECASE)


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
# cam_user.cfg and cam_mod.ini mod_path / uber_mod_path management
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


def resolve_saved_games_dir(prefix: Path | None) -> Path | None:
    """Return the Saved Games/Nightdive Studios/Thief Remastered directory in a Proton/Wine prefix."""
    root = resolve_prefix_root(prefix)
    if root is None:
        return None
    steam_dir = root / SAVED_GAMES_REL
    if steam_dir.is_dir():
        return steam_dir
    users_dir = root / "drive_c" / "users"
    if users_dir.is_dir():
        skip_names = {"public", "default", "default user", "all users"}
        first_existing: Path | None = None
        for entry in sorted(users_dir.iterdir(), key=lambda p: p.name.lower()):
            if not entry.is_dir() or entry.name.lower() in skip_names:
                continue
            cand = entry / "Saved Games" / "Nightdive Studios" / "Thief Remastered"
            if not cand.is_dir():
                continue
            if (cand / "cam_mod.ini").is_file() or (cand / "cam_user.cfg").is_file():
                return cand
            if first_existing is None:
                first_existing = cand
        if first_existing is not None:
            return first_existing
    return steam_dir


def resolve_cam_user_cfg(prefix: Path | None) -> Path | None:
    """Return the cam_user.cfg path inside a Proton/Wine prefix, or None."""
    saved_dir = resolve_saved_games_dir(prefix)
    if saved_dir is None:
        return None
    return saved_dir / "cam_user.cfg"


def resolve_cam_mod_ini(prefix: Path | None) -> Path | None:
    """Return the cam_mod.ini path inside a Proton/Wine prefix, or None."""
    saved_dir = resolve_saved_games_dir(prefix)
    if saved_dir is None:
        return None
    return saved_dir / "cam_mod.ini"


def extract_mod_slug(token: str) -> str | None:
    """Extract lowercase mod slug from a cam_user.cfg / cam_mod.ini mod_path token."""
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


def parse_config_path_line(
    text: str, pattern: re.Pattern[str]
) -> tuple[int | None, str | None, list[str]]:
    """Find the first active matching key line, returning (index, stripped, tokens)."""
    lines = text.splitlines(keepends=True)
    for idx, line in enumerate(lines):
        stripped = line.rstrip("\r\n")
        lead = stripped.lstrip()
        if not lead or lead.startswith(";") or lead.startswith("//"):
            continue
        match = pattern.match(stripped)
        if match:
            raw_val = (match.group(1) or "").strip()
            tokens = [tok.strip() for tok in raw_val.split("+") if tok.strip()]
            return idx, stripped, tokens
    return None, None, []


def parse_mod_path_line(text: str) -> tuple[int | None, str | None, list[str]]:
    """Find the active mod_path line index, raw stripped line, and split tokens."""
    return parse_config_path_line(text, _MOD_PATH_LINE_RE)


def parse_uber_mod_path_line(text: str) -> tuple[int | None, str | None, list[str]]:
    """Find the active uber_mod_path line index, raw stripped line, and split tokens."""
    return parse_config_path_line(text, _UBER_MOD_PATH_LINE_RE)


def _normalize_managed_slugs(
    slugs: list[str] | tuple[str, ...],
    exclude_lower: set[str] | frozenset[str] = (),
) -> tuple[list[str], set[str]]:
    """Deduplicate non-retail mod slugs while preserving order."""
    out: list[str] = []
    seen: set[str] = set()
    blocked = set(RETAIL_MOD_SLUGS) | {s.strip().lower() for s in exclude_lower if s.strip()}
    for slug in slugs:
        clean = slug.strip()
        norm = clean.lower()
        if not norm or norm in blocked or norm in seen:
            continue
        seen.add(norm)
        out.append(clean)
    return out, seen


def _collect_preserved_tokens(
    existing_tokens: list[str], drop_lower: set[str] | frozenset[str]
) -> list[str]:
    """Filter out managed slugs from existing tokens while keeping retail and manual items."""
    preserved: list[str] = []
    seen: set[str] = set()
    for tok in existing_tokens:
        clean = tok.strip()
        if not clean:
            continue
        tok_slug = extract_mod_slug(clean)
        if tok_slug is not None and tok_slug in drop_lower:
            continue
        dedupe_key = tok_slug if tok_slug is not None else clean.lower()
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        preserved.append(clean)
    return preserved


def merge_mod_path_tokens(
    existing_tokens: list[str],
    managed_slugs: list[str],
    previous_managed_slugs: set[str] | frozenset[str] = (),
    disabled_slugs: list[str] | tuple[str, ...] = (),
) -> list[str]:
    """Merge active and campaign-only (*) mod slugs ahead of stock retail and manual entries."""
    new_managed, seen_new = _normalize_managed_slugs(managed_slugs)
    new_disabled, seen_disabled = _normalize_managed_slugs(
        disabled_slugs, exclude_lower=seen_new
    )
    prev_lower = {
        s.strip().lower()
        for s in previous_managed_slugs
        if s.strip() and s.strip().lower() not in RETAIL_MOD_SLUGS
    }
    drop_lower = seen_new | seen_disabled | prev_lower
    preserved = _collect_preserved_tokens(existing_tokens, drop_lower)

    return (
        [f"kpf:/mods/{slug}" for slug in new_managed]
        + [f"*kpf:/mods/{slug}" for slug in new_disabled]
        + preserved
    )


def merge_uber_mod_path_tokens(
    existing_tokens: list[str],
    vip_slugs: list[str],
    previous_vip_slugs: set[str] | frozenset[str] = (),
) -> list[str]:
    """Merge VIP kpf:/mods/ tokens ahead of existing uber_mod_path entries and base tokens."""
    new_vip, seen_vip = _normalize_managed_slugs(vip_slugs)
    prev_lower = {
        s.strip().lower()
        for s in previous_vip_slugs
        if s.strip() and s.strip().lower() not in RETAIL_MOD_SLUGS
    }
    preserved = _collect_preserved_tokens(existing_tokens, seen_vip | prev_lower)
    preserved_lower = {tok.lower() for tok in preserved}
    for base_tok in UBER_MOD_BASE_TOKENS:
        if base_tok.lower() not in preserved_lower:
            preserved.append(base_tok)
            preserved_lower.add(base_tok.lower())

    return [f"kpf:/mods/{slug}" for slug in new_vip] + preserved


def _read_json_state(state_path: Path) -> dict | None:
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def _set_token_line(
    lines: list[str],
    line_idx: int | None,
    new_line: str,
    eol: str,
) -> None:
    if line_idx is not None:
        line_ending = eol if lines[line_idx].endswith(("\r", "\n")) else ""
        lines[line_idx] = new_line + line_ending
        return
    if lines and not lines[-1].endswith(("\r", "\n")):
        lines[-1] = lines[-1] + eol
    lines.append(new_line + eol)


def _restore_token_line(
    lines: list[str],
    pattern: re.Pattern[str],
    key: str,
    orig_line: str | None,
    last_written: str | None,
    managed_set: set[str],
    eol: str,
) -> str | None:
    """Restore a single mod_path or uber_mod_path line in-place, returning mode used."""
    text = "".join(lines)
    line_idx, current_line, existing_tokens = parse_config_path_line(text, pattern)
    if line_idx is None:
        return None

    line_ending = eol if lines[line_idx].endswith(("\r", "\n")) else ""
    if last_written is not None and current_line == last_written:
        if orig_line is None:
            del lines[line_idx]
        else:
            lines[line_idx] = orig_line + line_ending
        return "exact"

    remaining = [
        tok
        for tok in existing_tokens
        if (slug := extract_mod_slug(tok)) is None or slug not in managed_set
    ]
    if not remaining and orig_line is None:
        del lines[line_idx]
    else:
        rebuilt = f"{key} " + "+".join(remaining) if remaining else key
        lines[line_idx] = rebuilt + line_ending
    return "surgical"


def sync_cam_user_cfg(
    cfg_path: Path | None,
    state_path: Path,
    managed_slugs: list[str],
    log_fn=None,
    disabled_slugs: list[str] | tuple[str, ...] = (),
) -> bool:
    """Update cam_user.cfg mod_path cleanly while backing up prior state."""
    _log = log_fn or (lambda _m: None)
    if cfg_path is None or not cfg_path.is_file():
        _log(
            "Thief Remastered: cam_user.cfg not found in prefix - skipping mod_path sync "
            "(launch the game once so Nightdive creates cam_user.cfg)."
        )
        return False

    prior_state = _read_json_state(state_path)
    prev_managed = set(prior_state.get("managed_slugs", [])) if prior_state else set()

    raw_text = _read_text_preserve_newlines(cfg_path)
    eol = "\r\n" if "\r\n" in raw_text else "\n"
    lines = raw_text.splitlines(keepends=True)
    line_idx, orig_line, existing_tokens = parse_mod_path_line(raw_text)

    if not managed_slugs and not disabled_slugs and not prev_managed:
        return False

    merged_tokens = merge_mod_path_tokens(
        existing_tokens, managed_slugs, prev_managed, disabled_slugs=disabled_slugs
    )
    if not merged_tokens:
        if prior_state is not None:
            return restore_cam_user_cfg(cfg_path, state_path, log_fn=_log)
        return False

    new_line = "mod_path " + "+".join(merged_tokens)
    _set_token_line(lines, line_idx, new_line, eol)

    updated_text = "".join(lines)
    if updated_text != raw_text:
        _atomic_write_text(cfg_path, updated_text)

    recorded_orig = prior_state.get("original_line") if prior_state is not None else orig_line
    _, seen_active = _normalize_managed_slugs(managed_slugs)
    _, seen_disabled = _normalize_managed_slugs(disabled_slugs, exclude_lower=seen_active)
    all_managed_lower = [
        tok.lower()
        for tok in (
            _normalize_managed_slugs(managed_slugs)[0]
            + _normalize_managed_slugs(disabled_slugs, exclude_lower=seen_active)[0]
        )
    ]

    state_payload = {
        "original_line": recorded_orig,
        "managed_slugs": all_managed_lower,
        "last_written_line": new_line,
    }
    _atomic_write_text(state_path, json.dumps(state_payload, indent=2) + "\n")
    _log(
        f"Thief Remastered: synced cam_user.cfg mod_path "
        f"({len(seen_active)} active, {len(seen_disabled)} campaign-inactive mod(s))."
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

    state = _read_json_state(state_path)
    if state is None:
        state_path.unlink(missing_ok=True)
        return False

    if cfg_path is not None and cfg_path.is_file():
        raw_text = _read_text_preserve_newlines(cfg_path)
        eol = "\r\n" if "\r\n" in raw_text else "\n"
        lines = raw_text.splitlines(keepends=True)
        managed_set = {
            s.lower()
            for s in state.get("managed_slugs", [])
            if isinstance(s, str) and s.lower() not in RETAIL_MOD_SLUGS
        }
        mode = _restore_token_line(
            lines,
            _MOD_PATH_LINE_RE,
            "mod_path",
            state.get("original_line"),
            state.get("last_written_line"),
            managed_set,
            eol,
        )
        if mode is not None:
            updated_text = "".join(lines)
            if updated_text != raw_text:
                _atomic_write_text(cfg_path, updated_text)
            if mode == "exact":
                _log("Thief Remastered: restored original cam_user.cfg mod_path.")
            else:
                _log(
                    "Thief Remastered: removed AMM mods from cam_user.cfg while preserving manual edits."
                )

    state_path.unlink(missing_ok=True)
    return True


def sync_cam_mod_ini(
    ini_path: Path | None,
    state_path: Path,
    managed_slugs: list[str],
    vip_slugs: list[str] = (),
    disabled_slugs: list[str] | tuple[str, ...] = (),
    sync_mod_path: bool = True,
    sync_uber: bool = True,
    log_fn=None,
) -> bool:
    """Update cam_mod.ini mod_path and uber_mod_path cleanly while backing up prior state."""
    _log = log_fn or (lambda _m: None)
    if ini_path is None or not ini_path.is_file():
        _log(
            "Thief Remastered: cam_mod.ini not found in prefix - skipping mod_path/uber_mod_path sync "
            "(launch the game once so Nightdive creates cam_mod.ini)."
        )
        return False

    prior_state = _read_json_state(state_path)
    prev_managed = set(prior_state.get("managed_slugs", [])) if prior_state else set()
    prev_vip = set(prior_state.get("managed_vip_slugs", [])) if prior_state else set()

    raw_text = _read_text_preserve_newlines(ini_path)
    eol = "\r\n" if "\r\n" in raw_text else "\n"
    lines = raw_text.splitlines(keepends=True)

    mod_idx, orig_mod_line, existing_mod_tokens = parse_mod_path_line(raw_text)
    uber_idx, orig_uber_line, existing_uber_tokens = parse_uber_mod_path_line(raw_text)

    want_mod = sync_mod_path and bool(managed_slugs or disabled_slugs or prev_managed)
    want_uber = sync_uber and bool(vip_slugs or prev_vip)

    if not want_mod and not want_uber:
        if prior_state is not None:
            return restore_cam_mod_ini(ini_path, state_path, log_fn=_log)
        return False

    new_mod_line: str | None = None
    new_mod_tokens = existing_mod_tokens
    active_list, seen_active = _normalize_managed_slugs(managed_slugs)
    disabled_list, _ = _normalize_managed_slugs(disabled_slugs, exclude_lower=seen_active)
    recorded_managed: list[str] = []

    if want_mod:
        new_mod_tokens = merge_mod_path_tokens(
            existing_mod_tokens,
            managed_slugs,
            prev_managed,
            disabled_slugs=disabled_slugs,
        )
        if new_mod_tokens:
            new_mod_line = "mod_path " + "+".join(new_mod_tokens)
            _set_token_line(lines, mod_idx, new_mod_line, eol)
            recorded_managed = [s.lower() for s in (active_list + disabled_list)]
        elif mod_idx is not None:
            _restore_token_line(
                lines,
                _MOD_PATH_LINE_RE,
                "mod_path",
                prior_state.get("original_mod_path_line") if prior_state else None,
                prior_state.get("last_written_mod_path") if prior_state else None,
                prev_managed,
                eol,
            )

    new_uber_line: str | None = None
    new_uber_tokens = existing_uber_tokens
    vip_list, _ = _normalize_managed_slugs(vip_slugs)
    recorded_vip: list[str] = []

    if want_uber:
        new_uber_tokens = merge_uber_mod_path_tokens(
            existing_uber_tokens,
            vip_slugs,
            prev_vip,
        )
        new_uber_line = "uber_mod_path " + "+".join(new_uber_tokens)
        uber_idx_cur, _, _ = parse_uber_mod_path_line("".join(lines))
        _set_token_line(lines, uber_idx_cur, new_uber_line, eol)
        recorded_vip = [s.lower() for s in vip_list]

    # Check KEX path entry cap on combined mod_path + uber_mod_path entries.
    final_mod_tokens = parse_mod_path_line("".join(lines))[2]
    final_uber_tokens = parse_uber_mod_path_line("".join(lines))[2]
    combined_count = len(final_mod_tokens) + len(final_uber_tokens)
    if combined_count > KEX_COMBINED_PATH_LIMIT:
        _log(
            f"WARN: Thief Remastered mod_path + uber_mod_path total {combined_count} paths "
            f"(KEX limit is {KEX_COMBINED_PATH_LIMIT}); disable unused mods or VIP overrides."
        )

    updated_text = "".join(lines)
    if updated_text != raw_text:
        _atomic_write_text(ini_path, updated_text)

    if not recorded_managed and not recorded_vip:
        state_path.unlink(missing_ok=True)
        return True

    state_payload = {
        "original_mod_path_line": (
            prior_state.get("original_mod_path_line")
            if prior_state is not None and "original_mod_path_line" in prior_state
            else orig_mod_line
        ),
        "original_uber_mod_path_line": (
            prior_state.get("original_uber_mod_path_line")
            if prior_state is not None and "original_uber_mod_path_line" in prior_state
            else orig_uber_line
        ),
        "managed_slugs": recorded_managed,
        "managed_vip_slugs": recorded_vip,
        "last_written_mod_path": new_mod_line,
        "last_written_uber_mod_path": new_uber_line,
    }
    _atomic_write_text(state_path, json.dumps(state_payload, indent=2) + "\n")
    _log(
        f"Thief Remastered: synced cam_mod.ini ({len(active_list)} active, "
        f"{len(disabled_list)} campaign-inactive, {len(recorded_vip)} VIP)."
    )
    return True


def restore_cam_mod_ini(
    ini_path: Path | None,
    state_path: Path,
    log_fn=None,
) -> bool:
    """Restore cam_mod.ini mod_path and uber_mod_path while keeping manual edits."""
    _log = log_fn or (lambda _m: None)
    if not state_path.is_file():
        return False

    state = _read_json_state(state_path)
    if state is None:
        state_path.unlink(missing_ok=True)
        return False

    if ini_path is not None and ini_path.is_file():
        raw_text = _read_text_preserve_newlines(ini_path)
        eol = "\r\n" if "\r\n" in raw_text else "\n"
        lines = raw_text.splitlines(keepends=True)

        managed_set = {
            s.lower()
            for s in state.get("managed_slugs", [])
            if isinstance(s, str) and s.lower() not in RETAIL_MOD_SLUGS
        }
        vip_set = {
            s.lower()
            for s in state.get("managed_vip_slugs", [])
            if isinstance(s, str) and s.lower() not in RETAIL_MOD_SLUGS
        }

        mod_mode = None
        if managed_set or state.get("last_written_mod_path") is not None:
            mod_mode = _restore_token_line(
                lines,
                _MOD_PATH_LINE_RE,
                "mod_path",
                state.get("original_mod_path_line"),
                state.get("last_written_mod_path"),
                managed_set,
                eol,
            )

        uber_mode = None
        if vip_set or state.get("last_written_uber_mod_path") is not None:
            uber_mode = _restore_token_line(
                lines,
                _UBER_MOD_PATH_LINE_RE,
                "uber_mod_path",
                state.get("original_uber_mod_path_line"),
                state.get("last_written_uber_mod_path"),
                vip_set,
                eol,
            )

        updated_text = "".join(lines)
        if updated_text != raw_text:
            _atomic_write_text(ini_path, updated_text)

        if mod_mode == "exact" or uber_mode == "exact":
            _log("Thief Remastered: restored original cam_mod.ini paths.")
        elif mod_mode is not None or uber_mode is not None:
            _log(
                "Thief Remastered: removed AMM entries from cam_mod.ini while preserving manual edits."
            )

    state_path.unlink(missing_ok=True)
    return True


# ---------------------------------------------------------------------------
# Separator directives, campaign discovery, VIP risk audit, and shared Lua hook
# ---------------------------------------------------------------------------

def parse_separator_directive(separator_name: str) -> tuple[str, str | None]:
    """Parse an AMM separator name into (scope_kind, target_campaign_or_None)."""
    cleaned = separator_name.strip()
    if cleaned.lower().endswith("_separator"):
        cleaned = cleaned[:-len("_separator")].strip()
    if cleaned.startswith("[") and cleaned.endswith("]") and len(cleaned) >= 2:
        cleaned = cleaned[1:-1].strip()

    low = cleaned.lower()
    if low in ("vip", "vip mods", "vip overrides"):
        return "vip", None

    for prefix in ("campaign vip:", "fm vip:", "vip:"):
        if low.startswith(prefix):
            target = cleaned[len(prefix):].strip()
            return ("campaign_vip", target) if target else ("vip", None)

    for prefix in ("campaign:", "fm:"):
        if low.startswith(prefix):
            target = cleaned[len(prefix):].strip()
            return ("campaign", target) if target else ("normal", None)

    return "normal", None


def inspect_kpf_vip_risks(kpf_path: Path) -> list[str]:
    """Return sorted .dml / .nut member paths inside a .kpf that risk double-loading in VIP mode."""
    try:
        with zipfile.ZipFile(kpf_path, "r") as zf:
            risky = [
                name.replace("\\", "/")
                for name in zf.namelist()
                if name and not name.endswith("/") and name.lower().endswith((".dml", ".nut"))
            ]
    except (OSError, zipfile.BadZipFile):
        return []
    return sorted(risky, key=str.lower)


def _read_json_from_archive(archive_path: Path, target_basename: str) -> dict | None:
    target_low = target_basename.lower()
    try:
        with zipfile.ZipFile(archive_path, "r") as zf:
            for member in zf.namelist():
                norm = member.replace("\\", "/").strip("/")
                if norm.rsplit("/", 1)[-1].lower() == target_low:
                    info = zf.getinfo(member)
                    if info.file_size > 1048576:
                        return None
                    raw = zf.read(member).decode("utf-8", errors="replace")
                    parsed = json.loads(raw)
                    return parsed if isinstance(parsed, dict) else None
    except (OSError, zipfile.BadZipFile, ValueError, TypeError):
        return None
    return None


def _campaign_meta_aliases(meta: dict | None) -> list[str]:
    if not meta:
        return []
    out: list[str] = []
    for key in ("title", "name"):
        val = meta.get(key)
        if isinstance(val, str) and val.strip():
            out.append(val.strip().lower())
    return out


def discover_installed_campaigns(game_root: Path | None) -> list[dict]:
    """Discover base, local fms/, and Steam Workshop campaigns under game_root."""
    if game_root is None or not game_root.is_dir():
        return []

    campaigns: list[dict] = []

    base_aliases = list(BASE_CAMPAIGN_ALIASES)
    for kpf in sorted(game_root.glob("*.kpf"), key=lambda p: p.name.lower()):
        meta = _read_json_from_archive(kpf, "campaigninfo.json")
        if meta or kpf.name.lower() == "thief.kpf":
            aliases = list(dict.fromkeys(base_aliases + _campaign_meta_aliases(meta) + [f"base:{kpf.name.lower()}"]))
            campaigns.append(
                {
                    "id": f"base:{kpf.name.lower()}",
                    "source": "base",
                    "title": (meta or {}).get("title") or "Thief: The Dark Project",
                    "aliases": aliases,
                }
            )
            break
    else:
        campaigns.append(
            {
                "id": "base:thief.kpf",
                "source": "base",
                "title": "Thief: The Dark Project",
                "aliases": base_aliases,
            }
        )

    fms_dir = game_root / "fms"
    if fms_dir.is_dir():
        for entry in sorted(fms_dir.iterdir(), key=lambda p: p.name.lower()):
            if not entry.is_file() or entry.suffix.lower() not in (".kpf", ".zip"):
                continue
            fname = entry.name.lower()
            stem = entry.stem.lower()
            meta = _read_json_from_archive(entry, "campaigninfo.json")
            aliases = list(
                dict.fromkeys(
                    [fname, f"fms/{fname}", stem, f"fms/{stem}"]
                    + _campaign_meta_aliases(meta)
                )
            )
            campaigns.append(
                {
                    "id": f"local:{fname}",
                    "source": "local",
                    "title": (meta or {}).get("title") or entry.stem,
                    "aliases": aliases,
                }
            )

    if (
        game_root.parent.name.lower() == "common"
        and game_root.parent.parent.name.lower() == "steamapps"
    ):
        workshop_dir = game_root.parent.parent / "workshop/content/4200960"
        if workshop_dir.is_dir():
            for folder in sorted(workshop_dir.iterdir(), key=lambda p: p.name.lower()):
                if not folder.is_dir() or not folder.name.isdigit():
                    continue
                archives = sorted(
                    (
                        p
                        for p in folder.rglob("*")
                        if p.is_file() and p.suffix.lower() in (".kpf", ".zip")
                    ),
                    key=lambda p: p.name.lower(),
                )
                if len(archives) != 1:
                    continue
                meta = _read_json_from_archive(archives[0], "campaigninfo.json")
                if not meta:
                    continue
                wid = f"workshop:{folder.name}"
                aliases = list(dict.fromkeys([wid] + _campaign_meta_aliases(meta)))
                campaigns.append(
                    {
                        "id": wid,
                        "source": "workshop",
                        "title": meta.get("title") or wid,
                        "aliases": aliases,
                    }
                )

    return campaigns


def _resolve_campaign_aliases(
    target: str, campaigns: list[dict]
) -> list[str]:
    """Match a separator campaign target to all known runtime aliases."""
    low = target.strip().lower()
    if not low:
        return []
    for cand in campaigns:
        if low in cand["aliases"] or low == cand["id"].lower():
            return list(dict.fromkeys(cand["aliases"]))
    stem = Path(low).stem
    for cand in campaigns:
        if stem in cand["aliases"]:
            return list(dict.fromkeys(cand["aliases"]))
    return [low]


def _lua_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _lua_array(items: list[str]) -> str:
    return "{" + ", ".join(_lua_str(item) for item in items) + "}"


def render_shared_lua_hook(plan: dict) -> str:
    """Render the self-contained AMM shared campaign/VIP block for local/menu/lua/modscript.lua."""
    managed_paths = [f"kpf:/mods/{s.lower()}" for s in plan.get("all_managed", [])]
    default_active = [f"kpf:/mods/{s.lower()}" for s in plan.get("default_active", [])]
    default_vip = [f"kpf:/mods/{s.lower()}" for s in plan.get("default_vip", [])]
    campaign_plans: dict[str, dict[str, list[str]]] = plan.get("campaign_plans", {})
    known_campaigns: list[str] = sorted(
        {
            *(k.lower() for k in plan.get("known_campaigns", [])),
            *(k.lower() for k in campaign_plans.keys()),
        }
    )
    has_campaign_plans = "true" if campaign_plans else "false"

    plan_entries: list[str] = []
    for alias in sorted(campaign_plans.keys()):
        cplan = campaign_plans[alias]
        c_active = [f"kpf:/mods/{s.lower()}" for s in cplan.get("active", [])]
        c_vip = [f"kpf:/mods/{s.lower()}" for s in cplan.get("vip", [])]
        plan_entries.append(
            f"        [{_lua_str(alias.lower())}] = "
            f"{{active = {_lua_array(c_active)}, vip = {_lua_array(c_vip)}}},"
        )
    plans_body = "\n".join(plan_entries)
    known_entries = "\n".join(
        f"        [{_lua_str(alias)}] = true," for alias in known_campaigns
    )

    lines = [
        LUA_HOOK_BEGIN,
        "-- Adapted from Thief VIP Mod Manager by RicViper (MIT License).",
        "-- Managed by Amethyst Mod Manager (thief_remastered_handler). Do not edit inside markers.",
        "do",
        f"    local amm_managed = {_lua_array(managed_paths)}",
        "    local amm_set = {}",
        "    for _, id in ipairs(amm_managed) do amm_set[id] = true end",
        f"    local amm_has_campaign_plans = {has_campaign_plans}",
        f"    local amm_default = {{active = {_lua_array(default_active)}, vip = {_lua_array(default_vip)}}}",
        "    local amm_plans = {",
        plans_body,
        "    }",
        "    local amm_known_campaigns = {",
        known_entries,
        "    }",
        "",
        "    local function log(s) print(\"[AMM CONTEXT] \" .. tostring(s)) end",
        "    local function mod_key(p) return tostring(p or \"\"):gsub(\"^%*\", \"\"):lower() end",
        "    local function read_mods_model(init)",
        "        local top = kex.get_document_from_top(0)",
        "        if not top or not top.document then error(\"no document\") end",
        "        local doc = top.document",
        "        local parent = doc:QuerySelector(\"body\") or doc",
        "        local host",
        "        local rows, seq = {}, {}",
        "        local ok, err = pcall(function()",
        "            if init then shock2.mods_enable(\"\") end",
        "            host = parent:AppendChild(doc:CreateElement(\"div\"))",
        "            host:SetAttribute(\"style\", \"position:absolute;left:-10000px;width:1px;height:1px;\")",
        "            host.inner_rml = '<div data-model=\"shock2_mods\"><span data-for=\"installed_mods\" data-attr-modname=\"it.name\" data-class-amm_enabled=\"it.enabled\"></span></div>'",
        "            rmlui.contexts.main:Update()",
        "            for _, row in ipairs(host:GetElementsByTagName(\"span\") or {}) do",
        "                local p = row.attributes.modname",
        "                if type(p) == \"string\" and p ~= \"\" then",
        "                    local id = mod_key(p)",
        "                    if not rows[id] then",
        "                        seq[#seq + 1] = id",
        "                        rows[id] = {raw = p, enabled = row:IsClassSet(\"amm_enabled\"), pos = #seq}",
        "                    end",
        "                end",
        "            end",
        "        end)",
        "        if host then pcall(function() parent:RemoveChild(host) end) end",
        "        if not ok then error(err) end",
        "        return rows, seq",
        "    end",
        "",
        "    if thief then",
        "        thief._vip_providers = thief._vip_providers or {}",
        "        thief._vip_provider_order = thief._vip_provider_order or {}",
        "        if type(thief._vip_register_provider) ~= \"function\" then",
        "            thief._vip_register_provider = function(id, fn)",
        "                if type(id) ~= \"string\" or id == \"\" or type(fn) ~= \"function\" then return end",
        "                if thief._vip_providers[id] == nil then",
        "                    thief._vip_provider_order[#thief._vip_provider_order + 1] = id",
        "                end",
        "                thief._vip_providers[id] = fn",
        "            end",
        "        end",
        "        if type(thief._vip_apply) ~= \"function\" then",
        "            thief._vip_apply = function(campaign_name, rows_opt)",
        "                local rows = rows_opt or read_mods_model(true)",
        "                local combined, seen = {}, {}",
        "                local function push_tok(tok, raw_rows)",
        "                    if type(tok) ~= \"string\" or tok == \"\" then return end",
        "                    local low = tok:lower()",
        "                    if seen[low] then return end",
        "                    if low:match(\"^kpf:/mods/[a-z0-9_.%-]+$\") or low:match(\"^workshop:%d+$\") then",
        "                        local r = raw_rows[low]",
        "                        if not r or not r.enabled then",
        "                            log(\"VIP skip unmounted \" .. tok)",
        "                            return",
        "                        end",
        "                        tok = r.raw",
        "                    elseif not low:match(\"^%./[a-z0-9_./%-]+$\") and low ~= \"kpf:/ubermod\" then",
        "                        error(\"unsafe VIP path \" .. tok)",
        "                    end",
        "                    seen[low] = true",
        "                    combined[#combined + 1] = tok",
        "                end",
        "                for _, pid in ipairs(thief._vip_provider_order) do",
        "                    local fn = thief._vip_providers[pid]",
        "                    if type(fn) == \"function\" then",
        "                        local ok, items = pcall(fn, campaign_name, rows)",
        "                        if ok and type(items) == \"table\" then",
        "                            for _, p in ipairs(items) do push_tok(p, rows) end",
        "                        elseif not ok then",
        "                            log(\"provider error \" .. tostring(pid) .. \": \" .. tostring(items))",
        "                        end",
        "                    end",
        "                end",
        "                push_tok(\"./res\", rows)",
        "                push_tok(\"kpf:/ubermod\", rows)",
        "                local chain = table.concat(combined, \"+\")",
        "                kex.execute(\"set uber_mod_path \" .. chain)",
        "                log(\"VIP \" .. tostring(campaign_name or \"default\") .. \" \" .. chain)",
        "            end",
        "        end",
        "        thief._vip_register_provider(\"amm\", function(campaign_name)",
        "            local key = tostring(campaign_name or \"\"):lower()",
        "            local plan = amm_plans[key] or amm_default",
        "            return plan.vip or {}",
        "        end)",
        "    end",
        "",
        "    local function plan_for(name)",
        "        local key = tostring(name or \"\"):lower()",
        "        return amm_plans[key] or amm_default, key",
        "    end",
        "",
        "    local function sync(name)",
        "        local plan, key = plan_for(name)",
        "        if not amm_has_campaign_plans then",
        "            if thief and thief._vip_apply then thief._vip_apply(key, nil) end",
        "            return",
        "        end",
        "        local rows = read_mods_model(true)",
        "        local wanted, changed = {}, false",
        "        for _, id in ipairs(plan.active) do wanted[id] = true end",
        "        for _, id in ipairs(amm_managed) do",
        "            local row = rows[id]",
        "            if row then",
        "                local want = wanted[id] == true",
        "                if row.enabled ~= want then",
        "                    if want then shock2.mods_enable(row.raw) else shock2.mods_disable(row.raw) end",
        "                    changed = true",
        "                end",
        "            end",
        "        end",
        "        local steps = 0",
        "        for i, id in ipairs(plan.active) do",
        "            local current, seq = read_mods_model(false)",
        "            local row = current[id]",
        "            if row and row.enabled then",
        "                local desired = 1",
        "                if i > 1 and current[plan.active[i - 1]] then",
        "                    desired = current[plan.active[i - 1]].pos + 1",
        "                end",
        "                while row.pos > desired do",
        "                    if steps >= 1953 then error(\"sort limit\") end",
        "                    local prior = seq[row.pos - 1]",
        "                    if not prior or not amm_set[prior] then break end",
        "                    local old = row.pos",
        "                    shock2.mods_sort_up(row.raw)",
        "                    current, seq = read_mods_model(false)",
        "                    row = current[id]",
        "                    if not row or row.pos >= old then error(\"sort did not advance \" .. id) end",
        "                    changed = true",
        "                    steps = steps + 1",
        "                end",
        "            end",
        "        end",
        "        local staged = changed and read_mods_model(false) or rows",
        "        if changed then",
        "            log(\"apply campaign=\" .. key .. \"; sort steps=\" .. steps)",
        "            shock2.mods_apply()",
        "        end",
        "        if thief and thief._vip_apply then thief._vip_apply(key, staged) end",
        "    end",
        "",
        "    local function startup_name(doc)",
        "        local parent = doc:QuerySelector(\"body\") or doc",
        "        local host",
        "        local ok, value = pcall(function()",
        "            host = parent:AppendChild(doc:CreateElement(\"div\"))",
        "            host:SetAttribute(\"style\", \"position:absolute;left:-10000px;width:1px;height:1px;\")",
        "            host.inner_rml = '<div data-model=\"campaigns\"><span data-attr-fmname=\"selected_campaign.name\"></span></div>'",
        "            rmlui.contexts.main:Update()",
        "            local rows = host:GetElementsByTagName(\"span\") or {}",
        "            local row = rows[1]",
        "            local name = row and row.attributes.fmname",
        "            if type(name) == \"string\" and name ~= \"\" then return name end",
        "            return nil",
        "        end)",
        "        if host then pcall(function() parent:RemoveChild(host) end) end",
        "        if not ok then error(value) end",
        "        return value",
        "    end",
        "",
        "    local busy = false",
        "    local function startup(doc)",
        "        if busy or not thief or thief._amm_ctx_startup_done then return end",
        "        if not doc or not doc:QuerySelector(\"main_campaign\") then return end",
        "        thief._amm_ctx_startup_done = true",
        "        busy = true",
        "        local ok, err = pcall(function()",
        "            local name = startup_name(doc)",
        "            if not name and type(thief.build_campaign_list) == \"function\" then",
        "                thief.build_campaign_list()",
        "                name = startup_name(doc)",
        "            end",
        "            if not name then",
        "                if thief._vip_apply then thief._vip_apply(\"\", nil) end",
        "                return",
        "            end",
        "            local key = name:lower()",
        "            if next(amm_known_campaigns) ~= nil and not amm_known_campaigns[key] and not amm_plans[key] then",
        "                log(\"startup fallback default for \" .. key)",
        "            end",
        "            sync(name)",
        "        end)",
        "        busy = false",
        "        if not ok then",
        "            pcall(function() kex.execute(\"set uber_mod_path ./res+kpf:/ubermod\") end)",
        "            log(\"STARTUP ERROR \" .. tostring(err))",
        "        end",
        "    end",
        "",
        "    if thief and not thief._amm_ctx_hooked and thief.select_campaign ~= nil then",
        "        local original_select = thief.select_campaign",
        "        thief.select_campaign = function(name)",
        "            local result = original_select(name)",
        "            thief._amm_ctx_startup_done = true",
        "            if not busy then",
        "                busy = true",
        "                local ok, err = pcall(sync, name)",
        "                busy = false",
        "                if not ok then",
        "                    pcall(function() kex.execute(\"set uber_mod_path ./res+kpf:/ubermod\") end)",
        "                    log(\"ERROR \" .. tostring(err))",
        "                end",
        "            end",
        "            return result",
        "        end",
        "        thief._amm_ctx_hooked = true",
        "        log(\"installed\")",
        "    end",
        "",
        "    if thief and main and type(main.on_show) == \"function\" and not main._amm_ctx_show_hook then",
        "        local original_show = main.on_show",
        "        main.on_show = function(doc)",
        "            local result = original_show(doc)",
        "            startup(doc)",
        "            return result",
        "        end",
        "        main._amm_ctx_show_hook = true",
        "    end",
        "end",
        LUA_HOOK_END,
    ]
    return "\n".join(line for line in lines if line != "" or True) + "\n"


def strip_lua_hook_text(text: str) -> tuple[str, bool]:
    """Remove the AMM marker block from modscript.lua text while keeping all other lines."""
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    inside = False
    found = False
    for line in lines:
        stripped = line.strip()
        if not inside and stripped == LUA_HOOK_BEGIN:
            inside = True
            found = True
            continue
        if inside:
            if stripped == LUA_HOOK_END:
                inside = False
            continue
        out.append(line)

    if not found:
        return text, False

    cleaned = "".join(out)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).rstrip()
    return (cleaned + "\n") if cleaned else "", True


def merge_lua_hook_text(existing_text: str, block_text: str) -> str:
    """Replace or append the AMM marker block in modscript.lua without disturbing existing code."""
    cleaned, _ = strip_lua_hook_text(existing_text)
    block = block_text.rstrip() + "\n"
    if not cleaned.strip():
        return block
    return cleaned.rstrip() + "\n\n" + block


def install_shared_lua_hook(
    target_root: Path,
    state_path: Path,
    plan: dict,
    log_fn=None,
) -> bool:
    """Write or update AMM's non-destructive block in local/menu/lua/modscript.lua."""
    _log = log_fn or (lambda _m: None)
    lua_path = target_root / LUA_HOOK_REL
    existed = lua_path.is_file()
    existing_text = _read_text_preserve_newlines(lua_path) if existed else ""
    prior_state = _read_json_state(state_path)
    created_file = (
        bool(prior_state.get("created_file"))
        if prior_state is not None and "created_file" in prior_state
        else not existed
    )

    block = render_shared_lua_hook(plan)
    merged = merge_lua_hook_text(existing_text, block)
    if merged != existing_text or not existed:
        _atomic_write_text(lua_path, merged)

    state_payload = {
        "created_file": created_file,
        "block_sha256": hashlib.sha256(block.encode("utf-8")).hexdigest(),
    }
    _atomic_write_text(state_path, json.dumps(state_payload, indent=2) + "\n")
    _log("Thief Remastered: updated shared local/menu/lua/modscript.lua campaign/VIP hook.")
    return True


def _prune_empty_local_dirs(target_root: Path) -> None:
    for rel in ("local/menu/lua", "local/menu", "local"):
        candidate = target_root / rel
        if candidate.is_dir():
            try:
                candidate.rmdir()
            except OSError:
                break


def remove_shared_lua_hook(
    target_root: Path | None,
    state_path: Path,
    log_fn=None,
) -> bool:
    """Remove only the AMM marker block from local/menu/lua/modscript.lua."""
    _log = log_fn or (lambda _m: None)
    if target_root is None:
        state_path.unlink(missing_ok=True)
        return False

    lua_path = target_root / LUA_HOOK_REL
    state = _read_json_state(state_path)
    removed = False

    if lua_path.is_file():
        raw_text = _read_text_preserve_newlines(lua_path)
        cleaned, found = strip_lua_hook_text(raw_text)
        if found:
            removed = True
            if cleaned.strip():
                _atomic_write_text(lua_path, cleaned)
                _log(
                    "Thief Remastered: removed AMM hook block from local/menu/lua/modscript.lua "
                    "while preserving existing code."
                )
            else:
                lua_path.unlink(missing_ok=True)
                _prune_empty_local_dirs(target_root)
                _log("Thief Remastered: removed AMM local/menu/lua/modscript.lua hook.")
        elif state and state.get("created_file") and not raw_text.strip():
            lua_path.unlink(missing_ok=True)
            _prune_empty_local_dirs(target_root)
            removed = True

    state_path.unlink(missing_ok=True)
    return removed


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
            ("Thief Remastered mod config", resolve_cam_mod_ini(self.get_prefix_path())),
            ("Thief Remastered config", resolve_cam_user_cfg(self.get_prefix_path())),
        ]

    # -----------------------------------------------------------------------
    # Deployment & restore
    # -----------------------------------------------------------------------

    def _effective_deploy_root(self) -> Path | None:
        root = self._game_path
        if root is None:
            return None
        if self.vfs_launch_enabled:
            try:
                from Utils.vfs import effective_shadow_root

                return effective_shadow_root(self)
            except RuntimeError:
                return None
        return root

    def _build_deployment_plan(
        self,
        profile_dir: Path,
        exclude_mods: "set[str] | None" = None,
    ) -> dict:
        """Build boot and per-campaign mod_path / VIP plans from modlist.txt and legacy_rows()."""
        from Utils.filegraph.deploy import legacy_rows

        modlist_path = profile_dir / "modlist.txt"
        entries = read_modlist(modlist_path) if profile_dir else []
        mod_rank: dict[str, int] = {"[Overwrite]": -1}
        mod_scope: dict[str, tuple[str, str | None]] = {"[Overwrite]": ("normal", None)}
        current_scope: tuple[str, str | None] = ("normal", None)

        rank_idx = 0
        for entry in entries:
            if entry.is_separator:
                current_scope = parse_separator_directive(entry.name)
                continue
            if not entry.enabled:
                continue
            mod_rank[entry.name] = rank_idx
            mod_scope[entry.name] = current_scope
            rank_idx += 1

        unranked = rank_idx
        excluded = exclude_mods or set()
        # stem.lower() -> (rank, stem, mod_name, rel)
        best: dict[str, tuple[int, str, str, str]] = {}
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
            r = mod_rank.get(mod, unranked)
            cur = best.get(stem.lower())
            if cur is None or r < cur[0]:
                best[stem.lower()] = (r, stem, mod, rel)

        ordered_items = sorted(best.values(), key=lambda item: (item[0], item[1].lower()))
        discovered = discover_installed_campaigns(self._game_path)

        global_normal: list[tuple[int, str]] = []
        global_vip: list[tuple[int, str]] = []
        # alias -> list of (rank, stem, is_vip)
        scoped_buckets: dict[str, list[tuple[int, str, bool]]] = {}
        vip_kpf_paths: dict[str, Path] = {}

        game_root = self._effective_deploy_root() or self._game_path
        for r, stem, mod_name, rel in ordered_items:
            scope_kind, scope_target = mod_scope.get(mod_name, ("normal", None))
            if scope_kind in ("vip", "campaign_vip") and game_root is not None:
                candidate = game_root / rel
                if candidate.is_file():
                    vip_kpf_paths[stem] = candidate

            if scope_kind == "normal":
                global_normal.append((r, stem))
            elif scope_kind == "vip":
                global_vip.append((r, stem))
            elif scope_kind in ("campaign", "campaign_vip") and scope_target:
                aliases = _resolve_campaign_aliases(scope_target, discovered)
                is_vip = scope_kind == "campaign_vip"
                for alias in aliases:
                    scoped_buckets.setdefault(alias.lower(), []).append((r, stem, is_vip))

        def _combine_sorted(parts: list[tuple[int, str]]) -> list[str]:
            seen: set[str] = set()
            out: list[str] = []
            for _r, stem in sorted(parts, key=lambda it: (it[0], it[1].lower())):
                low = stem.lower()
                if low not in seen:
                    seen.add(low)
                    out.append(stem)
            return out

        default_active = _combine_sorted(global_normal + global_vip)
        default_vip = _combine_sorted(global_vip)
        default_active_lower = {s.lower() for s in default_active}

        campaign_plans: dict[str, dict[str, list[str]]] = {}
        for alias, extras in scoped_buckets.items():
            c_active = _combine_sorted(
                global_normal + global_vip + [(r, s) for r, s, _v in extras]
            )
            c_vip = _combine_sorted(
                global_vip + [(r, s) for r, s, is_v in extras if is_v]
            )
            campaign_plans[alias] = {"active": c_active, "vip": c_vip}

        all_managed = [stem for _r, stem, _m, _rel in ordered_items]
        disabled_on_boot = [s for s in all_managed if s.lower() not in default_active_lower]
        known_campaigns = sorted(
            {
                *(a.lower() for c in discovered for a in c["aliases"]),
                *(a.lower() for a in campaign_plans.keys()),
            }
        )

        return {
            "default_active": default_active,
            "default_vip": default_vip,
            "campaign_plans": campaign_plans,
            "all_managed": all_managed,
            "disabled_on_boot": disabled_on_boot,
            "known_campaigns": known_campaigns,
            "vip_kpf_paths": vip_kpf_paths,
        }

    def _ordered_mod_kpfs(
        self,
        profile_dir: Path,
        exclude_mods: "set[str] | None" = None,
    ) -> list[str]:
        """Return deployed mods/*.kpf stems ordered by profile priority (winner first)."""
        return self._build_deployment_plan(profile_dir, exclude_mods)["default_active"]

    def _sync_deployed_mod_path(
        self,
        filemap: Path,
        profile_dir: Path,
        exclude_mods: "set[str] | None",
        log_fn,
    ) -> dict:
        settings = load_plugin_settings()
        manage_mod = settings.get("manage_mod_path", True)
        manage_vip = settings.get("manage_vip_uber_mod_path", True)
        manage_lua = settings.get("manage_campaign_lua_hook", True)

        plan = self._build_deployment_plan(profile_dir, exclude_mods=exclude_mods)
        active_slugs = plan["default_active"]
        disabled_slugs = plan["disabled_on_boot"]
        vip_slugs = plan["default_vip"]

        if manage_vip:
            for stem, kpf_path in plan["vip_kpf_paths"].items():
                risks = inspect_kpf_vip_risks(kpf_path)
                if risks:
                    preview = ", ".join(risks[:4])
                    suffix = f" (+{len(risks) - 4} more)" if len(risks) > 4 else ""
                    warn = (
                        f"Thief Remastered: [VIP] mod '{stem}.kpf' contains .dml/.nut scripts "
                        f"({preview}{suffix}), which can execute twice when listed in both "
                        "mod_path and uber_mod_path. Use ./res/ or unpacked ubermods/ for script overrides."
                    )
                    log_fn(f"WARN: {warn}")
                    self.add_deploy_warning(warn)

        prefix = self.get_prefix_path()
        if manage_mod or manage_vip:
            ini_path = resolve_cam_mod_ini(prefix)
            ini_state = filemap.parent / CAM_MOD_INI_STATE_FILENAME
            try:
                sync_cam_mod_ini(
                    ini_path,
                    ini_state,
                    active_slugs if manage_mod else [],
                    vip_slugs=vip_slugs if manage_vip else [],
                    disabled_slugs=disabled_slugs if manage_mod else [],
                    sync_mod_path=manage_mod,
                    sync_uber=manage_vip,
                    log_fn=log_fn,
                )
            except Exception as exc:
                log_fn(f"WARN: cam_mod.ini sync skipped: {exc}")

        if manage_mod:
            cfg_path = resolve_cam_user_cfg(prefix)
            cfg_state = filemap.parent / MOD_PATH_STATE_FILENAME
            try:
                sync_cam_user_cfg(
                    cfg_path,
                    cfg_state,
                    active_slugs,
                    log_fn=log_fn,
                    disabled_slugs=disabled_slugs,
                )
            except Exception as exc:
                log_fn(f"WARN: cam_user.cfg mod_path sync skipped: {exc}")

        target_root = self._effective_deploy_root()
        lua_state = filemap.parent / LUA_HOOK_STATE_FILENAME
        needs_lua = bool(
            manage_lua
            and (
                (manage_vip and plan["default_vip"])
                or plan["campaign_plans"]
            )
        )
        if target_root is not None:
            if needs_lua:
                install_shared_lua_hook(target_root, lua_state, plan, log_fn=log_fn)
            else:
                remove_shared_lua_hook(target_root, lua_state, log_fn=log_fn)

        return plan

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
            self._sync_deployed_mod_path(
                filemap, profile_dir, excluded_for_mod_path or None, _log
            )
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

        self._sync_deployed_mod_path(
            filemap, profile_dir, excluded_for_mod_path or None, _log
        )

        _log(f"Deploy complete. {linked_mod} mod file(s) placed in game root.")

    def _has_deployed_local_files(self) -> bool:
        root = self._effective_deploy_root()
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
                        f"Thief Remastered: added {' '.join(added)} to Heroic Game Arguments "
                        "- restart Heroic (or re-save Game Settings) if Heroic is currently running."
                    )
                if not results.get("-local", True):
                    return (
                        "Launch Thief: The Dark Project Remastered with -local so mods under "
                        "local/ load. Add -local to Heroic Game Arguments (Settings -> Advanced)."
                    )
                if "-local" in added:
                    return (
                        "Added -local to Heroic Game Arguments so mods under local/ (such as MCM) "
                        "load. If Heroic is currently running, restart Heroic (or open and re-save "
                        "the game's settings) before launching so it reloads the updated config."
                    )
                return None

            root = self._effective_deploy_root()
            if root is not None and (
                (root / "Galaxy64.dll").is_file() or any(root.glob("goggame-*.info"))
            ):
                return (
                    "Launch Thief: The Dark Project Remastered with -local so mods under "
                    "local/ (such as MCM) load. In GOG Galaxy, add -local under "
                    "Configure -> Custom executables / arguments; for standalone GOG "
                    "shortcuts, add -local to the shortcut Target."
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
        prefix = self.get_prefix_path()
        try:
            restore_cam_mod_ini(
                resolve_cam_mod_ini(prefix),
                filemap.parent / CAM_MOD_INI_STATE_FILENAME,
                log_fn=log_fn,
            )
        except Exception as exc:
            log_fn(f"WARN: cam_mod.ini restore failed: {exc}")
        try:
            restore_cam_user_cfg(
                resolve_cam_user_cfg(prefix),
                filemap.parent / MOD_PATH_STATE_FILENAME,
                log_fn=log_fn,
            )
        except Exception as exc:
            log_fn(f"WARN: cam_user.cfg mod_path restore failed: {exc}")
        try:
            remove_shared_lua_hook(
                self._effective_deploy_root(),
                filemap.parent / LUA_HOOK_STATE_FILENAME,
                log_fn=log_fn,
            )
        except Exception as exc:
            log_fn(f"WARN: local/menu/lua/modscript.lua cleanup failed: {exc}")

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
