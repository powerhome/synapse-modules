"""Populator module."""

import json
import logging
import time
from typing import TYPE_CHECKING, Any

from synapse.logging.context import make_deferred_yieldable
from synapse.types import JsonDict, UserID, create_requester
from twisted.internet import defer
from twisted.web.client import readBody
from twisted.web.http_headers import Headers

from ..audiences.audiences_bot import AudiencesBot
from ..helpers.request_context import cpg_headers, init_request_context, log_event
from ..helpers.user import UserHelpers

if TYPE_CHECKING:
    from synapse.server import HomeServer


logger = logging.getLogger(__name__)

# Users whose Connect access the populator revoked, and so locked. The populator
# only ever unlocks accounts listed here.
ACCESS_REVOCATIONS_TABLE = "connect.access_revocations"
# The SCIM user CPG last sent, and whether it is active, by localpart.
CONNECT_PROFILES_TABLE = "connect.profiles"

# Synapse's own tables.
SYNAPSE_PROFILES_TABLE = "profiles"
USERS_TABLE = "users"
USER_EXTERNAL_IDS_TABLE = "user_external_ids"

# Mxids of accounts linked to the IdP and not marked deactivated. Bots and other
# local accounts have no IdP link, so they are never returned. Only the table
# constants above are interpolated; the IdP id is a bound parameter.
LIVE_ACCOUNTS_SQL = f"""
    SELECT u.name FROM {USER_EXTERNAL_IDS_TABLE} AS e
    JOIN {USERS_TABLE} AS u ON u.name = e.user_id
    WHERE e.auth_provider = ? AND u.deactivated = 0
"""  # noqa: S608


def has_connect_access(user: JsonDict) -> bool:
    """Whether CPG reports the user as having Connect access.

    CPG sends ``connect_access`` only once its ``connect_access_revocation``
    feature is on. Until then the key is absent, every user CPG sends has
    access, and provisioning behaves exactly as it did before the flag existed.

    Args:
        user (JsonDict): A SCIM user from CPG.

    Returns:
        bool: False only when CPG flags the user as having no access.
    """
    return user.get("connect_access", True) is not False


def is_active(user: JsonDict) -> bool:
    """Whether CPG reports the user as active.

    Args:
        user (JsonDict): A SCIM user from CPG.

    Returns:
        bool: True only when ``active`` is true; a missing flag is inactive.
    """
    return user.get("active") is True


