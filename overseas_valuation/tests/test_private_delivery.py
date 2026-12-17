import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

from overseas_valuation.telegram_setup import requested_chat
from valuation.delivery import DeliveryError, Telegram


class PrivateDeliveryTest(unittest.TestCase):
    def test_private_destination_never_uses_the_public_channel(self):
        env = {"TELEGRAM_BOT_TOKEN": "fixture", "TELEGRAM_CHAT_ID": "@biyosi77"}
        for bad in ("", "@biyosi77", "-10012345", " 1000 ", "１２３"):
            with self.subTest(value=bad), patch.dict(os.environ, {
                    **env, "TELEGRAM_OVERSEAS_CHAT_ID": bad}, clear=True):
                self.assertEqual(Telegram().chat, "@biyosi77")
                with self.assertRaises(DeliveryError):
                    Telegram(private=True)

    def test_private_chat_type_and_id_must_match(self):
        with patch.dict(os.environ, {
                "TELEGRAM_BOT_TOKEN": "fixture", "TELEGRAM_OVERSEAS_CHAT_ID": "9201"}, clear=True):
            sender = Telegram(private=True)
        with patch.object(sender, "_call", return_value={"type":"private","id":9201}) as api:
            sender.check_permission()
            api.assert_called_once_with("getChat", {"chat_id":"9201"})
        for answer in ({"type":"channel","id":9201}, {"type":"private","id":9202}):
            with self.subTest(chat=answer), patch.object(sender, "_call", return_value=answer):
                with self.assertRaises(DeliveryError):
                    sender.check_permission()

    def test_private_document_rejection_keeps_only_known_reason(self):
        with patch.dict(os.environ, {
                "TELEGRAM_BOT_TOKEN": "fixture", "TELEGRAM_OVERSEAS_CHAT_ID": "9201"}, clear=True):
            sender = Telegram(private=True)
        self.assertIn("봇이 차단됨", sender.document_rejection(403, {
            "description":"Forbidden: bot was blocked by the user"}))
        self.assertIn("대화 시작", sender.document_rejection(403, {
            "description":"Forbidden: bot can't initiate conversation with a user"}))
        self.assertEqual(sender.document_rejection(403, {"description":"private 9201"}),
                         "Telegram sendDocument rejected: HTTP 403")

    def test_setup_code_selects_only_one_exact_recent_private_sender(self):
        code = "fixture-code-abcdefgh"
        now = 1800000000

        def event(id, *, kind="private", text=f"/start {code}", date=now, sender=None):
            return {"message":{"from":{"id":sender or id},"chat":{"type":kind,"id":id},"text":text,"date":date}}

        valid = event(9201)
        invalid = [event(9202, kind="group"), event(9203, text="/start other"),
                   event(9204, date=now-86401), event(9205, sender=9206)]
        self.assertEqual(requested_chat(invalid+[valid,valid], code, now), 9201)
        for events in (invalid, invalid+[valid,event(9202)]):
            with self.assertRaises(DeliveryError):
                requested_chat(events, code, now)

    def test_owned_session_refreshes_before_send_document_and_sanitizes_errors(self):
        with patch.dict(os.environ, {
            "TELEGRAM_BOT_TOKEN": "secret-token-123", "TELEGRAM_OVERSEAS_CHAT_ID": "9201"
        }, clear=True):
            sender = Telegram(private=True)
        initial_session = sender.session
        fresh_session = MagicMock()
        fresh_session.post.side_effect = requests.exceptions.ConnectionError("RemoteDisconnected")
        with tempfile.TemporaryDirectory() as work, patch.object(initial_session, "close") as close_mock, patch(
            "valuation.delivery.requests.Session", return_value=fresh_session
        ):
            doc = Path(work) / "sample.xlsx"
            doc.write_bytes(b"PK")
            with self.assertRaises(DeliveryError) as ctx:
                sender.send_document(doc, "caption")
        close_mock.assert_called_once()
        self.assertIs(sender.session, fresh_session)
        self.assertIn("ConnectionError", str(ctx.exception))
        self.assertNotIn("secret-token-123", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
