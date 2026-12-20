import ntpath
import os
import shutil
import tempfile
import unittest
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tests import astrbot_stub  # noqa: F401 -- install the offline host logger

from agy_provider.config import Settings
from agy_provider.login import LoginFlow
from agy_provider.paths import cleanup_stale_dirs, windows_long_path
from agy_provider.probe import probe
from agy_provider.process import LaunchInfo, launch_args, make_home
from agy_provider.sessions import Runtime, Session


class PathTests(unittest.TestCase):
    def test_non_windows_paths_are_unchanged(self):
        path = Path("relative") / ".." / "data"
        with patch("agy_provider.paths.os", SimpleNamespace(name="posix")):
            self.assertIs(windows_long_path(path), path)

    def test_windows_drive_unc_and_namespace_paths(self):
        # Exercise Windows spelling on every CI platform without changing the
        # real os.name (which would also change pathlib and tempfile behavior).
        windows_os = SimpleNamespace(name="nt", fspath=os.fspath, path=ntpath)
        cases = (
            (r"C:\data", r"\\?\C:\data"),
            ("C:/宿主 dir/old/../data", "\\\\?\\C:\\宿主 dir\\data"),
            (r"\\server\share\old\..\data", r"\\?\UNC\server\share\data"),
            (r"\\?\C:\data", r"\\?\C:\data"),
            (r"\\?\UNC\server\share\data", r"\\?\UNC\server\share\data"),
            (r"\\.\C:\data", r"\\.\C:\data"),
        )
        with (
            patch("agy_provider.paths.os", windows_os),
            patch("agy_provider.paths.Path", PureWindowsPath),
        ):
            for source, expected in cases:
                with self.subTest(source=source):
                    result = windows_long_path(PureWindowsPath(source))
                    self.assertEqual(str(result), expected)
                    self.assertIs(windows_long_path(result), result)

    def test_cleanup_stale_dirs_removes_expired_isolated_dirs_and_preserves_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ns_dead = root / ("a" * 16)
            ns_live = root / ("b" * 16)
            old_rt = ns_dead / "runtime-old"
            active_rt = ns_live / "runtime-active"
            fresh_rt = ns_live / "runtime-fresh"
            old_pre = root / "preflight-old"
            old_login = root / "login-old"
            unrelated = root / "custom-keep"
            for d in (old_rt, active_rt, fresh_rt, old_pre, old_login, unrelated):
                d.mkdir(parents=True)
                (d / "marker.txt").write_text("x", encoding="utf-8")
            # 将陈旧目录和活跃目录时间戳拨回 2 小时前，验证年龄阈值与 active_names 保护
            past = 100000.0
            for d in (old_rt, active_rt, old_pre, old_login, unrelated):
                os.utime(d, (past, past))
            os.utime(fresh_rt, (past + 7000.0, past + 7000.0))

            removed = cleanup_stale_dirs(
                root,
                active_names={"runtime-active"},
                min_age_seconds=3600.0,
                now=past + 7200.0,
            )
            self.assertEqual(removed, 3)
            self.assertFalse(old_rt.exists())
            self.assertFalse(ns_dead.exists())
            self.assertFalse(old_pre.exists())
            self.assertFalse(old_login.exists())
            self.assertTrue(active_rt.exists())
            self.assertTrue(fresh_rt.exists())
            self.assertTrue(unrelated.exists())

    def test_cleanup_stale_dirs_skips_reparse_points_symlinks_and_bounds_scan(self):
        import stat
        from contextlib import nullcontext

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "data"
            outside = Path(tmp) / "outside"
            root.mkdir()
            outside.mkdir()
            (outside / "secret.txt").write_text("keep", encoding="utf-8")

            # 1. 扫描上限保护：超出 max_entries 的条目不会被继续遍历删除。
            past = 100000.0
            for idx in range(5):
                d = root / f"preflight-{idx}"
                d.mkdir()
                os.utime(d, (past, past))
            removed = cleanup_stale_dirs(root, min_age_seconds=3600.0, now=past + 7200.0, max_entries=2)
            self.assertEqual(removed, 2)
            self.assertEqual(len(list(root.iterdir())), 3)

            # 2. 若当前系统允许创建目录软链，验证软链及其外部目标均不被删除或跟随。
            link_path = root / "preflight-link"
            ns_link = root / ("c" * 16)
            try:
                os.symlink(outside, link_path, target_is_directory=True)
                os.symlink(outside, ns_link, target_is_directory=True)
            except (OSError, NotImplementedError):
                pass
            else:
                cleanup_stale_dirs(root, min_age_seconds=0.0, now=past + 7200.0)
                self.assertTrue(os.path.lexists(link_path))
                self.assertTrue(os.path.lexists(ns_link))
                self.assertTrue((outside / "secret.txt").is_file())

            # 3. 跨平台模拟 Windows 重解析点（如 NTFS junction），确保不跟随也不删除。
            reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
            fake_reparse_entry = SimpleNamespace(
                name="a" * 16,
                path=str(outside),
                is_symlink=lambda: False,
                is_dir=lambda follow_symlinks=False: True,
                stat=lambda follow_symlinks=False: SimpleNamespace(
                    st_mode=stat.S_IFDIR | 0o700,
                    st_mtime=past,
                    st_file_attributes=reparse_flag,
                ),
            )
            fake_preflight_reparse = SimpleNamespace(
                name="preflight-junction",
                path=str(outside),
                is_symlink=lambda: False,
                is_dir=lambda follow_symlinks=False: True,
                stat=lambda follow_symlinks=False: SimpleNamespace(
                    st_mode=stat.S_IFDIR | 0o700,
                    st_mtime=past,
                    st_file_attributes=reparse_flag,
                ),
            )
            real_lstat = SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_file_attributes=0)
            scandir_calls = []

            def fake_scandir(target):
                scandir_calls.append(str(target))
                return nullcontext([fake_reparse_entry, fake_preflight_reparse])

            with (
                patch("agy_provider.paths.os.lstat", return_value=real_lstat),
                patch("agy_provider.paths.os.scandir", side_effect=fake_scandir),
                patch("agy_provider.paths.stat.FILE_ATTRIBUTE_REPARSE_POINT", reparse_flag, create=True),
                patch("agy_provider.paths.shutil.rmtree") as mock_rmtree,
            ):
                count = cleanup_stale_dirs(root, min_age_seconds=0.0, now=past + 7200.0)
            self.assertEqual(count, 0)
            self.assertEqual(len(scandir_calls), 1)
            mock_rmtree.assert_not_called()
            self.assertTrue((outside / "secret.txt").is_file())

            # 4. 根目录本身为重解析点时直接跳过；预算耗尽遇到命名空间目录时仍应处理已扫描的顶层临时目录。
            root_reparse = SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_file_attributes=reparse_flag)
            with (
                patch("agy_provider.paths.os.lstat", return_value=root_reparse),
                patch("agy_provider.paths.stat.FILE_ATTRIBUTE_REPARSE_POINT", reparse_flag, create=True),
                patch("agy_provider.paths.os.scandir") as mock_scandir,
            ):
                self.assertEqual(cleanup_stale_dirs(root, min_age_seconds=0.0, now=past + 7200.0), 0)
            mock_scandir.assert_not_called()

            mixed_root = Path(tmp) / "mixed"
            mixed_root.mkdir()
            ns_first = mixed_root / ("d" * 16)
            (ns_first / "runtime-old").mkdir(parents=True)
            top_pre = mixed_root / "preflight-after-ns"
            top_pre.mkdir()
            os.utime(ns_first / "runtime-old", (past, past))
            os.utime(top_pre, (past, past))
            ns_entry = SimpleNamespace(
                name="d" * 16,
                path=str(ns_first),
                is_symlink=lambda: False,
                is_dir=lambda follow_symlinks=False: True,
                stat=lambda follow_symlinks=False: os.lstat(ns_first),
            )
            pre_entry = SimpleNamespace(
                name="preflight-after-ns",
                path=str(top_pre),
                is_symlink=lambda: False,
                is_dir=lambda follow_symlinks=False: True,
                stat=lambda follow_symlinks=False: os.lstat(top_pre),
            )
            real_scandir = os.scandir
            expected_root = windows_long_path(mixed_root)
            mixed_calls = []

            def mixed_scandir(target="."):
                if isinstance(target, int):
                    return real_scandir(target)
                target_path = os.fspath(target)
                mixed_calls.append(target_path)
                if target_path == os.fspath(expected_root):
                    return nullcontext([ns_entry, pre_entry])
                return real_scandir(target)

            with patch("agy_provider.paths.os.scandir", side_effect=mixed_scandir):
                # 仅允许扫描 2 条顶层记录：命名空间子目录不再展开，但已计入预算的顶层 preflight-* 仍须清理。
                removed_mixed = cleanup_stale_dirs(mixed_root, min_age_seconds=3600.0, now=past + 7200.0, max_entries=2)
            self.assertEqual(removed_mixed, 1)
            self.assertFalse(top_pre.exists())
            self.assertTrue((ns_first / "runtime-old").exists())
            self.assertNotIn(str(ns_first), mixed_calls)


