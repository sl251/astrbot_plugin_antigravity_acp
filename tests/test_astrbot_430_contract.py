"""AstrBot v4.30.0 正式版真实源码契约测试（含图片归属索引、压缩器无工具边界、身份与模板核对）。"""

import ast
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from tests import astrbot_stub  # noqa: F401
from astrbot.api import logger as stub_logger
from agy_provider.host_compat import _AcpContextCounter, _SummaryProvider, install_host_compat, uninstall_host_compat
from agy_provider.messages import is_tool_image_user_message, tool_continuation_tail
from agy_provider.system_prompt import filter_host_capabilities

OWNER = "sl251/astrbot_plugin_antigravity_acp"
_TINY_PNG_URL = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aU9sAAAAASUVORK5CYII="


class AstrBot430ContractTests(unittest.IsolatedAsyncioTestCase):
    def test_tool_result_index_validation_matches_430_and_4294(self):
        cache_path = "/tmp/tool_images/img0.png"
        tool_msg = {
            "role": "tool",
            "tool_call_id": "call-1",
            "content": (
                f"Image returned and cached at path='{cache_path}'. "
                "Review the image below. "
                f"Use send_message_to_user to send it to the user if satisfied, with type='image' and path='{cache_path}'."
            ),
        }
        assistant_msg = {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "call-1", "type": "function", "function": {"name": "capture", "arguments": "{}"}}],
        }

        def make_user(index_present: bool, index_value=None):
            img_obj = {"url": _TINY_PNG_URL, "id": cache_path}
            if index_present:
                img_obj["tool_result_index"] = index_value
            return {
                "role": "user",
                "content": [
                    {"type": "text", "text": f"[Image from tool 'capture', path='{cache_path}']"},
                    {"type": "image_url", "image_url": img_obj},
                ],
            }

        self.assertEqual(
            is_tool_image_user_message(make_user(False), tool_msg, tool_name="capture", stage="raw"),
            (cache_path,),
        )
        self.assertEqual(
            is_tool_image_user_message(make_user(True, None), tool_msg, tool_name="capture", stage="raw"),
            (cache_path,),
        )
        self.assertEqual(
            is_tool_image_user_message(make_user(True, 0), tool_msg, tool_name="capture", stage="raw"),
            (cache_path,),
        )
        self.assertIsNotNone(tool_continuation_tail([assistant_msg, tool_msg, make_user(True, 0)], stage="raw"))
        for bad_idx in (1, -1, True, False, "0", 0.0, []):
            with self.subTest(bad_idx=bad_idx):
                self.assertIsNone(
                    is_tool_image_user_message(make_user(True, bad_idx), tool_msg, tool_name="capture", stage="raw")
                )
                self.assertIsNone(
                    tool_continuation_tail([assistant_msg, tool_msg, make_user(True, bad_idx)], stage="raw")
                )

    async def test_summary_provider_forces_tool_choice_none_and_reset_wrapper_wraps_compressor(self):
        fake_provider = SimpleNamespace(
            agy_plugin_owner=OWNER,
            provider_config={"id": "acp_main"},
            get_model=lambda: "gemini-test",
            text_chat=AsyncMock(return_value="summary-ok"),
        )
        wrapped = _SummaryProvider(fake_provider)
        self.assertEqual(wrapped.get_model(), "gemini-test")
        res = await wrapped.text_chat(contexts=[{"role": "user", "content": "hi"}], request_max_retries=1)
        self.assertEqual(res, "summary-ok")
        self.assertEqual(fake_provider.text_chat.await_args.kwargs["tool_choice"], "none")

        seen = {}

        class Dummy430Runner:
            async def reset(self, *, provider, request, tool_schema_mode="full",
                            fallback_providers=None, llm_compress_provider=None, custom_token_counter=None):
                seen["compressor"] = llm_compress_provider
                seen["session_id"] = getattr(request, "session_id", None)
                seen["counter"] = custom_token_counter
                self.provider = provider
                self.req = request
                self._abort_signal = object()

            async def step_until_done(self):
                if False:
                    yield None

            async def _iter_llm_responses(self):
                if False:
                    yield None

            async def _iter_llm_responses_with_fallback(self):
                if False:
                    yield None

        install_host_compat(Dummy430Runner, owner=OWNER, logger=stub_logger)
        try:
            runner = Dummy430Runner()
            req = SimpleNamespace(session_id=None, conversation_id="only-attr-not-passed", conversation=None, func_tool=None)
            await runner.reset(
                provider=fake_provider,
                request=req,
                llm_compress_provider=fake_provider,
                custom_token_counter=SimpleNamespace(count_tokens=lambda msgs, t=0: (len(msgs), t)),
            )
            self.assertIsInstance(seen["compressor"], _SummaryProvider)
            self.assertIsInstance(seen["counter"], _AcpContextCounter)
            self.assertTrue(str(seen["session_id"]).startswith("agy-native-run:"))
            self.assertIsNone(req.session_id)

            req_cid = SimpleNamespace(session_id=None, conversation=SimpleNamespace(cid="conv-430-1"), func_tool=None)
            await runner.reset(
                provider=fake_provider,
                request=req_cid,
                custom_token_counter=SimpleNamespace(count_tokens=lambda msgs, t=0: (len(msgs), t)),
            )
            self.assertIsNone(seen["session_id"])
        finally:
            uninstall_host_compat(Dummy430Runner)

    def test_official_430_source_templates_and_runner_signatures(self):
        # 正式版使用独立环境变量，避免与 docs/testing.md 中用于 4.30.0-beta.2 的 AGY_HOST_430_RUNNER_SOURCE 冲突。
        runner_path_str = os.environ.get("AGY_HOST_430_RELEASE_RUNNER_SOURCE", "")
        if not runner_path_str:
            self.skipTest("Optional 4.30.0 release official runner source not supplied")
        runner_path = Path(runner_path_str)
        self.assertTrue(runner_path.is_file(), runner_path)
        repo_root = runner_path.parents[4]

        runner_src = runner_path.read_text(encoding="utf-8")
        self.assertIn("tool_result_index", runner_src)
        self.assertIn("context_token_usage", runner_src)
        self.assertIn("MAX_STEPS_REACHED_PROMPT", runner_src)
        tree = ast.parse(runner_src)
        reset_fn = next(
            node for node in ast.walk(tree)
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "reset"
        )
        arg_names = {a.arg for a in (*reset_fn.args.args, *reset_fn.args.kwonlyargs)}
        self.assertTrue({"provider", "request", "tool_schema_mode", "custom_token_counter"} <= arg_names)

        # 直接从官方 4.30.0 源码提取真实模板文件并显式校验其存在
        cu_path = repo_root / "astrbot" / "core" / "astr_agent_runtime" / "main_agent" / "computer_use.py"
        persona_path = repo_root / "astrbot" / "core" / "astr_agent_runtime" / "main_agent" / "persona.py"
        util_path = repo_root / "astrbot" / "core" / "astr_agent_runtime" / "tools" / "computer_tools" / "util.py"
        self.assertTrue(cu_path.is_file(), cu_path)
        self.assertTrue(persona_path.is_file(), persona_path)
        self.assertTrue(util_path.is_file(), util_path)

        persona_tree = ast.parse(persona_path.read_text(encoding="utf-8"))
        safety_prompt = next(
            node.value.value
            for node in persona_tree.body
            if isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "LLM_SAFETY_MODE_SYSTEM_PROMPT" for t in node.targets)
            and isinstance(node.value, ast.Constant)
        )
        util_tree = ast.parse(util_path.read_text(encoding="utf-8"))
        net_policy = next(
            node.value.value
            for node in util_tree.body
            if isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "LOCAL_NETWORK_POLICY_NOTICE" for t in node.targets)
            and isinstance(node.value, ast.Constant)
        )
        cu_tree = ast.parse(cu_path.read_text(encoding="utf-8"))
        build_fn_node = next(
            node for node in cu_tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "_build_local_mode_prompt"
        )
        workspace_line = (
            "Current workspace: `/tmp/ws-demo`. "
            "`astrbot_execute_shell` and `astrbot_execute_python` use it as their working directory. "
            "`astrbot_file_read_tool`, `astrbot_file_write_tool`, `astrbot_file_edit_tool`, "
            "and `astrbot_grep_tool` resolve relative paths from it. "
            "Prefer relative paths within the workspace; do not assume this behavior for other tools."
        )
        for plat_name, win_shell in (
            ("Linux", "powershell.exe"),
            ("Darwin", "powershell.exe"),
            ("Windows", "pwsh.exe"),
            ("Windows", "powershell.exe"),
        ):
            with self.subTest(platform=plat_name, shell=win_shell):
                ns = {
                    "platform": SimpleNamespace(system=lambda p=plat_name: p),
                    "resolve_windows_shell": lambda s=win_shell: s,
                }
                exec(compile(ast.Module(body=[build_fn_node], type_ignores=[]), str(cu_path), "exec"), ns)
                local_block = (
                    '<execution_environment runtime="local">\n'
                    f"## Shell and sessions\n{ns['_build_local_mode_prompt']()}\n\n"
                    f"## Execution policy\n{net_policy}\n\n"
                    f"## Workspace\n{workspace_line}\n"
                    "</execution_environment>"
                )
                sample_430 = f"{safety_prompt}\n\n{local_block}\n\n保留人格正文。"
                filtered = filter_host_capabilities(sample_430)
                self.assertIn("Follow style and role-play instructions", filtered)
                self.assertNotIn('<execution_environment runtime="local">', filtered)
                self.assertNotIn("astrbot_shell_session", filtered)
                self.assertIn("保留人格正文。", filtered)


if __name__ == "__main__":
    unittest.main()
