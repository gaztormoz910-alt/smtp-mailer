# -*- coding: utf-8 -*-
"""Regression tests for Dec-8 features (fail-closed proxy guard, scorer _URL_RE, preview UI) and D3 runtime anonymization."""
import json
import os
import re
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from core.logger import JsonLogger
from core.presets import save_preset, load_preset
from core.proxy_manager import ProxyManager, ProxyStatus
from core.queue_manager import Recipient
from core.sender import CampaignSender, build_message, send_test
from core.smtp_manager import SmtpAccount, SmtpManager, SmtpStatus
from core.stats import SendStats
from webui.letter_score import _URL_RE, check_gibberish


class _DummyContent:
    consistent_links = False

    def get_random_sender_name(self):
        return "Alice"

    def get_random_subject(self, v, link_cache=None):
        return "Quick question"

    def get_random_body(self, v, link_cache=None):
        return "Hello, check https://example.com/offer?id=12", False


class _DummyLogger:
    def info(self, *a, **kw): pass
    def warning(self, *a, **kw): pass
    def auth_error(self, *a, **kw): pass
    def spam_block(self, *a, **kw): pass
    def network_error(self, *a, **kw): pass
    def success(self, *a, **kw): pass
    def log_send(self, *a, **kw): pass
    def log_test(self, *a, **kw): pass


class TestDec8FeaturesAndD3(unittest.TestCase):
    def test_send_test_refuses_direct_ip_when_all_proxies_dead(self):
        pm = ProxyManager()
        pm.load_from_lines(["127.0.0.1:1080", "127.0.0.2:1080"])
        for p in pm._proxies:
            p.status = ProxyStatus.DEAD
        sm = SmtpManager()
        sm._accounts.append(SmtpAccount(host="smtp.example.com", port=587, email="u@example.com", password="pw", status=SmtpStatus.ALIVE))

        with patch("core.sender.connect_smtp") as mock_conn:
            ok, msg = send_test("target@example.com", _DummyContent(), sm, pm, _DummyLogger())
        self.assertFalse(ok)
        self.assertIn("Нет живых прокси", msg)
        mock_conn.assert_not_called()

    def test_campaign_sender_proxy_required_and_revival_guard(self):
        pm_loaded = ProxyManager()
        pm_loaded.load_from_lines(["127.0.0.1:1080"])
        for p in pm_loaded._proxies:
            p.status = ProxyStatus.DEAD

        sm = SmtpManager()
        acc = SmtpAccount(host="smtp.example.com", port=587, email="u@example.com", password="pw", status=SmtpStatus.DEAD)
        sm._accounts.append(acc)

        sender = CampaignSender(
            content_mgr=_DummyContent(), smtp_mgr=sm, proxy_mgr=pm_loaded,
            stats=SendStats(), logger=_DummyLogger(), recipients=[Recipient(email="r@example.com")],
        )
        self.assertTrue(sender._proxy_required())

        # _revival_loop must NOT call liveness without a proxy when _proxy_required() is True
        sender._running = True
        calls = 0

        def fake_wait(t=None):
            nonlocal calls
            calls += 1
            if calls > 1:
                sender.stop_event.set()
            return False

        with patch.object(sender.stop_event, "wait", side_effect=fake_wait), \
             patch.object(sm, "liveness") as mock_live:
            sender._revival_loop()
        mock_live.assert_not_called()

        # Empty proxy list allows direct sending choice
        sender_direct = CampaignSender(
            content_mgr=_DummyContent(), smtp_mgr=sm, proxy_mgr=ProxyManager(),
            stats=SendStats(), logger=_DummyLogger(), recipients=[],
        )
        self.assertFalse(sender_direct._proxy_required())

    def test_scorer_url_re_and_gibberish_ignore_url_params(self):
        sample = "Hey Alex, see details at https://example.com/path?utm=qwerasdfzxcv12345&token=zxczxczxc today"
        self.assertEqual(_URL_RE.findall(sample), ["https://example.com/path?utm=qwerasdfzxcv12345&token=zxczxczxc"])
        self.assertFalse(check_gibberish("Quick update", sample))
        self.assertTrue(check_gibberish("qwer asdf", "zxcv asdfg qwertyuiop"))

    def test_preview_list_view_and_padding_present(self):
        root = Path(__file__).resolve().parent.parent
        html = (root / "webui/web/index.html").read_text(encoding="utf-8")
        js = (root / "webui/web/app.js").read_text(encoding="utf-8")
        css = (root / "webui/web/style.css").read_text(encoding="utf-8")
        self.assertIn('id="pv-view"', html)
        self.assertIn('data-v="list"', html)
        self.assertIn("INBOX_FILLERS", js)
        self.assertIn("inboxHTML", js)
        self.assertIn("frameDoc(html, dark, imagesOff, isHtml, client, mobile)", js)
        self.assertIn(".mailui .m-row.m-card", css)

    def test_d3_runtime_outputs_contain_zero_machine_or_user_leaks(self):
        # Verify MIME outputs + JsonLogger JSON/CSV + presets contain no OS username, hostname, or home paths
        msg = build_message(
            "alice.sender@gmail.com",
            "bob.target@yahoo.com",
            "Checking in",
            "Hey Bob, click https://example.com/path",
            is_html=False,
            sender_name="Alice Brown",
        )
        raw_mime = msg.as_string()
        msg_id = msg.get("Message-ID", "")
        self.assertNotIn("@localhost", msg_id.lower())

        host = socket.gethostname()
        user = os.environ.get("USERNAME", "")
        for tok in (user, host):
            if tok and len(tok) >= 4:
                self.assertNotIn(tok.lower(), raw_mime.lower(), f"MIME output leaked {tok!r}")

        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)
            preset_path = pdir / "preset.json"
            save_preset(str(preset_path), {"subject": "Test", "from": "alice.sender@gmail.com"})
            loaded = load_preset(str(preset_path))
            self.assertEqual(loaded["subject"], "Test")

            jlog = pdir / "send.json"
            exp_json = pdir / "export.json"
            exp_csv = pdir / "export.csv"
            rec = json.dumps({
                "timestamp": "1980-01-01T00:00:00Z",
                "recipient": "bob.target@yahoo.com",
                "smtp_used": "alice.sender@gmail.com",
                "proxy_used": "127.0.0.1:1080",
                "subject": "Checking in",
                "status": "sent",
            }, ensure_ascii=False)
            jlog.write_text(rec + "\n", encoding="utf-8")
            JsonLogger.export_json(jlog, exp_json)
            JsonLogger.export_csv(jlog, exp_csv)

            for fpath in (preset_path, exp_json, exp_csv):
                txt = fpath.read_text(encoding="utf-8")
                self.assertNotRegex(txt, r"[A-Za-z]:\\\\Users\\\\")
                for tok in (user, host):
                    if tok and len(tok) >= 4:
                        self.assertNotIn(tok.lower(), txt.lower())


if __name__ == "__main__":
    unittest.main()
