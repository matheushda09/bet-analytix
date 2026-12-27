"""Orquestracao do redirecionador Telegram -> Discord."""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any

from telegram_forwarder_config import TelegramForwarderSettings
from telegram_forwarder_discord import DiscordForwarderClient
from telegram_forwarder_models import DiscordPayload
from telegram_forwarder_queue import ForwarderQueue
from telegram_forwarder_store import TelegramForwarderStore
from telegram_forwarder_telegram import TelegramForwarderClient
from telegram_forwarder_webhook import DiscordWebhookSender


logger = logging.getLogger(__name__)

DEFAULT_MESSAGE_WORKERS = 2
DEFAULT_COMMENT_WORKERS = 3


class TelegramForwarderCore:
    """Orquestra Telegram -> filas -> Discord com retry, workers paralelos e healthcheck."""

    def __init__(self, settings: TelegramForwarderSettings) -> None:
        self._settings = settings
        self._store = TelegramForwarderStore(settings.sqlite_path)
        self._store.initialize()

        # Fila separada para mensagens principais (com debounce de albuns).
        self._message_queue = ForwarderQueue(
            max_size=settings.queue_max_size,
            album_debounce_seconds=settings.album_debounce_seconds,
        )
        # Fila separada para comentarios, evitando que criacao de thread bloqueie sinais.
        self._comment_queue: asyncio.Queue[DiscordPayload] = asyncio.Queue(
            maxsize=settings.queue_max_size,
        )

        self._discord_client = DiscordForwarderClient(settings, self._store)
        # Rotas extras (chat do Telegram -> webhook), indexadas pelo chat de origem
        # e pelo grupo de comentarios.
        self._webhook_senders: dict[int, DiscordWebhookSender] = {}
        self._comment_senders: dict[int, DiscordWebhookSender] = {}
        for route in getattr(settings, "webhook_routes", ()) or ():
            sender = DiscordWebhookSender(route, settings, self._store, self._discord_client)
            self._webhook_senders[route.source_chat_id] = sender
            if route.comments_chat_id is not None:
                self._comment_senders[route.comments_chat_id] = sender
            logger.info(
                "Rota extra %s: chat Telegram %s -> webhook (comentarios: %s).",
                route.name,
                route.source_chat_id,
                route.comments_chat_id or "nao",
            )
        self._telegram_client = TelegramForwarderClient(
            settings,
            self._message_queue,
            self._comment_queue,
            self._discord_client,
            self._store,
            webhook_senders=self._webhook_senders,
        )
        self._tasks: list[asyncio.Task[Any]] = []
        self._shutdown_event = asyncio.Event()
        self._messages_forwarded = 0
        self._comments_forwarded = 0
        self._messages_failed = 0
        self._comments_failed = 0
        self._last_healthcheck = 0.0
        self._stats_lock = asyncio.Lock()

    async def run(self) -> None:
        """Inicia todos os componentes e aguarda interrupcao."""

        logger.info("Iniciando redirecionador Telegram -> Discord.")

        # Tarefa do cliente Discord (bot oficial).
        discord_task = asyncio.create_task(
            self._run_discord_client(),
            name="discord-forwarder-client",
        )
        self._tasks.append(discord_task)

        # Espera o Discord estar pronto antes de iniciar os consumidores.
        try:
            await asyncio.wait_for(self._discord_client.wait_until_ready(), timeout=120)
        except asyncio.TimeoutError:
            logger.error("Discord forwarder nao ficou pronto em 120s.")
            await self.shutdown()
            return

        # Workers paralelos para mensagens principais e comentarios.
        for i in range(DEFAULT_MESSAGE_WORKERS):
            task = asyncio.create_task(
                self._consume_message_loop(),
                name=f"discord-message-worker-{i}",
            )
            self._tasks.append(task)

        for i in range(DEFAULT_COMMENT_WORKERS):
            task = asyncio.create_task(
                self._consume_comment_loop(),
                name=f"discord-comment-worker-{i}",
            )
            self._tasks.append(task)

        # Tarefa de healthcheck.
        health_task = asyncio.create_task(
            self._healthcheck_loop(),
            name="healthcheck",
        )
        self._tasks.append(health_task)

        # Tarefa do cliente Telegram (fica em primeiro plano).
        telegram_task = asyncio.create_task(
            self._run_telegram_client(),
            name="telegram-forwarder-client",
        )
        self._tasks.append(telegram_task)

        try:
            await self._shutdown_event.wait()
        except asyncio.CancelledError:
            logger.info("Core cancelado; iniciando shutdown.")
        finally:
            await self.shutdown()

    async def shutdown(self) -> None:
        """Encerra todos os componentes de forma ordenada."""

        if self._shutdown_event.is_set():
            return
        self._shutdown_event.set()
        logger.info("Encerrando redirecionador Telegram -> Discord...")

        await self._telegram_client.stop()
        await self._discord_client.close()
        await self._message_queue.close()

        for task in self._tasks:
            if not task.done():
                task.cancel()

        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

        logger.info("Redirecionador encerrado.")

    async def _run_discord_client(self) -> None:
        """Mantem o bot Discord conectado."""

        try:
            await self._discord_client.start(self._settings.destiny_discord_token)
        except Exception:
            logger.exception("Cliente Discord finalizou com erro fatal.")
            raise

    async def _run_telegram_client(self) -> None:
        """Mantem o cliente Telegram conectado."""

        try:
            await self._telegram_client.start()
        except Exception:
            logger.exception("Cliente Telegram finalizou com erro fatal.")
            raise
        finally:
            # Se o client Telegram parar, inicia shutdown geral.
            self._shutdown_event.set()

    async def _consume_message_loop(self) -> None:
        """Consome payloads da fila de mensagens e envia ao Discord com retry."""

        while not self._shutdown_event.is_set():
            try:
                payload = await asyncio.wait_for(
                    self._message_queue.get_payload(),
                    timeout=1.0,
                )
            except asyncio.TimeoutError:
                continue

            try:
                await self._process_payload(payload)
            except Exception:
                logger.exception("Falha critica ao processar payload %s; descartando.", payload.telegram_message_id)
                async with self._stats_lock:
                    self._messages_failed += 1
            finally:
                self._message_queue.task_done()

    async def _consume_comment_loop(self) -> None:
        """Consome comentarios da fila dedicada e envia como threads."""

        while not self._shutdown_event.is_set():
            try:
                payload = await asyncio.wait_for(
                    self._comment_queue.get(),
                    timeout=1.0,
                )
            except asyncio.TimeoutError:
                continue

            try:
                await self._process_comment(payload)
            except Exception:
                logger.exception("Falha critica ao processar comentario %s; descartando.", payload.telegram_message_id)
                async with self._stats_lock:
                    self._comments_failed += 1
            finally:
                self._comment_queue.task_done()

    async def _process_payload(self, payload: DiscordPayload) -> None:
        """Tenta enviar payload ao Discord com retry exponencial."""

        enriched_payload = self._enrich_with_reply(payload)
        sender = self._webhook_senders.get(payload.telegram_chat_id)
        target = sender if sender is not None else self._discord_client

        for attempt in range(self._settings.retry_max_attempts):
            try:
                await target.post_payload(enriched_payload)
                async with self._stats_lock:
                    self._messages_forwarded += 1
                return
            except Exception as exc:
                delay = min(
                    300.0,
                    self._settings.retry_base_delay_seconds * (2 ** attempt),
                )
                logger.warning(
                    "Erro ao enviar payload telegram_id=%s ao Discord (tentativa %s/%s): %s. Retry em %.1fs.",
                    payload.telegram_message_id,
                    attempt + 1,
                    self._settings.retry_max_attempts,
                    exc,
                    delay,
                )
                await asyncio.sleep(delay)

        logger.error(
            "Payload telegram_id=%s descartado apos %s tentativas.",
            payload.telegram_message_id,
            self._settings.retry_max_attempts,
        )
        async with self._stats_lock:
            self._messages_failed += 1

    async def _process_comment(self, payload: DiscordPayload) -> None:
        """Processa um comentario do Telegram como mensagem numa thread do Discord."""

        if payload.telegram_channel_message_id is None:
            logger.error("Comentario sem telegram_channel_message_id; descartando.")
            async with self._stats_lock:
                self._comments_failed += 1
            return

        sender = self._comment_senders.get(payload.telegram_chat_id)
        source_chat_id = sender.route.source_chat_id if sender is not None else self._settings.source_chat_id
        target = sender if sender is not None else self._discord_client

        # Se a mensagem principal ainda nao foi encaminhada, descarta para nao bloquear a fila.
        parent_discord_id = self._store.get_discord_message_id(
            source_chat_id,
            payload.telegram_channel_message_id,
        )
        if parent_discord_id is None:
            logger.info(
                "Comentario telegram_id=%s descartado: mensagem principal %s nao possui mapeamento no Discord.",
                payload.telegram_message_id,
                payload.telegram_channel_message_id,
            )
            async with self._stats_lock:
                self._comments_failed += 1
            return

        for attempt in range(self._settings.retry_max_attempts):
            try:
                await target.post_comment(
                    payload,
                    payload.telegram_channel_message_id,
                    reply_to_discord_message_id=payload.reply_to_discord_message_id,
                )
                async with self._stats_lock:
                    self._comments_forwarded += 1
                return
            except Exception as exc:
                delay = min(
                    300.0,
                    self._settings.retry_base_delay_seconds * (2 ** attempt),
                )
                logger.warning(
                    "Erro ao enviar comentario telegram_id=%s (tentativa %s/%s): %s. Retry em %.1fs.",
                    payload.telegram_message_id,
                    attempt + 1,
                    self._settings.retry_max_attempts,
                    exc,
                    delay,
                )
                await asyncio.sleep(delay)

        logger.error(
            "Comentario telegram_id=%s descartado apos %s tentativas.",
            payload.telegram_message_id,
            self._settings.retry_max_attempts,
        )
        async with self._stats_lock:
            self._comments_failed += 1

    def _enrich_with_reply(self, payload: DiscordPayload) -> DiscordPayload:
        """Tenta resolver o reply para uma mensagem ja enviada ao Discord (persistente)."""

        if payload.reply_to_discord_message_id is not None:
            return payload

        if payload.reply_to_telegram_message_id is None:
            return payload

        discord_id = self._discord_client.resolve_discord_message_id(
            payload.telegram_chat_id,
            payload.reply_to_telegram_message_id,
        )
        if discord_id is None:
            logger.debug(
                "Reply nao resolvido: telegram_chat_id=%s reply_to_message_id=%s",
                payload.telegram_chat_id,
                payload.reply_to_telegram_message_id,
            )
            return payload

        return DiscordPayload(
            telegram_message_id=payload.telegram_message_id,
            telegram_chat_id=payload.telegram_chat_id,
            grouped_id=payload.grouped_id,
            text=payload.text,
            media_files=payload.media_files,
            reply_to_telegram_message_id=payload.reply_to_telegram_message_id,
            reply_to_discord_message_id=discord_id,
            sent_at=payload.sent_at,
            is_comment=payload.is_comment,
            telegram_channel_message_id=payload.telegram_channel_message_id,
        )

    async def _healthcheck_loop(self) -> None:
        """Loga heartbeat periodicamente."""

        while not self._shutdown_event.is_set():
            try:
                await asyncio.sleep(self._settings.healthcheck_interval_seconds)
            except asyncio.CancelledError:
                return

            async with self._stats_lock:
                forwarded = self._messages_forwarded
                comments = self._comments_forwarded
                failed_messages = self._messages_failed
                failed_comments = self._comments_failed

            logger.info(
                "Healthcheck: forwarded=%s comments=%s failed_messages=%s failed_comments=%s message_queue=%s comment_queue=%s",
                forwarded,
                comments,
                failed_messages,
                failed_comments,
                self._message_queue.queue.qsize(),
                self._comment_queue.qsize(),
            )
            self._last_healthcheck = time.monotonic()


def configure_logging(log_level: str) -> None:
    """Configura logging estruturado."""

    logging.basicConfig(
        level=getattr(logging, log_level, logging.INFO),
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
