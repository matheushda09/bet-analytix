from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

import discord

from discord_config import (
    DEFAULT_SELENTY_CHANNEL_ID,
    DEFAULT_STAKE_LIMITS,
    DEFAULT_SELENTY_WEBHOOK_ID,
    DiscordReactionSettings,
    load_discord_reaction_settings,
)
from discord_database import DiscordSignalStore
from discord_signal_policy import StakeLimitRule, matching_stake_limit
from ev_report import build_ev_stats
from message_parser import ParsedTelegramTip
from selenty_signal_parser import (
    SelentySignalParseError,
    is_selenty_signal,
    message_text_from_parts,
    parse_selenty_signal,
    plan_stake_percent,
    stake_from_percent,
)


FIXTURE = Path(__file__).parent / "fixtures" / "selenty_signals.txt"
MESSAGES = FIXTURE.read_text(encoding="utf-8").split("\n=====\n")
RECEIVED = datetime(2026, 12, 18, 22, 0, tzinfo=timezone.utc)  # 19:00 BRT
BRT = ZoneInfo("America/Sao_Paulo")


KELLY_OPTION_MESSAGES = (
    (Path(__file__).parent / "fixtures" / "selenty_signals_kelly_option.txt").read_text(encoding="utf-8").split("\n=====\n")
)


def parse(number: int, **kwargs):
    return parse_selenty_signal(MESSAGES[number - 1], received_at=RECEIVED, **kwargs)


class AllExampleMessagesTests(unittest.TestCase):
    def test_every_example_message_is_read(self) -> None:
        self.assertEqual(len(MESSAGES), 62)
        for number, text in enumerate(MESSAGES, 1):
            with self.subTest(message=number):
                signal = parse_selenty_signal(text, received_at=RECEIVED)
                self.assertTrue(signal.bookmaker)
                self.assertIn(" x ", signal.event)
                self.assertTrue(signal.selection)
                self.assertGreater(signal.odd, 1)
                self.assertIsNotNone(signal.event_datetime)
                self.assertTrue(signal.grade)
                self.assertTrue(signal.note().startswith("Odd justa: "))
                self.assertTrue(is_selenty_signal(text))


class SignalWithSuggestedStakeTests(unittest.TestCase):
    def test_full_signal_with_stake_fair_odd_and_reference_block(self) -> None:
        signal = parse(1)

        self.assertEqual(signal.bookmaker, "Duelbits")
        self.assertEqual(signal.profile, "Pesquisa direta")
        self.assertEqual(signal.status, "ATUALIZADO")
        self.assertEqual(signal.sport, "Futebol")
        self.assertEqual(signal.event, "Energie Cottbus x Holstein Kiel")
        self.assertEqual(signal.pick, "under 9.5 - Total corners")
        self.assertEqual(signal.odd, 2.49)
        self.assertEqual(signal.fair_odd, 2.41)
        self.assertEqual(signal.ev_label, "EV estimado")
        self.assertEqual(signal.ev_percent, 3.4)
        self.assertEqual(signal.stake_label, "Stake sugerida (¼ Kelly)")
        self.assertEqual(signal.stake_percent, 0.6)
        self.assertEqual(signal.profiles, "Pesquisa direta · Pesquisa ampliada · Exploratório")
        self.assertEqual(
            signal.reference_lines,
            (
                "✅ Pinnacle 2,41 · direta · multiplicativo · há 3 min",
                "▫️ ON Sharp: evento não casado",
                "⚖️ Justa usada: 2,41 — Pinnacle direta (1ª na ordem)",
            ),
        )
        self.assertEqual(signal.grade, "Pinnacle · Grau B · Direta")
        self.assertEqual(signal.event_datetime, datetime(2026, 12, 18, 14, 30, tzinfo=BRT))
        self.assertEqual(signal.source_name, "SelentyAPP · Pesquisa direta")

    def test_note_keeps_fair_odd_ev_stake_and_whole_reference_block(self) -> None:
        note = parse(1).note()

        self.assertEqual(
            note.splitlines()[:7],
            [
                "Odd justa: 2.41",
                "EV estimado: +3,4% (era +5,2%)",
                "Stake sugerida (¼ Kelly): 0,6% da banca",
                "Odd justa por referência:",
                "✅ Pinnacle 2,41 · direta · multiplicativo · há 3 min",
                "▫️ ON Sharp: evento não casado",
                "⚖️ Justa usada: 2,41 — Pinnacle direta (1ª na ordem)",
            ],
        )
        self.assertIn("Referência: Pinnacle · Grau B · Direta", note)
        self.assertIn("Sinal: SelentyAPP · Duelbits · Pesquisa direta", note)
        # Sem emojis de 4 bytes (🟡, 🔎...) para nao quebrar a API.
        self.assertTrue(all(ord(char) <= 0xFFFF for char in note))

    def test_divergence_warning_stays_in_reference_block(self) -> None:
        signal = parse(39)

        self.assertEqual(signal.status, "REATIVADA")
        self.assertEqual(signal.odd, 3.40)
        self.assertEqual(signal.odd_previous, 3.50)
        self.assertEqual(signal.reference_lines[-1], "⚠️ Pinnacle × ON Sharp divergem 1,6 p.p.")
        self.assertEqual(signal.footer_warnings, ("mesma aposta em +1 casa(s)",))
        self.assertEqual(signal.pick, "Draw - 1x2")

    def test_calculated_reference_and_time_only_hockey(self) -> None:
        signal = parse(12)

        self.assertEqual(signal.sport, "Hóquei no Gelo")
        self.assertEqual(signal.pick, "Roope Hintz — 2+ - Chutes a Gol (incluindo Prorrogação)")
        self.assertEqual(signal.link, "https://sports.multiplas.dev/sports/event/18433076")
        self.assertEqual(signal.event_datetime, datetime(2026, 12, 18, 22, 0, tzinfo=BRT))
        self.assertEqual(signal.footer_warnings, ("+1 no mesmo evento",))
        self.assertEqual(len(parse(30).reference_lines), 2)


