"""Routes for Account Provisioning"""

import logging
import re
from http import HTTPStatus
from typing import TYPE_CHECKING, Optional, Tuple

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

VERSION_HEADER = b"X-Provisioning-Version"


def provisioning_version(request: SynapseRequest) -> Optional[int]:
    """When CPG read the data in this update, if it said.

    CPG sends it in a header, not the body, so it is never stored in the
    user's profile.

    Args:
        request (SynapseRequest): The single-user provisioning request.

    Returns:
        Optional[int]: The version from the header, or None without a valid one.
    """
    raw = request.requestHeaders.getRawHeaders(VERSION_HEADER) or []
    try:
        return int(raw[0])
    except (IndexError, ValueError):
        return None


def validate_scim_user_payload(user: JsonDict) -> None:
    """Validate SCIM user payload format and required fields.

    Args:
        user: The SCIM user payload to validate

    Raises:
        SynapseError: If validation fails
    """
    required_fields = ["id", "userName", "displayName", "active"]
    for field in required_fields:
        if field not in user:
            raise SynapseError(
                HTTPStatus.BAD_REQUEST,
                f"Missing required SCIM field: '{field}'",
                Codes.BAD_JSON,
            )

    if not isinstance(user.get("active"), bool):
        raise SynapseError(
            HTTPStatus.BAD_REQUEST,
            (
                f"Field 'active' must be boolean, got "
                f"{type(user.get('active')).__name__}"
            ),
            Codes.BAD_JSON,
        )

    if "groups" in user and not isinstance(user["groups"], list):
        raise SynapseError(
            HTTPStatus.BAD_REQUEST,
            f"Field 'groups' must be array, got {type(user['groups']).__name__}",
            Codes.BAD_JSON,
        )


class ProvisioningResource(JsonResource):
    """Json Resource registration for provisioning servlet."""

    def __init__(self, hs: "HomeServer", queue: ProvisioningQueue):
        JsonResource.__init__(self, hs, canonical_json=False, extract_context=True)
        self.register_servlets(self, hs, queue)

    @staticmethod
    def register_servlets(
        resource: HttpServer, hs: "HomeServer", queue: ProvisioningQueue
    ) -> None:
        ProvisioningServlet(hs, queue).register(resource)


class ProvisioningServlet(RestServlet):
    """Accepts one user from CPG and queues it.

    The whole SCIM user is stored (display name, title, photos, groups, and
    the ``active`` and ``connect_access`` flags), not a description of what
    changed. The worker applies that document: it rewrites the profile, updates
    the display name if it differs, and matches the account to the flags.

    The request returns once the user is stored, not once it is applied: the
    queue's worker applies it and retries on failure.
    """

    PATTERNS = [re.compile("^/_populator/user$")]
    CATEGORY = "User Provisioning Interface"

    def __init__(self, hs: "HomeServer", queue: ProvisioningQueue):
        super().__init__()
        self.auth = hs.get_auth()
        self.queue = queue

    async def on_POST(self, request: SynapseRequest) -> Tuple[int, JsonDict]:
        try:
            await self._authenticate_audiences_bot(request)

            init_request_context(request, action="provision_single_user")
            log_event(
                logger, "Provisioning request received", endpoint="/_populator/user"
            )

            user = parse_json_object_from_request(request)
            validate_scim_user_payload(user)
            user_id = user.get("id")
            active = user.get("active")

            log_event(
                logger,
                "Provisioning single user",
                user_id=user_id,
                active=active,
            )

            await self.queue.enqueue_single_user(user, provisioning_version(request))

            log_event(
                logger,
                "Provisioning queued",
                user_id=user_id,
                active=active,
            )
            return HTTPStatus.NO_CONTENT, {}
        except SynapseError as e:
            if e.code == HTTPStatus.BAD_REQUEST:
                log_event(logger, "Validation failed", level="error", error=e.msg)
            raise

    async def _authenticate_audiences_bot(self, request: SynapseRequest):
        requester = await self.auth.get_user_by_req(request)
        if requester.user.localpart != "audiences_bot":
            raise SynapseError(
                HTTPStatus.FORBIDDEN,
                f"{requester.user.localpart} cannot use user provisioning",
                Codes.FORBIDDEN,
            )
