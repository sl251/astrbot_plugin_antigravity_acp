"""On-demand official CLI /usage. Keep only projected quota fields in memory."""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import stat
import time
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from .errors import AgyError, remote_error
from .process import build_child_env, capture, cli_version, resolve_binary, spawn, stop_process

CACHE_TTL_SECONDS = 60
RETRY_COOLDOWN_SECONDS = 60
MANUAL_RETRY_ERRORS = {"AUTH", "NOT_INSTALLED", "UNSUPPORTED"}
CONNECTION_ERRORS = {"PROXY", "PROXY_AUTH", "NETWORK", "TLS"}

MESSAGES = {
    "AUTH": "请在环境与认证页完成官方 CLI 登录。",
    "TIMEOUT": "额度查询超时。",
    "NOT_INSTALLED": "未找到配置的 AGY CLI。",
    "UNSUPPORTED": "此 CLI 未确认支持无生成的额度查询。",
    "QUOTA_FORMAT": "CLI 返回的额度格式无法识别。",
    "QUOTA_FAILED": "官方 CLI 未能完成额度查询。",
    "ENV_CHANGED": "登录环境已变化，请重新查询。",
}


def _label(value):
    if not isinstance(value, str) or not re.fullmatch(r"[\w ()+.,/–-]{1,200}", value):
        raise ValueError
    return value


def _groups(raw):
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict) or not isinstance(payload.get("status"), str):
            raise ValueError
        if payload["status"].lower() not in {"success", "complete"}:
            reason = str(payload.get("error", ""))
            detail = remote_error(reason[:4096])
            if detail.code in CONNECTION_ERRORS:
                raise detail
            if "authenticat" in reason.lower():
                raise AgyError("AUTH", MESSAGES["AUTH"])
            raise AgyError("QUOTA_FAILED", MESSAGES["QUOTA_FAILED"])
        command = payload["command"]
        if command["name"] != "usage" or ("num_turns" in payload and (type(payload["num_turns"]) is not int or payload["num_turns"] != 0)):
            raise ValueError
        groups = command["data"]["groups"]
        if not isinstance(groups, list):
            raise ValueError
        projected = []
        for group in groups:
            models = []
            description = group.get("description")
            prefix = "Models within this group:"
            if isinstance(description, str) and description.startswith(prefix):
                models = [_label(name.strip()) for name in description[len(prefix):].split(",") if name.strip()]
            buckets = []
            if not isinstance(group["buckets"], list):
                raise ValueError
            for row in group["buckets"]:
                fraction = row["remaining_fraction"]
                if type(fraction) not in (int, float) or not 0 <= fraction <= 1:
                    raise ValueError
                stamp = row.get("reset_time")
                if stamp is not None:
                    parsed = datetime.fromisoformat(stamp)
                    if parsed.tzinfo is None:
                        raise ValueError
                    utc = parsed.astimezone(timezone.utc)
                    stamp = None if fraction == 1 and utc == datetime(1970, 1, 1, tzinfo=timezone.utc) else utc.isoformat()
                buckets.append({"id": _label(row["id"]), "name": _label(row["name"]),
                                "window": _label(row["window"]), "remaining_fraction": fraction,
                                "reset_time": stamp})
            projected.append({"name": _label(group["name"]), "models_shared": models, "buckets": buckets})
        return projected
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, RecursionError):
        raise AgyError("QUOTA_FORMAT", MESSAGES["QUOTA_FORMAT"]) from None