class CommissionBoostAndIndicativeTests(unittest.TestCase):
    def test_commission_bookmaker_uses_net_odd(self) -> None:
        signal = parse(2)

        self.assertEqual(signal.bookmaker, "Bet25")
        self.assertEqual(signal.bookmaker_display, "Bet25 (bet25.com, Zero Margin)")
        self.assertEqual(signal.odd, 1.359)
        self.assertEqual(signal.odd_gross, 1.43)
        self.assertEqual(signal.commission_percent, 5.0)
        self.assertEqual(signal.ev_label, "EV líquido")
        self.assertEqual(signal.ev_percent, 6.8)
        self.assertEqual(signal.ev_gross_percent, 12.4)
        self.assertEqual(signal.stake_percent, 4.7)
        note = signal.note()
        self.assertIn("EV líquido: +6,8% · bruto +12,4%", note)
        self.assertIn("Odd: bruta 1,43 · líquida 1,359 (comissão 5%)", note)
        self.assertIn("Planilhada com a odd líquida.", note)

    def test_boosted_odd_keeps_odd_without_boost(self) -> None:
        signal = parse(16)

        self.assertEqual(signal.profile, "Superodds e promoções")
        self.assertEqual(signal.odd, 1.50)
        self.assertEqual(signal.odd_without_boost, 1.27)
        self.assertIn("Odd: 1,50 · sem turbo: 1,27", signal.note())

    def test_indicative_signal_has_no_monetary_ev(self) -> None:
        signal = parse(9)

        self.assertTrue(signal.indicative)
        self.assertEqual(signal.ev_percent, 0.5)
        self.assertIsNone(signal.monetary_ev_percent)
        self.assertEqual(signal.odd, 2.897)
        self.assertEqual(signal.odd_previous, 3.10)
        self.assertEqual(signal.status, "FORA DOS FILTROS")
        self.assertEqual(parse(38).ev_percent, -3.1)

    def test_signal_without_reference(self) -> None:
        signal = parse(3)

        self.assertEqual(signal.status, "ENCERRADA")
        self.assertIsNone(signal.fair_odd)
        self.assertIsNone(signal.ev_percent)
        self.assertTrue(signal.started)
        self.assertEqual(signal.grade, "sem referência · Grau — · Sem preço L6")
        self.assertEqual(signal.note().splitlines()[0], "Odd justa: — (sem referência)")

    def test_statuses_and_versus_normalization(self) -> None:
        self.assertEqual(parse(8).status, "RETIRADA")
        self.assertEqual(parse(8).footer_warnings, ("retirada",))
        self.assertEqual(parse(17).event, "Deportivo Madryun x Colon Santa Fé")
        self.assertEqual(parse(17).pick, "Total e ambas equipes marcam: Mais de 2,5 e sim")
        self.assertIsNone(parse(17).market)
        self.assertEqual(parse(4).bookmaker, "Duelbits")  # linha "SelentyAPP — 6:37 PM" ignorada


