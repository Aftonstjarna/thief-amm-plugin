"""Isolated unit tests for the Thief Remastered AMM Python game handler plugin."""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import types
import unittest
import zipfile
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _install_amm_stubs() -> None:
    """Provide minimal AMM module stubs so the handler imports cleanly in unit tests."""
    if "Games.base_game" in sys.modules:
        return

    class _LinkMode(Enum):
        HARDLINK = 1
        SYMLINK = 2
        COPY = 3

    @dataclass
    class _CustomRule:
        dest: str = ""
        extensions: list[str] = field(default_factory=list)
        folders: list[str] = field(default_factory=list)
        filenames: list[str] = field(default_factory=list)
        loose_only: bool = False
        companion_extensions: list[str] = field(default_factory=list)
        flatten: bool = False
        flatten_contents: bool = False
        include_siblings: bool = False
        to_prefix: bool = False
        mirror_dests: list[str] = field(default_factory=list)
        exclude_extensions: list[str] = field(default_factory=list)
        rule_id: str = ""

    @dataclass
    class _RestoreWhitelistRule:
        path: str = ""
        extensions: list[str] = field(default_factory=list)
        folders: list[str] = field(default_factory=list)
        filenames: list[str] = field(default_factory=list)

    class _StubBaseGame:
        profile_overridable_settings = ("auto_deploy", "archive_invalidation", "prefix_numbering")
        deploy_launch_pending: bool = False
        mod_folder_strip_prefixes: list[str] = []
        _active_profile_dir: Path | None = None
        _game_path: Path | None = None
        _prefix_path: Path | None = None
        _staging_path: Path | None = None

        @property
        def restore_whitelist(self):
            return []

        @property
        def effective_custom_routing_rules(self):
            return self.custom_routing_rules

        def load_paths(self) -> bool:
            return False

        def save_paths(self) -> None:
            return None

        def get_profile_root(self) -> Path:
            if self._staging_path is not None:
                return self._staging_path
            return self.get_mod_staging_path().parent

        def get_effective_filemap_path(self) -> Path:
            return self.get_profile_root() / "filemap.txt"

        def get_effective_mod_staging_path(self) -> Path:
            return self.get_mod_staging_path()

        def restore_whitelist_matcher(self):
            return self.restore_whitelist

        def add_deploy_warning(self, message: str) -> None:
            if not hasattr(self, "_deploy_user_warnings"):
                self._deploy_user_warnings = []
            self._deploy_user_warnings.append(message)

        def pop_deploy_warnings(self) -> list[str]:
            out = getattr(self, "_deploy_user_warnings", [])
            self._deploy_user_warnings = []
            return out

        def get_instance_write_targets(self):
            return [
                ("mod data", self.get_mod_data_path()),
                ("root deployment", self.get_game_path()),
            ]

    class _StubProfileVFSGameMixin:
        vfs_profile_setting_keys = ("vfs_enabled",)
        vfs_launch_enabled = False

        def _deploy_vfs(self, **_kwargs):
            return None

    games_pkg = types.ModuleType("Games")
    base_game_mod = types.ModuleType("Games.base_game")
    base_game_mod.BaseGame = _StubBaseGame

    utils_pkg = types.ModuleType("Utils")
    config_paths_mod = types.ModuleType("Utils.config_paths")
    config_paths_mod.get_profiles_dir = lambda: Path("/tmp/amm_test_profiles")

    deployment_mod = types.ModuleType("Utils.deployment")
    deployment_mod.CustomRule = _CustomRule
    deployment_mod.LinkMode = _LinkMode
    deployment_mod.RestoreWhitelistRule = _RestoreWhitelistRule
    deployment_mod.cleanup_custom_deploy_dirs = lambda *a, **kw: None
    deployment_mod.deploy_custom_rules = lambda *a, **kw: set()
    deployment_mod.deploy_filemap_to_root = lambda *a, **kw: (0, set())
    deployment_mod.expand_separator_deploy_paths = lambda *a, **kw: set()
    deployment_mod.expand_separator_link_modes = lambda *a, **kw: {}
    deployment_mod.expand_separator_raw_deploy = lambda *a, **kw: set()
    deployment_mod.load_per_mod_strip_prefixes = lambda *a, **kw: {}
    deployment_mod.load_separator_deploy_paths = lambda *a, **kw: {}
    deployment_mod.restore_custom_rules = lambda *a, **kw: None
    deployment_mod.restore_filemap_from_root = lambda *a, **kw: 0

    mods_pkg = types.ModuleType("Utils.mods")
    modlist_mod = types.ModuleType("Utils.mods.modlist")
    modlist_mod.read_modlist = lambda *_a, **_kw: []

    vfs_mod = types.ModuleType("Utils.vfs")
    vfs_mod.ProfileVFSGameMixin = _StubProfileVFSGameMixin
    vfs_mod.cleanup_deployment = lambda *a, **kw: None
    vfs_mod.has_deployment_state = lambda *a, **kw: False
    vfs_mod.effective_shadow_root = lambda game: game.get_game_path()

    filegraph_pkg = types.ModuleType("Utils.filegraph")
    filegraph_deploy_mod = types.ModuleType("Utils.filegraph.deploy")
    filegraph_deploy_mod.input_ready = lambda: True
    filegraph_deploy_mod.legacy_rows = lambda: []

    executables_pkg = types.ModuleType("Utils.executables")
    launch_mod = types.ModuleType("Utils.executables.launch")
    launch_mod.effective_steam_id = lambda g: g.steam_id
    launch_mod.game_is_heroic_install = lambda _g: False
    launch_mod.game_is_steam_install = lambda _g: True
    launch_mod.heroic_app_names_for_launch = lambda _g: []

    launchers_pkg = types.ModuleType("Utils.launchers")
    steam_mod = types.ModuleType("Utils.launchers.steam")
    steam_mod.steam_launch_options = lambda _sid: ""
    steam_mod.add_steam_launch_option = lambda _sid, _arg: "added"
    heroic_mod = types.ModuleType("Utils.launchers.heroic")
    heroic_mod.heroic_launcher_args = lambda _names: ""
    heroic_mod.add_heroic_launcher_arg = lambda _names, _arg: True

    sys.modules.update(
        {
            "Games": games_pkg,
            "Games.base_game": base_game_mod,
            "Utils": utils_pkg,
            "Utils.config_paths": config_paths_mod,
            "Utils.deployment": deployment_mod,
            "Utils.mods": mods_pkg,
            "Utils.mods.modlist": modlist_mod,
            "Utils.vfs": vfs_mod,
            "Utils.filegraph": filegraph_pkg,
            "Utils.filegraph.deploy": filegraph_deploy_mod,
            "Utils.executables": executables_pkg,
            "Utils.executables.launch": launch_mod,
            "Utils.launchers": launchers_pkg,
            "Utils.launchers.steam": steam_mod,
            "Utils.launchers.heroic": heroic_mod,
        }
    )


