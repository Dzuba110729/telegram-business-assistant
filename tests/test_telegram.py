"""Синтетические проверки контракта. Не являются живой приёмкой Telegram."""

from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest

import httpx

from tg_assistant.config import load_settings
from tg_assistant.telegram_api import TelegramAPI, TelegramError
from tg_assistant.telegram_test import (
    ALLOWED_UPDATES, TestModeError, TelegramTestHarness, discover, poll, preflight, receiver_lock,
)


def settings():
    return load_settings(environ={
        "TELEGRAM_TEST_ENABLED": "true", "TELEGRAM_BOT_TOKEN": "10:SYNTHETIC_TEST_TOKEN",
        "ANNA_TELEGRAM_ID": "20", "TEST_BOT_ID": "10", "TEST_CLIENT_ID": "30",
        "TEST_EXCLUDED_CLIENT_ID": "40", "CHANNEL_CHAT_ID": "-10011",
        "PRIVATE_CHAT_ID": "-10012", "TEST_RUNTIME_DIR": "/private/tmp/synthetic-unused",
    })


ME = {"id": 10, "is_bot": True, "username": "synthetic_test_bot", "can_connect_to_business": True}
CONNECTION = {"id": "synthetic_connection", "user": {"id": 20}, "user_chat_id": 20,
              "is_enabled": True, "rights": {"can_reply": True}}


class FakeAPI:
    def __init__(self):
        self.calls = []
        self.messages = []
        self.me = deepcopy(ME)
        self.connection = deepcopy(CONNECTION)
        self.webhook = ""
        self.members = {}
        self.next_id = 100

    def call(self, method, **params):
        self.calls.append((method, params))
        if params.get("chat_id") in {-10011, "@example_channel"}:
            raise AssertionError("Канал полностью недоступен; обращения к нему запрещены")
        if method == "getMe":
            return self.me
        if method == "getWebhookInfo":
            return {"url": self.webhook, "pending_update_count": 5}
        if method == "getBusinessConnection":
            return self.connection
        if method == "getChat":
            target = params["chat_id"]
            return {"id": target, "type": "channel" if target == -10011 else "supergroup"}
        if method == "getChatMember":
            result = self.members.get((params["chat_id"], params["user_id"]),
                                      {"status": "administrator" if params["user_id"] == 10 else "member"})
            if isinstance(result, Exception):
                raise result
            return result
        if method in {"sendMessage", "sendPhoto", "sendDocument"}:
            self.next_id += 1
            self.messages.append((method, params))
            return {"message_id": self.next_id}
        if method == "answerCallbackQuery":
            return True
        raise AssertionError(method)


class TransportTests(unittest.TestCase):
    def test_post_json_fixed_host_and_no_redirects(self):
        def response(request):
            self.assertEqual(request.url.host, "api.telegram.org")
            self.assertEqual(request.url.path, "/bot10:SYNTHETIC_TEST_TOKEN/getChatMember")
            self.assertEqual(request.method, "POST")
            self.assertEqual(json.loads(request.content), {"chat_id": -10012, "user_id": 30})
            return httpx.Response(200, json={"ok": True, "result": {"status": "member"}})
        api = TelegramAPI("10:SYNTHETIC_TEST_TOKEN", transport=httpx.MockTransport(response))
        try:
            self.assertEqual(api.call("getChatMember", chat_id=-10012, user_id=30), {"status": "member"})
            with self.assertRaises(ValueError):
                api.call("deleteWebhook", drop_pending_updates=True)
        finally:
            api.close()

    def test_failures_are_sanitized_and_not_retried(self):
        for response in (
            httpx.Response(429, json={"ok": False, "error_code": 429, "description": "PRIVATE_SECRET",
                                      "parameters": {"retry_after": 7}}),
            httpx.Response(500, text="PRIVATE_SECRET"),
            httpx.Response(200, json=[]),
            httpx.Response(200, json={"ok": True}),
            httpx.Response(302, headers={"location": "https://example.test/PRIVATE_SECRET"}),
        ):
            seen = []
            def handler(request):
                seen.append(request)
                return response
            api = TelegramAPI("10:PRIVATE_SECRET", transport=httpx.MockTransport(handler))
            try:
                with self.assertRaises(TelegramError) as caught:
                    api.call("getMe")
                self.assertNotIn("PRIVATE_SECRET", str(caught.exception))
                self.assertEqual(len(seen), 1)
                if response.status_code == 429:
                    self.assertEqual(caught.exception.retry_after, 7)
            finally:
                api.close()

    def test_connection_exception_is_sanitized(self):
        def handler(request):
            raise httpx.ConnectError("PRIVATE_SECRET", request=request)
        api = TelegramAPI("10:PRIVATE_SECRET", transport=httpx.MockTransport(handler))
        try:
            with self.assertRaises(TelegramError) as caught:
                api.call("getMe")
            self.assertNotIn("PRIVATE_SECRET", str(caught.exception))
        finally:
            api.close()


