"""Tests for the audiences module's wiring."""

import unittest
from unittest.mock import MagicMock, patch

from connect.audiences import Module

CONFIG = {
    "hs_token": "hs_token",
    "as_token": "as_token",
    "services_enabled": True,
    "audiences_bot_user_id": "@audiences_bot:localhost",
    "bridge_bot_user_id": "@connect_bot:localhost",
    "bot_user_ids": ["@audiences_bot:localhost"],
    "idp_id": "nitroid",
    "room_fully_created_event_type": "com.powerhrg.room.created",
    "audience_context_updated_event_type": "com.powerhrg.audience.context.updated",
}


@patch("connect.audiences.AudiencesResource")
@patch("connect.audiences.AudiencesBot")
@patch("connect.audiences.RoomCreationListener")
@patch("connect.audiences.MentionInviteListener")
class MentionListenerTestSuite(unittest.TestCase):
    """Exactly one of the listener and connect.mention_invites adds people."""

    def start(self, worker_name=None, **config):
        api = MagicMock()
        api.worker_name = worker_name
        Module({**CONFIG, **config}, api)

    def test_the_listener_runs_by_default(self, listener, room_creation, *_):
        self.start()

        listener.return_value.register_third_party_rules_callbacks.assert_called_once()
        room_creation.assert_called_once()

    def test_the_listener_gives_way_to_the_toggle(self, listener, room_creation, *_):
        self.start(mention_add_before_send=True)

        listener.assert_not_called()
        room_creation.assert_called_once()

    def test_the_listener_never_runs_on_a_worker(self, listener, *_):
        self.start(worker_name="synapse-generic-worker")

        listener.assert_not_called()
