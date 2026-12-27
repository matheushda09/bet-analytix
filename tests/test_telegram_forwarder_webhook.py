from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import discord

from telegram_forwarder_config import (
    WebhookRoute,
    _load_webhook_routes,
    validate_telegram_forwarder_settings,
)
from telegram_forwarder_models import DiscordPayload
from telegram_forwarder_store import TelegramForwarderStore
from telegram_forwarder_webhook import DiscordWebhookSender


ROUTE_CHAT = -1003479575536
MAIN_CHAT = -1002455542600
WEBHOOK_URL = "https://discord.com/api/webhooks/123/token-de-teste"


def _payload(text: str = "", media: list[Path] | None = None, reply_to: int | None = None, message_id: int = 10) -> DiscordPayload:
    return DiscordPayload(
        telegram_message_id=message_id,
        telegram_chat_id=ROUTE_CHAT,
        grouped_id=None,
        text=text,
        media_files=media or [],
        reply_to_telegram_message_id=None,
        reply_to_discord_message_id=reply_to,
        sent_at=datetime.now(timezone.utc),
    )


class WebhookRouteConfigTests(unittest.TestCase):
    def _routes(self, **env: str):
        clean = {key: value for key, value in os.environ.items() if not key.startswith("TF_WEBHOOK")}
        clean.update(env)
        with mock.patch.dict(os.environ, clean, clear=True):
            return _load_webhook_routes()

    def test_single_route_and_numbered_routes(self) -> None:
        routes = self._routes(
            TF_WEBHOOK_SOURCE_CHAT_ID=str(ROUTE_CHAT),
            TF_WEBHOOK_URL=WEBHOOK_URL,
            TF_WEBHOOK_2_SOURCE_CHAT_ID="-1009",
            TF_WEBHOOK_2_URL=WEBHOOK_URL,
            TF_WEBHOOK_2_COMMENTS_CHAT_ID="-1010",
        )
        self.assertEqual(
            routes,
            (
                WebhookRoute("tf_webhook", ROUTE_CHAT, WEBHOOK_URL, None),
                WebhookRoute("tf_webhook_2", -1009, WEBHOOK_URL, -1010),
            ),
        )
        self.assertEqual(self._routes(), ())

    def test_invalid_routes_fail_fast(self) -> None:
        with self.assertRaises(RuntimeError):
            self._routes(TF_WEBHOOK_SOURCE_CHAT_ID=str(ROUTE_CHAT))
        with self.assertRaises(RuntimeError):
            self._routes(TF_WEBHOOK_SOURCE_CHAT_ID=str(ROUTE_CHAT), TF_WEBHOOK_URL="https://example.com/x")

    def test_same_chat_cannot_have_two_destinations(self) -> None:
        settings = SimpleNamespace(
            telegram_api_id=1,
            telegram_api_hash="h",
            telegram_phone="p",
            source_chat_id=MAIN_CHAT,
            source_comments_chat_id=None,
            destiny_discord_token="t",
            destiny_discord_channel_id=1,
            webhook_routes=(WebhookRoute("tf_webhook", MAIN_CHAT, WEBHOOK_URL),),
        )
        with self.assertRaises(RuntimeError):
            validate_telegram_forwarder_settings(settings)


class WebhookSenderTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.store = TelegramForwarderStore(self.tmp / "map.sqlite3")
        self.store.initialize()
        self.settings = SimpleNamespace(suppress_link_previews=True, media_keep_after_send=False)
        self.client = mock.Mock()
        self.sender = DiscordWebhookSender(
            WebhookRoute("tf_webhook", ROUTE_CHAT, WEBHOOK_URL), self.settings, self.store, self.client
        )
        self.webhook = mock.Mock()
        self.webhook.send = mock.AsyncMock(side_effect=[SimpleNamespace(id=900 + i) for i in range(10)])
        self.webhook.edit_message = mock.AsyncMock()
        self.sender._webhook = self.webhook
        self.sender._channel_id = 555
        self.sender._guild_id = 444

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_text_message_is_sent_without_previews_and_mapped(self) -> None:
        asyncio.run(self.sender.post_payload(_payload("Sinal novo https://stake.com/x")))

        kwargs = self.webhook.send.call_args.kwargs
        self.assertEqual(kwargs["content"], "Sinal novo <https://stake.com/x>")
        self.assertTrue(kwargs["wait"])
        self.assertEqual(self.store.get_discord_message_id(ROUTE_CHAT, 10), 900)

    def test_reply_becomes_a_link_to_the_answered_message(self) -> None:
        asyncio.run(self.sender.post_payload(_payload("green!", reply_to=777)))

        self.assertEqual(
            self.webhook.send.call_args.kwargs["content"],
            "-# ↪️ em resposta a https://discord.com/channels/444/555/777\ngreen!",
        )

    def test_media_goes_in_batches_of_ten_and_is_cleaned_up(self) -> None:
        files = []
        for index in range(12):
            path = self.tmp / f"foto{index}.jpg"
            path.write_bytes(b"x")
            files.append(path)

        asyncio.run(self.sender.post_payload(_payload("album", media=files)))

        self.assertEqual(self.webhook.send.await_count, 2)
        first, second = self.webhook.send.call_args_list
        self.assertEqual(first.kwargs["content"], "album")
        self.assertEqual(len(first.kwargs["files"]), 10)
        self.assertEqual(len(second.kwargs["files"]), 2)
        self.assertEqual(self.store.get_discord_message_id(ROUTE_CHAT, 10), 900)
        self.assertFalse(any(path.exists() for path in files))

    def test_same_rate_limit_as_main_chat(self) -> None:
        # TF_RATE_LIMIT_MESSAGES_PER_SECOND=2 e TF_RATE_LIMIT_BURST_SIZE=4 (padrao do chat principal).
        settings = SimpleNamespace(
            suppress_link_previews=True,
            media_keep_after_send=False,
            rate_limit_messages_per_second=2.0,
            rate_limit_burst_size=4,
        )
        sender = DiscordWebhookSender(WebhookRoute("tf_webhook", ROUTE_CHAT, WEBHOOK_URL), settings, self.store, self.client)
        waits: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            waits.append(seconds)

        with mock.patch("telegram_forwarder_webhook.time.monotonic", return_value=100.0), mock.patch(
            "telegram_forwarder_webhook.asyncio.sleep", side_effect=fake_sleep
        ):
            sender._rate_limit_last_replenish = 100.0
            for _ in range(6):
                asyncio.run(sender._throttle())

        # 4 envios na rajada; depois espera 1/2 s por envio.
        self.assertEqual(waits, [0.5, 0.5])

    def test_empty_message_is_skipped(self) -> None:
        asyncio.run(self.sender.post_payload(_payload("   ")))
        self.webhook.send.assert_not_awaited()
        self.assertIsNone(self.store.get_discord_message_id(ROUTE_CHAT, 10))

    def test_edit_keeps_reply_link(self) -> None:
        asyncio.run(self.sender.edit_message(901, "odd mudou", telegram_message_id=10, reply_to_discord_message_id=777))

        self.webhook.edit_message.assert_awaited_once()
        args, kwargs = self.webhook.edit_message.call_args
        self.assertEqual(args, (901,))
        self.assertTrue(kwargs["content"].endswith("\nodd mudou"))
        self.assertIn("/444/555/777", kwargs["content"])

    def test_comment_goes_to_thread_created_by_bot(self) -> None:
        self.store.save_message_mapping(ROUTE_CHAT, 50, 1200)
        channel = mock.Mock()
        channel.create_thread = mock.AsyncMock(return_value=SimpleNamespace(id=3300))
        self.client.get_channel.return_value = channel

        comment = _payload("boa", message_id=7)
        asyncio.run(self.sender.post_comment(comment, 50))
        asyncio.run(self.sender.post_comment(_payload("segundo", message_id=8), 50))

        channel.create_thread.assert_awaited_once()
        self.assertEqual(channel.create_thread.call_args.kwargs["message"].id, 1200)
        self.assertEqual(self.webhook.send.call_args.kwargs["thread"].id, 3300)
        self.assertEqual(self.store.get_route_thread_id(ROUTE_CHAT, 50), 3300)
        self.assertEqual(self.store.get_discord_comment_message_id(ROUTE_CHAT, 8), (3300, 901))
        self.assertEqual(self.store.get_channel_message_id_for_thread(3300), 50)

    def test_comment_falls_back_to_channel_when_bot_cannot_create_thread(self) -> None:
        self.store.save_message_mapping(ROUTE_CHAT, 50, 1200)
        channel = mock.Mock()
        response = SimpleNamespace(status=403, reason="Forbidden")
        channel.create_thread = mock.AsyncMock(side_effect=discord.Forbidden(response, "Missing Access"))
        self.client.get_channel.return_value = channel

        asyncio.run(self.sender.post_comment(_payload("boa", message_id=7), 50))

        kwargs = self.webhook.send.call_args.kwargs
        self.assertNotIn("thread", kwargs)
        self.assertEqual(kwargs["content"], "-# 💬 comentário em https://discord.com/channels/444/555/1200\nboa")


