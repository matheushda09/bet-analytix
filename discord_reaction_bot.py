"""Bot Discord para copiar sinais externos por reacao autorizada."""

from __future__ import annotations

import asyncio
import hashlib
import argparse
import json
import logging
import sqlite3
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import discord

from bankroll_module import BankrollController
from bet_analytix_writer import BetAnalytixWriter
from config import Settings, load_settings
from discord_bankroll_commands import dispatch_bankroll_command
from discord_config import (
    BankrollSettings,
    DiscordReactionSettings,
    PeixeEspertoSettings,
    load_bankroll_settings,
    load_discord_reaction_settings,
    load_peixeesperto_settings,
    validate_discord_reaction_settings,
)
from discord_database import DiscordSignalStore, tip_from_payload
from message_parser import ParsedTelegramTip
from operational_alerts import OperationalAlerter
from peixeesperto_result_sync import PeixeEspertoResultSync
from sports_event_config import SportsEventSettings, load_sports_event_settings
from sports_event_service import SportsEventService
from sports_schedule_store import SportsScheduleStore
from userbot_signal_parser import (
    ODD_CHANGED_MARKER_PATTERN,
    UserbotSignalParseError,
    is_external_signal_message,
    parse_external_signal,
)
from userbot_telegram_notifier import UserbotTelegramNotifier
from userbot_signal_parser import ExternalBetSignal
from lemos_signal_parser import (
    SOURCE_NAME as LEMOS_SOURCE_NAME,
    USD as LEMOS_USD,
    LemosNotASignal,
    LemosSignal,
    LemosSignalParseError,
    LemosStakeUpdate,
    compute_lemos_stake,
    parse_lemos_message,
)
from selenty_signal_parser import (
    SOURCE_NAME as SELENTY_SOURCE_NAME,
    SelentySignal,
    SelentySignalParseError,
    message_text_from_parts,
    parse_selenty_signal,
    plan_stake_percent,
    stake_from_percent,
)
from discord_signal_policy import (
    FILTER_MODE_BLOCK,
    STAKE_MODE_MULTIPLIER,
    STAKE_MODE_PERCENT,
    StakeDecision,
    compute_stake,
    event_started,
    filter_reasons,
    is_accumulator_event,
    is_probably_truncated_pick,
    matching_stake_limit,
    normalize,
    selection_key,
)
from ev_report import build_ev_stats, format_ev_report
from stake_reply import (
    USD,
    StakeReplyError,
    UsdBrlRateProvider,
    parse_stake_reply,
    stake_in_brl,
)


logger = logging.getLogger(__name__)

THUMBS_UP_EMOJIS = {
    "\U0001F44D",
    "\U0001F44D\U0001F3FB",
    "\U0001F44D\U0001F3FC",
    "\U0001F44D\U0001F3FD",
    "\U0001F44D\U0001F3FE",
    "\U0001F44D\U0001F3FF",
}

HEART_EMOJIS = {
    "\U00002764",
    "\U00002764\U0000FE0F",
    "\U00002764\U0001F3FB",
    "\U00002764\U0001F3FC",
    "\U00002764\U0001F3FD",
    "\U00002764\U0001F3FE",
    "\U00002764\U0001F3FF",
}


CANCEL_EMOJIS = {"\u274C", "\u2716", "\u2716\uFE0F", "\u274E"}
CANCEL_EMOJI = "\u274C"

# Origem do sinal reagido: canal do PeixeEsperto ou canal SelentyAPP (webhook).
SOURCE_PEIXE = "peixeesperto"
SOURCE_SELENTY = "selenty"
SOURCE_LEMOS = "lemos"


@dataclass
class _IncomingSignal:
    """Sinal lido de qualquer canal, pronto para filtros, stake e fila."""

    text: str
    bookmaker: str
    source_bookmaker: str
    event: str
    sport: str
    league: str | None
    pick: str
    odd: float
    fair_odd: str | None
    event_datetime: datetime | None
    extra_note: str
    source_tipster_name: str | None
    tipster_name: str
    dm_notes: list[str] = field(default_factory=list)
    peixe: ExternalBetSignal | None = None
    selenty: SelentySignal | None = None
    lemos: LemosSignal | None = None


