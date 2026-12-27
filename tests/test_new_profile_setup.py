"""Perfil novo so com o ID publico da banca e sem DISCORD_GUILD_ID."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import config
from bet_analytix_writer import BetAnalytixWriter, BetAnalytixWriterError
from discord_config import DiscordReactionSettings, validate_discord_reaction_settings


def _writer(configured: bool, bankroll_payload):
    writer = object.__new__(BetAnalytixWriter)
    writer._settings = SimpleNamespace(
        copytrade_bankroll_id=1933734,
        copytrade_bankroll_internal_id=3,
        copytrade_bankroll_internal_id_configured=configured,
    )
    writer._ensure_authenticated = mock.Mock()
    writer._request_json = mock.Mock(return_value=bankroll_payload)
    return writer


class BankrollInternalIdTests(unittest.TestCase):
    def test_configured_value_is_used_without_api_call(self) -> None:
        writer = _writer(True, {"id_bankroll": 99})
        self.assertEqual(writer._bankroll_internal_id(), 3)
        writer._request_json.assert_not_called()

    def test_missing_value_is_discovered_once_from_the_bankroll(self) -> None:
        writer = _writer(False, {"id": 1933734, "id_bankroll": 12, "id_user": 5})
        self.assertEqual(writer._bankroll_internal_id(), 12)
        self.assertEqual(writer._bankroll_internal_id(), 12)
        writer._request_json.assert_called_once_with("GET", "/bankroll/1933734", authenticated=True)

    def test_never_falls_back_to_another_bankroll(self) -> None:
        writer = _writer(False, {"id": 1933734})
        with self.assertRaises(BetAnalytixWriterError):
            writer._bankroll_internal_id()

    def test_settings_flag_follows_the_env_variable(self) -> None:
        base = {key: value for key, value in os.environ.items() if key != "COPYTRADE_BANKROLL_INTERNAL_ID"}
        with mock.patch.dict(os.environ, base, clear=True):
            self.assertFalse(config.load_settings("/nonexistent/.env").copytrade_bankroll_internal_id_configured)
        with mock.patch.dict(os.environ, {**base, "COPYTRADE_BANKROLL_INTERNAL_ID": "7"}, clear=True):
            loaded = config.load_settings("/nonexistent/.env")
            self.assertTrue(loaded.copytrade_bankroll_internal_id_configured)
            self.assertEqual(loaded.copytrade_bankroll_internal_id, 7)


class OptionalGuildTests(unittest.TestCase):
    def _settings(self, **overrides) -> DiscordReactionSettings:
        settings = DiscordReactionSettings(
            enabled=True,
            bot_token="x",
            user_token=None,
            guild_id=None,
            channel_id=1535374570608001065,
            admin_user_id=501525876416970764,
            destination_tipster_name="PeixeEsperto",
            sqlite_path=Path("unused.sqlite3"),
            log_level="INFO",
            queue_batch_size=5,
            retry_max_seconds=900,
            poll_interval_seconds=5,
            notify_on_success=False,
            notify_chat_id=None,
            notify_dm_on_success=True,
            bookmaker_aliases={},
            selenty_channel_id=1535375051170513049,
        )
        return replace(settings, **overrides)

    def test_guild_id_is_not_required(self) -> None:
        validate_discord_reaction_settings(self._settings())

    def test_reactions_route_by_channel_without_guild(self) -> None:
        from discord_reaction_bot import DiscordSignalClient

        client = object.__new__(DiscordSignalClient)
        client._settings = self._settings()
        self.assertEqual(client._reaction_source(999, 1535374570608001065), "peixeesperto")
        self.assertEqual(client._reaction_source(999, 1535375051170513049), "selenty")
        self.assertIsNone(client._reaction_source(999, 123))

        client._settings = self._settings(guild_id=111)
        self.assertIsNone(client._reaction_source(999, 1535374570608001065))
        self.assertEqual(client._reaction_source(111, 1535374570608001065), "peixeesperto")


class BankrollAccessCheckTests(unittest.TestCase):
    def _client(self, writer):
        from discord_reaction_bot import DiscordSignalClient

        client = object.__new__(DiscordSignalClient)
        client._base_settings = SimpleNamespace(copytrade_bankroll_id=1933734)
        client._writer = writer
        client._send_admin_dm = mock.AsyncMock()
        return client

    def test_admin_is_warned_when_bankroll_cannot_be_opened(self) -> None:
        writer = mock.Mock()
        writer.fetch_bankroll_summary.side_effect = RuntimeError("HTTP 403")
        client = self._client(writer)

        asyncio.run(client._check_bankroll_access())

        client._send_admin_dm.assert_awaited_once()
        self.assertIn("banca 1933734", client._send_admin_dm.call_args.args[0])

    def test_no_dm_when_bankroll_is_fine(self) -> None:
        writer = mock.Mock()
        writer.fetch_bankroll_summary.return_value = {}
        writer._bankroll_internal_id.return_value = 12
        client = self._client(writer)

        asyncio.run(client._check_bankroll_access())

        client._send_admin_dm.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
