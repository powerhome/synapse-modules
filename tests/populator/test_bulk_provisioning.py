"""Tests for the full sync endpoint."""

import unittest
from http import HTTPStatus
from unittest.mock import AsyncMock, MagicMock, patch

from synapse.api.errors import SynapseError
from synapse.http.site import SynapseRequest

from connect.populator.bulk_provisioning import BulkUserProvisioningServlet


class BulkProvisioningTestSuite(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.hs = MagicMock()
        self.queue = MagicMock()
        self.queue.enqueue_full_sync = AsyncMock()
        self.servlet = BulkUserProvisioningServlet(self.hs, self.queue)

    async def _post(self, body: dict, localpart: str = "audiences_bot") -> tuple:
        requester = MagicMock()
        requester.user.localpart = localpart
        self.hs.get_auth().get_user_by_req = AsyncMock(return_value=requester)

        with patch(
            "connect.populator.bulk_provisioning.parse_json_object_from_request",
            return_value=body,
        ), patch("connect.populator.bulk_provisioning.init_request_context"), patch(
            "connect.populator.bulk_provisioning.log_event"
        ):
            return await self.servlet.on_POST(MagicMock(spec=SynapseRequest))

    async def test_queues_every_user_with_the_version(self):
        users = [
            {"id": "a", "active": True, "connect_access": True},
            {"id": "b", "active": False, "connect_access": False},
        ]

        status, _ = await self._post({"users": users, "version": 42})

        self.assertEqual(status, HTTPStatus.NO_CONTENT)
        self.queue.enqueue_full_sync.assert_awaited_once_with(users, 42)

    async def test_inactive_users_are_passed_on_not_dropped(self):
        users = [{"id": "b", "active": False}]

        await self._post({"users": users, "version": 42})

        self.assertEqual(self.queue.enqueue_full_sync.await_args.args[0], users)

    async def test_a_sync_without_a_version_is_still_queued(self):
        await self._post({"users": [{"id": "a", "active": True}]})

        self.queue.enqueue_full_sync.assert_awaited_once_with(
            [{"id": "a", "active": True}], None
        )

    async def test_rejects_anyone_but_the_audiences_bot(self):
        with self.assertRaises(SynapseError) as raised:
            await self._post({"users": []}, localpart="someone")

        self.assertEqual(raised.exception.code, HTTPStatus.FORBIDDEN)
        self.queue.enqueue_full_sync.assert_not_awaited()