async def _usage(binary, env, cwd):
    proc = await spawn([binary, "-p", "/usage", "--output-format", "json"], cwd, env=env)
    async def stdout():
        buf = bytearray()
        while chunk := await proc.stdout.read(8192):
            if len(buf) + len(chunk) > 256 * 1024:
                raise AgyError("QUOTA_FORMAT", MESSAGES["QUOTA_FORMAT"])
            buf.extend(chunk)
        return buf

    async def stderr():
        tail = b""
        while chunk := await proc.stderr.read(4096):
            window = tail + chunk.lower()
            if any(marker in window for marker in (b"accounts.google.com/", b"oauth2/auth",
                    b"authentication failed", b"authorization code", b"sign in to continue")):
                detail = remote_error(window.decode("utf-8", "replace"))
                if detail.code == "PROXY_AUTH":
                    raise detail
                raise AgyError("AUTH", MESSAGES["AUTH"])
            if b"unknown flag" in window or b"unknown command" in window:
                raise AgyError("UNSUPPORTED", MESSAGES["UNSUPPORTED"])
            tail = window[-4096:]
        return tail

    tasks = [asyncio.create_task(stdout()), asyncio.create_task(stderr())]
    try:
        proc.stdin.close()
        out, err = await asyncio.gather(*tasks)
        rc = await proc.wait()
        if rc != 0:
            detail = remote_error(err.decode("utf-8", "replace"))
            if detail.code in CONNECTION_ERRORS:
                detail.exit_code = rc
                raise detail
            if b"authentication failed" in out.lower():
                raise AgyError("AUTH", MESSAGES["AUTH"], exit_code=rc)
            raise AgyError("QUOTA_FAILED", MESSAGES["QUOTA_FAILED"], exit_code=rc)
        try:
            return _groups(out)
        except AgyError as exc:
            exc.exit_code = rc
            raise
    finally:
        try:
            await stop_process(proc)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


def _environment():
    # Metadata changes (including atomic replacement) invalidate even warm data.
    home = Path.home()
    try:
        info = (home / ".gemini/antigravity-cli/antigravity-oauth-token").lstat()
        stamp = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size)
        observable = stat.S_ISREG(info.st_mode)
    except OSError:
        stamp, observable = None, False
    return (str(home), os.environ.get("XDG_CONFIG_HOME"), os.environ.get("XDG_DATA_HOME"),
            os.environ.get("DBUS_SESSION_BUS_ADDRESS"), stamp), observable