class PreflightTests(unittest.TestCase):
    def test_discovery_outputs_only_ids_without_acknowledging_queue(self):
        api = FakeAPI()
        original = api.call
        def call(method, **params):
            if method == "getUpdates":
                api.calls.append((method, params))
                return [
                    {"update_id": 1, "message": {"chat": {"id": 20, "type": "private"},
                        "from": {"id": 20, "username": "PRIVATE_USERNAME"}, "text": "PRIVATE_TEXT"}},
                    {"update_id": 2, "business_connection": {**CONNECTION, "id": "PRIVATE_CONNECTION"}},
                    {"update_id": 3, "my_chat_member": {"chat": {"id": -10011, "type": "channel", "title": "PRIVATE_TITLE"}}},
                ]
            return original(method, **params)
        api.call = call
        result = discover(api, settings())
        self.assertEqual(result["identifiers"], [
            {"source": "message", "chat_id": 20, "chat_type": "private", "sender_id": 20},
            {"source": "business_connection", "owner_id": 20},
            {"source": "my_chat_member", "chat_id": -10011, "chat_type": "channel"},
        ])
        self.assertNotIn("PRIVATE_", json.dumps(result))
        self.assertEqual(api.calls[-1], ("getUpdates", {"timeout": 0, "limit": 100}))
        self.assertFalse(result["updates_acknowledged"])

    def test_preflight_is_read_only_and_checks_only_group_admin_rights(self):
        api = FakeAPI()
        me, connection = preflight(api, settings())
        self.assertEqual(me, ME)
        self.assertIsNone(connection)
        self.assertEqual([p["chat_id"] for m, p in api.calls if m == "getChatMember"], [-10012])
        self.assertFalse(any(m in {"getUpdates", "sendMessage", "deleteWebhook"} for m, _ in api.calls))

    def test_wrong_bot_business_capability_webhook_or_rights_blocks_polling(self):
        for mutation in ("identity", "business", "webhook", "admin"):
            with self.subTest(mutation=mutation):
                api = FakeAPI()
                if mutation == "identity":
                    api.me["id"] = 999
                elif mutation == "business":
                    api.me["can_connect_to_business"] = False
                elif mutation == "webhook":
                    api.webhook = "https://example.test/PRIVATE_WEBHOOK"
                else:
                    api.members[(-10012, 10)] = {"status": "member"}
                with self.assertRaises(TestModeError) as caught:
                    preflight(api, settings())
                self.assertNotIn("PRIVATE_WEBHOOK", str(caught.exception))
                self.assertFalse(any(m == "getUpdates" for m, _ in api.calls))

    def test_configured_connection_checks_owner_enabled_and_can_reply(self):
        s = replace(settings(), test_business_connection_id=CONNECTION["id"])
        for field in ("owner", "enabled", "rights", "id"):
            api = FakeAPI()
            if field == "owner":
                api.connection["user"]["id"] = 999
            elif field == "enabled":
                api.connection["is_enabled"] = False
            elif field == "rights":
                api.connection["rights"] = {}
            else:
                api.connection["id"] = "other_connection"
            with self.subTest(field=field), self.assertRaises(TestModeError):
                preflight(api, s)
        self.assertEqual(preflight(FakeAPI(), s)[1], CONNECTION)


class HarnessTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeAPI()
        self.now = 1000
        self.harness = TelegramTestHarness(self.api, settings(), ME, clock=lambda: self.now)

    def business(self, *, sender=30, chat=30, connection="synthetic_connection", **extra):
        self.harness.handle({"business_message": {
            "message_id": 1, "date": self.now, "chat": {"id": chat, "type": "private"},
            "from": {"id": sender}, "business_connection_id": connection,
            "text": "SYNTHETIC_PRIVATE_TEXT", **extra,
        }})

    def direct(self, user=30, text="/start", **extra):
        self.harness.handle({"message": {"message_id": 2, "date": self.now,
            "chat": {"id": user, "type": "private"}, "from": {"id": user}, "text": text, **extra}})

    def button_query(self, action, user, **extra):
        key, cap = next((k, c) for k, c in reversed(self.harness.buttons.items()) if c.action == action and c.owner == user)
        message = {"chat": {"id": user, "type": "private"}, "message_id": cap.message_id,
                   "from": {"id": 20 if cap.scope else 10}}
        if cap.scope:
            message["business_connection_id"] = cap.scope
        return {"id": "synthetic_query", "from": {"id": user}, "message": message, "data": key, **extra}

    def click(self, action, user):
        self.harness.handle({"callback_query": self.button_query(action, user)})

    def resume(self):
        self.direct(20)
        self.click("resume", 20)
        self.api.calls.clear()
        self.api.messages.clear()

    def test_start_paused_manual_resume_pause_only_from_anna(self):
        self.business()
        self.assertFalse(self.api.messages)
        self.resume()
        self.business()
        self.assertEqual(len(self.api.messages), 1)
        query = self.button_query("pause", 20)
        query["from"]["id"] = 30
        self.harness.handle({"callback_query": query})
        self.assertFalse(self.harness.paused)
        self.click("pause", 20)
        self.assertTrue(self.harness.paused)
        self.api.messages.clear()
        self.business()
        self.assertFalse(self.api.messages)

    def test_isolation_unknown_connection_foreign_owner_and_groups(self):
        self.resume()
        self.business(chat=40, sender=40)
        self.business(chat=999, sender=999)
        self.business(sender=999)
        self.direct(999)
        self.direct(30, chat={"id": -999, "type": "group"})
        self.api.connection["user"]["id"] = 999
        self.business()
        self.assertFalse(self.api.messages)
        self.assertEqual(self.harness.events["excluded_business_message_ignored"], 1)

    def test_own_bot_outgoing_ignored_anna_outgoing_auto_pauses(self):
        self.resume()
        self.business(sender=20, sender_business_bot={"id": 10})
        self.assertFalse(self.harness.paused)
        self.business(sender=20)
        self.assertTrue(self.harness.paused)
        self.assertEqual(self.harness.events["anna_outgoing_observed_paused"], 1)
        self.assertFalse(self.api.messages)

    def test_business_inline_button_bound_to_owner_message_and_connection(self):
        self.resume()
        self.business()
        query = self.button_query("business_ping", 30)
        for field in ("chat", "connection", "message", "sender"):
            invalid = deepcopy(query)
            if field == "chat":
                invalid["message"]["chat"]["id"] = 40
            elif field == "connection":
                invalid["message"]["business_connection_id"] = "other"
            elif field == "message":
                invalid["message"]["message_id"] = 999
            else:
                invalid["message"]["from"]["id"] = 999
            self.harness.handle({"callback_query": invalid})
        self.assertEqual(self.harness.events["business_inline_callback_observed"], 0)
        self.harness.handle({"callback_query": query})
        self.assertEqual(self.harness.events["business_inline_callback_observed"], 1)

    def test_link_is_one_time_owned_and_expires_without_disclosing_contents(self):
        self.resume()
        self.business()
        key = next(iter(self.harness.links))
        self.assertRegex(key, r"^[A-Za-z0-9_-]{1,64}$")
        self.direct(40, text=f"/start {key}")
        self.assertIn(key, self.harness.links)
        self.direct(text=f"/start {key}")
        self.assertNotIn(key, self.harness.links)
        self.direct(text=f"/start {key}")
        self.assertEqual(self.harness.events["owned_start_link_consumed"], 1)
        self.business()
        key = next(iter(self.harness.links))
        self.now += 601
        self.direct(text=f"/start {key}")
        self.assertEqual(self.harness.events["owned_start_link_consumed"], 1)
        self.assertNotIn("SYNTHETIC_PRIVATE_TEXT", json.dumps(self.api.messages))

    def test_media_requires_owner_confirmation_and_cannot_be_sent_twice(self):
        for kind in ("photo", "document"):
            with self.subTest(kind=kind):
                self.setUp()
                self.resume()
                value = {"file_id": "SYNTHETIC_FILE_ID", "file_unique_id": "SYNTHETIC_UNIQUE_ID"}
                self.business(**{kind: [value] if kind == "photo" else value})
                key = next(iter(self.harness.links))
                self.direct(text=f"/start {key}")
                self.assertFalse(any(m in {"sendPhoto", "sendDocument"} for m, _ in self.api.calls))
                query = self.button_query("media", 30)
                self.harness.handle({"callback_query": query})
                self.harness.handle({"callback_query": query})
                sends = [(m, p) for m, p in self.api.calls if m in {"sendPhoto", "sendDocument"}]
                self.assertEqual(len(sends), 1)
                self.assertEqual(sends[0][1], {"chat_id": 30, kind: "SYNTHETIC_FILE_ID"})
                self.assertNotIn("SYNTHETIC_UNIQUE_ID", json.dumps(sends))

    def test_disable_connection_and_missing_rights_stop_replies(self):
        self.resume()
        self.business()
        self.api.messages.clear()
        connection = deepcopy(CONNECTION)
        connection["is_enabled"] = False
        self.harness.handle({"business_connection": connection})
        self.business()
        self.assertFalse(self.api.messages)
        connection["is_enabled"] = True
        connection["rights"] = {}
        self.harness.handle({"business_connection": connection})
        self.business()
        self.assertFalse(self.api.messages)

    def test_stale_enabled_connection_event_is_revalidated_before_reply(self):
        self.resume()
        self.api.connection["is_enabled"] = False
        self.harness.handle({"business_connection": deepcopy(CONNECTION)})
        self.business()
        self.assertFalse(self.api.messages)

    def test_old_message_and_expired_callback_have_no_side_effects(self):
        self.resume()
        self.business(date=999)
        self.assertFalse(self.api.messages)
        self.business()
        query = self.button_query("business_ping", 30)
        self.now += 601
        self.harness.handle({"callback_query": query})
        self.assertEqual(self.harness.events["business_inline_callback_observed"], 0)

    def test_group_statuses_and_channel_is_only_a_subscription_reminder(self):
        for member, expected in (
            ({"status": "member"}, "участие подтверждено"),
            ({"status": "administrator"}, "участие подтверждено"),
            ({"status": "creator"}, "участие подтверждено"),
            ({"status": "left"}, "участие не подтверждено"),
            ({"status": "kicked"}, "участие не подтверждено"),
            ({"status": "restricted", "is_member": True}, "участие подтверждено"),
            ({"status": "restricted", "is_member": False}, "участие не подтверждено"),
            ({"status": "restricted"}, "проверка недоступна"),
        ):
            with self.subTest(member=member):
                self.api.members[(-10012, 30)] = member
                self.direct()
                self.click("group_membership", 30)
                response = self.api.messages[-1][1]
                self.assertIn("Группа: " + expected, response["text"])
                self.assertIn("Подпишитесь на канал", response["text"])
                self.assertIn("не ограничивает общение и заявки", response["text"])
                self.assertNotIn("Канал:", response["text"])
                self.assertEqual(response["reply_markup"]["inline_keyboard"], [
                    [{"text": "Подписаться на канал", "url": "https://t.me/example_channel"}],
                ])
        self.assertFalse(any(p.get("chat_id") == -10011 for _, p in self.api.calls))

    def test_group_membership_error_or_lost_admin_not_reported_as_absence(self):
        for error in (TelegramError(429, 3), TelegramError(403), {"status": "unknown"}):
            self.api.members[(-10012, 30)] = error
            self.direct()
            self.click("group_membership", 30)
            text = self.api.messages[-1][1]["text"]
            self.assertIn("Группа: проверка недоступна", text)
            self.assertNotIn("не подтверждено", text)
            self.assertIn("Подпишитесь на канал", text)
        for own in ({"status": "member"}, TelegramError(403)):
            self.api.members[(-10012, 10)] = own
            self.api.calls.clear()
            self.click("group_membership", 30)
            self.assertIn("Группа: проверка недоступна", self.api.messages[-1][1]["text"])
            self.assertFalse(any(m == "getChatMember" and p["user_id"] == 30 for m, p in self.api.calls))

    def test_inaccessible_channel_does_not_block_preflight_group_or_handoff(self):
        # FakeAPI raises AssertionError on ANY channel request, rather than
        # returning a convenient membership error that the application could ignore.
        preflight(self.api, self.harness.settings)
        self.direct()
        self.click("group_membership", 30)
        self.assertIn("Группа: участие подтверждено", self.api.messages[-1][1]["text"])
        self.api.members[(-10012, 30)] = {"status": "left"}
        self.click("group_membership", 30)
        self.resume()
        self.business()
        key = next(iter(self.harness.links))
        self.direct(text=f"/start {key}")
        self.assertEqual(self.harness.events["owned_start_link_consumed"], 1)
        self.assertFalse(any(p.get("chat_id") == -10011 for _, p in self.api.calls))
        self.assertEqual(self.harness.events["group_membership_checked"], 2)


