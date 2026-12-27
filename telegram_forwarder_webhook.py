"""Envio para webhook do Discord: rotas extras do redirecionador Telegram -> Discord.

Cada rota encaminha um chat do Telegram (mesma conta Telethon do chat
principal) para um webhook, com a mesma logica do chat principal:

- texto, midia e albuns (ate 10 arquivos por mensagem, sem preview de link);
- respostas: webhook nao faz "reply" nativo no Discord, entao a mensagem leva
  uma linha discreta com o link da mensagem respondida;
- edicoes: o webhook edita a propria mensagem;
- comentarios (grupo de discussao do canal): thread criada pelo bot do
  redirecionador na mensagem do webhook; se o bot nao tiver acesso ao canal,
  o comentario vai para o proprio canal com o link do sinal.
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any

import discord

from telegram_forwarder_config import TelegramForwarderSettings, WebhookRoute
from telegram_forwarder_discord import MAX_FILES_PER_MESSAGE, DiscordForwarderClient
from telegram_forwarder_models import DiscordPayload
from telegram_forwarder_store import TelegramForwarderStore


logger = logging.getLogger(__name__)


class DiscordWebhookSender:
    """Publica as mensagens de uma rota no webhook configurado."""

    def __init__(
        self,
        route: WebhookRoute,
        settings: TelegramForwarderSettings,
        store: TelegramForwarderStore,
        client: discord.Client,
    ) -> None:
        self._route = route
        self._settings = settings
        self._store = store
        self._client = client
        self._webhook: Any = None
        self._channel_id: int | None = None
        self._guild_id: int | None = None
        self._lock = asyncio.Lock()
        # Mesmo controle de ritmo do bot do chat principal (TF_RATE_LIMIT_*),
        # com balde proprio para um chat nao atrasar o outro.
        self._rate_limit_per_second = max(0.01, float(getattr(settings, "rate_limit_messages_per_second", 2.0)))
        self._rate_limit_bucket_capacity = max(1, int(getattr(settings, "rate_limit_burst_size", 4)))
        self._rate_limit_tokens = float(self._rate_limit_bucket_capacity)
        self._rate_limit_last_replenish = time.monotonic()
        self._rate_limit_lock = asyncio.Lock()

    @property
    def route(self) -> WebhookRoute:
        return self._route

    async def post_payload(self, payload: DiscordPayload) -> None:
        """Publica uma mensagem (ou album) do chat de origem."""

        webhook = await self._get_webhook()
        await self._throttle()
        text = self._compose_text(payload.text, payload.reply_to_discord_message_id, self._channel_id)
        message = await self._send(webhook, text, payload.media_files, payload)
        if message is None:
            return
        self._store.save_message_mapping(payload.telegram_chat_id, payload.telegram_message_id, int(message.id))
        logger.info(
            "Mensagem enviada ao webhook (%s): telegram_id=%s discord_id=%s",
            self._route.name,
            payload.telegram_message_id,
            message.id,
        )

    async def edit_message(
        self,
        discord_message_id: int,
        new_text: str,
        telegram_message_id: int | None = None,
        reply_to_discord_message_id: int | None = None,
    ) -> None:
        """Reflete a edicao do Telegram na mensagem do webhook."""

        webhook = await self._get_webhook()
        await self._throttle()
        text = self._compose_text(new_text, reply_to_discord_message_id, self._channel_id)
        try:
            await webhook.edit_message(
                discord_message_id,
                content=text,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.NotFound:
            logger.warning(
                "Mensagem do webhook nao encontrada para edicao (%s): telegram_id=%s discord_id=%s",
                self._route.name,
                telegram_message_id,
                discord_message_id,
            )
            return
        logger.info(
            "Mensagem do webhook editada (%s): telegram_id=%s discord_id=%s",
            self._route.name,
            telegram_message_id,
            discord_message_id,
        )

    async def post_comment(
        self,
        payload: DiscordPayload,
        telegram_channel_message_id: int,
        reply_to_discord_message_id: int | None = None,
    ) -> None:
        """Publica um comentario na thread do sinal (criada pelo bot)."""

        webhook = await self._get_webhook()
        await self._throttle()
        source_chat_id = self._route.source_chat_id
        parent_discord_id = self._store.get_discord_message_id(source_chat_id, telegram_channel_message_id)
        if parent_discord_id is None:
            raise RuntimeError(
                f"Mensagem {telegram_channel_message_id} da rota {self._route.name} ainda nao foi enviada ao Discord."
            )

        thread_id = self._store.get_route_thread_id(source_chat_id, telegram_channel_message_id)
        if thread_id is None:
            thread_id = await self._create_thread(parent_discord_id, payload.text)
            if thread_id is not None:
                self._store.save_route_thread_mapping(source_chat_id, telegram_channel_message_id, thread_id)

        if thread_id is None:
            # Sem permissao para criar thread: comentario no canal, ligado ao sinal.
            text = self._compose_text(payload.text, None, self._channel_id)
            link = self._jump_url(self._channel_id, parent_discord_id)
            prefix = f"-# 💬 comentário em {link}\n" if link else "-# 💬 comentário\n"
            message = await self._send(webhook, DiscordForwarderClient._sanitize_text(prefix + text), payload.media_files, payload)
            if message is not None:
                self._store.save_message_mapping(payload.telegram_chat_id, payload.telegram_message_id, int(message.id))
            return

        text = self._compose_text(payload.text, reply_to_discord_message_id, thread_id)
        message = await self._send(webhook, text, payload.media_files, payload, thread_id=thread_id)
        if message is None:
            return
        self._store.save_comment_mapping(payload.telegram_chat_id, payload.telegram_message_id, thread_id, int(message.id))
        logger.info(
            "Comentario enviado ao webhook (%s): telegram_id=%s thread=%s discord_id=%s",
            self._route.name,
            payload.telegram_message_id,
            thread_id,
            message.id,
        )

    # ------------------------------------------------------------------

    async def _get_webhook(self) -> Any:
        if self._webhook is not None:
            return self._webhook
        async with self._lock:
            if self._webhook is None:
                webhook = discord.Webhook.from_url(self._route.webhook_url, client=self._client)
                try:
                    info = await webhook.fetch(prefer_auth=False)
                    self._channel_id = info.channel_id
                    self._guild_id = info.guild_id
                    logger.info(
                        "Webhook da rota %s pronto: chat_telegram=%s canal_discord=%s servidor=%s nome=%s",
                        self._route.name,
                        self._route.source_chat_id,
                        self._channel_id,
                        self._guild_id,
                        getattr(info, "name", None),
                    )
                except Exception as exc:
                    # Sem os dados do canal so os links de resposta/comentario ficam de fora.
                    logger.warning("Nao consegui ler os dados do webhook da rota %s: %s", self._route.name, exc)
                self._webhook = webhook
        return self._webhook

    async def _throttle(self) -> None:
        """Token bucket igual ao `DiscordForwarderClient._throttle` do chat principal."""

        async with self._rate_limit_lock:
            now = time.monotonic()
            elapsed = now - self._rate_limit_last_replenish
            self._rate_limit_last_replenish = now
            self._rate_limit_tokens = min(
                self._rate_limit_bucket_capacity,
                self._rate_limit_tokens + elapsed * self._rate_limit_per_second,
            )
            if self._rate_limit_tokens < 1.0:
                wait_seconds = (1.0 - self._rate_limit_tokens) / self._rate_limit_per_second
                logger.debug("Rate-limit (%s): aguardando %.3fs antes do proximo envio.", self._route.name, wait_seconds)
                await asyncio.sleep(wait_seconds)
                self._rate_limit_tokens = 0.0
            else:
                self._rate_limit_tokens -= 1.0

    def _compose_text(self, text: str, reply_to_discord_message_id: int | None, channel_id: int | None) -> str:
        prepared = text or ""
        if self._settings.suppress_link_previews:
            prepared = DiscordForwarderClient._suppress_link_previews(prepared)
        if reply_to_discord_message_id is not None:
            link = self._jump_url(channel_id, reply_to_discord_message_id)
            if link:
                prepared = f"-# ↪️ em resposta a {link}\n{prepared}"
        return DiscordForwarderClient._sanitize_text(prepared)

    def _jump_url(self, channel_id: int | None, message_id: int | None) -> str | None:
        if channel_id is None or message_id is None or self._guild_id is None:
            return None
        return f"https://discord.com/channels/{self._guild_id}/{channel_id}/{message_id}"

    async def _create_thread(self, parent_discord_id: int, text: str) -> int | None:
        """Thread publica na mensagem do webhook, criada pelo bot do redirecionador."""

        if self._channel_id is None:
            logger.warning("Rota %s sem canal conhecido; comentario vai para o canal.", self._route.name)
            return None
        try:
            channel = self._client.get_channel(self._channel_id)
            if channel is None:
                channel = await self._client.fetch_channel(self._channel_id)
            thread = await channel.create_thread(
                name=DiscordForwarderClient._thread_name_from_text(text),
                message=discord.Object(id=parent_discord_id),
                type=discord.ChannelType.public_thread,
                auto_archive_duration=10080,
            )
        except (discord.Forbidden, discord.NotFound) as exc:
            logger.warning(
                "Bot sem acesso para criar thread no canal %s (rota %s): %s. Comentario vai para o canal.",
                self._channel_id,
                self._route.name,
                exc,
            )
            return None
        logger.info(
            "Thread criada para a rota %s: discord_message=%s thread=%s",
            self._route.name,
            parent_discord_id,
            thread.id,
        )
        return int(thread.id)

    async def _send(
        self,
        webhook: Any,
        text: str,
        files: list[Path],
        payload: DiscordPayload,
        thread_id: int | None = None,
    ) -> Any:
        """Envia texto e arquivos (lotes de 10). Retorna a primeira mensagem."""

        extra: dict[str, Any] = {"wait": True, "allowed_mentions": discord.AllowedMentions.none()}
        if thread_id is not None:
            extra["thread"] = discord.Object(id=thread_id)

        existing = [path for path in files if Path(path).exists()]
        if not existing and not text.strip():
            logger.info(
                "Mensagem sem texto nem midia ignorada (%s): telegram_id=%s",
                self._route.name,
                payload.telegram_message_id,
            )
            return None

        first_message = None
        try:
            if not existing:
                return await webhook.send(content=text, **extra)
            for start in range(0, len(existing), MAX_FILES_PER_MESSAGE):
                batch = existing[start : start + MAX_FILES_PER_MESSAGE]
                content = text if first_message is None else ""
                message = await webhook.send(
                    content=content or discord.utils.MISSING,
                    files=[discord.File(str(path)) for path in batch],
                    **extra,
                )
                if first_message is None:
                    first_message = message
            return first_message
        finally:
            if existing and not self._settings.media_keep_after_send:
                for path in existing:
                    try:
                        Path(path).unlink(missing_ok=True)
                    except Exception:
                        logger.debug("Falha ao remover arquivo temporario: %s", path)