class DiscordSignalClient(discord.Client):
    """Cliente Discord que escuta reacoes e processa a fila Bet-Analytix."""

    def __init__(
        self,
        base_settings: Settings,
        discord_settings: DiscordReactionSettings,
        store: DiscordSignalStore,
        writer: BetAnalytixWriter,
        notifier: UserbotTelegramNotifier | None,
        alerter: OperationalAlerter | None,
        bankroll_settings: BankrollSettings | None = None,
        bankroll_controller: BankrollController | None = None,
        peixeesperto_settings: PeixeEspertoSettings | None = None,
        peixeesperto_sync: PeixeEspertoResultSync | None = None,
        sports_event_settings: SportsEventSettings | None = None,
        sports_event_service: SportsEventService | None = None,
    ) -> None:
        # Bot oficial: message_content e reactions sao obrigatorios; members nao e usado.
        intents = discord.Intents.default()
        intents.message_content = True
        intents.reactions = True
        intents.guilds = True
        super().__init__(intents=intents)

        self._base_settings = base_settings
        self._settings = discord_settings
        self._store = store
        self._writer = writer
        self._notifier = notifier
        self._alerter = alerter
        self._bankroll_settings = bankroll_settings
        self._bankroll_controller = bankroll_controller
        self._peixeesperto_settings = peixeesperto_settings
        self._peixeesperto_sync = peixeesperto_sync
        self._sports_event_settings = sports_event_settings
        self._sports_event_service = sports_event_service
        self._processor_task: asyncio.Task[None] | None = None
        self._bankroll_scheduler_task: asyncio.Task[None] | None = None
        self._green_sync_scheduler_task: asyncio.Task[None] | None = None
        self._peixeesperto_scheduler_task: asyncio.Task[None] | None = None
        self._sports_event_recheck_task: asyncio.Task[None] | None = None
        self._usd_brl_rate_provider = UsdBrlRateProvider(fixed_rate=discord_settings.usd_brl_rate)
        # Observacoes da hora da reacao (modo de stake, filtros) exibidas na DM.
        self._dm_notes: dict[int, list[str]] = {}
        self._bankroll_capital_cache: tuple[float, float] | None = None
        self._selenty_access_checked = False

    async def setup_hook(self) -> None:
        """Inicializa tarefas de fundo depois que o cliente esta pronto."""

        try:
            requeued, expired = self._store.requeue_jobs_awaiting_bookmaker()
            if requeued or expired:
                logger.info(
                    "Jobs aguardando casa: %s reenfileirados para o novo pareamento, %s antigos encerrados.",
                    requeued,
                    expired,
                )
        except Exception:
            logger.exception("Falha ao reenfileirar jobs aguardando casa.")
        self._processor_task = asyncio.create_task(self.process_due_loop(), name="discord-signal-queue")
        if self._bankroll_settings is not None and self._bankroll_settings.enabled:
            self._bankroll_scheduler_task = asyncio.create_task(
                self._bankroll_report_scheduler(),
                name="bankroll-daily-report",
            )
            self._green_sync_scheduler_task = asyncio.create_task(
                self._green_bet_sync_scheduler(),
                name="green-bet-sync",
            )
        if self._peixeesperto_settings is not None and self._peixeesperto_settings.enabled:
            self._peixeesperto_scheduler_task = asyncio.create_task(
                self._peixeesperto_result_sync_scheduler(),
                name="peixeesperto-result-sync",
            )
        if (
            self._sports_event_settings is not None
            and self._sports_event_settings.mode == "enabled"
            and self._sports_event_service is not None
        ):
            self._sports_event_recheck_task = asyncio.create_task(
                self._sports_event_recheck_scheduler(),
                name="sports-event-recheck",
            )

    async def close(self) -> None:
        """Encerra o cliente e as tarefas de fundo."""

        if self._processor_task is not None:
            self._processor_task.cancel()
            await _cancel_task(self._processor_task)
        if self._bankroll_scheduler_task is not None:
            self._bankroll_scheduler_task.cancel()
            await _cancel_task(self._bankroll_scheduler_task)
        if self._green_sync_scheduler_task is not None:
            self._green_sync_scheduler_task.cancel()
            await _cancel_task(self._green_sync_scheduler_task)
        if self._peixeesperto_scheduler_task is not None:
            self._peixeesperto_scheduler_task.cancel()
            await _cancel_task(self._peixeesperto_scheduler_task)
        if self._sports_event_recheck_task is not None:
            self._sports_event_recheck_task.cancel()
            await _cancel_task(self._sports_event_recheck_task)
        await super().close()

    async def on_ready(self) -> None:
        """Registra o estado inicial do bot Discord."""

        account_kind = "bot"
        logger.info(
            "Discord reaction client ON: account_kind=%s bot_id=%s guild_id=%s channel_id=%s admin_user_id=%s tipster_destino=%s",
            account_kind,
            self.user.id if self.user else None,
            self._settings.guild_id,
            self._settings.channel_id,
            self._settings.admin_user_id,
            self._settings.destination_tipster_name,
        )
        if self._sports_event_settings is not None:
            logger.info(
                "Sports event matching: mode=%s cache=%s providers=%s",
                self._sports_event_settings.mode,
                self._sports_event_settings.cache_path,
                (
                    ",".join(self._sports_event_service.available_providers)
                    if self._sports_event_service is not None
                    else "nenhum"
                ),
            )
        logger.info(
            "Discord reaction bot ON: guild_id=%s channel_id=%s tipster=%s",
            self._settings.guild_id,
            self._settings.channel_id,
            self._settings.destination_tipster_name,
        )
        if not getattr(self, "_bankroll_access_checked", False):
            self._bankroll_access_checked = True
            asyncio.create_task(self._check_bankroll_access(), name="bankroll-access-check")
        selenty_channel_id = getattr(self._settings, "selenty_channel_id", None)
        if selenty_channel_id is None:
            logger.info("Canal SelentyAPP desligado (DISCORD_SELENTY_CHANNEL_ID=off).")
        else:
            logger.info(
                "Canal SelentyAPP ON: channel_id=%s guild_id=%s webhooks=%s tipster=%s",
                selenty_channel_id,
                getattr(self._settings, "selenty_guild_id", None) or "qualquer",
                ",".join(str(item) for item in getattr(self._settings, "selenty_webhook_ids", ())) or "qualquer",
                self._selenty_tipster_name(),
            )
            if not self._selenty_access_checked:
                self._selenty_access_checked = True
                asyncio.create_task(self._check_selenty_channel_access(), name="selenty-access-check")
        lemos_channel_id = getattr(self._settings, "lemos_channel_id", None)
        if lemos_channel_id is not None and not getattr(self, "_lemos_access_checked", False):
            self._lemos_access_checked = True
            logger.info(
                "Canal %s ON: channel_id=%s webhooks=%s tipster=%s unidade=%s",
                LEMOS_SOURCE_NAME,
                lemos_channel_id,
                ",".join(str(item) for item in getattr(self._settings, "lemos_webhook_ids", ())) or "qualquer",
                getattr(self._settings, "lemos_tipster_name", LEMOS_SOURCE_NAME),
                self._lemos_unit_label(),
            )
            asyncio.create_task(
                self._check_signal_channel_access(LEMOS_SOURCE_NAME, lemos_channel_id),
                name="lemos-access-check",
            )

    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        """Processa somente thumbs-up do usuario autorizado no canal monitorado."""

        try:
            await self._handle_reaction_add(payload)
        except Exception as exc:
            logger.exception("Falha ao tratar reacao Discord; listener continua ativo.")
            await self._alert_async("Falha ao tratar reacao Discord", str(exc), "discord_reaction_update")

    async def process_due_loop(self) -> None:
        """Processa jobs pendentes continuamente."""

        while True:
            try:
                await self.process_due_jobs_once()
                self._record_heartbeat()
            except Exception as exc:
                logger.exception("Falha no processador da fila Discord; nova tentativa em breve.")
                await self._alert_async("Falha no processador da fila Discord", str(exc), "discord_queue_loop")
            await asyncio.sleep(max(1, self._settings.poll_interval_seconds))

    async def process_due_jobs_once(self) -> None:
        """Executa uma rodada de envio dos jobs vencidos ao Bet-Analytix."""

        jobs = self._store.claim_due_jobs(limit=self._settings.queue_batch_size)
        for job in jobs:
            job_id = int(job["id"])
            source_bet_id = int(job["source_bet_id"])
            attempts = int(job["attempts"])
            tip: ParsedTelegramTip | None = None
            try:
                payload = json.loads(str(job["payload_json"]))
                tip = tip_from_payload(payload)
                logger.info("Discord enviando sinal ao Bet-Analytix: source_bet_id=%s attempts=%s accumulator=%s", source_bet_id, attempts, tip.is_accumulator)
                if tip.is_accumulator:
                    response = await asyncio.to_thread(self._writer.create_accumulator_bet, tip)
                else:
                    response = await asyncio.to_thread(self._writer.create_bet, tip)
                created_id = _extract_created_bet_id(response)
                self._store.mark_job_success(job_id, created_id, response)
            except Exception as exc:
                await self._handle_job_failure(job, job_id, source_bet_id, attempts, tip, exc)
                continue

            # Daqui em diante a aposta JA esta no Bet-Analytix: nenhum erro
            # secundario (agenda esportiva, alertas, DM) pode reenfileirar o job.
            try:
                if self._sports_event_service is not None:
                    next_check = self._sports_event_service.next_recheck_timestamp(
                        _datetime_as_utc(tip.event_datetime, self._base_settings.timezone),
                        None,
                    )
                    self._store.mark_sports_event_applied(
                        source_bet_id,
                        created_id,
                        next_check,
                    )
            except Exception:
                logger.exception(
                    "Falha ao agendar recheck esportivo; aposta ja criada. source_bet_id=%s",
                    source_bet_id,
                )
            try:
                logger.info("Discord concluiu CopyTrade: source_bet_id=%s created_bet_id=%s", source_bet_id, created_id)
                if attempts > 0:
                    await self._alert_async(
                        "Discord recuperou CopyTrade apos retry",
                        f"source_bet_id={source_bet_id} created_bet_id={created_id}",
                        f"discord_recovered_{source_bet_id}",
                    )
                await self._notify_discord_success(
                    tip=tip,
                    bet_analytix_bet_id=created_id,
                    already_exists=_response_already_exists(response),
                    job_id=job_id,
                    raw_message=str(job["raw_message"] or ""),
                    source=self._job_source(job),
                )
                await self._notify_success(
                    tip=tip,
                    guild_id=str(job["guild_id"]),
                    channel_id=str(job["channel_id"]),
                    message_id=int(job["message_id"]),
                    bet_analytix_bet_id=created_id,
                    already_exists=_response_already_exists(response),
                )
            except Exception:
                logger.exception(
                    "Falha em notificacoes apos criar aposta; job segue concluido. source_bet_id=%s",
                    source_bet_id,
                )

    async def _handle_job_failure(
        self,
        job: sqlite3.Row,
        job_id: int,
        source_bet_id: int,
        attempts: int,
        tip: ParsedTelegramTip | None,
        exc: Exception,
    ) -> None:
        """Erro ANTES da aposta ser criada: pergunta casa, descarta ou faz retry."""

        error_message = str(exc)
        if tip is not None and _is_bookmaker_not_found_error(error_message):
            await self._ask_admin_for_bookmaker(job, tip, error_message)
            return
        if _is_unrecoverable_error(error_message):
            self._store.mark_job_failed(job_id, error_message)
            logger.error(
                "Job Discord source_bet_id=%s marcado como falha permanente: %s",
                source_bet_id,
                error_message,
            )
            await self._alert_async(
                "Discord descartou CopyTrade",
                f"source_bet_id={source_bet_id}\nerro={exc}",
                f"discord_failed_{source_bet_id}",
            )
            return
        delay = min(
            self._settings.retry_max_seconds,
            self._base_settings.backoff_initial_seconds * (2**attempts),
        )
        self._store.schedule_job_retry(job_id, error_message, delay_seconds=delay)
        logger.error(
            "Erro ao enviar job Discord source_bet_id=%s; reagendado em %.1fs.",
            source_bet_id,
            delay,
            exc_info=exc,
        )
        await self._alert_async(
            "Discord entrou em retry",
            f"source_bet_id={source_bet_id}\nattempts={attempts + 1}\nretry_em={delay:.1f}s\nerro={exc}",
            f"discord_retry_{source_bet_id}",
        )

    async def on_message(self, message: discord.Message) -> None:
        """Escuta respostas do admin e comandos de bankroll."""

        if self._settings.admin_user_id is None:
            return
        if message.author.id != self._settings.admin_user_id:
            return
        if message.author.bot:
            return
        if not message.content:
            return

        first_word = message.content.strip().split(maxsplit=1)[0].lower()
        if first_word == "!ev":
            await self._send_ev_report(message)
            return

        # Comandos de bankroll podem vir por DM ou no canal monitorado.
        if self._bankroll_controller is not None and self._bankroll_settings is not None:
            prefix = self._bankroll_settings.command_prefix
            if message.content.strip().lower().startswith(prefix.lower()):
                logger.info(
                    "Comando de bankroll recebido de admin=%s no canal=%s: %s",
                    message.author.id,
                    message.channel.id,
                    message.content.strip(),
                )
                await dispatch_bankroll_command(message, self._bankroll_controller, prefix)
                return

        # Resposta de correcao de bookmaker continua sendo apenas por DM.
        if not isinstance(message.channel, discord.DMChannel):
            return

        # Resposta (reply) a uma confirmacao de aposta = nova stake. Tem
        # prioridade sobre a correcao de casa para nao virar nome de casa.
        reference_id = message.reference.message_id if message.reference is not None else None
        if reference_id is not None:
            prompt = self._store.get_stake_prompt(int(reference_id))
            if prompt is not None:
                await self._handle_stake_reply(message, prompt)
                return
            odd_prompt = self._store.get_lemos_odd_prompt(int(reference_id))
            if odd_prompt is not None:
                await self._handle_lemos_odd_reply(message, odd_prompt)
                return

        pending_jobs = self._store.get_jobs_awaiting_bookmaker(limit=1)
        if not pending_jobs:
            return

        job = pending_jobs[0]
        new_bookmaker = message.content.strip()
        if not new_bookmaker:
            return

        updated = self._store.update_job_bookmaker(int(job["id"]), new_bookmaker)
        if not updated:
            return

        logger.info(
            "Bookmaker corrigida pelo admin: job_id=%s source_bet_id=%s new_bookmaker=%s",
            job["id"],
            job["source_bet_id"],
            new_bookmaker,
        )
        try:
            await message.channel.send(f"✅ Casa atualizada para '{new_bookmaker}'. Reprocessando aposta...")
        except Exception:
            logger.exception("Falha ao confirmar correcao de casa no DM.")
        await self.process_due_jobs_once()

    async def _handle_dm_reaction(self, payload: discord.RawReactionActionEvent) -> None:
        """❌ do admin na DM de confirmacao = desplanilhar aquela aposta."""

        if self.user is not None and int(payload.user_id) == int(self.user.id):
            return
        if self._settings.admin_user_id is None or int(payload.user_id) != self._settings.admin_user_id:
            return
        if str(payload.emoji) not in CANCEL_EMOJIS:
            return
        prompt = self._store.get_stake_prompt(int(payload.message_id))
        if prompt is None:
            return

        channel = self.get_channel(int(payload.channel_id))
        if channel is None:
            channel = await self.fetch_channel(int(payload.channel_id))

        async def reply(text: str) -> None:
            try:
                original = await channel.fetch_message(int(payload.message_id))
                await original.reply(text, mention_author=False)
            except Exception:
                logger.exception("Falha ao responder desplanilhar na DM.")

        bet_id = int(prompt["bet_analytix_bet_id"])
        if prompt["cancelled_at_ts"]:
            await reply(f"ℹ️ A aposta {bet_id} já foi desplanilhada.")
            return

        try:
            await asyncio.to_thread(self._writer.delete_pending_bet, bet_id)
        except Exception as exc:
            logger.exception("Falha ao desplanilhar bet_id=%s.", bet_id)
            await reply(
                f"❌ Não consegui desplanilhar a aposta {bet_id}: {exc}\n"
                "Se precisar, exclua manualmente no Bet-Analytix."
            )
            await self._alert_async(
                "Falha ao desplanilhar aposta pelo Discord",
                f"bet_id={bet_id}\nerro={exc}",
                f"discord_cancel_{bet_id}",
            )
            return

        self._store.cancel_planilhada_bet(int(prompt["dm_message_id"]), int(prompt["job_id"]))
        logger.info(
            "Aposta desplanilhada pelo admin: bet_id=%s source_bet_id=%s",
            bet_id,
            prompt["source_bet_id"],
        )
        await reply(
            f"🗑️ Aposta {bet_id} desplanilhada do Bet-Analytix. "
            "Se quiser planilhar de novo, reaja 👍 no sinal outra vez."
        )

    async def _handle_stake_reply(self, message: discord.Message, prompt: sqlite3.Row) -> None:
        """Atualiza a stake da aposta a partir da resposta do usuario na DM."""

        bet_id = int(prompt["bet_analytix_bet_id"])
        if prompt["cancelled_at_ts"]:
            await self._safe_dm_reply(message, f"ℹ️ A aposta {bet_id} foi desplanilhada; nada a alterar.")
            return
        try:
            reply = parse_stake_reply(message.content)
        except StakeReplyError as exc:
            await self._safe_dm_reply(
                message,
                f"⚠️ Não entendi o valor ({exc}).\n"
                "Responda à mensagem da aposta com, por exemplo: R$43 (reais) ou $8 (dólares).",
            )
            return

        signal_rate = None
        raw_message = prompt["raw_message"]
        if raw_message:
            try:
                signal_rate = parse_external_signal(
                    str(raw_message),
                    signal_marker_pattern=ODD_CHANGED_MARKER_PATTERN,
                ).usd_brl_rate
            except UserbotSignalParseError:
                signal_rate = None

        try:
            stake_brl, rate = await asyncio.to_thread(
                stake_in_brl,
                reply,
                signal_rate,
                self._usd_brl_rate_provider,
            )
        except StakeReplyError as exc:
            await self._safe_dm_reply(message, f"⚠️ {exc}")
            return

        try:
            if reply.odd is not None:
                await asyncio.to_thread(self._writer.update_bet_odd_stake, bet_id, reply.odd, stake_brl)
            else:
                await asyncio.to_thread(self._writer.update_bet_stake, bet_id, stake_brl)
        except Exception as exc:
            logger.exception("Falha ao atualizar stake bet_id=%s.", bet_id)
            await self._safe_dm_reply(
                message,
                f"❌ Não consegui atualizar a stake no Bet-Analytix (ID {bet_id}): {exc}\n"
                "Tente responder novamente em instantes.",
            )
            await self._alert_async(
                "Falha ao ajustar stake pelo Discord",
                f"bet_id={bet_id}\nerro={exc}",
                f"discord_stake_adjust_{bet_id}",
            )
            return

        self._store.record_stake_adjustment(int(prompt["dm_message_id"]), int(prompt["job_id"]), stake_brl)
        if reply.currency == USD:
            conversion = f" (US${reply.amount:.2f} × {rate:.4f})".replace(".", ",")
        else:
            conversion = ""
        logger.info(
            "Stake ajustada pelo admin: bet_id=%s source_bet_id=%s stake=%.2f moeda=%s cotacao=%s",
            bet_id,
            prompt["source_bet_id"],
            stake_brl,
            reply.currency,
            rate,
        )
        odd_text = f" e odd {reply.odd:.3f}" if reply.odd is not None else ""
        await self._safe_dm_reply(
            message,
            f"✅ Stake atualizada para {_format_brl(stake_brl)}{conversion}{odd_text} no Bet-Analytix (ID {bet_id}).",
        )

    def _dm_warnings(
        self,
        tip: ParsedTelegramTip,
        job_id: int | None,
        raw_message: str,
        source: str = SOURCE_PEIXE,
    ) -> list[str]:
        """Avisos calculados na hora da confirmacao (nao bloqueiam a aposta)."""

        warnings: list[str] = []
        # Sinais SelentyAPP: horario e demais avisos ja vem das notas da reacao,
        # e o pick deles e longo por natureza (nao e corte).
        if source not in {SOURCE_SELENTY, SOURCE_LEMOS}:
            signal = None
            if raw_message:
                try:
                    signal = parse_external_signal(raw_message, signal_marker_pattern=ODD_CHANGED_MARKER_PATTERN)
                except UserbotSignalParseError:
                    signal = None

            if signal is not None and event_started(signal.event_datetime, self._base_settings.timezone):
                warnings.append(
                    "⏰ Atenção: o jogo já começou "
                    f"({_format_local_datetime(signal.event_datetime, self._base_settings.timezone)})."
                )
            if is_probably_truncated_pick(signal.pick if signal is not None else tip.pick):
                warnings.append("✂️ Pick possivelmente cortado na mensagem original; confira no Bet-Analytix.")

        try:
            key = selection_key(tip.event, tip.pick)
            previous = []
            for row in self._store.list_done_jobs_since(int(time.time()) - 7 * 86400):
                if job_id is not None and int(row["id"]) == int(job_id):
                    continue
                payload = json.loads(str(row["payload_json"]))
                if selection_key(payload.get("event"), payload.get("pick")) == key:
                    previous.append(payload)
            if previous:
                total = sum(float(item.get("stake") or 0) for item in previous) + tip.stake
                details = ", ".join(
                    f"{_format_brl(float(item.get('stake') or 0))} @{item.get('odd')}" for item in previous[-3:]
                )
                warnings.append(
                    f"🔁 Você já planilhou esta seleção {len(previous)}x ({details}). "
                    f"Exposição total agora: {_format_brl(total)}."
                )
        except Exception:
            logger.exception("Falha ao checar selecao repetida para source_bet_id=%s.", tip.source_bet_id)
        return warnings

    async def _stake_bankroll_for(self, *bookmaker_names: str | None) -> tuple[float | None, str]:
        """(banca, rotulo) para a stake em %: banca propria da casa, fixa ou atual."""

        by_bookmaker = getattr(self._settings, "stake_bankroll_by_bookmaker", None) or {}
        if by_bookmaker:
            keys = {_bookmaker_key(name) for name in bookmaker_names if name}
            for configured_name, value in by_bookmaker.items():
                if _bookmaker_key(configured_name) in keys and value:
                    return float(value), f"{configured_name.strip()}"
        capital = await self._current_bankroll_capital()
        kind = "fixa" if getattr(self._settings, "stake_bankroll", None) else "atual"
        return capital, kind

    async def _current_bankroll_capital(self) -> float | None:
        """Banca usada nas stakes em %: a fixa configurada ou o capital atual (cache de 10 min)."""

        fixed = getattr(self._settings, "stake_bankroll", None)
        if fixed:
            return float(fixed)
        now = time.monotonic()
        if self._bankroll_capital_cache and now - self._bankroll_capital_cache[1] < 600:
            return self._bankroll_capital_cache[0]
        try:
            bankroll = await asyncio.to_thread(self._writer.fetch_bankroll_summary)
            stats = (bankroll.get("stats_global") or {}).get("global") or {}
            capital = float(stats.get("currentCapital"))
        except Exception:
            logger.exception("Nao foi possivel ler o capital da banca para stake percentual.")
            return self._bankroll_capital_cache[0] if self._bankroll_capital_cache else None
        if capital <= 0:
            return None
        self._bankroll_capital_cache = (capital, now)
        return capital

    async def _send_ev_report(self, message: discord.Message) -> None:
        parts = message.content.strip().split()
        days = 30
        if len(parts) > 1:
            try:
                days = max(1, min(365, int(parts[1])))
            except ValueError:
                pass
        rows = self._store.list_done_jobs_since(int(time.time()) - days * 86400)
        text = format_ev_report(build_ev_stats(rows), days)
        try:
            for start in range(0, len(text), 1900):
                await message.channel.send(text[start : start + 1900])
        except Exception:
            logger.exception("Falha ao enviar relatorio de EV.")

    async def _send_admin_dm(self, text: str) -> None:
        if self._settings.admin_user_id is None:
            return
        try:
            user = await self.fetch_user(self._settings.admin_user_id)
            await user.send(text)
        except Exception:
            logger.exception("Falha ao enviar DM ao admin.")

    async def _safe_dm_reply(self, message: discord.Message, text: str) -> None:
        try:
            await message.reply(text, mention_author=False)
        except Exception:
            logger.exception("Falha ao responder no DM do Discord.")

    async def _ask_admin_for_bookmaker(
        self,
        job: sqlite3.Row,
        tip: ParsedTelegramTip,
        error_message: str,
    ) -> None:
        """Pergunta ao admin no privado qual o nome correto da casa de aposta."""

        if self._settings.admin_user_id is None:
            self._store.schedule_job_retry(
                int(job["id"]),
                error_message,
                delay_seconds=self._base_settings.backoff_initial_seconds,
            )
            return

        try:
            user = await self.fetch_user(self._settings.admin_user_id)
            if user is None:
                logger.warning("Nao foi possivel encontrar usuario admin=%s para perguntar sobre casa.", self._settings.admin_user_id)
                self._store.schedule_job_retry(
                    int(job["id"]),
                    error_message,
                    delay_seconds=self._base_settings.backoff_initial_seconds,
                )
                return

            current_bookmaker = tip.bookmaker
            question = (
                f"⚠️ Casa não encontrada no Bet-Analytix: {current_bookmaker}\n"
                f"Evento: {tip.event}\n"
                f"Pick: {tip.pick}\n"
                f"Odd: {tip.odd}\n\n"
                f"Responda com o nome correto da casa de aposta.\n"
                f"Você também pode responder 'id N' (ex: 'id 123') para usar o ID direto.\n\n"
                f"source_bet_id: {tip.source_bet_id}"
            )
            await user.send(question)
            self._store.mark_job_awaiting_bookmaker(int(job["id"]), question)
            logger.info(
                "Pergunta enviada ao admin sobre bookmaker: source_bet_id=%s bookmaker=%s",
                tip.source_bet_id,
                current_bookmaker,
            )
            await self._alert_async(
                "Discord aguardando correcao de casa",
                f"source_bet_id={tip.source_bet_id}\nbookmaker={current_bookmaker}",
                f"discord_ask_bookmaker_{tip.source_bet_id}",
            )
        except Exception as ask_exc:
            logger.exception("Falha ao perguntar casa ao admin; fallback para retry.")
            self._store.schedule_job_retry(
                int(job["id"]),
                f"{error_message}; falha ao perguntar ao admin: {ask_exc}",
                delay_seconds=self._base_settings.backoff_initial_seconds,
            )
            await self._alert_async(
                "Falha ao perguntar casa ao admin no Discord",
                f"source_bet_id={tip.source_bet_id}\nerro={ask_exc}",
                f"discord_ask_bookmaker_fail_{tip.source_bet_id}",
            )

    async def _handle_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        if payload.guild_id is None:
            await self._handle_dm_reaction(payload)
            return

        guild_id = int(payload.guild_id or 0)
        channel_id = int(payload.channel_id)
        message_id = int(payload.message_id)
        user_id = int(payload.user_id)
        emoji = str(payload.emoji)

        source = self._reaction_source(guild_id, channel_id)
        if source is None:
            logger.info(
                "Reacao Discord ignorada em origem nao monitorada: guild_id=%s channel_id=%s message_id=%s",
                guild_id,
                channel_id,
                message_id,
            )
            return
        if user_id != self._settings.admin_user_id:
            logger.info("Reacao Discord ignorada: user_id=%s nao e o admin configurado.", user_id)
            return
        if emoji in THUMBS_UP_EMOJIS:
            is_accumulator = False
        elif emoji in HEART_EMOJIS:
            is_accumulator = True
        else:
            logger.info("Reacao Discord ignorada: emoji=%s nao e thumbs-up nem coracao.", emoji)
            return

        await self._process_thumb_message(guild_id, channel_id, message_id, user_id, is_accumulator, source)

    def _reaction_source(self, guild_id: int, channel_id: int) -> str | None:
        """Canal PeixeEsperto, canal SelentyAPP ou None (nao monitorado)."""

        if self._is_peixe_channel(channel_id, guild_id):
            return SOURCE_PEIXE
        if self._is_selenty_channel(channel_id, guild_id):
            return SOURCE_SELENTY
        if self._is_lemos_channel(channel_id, guild_id):
            return SOURCE_LEMOS
        return None

    def _is_lemos_channel(self, channel_id: int | str, guild_id: int | str | None = None) -> bool:
        lemos_channel_id = getattr(self._settings, "lemos_channel_id", None)
        if lemos_channel_id is None:
            return False
        try:
            if int(channel_id) != int(lemos_channel_id):
                return False
            lemos_guild_id = getattr(self._settings, "lemos_guild_id", None)
            return lemos_guild_id is None or guild_id is None or int(guild_id) == int(lemos_guild_id)
        except (TypeError, ValueError):
            return False

    def _is_peixe_channel(self, channel_id: int, guild_id: int | None) -> bool:
        """Canal PeixeEsperto; DISCORD_GUILD_ID e opcional (o ID do canal ja e unico)."""

        try:
            if self._settings.channel_id is None or int(channel_id) != int(self._settings.channel_id):
                return False
            return (
                self._settings.guild_id is None
                or guild_id is None
                or int(guild_id) == int(self._settings.guild_id)
            )
        except (TypeError, ValueError):
            return False

    def _is_selenty_channel(self, channel_id: int | str, guild_id: int | str | None = None) -> bool:
        selenty_channel_id = getattr(self._settings, "selenty_channel_id", None)
        if selenty_channel_id is None:
            return False
        try:
            if int(channel_id) != int(selenty_channel_id):
                return False
        except (TypeError, ValueError):
            return False
        selenty_guild_id = getattr(self._settings, "selenty_guild_id", None)
        if selenty_guild_id is None or guild_id is None:
            return True
        try:
            return int(guild_id) == int(selenty_guild_id)
        except (TypeError, ValueError):
            return False

    def _job_source(self, job: Any) -> str:
        try:
            guild_id = int(job["guild_id"])
            channel_id = int(job["channel_id"])
        except (KeyError, IndexError, TypeError, ValueError):
            return SOURCE_PEIXE
        if self._is_peixe_channel(channel_id, guild_id):
            return SOURCE_PEIXE
        if self._is_selenty_channel(channel_id, guild_id):
            return SOURCE_SELENTY
        if self._is_lemos_channel(channel_id, guild_id):
            return SOURCE_LEMOS
        return SOURCE_PEIXE

    def _selenty_tipster_name(self) -> str:
        custom = (getattr(self._settings, "selenty_tipster_name", None) or "").strip()
        return custom or self._settings.destination_tipster_name

    async def _check_bankroll_access(self) -> None:
        """Avisa uma vez se a banca do Bet-Analytix desta instancia nao abre."""

        bankroll_id = getattr(self._base_settings, "copytrade_bankroll_id", None)
        try:
            await asyncio.to_thread(self._writer.fetch_bankroll_summary)
            internal_id = await asyncio.to_thread(self._writer._bankroll_internal_id)
            logger.info("Bankroll de destino acessivel: id=%s id_bankroll=%s", bankroll_id, internal_id)
        except Exception as exc:
            logger.warning("Sem acesso a bankroll de destino %s: %s", bankroll_id, exc)
            await self._send_admin_dm(
                f"⚠️ Não consegui acessar a banca {bankroll_id} no Bet-Analytix: {exc}\n"
                "Confira COPYTRADE_BANKROLL_ID e o login (BET_ANALYTIX_EMAIL/PASSWORD) desta instância. "
                "Enquanto isso, os 👍 não vão planilhar."
            )

    async def _check_selenty_channel_access(self) -> None:
        """Avisa uma vez se esta conta nao enxerga o canal SelentyAPP."""

        await self._check_signal_channel_access(SELENTY_SOURCE_NAME, getattr(self._settings, "selenty_channel_id", None))

    async def _check_signal_channel_access(self, label: str, channel_id: int | None) -> None:
        """Avisa uma vez se esta conta nao enxerga um canal de sinais extra."""

        if channel_id is None:
            return
        try:
            channel = self.get_channel(int(channel_id))
            if channel is None:
                channel = await self.fetch_channel(int(channel_id))
            logger.info(
                "Canal %s acessivel: channel_id=%s nome=%s",
                label,
                channel_id,
                getattr(channel, "name", "?"),
            )
        except Exception as exc:
            logger.warning("Sem acesso ao canal %s channel_id=%s: %s", label, channel_id, exc)
            await self._send_admin_dm(
                f"⚠️ Não tenho acesso ao canal de sinais {label} (ID {channel_id}): {exc}\n"
                "Confira se esta conta do Discord participa do servidor desse canal. "
                "Enquanto isso, o 👍 nesse canal não planilha nada."
            )

    async def _process_thumb_message(
        self,
        guild_id: int,
        channel_id: int,
        message_id: int,
        reacting_user_id: int,
        is_accumulator: bool = False,
        source: str = SOURCE_PEIXE,
        odd_override: float | None = None,
    ) -> None:
        existing = self._store.get_job_by_message(guild_id, channel_id, message_id)
        if existing is not None:
            logger.info(
                "Sinal Discord duplicado ignorado: source_bet_id=%s status=%s attempts=%s",
                existing["source_bet_id"],
                existing["status"],
                existing["attempts"],
            )
            return

        channel = self.get_channel(channel_id)
        if channel is None:
            channel = await self.fetch_channel(channel_id)
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            logger.info("Canal Discord ignorado: tipo sem fetch_message. channel_id=%s", channel_id)
            return

        message = await channel.fetch_message(message_id)
        if source == SOURCE_LEMOS:
            parsed = await self._read_lemos_message(message, message_id)
            if parsed is None:
                return
            if isinstance(parsed, LemosStakeUpdate):
                await self._apply_lemos_stake_update(parsed, guild_id, message)
                return
            if odd_override is not None:
                parsed = replace(parsed, odd=odd_override)
            if parsed.odd is None:
                await self._ask_lemos_odd(parsed, guild_id, channel_id, message, reacting_user_id, is_accumulator)
                return
            if parsed.is_accumulator:
                is_accumulator = True
            incoming = self._lemos_incoming(parsed, message, odd_from_dm=odd_override is not None)
        elif source == SOURCE_SELENTY:
            incoming = await self._read_selenty_signal(message, message_id)
        else:
            incoming = self._read_peixe_signal(message, message_id)
        if incoming is None:
            return

        source_bet_id = build_source_bet_id(guild_id, channel_id, message_id)
        dm_notes: list[str] = list(incoming.dm_notes)

        if not is_accumulator and is_accumulator_event(incoming.event):
            is_accumulator = True
            dm_notes.append("Múltipla detectada pelo evento; planilhada como múltipla.")

        reasons = filter_reasons(
            source_bookmaker=incoming.source_bookmaker,
            resolved_bookmaker=incoming.bookmaker,
            odd=incoming.odd,
            fair_odd=incoming.fair_odd,
            allowed_bookmakers=self._settings.allowed_bookmakers,
            min_ev_percent=self._settings.min_ev_percent,
        )
        if reasons and self._settings.filter_mode == FILTER_MODE_BLOCK:
            logger.info("Discord sinal bloqueado por filtro: source_bet_id=%s motivos=%s", source_bet_id, reasons)
            await self._send_admin_dm(
                "🚫 Sinal NÃO planilhado pelos seus filtros:\n"
                + "\n".join(f"• {reason}" for reason in reasons)
                + f"\nEvento: {incoming.event}\nPick: {incoming.pick}\nOdd: {incoming.odd}"
            )
            return
        dm_notes.extend(f"⚠️ Filtro: {reason}" for reason in reasons)

        if incoming.lemos is not None:
            stake_decision = await self._lemos_stake_decision(incoming.lemos)
            if stake_decision is None:
                return
            dm_notes.insert(min(1, len(dm_notes)), f"💰 Stake: {stake_decision.note}.")
        elif incoming.selenty is not None:
            stake_decision = await self._selenty_stake_decision(incoming.selenty)
            if stake_decision is None:
                return
            dm_notes.insert(min(1, len(dm_notes)), f"💰 Stake: {stake_decision.note}.")
        else:
            peixe_signal = incoming.peixe
            assert peixe_signal is not None
            bankroll_capital = None
            if self._settings.stake_mode == STAKE_MODE_PERCENT:
                bankroll_capital, _ = await self._stake_bankroll_for(
                    peixe_signal.source_bookmaker,
                    peixe_signal.bookmaker,
                )
            stake_decision = compute_stake(
                peixe_signal.stake,
                peixe_signal.edge,
                self._settings.stake_mode,
                self._settings.stake_multiplier,
                bankroll_capital,
            )
            if stake_decision.note:
                dm_notes.append(f"Stake: {stake_decision.note} (sinal: {_format_brl(peixe_signal.stake)}).")
        if dm_notes:
            self._dm_notes[source_bet_id] = dm_notes

        fallback_datetime_utc = _message_datetime(message.created_at)
        sports_event_audit: dict[str, Any] | None = None
        if incoming.event_datetime is not None:
            event_datetime = incoming.event_datetime
            logger.info(
                "Discord usou data/hora do evento da mensagem: message_id=%s event_datetime=%s",
                message_id,
                event_datetime,
            )
            if self._sports_event_settings is not None and self._sports_event_settings.enabled:
                explicit_utc = _datetime_as_utc(
                    incoming.event_datetime,
                    self._base_settings.timezone,
                )
                sports_event_audit = _explicit_datetime_audit(
                    source_bet_id=source_bet_id,
                    mode=self._sports_event_settings.mode,
                    sport=incoming.sport,
                    event_name=incoming.event,
                    explicit_datetime_utc=explicit_utc,
                )
        else:
            event_datetime = fallback_datetime_utc
            logger.info(
                "Discord usou data/hora de envio da mensagem: message_id=%s event_datetime=%s",
                message_id,
                event_datetime,
            )
            if self._sports_event_service is not None and self._sports_event_settings is not None:
                try:
                    sports_result = await asyncio.to_thread(
                        self._sports_event_service.resolve_event,
                        sport=incoming.sport,
                        event_name=incoming.event,
                        received_at_utc=fallback_datetime_utc,
                    )
                    sports_event_audit = sports_result.as_audit_dict(
                        source_bet_id=source_bet_id,
                        mode=self._sports_event_settings.mode,
                        fallback_datetime_utc=fallback_datetime_utc,
                    )
                    if not self._sports_event_settings.store_raw_payload:
                        sports_event_audit["raw_payload"] = {}
                    if (
                        self._sports_event_settings.mode == "enabled"
                        and sports_result.accepted
                        and sports_result.event is not None
                    ):
                        event_datetime = sports_result.event.starts_at_utc
                        logger.info(
                            "Discord usou horario oficial do evento: message_id=%s provider=%s external_event_id=%s event_datetime_utc=%s confidence=%.4f",
                            message_id,
                            sports_result.event.provider,
                            sports_result.event.external_event_id,
                            event_datetime.isoformat(),
                            sports_result.confidence,
                        )
                    elif self._sports_event_settings.mode == "shadow":
                        logger.info(
                            "Sports shadow preservou horario da mensagem: message_id=%s candidato=%s confidence=%.4f reason=%s",
                            message_id,
                            (
                                sports_result.event.starts_at_utc.isoformat()
                                if sports_result.event is not None
                                else None
                            ),
                            sports_result.confidence,
                            sports_result.reason,
                        )
                except Exception as exc:
                    logger.exception(
                        "Identificacao esportiva falhou; horario da mensagem sera preservado. message_id=%s",
                        message_id,
                    )
                    sports_event_audit = _sports_fallback_audit(
                        source_bet_id=source_bet_id,
                        mode=self._sports_event_settings.mode,
                        sport=incoming.sport,
                        event_name=incoming.event,
                        fallback_datetime_utc=fallback_datetime_utc,
                        reason=f"unexpected_error:{type(exc).__name__}",
                    )
        tip = ParsedTelegramTip(
            tipster=incoming.tipster_name,
            event_datetime=event_datetime,
            sport=incoming.sport,
            league=incoming.league,
            pick=_pick_label(incoming.event, incoming.pick),
            odd=incoming.odd,
            stake=stake_decision.stake,
            bookmaker=incoming.bookmaker,
            source_bet_id=source_bet_id,
            event=incoming.event,
            extra_note=incoming.extra_note,
            is_accumulator=is_accumulator,
        )

        inserted = self._store.enqueue_signal(
            guild_id=guild_id,
            channel_id=channel_id,
            message_id=message_id,
            signal_sender_id=int(message.author.id),
            reacting_user_id=reacting_user_id,
            tip=tip,
            raw_message=incoming.text,
            source_bookmaker_name=incoming.source_bookmaker,
            source_tipster_name=incoming.source_tipster_name,
        )
        if not inserted:
            logger.info("Sinal Discord duplicado ignorado apos enqueue: source_bet_id=%s", source_bet_id)
            return
        if sports_event_audit is not None:
            try:
                self._store.record_sports_event_match(sports_event_audit)
            except Exception:
                logger.exception(
                    "Falha ao persistir auditoria esportiva; aposta continuara normalmente. source_bet_id=%s",
                    source_bet_id,
                )

        reaction_label = "coracao" if is_accumulator else "thumbs-up"
        logger.info(
            "Sinal Discord enfileirado por %s do admin: source_bet_id=%s guild_id=%s channel_id=%s message_id=%s",
            reaction_label,
            source_bet_id,
            guild_id,
            channel_id,
            message_id,
        )
        await self.process_due_jobs_once()

    def _read_peixe_signal(self, message: Any, message_id: int) -> _IncomingSignal | None:
        """Sinal do canal PeixeEsperto (formato 🏠🆚📌🏷 ou SOBRECARGA)."""

        text = str(message.content or "").strip()
        if not text:
            logger.info("Discord ignorado: mensagem sem texto. message_id=%s", message_id)
            return None
        logger.info("Discord mensagem recebida message_id=%s text=%r", message_id, text)
        is_signal = is_external_signal_message(text, signal_marker_pattern=ODD_CHANGED_MARKER_PATTERN)
        logger.info("Discord mensagem parse check: message_id=%s is_signal=%s", message_id, is_signal)
        if not is_signal:
            logger.info("Discord ignorado: mensagem nao tem marcador/campos de sinal. message_id=%s", message_id)
            return None

        try:
            signal = parse_external_signal(
                text,
                bookmaker_aliases=self._settings.bookmaker_aliases,
                signal_marker_pattern=ODD_CHANGED_MARKER_PATTERN,
            )
        except UserbotSignalParseError as exc:
            logger.info("Discord ignorado: mensagem fora do padrao. message_id=%s error=%s", message_id, exc)
            return None

        return _IncomingSignal(
            text=text,
            bookmaker=signal.bookmaker,
            source_bookmaker=signal.source_bookmaker,
            event=signal.event,
            sport=signal.sport,
            league=signal.league,
            pick=signal.pick,
            odd=signal.odd,
            fair_odd=signal.fair_odd,
            event_datetime=signal.event_datetime,
            extra_note=signal.note(str(message.channel.id) if getattr(message, "channel", None) else "", message_id),
            source_tipster_name=signal.admin,
            tipster_name=self._settings.destination_tipster_name,
            peixe=signal,
        )

    async def _read_selenty_signal(self, message: Any, message_id: int) -> _IncomingSignal | None:
        """Sinal do canal SelentyAPP (webhook; texto ou embed)."""

        allowed = {int(item) for item in (getattr(self._settings, "selenty_webhook_ids", ()) or ())}
        authors = {
            int(item)
            for item in (getattr(message, "webhook_id", None), getattr(getattr(message, "author", None), "id", None))
            if item is not None
        }
        if allowed and not (authors & allowed):
            logger.info(
                "SelentyAPP ignorado: mensagem nao veio do webhook configurado. message_id=%s autores=%s",
                message_id,
                sorted(authors),
            )
            return None

        text = message_text_from_parts(getattr(message, "content", None), getattr(message, "embeds", None) or ())
        if not text.strip():
            logger.info("SelentyAPP ignorado: mensagem sem texto nem embed. message_id=%s", message_id)
            return None
        logger.info("SelentyAPP mensagem recebida message_id=%s text=%r", message_id, text)
        try:
            signal = parse_selenty_signal(
                text,
                received_at=_message_datetime(getattr(message, "created_at", None)),
                bookmaker_aliases=self._settings.bookmaker_aliases,
            )
        except SelentySignalParseError as exc:
            logger.info("SelentyAPP ignorado: sinal fora do padrao. message_id=%s error=%s", message_id, exc)
            jump_url = getattr(message, "jump_url", None)
            await self._send_admin_dm(
                f"⚠️ Não consegui ler este sinal do canal {SELENTY_SOURCE_NAME} ({exc}). Nada foi planilhado."
                + (f"\n{jump_url}" if jump_url else "")
            )
            return None

        event_datetime = None
        if signal.event_datetime is not None:
            event_datetime = _as_local_naive(signal.event_datetime, self._base_settings.timezone)
        return _IncomingSignal(
            text=text,
            bookmaker=signal.bookmaker,
            source_bookmaker=signal.bookmaker_display,
            event=signal.event,
            sport=signal.sport,
            league=None,
            pick=signal.pick,
            odd=signal.odd,
            fair_odd=signal.fair_odd_note_value,
            event_datetime=event_datetime,
            extra_note=signal.note(),
            source_tipster_name=signal.source_name,
            tipster_name=self._selenty_tipster_name(),
            dm_notes=self._selenty_dm_notes(signal),
            selenty=signal,
        )

    def _selenty_dm_notes(self, signal: SelentySignal) -> list[str]:
        """Contexto do sinal SelentyAPP exibido na DM de confirmacao."""

        notes = [f"📡 Sinal {signal.source_name} ({signal.bookmaker_display})"]
        ev_text = f"{signal.ev_label} {signal.ev_lines[0]}" if signal.ev_label and signal.ev_lines else None
        if signal.edge_label and signal.edge_lines:
            edge_text = f"{signal.edge_label.lower()} {signal.edge_lines[0]}"
            ev_text = f"{ev_text} · {edge_text}" if ev_text else edge_text
        if signal.fair_odd is not None:
            notes.append(f"⚖️ Odd justa {_format_decimal_br(signal.fair_odd)}" + (f" · {ev_text}" if ev_text else ""))
        else:
            notes.append("⚖️ Sem odd justa (sinal sem referência).")
        if signal.status:
            if _is_warning_status(signal.status):
                notes.append(f"⚠️ Sinal marcado como {signal.status} no canal.")
            else:
                notes.append(f"ℹ️ Status no canal: {signal.status}.")
        if signal.event_datetime is not None and event_started(signal.event_datetime, self._base_settings.timezone):
            notes.append(
                "⏰ Atenção: o jogo já começou "
                f"({_format_local_datetime(signal.event_datetime, self._base_settings.timezone)})."
            )
        elif signal.started:
            notes.append("⏰ Atenção: o sinal indica jogo já iniciado.")
        ev = signal.monetary_ev_percent
        if ev is not None and ev < 0:
            notes.append(f"📉 EV negativo no sinal ({_format_percent_br(ev)}).")
        if signal.indicative:
            notes.append("ℹ️ Sinal só indicativo: sem EV monetário.")
        if signal.has_commission:
            commission = f" {_format_decimal_br(signal.commission_percent)}%" if signal.commission_percent else ""
            notes.append(
                f"💸 Casa com comissão{commission}: planilhada com a odd líquida "
                f"{_format_decimal_br(signal.odd)} (bruta {_format_decimal_br(signal.odd_gross)})."
            )
        if signal.odd_without_boost:
            notes.append(
                f"🚀 Superodd {_format_decimal_br(signal.odd)} (sem turbo {_format_decimal_br(signal.odd_without_boost)})."
            )
        if not signal.sport_detected:
            notes.append("❓ Esporte não identificado pelo emoji; planilhado como Futebol.")
        if signal.footer_warnings:
            notes.append("⚠️ " + "; ".join(signal.footer_warnings))
        return notes

    async def _selenty_stake_decision(self, signal: SelentySignal) -> StakeDecision | None:
        """Stake em R$ a partir do % da banca (sugerido, ¼ Kelly ou padrao)."""

        plan = plan_stake_percent(
            signal,
            fallback_percent=float(getattr(self._settings, "selenty_fallback_stake_percent", 0.5)),
            max_kelly_percent=float(getattr(self._settings, "selenty_max_kelly_percent", 1.0)),
        )
        capital, bankroll_kind = await self._stake_bankroll_for(signal.bookmaker, signal.bookmaker_display)
        if capital is None:
            logger.warning("SelentyAPP sem capital da banca para calcular stake: %s", plan.description)
            await self._send_admin_dm(
                f"❌ Sinal {SELENTY_SOURCE_NAME} NÃO planilhado: não consegui ler o capital da banca "
                f"no Bet-Analytix para calcular a stake ({plan.description}).\n"
                f"Evento: {signal.event}\nPick: {signal.pick}\n"
                "Tire e coloque o 👍 de novo em alguns instantes."
            )
            return None
        stake = stake_from_percent(plan.percent, capital)
        note = f"{plan.description} × banca {bankroll_kind} {_format_brl(capital)} = {_format_brl(stake)}"
        multiplier = float(self._settings.stake_multiplier or 1.0)
        if self._settings.stake_mode == STAKE_MODE_MULTIPLIER and multiplier > 0 and multiplier != 1.0:
            stake = round(stake * multiplier, 2)
            note += f" × {multiplier:g} = {_format_brl(stake)}"
        limit_rule = matching_stake_limit(
            tuple(getattr(self._settings, "stake_limits", ()) or ()),
            (signal.bookmaker, signal.bookmaker_display),
            signal.odd,
            _is_superodd(signal),
        )
        if limit_rule is not None and stake > limit_rule.limit:
            stake = round(limit_rule.limit, 2)
            note += f" → limitada a {_format_brl(stake)} (limite da {limit_rule.describe()})"
        return StakeDecision(max(stake, 0.01), note)

    # ------------------------------------------------------------------
    # Canal do Lemos

    async def _read_lemos_message(self, message: Any, message_id: int) -> LemosSignal | LemosStakeUpdate | None:
        """Sinal, ajuste de stake ou None (conversa / outro autor)."""

        allowed = {int(item) for item in (getattr(self._settings, "lemos_webhook_ids", ()) or ())}
        authors = {
            int(item)
            for item in (getattr(message, "webhook_id", None), getattr(getattr(message, "author", None), "id", None))
            if item is not None
        }
        if allowed and not (authors & allowed):
            logger.info("Lemos ignorado: mensagem nao veio do webhook configurado. message_id=%s autores=%s", message_id, sorted(authors))
            return None
        text = message_text_from_parts(getattr(message, "content", None), getattr(message, "embeds", None) or ())
        logger.info("Lemos mensagem recebida message_id=%s text=%r", message_id, text)
        try:
            return parse_lemos_message(text, received_at=_message_datetime(getattr(message, "created_at", None)))
        except LemosNotASignal:
            logger.info("Lemos ignorado: mensagem sem sinal (conversa). message_id=%s", message_id)
            return None
        except LemosSignalParseError as exc:
            logger.info("Lemos ignorado: sinal fora do padrao. message_id=%s error=%s", message_id, exc)
            jump_url = getattr(message, "jump_url", None)
            await self._send_admin_dm(
                f"⚠️ Não consegui ler este sinal do {LEMOS_SOURCE_NAME} ({exc}). Nada foi planilhado."
                + (f"\n{jump_url}" if jump_url else "")
            )
            return None

    def _lemos_incoming(self, signal: LemosSignal, message: Any, odd_from_dm: bool) -> _IncomingSignal:
        if signal.closes_at is not None:
            event_datetime = _as_local_naive(signal.closes_at, self._base_settings.timezone)
        else:
            # Sinal curto: sem horario no texto, vale a hora da mensagem.
            event_datetime = _as_local_naive(_message_datetime(getattr(message, "created_at", None)), self._base_settings.timezone)
        notes = [f"📡 Sinal {signal.source_name} ({' · '.join(signal.bookmakers)})"]
        if odd_from_dm:
            notes.append(f"🎯 Odd informada por você: {_format_decimal_br(signal.odd)}")
        if signal.closes_at is not None:
            when = _format_local_datetime(signal.closes_at, self._base_settings.timezone)
            if event_started(signal.closes_at, self._base_settings.timezone):
                notes.append(f"⏰ Atenção: o sinal já fechou ({when}).")
            else:
                notes.append(f"⏰ Aberto até {when}.")
        if signal.kind == "curto":
            notes.append("ℹ️ Sinal curto: o jogo e o horário não vêm no texto; planilhado com a hora da mensagem.")
            if signal.sport_detected:
                notes.append(f"🏅 Esporte deduzido pelo texto: {signal.sport}.")
            else:
                notes.append("❓ Esporte não identificado pelo texto; planilhado como Outro esporte.")
        if signal.is_accumulator:
            notes.append(f"👥 Múltipla: planilhada como múltipla (odd total {_format_decimal_br(signal.odd)}).")
        if len(signal.bookmakers) > 1:
            notes.append(f"🏠 Planilhado na {signal.bookmaker} (também em: {', '.join(signal.bookmakers[1:])}).")
        return _IncomingSignal(
            text=signal.raw_text,
            bookmaker=signal.bookmaker,
            source_bookmaker=" · ".join(signal.bookmakers),
            event=signal.event,
            sport=signal.sport,
            league=None,
            pick=signal.pick,
            odd=float(signal.odd),
            fair_odd=None,
            event_datetime=event_datetime,
            extra_note=signal.note(odd_from_dm=odd_from_dm),
            source_tipster_name=signal.source_name,
            tipster_name=self._lemos_tipster_name(),
            dm_notes=notes,
            lemos=signal,
        )

    def _lemos_tipster_name(self) -> str:
        return (getattr(self._settings, "lemos_tipster_name", None) or LEMOS_SOURCE_NAME).strip()

    def _lemos_unit_label(self) -> str:
        fixed = getattr(self._settings, "lemos_unit_brl", None)
        if fixed:
            return f"1u = {_format_brl(fixed)}"
        return f"1u = {getattr(self._settings, 'lemos_unit_percent', 1.0):g}% da banca"

    async def _lemos_stake_decision(self, signal: LemosSignal) -> StakeDecision | None:
        """Stake = unidades x valor da unidade, limitada pelo limite do sinal e pelas regras da casa."""

        fixed_unit = getattr(self._settings, "lemos_unit_brl", None)
        if fixed_unit:
            unit_value = float(fixed_unit)
            unit_label = "valor fixo da unidade"
        else:
            capital, bankroll_kind = await self._stake_bankroll_for(signal.bookmaker, *signal.bookmakers)
            if capital is None:
                await self._send_admin_dm(
                    f"❌ Sinal {LEMOS_SOURCE_NAME} NÃO planilhado: não consegui ler a banca para calcular "
                    f"{signal.units_text}.\nPick: {signal.pick}\nTire e coloque o 👍 de novo em alguns instantes."
                )
                return None
            percent = float(getattr(self._settings, "lemos_unit_percent", 1.0))
            unit_value = round(capital * percent / 100, 2)
            unit_label = f"{percent:g}% da banca {bankroll_kind} {_format_brl(capital)}"
        multiplier = float(self._settings.stake_multiplier or 1.0)
        if self._settings.stake_mode == STAKE_MODE_MULTIPLIER and multiplier > 0 and multiplier != 1.0:
            unit_value = round(unit_value * multiplier, 2)
            unit_label += f" × {multiplier:g}"

        limit_brl = None
        limit_label = None
        if signal.limit_amount is not None:
            if signal.limit_currency == LEMOS_USD:
                rate = await asyncio.to_thread(self._usd_brl_rate_provider.get_rate)
                if rate:
                    limit_brl = round(signal.limit_amount * rate, 2)
                    limit_label = f"US$ {_format_decimal_br(signal.limit_amount)} × {rate:.2f}".replace(".", ",")
                else:
                    logger.warning("Sem cotacao USD/BRL; limite em dolar do sinal Lemos nao aplicado.")
            else:
                limit_brl = float(signal.limit_amount)
        result = compute_lemos_stake(signal.units, unit_value, unit_label, limit_brl, limit_label)
        stake, note = result.stake, result.note
        rule = matching_stake_limit(
            tuple(getattr(self._settings, "stake_limits", ()) or ()),
            (signal.bookmaker, *signal.bookmakers),
            float(signal.odd or 0),
            False,
        )
        if rule is not None and stake > rule.limit:
            stake = round(rule.limit, 2)
            note += f" → limitada a {_format_brl(stake)} (limite da {rule.describe()})"
        return StakeDecision(max(stake, 0.01), note)

    async def _ask_lemos_odd(
        self,
        signal: LemosSignal,
        guild_id: int,
        channel_id: int,
        message: Any,
        reacting_user_id: int,
        is_accumulator: bool,
    ) -> None:
        """Sinal curto sem odd no texto: pergunta a odd na DM e planilha quando responderem."""

        limit = f" (limite {signal.limit_text()})" if signal.limit_amount is not None else ""
        jump_url = getattr(message, "jump_url", None)
        text = (
            f"🎯 Sinal do {LEMOS_SOURCE_NAME} sem odd no texto (ela só aparece na foto):\n"
            f"Pick: {signal.pick}\n"
            f"Casa: {' · '.join(signal.bookmakers)}\n"
            f"Stake: {signal.units_text}{limit}\n\n"
            "💬 Responda a esta mensagem com a odd (ex.: 1.85) que eu planilho."
            + (f"\n{jump_url}" if jump_url else "")
        )
        sent = await self._send_admin_dm_message(text)
        if sent is None:
            return
        self._store.record_lemos_odd_prompt(
            dm_message_id=int(sent.id),
            guild_id=guild_id,
            channel_id=channel_id,
            message_id=int(message.id),
            reacting_user_id=reacting_user_id,
            is_accumulator=is_accumulator or signal.is_accumulator,
        )
        logger.info("Lemos: odd pedida na DM para message_id=%s (dm=%s).", message.id, sent.id)

    async def _handle_lemos_odd_reply(self, message: discord.Message, prompt: sqlite3.Row) -> None:
        if prompt["answered_at_ts"]:
            await self._safe_dm_reply(message, "ℹ️ Esse sinal já recebeu a odd e foi enviado para planilhar.")
            return
        odd = _parse_reply_odd(message.content)
        if odd is None:
            await self._safe_dm_reply(message, "⚠️ Não entendi a odd. Responda só com o número, por exemplo: 1.85")
            return
        self._store.mark_lemos_odd_prompt_answered(int(prompt["dm_message_id"]))
        await self._safe_dm_reply(message, f"✅ Odd {_format_decimal_br(odd)} recebida. Planilhando…")
        await self._process_thumb_message(
            int(prompt["guild_id"]),
            int(prompt["channel_id"]),
            int(prompt["message_id"]),
            int(prompt["reacting_user_id"]),
            bool(prompt["is_accumulator"]),
            SOURCE_LEMOS,
            odd_override=odd,
        )

    async def _apply_lemos_stake_update(self, update: LemosStakeUpdate, guild_id: int, message: Any) -> None:
        """👍 em "Add +1u, totalizando 3u": ajusta a stake da aposta do sinal respondido."""

        ref = update.reply_to
        if ref is None:
            return
        job = self._store.get_job_by_message(ref.guild_id or guild_id, ref.channel_id, ref.message_id)
        if job is None or str(job["status"]) != "done" or not job["bet_analytix_bet_id"]:
            await self._send_admin_dm(
                f"ℹ️ Ajuste de stake do {LEMOS_SOURCE_NAME} não aplicado: o sinal respondido ainda não foi "
                "planilhado por você. Reaja 👍 no sinal original primeiro."
                + (f"\n{getattr(message, 'jump_url', '')}" if getattr(message, "jump_url", None) else "")
            )
            return
        try:
            original = parse_lemos_message(str(job["raw_message"] or ""))
        except LemosSignalParseError:
            original = None
        if not isinstance(original, LemosSignal):
            await self._send_admin_dm(f"⚠️ Não consegui reler o sinal original para ajustar a stake (aposta {job['bet_analytix_bet_id']}).")
            return
        payload = json.loads(str(job["payload_json"]))
        total_units = update.total_units
        if total_units is None and update.added_units is not None:
            total_units = original.units + update.added_units
        if total_units is None:
            return
        adjusted = replace(
            original,
            units=float(total_units),
            units_text=f"{_format_decimal_br(total_units)}u (ajuste do canal)",
            odd=float(payload.get("odd") or original.odd or 0) or None,
        )
        decision = await self._lemos_stake_decision(adjusted)
        if decision is None:
            return
        bet_id = int(job["bet_analytix_bet_id"])
        try:
            await asyncio.to_thread(self._writer.update_bet_stake, bet_id, decision.stake)
        except Exception as exc:
            logger.exception("Falha ao ajustar stake Lemos bet_id=%s.", bet_id)
            await self._send_admin_dm(f"❌ Não consegui ajustar a stake da aposta {bet_id} no Bet-Analytix: {exc}")
            return
        logger.info("Lemos: stake ajustada bet_id=%s total=%su stake=%.2f", bet_id, total_units, decision.stake)
        await self._send_admin_dm(
            f"✅ Stake ajustada pelo {LEMOS_SOURCE_NAME} (ID {bet_id}): {original.pick}\n💰 {decision.note}."
        )

    async def _send_admin_dm_message(self, text: str) -> Any:
        if self._settings.admin_user_id is None:
            return None
        try:
            user = await self.fetch_user(self._settings.admin_user_id)
            return await user.send(text)
        except Exception:
            logger.exception("Falha ao enviar DM ao admin.")
            return None

    async def _notify_discord_success(
        self,
        tip: ParsedTelegramTip,
        bet_analytix_bet_id: int | None,
        already_exists: bool,
        job_id: int | None = None,
        raw_message: str = "",
        source: str = SOURCE_PEIXE,
    ) -> None:
        """Envia DM no Discord para o admin confirmando a aposta planilhada."""

        if not self._settings.notify_dm_on_success or self._settings.admin_user_id is None:
            return
        try:
            user = await self.fetch_user(self._settings.admin_user_id)
            if user is None:
                logger.warning("Nao foi possivel encontrar usuario Discord admin=%s para DM.", self._settings.admin_user_id)
                return
            status = "ja existia" if already_exists else "criada"
            bookmaker_match = None
            match_lookup = getattr(self._writer, "last_bookmaker_match", None)
            if callable(match_lookup):
                try:
                    bookmaker_match = match_lookup(tip.bookmaker)
                except Exception:
                    bookmaker_match = None
            lines = [
                f"✅ Aposta {status} no Bet-Analytix",
                f"Tipster: {tip.tipster}",
                f"Evento: {tip.event}",
            ]
            if tip.league:
                applied = None
                applied_lookup = getattr(self._writer, "competition_applied", None)
                if callable(applied_lookup) and not already_exists:
                    try:
                        applied = applied_lookup(tip.source_bet_id)
                    except Exception:
                        applied = None
                suffix = " ⚠️ (não aplicado no Bet-Analytix)" if applied is False else ""
                lines.append(f"Campeonato: {tip.league}{suffix}")
            lines.append(
                f"Data/hora: {_format_local_datetime(tip.event_datetime, self._base_settings.timezone)}"
            )
            lines.extend(
                [
                    f"Pick: {tip.pick}",
                    f"Odd: {tip.odd}",
                    f"Stake: {_format_brl(tip.stake)}",
                    _bookmaker_line(tip.bookmaker, bookmaker_match),
                    f"ID Bet-Analytix: {bet_analytix_bet_id or 'N/A'}",
                ]
            )
            if bookmaker_match is not None and bookmaker_match.is_approximate:
                lines.append(
                    f"⚠️ Casa pareada por aproximação ({bookmaker_match.score:.0f}%): "
                    f"'{tip.bookmaker}' → '{bookmaker_match.bookmaker_name}'. "
                    "Se estiver errada, clique no ❌ e avise para cadastrarmos o alias."
                )
            warnings = self._dm_notes.pop(tip.source_bet_id, [])
            warnings.extend(self._dm_warnings(tip, job_id, raw_message, source))
            if warnings:
                lines.append("")
                lines.extend(warnings)
            has_bet = bet_analytix_bet_id is not None and job_id is not None
            can_adjust_stake = has_bet and not tip.is_accumulator
            if can_adjust_stake:
                lines.extend(
                    [
                        "",
                        "💬 Deseja colocar um valor diferente da stake? Responda a esta mensagem "
                        "com o valor: R$43 (reais) ou $8 (dólares). Se a odd mudou: R$43 @2.05",
                    ]
                )
            if has_bet and not already_exists:
                lines.append(f"{CANCEL_EMOJI} Para desplanilhar esta aposta, clique no {CANCEL_EMOJI} abaixo.")
            sent = await user.send("\n".join(lines))
            if has_bet:
                self._store.record_stake_prompt(
                    dm_message_id=int(sent.id),
                    job_id=int(job_id),
                    source_bet_id=tip.source_bet_id,
                    bet_analytix_bet_id=int(bet_analytix_bet_id),
                )
            if has_bet and not already_exists:
                try:
                    await sent.add_reaction(CANCEL_EMOJI)
                except Exception:
                    logger.exception("Falha ao adicionar reacao de desplanilhar na DM.")
            logger.info("DM de confirmacao enviada para admin=%s source_bet_id=%s.", self._settings.admin_user_id, tip.source_bet_id)
        except Exception:
            logger.exception("Falha ao enviar DM de confirmacao no Discord para source_bet_id=%s.", tip.source_bet_id)

    async def _notify_success(
        self,
        tip: ParsedTelegramTip,
        guild_id: str,
        channel_id: str,
        message_id: int,
        bet_analytix_bet_id: int | None,
        already_exists: bool,
    ) -> None:
        """Envia confirmacao Telegram sem afetar a fila principal."""

        if self._notifier is None:
            return
        try:
            await asyncio.to_thread(
                self._notifier.send_planilha_success,
                tip,
                f"discord:{guild_id}:{channel_id}",
                message_id,
                bet_analytix_bet_id,
                already_exists,
            )
            logger.info(
                "Confirmacao Telegram enviada para source_bet_id=%s bet_analytix_bet_id=%s.",
                tip.source_bet_id,
                bet_analytix_bet_id,
            )
        except Exception:
            logger.exception(
                "Falha ao enviar confirmacao Telegram para source_bet_id=%s; aposta continua marcada como planilhada.",
                tip.source_bet_id,
            )
            await self._alert_async(
                "Falha ao enviar confirmacao do Discord",
                f"source_bet_id={tip.source_bet_id}",
                f"discord_confirm_{tip.source_bet_id}",
            )

    def _record_heartbeat(self) -> None:
        try:
            self._store.set_metadata("discord_heartbeat_ts", str(int(time.time())))
        except Exception:
            logger.exception("Nao foi possivel gravar heartbeat do Discord.")

    async def _bankroll_report_scheduler(self) -> None:
        """Aguarda ate o horario configurado e envia o relatorio diario."""

        if self._bankroll_settings is None or not self._bankroll_settings.enabled:
            return

        await self.wait_until_ready()

        while not self.is_closed():
            try:
                seconds_until_next = self._seconds_until_bankroll_report()
                if seconds_until_next > 0:
                    logger.info("Proximo relatorio de bankroll em %.1f segundos.", seconds_until_next)
                    await asyncio.sleep(seconds_until_next)

                if self.is_closed():
                    return

                await self._send_bankroll_report()
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.exception("Falha no scheduler de relatorio de bankroll.")
                await self._alert_async("Falha scheduler bankroll", str(exc), "bankroll_scheduler_error")
                await asyncio.sleep(3600)

    def _seconds_until_bankroll_report(self) -> float:
        """Calcula quantos segundos faltam para o proximo envio (UTC)."""

        from datetime import datetime, timedelta, timezone

        time_str = self._bankroll_settings.report_time_utc if self._bankroll_settings else "03:00"
        try:
            hour, minute = map(int, time_str.split(":", 1))
        except ValueError:
            hour, minute = 3, 0

        now = datetime.now(timezone.utc)
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        return (target - now).total_seconds()

    async def _send_bankroll_report(self) -> None:
        """Coleta dados e envia o relatorio diario por DM ao admin."""

        from datetime import datetime, timezone

        if self._bankroll_controller is None or self._bankroll_settings is None:
            return
        if not self._bankroll_settings.report_dm_on or self._settings.admin_user_id is None:
            return

        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self._store.get_report_for_date(today) is not None:
            logger.info("Relatorio de bankroll de %s ja foi enviado.", today)
            return

        try:
            self._bankroll_controller.sync_green_bets()
        except Exception as exc:
            logger.exception("Falha ao sincronizar greens antes do relatorio.")
            await self._alert_async("Falha ao sincronizar greens", str(exc), "green_sync_before_report_error")

        try:
            report = self._bankroll_controller.build_report()
        except Exception as exc:
            logger.exception("Falha ao montar relatorio de bankroll.")
            await self._alert_async("Falha ao montar relatorio bankroll", str(exc), "bankroll_report_build_error")
            return

        from discord_bankroll_commands import _format_report_message

        text = _format_report_message(self._bankroll_controller, report)
        user = await self.fetch_user(self._settings.admin_user_id)
        if user is None:
            logger.warning("Nao foi possivel enviar relatorio: admin nao encontrado.")
            return

        try:
            await user.send(text)
            self._store.mark_report_sent(today, json.dumps({"sent": True}))
            logger.info("Relatorio diario de bankroll enviado para admin=%s.", self._settings.admin_user_id)
        except Exception:
            logger.exception("Falha ao enviar relatorio de bankroll por DM.")

    async def _green_bet_sync_scheduler(self) -> None:
        """Sincroniza apostas green a cada hora."""

        if self._bankroll_controller is None:
            return

        await self.wait_until_ready()

        while not self.is_closed():
            try:
                green_count, green_total, red_count, red_total = await asyncio.to_thread(self._bankroll_controller.sync_green_bets)
                if green_count > 0 or red_count > 0:
                    logger.info(
                        "Scheduler sincronizou %s greens (R$ %s) e %s reds (R$ %s).",
                        green_count,
                        green_total,
                        red_count,
                        red_total,
                    )
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.exception("Falha na sincronizacao automatica de greens.")
                await self._alert_async("Falha sync greens", str(exc), "green_sync_error")

            await asyncio.sleep(3600)

    async def _peixeesperto_result_sync_scheduler(self) -> None:
        """Sincroniza resultados do PeixeEsperto periodicamente."""

        if self._peixeesperto_sync is None:
            return

        await self.wait_until_ready()

        while not self.is_closed():
            try:
                updated, ambiguous, already_resolved, ignored = await asyncio.to_thread(self._peixeesperto_sync.sync_once)
                if updated > 0 or ambiguous > 0 or already_resolved > 0:
                    logger.info(
                        "PeixeEsperto scheduler: %s atualizadas, %s ambiguas, %s ja resolvidas, %s ignoradas.",
                        updated,
                        ambiguous,
                        already_resolved,
                        ignored,
                    )
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.exception("Falha na sincronizacao de resultados PeixeEsperto.")
                await self._alert_async("Falha sync PeixeEsperto", str(exc), "peixeesperto_sync_error")

            interval = self._peixeesperto_settings.sync_interval_seconds if self._peixeesperto_settings else 300
            await asyncio.sleep(max(60, interval))

    async def _sports_event_recheck_scheduler(self) -> None:
        """Reconsulta eventos vinculados e atualiza somente mudanças seguras."""

        if self._sports_event_service is None or self._sports_event_settings is None:
            return
        await self.wait_until_ready()

        while not self.is_closed():
            try:
                rows = self._store.get_due_sports_event_matches(limit=50)
                for row in rows:
                    await self._refresh_sports_event_match(row)
                if rows:
                    logger.info(
                        "Sports event recheck processou %s vinculos; metrics=%s",
                        len(rows),
                        json.dumps(
                            self._sports_event_service.metrics_snapshot(),
                            ensure_ascii=False,
                            sort_keys=True,
                        ),
                    )
            except asyncio.CancelledError:
                return
            except Exception:
                logger.exception(
                    "Falha no scheduler de reconsulta esportiva; fluxo principal permanece ativo."
                )
            await asyncio.sleep(
                max(
                    60,
                    self._sports_event_settings.recheck_scheduler_interval_seconds,
                )
            )

    async def _refresh_sports_event_match(self, row: sqlite3.Row) -> None:
        if self._sports_event_service is None or self._sports_event_settings is None:
            return
        source_bet_id = int(row["source_bet_id"])
        provider = str(row["provider"])
        external_event_id = str(row["external_event_id"])
        try:
            payload = json.loads(str(row["payload_json"]))
            tip = tip_from_payload(payload)
            event = await asyncio.to_thread(
                self._sports_event_service.refresh_event,
                provider_name=provider,
                external_event_id=external_event_id,
            )
            if event is None:
                raise RuntimeError("provider_nao_retornou_evento")

            next_check = self._sports_event_service.next_recheck_timestamp(
                event.starts_at_utc,
                event.status,
            )
            previous = datetime.fromisoformat(str(row["starts_at_utc"]))
            applied_value = row["applied_starts_at_utc"] or row["starts_at_utc"]
            applied_datetime = datetime.fromisoformat(str(applied_value))
            changed = abs(
                (
                    event.starts_at_utc
                    - _datetime_as_utc(applied_datetime, "UTC")
                ).total_seconds()
            ) >= 60
            blocked_status = str(event.status or "").casefold() in {
                "cancelled",
                "canceled",
                "canc",
                "postponed",
                "pst",
                "suspended",
                "susp",
                "abandoned",
                "abd",
                "finished",
                "ft",
                "completed",
            }
            action = "checked_no_change"
            if changed and not blocked_status and not tip.is_accumulator:
                await asyncio.to_thread(
                    self._writer.update_bet_datetime,
                    int(row["bet_analytix_bet_id"]),
                    event.starts_at_utc,
                )
                action = "bet_datetime_updated"
                logger.info(
                    "Sports event reagendado no Bet-Analytix: source_bet_id=%s provider=%s external_event_id=%s old=%s new=%s",
                    source_bet_id,
                    provider,
                    external_event_id,
                    previous.isoformat(),
                    event.starts_at_utc.isoformat(),
                )
            elif changed and tip.is_accumulator:
                action = "accumulator_change_not_applied"
            elif blocked_status:
                action = "status_change_not_applied"

            self._store.record_sports_event_refresh(
                source_bet_id=source_bet_id,
                starts_at_utc=event.starts_at_utc.isoformat(),
                event_status=event.status,
                next_check_at_ts=next_check,
                action=action,
                applied_datetime_updated=action == "bet_datetime_updated",
                details={
                    "changed": changed,
                    "blocked_status": blocked_status,
                    "is_accumulator": tip.is_accumulator,
                },
            )
        except Exception as exc:
            retry_at = int(time.time()) + max(
                300,
                self._sports_event_settings.recheck_within_24h_seconds,
            )
            self._store.record_sports_event_refresh_error(
                source_bet_id,
                f"{type(exc).__name__}: {exc}",
                retry_at,
            )
            logger.warning(
                "Sports event recheck adiado: source_bet_id=%s provider=%s error_type=%s",
                source_bet_id,
                provider,
                type(exc).__name__,
            )

    async def _alert_async(self, title: str, details: str | None, dedupe_key: str) -> None:
        if self._alerter is not None:
            await asyncio.to_thread(self._alerter.send, title, details, dedupe_key)


