"""版本一致性、分发归档配置、敏感扫描增强与历史二分裁剪等价性测试。"""

import ast
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
from urllib.parse import unquote, urlsplit
from zipfile import ZipFile

from tests import astrbot_stub  # noqa: F401
from agy_provider._version import PLUGIN_VERSION
from agy_provider.messages import digest, prompt_blocks, replay
from tools import check_sensitive

REPO_ROOT = Path(__file__).resolve().parents[1]
SETUP_ROOT = REPO_ROOT / "views" / "setup"
JS_IMPORT = re.compile(
    r"""^\s*(?:import\s+(?:[^;'"()]+?\s+from\s+)?|"""
    r"""export\s+(?:\*(?:\s+as\s+\w+)?|\{[^}]*\})\s+from\s+)['"]([^'"]+)['"]""",
    re.MULTILINE,
)
CSS_IMPORT = re.compile(r"""@import\s+(?:url\(\s*)?['"]?([^'"\s);]+)""")


class _ViewLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        tag_name = tag.lower()
        attr_map = {k.lower(): v for k, v in attrs if v}
        # 对脚本与样式等可执行/渲染依赖，严格收集且不得因外部 scheme/netloc 跳过。
        if tag_name == "script" and "src" in attr_map:
            self.links.append((True, attr_map["src"]))
        elif tag_name == "link" and "href" in attr_map:
            self.links.append((True, attr_map["href"]))
        else:
            for key in ("src", "href"):
                if key in attr_map:
                    self.links.append((False, attr_map[key]))


def _git(*args, env=None) -> bytes:
    return subprocess.run(
        ["git", *args], cwd=REPO_ROOT, env=env, check=True, capture_output=True,
    ).stdout


def _view_archive() -> bytes:
    if not _git("status", "--porcelain", "--untracked-files=all", "--", "views/setup", ".gitattributes"):
        return _git("archive", "--format=zip", "HEAD")

    # 开发时归档候选源码。独立索引和对象目录保护主仓库、暂存区及其他 worktree。
    objects = _git("rev-parse", "--path-format=absolute", "--git-path", "objects").decode().strip()
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        object_dir = directory / "objects"
        object_dir.mkdir()
        env = {
            **os.environ,
            "GIT_INDEX_FILE": str(directory / "index"),
            "GIT_OBJECT_DIRECTORY": str(object_dir),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": objects,
        }
        _git("read-tree", "HEAD", env=env)
        _git("add", "--all", "--", "views/setup", ".gitattributes", env=env)
        tree = _git("write-tree", env=env).decode().strip()
        return _git("archive", "--format=zip", tree, env=env)


def _linear_replay_reference(messages: list[dict], budget: int) -> tuple[str, int]:
    """原始逐条推进的历史重放参考实现，用于验证二分查找字节级等价性。"""
    latest = messages[-1]["content"]
    if len(messages) == 1:
        return latest, 0

    def encode(history, omitted):
        body = json.dumps(
            {"omitted_messages": omitted, "messages": history}, ensure_ascii=False
        )
        body = body.replace("<", "\\u003c").replace(">", "\\u003e").replace("/", "\\u002f")
        return f"<astrbot_history>\n{body}\n</astrbot_history>\n\n{latest}"

    history = messages[:-1]
    omitted = 0
    while history:
        packed = encode(history, omitted)
        if len(packed.encode()) <= budget:
            return packed, omitted
        history = history[1:]
        omitted += 1
        while history and history[0]["role"] == "assistant":
            history = history[1:]
            omitted += 1
    return encode([], omitted), omitted