@unittest.skipUnless(os.name == "nt", "Requires Windows filesystem semantics")
class WindowsPathTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.mkdtemp(prefix="agy paths 中文 ")
        if directory.startswith("\\\\?\\UNC\\"):
            directory = "\\\\" + directory[8:]
        elif directory.startswith("\\\\?\\"):
            directory = directory[4:]
        self.base = Path(directory)
        self.addCleanup(shutil.rmtree, windows_long_path(self.base))

    def root_for_agent_length(self, length):
        # mkdtemp's session- prefix plus eight random characters, followed by
        # workspace/AGENTS.md. Keep each component well below its own limit.
        tail = Path("session-xxxxxxxx") / "workspace" / "AGENTS.md"
        target = length - len(str(tail)) - 1
        root = self.base
        if target - len(str(root)) < 2:
            self.skipTest("TEMP is too deep for this exact boundary case")
        while target - len(str(root)) > 48:
            root /= "d" * 32
        return root / ("d" * (target - len(str(root)) - 1))

    def test_relative_paths_are_normalized_before_prefixing(self):
        for source in ("relative/../data", "\\data", "C:relative"):
            with self.subTest(source=source):
                path = Path(source)
                absolute = Path(os.path.abspath(path))
                self.assertEqual(
                    windows_long_path(path), windows_long_path(absolute)
                )
                self.assertNotIn("..", windows_long_path(path).parts)

    def test_agent_files_across_max_path_boundary(self):
        for length in (259, 260, 400, 800):
            with self.subTest(length=length):
                root = self.root_for_agent_length(length)
                home = make_home(root, "test persona")
                agents_md = home / "workspace" / "AGENTS.md"
                self.assertTrue(str(home).startswith("\\\\?\\"))
                prefix_length = len(str(windows_long_path(root))) - len(str(root))
                self.assertEqual(len(str(agents_md)) - prefix_length, length)
                content = agents_md.read_text(encoding="utf-8")
                self.assertIn("test persona", content)
                self.assertIn("No tools are available in this session.", content)
                self.assertFalse((home / "config").exists())
                self.assertTrue((home / "agy" / "settings.json").is_file())
                args = launch_args(LaunchInfo("agy.exe", "1.5.9", False), home)
                self.assertEqual(args[args.index("--gemini-dir") + 1], str(home))
                self.assertNotIn("--agent", args)
                shutil.rmtree(home)
                self.assertFalse(home.exists())

    def test_tools_persona_and_auth_bridge_keep_extended_home(self):
        root = self.root_for_agent_length(600)
        with patch("agy_provider.process.bridge_auth") as bridge:
            home = make_home(root, "tools persona", True, settings=Settings())
        bridge.assert_called_once_with(home)
        self.assertIn(
            "tools persona",
            (home / "workspace" / "AGENTS.md").read_text(encoding="utf-8"),
        )
        self.assertFalse((home / "config").exists())

    def test_write_failure_removes_deep_session(self):
        root = self.root_for_agent_length(600)
        with patch.object(Path, "write_text", side_effect=OSError("write failed")):
            with self.assertRaisesRegex(OSError, "write failed"):
                make_home(root, "test persona")
        self.assertEqual(list(windows_long_path(root).iterdir()), [])

    async def test_runtime_removes_deep_session_and_runtime_root(self):
        root = self.root_for_agent_length(600)
        runtime = Runtime(Settings(auth_bridge=False), root)
        self.addAsyncCleanup(runtime.close)
        home = make_home(runtime.root, "test persona")
        runtime.sessions["test"] = Session(home=home)
        await runtime.close()
        self.assertFalse(home.exists())
        self.assertFalse(runtime.root.exists())

    async def test_probe_custom_root_and_cleanup(self):
        root = self.root_for_agent_length(600)
        client = SimpleNamespace(
            proc=None,
            verified_read=False,
            start=AsyncMock(),
            # probe() treats an empty catalog as NO_MODELS and stays blocked, so
            # the stub must advertise at least one Gemini entry.
            new_session=AsyncMock(
                return_value={
                    "models": {
                        "currentModelId": "gemini-4-hydrogen-high",
                        "availableModels": [
                            {
                                "modelId": "gemini-4-hydrogen-high",
                                "name": "Gemini 4 Hydrogen (High)",
                            }
                        ],
                    }
                }
            ),
            close=AsyncMock(),
            capabilities={},
        )
        with (
            patch(
                "agy_provider.probe.discover",
                AsyncMock(return_value=LaunchInfo("agy.exe", "1.5.9", False)),
            ),
            patch("agy_provider.probe.AcpClient", return_value=client),
        ):
            report = await probe(Settings(auth_bridge=False), root=root)
        self.assertEqual(report["status"], "passed")
        argv, cwd = client.start.call_args.args
        self.assertTrue(argv[argv.index("--gemini-dir") + 1].startswith("\\\\?\\"))
        self.assertTrue(str(cwd).startswith("\\\\?\\"))
        client.new_session.assert_awaited_once_with(cwd)
        self.assertEqual(list(windows_long_path(root).iterdir()), [])

    def test_login_temp_directory_keeps_extended_root(self):
        root = self.root_for_agent_length(600)
        flow = LoginFlow(Settings(), root, AsyncMock())
        flow.root.mkdir(parents=True)
        with tempfile.TemporaryDirectory(prefix="login-", dir=flow.root) as directory:
            self.assertTrue(directory.startswith("\\\\?\\"))
            self.assertTrue(Path(directory).is_dir())
        self.assertEqual(list(flow.root.iterdir()), [])
