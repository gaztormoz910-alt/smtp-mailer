from __future__ import annotations

import re
import threading
import time
import zlib
import json
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Optional
import ssl

import socks

from core.storage import load_lines, load_lines_from_url
from core.blacklist import check_ip as _bl_check_ip
from core.appenv import writable_base


class ProxyStatus(Enum):
    UNTESTED = "Untested"
    ALIVE = "Alive"
    DEAD = "Dead"


@dataclass
class ProxyEntry:
    protocol: str
    host: str
    port: int
    username: str = ""
    password: str = ""
    status: ProxyStatus = ProxyStatus.UNTESTED
    passed_server: str = ""
    country: str = ""
    exit_ip: str = ""
    ping_ms: int = 0
    blacklist_clean: bool | None = None
    blacklist_hits: list[str] | None = None
    last_error: str = ""
    send_fails: int = 0
    revive_attempts: int = 0
    gave_up: bool = False


    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}"

    @property
    def url(self) -> str:
        auth = f"{self.username}:{self.password}@" if self.username else ""
        return f"{self.protocol}://{auth}{self.host}:{self.port}"

    @property
    def score(self) -> int:
        if self.status != ProxyStatus.ALIVE:
            return 0
        s = 50
        if self.ping_ms > 0:
            if self.ping_ms < 200:
                s += 30
            elif self.ping_ms < 500:
                s += 20
            elif self.ping_ms < 1000:
                s += 10
        if self.blacklist_clean is True:
            s += 20
        elif self.blacklist_clean is False:
            s -= 40
        return max(0, min(100, s))

    @property
    def display(self) -> str:
        exit_info = f" -> {self.exit_ip}" if self.exit_ip and self.exit_ip != self.host else ""
        return f"[{self.protocol.upper():6s}]  {self.host}:{self.port}{exit_info}"


_PROXY_RE = re.compile(
    r"^(?:(?P<proto>https?|socks[45])://)?"
    r"(?:(?P<user>[^:@]+):(?P<pwd>[^@]+)@)?"
    r"(?P<host>[^:]+):(?P<port>\d+)"
    r"(?::(?P<user2>[^:]+):(?P<pwd2>.+))?$",
    re.IGNORECASE,
)


def parse_proxy_line(line: str) -> ProxyEntry | None:


    line = line.strip()
    if not line:
        return None

    m = _PROXY_RE.match(line)
    if not m:
        return None

    protocol = (m.group("proto") or "socks5").lower()
    was_http = False
    if protocol not in ("socks4", "socks5"):
        protocol = "socks5"
        if (m.group("proto") or "").lower() in ("http", "https"):
            was_http = True
    host = m.group("host")

    try:
        port = int(m.group("port"))
    except ValueError:
        return None

    username = m.group("user") or m.group("user2") or ""
    password = m.group("pwd") or m.group("pwd2") or ""

    entry = ProxyEntry(
        protocol=protocol,
        host=host,
        port=port,
        username=username,
        password=password,
    )
    if was_http:
        entry._was_http = True
    return entry


_SMTP_CHECK_TARGETS = [
    ("smtp.gmail.com", 587),
    ("smtp-mail.outlook.com", 587),
    ("smtp.mail.yahoo.com", 587),
    ("smtp.gmail.com", 465),
    ("smtp.mail.yahoo.com", 465),
    ("smtp.aol.com", 587),
    ("smtp.mail.me.com", 587),
    ("smtp.zoho.com", 587),
    ("mail.gmx.com", 587),
]
_CHECK_TIMEOUTS = [10, 15]
_CHECK_RETRIES = 1
_RETRY_PAUSE = 2


import socket as _socket


def _check_dnsbl(ip: str, timeout: float = 2.0) -> tuple[bool, list[str]]:
    return _bl_check_ip(ip, timeout)

_USER_SMTP_TARGETS: list[tuple[str, int]] = []