class KellyOptionAndCalibratedEdgeTests(unittest.TestCase):
    """Formato com "opção ½ Kelly" na stake e o campo "📐 Edge calibrado"."""

    def test_quarter_kelly_is_read_and_half_kelly_option_ignored(self) -> None:
        expected = (
            (None, 5.1),
            (0.4, 2.1),
            (0.8, 3.2),
            (0.6, 2.5),
            (0.9, 3.8),
            (0.5, 2.1),
        )
        self.assertEqual(len(KELLY_OPTION_MESSAGES), len(expected))
        for number, (text, (stake, edge)) in enumerate(zip(KELLY_OPTION_MESSAGES, expected), 1):
            with self.subTest(message=number):
                signal = parse_selenty_signal(text, received_at=RECEIVED)
                self.assertEqual(signal.stake_percent, stake)
                self.assertEqual(signal.edge_percent, edge)
                self.assertEqual(signal.edge_label, "Edge calibrado")
                plan = plan_stake_percent(signal)
                if stake is not None:
                    self.assertEqual((plan.percent, plan.origin), (stake, "sinal"))

    def test_signal_ev_is_kept_and_edge_goes_to_the_note(self) -> None:
        signal = parse_selenty_signal(KELLY_OPTION_MESSAGES[2], received_at=RECEIVED)

        self.assertEqual(signal.ev_label, "EV líquido")
        self.assertEqual(signal.ev_percent, 10.1)
        self.assertEqual(
            signal.note().splitlines()[:4],
            [
                "Odd justa: 1.78",
                "EV líquido: +10,1% · bruto +15,9%",
                "Edge calibrado: +3,2%",
                "Stake sugerida (¼ Kelly): 0,8% da banca · opção ½ Kelly: 1,6%",
            ],
        )

    def test_bot_kelly_uses_calibrated_edge_when_signal_has_no_stake(self) -> None:
        plan = plan_stake_percent(parse_selenty_signal(KELLY_OPTION_MESSAGES[0], received_at=RECEIVED))

        # edge calibrado +5,1% ÷ (6,47 − 1) ÷ 4 = 0,23% (com o EV mostrado daria 0,4%)
        self.assertEqual((plan.percent, plan.origin), (0.2, "kelly"))
        self.assertIn("edge calibrado +5,1%", plan.description)


