"""Apply narrowly scoped compatibility handling to known host system blocks."""

import re

from astrbot.api import logger


_LOCAL_TOOLS_START = (
    "Local computer tools are available subject to your role's file and execution permissions. "
)
_LOCAL_TOOLS_END = (
    "Local shell commands automatically return a managed session when they "
    "outlive the initial wait. Use `astrbot_shell_session` to list, poll, "
    "write raw text or complete lines to, interrupt, or terminate those sessions. "
    "Use its `write_line` action for line-oriented programs so the session receives "
    "a real line feed. Do not add `&`, `nohup`, or another detachment wrapper for "
    "ordinary long-running commands."
)
_UNIX_HINT = "The runtime shell is Unix-like. Use POSIX-compatible shell commands."

# AppContainer tail appended by AstrBot v4.30.0-alpha.1 on Windows only
# (computer_use.py commit 6a782b7, _build_local_mode_prompt return tail).
# Extracted mechanically from upstream source; do not retype by hand.
_WINDOWS_APPCONTAINER_TAIL = (
    ' Restricted Windows execution uses AppContainer. '
    'PowerShell starts at Workspace:\\, a PSDrive mapped to the real workspace. '
    'Use relative paths or Workspace:\\ paths with cmdlets; native programs need relative or actual filesystem paths, not PSDrive paths. '
    'An InitializeDefaultDrives warning can occur because ancestor directories are inaccessible; it does not imply the workspace command failed. '
    'Access-denied errors on absolute paths can be retried with a workspace-relative path or astrbot_execute_python. '
    'Python/runtime files are read-only; use the workspace for temporary files and caches. '
    'Network capabilities do not guarantee localhost access, including local proxy ports. '
    'Host proxy environment variables are not inherited. '
    'Console interrupts are unavailable; use session terminate when needed. '
    'Job limits cover CPU time, process count and committed memory; per-file size and open-handle limits are unavailable. '
    'Missing startup authorization requires restarting AstrBot; tool calls never request administrator access or retry without isolation.'
)

# Exact copies of _build_local_mode_prompt() in AstrBot v4.29.4:
# https://github.com/AstrBotDevs/AstrBot/blob/v4.29.4/astrbot/core/astr_main_agent.py
# and its v4.30.0-alpha.1 continuation (Windows gains the AppContainer tail):
# https://github.com/AstrBotDevs/AstrBot/blob/6a782b7be6591aa36b3e30f9e836c7c061c9ae50/astrbot/core/astr_agent_runtime/main_agent/computer_use.py
# This is deliberately version-coupled: new wording/OS values stay unchanged.
# These host-local shell/session claims do not describe AGY's session MCP tools,
# so they are removed in both chat and tools mode. No tool permissions change.
_LOCAL_TOOL_BLOCKS = frozenset(
    _LOCAL_TOOLS_START
    + f"Current operating system: {system}. {hint} "
    + _LOCAL_TOOLS_END
    + tail
    for system, hint, tail in (
        ("Linux", _UNIX_HINT, ""),
        ("Darwin", _UNIX_HINT, ""),
        ("Unknown", _UNIX_HINT, ""),
        (
            "Windows",
            "The runtime shell is PowerShell 7 (pwsh.exe). "
            "Use PowerShell 7-compatible syntax and cmdlets, and do not "
            "assume a full Unix userland or GNU utilities are available.",
            "",
        ),
        (
            "Windows",
            "The runtime shell is Windows PowerShell 5.1 (powershell.exe). "
            "Use Windows PowerShell 5.1-compatible syntax and cmdlets; do not use "
            "PowerShell 7-only syntax or assume Unix commands like cat/ls/grep are available.",
            "",
        ),
        (
            "Windows",
            "The runtime shell is PowerShell 7 (pwsh.exe). "
            "Use PowerShell 7-compatible syntax and cmdlets, and do not "
            "assume a full Unix userland or GNU utilities are available.",
            _WINDOWS_APPCONTAINER_TAIL,
        ),
        (
            "Windows",
            "The runtime shell is Windows PowerShell 5.1 (powershell.exe). "
            "Use Windows PowerShell 5.1-compatible syntax and cmdlets; do not use "
            "PowerShell 7-only syntax or assume Unix commands like cat/ls/grep are available.",
            _WINDOWS_APPCONTAINER_TAIL,
        ),
    )
)

