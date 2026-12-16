"""Profiles handler."""

import logging
from http import HTTPStatus
from typing import TYPE_CHECKING, Tuple

from synapse.api.errors import HttpResponseException
from synapse.types import JsonDict

from .store import ProfileStore

if TYPE_CHECKING:
    from synapse.server import HomeServer

logger = logging.getLogger(__name__)


class BridgeHandler:
    """A handler for bridges via the Connect v2 bridge."""

    def __init__(
        self,
        store: ProfileStore,
        hs: "HomeServer",
        token: str,
        bridge_base_url: str,
    ):
        self.store = store
        self.hs = hs
        self.token = token
        self.bridge_base_url = bridge_base_url

    async def handle_all(self, requester) -> Tuple[int, JsonDict]:
        profiles = await self.store.get_profiles()
        return HTTPStatus.OK, profiles

    async def handle_listed(self, requester) -> Tuple[int, JsonDict]:
        profiles = await self.store.get_listed_profiles()
        return HTTPStatus.OK, profiles

    async def handle_get(self, requester, user_id: str) -> Tuple[int, JsonDict]:
        internal_profile = await self.store.get_profile(user_id)

        uri = f"{self.bridge_base_url}/_nitro/user_profile/{user_id}"
        args = {"user_id": requester.user.to_string()}
        headers = {b"Authorization": [b"Bearer " + self.token]}

        try:
            body = await self.hs.get_simple_http_client().get_json(
                uri, args=args, headers=headers
            )
            internal_profile.update(body)
        except HttpResponseException as e:
            # 403: the user's Nitro login has expired. 401: the bridge has no account
            # for them. Neither is a failure, so neither is logged as an error.
            if e.code in (HTTPStatus.FORBIDDEN, HTTPStatus.UNAUTHORIZED):
                logger.warning(
                    "Nitro login needed to fetch the Nitro profile of %s for %s: %s",
                    user_id,
                    requester.user,
                    e,
                )
            else:
                # The user id is a logging argument, not part of the message, so
                # Sentry groups every failure into one issue.
                logger.error("Failed to fetch profile for %s: %s", user_id, e)
        except Exception as e:
            # The Nitro details are extras on top of the Connect profile, so a bridge
            # that cannot be reached (connection error, timeout, bad body) still
            # answers with the Connect profile.
            logger.error("Failed to fetch profile for %s: %r", user_id, e)

        return HTTPStatus.OK, internal_profile