class Populator:
    """Applies one user's state to Synapse.

    The provisioning queue (see queue.py) decides what to apply and when; this
    class only knows how to make one account match what CPG reported.
    """

    def __init__(self, config: dict[str, Any], hs: "HomeServer"):
        token = config["hs_token"].encode("ascii")
        self.headers = {b"Authorization": [b"Bearer " + token]}

        self.client = hs.get_simple_http_client()
        self.api = hs.get_module_api()
        self.config = config
        self.hs = hs

        self.store = hs.get_datastores().main
        self.db_pool = self.store.db_pool

        self.idp_id = f"oidc-{config['idp_id']}"

    def request_synapse_audience(self):
        defer.ensureDeferred(self._register_synapse_audience_client())

    async def _register_synapse_audience_client(self):
        init_request_context(action="request_synapse_audience")
        try:
            merged_headers = {**self.headers, **cpg_headers()}
            log_event(
                logger,
                "Requesting audience from CPG",
                endpoint="/audiences/api/clients",
            )
            body = await self.client.post_json_get_json(
                uri="http://audiences:3000/audiences/api/clients",
                post_json={},
                headers=merged_headers,
            )
            assert body["name"] == "synapse"
            log_event(logger, "Audience request succeeded")
        except Exception as e:
            # TODO improve retry logic

            log_event(
                logger,
                "Could not connect to audiences, retrying",
                level=logging.WARNING,
                error=str(e),
            )
            await self.api.sleep(60.0)
            await self._register_synapse_audience_client()

    async def request_full_sync(self):
        """Asks CPG to send a full sync.

        A backstop: whatever was waiting in the queue when Synapse last
        stopped, or was missed for any other reason, is queued again when the
        sync is compared with what was applied. CPG queues the sync as a job
        and answers right away, 202 with no body, so the request is made
        without post_json_get_json: that one fails on an empty body. A failure
        is logged, not raised: the next request is one interval away.
        """
        try:
            response = await self.client.request(
                "POST",
                "http://audiences:3000/audiences/api/clients/sync",
                data=json.dumps({}).encode("utf-8"),
                headers=Headers(
                    {
                        b"Content-Type": [b"application/json"],
                        **self.headers,
                        **cpg_headers(),
                    }
                ),
            )
            await make_deferred_yieldable(readBody(response))
        except Exception as e:
            self._log_full_sync_not_requested(str(e))
            return

        if 200 <= response.code < 300:
            log_event(logger, "Requested full sync from CPG")
        else:
            phrase = response.phrase.decode("ascii", errors="replace")
            self._log_full_sync_not_requested(f"{response.code} {phrase}")

    def _log_full_sync_not_requested(self, error: str) -> None:
        log_event(
            logger,
            "Could not request full sync from CPG",
            level=logging.WARNING,
            error=error,
        )

    async def accounts_missing_from(self, users: list[JsonDict]) -> set[str]:
        """Active profiles and live accounts (by localpart) not among ``users``.

        Live accounts are checked as well as active profiles because the two
        can disagree: a profile is marked inactive before its account is
        deactivated, so an account whose deactivation was skipped is live
        behind an inactive profile, and CPG stops sending that user once their
        record is older than its inactive window.

        Args:
            users (list[JsonDict]): SCIM users from CPG.

        Returns:
            set[str]: Localparts with an active profile or a live account and
            no user in the list.
        """
        active_profiles = await self.db_pool.simple_select_onecol(
            table=CONNECT_PROFILES_TABLE,
            keyvalues={"active": True},
            retcol="user_id",
        )
        candidates = set(active_profiles) | await self._live_account_localparts()
        if not candidates:
            return set()

        registered = dict(
            await self.db_pool.simple_select_list(
                USER_EXTERNAL_IDS_TABLE,
                keyvalues={"auth_provider": self.idp_id},
                retcols=("external_id", "user_id"),
            )
        )
        mentioned = set()
        for user in users:
            external_id = self._external_user_id_for_user(user)
            if external_id in registered:
                mentioned.add(UserID.from_string(registered[external_id]).localpart)
            else:
                mentioned.add(f"u{external_id}")

        return candidates - mentioned

    async def _live_account_localparts(self) -> set[str]:
        """Localparts of accounts linked to the IdP and not marked deactivated.

        Only IdP-linked accounts, so bots and other local accounts CPG never
        sends are never reported.

        Returns:
            set[str]: The localparts.
        """
        rows = await self.db_pool.execute(
            "live_account_localparts", LIVE_ACCOUNTS_SQL, self.idp_id
        )
        return {UserID.from_string(name).localpart for (name,) in rows}

    async def apply_user(self, user: JsonDict) -> bool:
        """Makes one account match the state CPG reported for the user.

        ======  ==============  ============  ===================================
        active  connect_access  live account  result
        ======  ==============  ============  ===================================
        true    true            no            register or reactivate, unlock
        true    true            yes           update profile, unlock
        true    false           yes           update profile, end sessions, lock
        true    false           no            left alone
        false   any             registered    deactivate
        false   any             never         left alone, never registered
        ======  ==============  ============  ===================================

        A live account is registered and not deactivated. Only accounts the
        populator locked are ever unlocked.

        Args:
            user (JsonDict): A SCIM user from CPG.

        Returns:
            bool: True if the account was reactivated.
        """
        external_id = self._external_user_id_for_user(user)
        mxid = await self.store.get_user_by_external_id(self.idp_id, external_id)
        localpart = UserID.from_string(mxid).localpart if mxid else f"u{external_id}"
        user = {**user, "matrix_localpart": localpart}
        deactivated = mxid is not None and await UserHelpers.is_user_deactivated(
            self.store, mxid
        )

        if not is_active(user):
            if mxid is None:
                log_event(
                    logger,
                    "Inactive user without an account, skipping",
                    user_id=external_id,
                )
                return False

            await self.populate(user)
            # Not ``deactivated``: that also counts a user queued for parting
            # from rooms, and a user reactivated while still queued has a live
            # account. Checking it would leave that account live for good.
            if not await UserHelpers.is_account_deactivated(self.store, mxid):
                await self._deactivate_user_by_mxid(mxid)
            return False

        if not has_connect_access(user) and (mxid is None or deactivated):
            log_event(
                logger,
                "User without Connect access and without a live account, skipping",
                user_id=external_id,
            )
            return False

        await self.populate(user)
        if mxid is None:
            mxid = await self._register(user)
            deactivated = await UserHelpers.is_user_deactivated(self.store, mxid)
        await self._update_display_name(user)

        if deactivated:
            log_event(logger, "Reactivating user in Synapse", mxid=mxid)
            await self.hs.get_deactivate_account_handler().activate_account(mxid)
            log_event(logger, "User reactivated in Synapse", mxid=mxid)

        await self._apply_connect_access_to(
            user, mxid, revoked=await self._is_access_revoked(mxid)
        )
        return deactivated

    async def populate(self, user: JsonDict):
        await self.db_pool.simple_upsert(
            table=CONNECT_PROFILES_TABLE,
            keyvalues={"user_id": user["matrix_localpart"]},
            values={"active": is_active(user), "data": json.dumps(user)},
            desc="populate_profile",
        )

    async def _deactivate_user_by_mxid(self, mxid: str):
        log_event(logger, "Deactivating user in Synapse", mxid=mxid)
        audiences_bot_mxid = AudiencesBot(self.config, self.hs).bot_mxid
        await self.hs.get_deactivate_account_handler().deactivate_account(
            mxid, erase_data=False, requester=create_requester(audiences_bot_mxid)
        )
        log_event(logger, "User deactivated in Synapse", mxid=mxid)

    async def _update_display_name(self, user: JsonDict):
        localpart = user["matrix_localpart"]
        new_display_name = user.get("displayName")
        if not new_display_name:
            return

        display_name = await self.db_pool.simple_select_one_onecol(
            table=SYNAPSE_PROFILES_TABLE,
            keyvalues={"user_id": localpart},
            retcol="displayname",
            allow_none=True,
            desc="populator_get_displayname",
        )
        if new_display_name != display_name:
            log_event(logger, "Updating display name", user_id=localpart)
            await self.api.set_displayname(
                UserID(localpart, self.hs.hostname), new_display_name
            )

    async def _register(self, user: JsonDict) -> str:
        """Registers the user, or links an account that already has the localpart.

        Args:
            user (JsonDict): A SCIM user from CPG, with its localpart injected.

        Returns:
            str: The account's mxid.
        """
        localpart = user["matrix_localpart"]
        mxid = UserID(localpart, self.hs.hostname).to_string()

        if await self.store.get_user_by_id(mxid):
            log_event(logger, "User already exists, linking external ID", user_id=mxid)
        else:
            mxid = await self.hs.get_registration_handler().register_user(
                localpart=localpart, default_display_name=user.get("displayName")
            )
            log_event(logger, "User registered in Synapse", user_id=mxid)

        await self.store.record_user_external_id(
            auth_provider=self.idp_id,
            external_id=self._external_user_id_for_user(user),
            user_id=mxid,
        )
        return mxid

    async def _apply_connect_access_to(self, user: JsonDict, mxid: str, revoked: bool):
        """Revokes or restores Connect access for a live account.

        Revoking ends every session and locks the account; it does not touch
        rooms, power levels or the profile, so the user looks no different to
        anyone else. Synapse rejects a locked account's requests on every worker
        (M_USER_LOCKED). New logins are refused upstream by NitroID.
        Restoring unlocks the account; the user signs in again.

        Args:
            user (JsonDict): A SCIM user from CPG.
            mxid (str): The user's account.
            revoked (bool): Whether the populator has revoked this account.
        """
        if has_connect_access(user):
            if revoked:
                await self._restore_connect_access(mxid)
        elif not revoked or not await self.store.get_user_locked_status(mxid):
            await self._revoke_connect_access(mxid)

    async def _is_access_revoked(self, mxid: str) -> bool:
        row = await self.db_pool.simple_select_one_onecol(
            table=ACCESS_REVOCATIONS_TABLE,
            keyvalues={"user_id": mxid},
            retcol="user_id",
            allow_none=True,
            desc="is_access_revoked",
        )
        return row is not None

    async def _revoke_connect_access(self, mxid: str):
        log_event(logger, "Revoking Connect access", mxid=mxid)
        # Deleting devices deletes their access tokens, refresh tokens and
        # pushers, as deactivation does. Deleting tokens alone would leave the
        # device-bound pushers sending notifications. The revocation is recorded
        # before the lock, so the lock is always one the populator owns; a
        # revocation recorded without its lock is retried by the queue.
        await self.hs.get_device_handler().delete_all_devices_for_user(mxid)
        await self.hs.get_auth_handler().delete_access_tokens_for_user(mxid)
        await self.hs.get_pusherpool().delete_all_pushers_for_user(mxid)
        await self.db_pool.simple_upsert(
            table=ACCESS_REVOCATIONS_TABLE,
            keyvalues={"user_id": mxid},
            values={"revoked_ms": int(time.time() * 1000)},
            desc="record_access_revocation",
        )
        await self.store.set_user_locked_status(mxid, True)
        log_event(logger, "Connect access revoked", mxid=mxid)

    async def _restore_connect_access(self, mxid: str):
        log_event(logger, "Restoring Connect access", mxid=mxid)
        await self.store.set_user_locked_status(mxid, False)
        await self.db_pool.simple_delete(
            table=ACCESS_REVOCATIONS_TABLE,
            keyvalues={"user_id": mxid},
            desc="delete_access_revocation",
        )
        log_event(logger, "Connect access restored", mxid=mxid)

    async def request_room_recheck(self, users: list[JsonDict]):
        """Asks CPG to re-check the rooms of users who were just reactivated.

        CPG re-evaluates a user's rooms when they become active in CPG, which
        can happen before this reactivation; the room evaluator skips
        deactivated users, so those rooms would not come back. One request per
        run, so CPG can evaluate each room once for the whole batch. CPG
        queues the re-check as a retried job and answers right away.
        A failure is logged, not raised: the account is already reactivated,
        but the user stays out of those rooms until each is evaluated again.

        Args:
            users (list[JsonDict]): The users reactivated in this batch.
        """
        if not users:
            return

        scim_ids = [self._external_user_id_for_user(user) for user in users]
        try:
            await self.client.post_json_get_json(
                uri="http://audiences:3000/audiences/api/reactivations",
                post_json={"users": scim_ids},
                headers={**self.headers, **cpg_headers()},
            )
            log_event(logger, "Requested room re-check", user_count=len(scim_ids))
        except Exception as e:
            log_event(
                logger,
                "Could not request room re-check",
                level=logging.WARNING,
                user_count=len(scim_ids),
                error=str(e),
            )

    def _external_user_id_for_user(self, user: JsonDict) -> str:
        return user["id"]
