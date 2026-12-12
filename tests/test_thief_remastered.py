"""Isolated unit tests for the Thief Remastered AMM Python game handler plugin."""

from __future__ import annotations

import json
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


if __name__ == "__main__":
    unittest.main()
