"""Process ownership, cancellation and actual Windows job cleanup."""

import asyncio
import ctypes
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from agy_provider.errors import AgyError
from agy_provider.process import capture, spawn, stop_process
from agy_provider.windows_job import WindowsJob
from tests import astrbot_stub  # noqa: F401


class ProcessTests(unittest.IsolatedAsyncioTestCase):
    def test_job_attach_failure_reports_stage_and_closes_handles(self):
        for stage, closes in (("CreateJobObjectW", 0), ("SetInformationJobObject", 1),
                              ("OpenProcess", 1), ("AssignProcessToJobObject", 2)):
            api = Mock()
            getattr(api, stage).return_value = 0
            with (
                self.subTest(stage=stage),
                patch("agy_provider.windows_job.os", SimpleNamespace(name="nt")),
                patch.object(ctypes, "WinDLL", return_value=api, create=True),
                patch.object(ctypes, "get_last_error", return_value=5, create=True),
                patch("astrbot.api.logger.warning") as warning,
            ):
                self.assertIsNone(WindowsJob.attach(123))
                warning.assert_called_once_with(f"AGY Windows stage={stage} winerror=5")
                self.assertEqual(api.CloseHandle.call_count, closes)

    async def test_job_stop_timeout_reports_last_active_count_and_closes(self):
        def query(handle, kind, info, size, unused):
            info._obj.ActiveProcesses = 2
            return True

        api = Mock()
        api.QueryInformationJobObject.side_effect = query
        with (
            patch("agy_provider.windows_job.asyncio") as clock,
            patch("astrbot.api.logger.warning") as warning,
        ):
            clock.get_running_loop.return_value.time.side_effect = [10, 13]
            await WindowsJob(api, 7).stop()
            warning.assert_called_once_with("AGY Windows stage=job_stop_timeout active_processes=2")
            api.CloseHandle.assert_called_once_with(7)

    async def test_taskkill_outcomes(self):
        for status, code, fails in ((0, None, False), (128, 0, False), (128, None, True),
                                    (1, 0, True), (5, None, True)):
            proc = SimpleNamespace(pid=123, returncode=code, wait=AsyncMock())
            killer = SimpleNamespace(wait=AsyncMock(return_value=status))
            with (
                self.subTest(status=status, code=code),
                patch("agy_provider.process.os", SimpleNamespace(name="nt", environ={})),
                patch("agy_provider.process.asyncio.create_subprocess_exec", return_value=killer) as create,
                patch("astrbot.api.logger.warning") as warning,
            ):
                if fails:
                    with self.assertRaises(AgyError) as caught:
                        await stop_process(proc)
                    self.assertEqual(caught.exception.code, "TRANSPORT")
                    warning.assert_called_once_with(
                        f"AGY Windows stage=taskkill returncode={status} process_returncode={code}"
                    )
                else:
                    await stop_process(proc)
                    warning.assert_not_called()
                    proc.wait.assert_awaited_once()
                self.assertEqual(create.await_args.args, ("taskkill", "/PID", "123", "/T", "/F"))

    async def test_taskkill_timeout_and_unavailable_are_diagnosed(self):
        for unavailable in (False, True):
            proc = SimpleNamespace(pid=123, returncode=None, kill=Mock(), wait=AsyncMock())
            killer = SimpleNamespace(wait=AsyncMock(side_effect=[TimeoutError(), 9]), kill=Mock())
            create = AsyncMock(side_effect=OSError(5, "synthetic") if unavailable else None,
                               return_value=killer)
            with (
                self.subTest(unavailable=unavailable),
                patch("agy_provider.process.os", SimpleNamespace(name="nt", environ={})),
                patch("agy_provider.process.asyncio.create_subprocess_exec", create),
                patch("astrbot.api.logger.warning") as warning,
            ):
                with self.assertRaises(AgyError) as caught:
                    await stop_process(proc)
                self.assertEqual(caught.exception.code, "TRANSPORT")
                if unavailable:
                    warning.assert_called_once_with(
                        "AGY Windows stage=taskkill_unavailable winerror=None errno=5 process_returncode=None"
                    )
                    proc.kill.assert_called_once_with()
                else:
                    warning.assert_called_once_with(
                        "AGY Windows stage=taskkill_timeout returncode=9 process_returncode=None"
                    )
                    killer.kill.assert_called_once_with()
                    self.assertEqual(killer.wait.await_count, 2)
                proc.wait.assert_not_awaited()

    @unittest.skipUnless(os.name == "nt", "Windows host crash")
    async def test_host_abrupt_exit_closes_job_and_kills_owned_child(self):
        script = """
import asyncio, os, sys
from agy_provider.process import spawn
async def main():
    proc = await spawn([sys.executable, '-c', 'import time; time.sleep(60)'])
    print(proc.pid if proc._agy_job is not None else 0, flush=True)
    sys.stdin.buffer.read(1)
    os._exit(0)
asyncio.run(main())
"""
        helper = await asyncio.create_subprocess_exec(
            sys.executable, "-c", script, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            creationflags=0x08000000,
        )
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.OpenProcess.argtypes, api.OpenProcess.restype = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong], ctypes.c_void_p
        api.WaitForSingleObject.argtypes, api.WaitForSingleObject.restype = [ctypes.c_void_p, ctypes.c_ulong], ctypes.c_ulong
        api.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = None
        try:
            pid = int(await asyncio.wait_for(helper.stdout.readline(), 3))
            self.assertGreater(pid, 0)
            handle = api.OpenProcess(0x100000, False, pid)
            self.assertTrue(handle)
            helper.stdin.write(b"x")
            await helper.stdin.drain()
            await asyncio.wait_for(helper.wait(), 3)
            self.assertEqual(helper.returncode, 0)
            self.assertEqual(api.WaitForSingleObject(handle, 2000), 0)
        finally:
            if helper.returncode is None:
                helper.kill()
                await helper.wait()
            helper.stdin.close()
            if handle:
                api.CloseHandle(handle)

    async def test_capture_limit_and_timeout_reap_children(self):
        for script, expected in (("print('x'*70000)", "OUTPUT_LIMIT"),
                                 ("import time; time.sleep(30)", "TIMEOUT")):
            with self.assertRaises(AgyError) as caught:
                await capture([sys.executable, "-c", script], 0.2 if expected == "TIMEOUT" else 3)
            self.assertEqual(caught.exception.code, expected)

    async def test_repeated_close_shares_one_cleanup(self):
        proc = SimpleNamespace()
        with patch("agy_provider.process._stop_process", AsyncMock()) as cleanup:
            await asyncio.gather(stop_process(proc), stop_process(proc), stop_process(proc))
        cleanup.assert_awaited_once_with(proc)

    async def test_failed_or_cancelled_cleanup_can_be_retried(self):
        for failure in (OSError("transient cleanup failure"), asyncio.CancelledError()):
            with self.subTest(failure=type(failure).__name__):
                proc = SimpleNamespace(returncode=None)

                async def fail_then_stop(child):
                    if cleanup.await_count == 1:
                        raise failure
                    child.returncode = -9

                with patch("agy_provider.process._stop_process", side_effect=fail_then_stop) as cleanup:
                    with self.assertRaises(type(failure)):
                        await stop_process(proc)
                    self.assertIsNone(proc.returncode)
                    await asyncio.gather(stop_process(proc), stop_process(proc))
                    await stop_process(proc)
                self.assertEqual(cleanup.await_count, 2)
                self.assertEqual(proc.returncode, -9)

    async def test_repeated_stop_cancellation_does_not_interrupt_shared_cleanup(self):
        proc = SimpleNamespace()
        started, finish = asyncio.Event(), asyncio.Event()

        async def stop(child):
            started.set()
            await finish.wait()

        with patch("agy_provider.process._stop_process", side_effect=stop) as cleanup:
            first = asyncio.create_task(stop_process(proc))
            await started.wait()
            second = asyncio.create_task(stop_process(proc))
            try:
                first.cancel()
                await asyncio.sleep(0)
                first.cancel()
                await asyncio.sleep(0)
                self.assertFalse(first.done())
                self.assertFalse(second.done())
            finally:
                finish.set()
                results = await asyncio.gather(first, second, return_exceptions=True)
            self.assertIsInstance(results[0], asyncio.CancelledError)
            self.assertIsNone(results[1])
        cleanup.assert_awaited_once_with(proc)

    async def test_repeated_spawn_cancel_does_not_abandon_child(self):
        started, finish = asyncio.Event(), asyncio.Event()
        child = SimpleNamespace(pid=999999)
        async def create(*args, **kwargs):
            started.set()
            await finish.wait()
            return child
        with patch("agy_provider.process.asyncio.create_subprocess_exec", create), \
             patch("agy_provider.process.WindowsJob.attach", return_value=None), \
             patch("agy_provider.process.stop_process", AsyncMock()) as stop:
            task = asyncio.create_task(spawn(["fake"]))
            await started.wait()
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            finish.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
            stop.assert_awaited_once_with(child)

    @unittest.skipUnless(os.name == "nt", "Windows Job Object")
    async def test_job_binding_failure_falls_back_without_breaking_stdio(self):
        with patch("agy_provider.process.WindowsJob.attach", return_value=None):
            proc = await spawn([sys.executable, "-c", "print('hello')"])
        try:
            self.assertIsNone(proc._agy_job)
            self.assertEqual((await proc.communicate())[0].strip(), b"hello")
        finally:
            await stop_process(proc)

    @unittest.skipUnless(os.name == "nt", "Windows Job Object")
    async def test_job_kills_descendant_after_front_process_exits(self):
        script = (
            "import subprocess,sys,time; "
            "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'], "
            "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); "
            "print(p.pid,flush=True); time.sleep(0.5)"
        )
        proc = await spawn([sys.executable, "-c", script])
        self.addAsyncCleanup(stop_process, proc)
        self.assertIsNotNone(proc._agy_job, "Job binding failed on this environment")
        pid = int(await asyncio.wait_for(proc.stdout.readline(), 3))
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.OpenProcess.argtypes, api.OpenProcess.restype = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong], ctypes.c_void_p
        api.WaitForSingleObject.argtypes, api.WaitForSingleObject.restype = [ctypes.c_void_p, ctypes.c_ulong], ctypes.c_ulong
        api.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = api.OpenProcess(0x100000, False, pid)
        self.assertTrue(handle)
        try:
            await asyncio.wait_for(proc.wait(), 3)
            self.assertEqual(api.WaitForSingleObject(handle, 0), 258)  # STILL RUNNING
            await stop_process(proc)
            self.assertEqual(api.WaitForSingleObject(handle, 2000), 0)
        finally:
            api.CloseHandle(handle)