class FormatChangesTests(unittest.TestCase):
    def test_new_reference_house_is_kept(self) -> None:
        text = MESSAGES[0].replace(
            "▫️ ON Sharp: evento não casado",
            "▫️ ON Sharp: evento não casado\n✅ Betfair Exchange 2,40 · direta · há 1 min",
        )
        signal = parse_selenty_signal(text, received_at=RECEIVED)

        self.assertEqual(len(signal.reference_lines), 4)
        self.assertIn("✅ Betfair Exchange 2,40 · direta · há 1 min", signal.note())
        self.assertEqual(signal.fair_odd, 2.41)

    def test_values_on_the_same_line_and_markdown(self) -> None:
        text = (
            "**Duelbits · Pesquisa direta**\n"
            "**ATUALIZADO · ⚽ Energie Cottbus vs Holstein Kiel**\n"
            "🎯 **under 9.5**\n"
            "> Total corners\n"
            "💵 **Odd:** 2,49\n"
            "⚖️ Odd justa: 2,41\n"
            "📈 EV estimado: +3,4%\n"
            "🏦 Stake sugerida (¼ Kelly): 0,6% da banca\n"
            "📊 Limite: R$ 500\n"
            "-# ⏰ 18/12 14:30 BRT · Δt <1s"
        )
        signal = parse_selenty_signal(text, received_at=RECEIVED)

        self.assertEqual(signal.event, "Energie Cottbus x Holstein Kiel")
        self.assertEqual(signal.pick, "under 9.5 - Total corners")
        self.assertEqual(signal.odd, 2.49)
        self.assertEqual(signal.fair_odd, 2.41)
        self.assertEqual(signal.ev_percent, 3.4)
        self.assertEqual(signal.stake_percent, 0.6)
        self.assertEqual(signal.extra_lines, ("📊 Limite: R$ 500",))
        self.assertEqual(signal.event_datetime, datetime(2026, 12, 18, 14, 30, tzinfo=BRT))

    def test_pick_without_target_emoji_and_team_named_odd(self) -> None:
        text = (
            "Stake.com · Exploratório\n"
            "⚽ Odd x Brann\n"
            "Odd\n"
            "1x2\n"
            "💰 Odd\n"
            "2,10\n"
            "⚖️ Odd justa\n"
            "2,00\n"
            "📈 EV estimado\n"
            "+5,0%\n"
            "⏰ 19/12 13:00 BRT"
        )
        signal = parse_selenty_signal(text, received_at=RECEIVED)

        self.assertEqual(signal.bookmaker, "Stake.com")
        self.assertEqual(signal.event, "Odd x Brann")
        self.assertEqual(signal.pick, "Odd - 1x2")
        self.assertEqual(signal.odd, 2.10)

    def test_embed_message_is_read_like_copied_text(self) -> None:
        embed = SimpleNamespace(
            author=SimpleNamespace(name="99play · Pesquisa direta"),
            title="ENCERRADA · 🏀 Flamengo RJ x CA Paulistano SP",
            url="https://sports.multiplas.dev/sports/event/18689866",
            description="🎯 Menos de 79,5\n1º tempo - total",
            fields=[
                SimpleNamespace(name="💰 Odd", value="1,80"),
                SimpleNamespace(name="⚖️ Odd justa", value="1,85"),
                SimpleNamespace(name="📈 EV estimado", value="-2,7%"),
                SimpleNamespace(name="🟡 Pinnacle +1 · Grau B · Direta", value="\u200b"),
            ],
            footer=SimpleNamespace(text="⏰ 20:00 BRT (iniciado) · Δt 47s"),
        )
        text = message_text_from_parts("", [embed])
        signal = parse_selenty_signal(text, received_at=RECEIVED)

        self.assertEqual(signal.event, "Flamengo RJ x CA Paulistano SP")
        self.assertEqual(signal.status, "ENCERRADA")
        self.assertEqual(signal.link, "https://sports.multiplas.dev/sports/event/18689866")
        self.assertEqual(signal.ev_percent, -2.7)
        self.assertTrue(signal.started)
        self.assertEqual(signal.grade, "Pinnacle +1 · Grau B · Direta")

    def test_non_signal_messages_are_rejected(self) -> None:
        for text in ("", "bom dia pessoal", "Duelbits · Pesquisa direta\n⚽ A x B\n🎯 over 2.5"):
            with self.subTest(text=text):
                with self.assertRaises(SelentySignalParseError):
                    parse_selenty_signal(text, received_at=RECEIVED)

    def test_year_rolls_over_and_time_only_uses_message_day(self) -> None:
        text = MESSAGES[0].replace("18/12 14:30", "01/01 10:00")
        new_year = parse_selenty_signal(text, received_at=datetime(2026, 12, 31, 23, 0, tzinfo=timezone.utc))
        self.assertEqual(new_year.event_datetime, datetime(2027, 1, 1, 10, 0, tzinfo=BRT))

        late = parse_selenty_signal(
            MESSAGES[11].replace("22:00 BRT", "00:30 BRT"),
            received_at=datetime(2026, 12, 19, 2, 0, tzinfo=timezone.utc),  # 18/12 23:00 BRT
        )
        self.assertEqual(late.event_datetime, datetime(2026, 12, 19, 0, 30, tzinfo=BRT))


class StakePlanTests(unittest.TestCase):
    def test_suggested_stake_wins(self) -> None:
        plan = plan_stake_percent(parse(1))
        self.assertEqual((plan.percent, plan.origin), (0.6, "sinal"))
        self.assertEqual(stake_from_percent(plan.percent, 2000.0), 12.0)

    def test_quarter_kelly_when_signal_has_positive_ev_without_stake(self) -> None:
        plan = plan_stake_percent(parse(4))  # EV +6,6% @4,75 -> 0,44% -> 0,4%
        self.assertEqual((plan.percent, plan.origin), (0.4, "kelly"))

        capped = plan_stake_percent(parse(16))  # superodd EV +10% @1,50 -> 5%
        self.assertEqual((capped.percent, capped.origin), (1.0, "kelly"))

    def test_fallback_for_negative_indicative_or_missing_ev(self) -> None:
        for number in (3, 6, 9, 17):
            with self.subTest(message=number):
                plan = plan_stake_percent(parse(number), fallback_percent=0.3)
                self.assertEqual((plan.percent, plan.origin), (0.3, "padrao"))


class EvReportCompatibilityTests(unittest.TestCase):
    def test_ev_report_reads_fair_odd_from_note(self) -> None:
        signal = parse(2)
        payload = {"stake": 94.0, "odd": signal.odd, "extra_note": signal.note()}
        row = {
            "payload_json": json.dumps(payload),
            "raw_message": signal.raw_text,
            "source_tipster_name": signal.source_name,
            "bet_state": None,
            "bet_profit_cents": None,
        }
        stats = build_ev_stats([row])

        item = stats["selentyapp · exploratório"]
        self.assertEqual(item.without_fair_odd, 0)
        self.assertAlmostEqual(item.expected_profit, 94.0 * (1.359 / 1.27 - 1), places=4)


