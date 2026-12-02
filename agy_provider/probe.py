"""No-generation preflight; never sends a model prompt or prints raw RPCs."""

import argparse
import asyncio
import json
import os
import tempfile
from pathlib import Path

from .config import Settings
from .errors import AgyError, PERMISSION_HINTS
from .models import catalog_names, choices, find_option, options, select
from .paths import plugin_data_root, windows_long_path
from .process import (
    _join_owned,
    cli_changed,
    cli_version,
    configured_binary_identity,
    discover,
    launch_args,
    make_home,
)
from .transport import AcpClient


def capability_summary(capabilities: object) -> dict:
    """Allowlist boolean advertisements, never arbitrary upstream metadata."""
    source = capabilities if isinstance(capabilities, dict) else {}
    result = {}
    for group, keys in (
        ("mcpCapabilities", ("http", "sse")),
        ("promptCapabilities", ("image", "audio", "embeddedContext")),
    ):
        values = source.get(group)
        values = values if isinstance(values, dict) else {}
        result[group] = {key: values[key] for key in keys if isinstance(values.get(key), bool)}
    return result


async def probe(
    settings: Settings,
    root: Path | None = None,
    *,
    details: bool = False,
    model: str = "",
    effort: str = "default",
    progress=None,
    on_discovery=None,
) -> dict:
    report = {
        "report_version": 1,
        "status": "blocked",
        "stage": "discovery",
        "proxy_mode": settings.proxy_mode,
        "auth_bridge": settings.auth_bridge,
        "model_catalog": "not_checked",
        "model_prompt_sent": False,
        "mcp_loading": "not_tested",
        "host_tool_loop": "not_tested",
        "cli_update_status": "not_checked",
        "cli_update_policy": "manual_external",
        "tool_bridge_transport": "loopback_hmac" if os.name == "nt" else "unix_socket" if os.name == "posix" else "unsupported",
        "customizations_mode": settings.agy_customizations_mode,
        "verified_checks": {},
    }
    identity = None

    def discovered(info):
        nonlocal identity
        identity = info.identity
        if on_discovery:
            on_discovery(identity)

    try:
        async with asyncio.timeout(settings.startup_timeout):
            await _run_probe(settings, root, report, details, model, effort, progress, discovered)
    except TimeoutError:
        report.setdefault("error_code", "TIMEOUT")
    except AgyError as exc:
        report["error_code"] = exc.code
        detail = exc.permission_detail
        if exc.code == "PERMISSION" and isinstance(detail, str) and detail in PERMISSION_HINTS:
            report["permission_detail"] = detail
        if exc.exit_code is not None:
            report["exit_code"] = exc.exit_code
    except Exception:
        # Even local exceptions may contain paths or an upstream payload.
        report["error_code"] = "LOCAL"
    if report.get("error_code") == "CLI_CHANGED" or (
        identity is not None and configured_binary_identity(settings) != identity
    ):
        for key in (
            "cli_version", "cli_flags", "minimal_tools_status", "process_supervision",
            "protocol_version", "verified_read", "advertised_capabilities", "models",
            "model_count", "selected_model", "efforts", "exit_code", "permission_detail",
        ):
            report.pop(key, None)
        report.update(status="blocked", stage="discovery", error_code="CLI_CHANGED",
                      verified_checks={}, model_catalog="not_checked")
    return report


async def _run_probe(
    settings, root, report, details, model, effort, progress, discovered
):
    info = None

    def stage(value):
        if info and info.identity is not None and configured_binary_identity(settings) != info.identity:
            raise cli_changed()
        report["stage"] = value
        if progress:
            progress({**report, "verified_checks": dict(report["verified_checks"])})

    stage("discovery")
    info = await discover(settings, refresh=True)
    discovered(info)
    # Do not publish the raw version banner; wrappers may print private data.
    report["cli_version"] = cli_version(info.version) or "unrecognized"
    report["cli_flags"] = {
        "disable_telemetry": info.disable_telemetry,
        "include_default_customizations": info.include_default_customizations,
    }
    report["minimal_tools_status"] = (
        "inactive" if settings.agy_customizations_mode == "inherit" else
        "flag_available_unverified" if info.include_default_customizations else "unsupported"
    )
    stage("isolation")
    root = windows_long_path(root if root is not None else plugin_data_root())
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix="preflight-", dir=root) as directory:
        stage("authentication")
        home = await _join_owned(asyncio.create_task(asyncio.to_thread(
            make_home,
            Path(directory),
            "Preflight only; no generation.",
            settings=settings,
        )))
        client = AcpClient(settings)
        try:
            stage("initialize")
            await client.start(
                launch_args(
                    info, home, customizations_mode=settings.agy_customizations_mode
                ),
                home / "workspace",
            )
            report["process_supervision"] = (
                "windows_job" if getattr(client.proc, "_agy_job", None) is not None
                else "windows_taskkill_fallback" if os.name == "nt" else "posix_process_group"
            )
            report["verified_read"] = client.verified_read
            report["protocol_version"] = 1
            report["verified_checks"]["initialize"] = True
            report["advertised_capabilities"] = capability_summary(client.capabilities)
            stage("session/new")
            result = await client.new_session(home / "workspace")
            report["verified_checks"]["session_new"] = True
            stage("model_catalog")
            names = catalog_names(result)
            report["model_count"] = len(names)
            report["model_catalog"] = "available"
            if details:
                report["models"] = [
                    {"id": key, "name": name} for key, name in names.items()
                ]
                config = options(result)
                current = (find_option(config, "model") or {}).get("currentValue") or (
                    result.get("models") or {}
                ).get("currentModelId")
                if model:
                    stage("model_selection")
                    config = await select(client, result, model, effort)
                    if client.confirmed_model == model:
                        report["verified_checks"]["model_selection"] = True
                    current = model
                report["selected_model"] = current if current in names else ""
                report["efforts"] = [
                    value for value in choices(find_option(config, "thought_level"))
                    if value in {"low", "medium", "high"}
                ]
        except asyncio.CancelledError:
            # The total budget cancels a pending RPC before its own timeout
            # handler runs. Keep its allowlisted evidence before closing it;
            # an external cancellation still propagates without a report.
            report["error_code"] = client._diagnose(
                AgyError("TIMEOUT", "无生成自检超时。")
            ).code
            raise
        finally:
            await client.close()
    report["stage"] = "complete"
    report["status"] = "passed"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--command", default="", help="Absolute official AGY path")
    parser.add_argument("--timeout", type=int, default=30, choices=range(5, 301))
    parser.add_argument(
        "--data-root", type=Path, help="Same plugin data root as Runtime"
    )
    args = parser.parse_args()
    try:
        settings = Settings.from_dict(
            {"command": args.command, "startup_timeout": args.timeout}
        )
        report = asyncio.run(probe(settings, root=args.data_root))
    except AgyError:
        report = {"status": "blocked", "stage": "configuration", "error_code": "CONFIG"}
    except KeyboardInterrupt:
        report = {
            "status": "blocked",
            "stage": "interrupted",
            "error_code": "CANCELLED",
        }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["status"] == "passed" else 2


if __name__ == "__main__":
    raise SystemExit(main())