def _is_bookmaker_not_found_error(error_message: str) -> bool:
    """Detecta erro de casa de aposta nao encontrada no catalogo do Bet-Analytix."""

    return "Casa não encontrada no catálogo do Bet-Analytix" in error_message


def _is_unrecoverable_error(error_message: str) -> bool:
    """Detecta erros que nao serao resolvidos com retry (ex: esporte invalido)."""

    return "Esporte não mapeado para ID do Bet-Analytix" in error_message


async def main_async(env_path: str | Path = ".env") -> None:
    """Inicializa o bot Discord e mantem o listener online."""

    base_settings = load_settings(env_path)
    discord_settings = load_discord_reaction_settings(env_path)
    bankroll_settings = load_bankroll_settings(env_path)
    peixeesperto_settings = load_peixeesperto_settings(env_path)
    sports_event_settings = load_sports_event_settings(env_path)
    configure_logging(discord_settings.log_level)
    validate_discord_reaction_settings(discord_settings)

    if not discord_settings.enabled:
        logger.info("DISCORD_REACTION_BOT_ENABLED=false; cliente Discord nao sera iniciado.")
        return

    store = DiscordSignalStore(discord_settings.sqlite_path)
    store.initialize()
    writer_settings = _writer_settings_for_discord(base_settings, discord_settings)
    writer = BetAnalytixWriter(writer_settings)
    alerter = OperationalAlerter(base_settings, "discord")
    notifier = (
        UserbotTelegramNotifier(base_settings, chat_id=discord_settings.notify_chat_id)
        if discord_settings.notify_on_success
        else None
    )
    peixeesperto_sync = (
        PeixeEspertoResultSync(
            settings=peixeesperto_settings,
            store=store,
            writer=writer,
            bookmaker_aliases=discord_settings.bookmaker_aliases,
            notifier=notifier,
            excluded_channel_ids=tuple(
                channel_id
                for channel_id in (discord_settings.selenty_channel_id, discord_settings.lemos_channel_id)
                if channel_id is not None and channel_id != discord_settings.channel_id
            ),
        )
        if peixeesperto_settings.enabled
        else None
    )
    sports_event_service: SportsEventService | None = None
    if sports_event_settings.enabled:
        sports_store = SportsScheduleStore(sports_event_settings.cache_path)
        sports_store.initialize()
        sports_event_service = SportsEventService(
            settings=sports_event_settings,
            store=sports_store,
        )
        logger.info(
            "Identificacao esportiva inicializada: mode=%s cache=%s providers=%s",
            sports_event_settings.mode,
            sports_event_settings.cache_path,
            ",".join(sports_event_service.available_providers) or "nenhum",
        )

    bankroll_controller: BankrollController | None = None
    if bankroll_settings.enabled:
        bankroll_controller = BankrollController(
            writer=writer,
            store=store,
            settings=bankroll_settings,
            timezone_name=base_settings.timezone,
        )
        logger.info("Modulo de bankroll habilitado: prefix=%s report_time_utc=%s", bankroll_settings.command_prefix, bankroll_settings.report_time_utc)
        try:
            green_count, green_total, red_count, red_total = bankroll_controller.sync_green_bets()
            logger.info(
                "Sincronizacao inicial: %s greens (R$ %s), %s reds (R$ %s)",
                green_count,
                green_total,
                red_count,
                red_total,
            )
        except Exception:
            logger.exception("Falha na sincronizacao inicial de greens; o scheduler tentara novamente.")

    client = DiscordSignalClient(
        base_settings=base_settings,
        discord_settings=discord_settings,
        store=store,
        writer=writer,
        notifier=notifier,
        alerter=alerter,
        bankroll_settings=bankroll_settings,
        bankroll_controller=bankroll_controller,
        peixeesperto_settings=peixeesperto_settings,
        peixeesperto_sync=peixeesperto_sync,
        sports_event_settings=sports_event_settings,
        sports_event_service=sports_event_service,
    )
    token = discord_settings.bot_token or discord_settings.user_token
    if not token:
        raise RuntimeError("DISCORD_BOT_TOKEN ou DISCORD_USER_TOKEN precisa estar configurado.")
    await client.start(str(token))


