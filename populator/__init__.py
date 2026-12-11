"""Populator module."""

import logging
from typing import Any

from pydantic import Field, SecretStr
from synapse.module_api import ModuleApi

from ..base_config import BaseConfig
from .bulk_provisioning import BulkUserProvisioningResource
from .populator import Populator
from .provisioning import ProvisioningResource
from .provisioning_store import ProvisioningStore
from .queue import ProvisioningQueue


class Config(BaseConfig):
    """Configuration for populator module."""

    hs_token: SecretStr
    idp_id: str = Field(min_length=1)
    # How long losing Connect access waits before the account is locked.
    access_loss_grace_seconds: int = Field(default=120, ge=0)
    # One full sync may newly deactivate or suspend at most
    # max(floor, fraction x users in the sync) users; more are held.
    max_bulk_restrictions_floor: int = Field(default=15, ge=0)
    max_bulk_restrictions_fraction: float = Field(default=0.1, ge=0, le=1)
    # How long applying one user may take before the worker moves on.
    apply_timeout_seconds: float = Field(default=120, gt=0)
    # How often CPG is asked for a full sync, as a backstop (0: never).
    full_sync_interval_seconds: int = Field(default=900, ge=0)


logger = logging.getLogger(__name__)


class Module:
    """A module that handles the user populator."""

    def __init__(self, config: dict[str, Any], api: ModuleApi) -> None:
        Config.model_validate(config)
        is_worker = api.worker_name is not None
        if is_worker:
            logger.info(
                f"Populator: not initializing module on worker: {api.worker_name}"
            )
            return

        logger.info("Populator: initializing module on main process")

        hs = api._hs
        populator = Populator(config, hs)
        store = ProvisioningStore(hs.get_datastores().main.db_pool)
        queue = ProvisioningQueue(config, hs, populator, store)
        queue.start()
        populator.request_synapse_audience()
        api.register_web_resource(
            path="/_populator/users",
            resource=BulkUserProvisioningResource(hs, queue),
        )
        api.register_web_resource(
            path="/_populator/user", resource=ProvisioningResource(hs, queue)
        )
        logger.info("Populator module initialized, routes registered")
