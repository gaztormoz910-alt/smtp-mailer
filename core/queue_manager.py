from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from core.recipient_parse import parse_records


@dataclass
class Recipient:
    email: str
    name: str = ""
    # Страна получателя из базы (строки вида email,Имя,Страна). Держим ОТДЕЛЬНО от
    # имени: раньше всё после первой запятой валилось в name, и в письме выходило
    # «James,USA» вместо «James». Теперь страна доступна отдельной переменной {{country}}.
    country: str = ""
    # Пол получателя из базы. Нужен ОТДЕЛЬНОЙ переменной {{gender}} по той же
    # причине, что и страна: парсер умеет его распознавать в любой колонке,
    # и рассыльщик теперь тоже, чтобы базы с полом не ломали разбор имени.
    gender: str = ""
    is_control: bool = False

    def to_dict(self) -> dict:
        d: dict = {"email": self.email}
        if self.name:
            d["name"] = self.name
        if self.country:
            d["country"] = self.country
        if self.gender:
            d["gender"] = self.gender
        if self.is_control:
            d["is_control"] = True
        return d

    @classmethod
    def from_dict(cls, d: dict) -> Recipient:
        return cls(
            email=d.get("email", ""),
            name=d.get("name", ""),
            country=d.get("country", ""),
            gender=d.get("gender", ""),
            is_control=d.get("is_control", False),
        )


def _records_to_recipients(records: list[dict]) -> list[Recipient]:
    # Единый путь: универсальный парсер (core/recipient_parse) возвращает
    # dict с email/name/gender/country независимо от порядка полей и разделителя,
    # а мы лишь оборачиваем их в Recipient — вся логика распознавания в парсере.
    out: list[Recipient] = []
    for rec in records:
        email = (rec.get("email") or "").strip()
        if not email or "@" not in email:
            continue
        out.append(Recipient(
            email=email,
            name=(rec.get("name") or "").strip(),
            country=(rec.get("country") or "").strip(),
            gender=(rec.get("gender") or "").strip(),
        ))
    return out


def load_recipients_txt(filepath: str) -> list[Recipient]:
    path = Path(filepath)
    if not path.exists():
        raise FileNotFoundError(f"Файл не найден: {path}")

    with path.open("r", encoding="utf-8", errors="replace") as fh:
        # Комментарии (#...) отсеиваем здесь, остальное — задача парсера: он сам
        # определит разделитель, карту колонок и распознает поля в любом порядке.
        lines = [ln for ln in fh if not ln.lstrip().startswith("#")]
    return _records_to_recipients(parse_records(lines))


def load_recipients_csv(filepath: str) -> list[Recipient]:
    path = Path(filepath)
    if not path.exists():
        raise FileNotFoundError(f"Файл не найден: {path}")

    with path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
        lines = fh.read().splitlines()
    # CSV тоже прогоняем через универсальный парсер: он распознаёт заголовок
    # (email/name/gender/country на RU и EN), а при его отсутствии голосует по
    # содержимому — так .csv без заголовка больше не падает с ошибкой.
    # Пустой результат НЕ бросаем исключением (как делал старый код): в webui
    # загрузка идёт без try/except и падала бы на всей пачке из-за одного файла;
    # вместо этого вернём [], и пользователь увидит «0 получателей» — это и есть
    # сигнал, что в файле нет адресов, без страшного трейсбэка.
    return _records_to_recipients(parse_records(lines))


def load_recipients(filepath: str) -> list[Recipient]:
    ext = Path(filepath).suffix.lower()
    if ext == ".csv":
        return load_recipients_csv(filepath)
    return load_recipients_txt(filepath)


def preview_recipients(recipients: list[Recipient], limit: int = 5) -> tuple[list[Recipient], int]:
    shown = list(recipients[:limit])
    extra = max(0, len(recipients) - len(shown))
    return shown, extra


def build_queue(
    recipients: list[Recipient],
    control_emails: list[str] | None = None,
    control_every_n: int = 0,
) -> list[Recipient]:


    if not control_emails or control_every_n <= 0:
        return list(recipients)

    queue: list[Recipient] = []
    ctrl_idx = 0
    regular_count = 0

    for r in recipients:
        queue.append(r)
        regular_count += 1

        if regular_count >= control_every_n:
            ctrl_email = control_emails[ctrl_idx % len(control_emails)]
            queue.append(Recipient(
                email=ctrl_email,
                name="[CONTROL]",
                is_control=True,
            ))
            ctrl_idx += 1
            regular_count = 0

    return queue