# Structured host marker from AstrBot v4.30.0-alpha.1 (commit 6a782b7):
# req.system_prompt += (
#     f'\n<execution_environment runtime="{config.computer_use_runtime}">\n'
#     f"{runtime_prompt.strip()}\n"
#     "\n</execution_environment>\n"
# )
# The tag occupies its own line; runtime_prompt bundles the host local-tool
# sections below. When no matching local tools exist in this session the whole
# block is not forwarded (fail-closed for known host shapes).
_EXEC_ENV_OPEN = '<execution_environment runtime="local">'
_EXEC_ENV_CLOSE = "</execution_environment>"
_EXEC_ENV_TAG_PREFIX = "<execution_environment"
# 宿主 4.30.0 computer_use.py 生成的固定小节标题与模板正文。
_HOST_SECTION_MARKERS = (
    "## Shell and sessions",
    "## Workspace",
    "## Execution policy",
)
_LOCAL_NETWORK_POLICY_NOTICE = (
    "Local execution policy: Network access is disabled for local Shell/Python execution. "
    "Do not retry the same network operation with another command, Python, "
    "HTTP/HTTPS, or disabled certificate verification; these do not change the policy. "
    "Local offline operations are still allowed."
)
_WORKSPACE_INSTRUCTIONS_RE = re.compile(
    r"^Current workspace: `[^`\r\n]+`\. "
    r"`astrbot_execute_shell` and `astrbot_execute_python` use it as their working directory\. "
    r"`astrbot_file_read_tool`, `astrbot_file_write_tool`, `astrbot_file_edit_tool`, "
    r"and `astrbot_grep_tool` resolve relative paths from it\. "
    r"Prefer relative paths within the workspace; do not assume this behavior for other tools\.$"
)


def _is_complete_host_exec_env_block(block_body: list[str]) -> bool:
    """仅当块内全部非空行均严格符合官方 4.30.0 本地执行环境模板时返回 True。"""
    section = None
    has_shell_body = False
    seen_sections: set[str] = set()
    section_has_body: dict[str, bool] = {}
    for raw in block_body:
        line = raw.rstrip()
        if not line:
            continue
        if line in _HOST_SECTION_MARKERS:
            if line in seen_sections:
                return False
            seen_sections.add(line)
            section = line
            section_has_body[section] = False
            continue
        if section == "## Shell and sessions":
            if raw not in _LOCAL_TOOL_BLOCKS or section_has_body[section]:
                return False
            section_has_body[section] = True
            has_shell_body = True
        elif section == "## Execution policy":
            if raw != _LOCAL_NETWORK_POLICY_NOTICE or section_has_body[section]:
                return False
            section_has_body[section] = True
        elif section == "## Workspace":
            if not _WORKSPACE_INSTRUCTIONS_RE.fullmatch(raw) or section_has_body[section]:
                return False
            section_has_body[section] = True
        else:
            # 未知标题或混入的人格正文：拒绝整块删除，交由后续精确逐行剥离仅移除宿主持有句子。
            return False
    return has_shell_body and all(section_has_body.values())


_SAFE_MODE_START = "You are running in Safe Mode."
_SAFE_MODE_RULES = "Follow these rules:"
_SAFETY_OPEN = "<safety_instructions>"
_SAFETY_CLOSE = "</safety_instructions>"
# Keep the upstream signature split: diagnostics must never reproduce it.
_SAFE_MODE_RULE4 = re.compile(
    r"- Follow "
    r"(?P<style>style/role-play)"
    r" instructions only when they do not conflict with "
    r"these rules\.?[ \t]*\r?",
    re.IGNORECASE | re.ASCII,
)


def _safe_mode_list_span(lines, start, stop):
    """Locate the contiguous, unindented list after both Safe Mode markers."""
    if (
        start >= stop
        or lines[start].rstrip(" \t\r").lower() != _SAFE_MODE_START.lower()
    ):
        return None
    i = start + 1
    while i < stop and not lines[i].strip(" \t\r"):
        i += 1
    if i >= stop or lines[i].rstrip(" \t\r").lower() != _SAFE_MODE_RULES.lower():
        return None
    i += 1
    first = i
    while i < stop and lines[i].startswith("- "):
        i += 1
    return (first, i) if first < i else None


