#!/usr/bin/env python3
"""轻量敏感信息扫描（防再发生，issue #18 P1）。

扫描邮箱、中国大陆手机号、凭据与认证元数据模式，用于 CI 与提交前检查。
用法：
  python3 tools/check_sensitive.py            # 扫描整个仓库
  python3 tools/check_sensitive.py --staged   # 仅扫描 Git 暂存区变更文件（适合 pre-commit）
  python3 tools/check_sensitive.py 文件/目录  # 指定路径
返回码：0 = 无命中；1 = 命中敏感模式（CI 失败）。
白名单只放通用占位符，不放真实账号；命中检查点请先人工确认。
"""
import os
import re
import subprocess
import sys
from pathlib import Path

EXCLUDE_DIRS = {
    ".git", "__pycache__", "node_modules", ".pytest_cache", ".ruff_cache",
    ".venv", "data", "cache", ".hermes", "scratch",
}
BINARY_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".zip", ".db",
                   ".pyc", ".lock", ".woff", ".woff2", ".icns", ".ico"}
# 通用占位符域名/示例值，不视为泄露
ALLOW_TOKENS = {
    "example.com", "example.org", "example.net", "example.cn",
    "your@email.com", "user@example.com", "noreply@github.com",
    "users.noreply.github.com", "placeholder", "REDACTED", "«EMAIL»",
}
PATTERNS = [
    # 邮箱：排除已在 ALLOW_TOKENS 中出现的完整匹配
    ("email", re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+")),
    # 中国大陆手机号
    ("phone", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
    # GitHub / OpenAI / Google API key 及 Google OAuth 令牌形态
    ("secret", re.compile(
        r"(?:\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
        r"sk-[A-Za-z0-9]{20,}|AIza[A-Za-z0-9_\-]{20,}|xox[baprs]-[A-Za-z0-9\-]{10,}|"
        r"ya29\.[A-Za-z0-9_\-]{20,})\b|(?<![A-Za-z0-9])1//[0-9A-Za-z_\-]{20,})")),
    # 内嵌账密的代理或 HTTP URL
    ("url_cred", re.compile(
        r"(?:https?|socks5h?)://[^/\s:@'\"<>]+:[^/\s@'\"<>]+@[A-Za-z0-9.\-\[\]]+")),
    # 认证元数据关键字（账号标识伴随的字段名）
    ("auth_meta", re.compile(
        r"(authMethod\s*[=:]\s*\S+|quotaProject\s*[=:]\s*\S+|applyAuth" r"Result|"
        r"access_token\s*[=:]\s*\S+|refresh_token\s*[=:]\s*\S+|"
        r"client_secret\s*[=:]\s*\S+|password\s*[=:]\s*['\"]?\S+)", re.I)),
]

# 仅登记仓库中有来源的合成测试值，域名或子串不构成豁免依据。
URL_FIXTURES = {
    "http://user:fake-password" + "@127.0.0.1",
    "http://user:fake-password" + "@localhost",
    "http://user:pass" + "@example.invalid",
}


def _label(path):
    rel = path.as_posix()
    if path.is_absolute():
        rel = path.name
    if any(rx.search(rel) for _, rx in PATTERNS):
        return "<redacted-path>"
    return "".join(c if c.isprintable() else "_" for c in rel)


def _scan_bytes(path, data):
    hits = []
    for lineno, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), 1):
        urls = list(PATTERNS[3][1].finditer(line))
        for kind, rx in PATTERNS:
            for match in rx.finditer(line):
                value = match[0]
                if kind == "email" and (
                    value in ALLOW_TOKENS or (value == "+" + "@unittest.skipUnless" and match.start() == 0)
                    or any(
                        url.start() <= match.start() and match.end() <= url.end() for url in urls
                    )
                ):
                    continue
                if kind == "url_cred" and value in URL_FIXTURES:
                    continue
                hits.append(f"{_label(path)}:{lineno} [{kind}]")
    return hits


def _link(path):
    return path.is_symlink() or getattr(path.lstat(), "st_file_attributes", 0) & 0x400


def scan(path: Path):
    if any(_link(p) for p in (*reversed(path.absolute().parents), path)):
        return []
    if path.is_file():
        return [] if path.suffix.lower() in BINARY_SUFFIXES else _scan_bytes(path, path.read_bytes())

    def fail(error):
        raise error

    hits = []
    for directory, dirs, files in os.walk(path, followlinks=False, onerror=fail):
        base = Path(directory)
        dirs[:] = [d for d in dirs if d not in EXCLUDE_DIRS and not _link(base / d)]
        for name in files:
            f = base / name
            if name in EXCLUDE_DIRS or f.suffix.lower() in BINARY_SUFFIXES or _link(f) or not f.is_file():
                continue
            hits.extend(_scan_bytes(f.relative_to(path), f.read_bytes()))
    return hits


def staged_hits():
    def git(*args):
        return subprocess.run(["git", *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              check=True).stdout

    changed = git("diff", "--cached", "--name-only", "-z", "--diff-filter=ACMRT")
    if not changed:
        return []
    # 仅根据索引模式识别普通文件，工作树即使被替换成链接也不会影响判断。
    files = set()
    for entry in git("ls-files", "--stage", "-z").split(b"\0"):
        if entry:
            meta, name = entry.split(b"\t", 1)
            if meta.startswith((b"100644 ", b"100755 ")):
                files.add(name)
    hits = []
    for name in changed.rstrip(b"\0").split(b"\0"):
        if not name:
            continue
        path = Path(os.fsdecode(name))
        if name in files and path.suffix.lower() not in BINARY_SUFFIXES:
            hits.extend(_scan_bytes(path, git("show", ":" + os.fsdecode(name))))
    return hits


def main():
    # 兼容英文 Windows（cp1252）等非 UTF-8 控制台代码页，避免中文摘要输出触发 UnicodeEncodeError。
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    args = sys.argv[1:]
    try:
        if args == ["--staged"]:
            total = staged_hits()
        elif "--staged" in args:
            print("--staged 不能与显式路径同时指定。", file=sys.stderr)
            return 2
        else:
            total = [hit for arg in args or ["."] for hit in scan(Path(arg))]
    except (OSError, subprocess.CalledProcessError):
        print("敏感扫描未能读取文件或 Git 索引。", file=sys.stderr)
        return 2
    if total:
        for hit in sorted(set(total)):
            print(f"SENSITIVE: {hit}", file=sys.stderr)
        return 1
    print("敏感扫描通过：无命中")
    return 0


if __name__ == "__main__":
    sys.exit(main())
