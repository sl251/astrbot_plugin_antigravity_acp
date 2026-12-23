import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from agy_provider.config import Settings
from agy_provider.errors import AgyError
from agy_provider.login import LoginFlow
from agy_provider.process import LaunchInfo

URL = "https://accounts.google.com/o/oauth2/auth?state=fake-only&code_challenge=test"


class LoginTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.verify = AsyncMock(return_value={"status": "passed"})
        self.flow = LoginFlow(Settings(), Path(self.temp.name), self.verify)
        self.addAsyncCleanup(self.flow.close)

    async def test_fragmented_stdout_and_ansi_delimiter(self):
        for delimiter in (b"\n", b"\x1b[0m", b"", b'"'):
            stream = asyncio.StreamReader()
            ready = asyncio.Event()
            task = asyncio.create_task(self.flow._drain(stream, ready))
            self.flow.url = ""
            for char in URL.encode():
                stream.feed_data(bytes([char]))
                await asyncio.sleep(0)
                self.assertFalse(ready.is_set())
            stream.feed_data(delimiter)
            stream.feed_eof()
            await task
            self.assertTrue(ready.is_set())
            self.assertEqual(self.flow.url, URL)

    async def test_skip_unrelated_links_and_wait_for_complete_v2_url(self):
        url = ("https://accounts.google.com/o/oauth2/v2/auth?response_type=code"
               "&redirect_uri=https%3A%2F%2Fexample.org%2Fcallback&extra=a&extra=b")
        stream = asyncio.StreamReader()
        ready = asyncio.Event()
        task = asyncio.create_task(self.flow._drain(stream, ready))
        stream.feed_data(b"https://accounts.google.com/help " + url[:-4].encode())
        await asyncio.sleep(0)
        self.assertFalse(ready.is_set())
        stream.feed_data((url[-4:] + " " + URL + "\n").encode())
        stream.feed_eof()
        await task
        self.assertEqual((self.flow.url, self.flow.state), (url, "waiting"))

    def test_reject_invalid_authorization_links_and_keep_scanning(self):
        for bad in (
            URL.replace("/auth?", "/auth/next?"), URL.replace("/auth?", "/Auth?"),
            URL.replace(".com/", ".com:443/"), URL.replace(".com/", ".com.evil.test/"),
            URL.replace("https://", "https://user@"), URL.split("?")[0],
            URL + "#", URL + "#part", URL + "&response_type=", URL + "&response_type=token",
            URL + "&response_type=code&response_type=code", URL + "&%73tate=again",
            URL.replace("state=fake-only", "state="),
        ):
            with self.subTest(bad=bad):
                ready = asyncio.Event()
                self.flow.url = ""
                self.flow._find_url(bad + "\n", ready)
                self.assertFalse(ready.is_set())
                self.flow._find_url(bad + " " + URL + "\n", ready)
                self.assertEqual(self.flow.url, URL)

    async def test_long_output_and_untrusted_hosts(self):
        for text in (
            "x" * 100000,
            "https://evil.test/a\n",
            "http://accounts.google.com/a\n",
            "https://accounts.google.com.evil.test/a\n",
            "https://accounts.google.com/" + "a" * 20000 + "\n",
        ):
            ready = asyncio.Event()
            stream = asyncio.StreamReader()
            stream.feed_data(text.encode())
            stream.feed_eof()
            await self.flow._drain(stream, ready)
            self.assertFalse(ready.is_set())

    async def waiting(self):
        self.flow.owner, self.flow.ticket = "admin", "ticket"
        self.flow.state, self.flow.url = "waiting", URL
        self.flow.expires_at = asyncio.get_running_loop().time() + 300
        self.flow.task = asyncio.create_task(asyncio.Event().wait())
        self.flow.proc = SimpleNamespace(
            stdin=SimpleNamespace(write=unittest.mock.Mock(), drain=AsyncMock())
        )

    async def test_snapshot_owner_isolation(self):
        await self.waiting()
        self.assertEqual(self.flow.snapshot("admin")["url"], URL)
        for owner in ("", "another-admin"):
            snapshot = self.flow.snapshot(owner)
            self.assertEqual((snapshot["url"], snapshot["ticket"]), ("", ""))

    async def test_invalid_owner_and_old_tickets(self):
        await self.waiting()
        for owner, ticket in (
            ("other", "ticket"),
            ("admin", "old"),
            ("admin", "中文"),
            ("admin", None),
        ):
            with self.assertRaises(AgyError) as caught:
                await self.flow.cancel(owner, ticket)
            self.assertEqual(caught.exception.code, "LOGIN_EXPIRED")
            self.assertTrue(self.flow.busy)

    async def test_authorization_code_validation(self):
        await self.waiting()
        for code in (None, "", "  ", "a\nb", "a\rb", "a\x00b", "a\x7fb", "\ud800", "a\u2028b", "a" * 4097):
            with self.assertRaises(AgyError) as caught:
                await self.flow.submit("admin", "ticket", code)
            self.assertEqual(caught.exception.code, "CONFIG")
        self.flow.proc.stdin.write.assert_not_called()
        self.assertEqual(self.flow.state, "waiting")
        self.assertFalse(self.flow.submitted)

    async def test_submit_once_and_clear_url(self):
        await self.waiting()
        await self.flow.submit("admin", "ticket", " fake-code ")
        self.flow.proc.stdin.write.assert_called_once_with(b"fake-code\n")
        self.assertEqual((self.flow.state, self.flow.url), ("verifying", ""))
        with self.assertRaises(AgyError):
            await self.flow.submit("admin", "ticket", "again")

    async def run_cli(self, exit_code=0, report=None, support=True, hang=False):
        if report:
            self.verify.return_value = report
        stdout, stderr = asyncio.StreamReader(), asyncio.StreamReader()
        # The URL is deliberately delivered on stderr, not stdout.
        stdout.feed_eof()
        stderr.feed_data((URL + "\n").encode())
        stderr.feed_eof()
        exited = asyncio.Event()
        if not hang:
            exited.set()

        async def wait():
            await exited.wait()
            return exit_code

        proc = SimpleNamespace(stdout=stdout, stderr=stderr, wait=wait)
        stop = AsyncMock()
        with (
            patch(
                "agy_provider.login.discover",
                AsyncMock(return_value=LaunchInfo("fake-agy", "1.5.2", False)),
            ),
            patch(
                "agy_provider.login.capture",
                AsyncMock(return_value="--login" if support else ""),
            ),
            patch("agy_provider.login.spawn", AsyncMock(return_value=proc)) as spawn,
            patch("agy_provider.login.stop_process", stop),
        ):
            self.flow.start("admin")
            if hang:
                for _ in range(50):
                    if self.flow.state == "waiting":
                        break
                    await asyncio.sleep(0)
                self.assertEqual(self.flow.state, "waiting")
                await self.flow.cancel("admin", self.flow.ticket)
            else:
                await self.flow.task
            if support:
                stop.assert_awaited_once_with(proc)
                self.assertEqual(
                    spawn.call_args.args[0], ["fake-agy", "acp", "--login"]
                )
                self.assertFalse(Path(spawn.call_args.args[1]).exists())
            self.assertEqual(list(Path(self.temp.name).iterdir()), [])
            self.assertEqual(
                (self.flow.url, self.flow.ticket, self.flow.proc), ("", "", None)
            )

    async def test_zero_exit_requires_acp_verification(self):
        await self.run_cli(report={"status": "blocked", "error_code": "AUTH"})
        self.assertEqual((self.flow.state, self.flow.error), ("failed", "AUTH"))
        self.assertTrue(self.flow.snapshot("admin")["cli_login_completed"])
        self.verify.assert_awaited_once()

    async def test_network_failure_after_cli_login_is_a_verification_failure(self):
        await self.run_cli(report={"status": "blocked", "error_code": "TLS"})
        status = self.flow.snapshot("admin")
        self.assertEqual((status["state"], status["error_code"]), ("failed", "TLS"))
        self.assertTrue(status["cli_login_completed"])
        self.assertFalse(status["busy"])
        self.assertEqual((status["ticket"], status["url"]), ("", ""))

    async def test_success(self):
        await self.run_cli()
        self.assertEqual(self.flow.state, "complete")

    async def test_nonzero_exit(self):
        await self.run_cli(exit_code=1)
        self.assertEqual((self.flow.state, self.flow.error), ("failed", "AUTH"))
        self.assertFalse(self.flow.snapshot("admin")["cli_login_completed"])
        self.verify.assert_not_awaited()

    async def test_unsupported_login(self):
        await self.run_cli(support=False)
        self.assertEqual((self.flow.state, self.flow.error), ("failed", "UNSUPPORTED"))

    async def test_cancel_reaps_process_and_temporary_directory(self):
        await self.run_cli(hang=True)
        self.assertEqual(self.flow.state, "cancelled")

    async def test_total_timeout(self):
        with patch("agy_provider.login.discover", AsyncMock(side_effect=TimeoutError)):
            self.flow.start("admin")
            await self.flow.task
        self.assertEqual((self.flow.state, self.flow.error), ("failed", "TIMEOUT"))

    async def test_url_wait_timeout_reaps_process(self):
        original_wait = asyncio.wait

        async def no_link(tasks, **kwargs):
            if kwargs.get("timeout") == 45:
                return set(), set(tasks)
            return await original_wait(tasks, **kwargs)

        with patch("agy_provider.login.asyncio.wait", no_link):
            await self.run_cli()
        self.assertEqual((self.flow.state, self.flow.error), ("failed", "LOGIN_URL"))
