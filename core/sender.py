from __future__ import annotations

import html
import json
import queue
import random
import smtplib
import threading
import time
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.charset import Charset, BASE64, QP
from email.utils import formataddr, formatdate, make_msgid, format_datetime
from datetime import datetime, timezone, timedelta
import zlib
from collections import defaultdict
from itertools import zip_longest
from pathlib import Path
from typing import Any, Callable

from core.content import ContentManager, html_to_plain_text, plain_to_html
from core.logger import JsonLogger
from core.proxy_manager import ProxyManager
from core.queue_manager import Recipient
from core.smtp_manager import SmtpManager, SmtpStatus, connect_smtp, smtp_keep_alive, classify_auth_error
from core.stats import SendStats
from core.domain_config import get_delay, get_warmup_factor, get_domain_group, get_max_per_conn
from core.appenv import writable_base

STATE_DIR = writable_base() / "data"
STATE_FILE = STATE_DIR / "queue-state.json"

import re
_STRIP_TAGS_RE = re.compile(r'<[^>]+>')
_WHITESPACE_RE = re.compile(r'\s+')

# Слова почтовика, которые ДЕЙСТВИТЕЛЬНО означают смерть аккаунта (блок/бан).
# Границы слова \b важны: без них "blocked" (частый текст про репутацию IP)
# ловился бы как "locked" и ошибочно хоронил живой аккаунт.
_ACCOUNT_DEAD_RE = re.compile(
    r"\b(locked|disabled|suspended|deactivated|compromised|terminated)\b")


def classify_send_error(exc: Exception) -> str:
    """Классифицируем ошибку отправки одним из трёх исходов (баг #12):
      • "recipient" — отвергнут адрес получателя (SMTPRecipientsRefused):
                      пропустить адрес, аккаунт и соединение НЕ трогать;
      • "block"     — аккаунт заблокирован почтовиком (явные слова): насмерть;
      • "other"     — контент 554 / sender-5xx / обрыв / таймаут: аккаунт НЕ
                      хоронить, порвать соединение и взять свежее, адрес ретраить.
    Раньше любой код ответа >=500 звал mark_hard_dead — один каприз контент-
    фильтра или отказ по репутации IP выбивал живого отправителя навсегда.
    Проверку адреса делаем ПЕРВОЙ: отказ получателю никогда не про наш аккаунт,
    даже если в тексте есть слово вроде 'disabled' (это про ящик получателя)."""
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return "recipient"
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        # #11: 535 на логине трактуем тем же classify_auth_error, что и проверка.
        _raw = getattr(exc, "smtp_error", "") or ""
        _amsg = _raw.decode(errors="replace") if isinstance(_raw, bytes) else str(_raw or exc)
        _bucket, _ = classify_auth_error(_amsg)
        # Это уже SMTPAuthenticationError — сервер отверг логин. Такой отказ
        # постоянный: аккаунт не сможет слать в этот прогон, выбиваем ("block"),
        # чтобы не крутить его впустую. Исключение — явный троттлинг ("too many",
        # "rate"): он временный, лечится повтором через другой прокси ("other").
        return "other" if _bucket == "throttle" else "block"
    msg = str(getattr(exc, "smtp_error", "") or exc).lower()
    if _ACCOUNT_DEAD_RE.search(msg):
        return "block"
    return "other"

def interleave_by_domain(recipients: list[Recipient]) -> list[Recipient]:
    by_domain = defaultdict(list)
    for r in recipients:
        domain = r.email.split("@")[-1].lower() if "@" in r.email else "unknown"
        by_domain[domain].append(r)
        
    sorted_lists = sorted(by_domain.values(), key=len, reverse=True)
    
    interleaved = []
    for group in zip_longest(*sorted_lists):
        for r in group:
            if r is not None:
                interleaved.append(r)
    return interleaved

def split_evenly(items: list[Recipient], n: int) -> list[list[Recipient]]:
    if n <= 0:
        return [items]
    k, m = divmod(len(items), n)
    return [items[i * k + min(i, m) : (i + 1) * k + min(i + 1, m)] for i in range(n)]


import string
import uuid
import time as time_module


_DOMAIN_CLIENT_MAP = {
    'gmail.com': 'gmail', 'googlemail.com': 'gmail',
    'outlook.com': 'outlook', 'hotmail.com': 'outlook', 'live.com': 'outlook', 'msn.com': 'outlook',
    'yahoo.com': 'yahoo', 'ymail.com': 'yahoo',
    'icloud.com': 'apple', 'me.com': 'apple', 'mac.com': 'apple',
    'gmx.com': 'generic', 'gmx.net': 'generic', 'gmx.de': 'generic',
    'zohomail.com': 'generic', 'zoho.com': 'generic',
}

def _get_client_style(sender_email: str) -> str:
    domain = sender_email.split('@')[-1].lower() if '@' in sender_email else ''
    return _DOMAIN_CLIENT_MAP.get(domain, 'generic')


