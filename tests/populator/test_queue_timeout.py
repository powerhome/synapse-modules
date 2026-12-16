"""Tests for the worker's apply timeout, on a real Twisted clock."""

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from twisted.internet import defer
from twisted.internet.task import Clock

from connect.bridge_puppeteer import Puppeteer
from connect.populator.provisioning_store import Applied
from connect.populator.queue import ProvisioningQueue

TIMEOUT_S = 120


class ReactorClock:
    """Synapse's clock interface over a Twisted test clock."""

    def __init__(self, reactor: Clock):
        self.reactor = reactor

    def time_msec(self) -> int:
        return int(self.reactor.seconds() * 1000)


class ApplyTimeoutTestSuite(unittest.TestCase):
    def setUp(self):
        self.reactor = Clock()
        self.reactor.advance(1000)
        self.store = MagicMock()
        self.store.load_all = AsyncMock(return_value={})
        self.store.save = AsyncMock()
        self.populator = MagicMock()
        self.populator.request_room_recheck = AsyncMock()

        hs = MagicMock()
        hs.get_clock.return_value = ReactorClock(self.reactor)
        hs.get_reactor.return_value = self.reactor
        self.queue = ProvisioningQueue(
            {"apply_timeout_seconds": TIMEOUT_S}, hs, self.populator, self.store
        )

        for target in ("alert", "log_event"):
            patcher = patch(f"connect.populator.queue.{target}")
            patcher.start()
            self.addCleanup(patcher.stop)

    def user(self, scim_id: str) -> dict:
        return {"id": scim_id, "active": True, "connect_access": True}

    def run_now(self, coroutine) -> defer.Deferred:
        return defer.ensureDeferred(coroutine)

    def test_a_stuck_user_is_given_up_on_and_the_next_one_is_applied(self):
        stuck = defer.Deferred()
        applied = []

        async def apply_user(user):
            if user["id"] == "stuck":
                await stuck
            applied.append(user["id"])
            return False

        self.populator.apply_user = apply_user
        self.run_now(self.queue.enqueue_single_user(self.user("stuck"), 10))
        self.reactor.advance(0.001)
        self.run_now(self.queue.enqueue_single_user(self.user("next"), 20))

        draining = self.run_now(self.queue.drain())
        self.assertFalse(draining.called)
        self.assertEqual(applied, [])

        self.reactor.advance(TIMEOUT_S)

        self.assertTrue(draining.called)
        self.assertEqual(self.successResultOf(draining), 2)
        self.assertEqual(applied, ["next"])
        self.assertEqual(self.queue.pending["stuck"].attempts, 1)
        self.assertNotIn("next", self.queue.pending)
        self.assertEqual(
            self.queue.applied["next"],
            Applied(
                version=20,
                payload_hash=self.queue.applied["next"].payload_hash,
                active=True,
                connect_access=True,
            ),
        )

    def test_the_stuck_apply_is_cancelled(self):
        cancelled = []
        stuck = defer.Deferred(canceller=lambda _d: cancelled.append(True))

        async def apply_user(user):
            await stuck
            return False

        self.populator.apply_user = apply_user
        self.run_now(self.queue.enqueue_single_user(self.user("stuck"), 10))
        self.run_now(self.queue.drain())

        self.reactor.advance(TIMEOUT_S)

        self.assertEqual(cancelled, [True])

    def test_an_apply_that_swallows_the_cancel_still_frees_the_worker(self):
        # The bridge puppeteer's registration callback catches every exception
        # and retries, so cancelling it does not stop it.
        async def apply_user(user):
            while True:
                try:
                    await defer.Deferred()
                except Exception:  # noqa: S112
                    continue

        self.populator.apply_user = apply_user
        self.run_now(self.queue.enqueue_single_user(self.user("stuck"), 10))
        draining = self.run_now(self.queue.drain())

        self.reactor.advance(TIMEOUT_S)

        self.assertTrue(draining.called)
        self.assertEqual(self.queue.pending["stuck"].attempts, 1)

    def test_a_registration_waiting_on_the_bridge_is_really_stopped(self):
        # The real registration callback: cancelled while the bridge is not
        # answering, it must not let the rest of the apply run on.
        api = MagicMock()
        api._hs.get_module_api.return_value = api
        api._hs.get_simple_http_client.return_value.post_json_get_json = (
            lambda *args, **kwargs: defer.Deferred()
        )
        puppeteer = Puppeteer(
            {"hs_token": "token", "bridge_base_url": "http://connect-v2:29328"}, api
        )
        puppeteer.db_pool = MagicMock()
        puppeteer.db_pool.simple_select_one_onecol = AsyncMock(
            return_value={"externalId": "123"}
        )
        steps = []

        async def apply_user(user):
            steps.append("registering")
            await puppeteer.on_user_registration("@u123:localhost")
            steps.append("carried on")
            return False

        self.populator.apply_user = apply_user
        self.run_now(self.queue.enqueue_single_user(self.user("123"), 10))
        draining = self.run_now(self.queue.drain())

        self.reactor.advance(TIMEOUT_S)

        self.assertTrue(draining.called)
        self.assertEqual(steps, ["registering"])
        self.assertEqual(self.queue.pending["123"].attempts, 1)
        self.store.save.assert_not_awaited()
        # The puppet is still wanted: the retried apply finds the account
        # registered and never runs the callback again.
        api.run_as_background_process.assert_called_once()

    def test_an_apply_within_the_timeout_is_not_interrupted(self):
        slow = defer.Deferred()

        async def apply_user(user):
            await slow
            return True

        self.populator.apply_user = apply_user
        self.run_now(self.queue.enqueue_single_user(self.user("slow"), 10))
        draining = self.run_now(self.queue.drain())

        self.reactor.advance(TIMEOUT_S - 1)
        slow.callback(None)

        self.assertEqual(self.successResultOf(draining), 1)
        self.assertNotIn("slow", self.queue.pending)
        self.populator.request_room_recheck.assert_awaited_once()

    def successResultOf(self, deferred: defer.Deferred):
        results = []
        deferred.addBoth(results.append)
        self.assertEqual(len(results), 1, "deferred has not fired")
        return results[0]