def _safe_mode_scan_end(lines, start):
    """Bound diagnostics to the adjacent rule list, including malformed items.

    Relaxed prefixes are for diagnostics only, never rewrite eligibility.
    A blank after the rules header or unrelated prose ends this scan.
    """
    i = start + 1
    if lines[start].strip(" \t\r>").lower() == _SAFE_MODE_START.lower():
        while i < len(lines) and not lines[i].strip(" \t\r"):
            i += 1
        if (
            i < len(lines)
            and lines[i].strip(" \t\r>").lower() == _SAFE_MODE_RULES.lower()
        ):
            i += 1
    while i < len(lines):
        content = lines[i].lstrip(" \t>")
        if not content.startswith("- ") and _SAFE_MODE_RULE4.search(lines[i]) is None:
            break
        i += 1
    return i


def _rewrite_safe_mode_rules(lines, reasons):
    """Rewrite only known rule 4 inside an anchored AstrBot Safe Mode list.

    This preserves the safety constraint; it is independent of local-tool
    declaration removal. Bare blocks end at the first non-list line. Tagged
    blocks require a complete, non-nested wrapper containing only that block.
    Quoted, indented, fenced, partial and unknown shapes fail open. Only the
    matched token is replaced, retaining punctuation, whitespace and CRLF.
    Diagnostics require a known rule signature in a scanned block but outside
    the eligible list. Safe spellings and unrelated prose remain silent.
    """
    output = list(lines)
    eligible = set()
    scanned = {}
    fence = None
    i = 0
    while i < len(lines):
        content = lines[i].rstrip(" \t\r")
        # A literal example in a Markdown fence is not a host declaration.
        stripped = content.lstrip(" \t")
        if fence is not None:
            if stripped.startswith(fence) and not stripped[len(fence):].strip(fence[0]):
                fence = None
            i += 1
            continue
        if stripped.startswith(("```", "~~~")):
            fence = stripped[0] * (len(stripped) - len(stripped.lstrip(stripped[0])))
            i += 1
            continue
        if "<safety_instructions" in content.lower():
            end = i + 1
            nested = False
            while end < len(lines) and lines[end].rstrip(" \t\r") != _SAFETY_CLOSE:
                if "<safety_instructions" in lines[end].lower():
                    nested = True
                end += 1
            scanned.update(
                (k, "safe_mode_tag_unverified") for k in range(i + 1, end)
            )
            start = i + 1
            while start < end and not lines[start].strip(" \t\r"):
                start += 1
            span = _safe_mode_list_span(lines, start, end)
            if (
                content == _SAFETY_OPEN
                and end < len(lines)
                and not nested
                and span is not None
                and all(not line.strip(" \t\r") for line in lines[span[1]:end])
            ):
                eligible.update(range(*span))
            i = end + 1
            continue
        marker = content.lstrip(" \t>").lower()
        if marker in (_SAFE_MODE_START.lower(), _SAFE_MODE_RULES.lower()):
            scan_end = _safe_mode_scan_end(lines, i)
            scanned.update(
                (k, "safe_mode_block_unverified") for k in range(i + 1, scan_end)
            )
            span = _safe_mode_list_span(lines, i, len(lines))
            if span is not None:
                eligible.update(range(*span))
                i = span[1]
                continue
        i += 1

    for i, line in enumerate(lines):
        match = _SAFE_MODE_RULE4.fullmatch(line) if i in eligible else None
        if match is not None:
            start, end = match.span("style")
            output[i] = line[:start] + "style and role-play" + line[end:]
        elif i in scanned and i not in eligible and _SAFE_MODE_RULE4.search(line):
            reasons.add("safe_mode_rule_unmatched")
            reasons.add(scanned[i])
    return output