class ReleaseHygieneTests(unittest.TestCase):
    def test_runtime_uses_astrbot_logger_instead_of_stdlib_logging(self):
        sources = [REPO_ROOT / "__init__.py", REPO_ROOT / "main.py",
                   *sorted((REPO_ROOT / "agy_provider").rglob("*.py"))]
        for path in sources:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imports = [item.name for item in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0:
                    imports = [node.module]
                else:
                    continue
                self.assertFalse(
                    any(name.split(".")[0] == "logging" for name in imports),
                    f"{path.relative_to(REPO_ROOT)}:{node.lineno} must import logger from astrbot.api",
                )

    def test_setup_view_static_dependencies_are_safe_and_archived(self):
        if not shutil.which("git") or not (REPO_ROOT / ".git").exists():
            self.skipTest("需要 Git 工作树以验证真实分发归档")

        files = set()
        pending = [SETUP_ROOT / "index.html", SETUP_ROOT / "app.js", SETUP_ROOT / "style.css"]
        while pending:
            path = pending.pop()
            if path in files:
                continue
            self.assertTrue(path.is_file(), path)
            files.add(path)
            source = path.read_text(encoding="utf-8")
            if path.suffix == ".html":
                parser = _ViewLinks()
                parser.feed(source)
                links = parser.links
            elif path.suffix == ".js":
                links = [(True, link) for link in JS_IMPORT.findall(source)]
            else:
                links = [(True, link) for link in CSS_IMPORT.findall(source)]

            for must_be_local, link in links:
                url = urlsplit(link)
                relative = unquote(url.path)
                if not must_be_local and (url.scheme or url.netloc or not relative.endswith((".js", ".css"))):
                    continue
                with self.subTest(importer=path.relative_to(SETUP_ROOT), link=link):
                    self.assertFalse(url.scheme or url.netloc, f"禁止视图引用外部依赖：{link}")
                    self.assertTrue(relative.endswith((".js", ".css")))
                    if path.suffix == ".js":
                        self.assertTrue(relative.startswith("./"))
                    self.assertNotIn("\\", relative)
                    self.assertNotIn("..", relative.split("/"))
                    self.assertFalse(relative.startswith("/"))
                    dependency = path.parent / relative
                    resolved = dependency.resolve()
                    self.assertTrue(resolved.is_relative_to(SETUP_ROOT.resolve()))
                    self.assertNotEqual(dependency.relative_to(SETUP_ROOT).parts[0], "assets")
                    self.assertNotEqual(resolved.relative_to(SETUP_ROOT.resolve()).parts[0], "assets")
                    pending.append(dependency)

        modules = set((SETUP_ROOT / "modules").glob("*.js"))
        self.assertTrue(modules)
        self.assertTrue(modules <= files, f"模块未接入页面入口：{modules - files}")
        with ZipFile(BytesIO(_view_archive())) as archive:
            names = set(archive.namelist())
            for path in files:
                name = path.relative_to(REPO_ROOT).as_posix()
                self.assertIn(name, names)
                self.assertEqual(archive.read(name), path.read_bytes(), name)
            self.assertFalse(any(name.startswith("views/setup/assets/") for name in names))

    def test_setup_view_javascript_passes_node_syntax_check(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("本机未安装 Node.js，CI 会执行前端语法检查")
        for path in sorted(SETUP_ROOT.rglob("*.js")):
            with self.subTest(script=path.relative_to(SETUP_ROOT)):
                result = subprocess.run([node, "--check", str(path)], capture_output=True, check=False)
                self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))

    def test_single_source_version_matches_metadata_and_runtime_modules(self):
        meta_text = (REPO_ROOT / "metadata.yaml").read_text(encoding="utf-8")
        match = re.search(r"^version:\s*(\S+)\s*$", meta_text, re.MULTILINE)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), PLUGIN_VERSION)

        for rel_path in (
            "main.py",
            "agy_provider/transport.py",
            "agy_provider/mcp_bridge.py",
        ):
            source = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
            self.assertIn("PLUGIN_VERSION", source, f"{rel_path} 应引用 PLUGIN_VERSION")

    def test_gitattributes_excludes_dev_artifacts_and_keeps_runtime_files(self):
        gitattrs = REPO_ROOT / ".gitattributes"
        self.assertTrue(gitattrs.is_file())
        if shutil.which("git") and (REPO_ROOT / ".git").exists():
            ignored = [
                "tests",
                "docs",
                "docs/archive",
                "docs/archive/review-bundle",
                "tools",
                ".github",
                "AGENTS.md",
                "docs/archive/HANDOFF_0.4.0.md",
            ]
            kept = [
                "main.py",
                "metadata.yaml",
                "_conf_schema.json",
                "agy_provider",
                "agy_provider/provider.py",
                "views/setup/app.js",
            ]
            proc = subprocess.run(
                ["git", "check-attr", "export-ignore", *ignored, *kept],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
            )
            lines = proc.stdout.strip().splitlines()
            for line in lines[: len(ignored)]:
                self.assertTrue(line.endswith(": set"), line)
            for line in lines[len(ignored) :]:
                self.assertFalse(line.endswith(": set"), line)

    def test_sensitive_scanner_catches_oauth_and_proxy_creds_without_echoing(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / "sample.txt"
            tok_google = "ya29." + "A1b2C3d4E5f6G7h8I9j0K1l2M3"
            tok_refresh = "1//" + "0gAbCdEfGhIjKlMnOpQrStUvWxYz"
            tok_gho = "gho_" + "9" * 26
            proxy_real = "socks5h://" + "ops_user" + ":" + "RealPass987" + "@10.0.0.2:1080"
            proxy_fake = "http://user:fake-password" + "@127.0.0.1:7890"
            sample.write_text(
                "\n".join([tok_google, tok_refresh, tok_gho, proxy_real, proxy_fake]),
                encoding="utf-8",
            )
            hits = check_sensitive.scan(sample)
            self.assertEqual(len(hits), 4)
            joined = "\n".join(hits)
            self.assertNotIn("RealPass987", joined)
            self.assertNotIn(tok_google, joined)

    def test_history_replay_matches_linear_reference(self):
        messages = []
        for i in range(12):
            messages.append({"role": "user", "content": f"问题 {i}：" + ("内容" * 20)})
            messages.append({"role": "assistant", "content": f"回答 {i}：" + ("回复" * 25)})
        messages.append({"role": "user", "content": "当前最新提问"})

        for budget in (300, 600, 1200, 2500, 10000):
            with self.subTest(budget=budget):
                self.assertEqual(
                    replay(messages, budget),
                    _linear_replay_reference(messages, budget),
                )

        img_part = {"type": "image", "mimeType": "image/png", "data": "QUJD" * 30}
        mm_messages = [
            {"role": "user", "content": [{"type": "text", "text": "旧图1 " * 20}, img_part]},
            {"role": "assistant", "content": "看到图1 " * 20},
            {"role": "user", "content": [{"type": "text", "text": "旧图2 " * 20}, img_part]},
            {"role": "assistant", "content": "看到图2 " * 20},
            {"role": "user", "content": "最新追问"},
        ]
        blocks, omitted = prompt_blocks(mm_messages, 650)
        self.assertGreater(omitted, 0)
        self.assertEqual(blocks[0]["type"], "text")
        self.assertIn(f'"omitted_messages": {omitted}', blocks[0]["text"])
        expected_sha = digest(img_part)
        if any(b.get("type") == "image" for b in blocks):
            self.assertIn(expected_sha, blocks[0]["text"])

        with self.subTest(budget=900, scenario="historical_image_retained_as_placeholder"):
            blocks_900, omitted_900 = prompt_blocks(mm_messages, 900)
            self.assertEqual(omitted_900, 2)
            self.assertFalse(any(b.get("type") == "image" for b in blocks_900))
            self.assertIn(expected_sha, blocks_900[0]["text"])
            self.assertIn('"status": "historical"', blocks_900[0]["text"])
            self.assertNotIn("Conversation attachment", blocks_900[0]["text"])

        with self.subTest(budget=1000, scenario="current_turn_image_under_trim"):
            cur_img = {"type": "image", "mimeType": "image/png", "data": "WFla" * 30}
            mm_cur_messages = mm_messages[:-1] + [
                {"role": "user", "content": [{"type": "text", "text": "当前追问"}, cur_img]}
            ]
            cur_blocks, cur_omitted = prompt_blocks(mm_cur_messages, 1000)
            self.assertEqual(cur_omitted, 2)
            self.assertEqual([b.get("type") for b in cur_blocks], ["text", "image"])
            self.assertEqual(cur_blocks[1], cur_img)
            history_part, current_tail = cur_blocks[0]["text"].split("</astrbot_history>", 1)
            self.assertIn(expected_sha, history_part)
            self.assertIn('"status": "historical"', history_part)
            self.assertNotIn("当前追问", history_part)
            self.assertNotIn(digest(cur_img), history_part)
            self.assertIn("当前追问", current_tail)


if __name__ == "__main__":
    unittest.main()