def get_random_boundary(sender_email: str = "") -> str:
    rnd = random.SystemRandom()
    style = _get_client_style(sender_email)

    if style == 'gmail':
        templates = [
            lambda: f"{''.join(rnd.choice(string.ascii_letters + string.digits) for _ in range(28))}",
            lambda: f"{''.join(rnd.choice(string.digits) for _ in range(20))}",
        ]
    elif style == 'outlook':
        templates = [
            lambda: f"----=_Part_{rnd.randint(1000,99999)}_{rnd.randint(1000000,9999999)}",
            lambda: f"----=_NextPart_000_{rnd.randint(1000,9999)}_{''.join(rnd.choice(string.ascii_uppercase + string.digits) for _ in range(8))}",
            lambda: f"--_000_{''.join(rnd.choice(string.ascii_uppercase + string.digits) for _ in range(16))}",
        ]
    elif style == 'apple':
        templates = [
            lambda: f"Apple-Mail-{''.join(rnd.choice(string.ascii_uppercase + string.digits) for _ in range(8))}",
            lambda: f"Apple-Mail=_{''.join(rnd.choice(string.ascii_uppercase + string.digits) for _ in range(12))}",
        ]
    elif style == 'yahoo':
        templates = [
            lambda: f"{''.join(rnd.choice(string.digits) for _ in range(10))}_{rnd.randint(100000,999999)}",
            lambda: f"----=_Part_{''.join(rnd.choice(string.digits) for _ in range(8))}",
        ]
    else:
        templates = [
            lambda: f"==============_{''.join(rnd.choice(string.ascii_letters + string.digits) for _ in range(16))}==",
            lambda: f"=_mixed_{''.join(rnd.choice(string.ascii_letters + string.digits) for _ in range(20))}_",
            lambda: f"B_{''.join(rnd.choice(string.ascii_letters + string.digits) for _ in range(10))}",
            lambda: ''.join(rnd.choice(string.ascii_letters + string.digits) for _ in range(28)),
        ]
    return rnd.choice(templates)()

def _generate_message_id(domain: str, sender_email: str = "") -> str:
    rnd = random.SystemRandom()
    style = _get_client_style(sender_email) if sender_email else 'generic'

    if style == 'gmail':
        templates = [
            lambda: f"<{''.join(rnd.choice(string.ascii_letters + string.digits) for _ in range(22))}@mail.{domain}>",
            lambda: f"<{''.join(rnd.choice(string.ascii_letters + string.digits) for _ in range(32))}@mail.{domain}>",
        ]
    elif style == 'outlook':
        templates = [
            lambda: f"<{uuid.uuid4().hex.upper()}@{domain}>",
            lambda: f"<{''.join(rnd.choice(string.ascii_uppercase + string.digits) for _ in range(32))}@{domain}>",
        ]
    elif style == 'apple':
        templates = [
            lambda: f"<{uuid.uuid4().hex.upper()}-{uuid.uuid4().hex[:4].upper()}@{domain}>",
            lambda: f"<{uuid.uuid4().hex.upper()}@{domain}>",
        ]
    elif style == 'yahoo':
        templates = [
            lambda: f"<{rnd.randint(100000000,999999999)}.{rnd.randint(100000,999999)}.{int(time_module.time())}@{domain}>",
        ]
    else:
        templates = [
            lambda: f"<{uuid.uuid4()}@{domain}>",
            lambda: f"<{int(time_module.time())}.{rnd.randint(10000,99999)}.{''.join(rnd.choice(string.ascii_letters + string.digits) for _ in range(8))}@{domain}>",
        ]
    return rnd.choice(templates)()


_TZ_OFFSETS_MIN = [-480, -420, -360, -300, -240, -180, 0, 60, 120, 180, 330, 480, 540, 600]


def _sender_tz(from_email: str) -> timezone:
    h = zlib.crc32((from_email or "x").encode("utf-8", "ignore"))
    return timezone(timedelta(minutes=_TZ_OFFSETS_MIN[h % len(_TZ_OFFSETS_MIN)]))


def _vary_sender_name(name: str, rnd: random.SystemRandom) -> str:
    if not name:
        return name
    r = rnd.random()
    parts = name.split()
    if len(parts) >= 2 and parts[0] and parts[1]:
        if r < 0.15:
            return parts[0]
        if r < 0.25:
            return f"{parts[0]} {parts[1][0]}."
    if r >= 0.80:
        return name.lower()
    return name


def _client_agent(style: str, rnd: random.SystemRandom):
    if style == 'apple':
        if rnd.random() < 0.85:
            build = f"{rnd.randint(3800,4100)}.{rnd.randint(100,900)}.{rnd.randint(1,99)}"
            ios = f"{rnd.randint(22,24)}{rnd.choice('ABCDEF')}{rnd.randint(10,99)}"
            return ("X-Mailer", rnd.choice([
                f"Apple Mail (2.{build})", f"iPhone Mail ({ios})", f"iPad Mail ({ios})",
            ]))
    elif style == 'outlook':
        if rnd.random() < 0.70:
            return ("X-Mailer", rnd.choice([
                "Microsoft Outlook 16.0",
                f"Microsoft Outlook 16.0.{rnd.randint(17000,19500)}.{rnd.randint(10000,99999)}",
            ]))
    elif style == 'generic':
        if rnd.random() < 0.30:
            rv = rnd.choice(["128.0", "140.0", "141.0", "145.0", "146.0"])
            os_part = rnd.choice([
                "Windows NT 10.0; Win64; x64",
                "Macintosh; Intel Mac OS X 10.15",
                "X11; Linux x86_64",
            ])
            return ("User-Agent",
                    f"Mozilla/5.0 ({os_part}; rv:{rv}) Gecko/20100101 Thunderbird/{rv}")
    return None


