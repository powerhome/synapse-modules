"""Populator module."""

import json
import logging
import time
from typing import TYPE_CHECKING, Any

from synapse.types import JsonDict, Optional, UserID, create_requester
from synapse.util.async_helpers import Linearizer
from twisted.internet import defer

from ..audiences.audiences_bot import AudiencesBot
from ..helpers.request_context import cpg_headers, init_request_context, log_event
from ..helpers.user import UserHelpers

if TYPE_CHECKING:
    from synapse.server import HomeServer


logger = logging.getLogger(__name__)

# Users whose Connect access the populator revoked, and so locked. The populator
# only ever unlocks accounts listed here.
ACCESS_REVOCATIONS_TABLE = "connect.access_revocations"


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


class Populator:
    """A class that fetches and stores data for all applicable users."""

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

        # When single-user provisioning last acted on each user
        # (time.monotonic(), by mxid). A full sync received before that holds
        # an older view of the user, so it leaves the user's account state
        # (deactivation, reactivation) and access alone.
        self._single_user_update_at: dict[str, float] = {}

        # Serializes changes to one user's account state and access between
        # single-user provisioning and a running full sync. A full sync checks
        # _single_user_update_at inside it, right before acting, so a
        # single-user change can't land between that check and the action.
        self._user_lock = Linearizer(name="populator_user_linearizer")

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

    async def inject_localparts(self, users: list[JsonDict]):
        mappable = dict(
            await self.db_pool.simple_select_list(
                "user_external_ids",
                keyvalues={"auth_provider": self.idp_id},
                retcols=("external_id", "user_id"),
            )
        )

        for user in users:
            external_id = self._external_user_id_for_user(user)
            if external_id in mappable:
                mxid = UserID.from_string(mappable[external_id])
                user["matrix_localpart"] = mxid.localpart
            else:
                user["matrix_localpart"] = f"u{external_id}"

    async def populate_single_user(self, user: JsonDict):
        user_id = user.get("id")
        log_event(logger, "Single user provisioning started", user_id=user_id)

        await self.inject_localparts([user])
        mxid = self._mxid_for_user(user)
        async with self._user_lock.queue(mxid):
            if not has_connect_access(user) and not await self._has_live_account(user):
                log_event(
                    logger,
                    "Single user provisioning skipped, no Connect access and no live account",
                    user_id=user_id,
                )
                return

            self._single_user_update_at[mxid] = time.monotonic()
            await self.populate([user])
            await self.update_display_names([user])
            await self.register_unregistered_users([user])
            reactivated = await self.toggle_user_active(user)
            if user["active"]:
                await self._apply_connect_access_to(
                    user, mxid, revoked=await self._is_access_revoked(mxid)
                )
        if reactivated:
            # Not awaited: CPG's SCIM request is waiting on this call, holding
            # a Puma thread, and the re-check needs another one. The account is
            # already reactivated, and CPG runs the re-check as a retried job.
            self.api.run_as_background_process(
                "request_room_recheck", self.request_room_recheck, reactivated
            )

        log_event(logger, "Single user provisioning completed", user_id=user_id)

    async def populate_all_users(
        self, users: list[JsonDict], received_at: Optional[float] = None
    ):
        """Provisions a full snapshot of the users CPG wants in Synapse.

        Args:
            users (list[JsonDict]): Every active user CPG wants provisioned.
            received_at (Optional[float]): time.monotonic() at receipt.

        Users single-user provisioning acted on after ``received_at`` keep
        their account state and access: this snapshot is older than that.
        """
        log_event(logger, "Bulk provisioning started", user_count=len(users))

        await self.inject_localparts(users)
        provisioned = await self.users_to_provision(users)
        await self.populate(provisioned)
        # Everyone in the snapshot counts as present, including users left out
        # of provisioning: missing from the snapshot is what means "deactivate".
        await self.deactivate_users(users, received_at)
        await self.update_display_names(provisioned)
        await self.register_unregistered_users(provisioned)
        reactivated = await self.reactivate_users(provisioned, received_at)
        await self.apply_connect_access(provisioned, received_at)
        await self.request_room_recheck(reactivated)

        log_event(logger, "Bulk provisioning completed", user_count=len(users))

    async def users_to_provision(self, users: list[JsonDict]) -> list[JsonDict]:
        """The users to register, update, reactivate and apply access to.

        Users with Connect access, plus users without it who have a live
        account: registered and not deactivated, such as a suspended user. Their
        access is revoked rather than their account deactivated.

        A user without access and without a live account is left alone: never
        registered, profile untouched and never reactivated. That covers users
        who were deactivated for lacking access before revocation existed; they
        stay deactivated until they get access back. CPG never sends employees
        who have never had access, so for them this is only a safety net.

        Args:
            users (list[JsonDict]): SCIM users from CPG, with localparts injected.

        Returns:
            list[JsonDict]: The subset to provision, in the same order.
        """
        without_access = [user for user in users if not has_connect_access(user)]
        if not without_access:
            return users

        live = await self._external_ids_with_live_accounts(without_access)
        return [
            user
            for user in users
            if has_connect_access(user) or self._external_user_id_for_user(user) in live
        ]

    async def _has_live_account(self, user: JsonDict) -> bool:
        mxid = await self.store.get_user_by_external_id(
            self.idp_id, self._external_user_id_for_user(user)
        )
        if mxid is None:
            return False

        return not await UserHelpers.is_user_deactivated(self.store, mxid)

    async def _external_ids_with_live_accounts(self, users: list[JsonDict]) -> set[str]:
        registered = dict(
            await self.db_pool.simple_select_list(
                "user_external_ids",
                keyvalues={"auth_provider": self.idp_id},
                retcols=("external_id", "user_id"),
            )
        )
        deactivated = await UserHelpers.get_deactivated_users(self.db_pool)

        external_ids = (self._external_user_id_for_user(user) for user in users)
        return {
            external_id
            for external_id in external_ids
            if external_id in registered and registered[external_id] not in deactivated
        }

    async def populate(self, users: list[JsonDict]):
        log_event(logger, "Populating user profiles", user_count=len(users))

        profile_user_id_rows = [[user["matrix_localpart"]] for user in users]
        profile_active_and_data_rows = [
            [user["active"], json.dumps(user)] for user in users
        ]

        await self.db_pool.simple_upsert_many(
            table="connect.profiles",
            key_names=["user_id"],
            key_values=profile_user_id_rows,
            value_names=["active", "data"],
            value_values=profile_active_and_data_rows,
            desc="",
        )

        log_event(logger, "User profiles populated", user_count=len(users))

    async def deactivate_users(
        self, users: list[JsonDict], received_at: Optional[float] = None
    ):
        """Deactivates every active profile missing from the snapshot.

        Users single-user provisioning acted on after ``received_at`` are left
        alone: this snapshot predates that, so their absence may be stale.

        Args:
            users (list[JsonDict]): The full snapshot from CPG.
            received_at (Optional[float]): time.monotonic() at receipt.
        """
        current_user_ids = await self.db_pool.simple_select_onecol(
            table="connect.profiles",
            keyvalues={"active": True},
            retcol="user_id",
        )
        active_user_ids = [
            user["matrix_localpart"] for user in users if user.get("active")
        ]
        inactive_user_ids = {
            localpart
            for localpart in set(current_user_ids) - set(active_user_ids)
            if not self._updated_by_single_user_since(
                UserID(localpart, self.hs.hostname).to_string(), received_at
            )
        }

        if not inactive_user_ids:
            return

        log_event(
            logger,
            "Deactivating users",
            deactivate_count=len(inactive_user_ids),
        )

        deactivated_users = await UserHelpers.get_deactivated_users(self.db_pool)
        for localpart in inactive_user_ids:
            mxid = UserID(localpart, self.hs.hostname).to_string()
            # Deactivating parts the user from every room, which is slow, so a
            # single-user change can arrive while earlier users are processed.
            # Re-check under the user's lock right before acting.
            async with self._user_lock.queue(mxid):
                if self._updated_by_single_user_since(mxid, received_at):
                    continue

                await self.db_pool.runInteraction(
                    "deactivate_users_txn", self._deactivate_users_txn, [localpart]
                )
                if mxid in deactivated_users:
                    continue

                try:
                    await self._deactivate_user_by_mxid(mxid)
                except Exception as e:
                    log_event(
                        logger,
                        "Could not deactivate user in Synapse, skipping",
                        level=logging.WARNING,
                        mxid=mxid,
                        error=str(e),
                    )

    def _deactivate_users_txn(self, txn, inactive_user_ids: list[str]):
        inactive_profile_user_id_rows = [[localpart] for localpart in inactive_user_ids]
        profile_set_active_false_rows = [[False] for _ in inactive_user_ids]

        self.db_pool.simple_update_many_txn(
            txn=txn,
            table="connect.profiles",
            key_names=["user_id"],
            key_values=inactive_profile_user_id_rows,
            value_names=["active"],
            value_values=profile_set_active_false_rows,
        )

    async def _deactivate_user_by_mxid(self, mxid: str):
        log_event(logger, "Deactivating user in Synapse", mxid=mxid)
        audiences_bot_mxid = AudiencesBot(self.config, self.hs).bot_mxid
        await self.hs.get_deactivate_account_handler().deactivate_account(
            mxid, erase_data=False, requester=create_requester(audiences_bot_mxid)
        )
        log_event(logger, "User deactivated in Synapse", mxid=mxid)

    async def update_display_names(self, users: list[JsonDict]):
        display_names = await self.db_pool.simple_select_list(
            table="profiles", keyvalues=None, retcols=("user_id", "displayname")
        )
        new_display_names = {
            user["matrix_localpart"]: user.get("displayName") for user in users
        }

        for user_id, display_name in display_names:
            new_display_name = new_display_names.get(user_id)
            if new_display_name and new_display_name != display_name:
                log_event(logger, "Updating display name", user_id=user_id)
                await self.api.set_displayname(
                    UserID(user_id, self.hs.hostname), new_display_name
                )

    async def register_unregistered_users(self, users: list[JsonDict]):
        registered_user_subs = set(
            await self.db_pool.simple_select_onecol(
                table="user_external_ids",
                keyvalues={"auth_provider": self.idp_id},
                retcol="external_id",
            )
        )
        unregistered_users = (
            user
            for user in users
            if self._external_user_id_for_user(user) not in registered_user_subs
        )

        for user in unregistered_users:
            localpart = user["matrix_localpart"]
            display_name = user.get("displayName")

            try:
                existing_user = await self.store.get_user_by_id(
                    UserID(localpart, self.hs.hostname).to_string()
                )
                if existing_user:
                    user_id = existing_user.user_id.to_string()
                    log_event(
                        logger,
                        "User already exists, linking external ID",
                        user_id=user_id,
                    )
                else:
                    user_id = await self.hs.get_registration_handler().register_user(
                        localpart=localpart, default_display_name=display_name
                    )
                    log_event(logger, "User registered in Synapse", user_id=user_id)
                await self.store.record_user_external_id(
                    auth_provider=self.idp_id,
                    external_id=self._external_user_id_for_user(user),
                    user_id=user_id,
                )
            except Exception as e:
                log_event(
                    logger,
                    "Could not register user",
                    level=logging.ERROR,
                    localpart=localpart,
                    error=str(e),
                )

    async def reactivate_users(
        self, users: list[JsonDict], received_at: Optional[float] = None
    ) -> list[JsonDict]:
        """Reactivates the deactivated users among ``users``.

        Users single-user provisioning acted on after ``received_at`` are left
        alone: this snapshot predates that, so it may be stale for them.

        Args:
            users (list[JsonDict]): SCIM users with Connect access.
            received_at (Optional[float]): time.monotonic() at receipt.

        Returns:
            list[JsonDict]: The users that were reactivated.
        """
        deactivated_users = await UserHelpers.get_deactivated_users(self.db_pool)
        reactivated = []

        for user in users:
            mxid = UserID(user["matrix_localpart"], self.hs.hostname).to_string()
            if mxid not in deactivated_users:
                continue

            async with self._user_lock.queue(mxid):
                if self._updated_by_single_user_since(mxid, received_at):
                    continue

                log_event(logger, "Reactivating user in Synapse", mxid=mxid)
                await self.hs.get_deactivate_account_handler().activate_account(mxid)
                log_event(logger, "User reactivated in Synapse", mxid=mxid)
                reactivated.append(user)

        return reactivated

    async def apply_connect_access(
        self, users: list[JsonDict], received_at: Optional[float] = None
    ):
        """Revokes or restores Connect access for users with a live account.

        Revoking ends every session and locks the account; it does not touch
        rooms, power levels or the profile, so the user looks no different to
        anyone else. Synapse rejects a locked account's requests on every worker
        (M_USER_LOCKED). New logins are refused upstream by NitroID.
        Restoring unlocks the account; the user signs in again. Only accounts
        the populator locked are ever unlocked.

        Users single-user provisioning acted on after ``received_at`` are
        skipped: this snapshot is older than that.

        Args:
            users (list[JsonDict]): SCIM users to apply access to.
            received_at (Optional[float]): time.monotonic() at receipt.
        """
        revoked = set(
            await self.db_pool.simple_select_onecol(
                table=ACCESS_REVOCATIONS_TABLE, keyvalues=None, retcol="user_id"
            )
        )
        deactivated = await UserHelpers.get_deactivated_users(self.db_pool)

        for user in users:
            mxid = self._mxid_for_user(user)
            if mxid in deactivated:
                continue

            async with self._user_lock.queue(mxid):
                if self._updated_by_single_user_since(mxid, received_at):
                    log_event(
                        logger,
                        "User updated by single-user provisioning after this snapshot, skipping",
                        mxid=mxid,
                    )
                    continue

                await self._apply_connect_access_to(user, mxid, revoked=mxid in revoked)

    async def _apply_connect_access_to(self, user: JsonDict, mxid: str, revoked: bool):
        try:
            if has_connect_access(user):
                if revoked:
                    await self._restore_connect_access(mxid)
            elif not revoked or not await self.store.get_user_locked_status(mxid):
                await self._revoke_connect_access(mxid)
        except Exception as e:
            log_event(
                logger,
                "Could not apply Connect access, skipping",
                level=logging.WARNING,
                mxid=mxid,
                error=str(e),
            )

    def _updated_by_single_user_since(
        self, mxid: str, received_at: Optional[float]
    ) -> bool:
        if received_at is None:
            return False

        return self._single_user_update_at.get(mxid, float("-inf")) > received_at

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
        # revocation recorded without its lock is retried on the next run.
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
            users (list[JsonDict]): The users reactivated in this run.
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

    async def is_user_expired(self, user: str) -> Optional[bool]:
        # Prevents deactivated users from continuing to use the client-server API.
        deactivated = await UserHelpers.is_user_deactivated(self.store, user)
        if deactivated:
            return True

        return None

    async def toggle_user_active(self, user: JsonDict) -> list[JsonDict]:
        """Matches the account to SCIM active.

        Args:
            user (JsonDict): A SCIM user from CPG.

        Returns:
            list[JsonDict]: ``[user]`` if the account was reactivated, else empty.
        """
        mxid = UserID(user["matrix_localpart"], self.hs.hostname).to_string()
        is_user_inactive = await UserHelpers.is_user_deactivated(self.store, mxid)

        if user["active"] and is_user_inactive:
            log_event(logger, "Reactivating user (single)", mxid=mxid)
            await self.hs.get_deactivate_account_handler().activate_account(mxid)
            log_event(logger, "User reactivated (single)", mxid=mxid)
            return [user]

        if not user["active"] and not is_user_inactive:
            await self._deactivate_user_by_mxid(mxid)

        return []

    def _mxid_for_user(self, user: JsonDict) -> str:
        return UserID(user["matrix_localpart"], self.hs.hostname).to_string()

    def _external_user_id_for_user(self, user: JsonDict) -> str:
        return user["id"]
