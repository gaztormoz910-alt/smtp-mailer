# -*- coding: utf-8 -*-
"""Regression tests for Dec-18 CampaignSender empty-name handling and D3 output hygiene."""
import os
import queue
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from core.content import substitute
from core.presets import load_preset, save_preset
from core.proxy_manager import ProxyManager
from core.queue_manager import Recipient
from core.sender import CampaignSender, build_message, save_queue_state, load_queue_state
from core.smtp_manager import SmtpAccount, SmtpManager, SmtpStatus


class _RecordingContent:
    consistent_links = False

    def __init__(self):
        self.calls = []

    def get_random_sender_name(self):
        return "Alice"

    def get_random_subject(self, variables, link_cache=None):
        self.calls.append(("subject", dict(variables)))
        return substitute("{{name}}, 3 singles nearby", variables)

    def get_random_body(self, variables, link_cache=None):
        self.calls.append(("body", dict(variables)))
        return substitute("Hey {{name}}, see https://example.com/offer", variables), False


class _NullLogger:
    def log_send(self, *a, **kw):
        pass

    def log_test(self, *a, **kw):
        pass

    def info(self, *a, **kw):
        pass


class _NullStats:
    def start(self, *a, **kw):
        pass

    def stop(self):
        pass

    def resume(self):
        pass

    def pause(self):
        pass

    def record_sent(self, *a, **kw):
        pass

    def record_error(self, *a, **kw):
        pass


class _FakeConn:
    def __init__(self):
        self.sent = []

    def sendmail(self, sender, recipients, msg_str):
        self.sent.append((sender, recipients, msg_str))

    def quit(self):
        pass


class TestDec18NameAndD3(unittest.TestCase):
    def test_campaign_sender_empty_name_strips_token_instead_of_email_prefix(self):
        cm = _RecordingContent()
        sm = SmtpManager()
        sm._accounts.append(
            SmtpAccount(host="smtp.example.com", port=587, email="u@example.com", password="p", status=SmtpStatus.ALIVE)
        )
        recips = [
            Recipient(email="qwerty123@example.com", name=""),
            Recipient(email="bob@example.com", name="Bob"),
        ]
        conn = _FakeConn()
        sender = CampaignSender(
            recipients=recips,
            content_mgr=cm,
            smtp_mgr=sm,
            proxy_mgr=ProxyManager(),
            stats=_NullStats(),
            logger=_NullLogger(),
        )
        sender._acc_sent = {"u@example.com": 0}
        sender._acc_sent_lock = threading.RLock()
        sender._retry_counts = {}
        sender._retry_lock = threading.Lock()
        sender.global_q = queue.Queue()
        for r in recips:
            sender.global_q.put(r)

        with patch("core.sender.connect_smtp", return_value=conn), \
             patch("core.sender.get_delay", return_value=0.0), \
             patch("core.sender.get_warmup_factor", return_value=1.0):
            sender._smtp_worker_thread(0.0, 0.0, 50, 0, lambda: None)

        subj_vars = {v["email"]: v for kind, v in cm.calls if kind == "subject"}
        self.assertEqual(subj_vars["qwerty123@example.com"]["name"], "")
        self.assertEqual(subj_vars["bob@example.com"]["name"], "Bob")

        sent_by_to = {rcpts[0]: raw for _f, rcpts, raw in conn.sent}
        msg_empty = sent_by_to["qwerty123@example.com"]
        self.assertNotIn("qwerty123,", msg_empty)
        self.assertIn("3 singles nearby", msg_empty)
        self.assertIn("Bob, 3 singles nearby", sent_by_to["bob@example.com"])

    def test_d3_queue_state_and_mime_outputs_have_no_local_leaks(self):
        host = socket.gethostname()
        user = os.environ.get("USERNAME", "")
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)
            sf = pdir / "queue-state.json"
            with patch("core.sender.STATE_DIR", pdir), patch("core.sender.STATE_FILE", sf):
                save_queue_state([Recipient(email="target@example.com", name="Alex")], 1, 2)
                loaded = load_queue_state()
                self.assertEqual(loaded["sent_count"], 1)
                raw_state = sf.read_text(encoding="utf-8")
                self.assertNotRegex(raw_state, r"[A-Za-z]:\\\\Users\\\\")
                for tok in (user, host):
                    if tok and len(tok) >= 4:
                        self.assertNotIn(tok.lower(), raw_state.lower())

            pf = pdir / "preset.json"
            save_preset(str(pf), {"subject": "Test", "cc": ""})
            self.assertEqual(load_preset(str(pf))["subject"], "Test")

        mime = build_message("u@gmail.com", "r@yahoo.com", "Hello", "See https://example.com/p", False, sender_name="Alice").as_string()
        for tok in (user, host):
            if tok and len(tok) >= 4:
                self.assertNotIn(tok.lower(), mime.lower())


if __name__ == "__main__":
    unittest.main()
