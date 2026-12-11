"""Bridge puppet handler."""

import logging

from pydantic import HttpUrl, SecretStr
from synapse.module_api import ModuleApi
from synapse.types import UserID
from twisted.internet.defer import CancelledError

from .base_config import BaseConfig


class Config(BaseConfig):
    """Configuration for bridge puppeteer module."""

    hs_token: SecretStr
    bridge_base_url: HttpUrl


logger = logging.getLogger(__name__)

# Wait before retrying the bridge: doubles each time, up to the cap.
RETRY_SECONDS = 60.0
RETRY_CAP_SECONDS = 60.0 * 60

# How long the bridge is retried for one puppet before giving up.
RETRY_FOR_SECONDS = 24 * 60 * 60.0


class Puppeteer:
    """A module that creates puppets on the bridge."""

    def __init__(self, config: dict, api: ModuleApi):
        Config.model_validate(config)
        self.hs = api._hs
        self.token = config["hs_token"].encode("ascii")
        self.bridge_base_url = config["bridge_base_url"]
        self.db_pool = self.hs.get_datastores().main.db_pool

        api.register_account_validity_callbacks(
            on_user_registration=self.on_user_registration
        )

    async def on_user_registration(self, user: str) -> None:
        """Asks the bridge to create the new user's puppet.

        One attempt is made as part of registration. If the bridge can't be
        reached, the retries move to a background process and registration
        carries on: whoever is registering the user (the populator's
        provisioning queue, one user at a time) must not wait on the bridge.

        If that caller gives up while the bridge is being asked (the queue
        cancels an apply that takes too long), the cancellation is passed on
        so registration really stops, and the puppet is still created in the
        background: a retried registration finds the account and does not run
        this callback again.

        Args:
            user (str): The mxid of the user that was just registered.

        Raises:
            CancelledError: The caller cancelled the registration.
        """
        localpart = UserID.from_string(user).localpart

        data = await self.db_pool.simple_select_one_onecol(
            table="connect.profiles",
            keyvalues={"user_id": localpart},
            retcol="data",
            allow_none=True,
        )
        if not data:
            return

        post_json = {
            "remote_user_id": int(data["externalId"]),
            "user_mxid": user,
        }
        try:
            await self._create_puppet(post_json)
        except CancelledError:
            logger.warning(
                "Registration cancelled while asking connect-v2 for a puppet, "
                "retrying in the background"
            )
            self._retry_in_background(post_json)
            raise
        except Exception as e:
            logger.warning(
                f"Could not connect to connect-v2, retrying in the background: {e}"
            )
            self._retry_in_background(post_json)

    def _retry_in_background(self, post_json: dict) -> None:
        self.hs.get_module_api().run_as_background_process(
            "create_bridge_puppet", self._retry_create_puppet, post_json
        )

    async def _retry_create_puppet(self, post_json: dict) -> None:
        wait = RETRY_SECONDS
        waited = 0.0
        while waited < RETRY_FOR_SECONDS:
            await self.hs.get_module_api().sleep(wait)
            waited += wait
            wait = min(wait * 2, RETRY_CAP_SECONDS)
            try:
                await self._create_puppet(post_json)
                return
            except Exception as e:
                logger.warning(f"Could not connect to connect-v2, retrying: {e}")

        logger.error(
            "Gave up creating the bridge puppet for "
            f"{post_json['user_mxid']} after {int(waited)}s"
        )

    async def _create_puppet(self, post_json: dict) -> None:
        await self.hs.get_simple_http_client().post_json_get_json(
            f"{self.bridge_base_url}/_connect/v2/puppets",
            post_json,
            headers={b"Authorization": [b"Bearer " + self.token]},
        )
