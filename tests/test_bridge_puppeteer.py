"""Tests for creating bridge puppets when a user is registered."""

import unittest
from unittest.mock import AsyncMock, MagicMock

from twisted.internet.defer import CancelledError

from connect.bridge_puppeteer import (
    RETRY_CAP_SECONDS,
    RETRY_FOR_SECONDS,
    RETRY_SECONDS,
    Puppeteer,
)

USER = "@u123:localhost"


class PuppeteerTestSuite(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.api = MagicMock()
        self.hs = self.api._hs
        self.api.sleep = AsyncMock()
        self.hs.get_module_api.return_value = self.api
        self.post = AsyncMock(return_value={})
        self.hs.get_simple_http_client.return_value.post_json_get_json = self.post

        self.puppeteer = Puppeteer(
            {"hs_token": "token", "bridge_base_url": "http://connect-v2:29328"},
            self.api,
        )
        self.puppeteer.db_pool = MagicMock()
        self.puppeteer.db_pool.simple_select_one_onecol = AsyncMock(
            return_value={"externalId": "123"}
        )

    async def run_background_retry(self):
        """Runs the retry the module handed to a background process."""
        _desc, func, *args = self.api.run_as_background_process.call_args.args
        await func(*args)

    async def test_asks_the_bridge_for_the_puppet(self):
        await self.puppeteer.on_user_registration(USER)

        self.post.assert_awaited_once()
        self.assertEqual(
            self.post.await_args.args[:2],
            (
                "http://connect-v2:29328/_connect/v2/puppets",
                {"remote_user_id": 123, "user_mxid": USER},
            ),
        )
        self.api.run_as_background_process.assert_not_called()

    async def test_does_nothing_for_a_user_without_a_profile(self):
        self.puppeteer.db_pool.simple_select_one_onecol.return_value = None

        await self.puppeteer.on_user_registration(USER)

        self.post.assert_not_awaited()

    async def test_registration_does_not_wait_when_the_bridge_is_down(self):
        self.post.side_effect = RuntimeError("down")

        await self.puppeteer.on_user_registration(USER)

        self.post.assert_awaited_once()
        self.api.sleep.assert_not_awaited()
        self.api.run_as_background_process.assert_called_once()

    async def test_the_background_retry_keeps_trying_until_the_bridge_answers(self):
        self.post.side_effect = [RuntimeError("down")] * 3 + [{}]
        await self.puppeteer.on_user_registration(USER)

        await self.run_background_retry()

        self.assertEqual(self.post.await_count, 4)
        self.assertEqual(
            [call.args[0] for call in self.api.sleep.await_args_list],
            [RETRY_SECONDS, RETRY_SECONDS * 2, RETRY_SECONDS * 4],
        )
        self.assertEqual(
            self.post.await_args.args[1], {"remote_user_id": 123, "user_mxid": USER}
        )

    async def test_a_cancelled_registration_stays_cancelled(self):
        self.post.side_effect = CancelledError()

        with self.assertRaises(CancelledError):
            await self.puppeteer.on_user_registration(USER)

    async def test_a_cancelled_registration_still_gets_its_puppet(self):
        self.post.side_effect = [CancelledError(), {}]
        with self.assertRaises(CancelledError):
            await self.puppeteer.on_user_registration(USER)

        await self.run_background_retry()

        self.assertEqual(self.post.await_count, 2)
        self.assertEqual(
            self.post.await_args.args[1], {"remote_user_id": 123, "user_mxid": USER}
        )

    async def test_the_wait_between_retries_is_capped(self):
        self.post.side_effect = [RuntimeError("down")] * 10 + [{}]
        await self.puppeteer.on_user_registration(USER)

        await self.run_background_retry()

        waits = [call.args[0] for call in self.api.sleep.await_args_list]
        self.assertEqual(max(waits), RETRY_CAP_SECONDS)
        self.assertEqual(waits[-1], RETRY_CAP_SECONDS)

    async def test_the_background_retry_gives_up_after_a_day(self):
        self.post.side_effect = RuntimeError("down")
        await self.puppeteer.on_user_registration(USER)

        with self.assertLogs("connect.bridge_puppeteer", level="ERROR") as logs:
            await self.run_background_retry()

        waited = sum(call.args[0] for call in self.api.sleep.await_args_list)
        self.assertGreaterEqual(waited, RETRY_FOR_SECONDS)
        self.assertLess(waited, RETRY_FOR_SECONDS + RETRY_CAP_SECONDS)
        self.assertIn(USER, logs.output[0])
