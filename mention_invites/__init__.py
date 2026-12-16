"""Adds the people a V3 message mentions to its public room, before it is saved."""

from typing import Any

from pydantic import Field, SecretStr
from synapse.module_api import ModuleApi
from synapse.module_api.errors import ConfigError

from ..base_config import BaseConfig
from .checker import MentionInviteChecker

# Checkers run in module order and stop at the first rejection. A message in an
# archived room must get that module's error, and never reach this one.
RUNS_AFTER = "connect.archive_rooms"


class Config(BaseConfig):
    """Configuration for the mention invites module."""

    # Feature toggle (JEDI-955). Off, connect.audiences keeps adding people
    # after the message is saved (MentionInviteListener).
    enabled: bool = False
    hs_token: SecretStr
    idp_id: str = Field(min_length=1)
    bot_user_ids: list[str] = Field(min_items=1)


class Module:
    """Registers the checker on every process, as any of them may handle a send."""

    def __init__(self, config: dict[str, Any], api: ModuleApi):
        Config.model_validate(config)
        if not config.get("enabled", False):
            return

        self._raise_unless_listed_after(api, RUNS_AFTER)
        self.checker = MentionInviteChecker(api, config)
        api.register_spam_checker_callbacks(
            check_event_for_spam=self.checker.check_event_for_spam
        )

    @staticmethod
    def _raise_unless_listed_after(api: ModuleApi, earlier: str) -> None:
        listed = [cls.__module__ for cls, _ in api._hs.config.modules.loaded_modules]
        if earlier in listed and listed.index(earlier) > listed.index(__name__):
            raise ConfigError(f"{__name__} must be listed after {earlier}")