def main() -> None:
    """Ponto de entrada sincrono do listener Discord."""

    parser = argparse.ArgumentParser(description="Bot Discord para copiar sinais externos por reacao.")
    parser.add_argument(
        "--env-file",
        default=".env",
        help="Caminho do arquivo .env a ser usado (padrao: .env)",
    )
    args = parser.parse_args()

    try:
        asyncio.run(main_async(args.env_file))
    except KeyboardInterrupt:
        logger.info("Cliente Discord interrompido pelo usuario.")
    except Exception:
        logger.exception("Cliente Discord finalizou com erro fatal.")
        raise


def configure_logging(log_level: str) -> None:
    """Configura logs para operacao 24/7."""

    logging.basicConfig(
        level=getattr(logging, log_level, logging.INFO),
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )


def build_source_bet_id(guild_id: int, channel_id: int, message_id: int) -> int:
    """Gera ID inteiro estavel a partir da origem Discord."""

    digest = hashlib.blake2b(f"discord:{guild_id}:{channel_id}:{message_id}".encode("utf-8"), digest_size=7).digest()
    return int.from_bytes(digest, "big")


def _writer_settings_for_discord(base_settings: Settings, discord_settings: DiscordReactionSettings) -> Settings:
    """Adapta as configuracoes do writer para aceitar o tipster externo."""

    tipster_name = discord_settings.destination_tipster_name
    tipster_names = [tipster_name]
    for extra_name in (
        getattr(discord_settings, "selenty_tipster_name", None),
        getattr(discord_settings, "lemos_tipster_name", None),
    ):
        extra = (extra_name or "").strip()
        if extra and all(normalize(extra) != normalize(name) for name in tipster_names):
            tipster_names.append(extra)
    return replace(
        base_settings,
        target_tipster_name=tipster_name,
        target_tipster_names=tuple(tipster_names),
        target_tipster_id=None,
        target_tipster_ids=(),
        copytrade_use_source_tipster=True,
        copytrade_destination_tipster_name=tipster_name,
        copytrade_destination_tipster_id=None,
    )


