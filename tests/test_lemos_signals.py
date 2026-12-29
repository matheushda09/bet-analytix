from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

import discord

from discord_config import (
    DEFAULT_LEMOS_CHANNEL_ID,
    DEFAULT_LEMOS_WEBHOOK_ID,
    DiscordReactionSettings,
    load_discord_reaction_settings,
)
from discord_database import DiscordSignalStore
from lemos_signal_parser import (
    LemosNotASignal,
    LemosSignal,
    LemosStakeUpdate,
    compute_lemos_stake,
    parse_lemos_message,
)


MESSAGES = (Path(__file__).parent / "fixtures" / "lemos_messages.txt").read_text(encoding="utf-8").split("\n=====\n")
RECEIVED = datetime(2026, 12, 27, 16, 0, tzinfo=timezone.utc)  # 27/12 13:00 BRT
BRT = ZoneInfo("America/Sao_Paulo")
GUILD = 1535347181127467109

# numero da mensagem (1..35): tipo, casa, odd, unidades, limite, multipla
EXPECTED_SIGNALS = {
    1: ("card", "Betaro", 1.55, 1.5, (100.0, "BRL"), False),
    2: ("card", "BR365", 1.55, 2.5, (50.0, "BRL"), False),
    3: ("card", "BR365", 1.5, 2.5, (50.0, "BRL"), False),
    4: ("card", "BR365", 1.5, 3.5, (50.0, "BRL"), False),
    5: ("card", "BR365", 1.5, 4.0, (50.0, "BRL"), False),
    6: ("curto", "99play", None, 3.0, (50.0, "BRL"), False),
    7: ("curto", "99play", None, 3.0, (50.0, "BRL"), False),
    8: ("curto", "99play", None, 3.0, (50.0, "BRL"), False),
    9: ("curto", "99play", None, 3.0, (50.0, "BRL"), False),
    10: ("card", "Giro Certo", 1.76, 2.0, (None, None), False),
    11: ("card", "Giro Certo", 1.81, 3.0, (None, None), False),
    13: ("card", "Giro Certo", 1.83, 3.0, (None, None), False),
    14: ("curto", "Stake", None, 3.0, (None, None), True),
    15: ("curto", "Stake", None, 1.5, (None, None), True),
    17: ("card", "Giro Certo", 1.81, 1.5, (None, None), False),
    18: ("curto", "Stake", None, 1.75, (None, None), True),
    21: ("curto", "Cloudbet", None, 3.0, (50.0, "USD"), False),
    24: ("curto", "Stake", None, 1.5, (None, None), True),
    26: ("card", "Giro Certo", 1.81, 1.5, (None, None), False),
    27: ("card", "Giro Certo", 1.85, 1.5, (None, None), True),
    28: ("card", "Giro Certo", 1.77, 3.0, (None, None), True),
    29: ("card", "Futamina", 1.83, 2.0, (None, None), False),
    30: ("card", "Giro Certo", 1.86, 1.0, (None, None), False),
    31: ("curto", "Giro Certo", None, 3.0, (None, None), False),
    32: ("curto", "Futamina", None, 3.0, (None, None), False),
    35: ("card", "BR365", 1.5, 2.0, (50.0, "BRL"), False),
}
STAKE_UPDATES = {12: (3.0, 1587000000000000011), 33: (3.0, 1587000000000000032)}
CONVERSATIONS = {16, 19, 20, 22, 23, 25, 34}


def parse(number: int, **kwargs):
    received = datetime(2026, 12, 29, 15, 0, tzinfo=timezone.utc) if number == 35 else RECEIVED
    return parse_lemos_message(MESSAGES[number - 1], received_at=received, **kwargs)


