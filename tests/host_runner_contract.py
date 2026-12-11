"""Run pinned AstrBot source contracts with no fixture fallback or skipped tests."""

import argparse

import hashlib
import os
from pathlib import Path
import unittest


# Source blob at AstrBot commit 61335414433db721b3f7ecc93f90deafe0a59d78.
RUNNER_SHA256 = "ac20138ada8ce83bc88ffec72e40ef4d5ac174a3695a27ae84ad2d9912537645"
REQUIRED_TESTS = (
    "tests.test_b06_side_effects.B06SideEffectAndFallbackTests.test_b06_cross_task_generator_advance_keeps_scope_isolated",
    "tests.test_b06_side_effects.B06SideEffectAndFallbackTests.test_b06_no_visible_text_allows_fallback_both_streaming_and_nonstream",
    "tests.test_b06_side_effects.B06SideEffectAndFallbackTests.test_b06_visible_prefix_blocks_fallback_and_resets_no_replay",
    "tests.test_b06_side_effects.B06SideEffectAndFallbackTests.test_comment32_paired_non_idempotent_side_effect_pre_vs_post_handoff",
    "tests.test_host_replay.ReplayTests.test_official_4294_fallback_contract",
    "tests.test_host_replay.ReplayTests.test_official_4294_mixed_fallback_preserves_tools_and_session_identity",
    "tests.test_tool_pipeline.ToolPipelineTests.test_late_tool_result_rebuilds_without_tools_once",
    "tests.test_tool_pipeline.ToolPipelineTests.test_official_4294_step_budget_retires_tool_prompt",
)


# AstrBot v4.30.0 at b6dfe22bc16042b224f9ca7ea953f822ac949340.
RELEASE_FILES = {
    "agent/runners/tool_loop_agent_runner.py": "4f87cac469cf467a6cae1c54ea5c5b35c0447c51520263a10d371310ad1cdd1d",
    "provider/manager.py": "2d511516bb5478643d1275a295036f9a7b3740a2473fc0335a9a1a61bc8e275d",
    "astr_agent_runtime/main_agent/computer_use.py": "e6534fc092248739153a7f3eb000fa7bd3c7fd4dc96e8ae07bb3b2ad3f25c55c",
    "astr_agent_runtime/main_agent/persona.py": "f48a7279191ffd5bb01fe633ce697af33fd79ae66c4abe7f04eaa486a2755d5e",
    "astr_agent_runtime/tools/computer_tools/util.py": "758c086a7f4a2493a67867ef87167bfbbebf8da21c33c20da629ce66a4c1117f",
}
RELEASE_TESTS = (
    "tests.test_astrbot_430_contract.AstrBot430ContractTests.test_official_430_source_templates_and_runner_signatures",
    "tests.test_astrbot_430_contract.AstrBot430ContractTests.test_tool_result_index_validation_matches_430_and_4294",
    "tests.test_astrbot_430_contract.AstrBot430ContractTests.test_summary_provider_forces_tool_choice_none_and_reset_wrapper_wraps_compressor",
    "tests.test_host_replay.ReplayTests.test_official_430_fallback_contract",
    "tests.test_routing.RoutingTests.test_official_430_manager_resolves_selects_and_deletes_with_agent_config",
)


def verify(path: Path, expected: str) -> None:
    if not path.is_file() or hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest() != expected:
        raise SystemExit(f"Missing or mismatched pinned AstrBot source: {path.name}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--astrbot-430", type=Path, metavar="CHECKOUT")
    args = parser.parse_args()
    if args.astrbot_430:
        core = args.astrbot_430.resolve() / "astrbot" / "core"
        for relative, expected_hash in RELEASE_FILES.items():
            verify(core / relative, expected_hash)
        runner = str(core / "agent/runners/tool_loop_agent_runner.py")
        os.environ["AGY_HOST_430_RELEASE_RUNNER_SOURCE"] = runner
        os.environ["AGY_HOST_430_RUNNER_SOURCE"] = runner
        os.environ["AGY_HOST_430_MANAGER_SOURCE"] = str(core / "provider/manager.py")
        required = RELEASE_TESTS
    else:
        source = os.environ.get("AGY_HOST_RUNNER_SOURCE")
        if not source:
            raise SystemExit("AGY_HOST_RUNNER_SOURCE must point to the official v4.29.4 runner file")
        verify(Path(source), RUNNER_SHA256)
        required = REQUIRED_TESTS

    tests = unittest.defaultTestLoader.loadTestsFromNames(required)
    expected = tests.countTestCases()
    if expected != len(required):
        raise SystemExit("Required runner contract tests are missing")
    result = unittest.TextTestRunner(verbosity=2).run(tests)
    if result.testsRun != expected or result.skipped or result.expectedFailures:
        raise SystemExit("Every required runner contract test must run and pass")
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
