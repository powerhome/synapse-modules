"""Routes for the full user sync."""

import logging
import re
from http import HTTPStatus
from typing import TYPE_CHECKING, Tuple

from synapse.api.errors import Codes, SynapseError
from synapse.http.server import HttpServer, JsonResource
from synapse.http.servlet import RestServlet
from synapse.http.site import SynapseRequest
from synapse.module_api import parse_json_object_from_request
from synapse.types import JsonDict

from ..helpers.request_context import init_request_context, log_event
from .queue import ProvisioningQueue

if TYPE_CHECKING:
    from synapse.server import HomeServer

logger = logging.getLogger(__name__)


class BulkUserProvisioningResource(JsonResource):
    """Json Resource registration for bulk provisioning servlet."""

    def __init__(self, hs: "HomeServer", queue: ProvisioningQueue):
        JsonResource.__init__(self, hs, canonical_json=False, extract_context=True)
        self.register_servlets(self, hs, queue)

    @staticmethod
    def register_servlets(
        resource: HttpServer, hs: "HomeServer", queue: ProvisioningQueue
    ) -> None:
        BulkUserProvisioningServlet(hs, queue).register(resource)


class BulkUserProvisioningServlet(RestServlet):
    """Accepts CPG's full sync and queues the users whose state changed.

    The request returns once the changes are stored. The queue's worker
    applies them, so overlapping syncs need no coordination here: for each
    user the newest version wins, whichever request arrives last.
    """

    PATTERNS = [re.compile("^/_populator/users$")]
    CATEGORY = "Audience bulk user provisioning requests"

    def __init__(self, hs: "HomeServer", queue: ProvisioningQueue):
        super().__init__()
        self.auth = hs.get_auth()
        self.queue = queue

    async def on_POST(self, request: SynapseRequest) -> Tuple[int, JsonDict]:
        await self._validate_user(request)

        init_request_context(request, action="populate_all_users")
        body = parse_json_object_from_request(request)
        users = body["users"]
        log_event(
            logger,
            "Bulk user provisioning request received",
            endpoint="/_populator/users",
            user_count=len(users),
        )

        await self.queue.enqueue_full_sync(users, body.get("version"))
        return HTTPStatus.NO_CONTENT, {}

    async def _validate_user(self, request: SynapseRequest):
        requester = await self.auth.get_user_by_req(request)
        if requester.user.localpart != "audiences_bot":
            raise SynapseError(
                HTTPStatus.FORBIDDEN,
                f"{requester.user.localpart} cannot use bulk user provisioning",
                Codes.FORBIDDEN,
            )