class LemosParserTests(unittest.TestCase):
    def test_every_message_is_classified(self) -> None:
        self.assertEqual(len(MESSAGES), 35)
        self.assertEqual(set(EXPECTED_SIGNALS) | set(STAKE_UPDATES) | CONVERSATIONS, set(range(1, 36)))
        for number, (kind, bookmaker, odd, units, (limit, currency), multiple) in EXPECTED_SIGNALS.items():
            with self.subTest(message=number):
                signal = parse(number)
                self.assertIsInstance(signal, LemosSignal)
                self.assertEqual(signal.kind, kind)
                self.assertEqual(signal.bookmaker, bookmaker)
                self.assertEqual(signal.odd, odd)
                self.assertEqual(signal.units, units)
                self.assertEqual((signal.limit_amount, signal.limit_currency), (limit, currency))
                self.assertEqual(signal.is_accumulator, multiple)
                self.assertTrue(signal.pick)
        for number, (total, message_id) in STAKE_UPDATES.items():
            with self.subTest(message=number):
                update = parse(number)
                self.assertIsInstance(update, LemosStakeUpdate)
                self.assertEqual((update.total_units, update.reply_to.message_id), (total, message_id))
        for number in CONVERSATIONS:
            with self.subTest(message=number):
                with self.assertRaises(LemosNotASignal):
                    parse(number)

    def test_full_card_with_date_in_closing_time(self) -> None:
        signal = parse(35)

        self.assertEqual(signal.event, "Sacramento Kings x Philadelphia 76ers")
        self.assertEqual(signal.sport, "Basquete")
        self.assertEqual(signal.pick, "Joel Embiid (PHI) mais 9,5 Reb.-Ast (incluindo Prorrogação)")
        self.assertEqual(signal.closes_at, datetime(2026, 12, 30, 0, 0, tzinfo=BRT))
        self.assertEqual(signal.admin, "Bllatz")
        self.assertEqual(signal.links, ("https://br365.xyz/sports?shareCode=MK1BJL4THNS",))
        self.assertEqual(
            signal.note().splitlines(),
            [
                "Unidades: 2u",
                "Limite: R$ 50",
                "Tipo: INDIVIDUAL",
                "Aberto até 30/12 às 00:00",
                "Sinal: Lemos · Bllatz",
                "https://br365.xyz/sports?shareCode=MK1BJL4THNS",
            ],
        )

    def test_time_only_closing_and_two_houses(self) -> None:
        signal = parse(10)
        self.assertEqual(signal.closes_at, datetime(2026, 12, 27, 20, 0, tzinfo=BRT))
        self.assertEqual(signal.bookmakers, ("Giro Certo", "Futamina"))
        self.assertEqual(len(signal.links), 2)
        late = parse_lemos_message(
            MESSAGES[1].replace("às 23:00", "às 00:30"),
            received_at=datetime(2026, 12, 28, 2, 0, tzinfo=timezone.utc),  # 27/12 23:00 BRT
        )
        self.assertEqual(late.closes_at, datetime(2026, 12, 28, 0, 30, tzinfo=BRT))

    def test_multiple_card_keeps_every_selection(self) -> None:
        signal = parse(28)
        self.assertEqual(signal.sport, "Futebol Americano")
        self.assertEqual(signal.pick, "Corridas do jogador: Bhayshul Tuten Mais de 13.5 / Dallas Cowboys vence")

    def test_short_signals(self) -> None:
        self.assertEqual(parse(6).sport, "Basquete")
        self.assertEqual(parse(32).units_text, "2u >>> 3u")
        self.assertEqual(parse(32).units, 3.0)
        city = parse(21)
        self.assertEqual(city.pick, "Manchester City ML")  # sem emoji de 4 bytes
        self.assertFalse(city.sport_detected)

    def test_stake_math_with_limit(self) -> None:
        self.assertEqual(compute_lemos_stake(2, 100.0, "1%").stake, 200.0)
        capped = compute_lemos_stake(3, 100.0, "1%", 50.0)
        self.assertEqual((capped.stake, capped.capped), (50.0, True))
        self.assertIn("limite do sinal", capped.note)


class LemosSettingsTests(unittest.TestCase):
    def test_on_by_default_with_one_percent_unit(self) -> None:
        clean = {key: value for key, value in os.environ.items() if not key.startswith("DISCORD_LEMOS")}
        with mock.patch.dict(os.environ, clean, clear=True):
            settings = load_discord_reaction_settings("/nonexistent/.env")
        self.assertEqual(settings.lemos_channel_id, DEFAULT_LEMOS_CHANNEL_ID)
        self.assertEqual(settings.lemos_webhook_ids, (DEFAULT_LEMOS_WEBHOOK_ID,))
        self.assertEqual((settings.lemos_tipster_name, settings.lemos_unit_percent, settings.lemos_unit_brl), ("Lemos", 1.0, None))
        with mock.patch.dict(os.environ, {**clean, "DISCORD_LEMOS_UNIT_BRL": "R$ 25,00", "DISCORD_LEMOS_CHANNEL_ID": "off"}, clear=True):
            custom = load_discord_reaction_settings("/nonexistent/.env")
        self.assertEqual((custom.lemos_unit_brl, custom.lemos_channel_id), (25.0, None))


