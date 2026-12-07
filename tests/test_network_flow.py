"""Весь сетевой CLI через синтетический HTTP transport, без Telegram и сокетов."""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import httpx

from tg_assistant.cli import main
from tg_assistant.telegram_api import TelegramAPI
from tg_assistant.telegram_test import poll
from test_telegram import CONNECTION, ME, settings


class NetworkFlowTests(unittest.TestCase):
    def test_cli_business_to_owned_start_confirmed_media_and_group_membership(self):
        sent, requests, tick = [], [], [0]
        stamp = int(time.time()) + 1

        def message(user, text, **extra):
            return {"message_id": 1, "date": stamp, "chat": {"id": user, "type": "private"},
                    "from": {"id": user}, "text": text, **extra}

        def callback(sent_message, row):
            msg = dict(sent_message)
            return {"id": "synthetic_callback", "from": {"id": msg["chat"]["id"]},
                    "message": msg, "data": msg["reply_markup"]["inline_keyboard"][row][0]["callback_data"]}

        def handler(request):
            method = request.url.path.rsplit("/", 1)[-1]
            params = json.loads(request.content)
            requests.append((method, params))
            self.assertNotEqual(params.get("chat_id"), -10011, "Канал недоступен; Bot API запрос к нему запрещён")
            if method == "getMe":
                result = ME
            elif method == "getWebhookInfo":
                result = {"url": ""}
            elif method == "getChat":
                result = {"id": params["chat_id"], "type": "supergroup"}
            elif method == "getChatMember":
                result = {"status": "administrator" if params["user_id"] == 10 else "member"}
            elif method == "getBusinessConnection":
                result = CONNECTION
            elif method == "sendMessage":
                result = {**params, "message_id": len(sent) + 100,
                          "chat": {"id": params["chat_id"], "type": "private"},
                          "from": {"id": 20 if params.get("business_connection_id") else 10}, "date": stamp}
                sent.append(result)
            elif method in {"sendPhoto", "answerCallbackQuery"}:
                result = {"message_id": 999} if method == "sendPhoto" else True
            elif method == "getUpdates":
                tick[0] += 1
                if tick[0] == 1:
                    update = {"message": message(20, "/start")}
                elif tick[0] == 2:
                    update = {"callback_query": callback(sent[-1], 1)}
                elif tick[0] == 3:
                    update = {"business_message": message(30, "SYNTHETIC_PRIVATE_TEXT", business_connection_id=CONNECTION["id"],
                                                          photo=[{"file_id": "SYNTHETIC_PHOTO"}])}
                elif tick[0] == 4:
                    update = {"callback_query": callback(sent[-1], 0)}
                elif tick[0] == 5:
                    key = sent[-1]["reply_markup"]["inline_keyboard"][1][0]["url"].split("?start=", 1)[1]
                    update = {"message": message(30, "/start " + key)}
                elif tick[0] == 6:
                    confirmation = next(msg for msg in sent if msg["text"].startswith("Переход подтверждён"))
                    update = {"callback_query": callback(confirmation, 0)}
                else:
                    update = {"callback_query": callback(sent[-1], 0)}
                result = [{"update_id": tick[0], **update}]
            else:
                self.fail(method)
            return httpx.Response(200, json={"ok": True, "result": result})

        api = TelegramAPI("10:SYNTHETIC_TEST_TOKEN", transport=httpx.MockTransport(handler))
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "test.toml"
            config.touch(mode=0o600)
            s = replace(settings(), test_runtime_dir=Path(directory) / "runtime")
            output, error = StringIO(), StringIO()
            with (patch("tg_assistant.cli.load_settings", return_value=s),
                  patch("tg_assistant.telegram_api.TelegramAPI", return_value=api),
                  patch("tg_assistant.telegram_test.poll", side_effect=lambda a, h, seconds: poll(a, h, seconds=7, monotonic=lambda: tick[0])),
                  patch("socket.socket", side_effect=AssertionError("No network")),
                  redirect_stdout(output), redirect_stderr(error)):
                code = main(["--config", str(config), "--telegram-test-poll", "--sole-receiver-confirmed", "--seconds", "7"])
        self.assertEqual(code, 0, error.getvalue())
        events = json.loads(output.getvalue().splitlines()[-1])["events"]
        for event in ("manual_resume", "business_reply_sent", "business_inline_callback_observed",
                      "owned_start_link_consumed", "attachment_sent_to_direct_chat", "group_membership_checked"):
            self.assertEqual(events[event], 1)
        self.assertNotIn("SYNTHETIC_PRIVATE_TEXT", output.getvalue())
        self.assertNotIn("SYNTHETIC_TEST_TOKEN", output.getvalue())
        media = [params for method, params in requests if method == "sendPhoto"]
        self.assertEqual(media, [{"chat_id": 30, "photo": "SYNTHETIC_PHOTO"}])
        offsets = [params.get("offset") for method, params in requests if method == "getUpdates"]
        self.assertEqual(offsets, [None, 2, 3, 4, 5, 6, 7])
