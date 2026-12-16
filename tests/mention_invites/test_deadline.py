"""Tests for with_deadline, on Twisted as it runs in Synapse."""

import unittest

from twisted.internet import defer
from twisted.internet.task import Clock

from connect.mention_invites.deadline import with_deadline


class DeadlineTestSuite(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.work = defer.Deferred()
        self.finished = []

    async def _work(self):
        self.finished.append(await self.work)
        return self.finished[-1]

    def start(self):
        return defer.ensureDeferred(with_deadline(self.clock, 6, self._work))

    def test_returns_what_the_work_returns(self):
        waiting = self.start()

        self.work.callback("done")

        self.assertEqual(waiting.result, "done")

    def test_raises_what_the_work_raises(self):
        waiting = self.start()

        self.work.errback(ValueError("no"))

        self.assertIsInstance(waiting.result.value, ValueError)
        waiting.addErrback(lambda _: None)

    def test_gives_up_at_the_deadline(self):
        waiting = self.start()

        self.clock.advance(5.9)
        self.assertFalse(waiting.called)
        self.clock.advance(0.2)

        self.assertIsInstance(waiting.result.value, defer.TimeoutError)
        waiting.addErrback(lambda _: None)

    def test_lets_overrunning_work_finish(self):
        waiting = self.start()
        self.clock.advance(7)
        waiting.addErrback(lambda _: None)

        self.work.callback("late")

        self.assertEqual(self.finished, ["late"])

    def test_leaves_no_timer_behind(self):
        waiting = self.start()

        self.work.callback("done")

        self.assertTrue(waiting.called)
        self.assertEqual(self.clock.getDelayedCalls(), [])