def set_user_smtp_targets(accounts: list) -> None:
    global _USER_SMTP_TARGETS
    seen: set[tuple[str, int]] = set()
    targets: list[tuple[str, int]] = []
    for acc in accounts:
        key = (acc.host, acc.port)
        if key not in seen:
            seen.add(key)
            targets.append(key)
    _USER_SMTP_TARGETS = targets


_PROXY_TYPE_MAP = {
    "socks5": socks.SOCKS5,
    "socks4": socks.SOCKS4,
}


def _check_tls_context() -> ssl.SSLContext:
    # #18: контекст TLS для проверки прокси. По УМОЛЧАНИЮ без проверки
    # сертификата (как было) — у многих SMTP за прокси самоподписанные или
    # несовпадающие серты, и строгая проверка оборвала бы их пачкой. Включается
    # явно переменной окружения PINION_VERIFY_TLS=1 (тогда проверяем цепочку и
    # hostname — включать, когда уверен в своих серверах).
    ctx = ssl.create_default_context()
    if os.environ.get("PINION_VERIFY_TLS", "").strip().lower() not in ("1", "true", "yes", "on"):
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _smtp_tcp_test(proxy: ProxyEntry, to_override: float | None = None) -> bool:

    all_targets = _USER_SMTP_TARGETS + _SMTP_CHECK_TARGETS
    unique_targets = []
    for t in all_targets:
        if t not in unique_targets:
            unique_targets.append(t)
    targets_to_check = unique_targets[:5]

    last_reason = "не удалось пройти SMTP-проверку ни на одном сервере"

    for idx, (host, port) in enumerate(targets_to_check):
        if to_override is not None and float(to_override) > 0:
            timeout = float(to_override)
        else:
            timeout = float(_CHECK_TIMEOUTS[0] if idx == 0 else _CHECK_TIMEOUTS[-1])

        max_burst_retries = 2
        for burst_try in range(max_burst_retries):
            s = socks.socksocket()
            try:
                s.set_proxy(
                    _PROXY_TYPE_MAP.get(proxy.protocol, socks.SOCKS5),
                    proxy.host,
                    proxy.port,
                    username=proxy.username or None,
                    password=proxy.password or None,
                )
                s.settimeout(timeout)
                t0 = time.time()
                s.connect((host, port))
                ping_ms = int((time.time() - t0) * 1000)
                if not getattr(proxy, "ping_ms", 0) or ping_ms < proxy.ping_ms:
                    proxy.ping_ms = ping_ms

                if port == 465:
                    s = _check_tls_context().wrap_socket(s, server_hostname=host)

                banner = s.recv(1024)
                if banner[:3] != b"220":
                    got = banner[:3].decode("latin-1", "replace").strip() if banner else "пусто"
                    last_reason = f"{host}:{port} не прислал '220' (ответ: {got}) — IP прокси, вероятно, в бане у почтовика"
                    break

                s.sendall(b"EHLO localhost\r\n")
                ehlo_resp = s.recv(1024)
                if ehlo_resp[:3] != b"250":
                    got = ehlo_resp[:3].decode("latin-1", "replace").strip() if ehlo_resp else "пусто"
                    last_reason = f"{host}:{port} отклонил EHLO (код: {got})"
                    break

                if port == 587:
                    # #8: на 587 боевая отправка делает STARTTLS — проверяем, что
                    # сервер его ПРИНИМАЕТ (ответ 220). Прокси/сервер, не давший
                    # STARTTLS, числился бы «живым», а в рассылке падал. Полное
                    # TLS-рукопожатие тут не доводим: для SOCKS5-туннеля факт
                    # приёма STARTTLS — достаточный сигнал, а лишний handshake
                    # только замедлял бы проверку. (465 уже обёрнут SSL выше.)
                    s.sendall(b"STARTTLS\r\n")
                    tls_resp = s.recv(1024)
                    if tls_resp[:3] != b"220":
                        got = tls_resp[:3].decode("latin-1", "replace").strip() if tls_resp else "пусто"
                        last_reason = f"{host}:{port} не принял STARTTLS (ответ: {got})"
                        break

                s.sendall(b"QUIT\r\n")

                proxy.passed_server = f"{host}:{port}"
                proxy.last_error = ""
                return True

            except (ConnectionResetError, socks.ProxyConnectionError) as e:
                if burst_try < max_burst_retries - 1:
                    time.sleep(0.25)
                    continue
                last_reason = f"сброс подключения на {host}:{port} ({e})"
                break
            except socks.SOCKS5AuthError:
                last_reason = "прокси требует логин/пароль (или пара неверна)"
                break
            except socks.ProxyError as e:
                last_reason = f"ошибка SOCKS-туннеля: {e} (возможно, это не SOCKS5-прокси)"
                break
            except TimeoutError:
                last_reason = f"таймаут {int(timeout)}s: {host}:{port} не ответил через прокси"
                break
            except ConnectionRefusedError:
                last_reason = f"{host}:{port} отклонил подключение через прокси"
                break
            except OSError as e:
                if getattr(e, "winerror", None) == 10054 or "10054" in str(e):
                    if burst_try < max_burst_retries - 1:
                        time.sleep(0.25)
                        continue
                last_reason = f"сетевая ошибка на {host}:{port}: {e}"
                break
            except Exception as e:
                last_reason = f"сбой проверки на {host}:{port}: {e}"
                break
            finally:
                try:
                    s.close()
                except Exception:
                    pass

    proxy.last_error = last_reason
    return False


