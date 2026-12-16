"""Tests for Eligibility."""

import unittest
from unittest.mock import AsyncMock, MagicMock

from connect.audiences.errors import CannotAddError
from connect.mention_invites.eligibility import Eligibility

ALICE = "@alice:localhost"
BOB = "@bob:localhost"


def make_eligibility(accounts, deactivated=(), pending=()):
    # accounts: {user_id: (locked, suspended)}
    async def select(table, column, iterable, retcols, keyvalues=None, desc=""):
        users = [user for user in iterable if user in accounts]
        if table == "users_pending_deactivation":
            return [(user,) for user in users if user in pending]
        if keyvalues == {"deactivated": 1}:
            return [(user,) for user in users if user in deactivated]
        return [(user, *accounts[user]) for user in users]

    api = MagicMock()
    api.is_mine.side_effect = lambda user_id: user_id.endswith(":localhost")
    db_pool = api._hs.get_datastores.return_value.main.db_pool
    db_pool.simple_select_many_batch = AsyncMock(side_effect=select)
    return Eligibility(api)


class EligibilityTestSuite(unittest.IsolatedAsyncioTestCase):
    async def test_accepts_usable_accounts(self):
        # The columns are nullable on accounts older than them.
        accounts = {ALICE: (False, False), BOB: (None, None)}

        await make_eligibility(accounts).verify([ALICE, BOB])

    async def assert_refuses(self, eligibility, *user_ids):
        with self.assertRaises(CannotAddError):
            await eligibility.verify(list(user_ids))

    async def test_refuses_an_unknown_account(self):
        await self.assert_refuses(make_eligibility({}), ALICE)

    async def test_refuses_a_remote_account(self):
        remote = "@alice:elsewhere"
        accounts = {remote: (False, False)}

        await self.assert_refuses(make_eligibility(accounts), remote)

    async def test_refuses_a_locked_account(self):
        # Losing Connect access locks the account (JEDI-1165).
        await self.assert_refuses(make_eligibility({ALICE: (True, False)}), ALICE)

    async def test_refuses_a_suspended_account(self):
        await self.assert_refuses(make_eligibility({ALICE: (False, True)}), ALICE)

    async def test_refuses_a_deactivated_account(self):
        eligibility = make_eligibility({ALICE: (False, False)}, deactivated={ALICE})

        await self.assert_refuses(eligibility, ALICE)

    async def test_refuses_an_account_pending_deactivation(self):
        eligibility = make_eligibility({ALICE: (False, False)}, pending={ALICE})

        await self.assert_refuses(eligibility, ALICE)

    async def test_one_unusable_account_refuses_them_all(self):
        await self.assert_refuses(make_eligibility({ALICE: (False, False)}), ALICE, BOB)