def build_message(
    from_email: str,
    to_email: str,
    subject: str,
    body: str,
    is_html: bool,
    sender_name: str = "",
    cc_addrs: list[str] | None = None,
    plain_text_only: bool = False,
) -> Any:
    rnd = random.SystemRandom()

    rnd_charset_str = rnd.choice(["utf-8", "UTF-8"])
    
    if plain_text_only:
        c = Charset(rnd_charset_str)
        c.body_encoding = QP if rnd.random() < 0.5 else BASE64
        msg = MIMEText(body, "plain", _charset=c)
        # format=flowed/delsp=yes говорит почтовику «можешь переносить длинные строки
        # по ширине экрана». Но при переносе delsp «съедает» пробел и может РАЗОРВАТЬ
        # длинную ссылку — на телефоне она склеивается с текстом и перестаёт кликаться.
        # Для писем СО ССЫЛКОЙ флаг не ставим; для чистого
        # текста без ссылок оставляем как было — там он безопасен и даёт вариативность.
        if "http" not in body and rnd.random() < 0.5:
            msg.set_param("format", "flowed")
            msg.set_param("delsp", "yes")
    else:
        msg = MIMEMultipart("alternative", boundary=get_random_boundary(from_email))
        
        plain_body = html_to_plain_text(body) if is_html else body
        
        if is_html:
            html_body = body
        else:
            html_body = plain_to_html(body)

        c_plain = Charset(rnd_charset_str)
        c_plain.body_encoding = QP if rnd.random() < 0.5 else BASE64
        c_html = Charset(rnd.choice(["utf-8", "UTF-8"]))
        c_html.body_encoding = QP if rnd.random() < 0.5 else BASE64
            
        part_plain = MIMEText(plain_body, "plain", _charset=c_plain)
        # См. комментарий выше: flowed/delsp может разорвать длинный URL на мобильном,
        # поэтому для текста со ссылкой его не ставим (в теле письма ссылка есть почти всегда).
        if "http" not in plain_body and rnd.random() < 0.5:
            part_plain.set_param("format", "flowed")
            part_plain.set_param("delsp", "yes")
            
        part_html = MIMEText(html_body, "html", _charset=c_html)
        
        msg.attach(part_plain)
        msg.attach(part_html)

    sender_name = _vary_sender_name(sender_name, rnd)
    from_header = formataddr((sender_name, from_email)) if sender_name else from_email
    
    jitter_sec = rnd.randint(-300, 0)
    jitter_time = time_module.time() + jitter_sec
    date_header = format_datetime(datetime.fromtimestamp(jitter_time, _sender_tz(from_email)))

    sender_domain = from_email.split("@")[-1] if "@" in from_email else "localhost"
    message_id = _generate_message_id(sender_domain, from_email)

    cc_header = ", ".join(cc_addrs) if cc_addrs else None

    content_lang = None
    if rnd.random() < 0.8:
        cyr = sum(1 for ch in subject + body if 0x0400 <= ord(ch) <= 0x04FF)
        lat = sum(1 for ch in subject + body if (0x41 <= ord(ch) <= 0x5A) or (0x61 <= ord(ch) <= 0x7A))
        if cyr > lat:
            content_lang = rnd.choice(["ru", "ru-RU"])
        else:
            content_lang = rnd.choice(["en", "en-US", "en-GB"])

    style = _get_client_style(from_email)
    if style == 'gmail':
        order = ["MIME-Version", "Date", "Message-ID", "Subject", "From", "To"]
    elif style == 'outlook':
        order = ["From", "To", "Subject", "Date", "Message-ID", "MIME-Version"]
    elif style == 'apple':
        order = ["From", "Content-Language", "Subject", "Date", "Message-ID", "To", "MIME-Version"]
    elif style == 'yahoo':
        order = ["Date", "From", "To", "Message-ID", "Subject", "MIME-Version"]
    else:
        order = rnd.choice([
            ["Message-ID", "Date", "MIME-Version", "From", "Subject", "To"],
            ["Date", "From", "To", "Subject", "Message-ID", "MIME-Version"],
            ["From", "Date", "Subject", "To", "Message-ID", "MIME-Version"],
        ])

    header_pool = {
        "From": from_header,
        "To": to_email,
        "Subject": subject,
        "Date": date_header,
        "Message-ID": message_id,
    }
    if cc_header:
        header_pool["Cc"] = cc_header
    if content_lang:
        header_pool["Content-Language"] = content_lang

    if rnd.random() < 0.35:
        header_pool["Reply-To"] = from_header

    header_pool["List-Unsubscribe"] = f"<mailto:{from_email}?subject=unsubscribe>"

    agent = _client_agent(style, rnd)
    if agent:
        header_pool[agent[0]] = agent[1]

    for key in order:
        if key in header_pool:
            msg[key] = header_pool.pop(key)
    for key, val in header_pool.items():
        msg[key] = val


    return msg


def _envelope_recipients(
    to_email: str,
    cc_addrs: list[str] | None = None,
    bcc_addrs: list[str] | None = None,
) -> list[str]:
    addrs = [to_email]
    if cc_addrs:
        addrs.extend(cc_addrs)
    if bcc_addrs:
        addrs.extend(bcc_addrs)
    return addrs


def resolve_delay(delay_sec: float, per_minute: float) -> float:
    if per_minute and per_minute > 0:
        return 60.0 / per_minute
    return delay_sec