class LemosReactionFlowTests(unittest.TestCase):
    def _client(self, tmp: str):
        from discord_reaction_bot import DiscordSignalClient

        settings = DiscordReactionSettings(
            enabled=True,
            bot_token="x",
            user_token=None,
            guild_id=GUILD,
            channel_id=1535374570608001065,
            admin_user_id=42,
            destination_tipster_name="PeixeEsperto",
            sqlite_path=Path(tmp) / "db.sqlite3",
            log_level="INFO",
            queue_batch_size=5,
            retry_max_seconds=900,
            poll_interval_seconds=5,
            notify_on_success=False,
            notify_chat_id=None,
            notify_dm_on_success=True,
            bookmaker_aliases={},
            stake_bankroll=10000.0,
            lemos_channel_id=DEFAULT_LEMOS_CHANNEL_ID,
            lemos_webhook_ids=(DEFAULT_LEMOS_WEBHOOK_ID,),
        )
        store = DiscordSignalStore(settings.sqlite_path)
        store.initialize()
        client = object.__new__(DiscordSignalClient)
        client._settings = settings
        client._base_settings = SimpleNamespace(timezone="America/Sao_Paulo", backoff_initial_seconds=1)
        client._store = store
        client._writer = mock.Mock()
        client._alerter = None
        client._notifier = None
        client._dm_notes = {}
        client._bankroll_capital_cache = None
        client._sports_event_settings = None
        client._sports_event_service = None
        client._usd_brl_rate_provider = mock.Mock()
        client._usd_brl_rate_provider.get_rate.return_value = 5.0
        client._send_admin_dm = mock.AsyncMock()
        client._send_admin_dm_message = mock.AsyncMock(return_value=SimpleNamespace(id=7001))
        client._safe_dm_reply = mock.AsyncMock()
        client.process_due_jobs_once = mock.AsyncMock()
        return client, store

    def _message(self, number: int, message_id: int = 999, author_id: int = DEFAULT_LEMOS_WEBHOOK_ID):
        created = datetime(2026, 12, 29, 15, 0, tzinfo=timezone.utc) if number == 35 else RECEIVED
        return SimpleNamespace(
            id=message_id,
            content=MESSAGES[number - 1],
            embeds=[],
            webhook_id=author_id,
            author=SimpleNamespace(id=author_id),
            created_at=created,
            jump_url=f"https://discord.com/channels/{GUILD}/{DEFAULT_LEMOS_CHANNEL_ID}/{message_id}",
        )

    def _react(self, client, message) -> None:
        channel = mock.Mock(spec=discord.TextChannel)
        channel.fetch_message = mock.AsyncMock(return_value=message)
        client.get_channel = mock.Mock(return_value=channel)
        asyncio.run(client._process_thumb_message(GUILD, DEFAULT_LEMOS_CHANNEL_ID, message.id, 42, False, "lemos"))

    def _job(self, store, message_id: int = 999):
        return store.get_job_by_message(GUILD, DEFAULT_LEMOS_CHANNEL_ID, message_id)

    def test_routes_lemos_channel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client, _ = self._client(tmp)
            self.assertEqual(client._reaction_source(GUILD, DEFAULT_LEMOS_CHANNEL_ID), "lemos")

    def test_full_card_is_planilhado_with_units_and_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client, store = self._client(tmp)
            self._react(client, self._message(35))

            job = self._job(store)
            payload = json.loads(job["payload_json"])
            self.assertEqual(payload["tipster"], "Lemos")
            self.assertEqual(payload["bookmaker"], "BR365")
            self.assertEqual(payload["sport"], "Basquete")
            self.assertEqual(payload["odd"], 1.5)
            self.assertEqual(payload["stake"], 50.0)  # 2u x R$100 = R$200 -> limite R$50
            self.assertEqual(payload["event_datetime"], "2026-12-30T00:00:00")
            self.assertEqual(
                payload["pick"],
                "Sacramento Kings x Philadelphia 76ers: Joel Embiid (PHI) mais 9,5 Reb.-Ast (incluindo Prorrogação)",
            )
            self.assertTrue(payload["extra_note"].startswith("Unidades: 2u\nLimite: R$ 50"))
            self.assertFalse(payload["is_accumulator"])
            self.assertEqual(job["source_tipster_name"], "Lemos · Bllatz")
            notes = client._dm_notes[int(job["source_bet_id"])]
            self.assertTrue(any("2u × R$100,00" in note and "limite do sinal R$50,00 = R$50,00" in note for note in notes), notes)
            client.process_due_jobs_once.assert_awaited_once()

    def test_card_without_limit_and_multiple_card(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client, store = self._client(tmp)
            self._react(client, self._message(10))
            self.assertEqual(json.loads(self._job(store)["payload_json"])["stake"], 200.0)

            self._react(client, self._message(28, message_id=1000))
            payload = json.loads(self._job(store, 1000)["payload_json"])
            self.assertTrue(payload["is_accumulator"])
            self.assertEqual(payload["odd"], 1.77)
            self.assertEqual(payload["sport"], "Futebol Americano")

    def test_short_signal_asks_odd_and_planilha_after_reply(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client, store = self._client(tmp)
            self._react(client, self._message(6))

            self.assertIsNone(self._job(store))
            client._send_admin_dm_message.assert_awaited_once()
            self.assertIn("Responda a esta mensagem com a odd", client._send_admin_dm_message.call_args.args[0])
            prompt = store.get_lemos_odd_prompt(7001)
            self.assertIsNotNone(prompt)

            reply = SimpleNamespace(content="@1,72")
            channel = mock.Mock(spec=discord.TextChannel)
            channel.fetch_message = mock.AsyncMock(return_value=self._message(6))
            client.get_channel = mock.Mock(return_value=channel)
            asyncio.run(client._handle_lemos_odd_reply(reply, prompt))

            payload = json.loads(self._job(store)["payload_json"])
            self.assertEqual(payload["odd"], 1.72)
            self.assertEqual(payload["bookmaker"], "99play")
            self.assertEqual(payload["stake"], 50.0)  # 3u = R$300 -> limite 50
            self.assertIn("Odd informada na DM", payload["extra_note"])
            self.assertIsNotNone(store.get_lemos_odd_prompt(7001)["answered_at_ts"])

    def test_dollar_limit_uses_exchange_rate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client, store = self._client(tmp)
            self._react(client, self._message(21))
            prompt = store.get_lemos_odd_prompt(7001)
            channel = mock.Mock(spec=discord.TextChannel)
            channel.fetch_message = mock.AsyncMock(return_value=self._message(21))
            client.get_channel = mock.Mock(return_value=channel)
            asyncio.run(client._handle_lemos_odd_reply(SimpleNamespace(content="1.95"), prompt))

            payload = json.loads(self._job(store)["payload_json"])
            self.assertEqual(payload["stake"], 250.0)  # 3u = R$300 -> US$50 x 5,00 = R$250
            self.assertEqual(payload["bookmaker"], "Cloudbet")

    def test_totalizando_reply_updates_planilhada_bet(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client, store = self._client(tmp)
            original_id = 1587000000000000011
            self._react(client, self._message(11, message_id=original_id))
            job = self._job(store, original_id)
            store.mark_job_success(int(job["id"]), 555, [{"id": 555}])

            self._react(client, self._message(12, message_id=2000))

            client._writer.update_bet_stake.assert_called_once_with(555, 300.0)
            self.assertIsNone(self._job(store, 2000))

    def test_totalizando_without_planilhada_signal_warns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client, store = self._client(tmp)
            self._react(client, self._message(12, message_id=2000))
            client._writer.update_bet_stake.assert_not_called()
            self.assertIn("ainda não foi planilhado", client._send_admin_dm.call_args.args[0])

    def test_conversation_and_other_authors_are_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client, store = self._client(tmp)
            self._react(client, self._message(23))
            self._react(client, self._message(35, message_id=1001, author_id=12345))

            self.assertIsNone(self._job(store))
            self.assertIsNone(self._job(store, 1001))
            client._send_admin_dm.assert_not_awaited()
            client._send_admin_dm_message.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