class CoreRoutingTests(unittest.TestCase):
    def _core(self):
        from telegram_forwarder_core import TelegramForwarderCore

        core = object.__new__(TelegramForwarderCore)
        core._settings = SimpleNamespace(retry_max_attempts=1, retry_base_delay_seconds=0, source_chat_id=MAIN_CHAT)
        core._discord_client = mock.Mock()
        core._discord_client.post_payload = mock.AsyncMock()
        core._discord_client.post_comment = mock.AsyncMock()
        core._discord_client.resolve_discord_message_id = mock.Mock(return_value=None)
        sender = mock.Mock()
        sender.route = WebhookRoute("tf_webhook", ROUTE_CHAT, WEBHOOK_URL, -1004)
        sender.post_payload = mock.AsyncMock()
        sender.post_comment = mock.AsyncMock()
        core._webhook_senders = {ROUTE_CHAT: sender}
        core._comment_senders = {-1004: sender}
        core._store = mock.Mock()
        core._store.get_discord_message_id.return_value = 1200
        core._stats_lock = asyncio.Lock()
        core._messages_forwarded = core._messages_failed = 0
        core._comments_forwarded = core._comments_failed = 0
        return core, sender

    def test_route_chat_goes_to_webhook_and_main_chat_to_bot(self) -> None:
        core, sender = self._core()

        asyncio.run(core._process_payload(_payload("rota")))
        main = DiscordPayload(1, MAIN_CHAT, None, "principal", [], None, None, datetime.now(timezone.utc))
        asyncio.run(core._process_payload(main))

        sender.post_payload.assert_awaited_once()
        core._discord_client.post_payload.assert_awaited_once()
        self.assertEqual(core._discord_client.post_payload.call_args.args[0].text, "principal")

    def test_route_comment_uses_route_source_chat(self) -> None:
        core, sender = self._core()
        comment = DiscordPayload(7, -1004, None, "boa", [], None, None, datetime.now(timezone.utc), True, 50)

        asyncio.run(core._process_comment(comment))

        core._store.get_discord_message_id.assert_called_with(ROUTE_CHAT, 50)
        sender.post_comment.assert_awaited_once()
        core._discord_client.post_comment.assert_not_awaited()


class TelegramRoutingTests(unittest.TestCase):
    def _client(self):
        from telegram_forwarder_telegram import TelegramForwarderClient

        client = object.__new__(TelegramForwarderClient)
        client._settings = SimpleNamespace(forward_comments=True, forward_edits=True, max_edit_age_hours=12)
        client._source_chat_ids = {MAIN_CHAT, ROUTE_CHAT}
        client._comment_chat_ids = {-1004}
        client._discord_client = mock.Mock()
        client._discord_client.edit_message = mock.AsyncMock()
        client._discord_client.resolve_discord_message_id = mock.Mock(side_effect=lambda chat, msg: {10: 901, 9: 777}.get(msg))
        client._webhook_senders = {ROUTE_CHAT: mock.Mock(edit_message=mock.AsyncMock())}
        client._handle_channel_message = mock.AsyncMock()
        client._handle_comment_message = mock.AsyncMock()
        return client

    def test_new_messages_of_route_chat_are_forwarded(self) -> None:
        client = self._client()
        for chat_id, handler in ((ROUTE_CHAT, "_handle_channel_message"), (-1004, "_handle_comment_message")):
            message = SimpleNamespace(chat_id=chat_id, id=10, action=None)
            asyncio.run(client._on_new_message(SimpleNamespace(message=message)))
            getattr(client, handler).assert_awaited()

    def test_edit_of_route_chat_goes_to_webhook_with_reply(self) -> None:
        client = self._client()
        message = SimpleNamespace(chat_id=ROUTE_CHAT, id=10, text="odd 2,10", reply_to_msg_id=9)

        asyncio.run(client._handle_edited_message(message))

        sender = client._webhook_senders[ROUTE_CHAT]
        sender.edit_message.assert_awaited_once_with(
            discord_message_id=901,
            new_text="odd 2,10",
            telegram_message_id=10,
            reply_to_discord_message_id=777,
        )
        client._discord_client.edit_message.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