class SelentySettingsTests(unittest.TestCase):
    def _load(self, **env: str) -> DiscordReactionSettings:
        keys = [
            "DISCORD_SELENTY_CHANNEL_ID",
            "DISCORD_SELENTY_WEBHOOK_IDS",
            "DISCORD_SELENTY_TIPSTER_NAME",
            "DISCORD_SELENTY_GUILD_ID",
            "DISCORD_STAKE_BANKROLL",
            "DISCORD_STAKE_BANKROLL_BY_BOOKMAKER_JSON",
            "DISCORD_STAKE_LIMITS_JSON",
        ]
        clean = {key: value for key, value in os.environ.items() if key not in keys}
        clean.update(env)
        with mock.patch.dict(os.environ, clean, clear=True):
            return load_discord_reaction_settings(env_path="/nonexistent/.env")

    def test_enabled_by_default_for_every_profile(self) -> None:
        settings = self._load()
        self.assertEqual(settings.selenty_channel_id, DEFAULT_SELENTY_CHANNEL_ID)
        self.assertEqual(settings.selenty_webhook_ids, (DEFAULT_SELENTY_WEBHOOK_ID,))
        self.assertEqual(settings.selenty_tipster_name, "Selenty")

    def test_fixed_bankroll_defaults_to_ten_thousand(self) -> None:
        self.assertEqual(self._load().stake_bankroll, 10000.0)
        self.assertEqual(self._load(DISCORD_STAKE_BANKROLL="R$ 25.000,00").stake_bankroll, 25000.0)
        self.assertEqual(self._load(DISCORD_STAKE_BANKROLL="10.000").stake_bankroll, 10000.0)
        self.assertIsNone(self._load(DISCORD_STAKE_BANKROLL="atual").stake_bankroll)

    def test_bet25_has_its_own_bankroll_by_default(self) -> None:
        self.assertEqual(self._load().stake_bankroll_by_bookmaker, {"Bet25": 1000.0})
        self.assertEqual(
            self._load(DISCORD_STAKE_BANKROLL_BY_BOOKMAKER_JSON='{"Bet25": "2.000", "Stake": 500}').stake_bankroll_by_bookmaker,
            {"Bet25": 2000.0, "Stake": 500.0},
        )
        self.assertEqual(self._load(DISCORD_STAKE_BANKROLL_BY_BOOKMAKER_JSON="{}").stake_bankroll_by_bookmaker, {})

    def test_99play_superodd_limit_is_on_by_default(self) -> None:
        self.assertEqual(
            self._load().stake_limits,
            (StakeLimitRule(bookmaker="99play", limit=50.0, odd_min=1.5, odd_max=1.8, superodd_only=True),),
        )
        custom = self._load(
            DISCORD_STAKE_LIMITS_JSON='[{"casa": "Stake", "limite": "30", "odd_max": 2}]'
        ).stake_limits
        self.assertEqual(custom, (StakeLimitRule(bookmaker="Stake", limit=30.0, odd_max=2.0),))
        self.assertEqual(self._load(DISCORD_STAKE_LIMITS_JSON="[]").stake_limits, ())

    def test_can_be_disabled_or_opened_to_any_author(self) -> None:
        self.assertIsNone(self._load(DISCORD_SELENTY_CHANNEL_ID="off").selenty_channel_id)
        self.assertEqual(self._load(DISCORD_SELENTY_WEBHOOK_IDS="*").selenty_webhook_ids, ())
        self.assertEqual(self._load(DISCORD_SELENTY_WEBHOOK_IDS="1, 2").selenty_webhook_ids, (1, 2))


class StakeLimitRuleTests(unittest.TestCase):
    def test_99play_superodd_between_1_5_and_1_8(self) -> None:
        rules = DEFAULT_STAKE_LIMITS
        for odd, superodd, bookmaker, expected in (
            (1.50, True, "99play", 50.0),
            (1.80, True, "99Play", 50.0),
            (1.65, True, "99 play", 50.0),
            (1.49, True, "99play", None),
            (1.81, True, "99play", None),
            (1.60, False, "99play", None),
            (1.60, True, "Stake", None),
        ):
            with self.subTest(odd=odd, superodd=superodd, bookmaker=bookmaker):
                rule = matching_stake_limit(rules, (bookmaker,), odd, superodd)
                self.assertEqual(rule.limit if rule else None, expected)
        self.assertEqual(rules[0].describe(), "superodd 99play, odd 1,5–1,8")