def _fetch_geo_and_dnsbl(proxy: ProxyEntry, on_done=None) -> None:
    import requests
    p_url = proxy.url.replace("socks5://", "socks5h://").replace("socks4://", "socks4a://")
    proxies = {"http": p_url, "https": p_url}

    for api_url in [
        "http://ip-api.com/json/?fields=status,country,countryCode,query",
        "https://ipinfo.io/json",
        "https://api.ipify.org?format=json",
    ]:
        try:
            resp = requests.get(api_url, proxies=proxies, timeout=3.5)
            if resp.status_code == 200:
                data = resp.json()
                if not proxy.country:
                    proxy.country = data.get("countryCode", data.get("country", ""))
                exit_ip = data.get("query") or data.get("ip") or ""
                if exit_ip:
                    proxy.exit_ip = exit_ip
                if proxy.country and proxy.exit_ip:
                    break
        except Exception:
            pass

    if not proxy.country:
        for api_url in [f"http://ip-api.com/json/{proxy.host}", f"https://ipinfo.io/{proxy.host}/json"]:
            try:
                resp = requests.get(api_url, timeout=3.0)
                if resp.status_code == 200:
                    data = resp.json()
                    proxy.country = data.get("countryCode", data.get("country", ""))
                    if proxy.country:
                        break
            except Exception:
                pass

    if proxy.exit_ip:
        try:
            is_clean, hits = _check_dnsbl(proxy.exit_ip)
            proxy.blacklist_clean = is_clean
            proxy.blacklist_hits = hits if hits else None
        except Exception:
            proxy.blacklist_clean = None
            proxy.blacklist_hits = None
    else:
        proxy.blacklist_clean = None
        proxy.blacklist_hits = None

    if on_done:
        try:
            on_done()
        except Exception:
            pass


def _check_single(proxy: ProxyEntry, on_geo_done=None, timeout: float | None = None) -> ProxyEntry:

    for attempt in range(_CHECK_RETRIES + 1):
        if _smtp_tcp_test(proxy, timeout):
            proxy.status = ProxyStatus.ALIVE
            _fetch_geo_and_dnsbl(proxy, on_geo_done)
            return proxy
        if attempt < _CHECK_RETRIES:
            time.sleep(1)

    proxy.status = ProxyStatus.DEAD
    return proxy