class ReceiverTests(unittest.TestCase):
    def test_lock_prevents_second_receiver_and_releases_after_exit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "runtime"
            with receiver_lock(path, "synthetic_token"):
                with self.assertRaises(TestModeError):
                    with receiver_lock(path, "synthetic_token"):
                        self.fail("second receiver")
            with receiver_lock(path, "synthetic_token"):
                contents = list(path.iterdir())
                self.assertEqual(len(contents), 1)
                self.assertNotIn("synthetic_token", contents[0].name)
                self.assertEqual(contents[0].read_text(), str(__import__("os").getpid()))

    def test_lock_rejects_public_directory_and_symlink_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            path.chmod(0o755)
            with self.assertRaises(TestModeError):
                with receiver_lock(path, "synthetic_token"):
                    self.fail()
            path.chmod(0o700)
            with receiver_lock(path, "synthetic_token"):
                lock_path = next(path.iterdir())
            lock_path.unlink()
            target = path / "other"
            target.write_text("do not touch")
            lock_path.symlink_to(target)
            with self.assertRaises(TestModeError):
                with receiver_lock(path, "synthetic_token"):
                    self.fail()
            self.assertEqual(target.read_text(), "do not touch")

    def test_poll_offsets_acknowledge_processed_updates_without_reset(self):
        class Harness:
            def __init__(self):
                self.seen = []
            def handle(self, update):
                self.seen.append(update["update_id"])
        clock, calls = [0], []
        class API:
            def call(self, method, **params):
                self_method = method
                calls.append((self_method, params))
                clock[0] += 1
                return [{"update_id": 5}, {"update_id": 6}] if clock[0] == 1 else [{"update_id": 6}, {"update_id": 7}]
        harness = Harness()
        poll(API(), harness, seconds=2, monotonic=lambda: clock[0])
        self.assertEqual(harness.seen, [5, 6, 7])
        self.assertNotIn("offset", calls[0][1])
        self.assertEqual(calls[1][1]["offset"], 7)
        self.assertEqual(calls[0][1]["allowed_updates"], ALLOWED_UPDATES)
        self.assertTrue(all(m == "getUpdates" for m, _ in calls))

    def test_poll_failure_stops_without_retry_or_ack(self):
        calls = []
        class API:
            def call(self, method, **params):
                calls.append((method, params))
                return [{"update_id": 5}]
        class Harness:
            def handle(self, update):
                raise TelegramError(409)
        with self.assertRaises(TelegramError):
            poll(API(), Harness(), seconds=2)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("offset", calls[0][1])