class ResultSyncExclusionTests(unittest.TestCase):
    def test_selenty_jobs_are_not_sent_to_peixeesperto_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = DiscordSignalStore(Path(tmp) / "db.sqlite3")
            store.initialize()
            for channel_id, message_id in ((10, 1), (DEFAULT_SELENTY_CHANNEL_ID, 2)):
                tip = ParsedTelegramTip(
                    tipster="PeixeEsperto",
                    event_datetime=datetime(2026, 12, 18, 14, 30),
                    sport="Futebol",
                    league=None,
                    pick="A x B: over",
                    odd=2.0,
                    stake=10.0,
                    bookmaker="Duelbits",
                    source_bet_id=message_id,
                    event="A x B",
                )
                store.enqueue_signal(1, channel_id, message_id, 5, 6, tip, "raw")
                job = store.get_job_by_message(1, channel_id, message_id)
                store.mark_job_success(int(job["id"]), 100 + message_id, [{"id": 100 + message_id}])

            everything = store.get_pending_bets_for_result_sync()
            only_peixe = store.get_pending_bets_for_result_sync(exclude_channel_ids=(DEFAULT_SELENTY_CHANNEL_ID,))

        self.assertEqual(len(everything), 2)
        self.assertEqual([row["channel_id"] for row in only_peixe], ["10"])


class WriterSportSynonymTests(unittest.TestCase):
    def test_hockey_maps_to_configured_name(self) -> None:
        from bet_analytix_writer import BetAnalytixWriter

        writer = object.__new__(BetAnalytixWriter)
        writer._settings = SimpleNamespace(sport_names={1: "Futebol", 3: "Basquete", 17: "Hockey"})

        self.assertEqual(writer._resolve_sport_id("Hóquei no Gelo"), 17)
        self.assertEqual(writer._resolve_sport_id("Basquete"), 3)
        self.assertEqual(writer._resolve_sport_id("Críquete"), 22)  # fora da lista: "Outro esporte"