class ProxyManager:

    def __init__(self) -> None:
        self._proxies: list[ProxyEntry] = []
        self._lock = threading.Lock()
        self._rotation_idx: int = 0

        self._auto_stop = threading.Event()
        self._auto_thread: threading.Thread | None = None

        # Персистентная привязка «аккаунт → адрес прокси» (host:port).
        # Раньше её НЕ было: get_for_account считал crc32 по ТЕКУЩЕМУ списку,
        # и смерть/удаление/сортировка одного прокси меняли индексы — все
        # аккаунты молча переезжали на чужие IP (баг #2). Теперь привязку
        # храним на диске: аккаунт держится за свой прокси (sticky), а новый
        # выбираем и перезаписываем ТОЛЬКО когда старый умер (STICKY_FAILOVER).
        self._pins: dict[str, str] = {}
        self._pins_loaded = False
        self._pins_path = writable_base() / "data" / "proxy-pins.json"


    @property
    def proxies(self) -> list[ProxyEntry]:
        with self._lock:
            return list(self._proxies)

    @property
    def alive(self) -> list[ProxyEntry]:
        with self._lock:
            return [p for p in self._proxies if p.status == ProxyStatus.ALIVE]

    def slice(self, offset: int, limit: int) -> list[ProxyEntry]:
        if offset < 0:
            offset = 0
        with self._lock:
            return self._proxies[offset:offset + limit]

    @property
    def count_total(self) -> int:
        with self._lock:
            return len(self._proxies)

    @property
    def count_alive(self) -> int:
        with self._lock:
            return sum(1 for p in self._proxies if p.status == ProxyStatus.ALIVE)

    @property
    def count_dead(self) -> int:
        with self._lock:
            return sum(1 for p in self._proxies if p.status == ProxyStatus.DEAD)

    def counts(self) -> tuple[int, int, int]:
        with self._lock:
            total = len(self._proxies)
            alive = dead = 0
            for p in self._proxies:
                if p.status == ProxyStatus.ALIVE:
                    alive += 1
                elif p.status == ProxyStatus.DEAD:
                    dead += 1
            return total, alive, dead

    def counts_full(self) -> tuple[int, int, int, int, int]:
        with self._lock:
            total = len(self._proxies)
            alive = dead = clean = dirty = 0
            for p in self._proxies:
                if p.status == ProxyStatus.ALIVE:
                    alive += 1
                    if p.blacklist_clean is False:
                        dirty += 1
                    else:
                        clean += 1
                elif p.status == ProxyStatus.DEAD:
                    dead += 1
            return total, alive, dead, clean, dirty

    @property
    def count_blacklisted(self) -> int:
        with self._lock:
            return sum(1 for p in self._proxies 
                       if p.status == ProxyStatus.ALIVE and p.blacklist_clean is False)


    def clear(self) -> None:
        with self._lock:
            self._proxies.clear()
            self._rotation_idx = 0

    def reset_all(self) -> None:
        with self._lock:
            for p in self._proxies:
                p.status = ProxyStatus.UNTESTED
                p.passed_server = ""
                p.ping_ms = 0
                p.country = ""
                p.exit_ip = ""
                p.blacklist_clean = None
                p.blacklist_hits = None
                p.last_error = ""

    def load_from_lines(self, lines: list[str]) -> int:
        added = 0
        with self._lock:
            for line in lines:
                entry = parse_proxy_line(line)
                if entry:
                    self._proxies.append(entry)
                    added += 1
        return added

    def load_from_file(self, filepath: str) -> int:
        lines = load_lines(filepath)
        return self.load_from_lines(lines)

    def load_from_url(self, url: str) -> int:
        lines = load_lines_from_url(url)
        return self.load_from_lines(lines)


    def remove_dead(self) -> int:
        with self._lock:
            before = len(self._proxies)
            self._proxies = [p for p in self._proxies if p.status != ProxyStatus.DEAD]
            self._rotation_idx = 0
            return before - len(self._proxies)

    def remove_untested(self) -> int:
        with self._lock:
            before = len(self._proxies)
            self._proxies = [p for p in self._proxies if p.status != ProxyStatus.UNTESTED]
            self._rotation_idx = 0
            return before - len(self._proxies)

    def remove_blacklisted(self) -> int:
        with self._lock:
            before = len(self._proxies)
            self._proxies = [p for p in self._proxies
                             if not (p.status == ProxyStatus.ALIVE and p.blacklist_clean is False)]
            self._rotation_idx = 0
            return before - len(self._proxies)


    def check_all(
        self,
        max_workers: int = 30,
        on_progress: Callable[[int, int, ProxyEntry], None] | None = None,
        on_done: Callable[[], None] | None = None,
        timeout: float | None = None,
        only_untested: bool = False,
    ) -> None:


        def _worker() -> None:
            with self._lock:
                targets = [p for p in self._proxies
                           if not only_untested or p.status == ProxyStatus.UNTESTED]
            total = len(targets)
            if total == 0:
                if on_done:
                    on_done()
                return

            import random
            targets_shuffled = list(targets)
            random.shuffle(targets_shuffled)

            checked = 0
            workers = max(1, min(max_workers, total)) if max_workers else total
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {}
                for p in targets_shuffled:
                    def make_cb(pr=p):
                        return lambda: on_progress(checked, total, pr) if on_progress else None
                    fut = pool.submit(_check_single, p, make_cb(), timeout)
                    futures[fut] = p
                    
                for fut in as_completed(futures):
                    proxy = futures[fut]
                    try:
                        fut.result()
                    except Exception:
                        proxy.status = ProxyStatus.DEAD
                    checked += 1
                    if on_progress:
                        on_progress(checked, total, proxy)

            if on_done:
                on_done()

        threading.Thread(target=_worker, daemon=True).start()


    def get_next(self) -> ProxyEntry | None:
        with self._lock:
            total = len(self._proxies)
            if not total:
                return None
            for _ in range(total):
                idx = self._rotation_idx % total
                self._rotation_idx = idx + 1
                p = self._proxies[idx]
                if p.status == ProxyStatus.ALIVE and p.blacklist_clean is not False:
                    return p
            return None

    SEND_FAIL_LIMIT = 3

    def report_result(self, proxy: "ProxyEntry | None", ok: bool) -> None:
        if proxy is None:
            return
        with self._lock:
            if ok:
                proxy.send_fails = 0
                return
            proxy.send_fails += 1
            if proxy.send_fails >= self.SEND_FAIL_LIMIT and proxy.status == ProxyStatus.ALIVE:
                proxy.status = ProxyStatus.DEAD
                if not proxy.last_error:
                    proxy.last_error = f"🔌 {self.SEND_FAIL_LIMIT} неудачи коннекта во время рассылки"

    MAX_REVIVE_ATTEMPTS = 2

    def _load_pins_locked(self) -> None:
        # Ленивая загрузка привязок с диска при первом обращении. Вызывать
        # ТОЛЬКО под self._lock. Ошибка чтения не критична — стартуем с пустой
        # картой, аккаунты заново закрепятся при первом выборе прокси.
        if self._pins_loaded:
            return
        self._pins_loaded = True
        try:
            if self._pins_path.exists():
                data = json.loads(self._pins_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._pins = {str(k): str(v) for k, v in data.items()}
        except Exception:
            self._pins = {}

    def _save_pins_locked(self) -> None:
        # Атомарная запись (temp + os.replace): краш посреди записи не оставит
        # битый файл привязок. Вызывать ТОЛЬКО под self._lock.
        try:
            self._pins_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._pins_path.with_name(self._pins_path.name + ".tmp")
            tmp.write_text(json.dumps(self._pins, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self._pins_path)
        except Exception:
            pass

    def get_for_account(self, account_key: str) -> "ProxyEntry | None":
        with self._lock:
            self._load_pins_locked()
            total = len(self._proxies)
            if not total:
                return None

            def _usable(p: "ProxyEntry") -> bool:
                return p.status == ProxyStatus.ALIVE and p.blacklist_clean is not False

            # 1) Закреплённый прокси ещё жив → держимся за него. Это главное
            #    отличие от старого crc32: привязка НЕ уезжает при сортировке/
            #    удалении других прокси (лечит дрейф, баг #2).
            pinned_addr = self._pins.get(account_key)
            if pinned_addr:
                for p in self._proxies:
                    if p.address == pinned_addr and _usable(p):
                        return p

            # 2) Привязки нет или прокси умер/исчез → выбираем новый (crc32 даёт
            #    стабильный стартовый разброс) и ЗАПОМИНАЕМ на диск (failover).
            start = zlib.crc32(account_key.encode("utf-8", "ignore")) % total
            for i in range(total):
                p = self._proxies[(start + i) % total]
                if _usable(p):
                    if self._pins.get(account_key) != p.address:
                        self._pins[account_key] = p.address
                        self._save_pins_locked()
                    return p
            return None

    def revive_candidates(self) -> list["ProxyEntry"]:
        with self._lock:
            return [p for p in self._proxies
                    if p.status == ProxyStatus.DEAD and not p.gave_up]

    def liveness(self, proxy: "ProxyEntry") -> bool:
        try:
            return _smtp_tcp_test(proxy)
        except Exception:
            return False

    def apply_revive(self, proxy: "ProxyEntry", ok: bool) -> None:
        with self._lock:
            if ok:
                proxy.status = ProxyStatus.ALIVE
                proxy.send_fails = 0
                proxy.revive_attempts = 0
                proxy.last_error = ""
            else:
                proxy.revive_attempts += 1
                if proxy.revive_attempts >= self.MAX_REVIVE_ATTEMPTS:
                    proxy.gave_up = True

    def rearm_given_up(self) -> int:
        # Снять «похоронен навсегда» (gave_up) со всех сдавшихся прокси, чтобы
        # дать им ещё круг оживления (бэкофф). Без этого после 2 неудачных
        # оживлений revive_candidates() навсегда возвращает [], и если легли ВСЕ
        # прокси — рассылка висит вечно (баг N2). Возвращаем число «разбуженных».
        with self._lock:
            n = 0
            for p in self._proxies:
                if p.gave_up:
                    p.gave_up = False
                    p.revive_attempts = 0
                    n += 1
            return n

    def recheck_exit_and_dnsbl(self, proxy: "ProxyEntry") -> None:
        # После оживления заново мерить exit-IP и чёрные списки: прокси мог
        # попасть в бан, пока лежал (баг #13). Сеть — ВНЕ общего лока (медленно),
        # поэтому отдельный метод, который зовём из цикла оживления.
        try:
            _fetch_geo_and_dnsbl(proxy)
        except Exception:
            pass

    def sort_by_score(self) -> None:
        with self._lock:
            self._proxies.sort(key=lambda p: p.score, reverse=True)
            self._rotation_idx = 0


    def start_auto_refresh(
        self,
        url: str,
        interval_min: int,
        on_refresh: Callable[[int], None] | None = None,
    ) -> None:
        self.stop_auto_refresh()
        self._auto_stop.clear()

        def _loop() -> None:
            while not self._auto_stop.wait(interval_min * 60):
                try:
                    self.clear()
                    count = self.load_from_url(url)
                    if on_refresh:
                        on_refresh(count)
                except Exception:
                    pass

        self._auto_thread = threading.Thread(target=_loop, daemon=True)
        self._auto_thread.start()

    def stop_auto_refresh(self) -> None:
        self._auto_stop.set()
        if self._auto_thread and self._auto_thread.is_alive():
            self._auto_thread.join(timeout=2)
        self._auto_thread = None


def needs_check_before_send(mgr: "ProxyManager") -> bool:
    total = mgr.count_total
    if total == 0:
        return False
    untested = total - mgr.count_alive - mgr.count_dead
    return untested > 0