def send_test(
    to_email: str,
    content_mgr: ContentManager,
    smtp_mgr: SmtpManager,
    proxy_mgr: ProxyManager,
    logger: JsonLogger,
) -> tuple[bool, str]:
    t0 = time.time()

    smtp_acc = smtp_mgr.get_next()
    if not smtp_acc:
        return False, "No alive SMTP accounts"

    proxy = proxy_mgr.get_next()
    # Та же защита, что и в рассылке: при загруженных, но мёртвых прокси не шлём
    # тест напрямую с реального IP — честнее вернуть ошибку, чем втихую засветиться.
    if proxy is None and proxy_mgr.count_total > 0:
        return False, "Нет живых прокси — тест не отправлен (чтобы не слать с твоего реального IP)"
    proxy_addr = f"{proxy.host}:{proxy.port}" if proxy else ""

    variables = {
        "email": to_email,
        "name": "Тестовый_Пользователь",
        "country": "USA",  # плейсхолдер: чтобы {{country}} был виден и в тестовом письме
        "gender": "male",  # плейсхолдер: тот же канон (male/female), что отдаёт боевой путь
        "senderName": "",
    }

    sender_name = content_mgr.get_random_sender_name()
    variables["senderName"] = sender_name

    link_cache = {} if content_mgr.consistent_links else None

    try:
        subject = content_mgr.get_random_subject(variables, link_cache=link_cache)
        if not subject:
            subject = "(no subjects loaded)"
        body, is_html = content_mgr.get_random_body(variables, link_cache=link_cache)
        if not body:
            body, is_html = "(no body loaded)", False
    except ValueError as exc:
        return False, str(exc)

    conn = None
    try:
        msg = build_message(smtp_acc.email, to_email, subject, body, is_html, sender_name)
        conn = connect_smtp(smtp_acc, proxy=proxy)
        conn.sendmail(smtp_acc.email, [to_email], msg.as_string())
        conn.quit()
        conn = None
        elapsed = round(time.time() - t0, 2)
        smtp_acc.sent_count += 1

        info = f"отправлено за {elapsed} сек через {smtp_acc.email}"
        if proxy_addr:
            info += f" (прокси {proxy_addr})"

        logger.log_test(
            to_email, smtp_acc.email, proxy_addr, subject, "sent", elapsed=elapsed,
        )
        return True, info

    except Exception as exc:
        logger.log_test(
            to_email, smtp_acc.email, proxy_addr, subject, "error", error_text=str(exc),
        )
        return False, f"{exc}"
    finally:
        if conn:
            try:
                conn.quit()
            except Exception:
                pass


def generate_preview(
    content_mgr: ContentManager,
    smtp_mgr: SmtpManager,
    to_sample: str = "recipient@example.com",
) -> str:
    smtp_acc = smtp_mgr.get_next()
    from_email = smtp_acc.email if smtp_acc else "smtp@not-loaded"

    sender_name = content_mgr.get_random_sender_name()

    variables = {
        "email": to_sample,
        "name": "Тестовый_Пользователь",
        "country": "USA",  # плейсхолдер для {{country}} в тестовой выборке
        "gender": "male",  # плейсхолдер для {{gender}} в тестовой выборке
        "senderName": sender_name,
    }

    link_cache = {} if content_mgr.consistent_links else None

    try:
        subject = content_mgr.get_random_subject(variables, link_cache=link_cache) or "(no subjects)"
        body, is_html = content_mgr.get_random_body(variables, link_cache=link_cache)
        if not body:
            body = "(no body loaded)"
    except ValueError as exc:
        return f"Error: {exc}"

    fmt = "HTML" if is_html else "Plain Text"
    from_line = formataddr((sender_name, from_email)) if sender_name else from_email

    lines = [
        f"From:      {from_line}",
        f"To:        {to_sample}",
        f"Subject:   {subject}",
        f"Format:    {fmt}",
        "─" * 55,
        body,
    ]
    return "\n".join(lines)