class QuotaService:
    def __init__(self, settings, *, logger=None):
        self.settings = settings
        self.logger = logger if logger is not None else logging.getLogger(__name__)
        self.version_cache = None
        self.secret = secrets.token_bytes(32)
        self.key = None
        self.task = None
        self.closed = False
        self.generation = 0
        self.invalidate()

    def invalidate(self):
        self.generation += 1
        self.data = {}
        self.updated = None
        self.error = None
        self.retry_after = 0

    def _sync(self):
        key, observable = _environment()
        if self.key != key:
            self.key = key
            self.invalidate()
        return observable

    def snapshot(self):
        self._sync()
        env_id = hmac.new(self.secret, repr(self.key).encode(), hashlib.sha256).hexdigest()[:16]
        return {"schema_version": 1, "source": "official_cli", "login_env": env_id,
                "cli_version": None, "capability": "unknown", "groups": [], "fetched_at": None,
                **self.data, "stale": bool(self.error or (
                    self.updated is not None and time.monotonic() - self.updated >= CACHE_TTL_SECONDS)),
                "error": self.error}

    async def refresh(self, *, force=False):
        if self.closed:
            raise AgyError("CLOSED", "插件已停用。")
        data = self.snapshot()
        generation = self.generation
        if self.task is None or self.task.done():
            if not force and ((data["fetched_at"] and not data["stale"])
                              or time.monotonic() < self.retry_after):
                return data
            self.task_generation = generation
            self.task = asyncio.create_task(self._refresh(generation))
            self.task.add_done_callback(self._finished)
        same_environment = generation == self.task_generation
        try:
            result, result_generation = await asyncio.shield(self.task)
        except asyncio.CancelledError:
            if not self.closed or asyncio.current_task().cancelling():
                raise
            raise AgyError("CLOSED", "插件已停用。") from None
        if self.closed:
            raise AgyError("CLOSED", "插件已停用。")
        if not same_environment:
            return await self.refresh(force=force)
        self._sync()
        if result_generation != self.generation:
            return self._environment_changed()
        return result

    def _finished(self, task):
        if self.task is task:
            self.task = None

    def _environment_changed(self):
        return {**self.snapshot(), "stale": True, "groups": [], "fetched_at": None,
                "error": {"code": "ENV_CHANGED", "message": MESSAGES["ENV_CHANGED"]}}

    async def _cli_version(self, binary, env):
        try:
            info = Path(binary).stat()
            key = (binary, info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)
        except OSError:
            key = None
        if self.version_cache is not None and self.version_cache[0] == key:
            return self.version_cache[1]
        self.version_cache = None
        version = cli_version(await capture([binary, "--version"], 30, env=env))
        if key is not None and version is not None:
            self.version_cache = (key, version)
        return version

    async def _refresh(self, generation):
        version = code = None
        started = time.monotonic()
        version_ms = usage_ms = None
        stage = "resolve"
        try:
            async with asyncio.timeout(30):
                binary = resolve_binary(self.settings)
                env = build_child_env(self.settings)
                stage = "version"
                probe_start = time.monotonic()
                try:
                    version = await self._cli_version(binary, env)
                finally:
                    version_ms = round((time.monotonic() - probe_start) * 1000)
                # Older clients may treat an unknown slash command as a prompt.
                if not version or tuple(map(int, version.split("."))) < (1, 5, 17):
                    raise AgyError("UNSUPPORTED", MESSAGES["UNSUPPORTED"])
                stage = "tempdir"
                directory = tempfile.TemporaryDirectory(prefix="agy-usage-")
                stage = "usage"
                usage_start = time.monotonic()
                try:
                    groups = await _usage(binary, env, Path(directory.name))
                finally:
                    usage_ms = round((time.monotonic() - usage_start) * 1000)
                    try:
                        directory.cleanup()
                    except OSError as exc:
                        self.logger.warning(
                            f"AGY quota stage=cleanup exception={type(exc).__name__} "
                            f"errno={exc.errno} winerror={getattr(exc, 'winerror', None)}"
                        )
        except (AgyError, OSError, ValueError) as exc:
            reason = "TIMEOUT" if isinstance(exc, TimeoutError) else getattr(exc, "code", "QUOTA_FAILED")
            code = "NOT_INSTALLED" if reason == "COMMAND_NOT_FOUND" else reason
            if code not in MESSAGES:
                code = "QUOTA_FAILED"
            self.logger.warning(
                f"AGY quota stage={stage} code={code} reason={reason} exception={type(exc).__name__} "
                f"exit_code={getattr(exc, 'exit_code', None)} errno={getattr(exc, 'errno', None)} "
                f"winerror={getattr(exc, 'winerror', None)} version_ms={version_ms} usage_ms={usage_ms} "
                f"total_ms={round((time.monotonic() - started) * 1000)}"
            )
        else:
            self.logger.debug(
                f"AGY quota version_ms={version_ms} usage_ms={usage_ms} "
                f"total_ms={round((time.monotonic() - started) * 1000)}"
            )
        observable = self._sync()
        if generation != self.generation:
            return self._environment_changed(), self.generation
        if code == "AUTH":
            self.invalidate()
        self.data["cli_version"] = version
        if code:
            self.error = {"code": code, "message": MESSAGES[code]}
            if observable:
                self.retry_after = (float("inf") if code in MANUAL_RETRY_ERRORS
                                    else time.monotonic() + RETRY_COOLDOWN_SECONDS)
            if code == "UNSUPPORTED":
                self.data["capability"] = "unsupported"
        else:
            self.error = None
            self.retry_after = 0
            self.updated = time.monotonic()
            self.data.update(groups=groups, capability="supported", fetched_at=datetime.now(timezone.utc).isoformat())
        result = self.snapshot()
        if not observable:
            self.invalidate()
        return result, self.generation

    async def close(self):
        self.closed = True
        self.invalidate()
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
