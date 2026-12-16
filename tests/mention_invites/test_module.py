"""Tests for the mention invites module."""

import unittest
from unittest.mock import MagicMock

from pydantic import ValidationError
from synapse.module_api.errors import ConfigError

from connect.archive_rooms import Module as ArchiveRooms
from connect.broadcast_rooms import Module as BroadcastRooms
from connect.mention_invites import Config, Module

CONFIG = {
    "enabled": True,
    "hs_token": "super-secret",
    "idp_id": "nitroid",
    "bot_user_ids": ["@audiences_bot:localhost"],
}


def make_api(*modules):
    api = MagicMock()
    api._hs.config.modules.loaded_modules = [(module, {}) for module in modules]
    return api


class ModuleTestSuite(unittest.TestCase):
    def test_registers_the_checker_on_any_process(self):
        # Sends run on the workers.
        for worker_name in (None, "synapse-generic-worker"):
            api = make_api(ArchiveRooms, BroadcastRooms, Module)
            api.worker_name = worker_name

            module = Module(dict(CONFIG), api)

            api.register_spam_checker_callbacks.assert_called_once_with(
                check_event_for_spam=module.checker.check_event_for_spam
            )

    def test_does_nothing_while_the_toggle_is_off(self):
        for config in ({**CONFIG, "enabled": False}, {**CONFIG, "enabled": None}):
            config = {key: value for key, value in config.items() if value is not None}
            api = make_api(ArchiveRooms, Module)

            Module(config, api)

            api.register_spam_checker_callbacks.assert_not_called()

    def test_refuses_to_run_before_the_archive_check(self):
        # An archived room's own rejection has to come first.
        with self.assertRaises(ConfigError):
            Module(dict(CONFIG), make_api(Module, ArchiveRooms))

    def test_runs_without_the_archive_module(self):
        api = make_api(Module)

        Module(dict(CONFIG), api)

        api.register_spam_checker_callbacks.assert_called_once()

    def test_the_toggle_is_off_when_absent(self):
        config = {key: value for key, value in CONFIG.items() if key != "enabled"}

        self.assertFalse(Config.model_validate(config).enabled)

    def test_does_not_leak_secrets_in_validation_errors(self):
        with self.assertRaises(ValidationError) as ctx:
            Module({"hs_token": "super-secret"}, make_api(ArchiveRooms, Module))

        self.assertNotIn("super-secret", str(ctx.exception))