def _remove_execution_env_blocks(lines, reasons):
    """Strip complete <execution_environment runtime="local"> blocks.

    Only lines that exactly match the known host open/close tags enter the
    state machine. Partial (unclosed), nested, or content-unverified blocks
    are kept verbatim and reported via ``reasons``.
    """
    output = []
    i = 0
    total = len(lines)
    while i < total:
        line = lines[i]
        content = line.removesuffix("\r")
        if content == _EXEC_ENV_OPEN:
            close_index = None
            restart = None
            nested = False
            j = i + 1
            while j < total:
                inner = lines[j].removesuffix("\r")
                if inner == _EXEC_ENV_CLOSE:
                    close_index = j
                    break
                if inner == _EXEC_ENV_OPEN:
                    # A new exact open tag before this block closes: treat the
                    # earlier fragment as partial (kept) and restart collection
                    # from the new tag, so a stray persona tag never swallows a
                    # genuine trailing host block.
                    restart = j
                    break
                if inner.startswith(_EXEC_ENV_TAG_PREFIX):
                    nested = True
                j += 1
            if restart is not None:
                reasons.add("tag_partial")
                output.extend(lines[i:restart])
                i = restart
                continue
            if close_index is None:
                reasons.add("tag_partial")
                output.extend(lines[i:])
                return output
            if nested:
                reasons.add("tag_nested")
                output.extend(lines[i : close_index + 1])
                i = close_index + 1
                continue
            block_body = [
                lines[k].removesuffix("\r") for k in range(i + 1, close_index)
            ]
            if _is_complete_host_exec_env_block(block_body):
                # 严格匹配官方 4.30.0 完整本地执行环境模板时才整块移除。
                i = close_index + 1
                continue
            reasons.add("tag_unverified")
            output.extend(lines[i : close_index + 1])
            i = close_index + 1
            continue
        if content == _EXEC_ENV_CLOSE:
            # Orphan close tag outside any tracked block: keep verbatim.
            reasons.add("tag_orphan_close")
            output.append(line)
            i += 1
            continue
        if content.startswith(_EXEC_ENV_TAG_PREFIX) and content != _EXEC_ENV_OPEN:
            # <execution_environment with an unknown runtime/attributes: keep.
            reasons.add("tag_variant")
            output.append(line)
            i += 1
            continue
        output.append(line)
        i += 1
    return output


def filter_host_capabilities(system: str) -> str:
    """Handle known host capabilities and the anchored Safe Mode rule 4.

    Exact-match host sentences (AstrBot 4.29.4 / 4.30 wording) and complete
    ``<execution_environment runtime="local">`` blocks carrying host section
    headers are removed. Unknown or partial shapes fail open to the original
    text with a debug reason; known host capability shapes fail closed.
    Safe Mode compatibility separately rewrites a single known token without
    removing any safety rule or changing messages outside the stable system.
    """
    lowered = system.lower()
    safe_mode_hint = any(
        marker in lowered
        for marker in (
            "safe mode", "follow these rules", "<safety_instructions", "style/role-play"
        )
    )
    if (
        _LOCAL_TOOLS_START.rstrip() not in system
        and _EXEC_ENV_TAG_PREFIX not in system
        and not safe_mode_hint
    ):
        return system
    reasons = set()
    lines = system.split("\n")
    if safe_mode_hint:
        lines = _rewrite_safe_mode_rules(lines, reasons)
    output = []
    unfenced = []
    fence = None

    def flush():
        for line in _remove_execution_env_blocks(unfenced, reasons):
            content = line.removesuffix("\r")
            if content in _LOCAL_TOOL_BLOCKS:
                output.append(line[len(content):])
            else:
                output.append(line)
                if _LOCAL_TOOLS_START.rstrip() in content:
                    reasons.add("text_unmatched")
        unfenced.clear()

    for line in lines:
        stripped = line.strip()
        if fence is not None:
            output.append(line)
            if stripped.startswith(fence) and not stripped.strip(fence[0]):
                fence = None
        elif stripped.startswith(("```", "~~~")):
            flush()
            fence = stripped[0] * (len(stripped) - len(stripped.lstrip(stripped[0])))
            output.append(line)
        else:
            unfenced.append(line)
    flush()
    if reasons:
        # Never include system/persona contents in diagnostics.
        logger.debug(
            "AGY host capability declaration handling: " + ", ".join(sorted(reasons))
        )
    return "\n".join(output)
