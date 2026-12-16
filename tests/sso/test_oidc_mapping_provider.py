"""The OIDC callback path never logs a user's phone number (JEDI-805)."""

import logging
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from synapse.handlers.oidc import JinjaOidcMappingProvider

from connect.db import Setup
from connect.db.models import UserProfile
from connect.sso import oidc_mapping_provider
from connect.sso.oidc_mapping_provider import CustomOidcMappingProvider

PHONE = "5559871234"
IDP_USER_ID = "424242"
USERINFO = {"id": IDP_USER_ID, "email": "jdoe@example.com"}


def _provider() -> CustomOidcMappingProvider:
    """Build a provider without touching Jinja config or the database.

    Returns:
        a provider whose engine is a mock
    """
    provider = CustomOidcMappingProvider.__new__(CustomOidcMappingProvider)
    provider.engine = MagicMock()
    return provider


def _log_text(cm) -> str:
    """Join every captured record, tracebacks included.

    Args:
        cm: the context manager returned by assertLogs

    Returns:
        all captured log output as one string
    """
    handler = logging.StreamHandler()
    return "\n".join(handler.format(record) for record in cm.records)


class EngineLoggingTestSuite(unittest.TestCase):
    """SQLAlchemy must not echo statements or their parameters."""

    def test_engine_does_not_echo_or_expose_parameters(self):
        """Engines are built with echo off and parameters hidden."""
        engine = Setup.create_engine(user="u", password="p", db="d")  # noqa: S106

        self.assertFalse(engine.echo)
        self.assertTrue(engine.hide_parameters)


class UserProfileValidationTestSuite(unittest.TestCase):
    """Validation errors must not repeat the number."""

    def test_invalid_number_error_omits_number(self):
        """An invalid number raises without echoing it."""
        with self.assertRaises(Exception) as cm:
            UserProfile(user_id="jdoe", phone_number="+1555")

        self.assertNotIn("555", str(cm.exception))


class GetExtraAttributesTestSuite(unittest.IsolatedAsyncioTestCase):
    """get_extra_attributes logs the IdP user ID instead of the phone."""

    def setUp(self):
        """Stub the Jinja mapping, avatar lookup and database session."""
        self.provider = _provider()
        self.extras = {"phone_numbers": "{'home': [], 'mobile': ['%s']}" % PHONE}
        patches = [
            patch.object(
                JinjaOidcMappingProvider,
                "get_extra_attributes",
                AsyncMock(side_effect=lambda *_: dict(self.extras)),
            ),
            patch.object(
                CustomOidcMappingProvider, "_add_avatar_url", side_effect=lambda x: x
            ),
            patch.object(oidc_mapping_provider, "Session", MagicMock()),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _patch_write(self, **kwargs):
        """Patch the profile write.

        Args:
            kwargs: passed to MagicMock

        Returns:
            the mock standing in for find_or_create_by
        """
        p = patch.object(
            oidc_mapping_provider.helper, "find_or_create_by", MagicMock(**kwargs)
        )
        self.addCleanup(p.stop)
        return p.start()

    async def test_success_logs_idp_user_id_not_phone(self):
        """A stored number is logged by IdP user ID only."""
        write = self._patch_write()

        with self.assertLogs(level="DEBUG") as cm:
            await self.provider.get_extra_attributes(USERINFO, {})

        self.assertEqual(write.call_args.kwargs["phone_number"], PHONE)
        text = _log_text(cm)
        self.assertIn(IDP_USER_ID, text)
        self.assertNotIn(PHONE, text)

    async def test_missing_number_logs_idp_user_id(self):
        """No number found is logged by IdP user ID."""
        self.extras = {"phone_numbers": "{'home': [], 'mobile': []}"}
        write = self._patch_write()

        with self.assertLogs(level="WARNING") as cm:
            await self.provider.get_extra_attributes(USERINFO, {})

        write.assert_not_called()
        self.assertIn(IDP_USER_ID, _log_text(cm))

    async def test_malformed_claim_is_not_logged(self):
        """An unparseable claim is skipped without logging its text."""
        self.extras = {"phone_numbers": "{'mobile': ['%s'" % PHONE}
        write = self._patch_write()

        with self.assertLogs(level="WARNING") as cm:
            await self.provider.get_extra_attributes(USERINFO, {})

        write.assert_not_called()
        text = _log_text(cm)
        self.assertIn(IDP_USER_ID, text)
        self.assertNotIn(PHONE, text)

    async def test_write_failure_hides_number(self):
        """A failed write re-raises with neither message nor logs naming it."""
        self._patch_write(
            side_effect=ValueError(f"Failing row contains (jdoe, {PHONE})")
        )

        with self.assertLogs(level="ERROR") as cm:
            with self.assertRaises(RuntimeError) as raised:
                await self.provider.get_extra_attributes(USERINFO, {})

        self.assertNotIn(PHONE, str(raised.exception))
        self.assertIsNone(raised.exception.__cause__)
        self.assertTrue(raised.exception.__suppress_context__)
        text = _log_text(cm)
        self.assertIn(IDP_USER_ID, text)
        self.assertNotIn(PHONE, text)


if __name__ == "__main__":
    unittest.main()
