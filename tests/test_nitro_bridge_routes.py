"""Tests for the Synapse routes that read Nitro data through the Connect v2 bridge."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from synapse.api.errors import Codes, HttpResponseException, SynapseError
from synapse.http.client import RequestTimedOutError
from synapse.types import UserID
from twisted.internet.error import ConnectionRefusedError

from connect.appointment_block.api import AppointmentBlockServlet
from connect.corporate_events.api import CorporateEventServlet
from connect.profiles.bridge_handler import BridgeHandler

ALICE = UserID.from_string("@alice:server")
BOB = "@bob:server"
CONFIG = {"hs_token": "hs-token", "bridge_base_url": "http://connect-v2:29328"}


def bridge_failing_with(code: int, body: bytes = b"") -> HttpResponseException:
    return HttpResponseException(code, "bridge said no", body)


def bridge_needing_a_nitro_login() -> HttpResponseException:
    return bridge_failing_with(
        403, b'{"errcode": "M_FORBIDDEN", "error": "Nitro login needed"}'
    )


def homeserver_whose_bridge(**get_json_behavior):
    hs = MagicMock()
    hs.get_auth.return_value.get_user_by_req = AsyncMock(
        return_value=SimpleNamespace(user=ALICE)
    )
    hs.get_simple_http_client.return_value.get_json = AsyncMock(**get_json_behavior)
    return hs


class CorporateEventServletTestSuite(unittest.IsolatedAsyncioTestCase):
    async def test_an_expired_nitro_login_is_passed_on_as_a_403(self):
        hs = homeserver_whose_bridge(side_effect=bridge_needing_a_nitro_login())
        servlet = CorporateEventServlet(hs, CONFIG)

        with self.assertRaises(SynapseError) as ctx:
            await servlet.on_GET(MagicMock())

        self.assertEqual(ctx.exception.code, 403)
        self.assertEqual(ctx.exception.errcode, Codes.FORBIDDEN)

    async def test_a_user_without_a_bridge_account_is_passed_on_as_a_401(self):
        hs = homeserver_whose_bridge(side_effect=bridge_failing_with(401))
        servlet = CorporateEventServlet(hs, CONFIG)

        with self.assertRaises(SynapseError) as ctx:
            await servlet.on_GET(MagicMock())

        self.assertEqual(ctx.exception.code, 401)

    async def test_a_bridge_server_error_is_passed_on(self):
        hs = homeserver_whose_bridge(side_effect=bridge_failing_with(503))
        servlet = CorporateEventServlet(hs, CONFIG)

        with self.assertRaises(SynapseError) as ctx:
            await servlet.on_GET(MagicMock())

        self.assertEqual(ctx.exception.code, 503)


class AppointmentBlockServletTestSuite(unittest.IsolatedAsyncioTestCase):
    async def test_an_expired_nitro_login_is_passed_on_as_a_403(self):
        hs = homeserver_whose_bridge(side_effect=bridge_needing_a_nitro_login())
        servlet = AppointmentBlockServlet(hs, CONFIG)

        with self.assertRaises(SynapseError) as ctx:
            await servlet.on_GET(MagicMock(), "42")

        self.assertEqual(ctx.exception.code, 403)
        self.assertEqual(ctx.exception.errcode, Codes.FORBIDDEN)

    async def test_a_user_without_a_bridge_account_is_passed_on_as_a_401(self):
        hs = homeserver_whose_bridge(side_effect=bridge_failing_with(401))
        servlet = AppointmentBlockServlet(hs, CONFIG)

        with self.assertRaises(SynapseError) as ctx:
            await servlet.on_GET(MagicMock(), "42")

        self.assertEqual(ctx.exception.code, 401)

    async def test_a_bridge_server_error_is_passed_on(self):
        hs = homeserver_whose_bridge(side_effect=bridge_failing_with(500))
        servlet = AppointmentBlockServlet(hs, CONFIG)

        with self.assertRaises(SynapseError) as ctx:
            await servlet.on_GET(MagicMock(), "42")

        self.assertEqual(ctx.exception.code, 500)


class BridgeProfileHandlerTestSuite(unittest.IsolatedAsyncioTestCase):
    def handler_for(self, hs) -> BridgeHandler:
        store = MagicMock()
        store.get_profile = AsyncMock(
            return_value={"displayname": "Bob", "avatar_url": "mxc://server/bob"}
        )
        return BridgeHandler(store, hs, b"hs-token", CONFIG["bridge_base_url"])

    async def test_adds_the_nitro_details_to_the_connect_profile(self):
        hs = homeserver_whose_bridge(return_value={"title": "Foreman"})
        handler = self.handler_for(hs)

        status, profile = await handler.handle_get(SimpleNamespace(user=ALICE), BOB)

        self.assertEqual(status, 200)
        self.assertEqual(
            profile,
            {
                "displayname": "Bob",
                "avatar_url": "mxc://server/bob",
                "title": "Foreman",
            },
        )

    async def test_a_missing_nitro_login_returns_the_connect_profile_with_a_warning(
        self,
    ):
        failures = (bridge_needing_a_nitro_login(), bridge_failing_with(401))
        for failure in failures:
            with self.subTest(code=failure.code):
                hs = homeserver_whose_bridge(side_effect=failure)
                handler = self.handler_for(hs)

                with self.assertLogs(
                    "connect.profiles.bridge_handler", "WARNING"
                ) as logs:
                    status, profile = await handler.handle_get(
                        SimpleNamespace(user=ALICE), BOB
                    )

                self.assertEqual(status, 200)
                self.assertEqual(
                    profile, {"displayname": "Bob", "avatar_url": "mxc://server/bob"}
                )
                self.assertEqual([r.levelname for r in logs.records], ["WARNING"])

    async def test_a_bridge_failure_returns_the_connect_profile_with_an_error(self):
        failures = (
            bridge_failing_with(500),
            ConnectionRefusedError(),
            RequestTimedOutError("timed out"),
        )
        for failure in failures:
            with self.subTest(failure=type(failure).__name__):
                hs = homeserver_whose_bridge(side_effect=failure)
                handler = self.handler_for(hs)

                with self.assertLogs("connect.profiles.bridge_handler", "ERROR"):
                    status, profile = await handler.handle_get(
                        SimpleNamespace(user=ALICE), BOB
                    )

                self.assertEqual(status, 200)
                self.assertEqual(
                    profile, {"displayname": "Bob", "avatar_url": "mxc://server/bob"}
                )

    async def test_failures_for_different_users_share_one_log_message(self):
        hs = homeserver_whose_bridge(side_effect=bridge_failing_with(500))
        handler = self.handler_for(hs)

        with self.assertLogs("connect.profiles.bridge_handler", "ERROR") as logs:
            await handler.handle_get(SimpleNamespace(user=ALICE), BOB)
            await handler.handle_get(SimpleNamespace(user=ALICE), "@carol:server")

        [first, second] = logs.records
        self.assertEqual(first.msg, second.msg)
        self.assertNotIn(BOB, first.msg)