def _bookmaker_line(signal_bookmaker: str, match: Any) -> str:
    resolved = getattr(match, "bookmaker_name", None) if match is not None else None
    if resolved and "".join(ch for ch in resolved.lower() if ch.isalnum()) != "".join(
        ch for ch in signal_bookmaker.lower() if ch.isalnum()
    ):
        return f"Bookmaker: {signal_bookmaker} → {resolved}"
    return f"Bookmaker: {resolved or signal_bookmaker}"


def _format_brl(value: float) -> str:
    formatted = f"{float(value):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"R${formatted}"


_WARNING_STATUS_FRAGMENTS = ("FORA", "ENCERRAD", "RETIRAD", "CANCEL", "SUSPENS", "EXPIRAD", "INVALID")


def _is_warning_status(status: str) -> bool:
    """FORA DOS FILTROS, ENCERRADA, RETIRADA... (ATUALIZADO/REATIVADA sao so informativos)."""

    upper = normalize(status).upper()
    return any(fragment in upper for fragment in _WARNING_STATUS_FRAGMENTS)


def _is_superodd(signal: SelentySignal) -> bool:
    """Perfil "Superodds e promoções" ou odd com "sem turbo"."""

    return signal.odd_without_boost is not None or "superodd" in normalize(signal.profile or "")