class SelentyReactionFlowTests(unittest.TestCase):
    PEIXE_GUILD = 111
    PEIXE_CHANNEL = 222
    SELENTY_GUILD = 333

    def _client(self, tmp: str, **settings_overrides):
        from discord_reaction_bot import DiscordSignalClient

        settings = DiscordReactionSettings(
            enabled=True,
            bot_token="x",
            user_token=None,
            guild_id=self.PEIXE_GUILD,
            channel_id=self.PEIXE_CHANNEL,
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
            selenty_channel_id=DEFAULT_SELENTY_CHANNEL_ID,
            selenty_webhook_ids=(DEFAULT_SELENTY_WEBHOOK_ID,),
        )
        settings = replace(settings, **settings_overrides)
        store = DiscordSignalStore(settings.sqlite_path)
        store.initialize()

        client = object.__new__(DiscordSignalClient)
        client._settings = settings
        client._base_settings = SimpleNamespace(timezone="America/Sao_Paulo", backoff_initial_seconds=1)
        client._store = store
        client._writer = mock.Mock()
        client._writer.fetch_bankroll_summary.return_value = {"stats_global": {"global": {"currentCapital": 2000.0}}}
        client._alerter = None
        client._notifier = None
        client._dm_notes = {}
        client._bankroll_capital_cache = None
        client._sports_event_settings = None
        client._sports_event_service = None
        client._send_admin_dm = mock.AsyncMock()
        client.process_due_jobs_once = mock.AsyncMock()
        return client, store

    def _message(self, text: str, author_id: int = DEFAULT_SELENTY_WEBHOOK_ID):
        return SimpleNamespace(
            id=999,
            content=text,
            embeds=[],
            webhook_id=author_id,
            author=SimpleNamespace(id=author_id),
            created_at=datetime(2026, 12, 18, 17, 40, tzinfo=timezone.utc),
            jump_url="https://discord.com/channels/333/1/999",
        )

    def _react(self, client, message) -> None:
        channel = mock.Mock(spec=discord.TextChannel)
        channel.fetch_message = mock.AsyncMock(return_value=message)
        client.get_channel = mock.Mock(return_value=channel)
        asyncio.run(
            client._process_thumb_message(
                self.SELENTY_GUILD,
                DEFAULT_SELENTY_CHANNEL_ID,
                999,
                42,
                False,
                "selenty",
            )
        )

    def test_routes_reaction_by_channel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client, _ = self._client(tmp)
            self.assertEqual(client._reaction_source(self.PEIXE_GUILD, self.PEIXE_CHANNEL), "peixeesperto")
            self.assertEqual(client._reaction_source(self.SELENTY_GUILD, DEFAULT_SELENTY_CHANNEL_ID), "selenty")
            self.assertIsNone(client._reaction_source(self.SELENTY_GUILD, 12345))

            disabled, _ = self._client(tmp, selenty_channel_id=None)
            self.assertIsNone(disabled._reaction_source(self.SELENTY_GUILD, DEFAULT_SELENTY_CHANNEL_ID))

    def test_thumbs_up_enqueues_bet_with_bankroll_stake_and_full_note(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client, store = self._client(tmp)
            self._react(client, self._message(MESSAGES[1]))

            job = store.get_job_by_message(self.SELENTY_GUILD, DEFAULT_SELENTY_CHANNEL_ID, 999)
            self.assertIsNotNone(job)
            payload = json.loads(job["payload_json"])
            self.assertEqual(payload["tipster"], "Selenty")
            self.assertEqual(payload["bookmaker"], "Bet25")
            self.assertEqual(payload["sport"], "Basquete")
            self.assertEqual(payload["odd"], 1.359)
            self.assertEqual(payload["stake"], 94.0)  # 4,7% de R$2.000
            self.assertEqual(payload["pick"], "KK Borac Banja Luka x Drina Zvornik: KK Borac Banja Luka - Vencedor (incl. prorrogação)")
            self.assertEqual(payload["event_datetime"], "2026-12-18T13:00:00")
            self.assertTrue(payload["extra_note"].startswith("Odd justa: 1.27\nEV líquido: +6,8%"))
            self.assertIn("✅ ON Sharp 1,27 · direta · margem fixa · há 4 min", payload["extra_note"])
            self.assertEqual(job["source_tipster_name"], "SelentyAPP · Exploratório")
            self.assertEqual(job["source_bookmaker_name"], "Bet25 (bet25.com, Zero Margin)")

            notes = client._dm_notes[int(job["source_bet_id"])]
            self.assertTrue(any("4,7% da banca" in note and "R$94,00" in note for note in notes))
            self.assertTrue(any("odd líquida 1,359 (bruta 1,43)" in note for note in notes))
            client.process_due_jobs_once.assert_awaited_once()
            client._send_admin_dm.assert_not_awaited()

    def test_fixed_bankroll_is_used_instead_of_current_capital(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client, store = self._client(tmp, stake_bankroll=10000.0)
            self._react(client, self._message(MESSAGES[1]))  # 4,7% sugerida

            job = store.get_job_by_message(self.SELENTY_GUILD, DEFAULT_SELENTY_CHANNEL_ID, 999)
            self.assertEqual(json.loads(job["payload_json"])["stake"], 470.0)
            notes = client._dm_notes[int(job["source_bet_id"])]
            self.assertTrue(any("× banca fixa R$10.000,00 = R$470,00" in note for note in notes))
            client._writer.fetch_bankroll_summary.assert_not_called()

    def test_bookmaker_bankroll_overrides_fixed_bankroll(self) -> None:
        cases = (
            (MESSAGES[1], 47.0, "× banca Bet25 R$1.000,00 = R$47,00"),  # Bet25, 4,7%
            (MESSAGES[0], 60.0, "× banca fixa R$10.000,00 = R$60,00"),  # Duelbits, 0,6%
        )
        for text, expected_stake, expected_note in cases:
            with self.subTest(stake=expected_stake), tempfile.TemporaryDirectory() as tmp:
                client, store = self._client(
                    tmp,
                    stake_bankroll=10000.0,
                    stake_bankroll_by_bookmaker={"bet 25": 1000.0},
                )
                self._react(client, self._message(text))

                job = store.get_job_by_message(self.SELENTY_GUILD, DEFAULT_SELENTY_CHANNEL_ID, 999)
                self.assertEqual(json.loads(job["payload_json"])["stake"], expected_stake)
                notes = client._dm_notes[int(job["source_bet_id"])]
                self.assertTrue(any(expected_note.replace("Bet25", "bet 25") in note for note in notes), notes)

    def test_99play_superodd_stake_is_capped_at_limit(self) -> None:
        cases = (
            (MESSAGES[54], 50.0, True),  # superodd 99play @1,50, ¼ Kelly 1% = R$100 -> R$50
            (MESSAGES[45], 100.0, False),  # superodd 99play @2,15: fora da faixa, fica R$100
            (MESSAGES[60], 100.0, False),  # 99play normal (nao superodd)
        )
        for text, expected_stake, capped in cases:
            with self.subTest(stake=expected_stake, capped=capped), tempfile.TemporaryDirectory() as tmp:
                client, store = self._client(tmp, stake_bankroll=10000.0, stake_limits=DEFAULT_STAKE_LIMITS)
                self._react(client, self._message(text))

                job = store.get_job_by_message(self.SELENTY_GUILD, DEFAULT_SELENTY_CHANNEL_ID, 999)
                self.assertEqual(json.loads(job["payload_json"])["stake"], expected_stake)
                notes = client._dm_notes[int(job["source_bet_id"])]
                has_limit_note = any(
                    "→ limitada a R$50,00 (limite da superodd 99play, odd 1,5–1,8)" in note for note in notes
                )
                self.assertEqual(has_limit_note, capped)

    def test_suggested_stake_with_half_kelly_option_is_not_replaced_by_bot_kelly(self) -> None:
        # Caso real: 99play "0,8% da banca · opção ½ Kelly: 1,5%" planilhava R$100.
        text = MESSAGES[0].replace("0,6% da banca", "0,8% da banca · opção ½ Kelly: 1,5%")
        with tempfile.TemporaryDirectory() as tmp:
            client, store = self._client(
                tmp,
                stake_bankroll=10000.0,
                stake_bankroll_by_bookmaker={"Bet25": 1000.0},
                stake_limits=DEFAULT_STAKE_LIMITS,
            )
            self._react(client, self._message(text))

            job = store.get_job_by_message(self.SELENTY_GUILD, DEFAULT_SELENTY_CHANNEL_ID, 999)
            self.assertEqual(json.loads(job["payload_json"])["stake"], 80.0)
            notes = client._dm_notes[int(job["source_bet_id"])]
            self.assertTrue(any("0,8% da banca (stake sugerida no sinal)" in note for note in notes), notes)

    def test_out_of_filter_signal_is_still_planilhado_with_warnings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client, store = self._client(tmp)
            self._react(client, self._message(MESSAGES[5]))  # FORA DOS FILTROS, EV -0,5%

            job = store.get_job_by_message(self.SELENTY_GUILD, DEFAULT_SELENTY_CHANNEL_ID, 999)
            payload = json.loads(job["payload_json"])
            self.assertEqual(payload["stake"], 10.0)  # padrao 0,5% de R$2.000
            notes = client._dm_notes[int(job["source_bet_id"])]
            self.assertIn("⚠️ Sinal marcado como FORA DOS FILTROS no canal.", notes)
            self.assertIn("📉 EV negativo no sinal (-0,5%).", notes)

    def test_message_from_other_author_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client, store = self._client(tmp)
            self._react(client, self._message(MESSAGES[0], author_id=12345))

            self.assertIsNone(store.get_job_by_message(self.SELENTY_GUILD, DEFAULT_SELENTY_CHANNEL_ID, 999))
            client._send_admin_dm.assert_not_awaited()

    def test_unreadable_webhook_message_warns_admin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client, store = self._client(tmp)
            self._react(client, self._message("Resumo do dia: 12 sinais"))

            self.assertIsNone(store.get_job_by_message(self.SELENTY_GUILD, DEFAULT_SELENTY_CHANNEL_ID, 999))
            client._send_admin_dm.assert_awaited_once()
            self.assertIn("Não consegui ler", client._send_admin_dm.call_args.args[0])

    def test_custom_tipster_is_accepted_by_writer_settings(self) -> None:
        from discord_reaction_bot import _writer_settings_for_discord

        with tempfile.TemporaryDirectory() as tmp:
            client, store = self._client(tmp, selenty_tipster_name="SelentyAPP")
            self._react(client, self._message(MESSAGES[0]))
            job = store.get_job_by_message(self.SELENTY_GUILD, DEFAULT_SELENTY_CHANNEL_ID, 999)
            self.assertEqual(json.loads(job["payload_json"])["tipster"], "SelentyAPP")
            notes = client._dm_notes[int(job["source_bet_id"])]
            self.assertIn("ℹ️ Status no canal: ATUALIZADO.", notes)
            self.assertIn("⚖️ Odd justa 2,41 · EV estimado +3,4% (era +5,2%)", notes)

            base = SimpleNamespace()
            with mock.patch("discord_reaction_bot.replace", side_effect=lambda obj, **kw: kw):
                writer_settings = _writer_settings_for_discord(base, client._settings)
            self.assertEqual(writer_settings["target_tipster_names"], ("PeixeEsperto", "SelentyAPP", "Lemos"))


if __name__ == "__main__":
    unittest.main()