_install_amm_stubs()

from games import thief_remastered as tr  # noqa: E402


def _make_kpf(path: Path, members: dict[str, bytes]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return path


class TestManifestAndContract(unittest.TestCase):
    def test_plugin_manifest_satisfies_amm_rules(self) -> None:
        manifest_path = REPO_ROOT / "plugin.json"
        data = json.loads(manifest_path.read_text(encoding="utf-8"))

        self.assertIs(type(data["api_version"]), int)
        self.assertEqual(data["api_version"], 1)
        self.assertRegex(data["id"], r"^[a-z0-9][a-z0-9_.-]{0,99}$")
        self.assertTrue(data["name"].strip())
        self.assertTrue(data["description"].strip())
        self.assertRegex(data["version"], r"^\d+\.\d+\.\d+")
        self.assertRegex(data["min_manager_version"], r"^\d+\.\d+\.\d+")
        self.assertEqual(data["ui"], "stdio")
        self.assertIsInstance(data["methods"], list)
        self.assertIs(data["show_in_menu"], False)

        entrypoint = REPO_ROOT / data["entrypoint"]
        self.assertTrue(entrypoint.is_file())
        self.assertEqual(entrypoint.suffix, ".py")

        handlers = data["game_handlers"]
        self.assertIsInstance(handlers, list)
        self.assertEqual(len(handlers), 1)
        handler_path = REPO_ROOT / handlers[0]
        self.assertTrue(handler_path.is_file())
        self.assertEqual(handler_path.suffix, ".py")

        self.assertEqual(data["version"], "0.1.0")
        self.assertEqual(len(data["settings"]), 5)
        self.assertEqual({s["key"] for s in data["settings"]}, set(tr.SETTINGS_DEFAULTS.keys()))
        for setting in data["settings"]:
            self.assertEqual(setting["type"], "boolean")
            self.assertIs(type(setting["default"]), bool)
            self.assertTrue(setting["key"])
            self.assertTrue(setting["label"])

    def test_handler_instantiation_and_instance_targets(self) -> None:
        game = tr.ThiefRemasteredGame()
        self.assertRegex(game.game_id, r"^[a-z0-9][a-z0-9_.-]{0,99}$")
        self.assertEqual(game.name, "Thief: The Dark Project Remastered")
        self.assertEqual(game.exe_name, "Thief1Remastered.exe")
        self.assertEqual(game.steam_id, "4200960")
        self.assertEqual(game.default_deploy_mode, "hardlink")
        self.assertEqual(game.default_launch_args, ["-local"])
        self.assertIs(game.supports_game_instances, True)
        self.assertIn("fms", game.mod_required_top_level_folders)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game_dir = root / "game"
            pfx_dir = root / "compatdata/4200960/pfx"
            (pfx_dir / "drive_c").mkdir(parents=True)
            game_dir.mkdir(parents=True)
            game._game_path = game_dir
            game.set_prefix_path(pfx_dir.parent)

            targets = dict(game.get_instance_write_targets())
            self.assertEqual(
                targets["Thief Remastered mod config"],
                pfx_dir / tr.CAM_MOD_INI_REL,
            )
            self.assertEqual(
                targets["Thief Remastered config"],
                pfx_dir / tr.CAM_USER_CFG_REL,
            )


class TestKpfRouting(unittest.TestCase):
    def test_classify_fm_by_campaigninfo_and_fm_cfg(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kpf = _make_kpf(
                Path(tmp) / "tdp_1998.kpf",
                {"campaigninfo.json": b"{}", "fm.cfg": b"", "miss1.mis": b""},
            )
            self.assertEqual(tr.classify_kpf(kpf), "fms")

    def test_classify_regular_mod_with_modinfo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kpf = _make_kpf(
                Path(tmp) / "ae_lgc.kpf",
                {"modinfo.json": b"{}", "scripts/mod.nut": b""},
            )
            self.assertEqual(tr.classify_kpf(kpf), "mods")

    def test_classify_patch_mod_with_stock_miss_files_as_mods(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Matches real t1fixed.kpf: contains miss1..miss16 fixes without FM markers.
            kpf = _make_kpf(
                Path(tmp) / "t1fixed.kpf",
                {"miss1.mis": b"", "miss15.mis": b"", "miss16.mis": b""},
            )
            self.assertEqual(tr.classify_kpf(kpf), "mods")

    def test_classify_classic_fm_without_campaigninfo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p1 = _make_kpf(Path(tmp) / "custom_fm.kpf", {"miss20.mis": b""})
            p2 = _make_kpf(
                Path(tmp) / "classic_fm.kpf",
                {"miss1.mis": b"", "strings/missflag.str": b""},
            )
            self.assertEqual(tr.classify_kpf(p1), "fms")
            self.assertEqual(tr.classify_kpf(p2), "fms")

    def test_classify_corrupt_kpf_defaults_to_mods(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "broken.kpf"
            bad.write_bytes(b"not a zip")
            self.assertEqual(tr.classify_kpf(bad), "mods")

    def test_sort_loose_kpfs_routes_and_preserves_structured_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp) / "MyBundle"
            staging.mkdir()
            _make_kpf(staging / "cool_fm.kpf", {"campaigninfo.json": b"{}"})
            _make_kpf(staging / "patch.kpf", {"modinfo.json": b"{}"})
            _make_kpf(staging / "mods/already.kpf", {"modinfo.json": b"{}"})
            _make_kpf(staging / "fms/already_fm.kpf", {"campaigninfo.json": b"{}"})

            logs: list[str] = []
            tr.sort_loose_kpfs(staging, "MyBundle", log_fn=logs.append)

            self.assertTrue((staging / "fms/cool_fm.kpf").is_file())
            self.assertTrue((staging / "mods/patch.kpf").is_file())
            self.assertTrue((staging / "mods/already.kpf").is_file())
            self.assertTrue((staging / "fms/already_fm.kpf").is_file())
            self.assertFalse((staging / "cool_fm.kpf").exists())
            self.assertFalse((staging / "patch.kpf").exists())
            self.assertEqual(len(logs), 2)

    def test_sort_loose_kpfs_respects_disabled_setting_and_collisions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_dir = Path(tmp) / "plugin"
            plugin_dir.mkdir()
            (plugin_dir / "settings.json").write_text(
                json.dumps({"auto_sort_kpf_on_install": False}), encoding="utf-8"
            )
            staging = Path(tmp) / "mod"
            staging.mkdir()
            loose = _make_kpf(staging / "cool_fm.kpf", {"campaigninfo.json": b"{}"})

            with mock.patch.object(tr, "PLUGIN_DIR", plugin_dir):
                tr.sort_loose_kpfs(staging, "mod")
            self.assertTrue(loose.is_file())

            (plugin_dir / "settings.json").write_text(
                json.dumps({"auto_sort_kpf_on_install": True}), encoding="utf-8"
            )
            existing = _make_kpf(staging / "fms/cool_fm.kpf", {"campaigninfo.json": b"keep"})
            logs: list[str] = []
            with mock.patch.object(tr, "PLUGIN_DIR", plugin_dir):
                tr.sort_loose_kpfs(staging, "mod", log_fn=logs.append)
            self.assertTrue(loose.is_file())
            self.assertIn("already exists", logs[0])
            with zipfile.ZipFile(existing) as zf:
                self.assertEqual(zf.read("campaigninfo.json"), b"keep")


class TestCamUserCfgSync(unittest.TestCase):
    SAMPLE_CFG = (
        "detail 1\r\n"
        "mod_path kpf:/mods/t1rsfx+kpf:/mods/thiefee+kpf:/mods/t1fixed+*kpf:/mods/manual_off+kpf:/mods/ae_old\r\n"
        "fm thief-ttm\r\n"
        "fm_path kpf:/fms\r\n"
    )

    def test_sync_and_clean_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "cam_user.cfg"
            state = root / tr.MOD_PATH_STATE_FILENAME
            cfg.write_bytes(self.SAMPLE_CFG.encode("utf-8"))

            ok = tr.sync_cam_user_cfg(cfg, state, ["ae_lgc", "ae_dt", "t1fixed"])
            self.assertTrue(ok)
            written = cfg.read_bytes().decode("utf-8")
            self.assertIn("\r\n", written)
            lines = written.splitlines()
            self.assertEqual(
                lines[1],
                "mod_path kpf:/mods/ae_lgc+kpf:/mods/ae_dt+kpf:/mods/t1rsfx+kpf:/mods/thiefee+kpf:/mods/t1fixed+*kpf:/mods/manual_off+kpf:/mods/ae_old",
            )
            self.assertEqual(lines[2], "fm thief-ttm")

            # Redeploy drops ae_dt while keeping retail and manual entries.
            tr.sync_cam_user_cfg(cfg, state, ["ae_lgc"])
            lines2 = cfg.read_text(encoding="utf-8").splitlines()
            self.assertEqual(
                lines2[1],
                "mod_path kpf:/mods/ae_lgc+kpf:/mods/t1rsfx+kpf:/mods/thiefee+kpf:/mods/t1fixed+*kpf:/mods/manual_off+kpf:/mods/ae_old",
            )

            restored = tr.restore_cam_user_cfg(cfg, state)
            self.assertTrue(restored)
            self.assertEqual(cfg.read_bytes().decode("utf-8"), self.SAMPLE_CFG)
            self.assertFalse(state.exists())

    def test_restore_preserves_external_manual_edits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "cam_user.cfg"
            state = root / tr.MOD_PATH_STATE_FILENAME
            cfg.write_text(
                "mod_path kpf:/mods/t1rsfx+kpf:/mods/thiefee+kpf:/mods/t1fixed\n",
                encoding="utf-8",
            )

            tr.sync_cam_user_cfg(cfg, state, ["ae_lgc", "ae_ci"])
            # User toggles * on t1rsfx in-game and appends a custom local pack.
            cfg.write_text(
                "mod_path kpf:/mods/ae_lgc+kpf:/mods/ae_ci+*kpf:/mods/t1rsfx+kpf:/mods/thiefee+kpf:/mods/t1fixed+kpf:/mods/user_custom\n",
                encoding="utf-8",
            )

            tr.restore_cam_user_cfg(cfg, state)
            self.assertEqual(
                cfg.read_text(encoding="utf-8"),
                "mod_path *kpf:/mods/t1rsfx+kpf:/mods/thiefee+kpf:/mods/t1fixed+kpf:/mods/user_custom\n",
            )

    def test_missing_cfg_or_missing_mod_path_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing_cfg = root / "does_not_exist/cam_user.cfg"
            state = root / tr.MOD_PATH_STATE_FILENAME
            self.assertFalse(tr.sync_cam_user_cfg(missing_cfg, state, ["ae_lgc"]))
            self.assertFalse(missing_cfg.exists())

            cfg = root / "cam_user.cfg"
            cfg.write_text("detail 1\nfm_path kpf:/fms\n", encoding="utf-8")
            self.assertTrue(tr.sync_cam_user_cfg(cfg, state, ["ae_lgc"]))
            self.assertEqual(
                cfg.read_text(encoding="utf-8"),
                "detail 1\nfm_path kpf:/fms\nmod_path kpf:/mods/ae_lgc\n",
            )
            tr.restore_cam_user_cfg(cfg, state)
            self.assertEqual(
                cfg.read_text(encoding="utf-8"),
                "detail 1\nfm_path kpf:/fms\n",
            )


class TestOrderedModsAndLocalLaunchCheck(unittest.TestCase):
    def test_ordered_mod_kpfs_priority_and_exclusions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profile_dir = Path(tmp) / "profiles/default"
            profile_dir.mkdir(parents=True)

            entries = [
                types.SimpleNamespace(name="TopMod", enabled=True, is_separator=False),
                types.SimpleNamespace(name="LowMod", enabled=True, is_separator=False),
                types.SimpleNamespace(name="DisabledMod", enabled=False, is_separator=False),
                types.SimpleNamespace(name="RawSepMod", enabled=True, is_separator=False),
            ]
            rows = [
                ("mods/low.kpf", "LowMod"),
                ("mods/top.kpf", "TopMod"),
                ("mods/override.kpf", "[Overwrite]"),
                ("loose_top.kpf", "TopMod"),
                ("fms/some_fm.kpf", "TopMod"),
                ("mods/t1fixed.kpf", "TopMod"),
                ("mods/raw_sep.kpf", "RawSepMod"),
            ]

            game = tr.ThiefRemasteredGame()
            with (
                mock.patch.object(tr, "read_modlist", return_value=entries),
                mock.patch("Utils.filegraph.deploy.legacy_rows", return_value=rows),
            ):
                slugs = game._ordered_mod_kpfs(profile_dir, exclude_mods={"RawSepMod"})

            self.assertEqual(slugs, ["override", "loose_top", "top", "low"])

    def test_post_deploy_local_check_gated_on_local_files_and_launch_pending(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            game_dir = Path(tmp) / "game"
            (game_dir / "mods").mkdir(parents=True)
            (game_dir / "mods/ae_lgc.kpf").write_bytes(b"kpf")

            game = tr.ThiefRemasteredGame()
            game._game_path = game_dir

            steam_mod = sys.modules["Utils.launchers.steam"]
            with (
                mock.patch.object(steam_mod, "steam_launch_options", return_value=""),
                mock.patch.object(steam_mod, "add_steam_launch_option", return_value="steam_running") as add_opt,
            ):
                # No local/ folder yet -> skips -local launch check.
                game.post_deploy()
                add_opt.assert_not_called()
                self.assertEqual(game.pop_deploy_warnings(), [])

                # Deploy an MCM file under local/ -> emits warning when Steam running.
                (game_dir / "local/menu").mkdir(parents=True)
                (game_dir / "local/menu/mcm.rml").write_text("<rml/>", encoding="utf-8")
                game.post_deploy()
                add_opt.assert_called_once_with("4200960", "-local")
                warnings = game.pop_deploy_warnings()
                self.assertEqual(len(warnings), 1)
                self.assertIn("-local", warnings[0])

                # Play button deploy -> checks option without duplicating toast warning.
                game.deploy_launch_pending = True
                game.post_deploy()
                self.assertEqual(game.pop_deploy_warnings(), [])


class TestCamModIniSync(unittest.TestCase):
    SAMPLE_INI = (
        "; comment line preserved\r\n"
        "uber_mod_path ./ubermods/manual_pack+./res+kpf:/ubermod\r\n"
        "mod_path kpf:/mods/t1rsfx+kpf:/mods/thiefee+kpf:/mods/t1fixed+workshop:999+*kpf:/mods/manual_off\r\n"
        "fm_path kpf:/fms\r\n"
    )

    def test_sync_and_clean_restore_preserves_retail_workshop_and_crlf(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ini = root / "cam_mod.ini"
            state = root / tr.CAM_MOD_INI_STATE_FILENAME
            ini.write_bytes(self.SAMPLE_INI.encode("utf-8"))

            ok = tr.sync_cam_mod_ini(
                ini,
                state,
                managed_slugs=["ae_neg", "ae_lgc", "t1fixed"],
                vip_slugs=["ae_neg"],
                disabled_slugs=["camp_only", "ae_neg"],
            )
            self.assertTrue(ok)
            written = ini.read_bytes().decode("utf-8")
            self.assertIn("\r\n", written)
            lines = written.splitlines()
            self.assertEqual(lines[0], "; comment line preserved")
            self.assertEqual(
                lines[1],
                "uber_mod_path kpf:/mods/ae_neg+./ubermods/manual_pack+./res+kpf:/ubermod",
            )
            self.assertEqual(
                lines[2],
                "mod_path kpf:/mods/ae_neg+kpf:/mods/ae_lgc+*kpf:/mods/camp_only+kpf:/mods/t1rsfx+kpf:/mods/thiefee+kpf:/mods/t1fixed+workshop:999+*kpf:/mods/manual_off",
            )

            restored = tr.restore_cam_mod_ini(ini, state)
            self.assertTrue(restored)
            self.assertEqual(ini.read_bytes().decode("utf-8"), self.SAMPLE_INI)
            self.assertFalse(state.exists())

    def test_restore_preserves_external_manual_edits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ini = root / "cam_mod.ini"
            state = root / tr.CAM_MOD_INI_STATE_FILENAME
            ini.write_text(
                "uber_mod_path ./res+kpf:/ubermod\n"
                "mod_path kpf:/mods/t1rsfx+kpf:/mods/thiefee\n",
                encoding="utf-8",
            )
            tr.sync_cam_mod_ini(
                ini,
                state,
                managed_slugs=["ae_lgc"],
                vip_slugs=["ae_neg"],
            )
            # Simulate user adding a manual VIP folder and toggling a retail pack in-game.
            ini.write_text(
                "uber_mod_path kpf:/mods/ae_neg+./ubermods/user_tx+./res+kpf:/ubermod\n"
                "mod_path kpf:/mods/ae_lgc+*kpf:/mods/t1rsfx+kpf:/mods/thiefee+kpf:/mods/user_pack\n",
                encoding="utf-8",
            )

            tr.restore_cam_mod_ini(ini, state)
            self.assertEqual(
                ini.read_text(encoding="utf-8"),
                "uber_mod_path ./ubermods/user_tx+./res+kpf:/ubermod\n"
                "mod_path *kpf:/mods/t1rsfx+kpf:/mods/thiefee+kpf:/mods/user_pack\n",
            )

    def test_warns_on_kex_limits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ini = root / "cam_mod.ini"
            state = root / tr.CAM_MOD_INI_STATE_FILENAME
            ini.write_text("uber_mod_path ./res+kpf:/ubermod\nmod_path kpf:/mods/t1rsfx\n", encoding="utf-8")

            many_mods = [f"mod_{idx:02d}" for idx in range(60)]
            many_vip = [f"vip_long_name_pack_{idx:02d}" for idx in range(15)]
            logs: list[str] = []
            tr.sync_cam_mod_ini(
                ini,
                state,
                managed_slugs=many_mods,
                vip_slugs=many_vip,
                log_fn=logs.append,
            )
            joined = "\n".join(logs)
            self.assertNotIn("255", joined)
            self.assertIn("limit is 63", joined)


class TestSeparatorsRisksAndCampaignDiscovery(unittest.TestCase):
    def test_parse_separator_directive(self) -> None:
        self.assertEqual(tr.parse_separator_directive("[VIP]"), ("vip", None))
        self.assertEqual(tr.parse_separator_directive("VIP_separator"), ("vip", None))
        self.assertEqual(tr.parse_separator_directive("[VIP Overrides]"), ("vip", None))
        self.assertEqual(
            tr.parse_separator_directive("[Campaign: The Black Parade]_separator"),
            ("campaign", "The Black Parade"),
        )
        self.assertEqual(
            tr.parse_separator_directive("FM: thief-ttm_separator"),
            ("campaign", "thief-ttm"),
        )
        self.assertEqual(
            tr.parse_separator_directive("[VIP: The Black Parade]"),
            ("campaign_vip", "The Black Parade"),
        )
        self.assertEqual(
            tr.parse_separator_directive("Campaign VIP: Endless Rain_separator"),
            ("campaign_vip", "Endless Rain"),
        )
        self.assertEqual(tr.parse_separator_directive("Graphics_separator"), ("normal", None))

    def test_inspect_kpf_vip_risks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            static_kpf = _make_kpf(
                root / "ae_neg.kpf",
                {"modinfo.json": b"{}", "materials/enemy.mtl": b"// asset"},
            )
            script_kpf = _make_kpf(
                root / "scripted.kpf",
                {
                    "modinfo.json": b"{}",
                    "dbmods/miss1.mis/patch.dml": b"DML1",
                    "sq_scripts/init.nut": b"print(1);",
                },
            )
            self.assertEqual(tr.inspect_kpf_vip_risks(static_kpf), [])
            self.assertEqual(
                tr.inspect_kpf_vip_risks(script_kpf),
                ["dbmods/miss1.mis/patch.dml", "sq_scripts/init.nut"],
            )
            self.assertEqual(tr.inspect_kpf_vip_risks(root / "missing.kpf"), [])

    def test_discover_installed_campaigns_base_fms_and_workshop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            steamapps = Path(tmp) / "steamapps"
            game_root = steamapps / "common/Thief The Dark Project Remastered"
            game_root.mkdir(parents=True)
            _make_kpf(
                game_root / "thief.kpf",
                {"campaigninfo.json": json.dumps({"title": "Thief: The Dark Project"}).encode("utf-8")},
            )
            _make_kpf(
                game_root / "fms/thief-ttm.kpf",
                {"campaigninfo.json": json.dumps({"title": "The Tarnished Mirror"}).encode("utf-8")},
            )
            workshop_item = steamapps / "workshop/content/4200960/3456789012"
            workshop_item.mkdir(parents=True)
            _make_kpf(
                workshop_item / "blackparade.kpf",
                {"campaigninfo.json": json.dumps({"title": "The Black Parade"}).encode("utf-8")},
            )

            campaigns = tr.discover_installed_campaigns(game_root)
            ids = {c["id"]: c for c in campaigns}
            self.assertIn("base:thief.kpf", ids)
            self.assertIn("local:thief-ttm.kpf", ids)
            self.assertIn("fms/thief-ttm.kpf", ids["local:thief-ttm.kpf"]["aliases"])
            self.assertIn("the tarnished mirror", ids["local:thief-ttm.kpf"]["aliases"])
            self.assertIn("workshop:3456789012", ids)
            self.assertIn("the black parade", ids["workshop:3456789012"]["aliases"])


class TestSharedLuaHook(unittest.TestCase):
    def _sample_plan(self) -> dict:
        return {
            "default_active": ["ae_neg", "ae_lgc"],
            "default_vip": ["ae_neg"],
            "campaign_plans": {
                "the black parade": {
                    "active": ["ae_neg", "tbp_ptbr", "ae_lgc"],
                    "vip": ["ae_neg", "tbp_ptbr"],
                }
            },
            "all_managed": ["ae_neg", "tbp_ptbr", "ae_lgc"],
            "disabled_on_boot": ["tbp_ptbr"],
            "known_campaigns": ["thief: the dark project", "the black parade"],
            "vip_kpf_paths": {},
        }

    def test_merge_strip_and_render_contract(self) -> None:
        block = tr.render_shared_lua_hook(self._sample_plan())
        self.assertIn(tr.LUA_HOOK_BEGIN, block)
        self.assertIn(tr.LUA_HOOK_END, block)
        self.assertIn("thief._vip_register_provider", block)
        self.assertIn("thief._vip_apply", block)
        self.assertIn("thief.select_campaign", block)
        self.assertIn("main.on_show", block)
        self.assertIn('"the black parade"', block)
        self.assertIn('"kpf:/mods/tbp_ptbr"', block)

        foreign = "-- third party bridge before\nprint('before')\n"
        merged = tr.merge_lua_hook_text(foreign, block)
        self.assertTrue(merged.startswith("-- third party bridge before"))
        self.assertEqual(merged.count(tr.LUA_HOOK_BEGIN), 1)
        # Re-merging replaces cleanly without duplicating markers.
        merged2 = tr.merge_lua_hook_text(merged + "\n-- trailing hook\n", block)
        self.assertEqual(merged2.count(tr.LUA_HOOK_BEGIN), 1)
        self.assertIn("-- trailing hook", merged2)

        stripped, found = tr.strip_lua_hook_text(merged2)
        self.assertTrue(found)
        self.assertNotIn(tr.LUA_HOOK_BEGIN, stripped)
        self.assertIn("print('before')", stripped)
        self.assertIn("-- trailing hook", stripped)

    def test_install_breaks_hardlink_preserves_mcm_and_cleans_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            staging_lua = root / "staging/local/menu/lua/modscript.lua"
            staging_lua.parent.mkdir(parents=True)
            staging_text = "-- Foreign modscript hook\nthief._foreign_loaded = true\n"
            staging_lua.write_text(staging_text, encoding="utf-8")

            game_root = root / "game"
            target_lua = game_root / tr.LUA_HOOK_REL
            target_lua.parent.mkdir(parents=True)
            os.link(staging_lua, target_lua)

            # MCM files sit alongside modscript.lua inside local/menu/
            (game_root / "local/menu/main.rml").write_text("<rml/>", encoding="utf-8")
            (game_root / "local/menu/mcm.rml").write_text("<rml/>", encoding="utf-8")
            (game_root / "local/menu/lua/mcm_store.lua").write_text("mcm_store = {}", encoding="utf-8")

            state = root / tr.LUA_HOOK_STATE_FILENAME
            tr.install_shared_lua_hook(game_root, state, self._sample_plan())

            # Hardlinked staging file must stay completely untouched!
            self.assertEqual(staging_lua.read_text(encoding="utf-8"), staging_text)
            self.assertIn("-- Foreign modscript hook", target_lua.read_text(encoding="utf-8"))
            self.assertIn(tr.LUA_HOOK_BEGIN, target_lua.read_text(encoding="utf-8"))

            tr.remove_shared_lua_hook(game_root, state)
            self.assertEqual(target_lua.read_text(encoding="utf-8"), staging_text)
            self.assertTrue((game_root / "local/menu/mcm.rml").is_file())
            self.assertFalse(state.exists())

            # Fresh install with no prior file deletes modscript.lua and empty dirs on removal.
            fresh_root = root / "fresh_game"
            fresh_root.mkdir()
            fresh_state = root / "fresh_lua_state.json"
            tr.install_shared_lua_hook(fresh_root, fresh_state, self._sample_plan())
            self.assertTrue((fresh_root / tr.LUA_HOOK_REL).is_file())
            tr.remove_shared_lua_hook(fresh_root, fresh_state)
            self.assertFalse((fresh_root / tr.LUA_HOOK_REL).exists())
            self.assertFalse((fresh_root / "local").exists())


class TestEndToEndDeployAndRestore(unittest.TestCase):
    def test_deploy_post_deploy_and_restore_with_vip_and_campaign_separators(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            steamapps = root / "steamapps"
            game_root = steamapps / "common/Thief The Dark Project Remastered"
            staging = root / "staging"
            profile_dir = staging / "profiles/default"
            pfx_dir = root / "compatdata/4200960/pfx"
            cfg_dir = pfx_dir / tr.SAVED_GAMES_REL

            (game_root / "mods").mkdir(parents=True)
            (game_root / "fms").mkdir(parents=True)
            (staging / "mods").mkdir(parents=True)
            profile_dir.mkdir(parents=True)
            cfg_dir.mkdir(parents=True)

            _make_kpf(
                game_root / "fms/tbp.kpf",
                {"campaigninfo.json": json.dumps({"title": "The Black Parade"}).encode("utf-8")},
            )
            _make_kpf(
                game_root / "mods/ae_neg.kpf",
                {"modinfo.json": b"{}", "materials/eye.mtl": b""},
            )
            _make_kpf(
                game_root / "mods/ae_lgc.kpf",
                {"modinfo.json": b"{}", "sq_scripts/lgc.nut": b""},
            )
            _make_kpf(
                game_root / "mods/tbp_ptbr.kpf",
                {"modinfo.json": b"{}", "dbmods/fix.dml": b"DML1"},
            )
            (game_root / "local/menu").mkdir(parents=True)
            (game_root / "local/menu/mcm.rml").write_text("<rml/>", encoding="utf-8")

            ini_path = cfg_dir / "cam_mod.ini"
            cfg_path = cfg_dir / "cam_user.cfg"
            ini_orig = "uber_mod_path ./res+kpf:/ubermod\r\nmod_path kpf:/mods/t1rsfx+kpf:/mods/t1fixed\r\n"
            cfg_orig = "mod_path kpf:/mods/t1rsfx+kpf:/mods/t1fixed\r\n"
            ini_path.write_bytes(ini_orig.encode("utf-8"))
            cfg_path.write_bytes(cfg_orig.encode("utf-8"))
            (staging / "filemap.txt").write_text("", encoding="utf-8")

            entries = [
                types.SimpleNamespace(name="[VIP]_separator", enabled=True, is_separator=True),
                types.SimpleNamespace(name="NoEnemyGlow", enabled=True, is_separator=False),
                types.SimpleNamespace(name="General_separator", enabled=True, is_separator=True),
                types.SimpleNamespace(name="LightGem", enabled=True, is_separator=False),
                types.SimpleNamespace(name="[VIP: The Black Parade]_separator", enabled=True, is_separator=True),
                types.SimpleNamespace(name="TBP_PTBR", enabled=True, is_separator=False),
            ]
            rows = [
                ("mods/ae_neg.kpf", "NoEnemyGlow"),
                ("mods/ae_lgc.kpf", "LightGem"),
                ("mods/tbp_ptbr.kpf", "TBP_PTBR"),
            ]

            game = tr.ThiefRemasteredGame()
            game._game_path = game_root
            game._staging_path = staging
            game._active_profile_dir = profile_dir
            game.set_prefix_path(pfx_dir.parent)

            steam_mod = sys.modules["Utils.launchers.steam"]
            logs: list[str] = []
            with (
                mock.patch.object(tr, "read_modlist", return_value=entries),
                mock.patch("Utils.filegraph.deploy.legacy_rows", return_value=rows),
                mock.patch.object(steam_mod, "steam_launch_options", return_value=""),
                mock.patch.object(steam_mod, "add_steam_launch_option", return_value="added") as add_opt,
            ):
                game.deploy(log_fn=logs.append)
                game.post_deploy(log_fn=logs.append)

            add_opt.assert_called_once_with("4200960", "-local")
            warnings = game.pop_deploy_warnings()
            self.assertTrue(any("tbp_ptbr.kpf" in w and ".dml/.nut" in w for w in warnings))
            ini_text = ini_path.read_text(encoding="utf-8")
            self.assertIn("uber_mod_path kpf:/mods/ae_neg+./res+kpf:/ubermod", ini_text)
            self.assertIn(
                "mod_path kpf:/mods/ae_neg+kpf:/mods/ae_lgc+*kpf:/mods/tbp_ptbr+kpf:/mods/t1rsfx+kpf:/mods/t1fixed",
                ini_text,
            )
            cfg_text = cfg_path.read_text(encoding="utf-8")
            self.assertIn(
                "mod_path kpf:/mods/ae_neg+kpf:/mods/ae_lgc+*kpf:/mods/tbp_ptbr+kpf:/mods/t1rsfx+kpf:/mods/t1fixed",
                cfg_text,
            )

            lua_path = game_root / tr.LUA_HOOK_REL
            self.assertTrue(lua_path.is_file())
            lua_text = lua_path.read_text(encoding="utf-8")
            self.assertIn('"the black parade"', lua_text)
            self.assertIn('"tbp"', lua_text)
            self.assertIn('"kpf:/mods/tbp_ptbr"', lua_text)

            # Non-blocking restore returns configs cleanly and removes generated modscript.lua,
            # while leaving existing MCM files intact.
            with mock.patch.object(tr, "read_modlist", return_value=entries):
                game.restore(log_fn=logs.append)

            self.assertEqual(ini_path.read_bytes().decode("utf-8"), ini_orig)
            self.assertEqual(cfg_path.read_bytes().decode("utf-8"), cfg_orig)
            self.assertFalse(lua_path.exists())
            self.assertTrue((game_root / "local/menu/mcm.rml").is_file())

    def test_deploy_respects_disabled_vip_and_lua_settings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plugin_dir = root / "plugin"
            plugin_dir.mkdir()
            (plugin_dir / "settings.json").write_text(
                json.dumps(
                    {
                        "manage_mod_path": True,
                        "manage_vip_uber_mod_path": False,
                        "manage_campaign_lua_hook": False,
                    }
                ),
                encoding="utf-8",
            )
            game_root = root / "game"
            staging = root / "staging"
            profile_dir = staging / "profiles/default"
            pfx_dir = root / "compatdata/4200960/pfx"
            cfg_dir = pfx_dir / tr.SAVED_GAMES_REL
            (game_root / "mods").mkdir(parents=True)
            (staging / "mods").mkdir(parents=True)
            profile_dir.mkdir(parents=True)
            cfg_dir.mkdir(parents=True)
            (staging / "filemap.txt").write_text("", encoding="utf-8")
            (cfg_dir / "cam_mod.ini").write_text(
                "uber_mod_path ./res+kpf:/ubermod\nmod_path kpf:/mods/t1rsfx\n",
                encoding="utf-8",
            )
            (cfg_dir / "cam_user.cfg").write_text(
                "mod_path kpf:/mods/t1rsfx\n",
                encoding="utf-8",
            )

            entries = [
                types.SimpleNamespace(name="[VIP]_separator", enabled=True, is_separator=True),
                types.SimpleNamespace(name="NoEnemyGlow", enabled=True, is_separator=False),
            ]
            rows = [("mods/ae_neg.kpf", "NoEnemyGlow")]

            game = tr.ThiefRemasteredGame()
            game._game_path = game_root
            game._staging_path = staging
            game._active_profile_dir = profile_dir
            game.set_prefix_path(pfx_dir.parent)

            with (
                mock.patch.object(tr, "PLUGIN_DIR", plugin_dir),
                mock.patch.object(tr, "read_modlist", return_value=entries),
                mock.patch("Utils.filegraph.deploy.legacy_rows", return_value=rows),
            ):
                game.deploy()

            ini_text = (cfg_dir / "cam_mod.ini").read_text(encoding="utf-8")
            self.assertEqual(
                ini_text,
                "uber_mod_path ./res+kpf:/ubermod\nmod_path kpf:/mods/ae_neg+kpf:/mods/t1rsfx\n",
            )
            self.assertFalse((game_root / tr.LUA_HOOK_REL).exists())

    def test_resolve_saved_games_dir_finds_non_steam_wine_user(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pfx = Path(tmp) / "winepfx"
            for skipped in ("Public", "Default"):
                (pfx / "drive_c/users" / skipped / "Saved Games/Nightdive Studios/Thief Remastered").mkdir(parents=True)
            empty_user = pfx / "drive_c/users/alice/Saved Games/Nightdive Studios/Thief Remastered"
            empty_user.mkdir(parents=True)
            gog_user = pfx / "drive_c/users/player/Saved Games/Nightdive Studios/Thief Remastered"
            gog_user.mkdir(parents=True)
            (gog_user / "cam_mod.ini").write_text("mod_path kpf:/mods/t1rsfx\n", encoding="utf-8")

            self.assertEqual(tr.resolve_saved_games_dir(pfx), gog_user)
            self.assertEqual(tr.resolve_cam_mod_ini(pfx), gog_user / "cam_mod.ini")
            self.assertEqual(tr.resolve_cam_user_cfg(pfx), gog_user / "cam_user.cfg")

    def test_external_launch_warns_for_standalone_gog_install(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            game_root = Path(tmp) / "gog_game"
            game_root.mkdir()
            (game_root / "goggame-1477689565.info").write_text("{}", encoding="utf-8")
            game = tr.ThiefRemasteredGame()
            game._game_path = game_root
            with (
                mock.patch("Utils.executables.launch.game_is_steam_install", return_value=False),
                mock.patch("Utils.executables.launch.game_is_heroic_install", return_value=False),
            ):
                warn = game._external_launch_missing_local(lambda _m: None)
            self.assertIsNotNone(warn)
            self.assertIn("GOG Galaxy", warn)
            self.assertIn("-local", warn)

    def test_external_launch_warns_to_restart_heroic_after_adding_local(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            game_root = Path(tmp) / "heroic_game"
            game_root.mkdir()
            game = tr.ThiefRemasteredGame()
            game._game_path = game_root
            fake_heroic = types.SimpleNamespace(
                heroic_launcher_args=lambda _names: "",
                add_heroic_launcher_arg=lambda _names, _arg: True,
            )
            logs: list[str] = []
            with (
                mock.patch("Utils.executables.launch.game_is_steam_install", return_value=False),
                mock.patch("Utils.executables.launch.game_is_heroic_install", return_value=True),
                mock.patch("Utils.executables.launch.heroic_app_names_for_launch", return_value=["1477689565"]),
                mock.patch.dict("sys.modules", {"Utils.launchers.heroic": fake_heroic}),
            ):
                warn = game._external_launch_missing_local(logs.append)
            self.assertIsNotNone(warn)
            self.assertIn("Heroic", warn)
            self.assertIn("restart", warn.lower())
            self.assertIn("-local", warn)
            self.assertTrue(any("restart Heroic" in line for line in logs))


if __name__ == "__main__":
    unittest.main()