def save_queue_state(
    remaining: list[Recipient],
    sent_count: int,
    total: int,
) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    data = {
        "remaining": [r.to_dict() for r in remaining],
        "sent_count": sent_count,
        "total": total,
        "saved_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    # N3: атомарная запись — пишем во временный файл рядом и подменяем им боевой
    # через Path.replace (атомарный rename на той же ФС). Иначе краш посреди
    # write_text рвёт queue-state на полуслове, и при следующем старте вся
    # недоотправленная база теряется (load_queue_state не разберёт обрывок).
    tmp = STATE_FILE.with_suffix(STATE_FILE.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(STATE_FILE)


def load_queue_state() -> dict | None:
    if not STATE_FILE.exists():
        return None
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        raw = data.get("remaining")
        if not raw:
            return None
        recipients: list[Recipient] = []
        for item in raw:
            if isinstance(item, str):
                recipients.append(Recipient(email=item))
            elif isinstance(item, dict):
                recipients.append(Recipient.from_dict(item))
        data["remaining"] = recipients
        return data
    except (json.JSONDecodeError, KeyError):
        return None


def clear_queue_state() -> None:
    if STATE_FILE.exists():
        STATE_FILE.unlink(missing_ok=True)


class CampaignSender:


    def __init__(
        self,
        recipients: list[Recipient],
        content_mgr: ContentManager,
        smtp_mgr: SmtpManager,
        proxy_mgr: ProxyManager,
        stats: SendStats,
        logger: JsonLogger,
        cc_addrs: list[str] | None = None,
        bcc_addrs: list[str] | None = None,
        cc_percent: int = 0,
        bcc_percent: int = 0,
        on_status: Callable[[str], Any] | None = None,
        on_finished: Callable[[], Any] | None = None,
    ) -> None:
        self.recipients = list(recipients)
        self.content_mgr = content_mgr
        self.smtp_mgr = smtp_mgr
        self.proxy_mgr = proxy_mgr
        self.stats = stats
        self.logger = logger

        self.cc_addrs = cc_addrs or []
        self.bcc_addrs = bcc_addrs or []
        self.cc_percent = max(0, min(100, cc_percent))
        self.bcc_percent = max(0, min(100, bcc_percent))

        self.on_status = on_status
        self.on_finished = on_finished

        self.stop_event = threading.Event()
        self.pause_event = threading.Event()
        self.pause_event.set()

        self._thread: threading.Thread | None = None
        self._idx: int = 0
        self._save_counter: int = 0
        self._running = False
        self._retry_counts: dict[str, int] = {}
        self._retry_lock = threading.Lock()
        self._max_retries = 3
        self._sent_atomic = 0
        self._sent_lock = threading.Lock()
        self._bind_proxy = False
        # #7: аренда аккаунтов живёт на инстансе, чтобы существовать при ЛЮБОМ
        # способе запуска воркера (в т.ч. в тестах, минующих запуск кампании).
        # Метод запуска кампании переинициализирует её заново на каждый прогон.
        self._leased_accounts: set[str] = set()
        self._lease_lock = threading.Lock()

    @property
    def running(self) -> bool:
        return self._running

    @property
    def paused(self) -> bool:
        return not self.pause_event.is_set()


    def start(self, delay: float = 1.0, jitter: float = 0.5, max_threads: int = 0,
              max_per_conn: int = 50, max_per_acc: int = 0, bind_proxy: bool = False) -> None:
        if self._running:
            return
        self._running = True
        self._bind_proxy = bool(bind_proxy)
        self.stop_event.clear()
        self.pause_event.set()
        self.stats.resume()

        threading.Thread(
            target=self._worker_dispatcher, args=(delay, jitter, max_threads, max_per_conn, max_per_acc), daemon=True,
        ).start()

    def stop(self) -> None:
        self.stop_event.set()
        self.pause_event.set()
        self._save_state()

    def pause(self) -> None:
        self.pause_event.clear()
        self.stats.pause()
        self._save_state()

    def resume(self) -> None:
        self.pause_event.set()
        self.stats.resume()


    def _worker_dispatcher(self, delay: float, jitter: float, max_threads: int, max_per_conn: int, max_per_acc: int) -> None:
        total = len(self.recipients)
        self.stats.start(total)
        self._emit(f"▶ Старт рассылки — писем в очереди: {total}")

        alive_smtps = [a for a in self.smtp_mgr.accounts if a.status == SmtpStatus.ALIVE]
        if not alive_smtps:
            self._emit("⛔ Нет живых SMTP-аккаунтов — рассылка остановлена")
            self.stats.stop()
            self._running = False
            if self.on_finished:
                self.on_finished()
            return

        num_workers = len(alive_smtps)
        if max_threads > 0:
            num_workers = min(num_workers, max_threads)
            
        self._emit(f"⚙ Работают {num_workers} поток(ов) — по одному на живой аккаунт; очередь перемешана по доменам")

        shuffled = interleave_by_domain(self.recipients)
        
        self.global_q = queue.Queue()
        for r in shuffled:
            self.global_q.put(r)

        worker_threads = []
        
        self._acc_sent = defaultdict(int)
        self._acc_sent_lock = threading.RLock()
        # #7: эксклюзивная аренда аккаунтов — один живой аккаунт не отдаём двум
        # потокам одновременно (иначе два потока льют через один sticky-IP
        # параллельно, и почта видит спешку/дубль и режет скорость).
        self._leased_accounts: set[str] = set()
        self._lease_lock = threading.Lock()

        state_lock = threading.Lock()
        
        def safe_save_progress():
            with state_lock:
                self._save_counter += 1
                if self._save_counter >= max(50, max_per_conn):
                    self._save_state()
                    self._save_counter = 0

        for i in range(num_workers):
            t = threading.Thread(
                target=self._smtp_worker_thread,
                args=(delay, jitter, max_per_conn, max_per_acc, safe_save_progress),
                daemon=True,
                name=f"SMTPWorker-{i+1}"
            )
            worker_threads.append(t)
            t.start()

        revival = threading.Thread(target=self._revival_loop, daemon=True, name="Revival")
        revival.start()

        for t in worker_threads:
            t.join()

        self.stats.stop()
        self._running = False
        self._save_state()
        snap = self.stats.snapshot
        self._emit(f"🏁 Рассылка завершена — отправлено {snap['sent']}, ошибок {snap['errors']}, "
                   f"время {snap['elapsed_sec']}с. Слать больше нечего.")
        if self.on_finished:
            self.on_finished()
            
    REVIVE_INTERVAL_SEC = 300
    # N2: первый проход оживления делаем быстро, чтобы кратковременный обрыв
    # прокси не держал рассылку на паузе лишние минуты.
    FIRST_REVIVE_SEC = 20
    # Сколько ждём между проверками «ожили ли прокси», пока рассылка стоит на
    # паузе из-за того, что все прокси умерли. Короткий интервал — чтобы быстро
    # реагировать и на возврат прокси, и на нажатие «стоп».
    PROXY_WAIT_SEC = 15

    def _pick_proxy(self, account) -> Any:
        if self._bind_proxy:
            return self.proxy_mgr.get_for_account(account.email)
        return self.proxy_mgr.get_next()

    def _proxy_required(self) -> bool:
        # Прокси обязателен, если пользователь их вообще загрузил. Пустой список
        # прокси = осознанный выбор слать напрямую (например, прогрев с белого IP),
        # поэтому там прямое соединение остаётся легальным. Но как только загружен
        # хотя бы один прокси — прямая отправка с реального IP запрещена.
        return self.proxy_mgr.count_total > 0

    def _lease_next_account(self, max_per_acc: int, prev_email: str | None):
        # #7: отпустить прошлую аренду ЭТОГО потока и занять следующий свободный
        # живой аккаунт — не занятый другим потоком и не упёршийся в лимит.
        # Возвращаем (аккаунт|None, email_который_теперь_занят|None). Логика
        # вынесена в метод (а не в замыкание воркера), чтобы покрыть юнит-тестом.
        with self._lease_lock:
            if prev_email is not None:
                self._leased_accounts.discard(prev_email)
            for _ in range(self.smtp_mgr.count_alive):
                acc = self.smtp_mgr.get_next()
                if not acc:
                    return None, None
                if acc.email in self._leased_accounts:
                    continue
                if max_per_acc > 0:
                    with self._acc_sent_lock:
                        if self._acc_sent[acc.email] >= max_per_acc:
                            continue
                self._leased_accounts.add(acc.email)
                return acc, acc.email
            return None, None

    def _revival_loop(self) -> None:
        first = True
        while True:
            # N2: первый проход — быстрый (обрыв восстановим за секунды, а не
            # через 5 минут), дальше обычный интервал.
            wait = self.FIRST_REVIVE_SEC if first else self.REVIVE_INTERVAL_SEC
            if self.stop_event.wait(wait):
                break
            first = False
            if not self._running:
                break
            # N2: заново «будим» прокси, которых софт похоронил навсегда после
            # 2 неудач — иначе при падении ВСЕХ прокси рассылка висела бы вечно.
            self.proxy_mgr.rearm_given_up()
            for acc in self.smtp_mgr.revive_candidates():
                if self.stop_event.is_set():
                    return
                # Защита от засветки реального IP: прокси обязателен, но живых
                # нет — НЕ проверяем аккаунт напрямую (открыло бы реальный IP).
                rvp = self._pick_proxy(acc)
                if rvp is None and self._proxy_required():
                    continue
                ok = self.smtp_mgr.liveness(acc, rvp)
                self.smtp_mgr.apply_revive(acc, ok)
                self._emit(f"↻ оживление {acc.email}: {'жив, вернул в ротацию' if ok else 'нет'}")
                self.stop_event.wait(2)
            for px in self.proxy_mgr.revive_candidates():
                if self.stop_event.is_set():
                    return
                ok = self.proxy_mgr.liveness(px)
                self.proxy_mgr.apply_revive(px, ok)
                if ok:
                    # #13: прокси ожил — перемерить exit-IP и чёрные списки,
                    # он мог попасть в бан, пока лежал.
                    self.proxy_mgr.recheck_exit_and_dnsbl(px)
                self.stop_event.wait(2)

    def _smtp_worker_thread(self, delay: float, jitter: float, max_per_conn: int, max_per_acc: int, on_progress: Callable) -> None:
        conn = None
        total_recipients = len(self.recipients)
        leased_email: str | None = None  # аккаунт, который держит ЭТОТ поток (#7)

        def get_valid_account() -> SmtpAccount | None:
            # #7: отпускаем прошлую аренду этого потока и берём следующий
            # свободный аккаунт (вся логика — в _lease_next_account, под тестом).
            nonlocal leased_email
            acc, leased_email = self._lease_next_account(max_per_acc, leased_email)
            return acc
        
        smtp_acc = get_valid_account()
        if not smtp_acc:
            return

        proxy = self._pick_proxy(smtp_acc)
        proxy_addr = f"{proxy.host}:{proxy.port}" if proxy else ""

        sent_on_conn = 0
        _send_time = 0.0
        
        while True:
            if self.stop_event.is_set():
                break

            self.pause_event.wait()
            if self.stop_event.is_set():
                break

            try:
                rcpt = self.global_q.get(timeout=1.0)
            except queue.Empty:
                break
                
            domain_delay = get_delay(rcpt.email, base_delay=delay, jitter=jitter)
            warmup = get_warmup_factor(smtp_acc.sent_count, rcpt.email)
            actual_delay = domain_delay * warmup
            
            if _send_time > 2.0:
                actual_delay *= 1.5
                
            actual_delay = max(0.5, actual_delay)

            if actual_delay >= 3:
                _wm = " + прогрев" if warmup > 1.05 else ""
                self._emit(f"⏳ [{smtp_acc.email}] жду {actual_delay:.0f}с как человек"
                           f" (антиспам{_wm}), затем письмо → {rcpt.email}")

            self.stop_event.wait(actual_delay)
            if self.stop_event.is_set():
                self.global_q.put(rcpt)
                break
                
            if max_per_acc > 0:
                with self._acc_sent_lock:
                    if self._acc_sent[smtp_acc.email] >= max_per_acc:
                        new_acc = get_valid_account()
                        if not new_acc:
                            self.global_q.put(rcpt)
                            break
                        smtp_acc = new_acc
                        # #6: аккаунт сменился по лимиту — ОБЯЗАТЕЛЬНО переобрать
                        # и прокси под него (sticky-пара аккаунт↔прокси), иначе
                        # новый аккаунт слал бы через прокси прежнего. Остальные
                        # три точки смены аккаунта это уже делают — тут забыли.
                        proxy = self._pick_proxy(smtp_acc)
                        proxy_addr = f"{proxy.host}:{proxy.port}" if proxy else ""
                        conn = None
            
            if max_per_conn > 0:
                effective_max = max_per_conn
            else:
                effective_max = get_max_per_conn(rcpt.email)
            
            if conn is None or (effective_max > 0 and sent_on_conn >= effective_max):
                if conn:
                    try:
                        conn.quit()
                    except Exception:
                        pass
                
                if effective_max > 0 and sent_on_conn >= effective_max:
                    smtp_acc = get_valid_account()
                    if not smtp_acc:
                        self.global_q.put(rcpt)
                        break
                    proxy = self._pick_proxy(smtp_acc)
                    proxy_addr = f"{proxy.host}:{proxy.port}" if proxy else ""
                
                # ЗАЩИТА ОТ ФЕЙЛ-ОПЕНА: если прокси загружены, но живых не
                # осталось, НЕЛЬЗЯ молча коннектиться напрямую — это засветит
                # реальный IP отправителя. Возвращаем письмо в очередь и ждём,
                # пока _revival_loop поднимет хоть один прокси (или пока не
                # нажмут «стоп»). Пустой список прокси — осознанный выбор слать
                # напрямую, его не трогаем (см. _proxy_required).
                if proxy is None and self._proxy_required():
                    self.global_q.put(rcpt)
                    self._emit(f"🛑 [{smtp_acc.email}] все прокси мертвы — встаю на ПАУЗУ, "
                               f"НЕ шлю напрямую с твоего IP; жду оживления прокси…")
                    while not self.stop_event.is_set():
                        self.stop_event.wait(self.PROXY_WAIT_SEC)
                        if self.stop_event.is_set():
                            break
                        proxy = self._pick_proxy(smtp_acc)
                        if proxy is not None:
                            proxy_addr = f"{proxy.host}:{proxy.port}"
                            self._emit(f"✅ [{smtp_acc.email}] прокси снова живы — продолжаю рассылку")
                            break
                    continue

                tag = f"{smtp_acc.email} "
                _plabel = proxy_addr or "прямое соединение"

                try:
                    self._emit(f"🔌 [{smtp_acc.email}] подключаюсь через {_plabel}…")
                    conn = connect_smtp(smtp_acc, proxy=proxy)
                    sent_on_conn = 0
                    self.proxy_mgr.report_result(proxy, True)
                    self.smtp_mgr.report_connect_result(smtp_acc, True)
                    self._emit(f"✅ [{smtp_acc.email}] соединение установлено — начинаю слать")
                except Exception as exc:
                    self._emit(f"❌ [{smtp_acc.email}] ошибка подключения: {str(exc)[:80]} — беру другой аккаунт/прокси")
                    self.stats.record_error(smtp_acc.email, proxy_addr, smtp_dead=True)
                    self.proxy_mgr.report_result(proxy, False)
                    self.smtp_mgr.report_connect_result(smtp_acc, False)
                    # #11: неверный логин/пароль (535) — это навсегда, не прокси.
                    # Раньше аккаунт лишь «ротировался» и всплывал снова и снова,
                    # забивая лог и тормозя очередь. Фатальную авторизацию
                    # выбиваем сразу; троттлинг/невнятное оставляем на ротацию.
                    if isinstance(exc, smtplib.SMTPAuthenticationError):
                        _raw = getattr(exc, "smtp_error", "") or ""
                        _amsg = _raw.decode(errors="replace") if isinstance(_raw, bytes) else str(_raw or exc)
                        if classify_auth_error(_amsg)[0] != "throttle":
                            self.smtp_mgr.mark_hard_dead(smtp_acc, _amsg)
                    self.global_q.put(rcpt)
                    conn = None
                    smtp_acc = get_valid_account()
                    if not smtp_acc:
                        break
                    proxy = self._pick_proxy(smtp_acc)
                    proxy_addr = f"{proxy.host}:{proxy.port}" if proxy else ""
                    continue

            tag = f"{smtp_acc.email} "
            is_control = getattr(rcpt, "is_control", False)
            if is_control:
                tag = f"{tag}[CONTROL] "

            variables = {
                "email": rcpt.email,
                # Имя из базы. Нет имени (у части базы поле пустое) → подставляем
                # ПУСТО, и движок вычистит {{name}} вместе с прилипшей запятой:
                # письмо уходит БЕЗ имени, а не с префиксом почты («qwerty123,»),
                # который читался роботно и бил по открываемости. У кого имя есть —
                # персонализация как была. Та же логика пустого значения, что у
                # country/gender ниже: нет в базе → пусто → токен вычищается.
                "name": rcpt.name or "",
                # Страна из базы. Если её нет — пусто, и движок просто вычистит
                # {{country}} из шаблона, так что базы без страны не ломаются.
                "country": getattr(rcpt, "country", "") or "",
                # Пол из базы — та же логика: нет в базе → пусто → {{gender}}
                # вычищается движком, базы без пола работают как раньше.
                "gender": getattr(rcpt, "gender", "") or "",
                "senderName": "",
            }
            sender_name = self.content_mgr.get_random_sender_name()
            variables["senderName"] = sender_name

            link_cache = {} if self.content_mgr.consistent_links else None

            try:
                subject = self.content_mgr.get_random_subject(
                    variables, link_cache=link_cache) or "(no subject)"
                body, is_html = self.content_mgr.get_random_body(
                    variables, link_cache=link_cache)
                if not body:
                    body, is_html = "(empty body)", False
            except ValueError as exc:
                self._emit(f"{tag}Content error: {exc}")
                self._record_error(rcpt, smtp_acc.email, proxy_addr, str(exc))
                on_progress()
                self.global_q.task_done()
                continue

            use_cc = bool(self.cc_addrs and random.SystemRandom().randint(1, 100) <= self.cc_percent)
            use_bcc = bool(self.bcc_addrs and random.SystemRandom().randint(1, 100) <= self.bcc_percent)
            actual_cc = self.cc_addrs if use_cc else None
            actual_bcc = self.bcc_addrs if use_bcc else None

            if max_per_acc > 0:
                with self._acc_sent_lock:
                    _reserved = self._acc_sent[smtp_acc.email] < max_per_acc
                    if _reserved:
                        self._acc_sent[smtp_acc.email] += 1
                if not _reserved:
                    self.global_q.put(rcpt)
                    _nxt = get_valid_account()
                    if _nxt is not None:
                        smtp_acc = _nxt
                        proxy = self._pick_proxy(smtp_acc)
                        proxy_addr = f"{proxy.host}:{proxy.port}" if proxy else ""
                        conn = None
                    self.global_q.task_done()
                    continue

            try:
                msg = build_message(
                    smtp_acc.email, rcpt.email, subject, body, is_html,
                    sender_name, cc_addrs=actual_cc,
                )
                envelope_to = _envelope_recipients(
                    rcpt.email, cc_addrs=actual_cc, bcc_addrs=actual_bcc,
                )

                _t0 = time.monotonic()
                conn.sendmail(smtp_acc.email, envelope_to, msg.as_string())
                _send_time = time.monotonic() - _t0
                
                sent_on_conn += 1
                with self._sent_lock:
                    smtp_acc.sent_count += 1

                with self._sent_lock:
                    self._sent_atomic += 1
                
                self.stats.record_sent(smtp_acc.email, proxy_addr)
                self.logger.log_send(
                    rcpt.email, smtp_acc.email, proxy_addr, subject, "sent",
                    control=is_control,
                    had_cc=use_cc, had_bcc=use_bcc,
                )
                _ctrl = " [КОНТРОЛЬ]" if is_control else ""
                _plabel = proxy_addr or "прямое"
                _extra = ((" +CC" if use_cc else "") + (" +BCC" if use_bcc else ""))
                self._emit(
                    f"✓ {self._sent_atomic}/{total_recipients} → {rcpt.email}{_ctrl} · "
                    f"{smtp_acc.email} · {_plabel} · ждал {actual_delay:.0f}с, сеть {_send_time:.1f}с{_extra}")

            except Exception as exc:
                if max_per_acc > 0:
                    with self._acc_sent_lock:
                        if self._acc_sent[smtp_acc.email] > 0:
                            self._acc_sent[smtp_acc.email] -= 1
                err_str = str(exc)
                # Классификация отказа (баг #12): один 5xx НЕ должен убивать
                # аккаунт насмерть. Раньше любой smtp_code>=500 звал
                # mark_hard_dead, и каприз контент-фильтра (554) или отказ по
                # репутации IP выбивал живого отправителя навсегда.
                kind = classify_send_error(exc)
                if kind == "block":
                    # аккаунт реально заблокирован почтовиком — только это насмерть
                    self.smtp_mgr.mark_hard_dead(smtp_acc, err_str)
                    self.stats.record_error(
                        smtp_acc.email, proxy_addr, smtp_dead=True)
                    conn = None
                elif kind == "recipient":
                    # виноват АДРЕС получателя (напр. 550) — курьер и соединение
                    # в порядке, их не трогаем.
                    self.stats.record_error(smtp_acc.email, proxy_addr)
                else:
                    # контент/репутация/обрыв/таймаут: аккаунт НЕ хороним, рвём
                    # соединение и берём свежее.
                    self.stats.record_error(smtp_acc.email, proxy_addr)
                    conn = None

                self.logger.log_send(
                    rcpt.email, smtp_acc.email, proxy_addr, subject,
                    "error", error_text=err_str, control=is_control,
                    had_cc=use_cc, had_bcc=use_bcc,
                )
                self._emit(f"✗ → {rcpt.email} · {smtp_acc.email}: {err_str[:80]}")

                if kind == "recipient":
                    # битый адрес НЕ возвращаем в очередь — повтор не поможет,
                    # иначе будем крутить мёртвый адрес до исчерпания попыток.
                    self._emit(f"{tag}⚠ {rcpt.email}: адрес отвергнут сервером (не аккаунт) — пропускаю")
                else:
                    with self._retry_lock:
                        retries = self._retry_counts.get(rcpt.email, 0)
                        if retries < self._max_retries:
                            self._retry_counts[rcpt.email] = retries + 1
                            self.global_q.put(rcpt)
                        else:
                            self._emit(f"{tag}⚠ {rcpt.email}: исчерпаны попытки ({self._max_retries})")

            self.global_q.task_done()
            on_progress()
            
        if conn:
            try:
                conn.quit()
            except Exception:
                pass
        # #7: поток уходит — освобождаем арендованный им аккаунт, иначе он
        # останется «занят» навсегда и выпадет из ротации.
        if leased_email is not None:
            with self._lease_lock:
                self._leased_accounts.discard(leased_email)


    def _emit(self, text: str) -> None:
        if self.on_status:
            self.on_status(text)

    def _record_error(self, rcpt: Recipient, smtp: str, proxy: str, err: str) -> None:
        self.stats.record_error(smtp, proxy)
        self.logger.log_send(
            rcpt.email, smtp, proxy, "", "error",
            error_text=err, control=rcpt.is_control,
        )

    def _save_state(self) -> None:
        if not hasattr(self, "global_q"):
            return
        # Снимок очереди БЕЗ опустошения (баг #15). Старый код высыпал всё через
        # get_nowait() и клал обратно — в этот зазор другие воркеры видели
        # пустую очередь и завершались раньше времени (queue.Empty → break), и
        # часть базы не отправлялась. Теперь читаем внутренний deque под
        # мьютексом очереди: снимок атомарный, очередь не пустеет ни на миг.
        try:
            with self.global_q.mutex:
                remaining = list(self.global_q.queue)
        except Exception:
            remaining = []
        with self._sent_lock:
            sent_count = self._sent_atomic
        save_queue_state(remaining, sent_count, len(self.recipients))