def _parse_reply_odd(text: str | None) -> float | None:
    """Odd respondida na DM: "1.85", "1,85", "@1.85", "odd 1.85"."""

    import re as _re

    match = _re.search(r"(\d+(?:[.,]\d+)?)", str(text or ""))
    if not match:
        return None
    try:
        odd = float(match.group(1).replace(",", "."))
    except ValueError:
        return None
    return odd if 1.0 < odd < 1000 else None


def _bookmaker_key(name: str) -> str:
    """Nome da casa comparavel: "Bet25", "bet 25" e "BET25" sao iguais."""

    return "".join(char for char in normalize(name) if char.isalnum())


def _format_decimal_br(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{float(value):.3f}".rstrip("0").rstrip(".").replace(".", ",")


def _format_percent_br(value: float) -> str:
    return f"{float(value):+.1f}%".replace(".", ",")


def _as_local_naive(value: datetime, local_timezone_name: str) -> datetime:
    """Data/hora com fuso -> horario local sem fuso (padrao das tips do bot)."""

    if value.tzinfo is None:
        return value
    try:
        local_timezone = ZoneInfo(local_timezone_name)
    except Exception:
        local_timezone = ZoneInfo("America/Sao_Paulo")
    return value.astimezone(local_timezone).replace(tzinfo=None)


def _format_local_datetime(value: datetime, local_timezone_name: str) -> str:
    try:
        local_timezone = ZoneInfo(local_timezone_name)
    except Exception:
        local_timezone = ZoneInfo("America/Sao_Paulo")
    local_value = value.replace(tzinfo=local_timezone) if value.tzinfo is None else value.astimezone(local_timezone)
    return local_value.strftime("%d/%m/%Y %H:%M")


def _pick_label(event: str, pick: str) -> str:
    """Monta a selecao com contexto do evento sempre visivel."""

    cleaned_event = " ".join(event.strip().split())
    cleaned_pick = " ".join(pick.strip().split())
    if not cleaned_event:
        return cleaned_pick
    if not cleaned_pick:
        return cleaned_event
    return f"{cleaned_event}: {cleaned_pick}"


def _message_datetime(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _datetime_as_utc(value: datetime, local_timezone_name: str) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=ZoneInfo(local_timezone_name)).astimezone(timezone.utc)
    return value.astimezone(timezone.utc)


def _explicit_datetime_audit(
    *,
    source_bet_id: int,
    mode: str,
    sport: str,
    event_name: str,
    explicit_datetime_utc: datetime,
) -> dict[str, Any]:
    return {
        "source_bet_id": source_bet_id,
        "mode": mode,
        "match_status": "explicit_datetime",
        "match_reason": "signal_provided_event_datetime_preserved",
        "sport": sport,
        "signal_participants": _audit_participants(event_name),
        "normalized_signal_participants": None,
        "provider": None,
        "external_event_id": None,
        "participant_home": None,
        "participant_away": None,
        "normalized_event_participants": None,
        "competition": None,
        "country": None,
        "starts_at_utc": explicit_datetime_utc.isoformat(),
        "event_status": None,
        "confidence": 1.0,
        "participant_1_score": 1.0,
        "participant_2_score": 1.0,
        "second_best_confidence": None,
        "candidate_count": 0,
        "providers_consulted": [],
        "reasons": ["explicit_signal_datetime"],
        "from_cache": False,
        "fallback_datetime_utc": explicit_datetime_utc.isoformat(),
        "raw_payload": {},
    }


def _sports_fallback_audit(
    *,
    source_bet_id: int,
    mode: str,
    sport: str,
    event_name: str,
    fallback_datetime_utc: datetime,
    reason: str,
) -> dict[str, Any]:
    return {
        "source_bet_id": source_bet_id,
        "mode": mode,
        "match_status": "fallback",
        "match_reason": reason,
        "sport": sport,
        "signal_participants": _audit_participants(event_name),
        "normalized_signal_participants": None,
        "provider": None,
        "external_event_id": None,
        "participant_home": None,
        "participant_away": None,
        "normalized_event_participants": None,
        "competition": None,
        "country": None,
        "starts_at_utc": None,
        "event_status": None,
        "confidence": 0.0,
        "participant_1_score": 0.0,
        "participant_2_score": 0.0,
        "second_best_confidence": None,
        "candidate_count": 0,
        "providers_consulted": [],
        "reasons": [reason],
        "from_cache": False,
        "fallback_datetime_utc": fallback_datetime_utc.isoformat(),
        "raw_payload": {},
    }


def _audit_participants(event_name: str) -> list[str] | None:
    for marker in (" x ", " X ", " vs ", " VS "):
        parts = event_name.split(marker, 1)
        if len(parts) == 2 and all(part.strip() for part in parts):
            return [parts[0].strip(), parts[1].strip()]
    return None


def _extract_created_bet_id(response: list[dict[str, Any]]) -> int | None:
    if not response:
        return None
    value = response[0].get("id")
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _response_already_exists(response: list[dict[str, Any]]) -> bool:
    return any(bool(item.get("already_exists")) for item in response if isinstance(item, dict))


async def _cancel_task(task: asyncio.Task[None]) -> None:
    try:
        await task
    except asyncio.CancelledError:
        return


if __name__ == "__main__":
    main()
