# -*- coding: utf-8 -*-
"""
Универсальный разбор строки базы получателей: email, имя, пол, страна — в
ЛЮБОМ порядке, с любым одиночным разделителем (запятая, ;, :, | или табуляция)
и при любой комбинации полей (обязателен только адрес).

Адрес ищется по «@»/синтаксису где угодно в строке (в т.ч. «Имя <email>»), пол и
страна — по словарям (RU+EN), имя — это всё, что осталось. Разбор независим от
порядка колонок, так как входные базы загружаются в разном виде
(email,Имя,Страна; Страна,Имя,email; email:пароль и т.п.), а прежний парсер
(split по первой запятой) склеивал страну с именем.

Особенности нормализации (под рассыльщик английской ниши):
- пол приводим к "male"/"female" (а не «Мужской»/«Женский») — письма английские;
- страну: семейство США (usa/us/united states/america/сша) → "USA", остальное
  оставляем как в файле (русский канон «США» в английском письме был бы не к месту);
- is_known_name — компактный список частых имён без тяжелой внешней БД
  (на порядок/комбинацию полей это не влияет, только помогает в редких спорах
  «имя==страна» и в отсечении колонки паролей).
"""
from __future__ import annotations

import re

__all__ = ["parse_records", "canonical_gender", "canonical_country",
           "titlecase_name", "detect_delimiter", "parse_line"]

# --- адрес -------------------------------------------------------------------
# Символы адреса: всё, кроме пробелов и типичных разделителей/обёрток. Так ловим
# и международные адреса (иван@почта.рф, müller@bücher.de), а не только ASCII.
_EMAIL_CH = r"[^\s,;:<>()\[\]{}\"'|]"
_EMAIL_RE = re.compile(_EMAIL_CH + r"+@" + _EMAIL_CH + r"+\." + _EMAIL_CH + r"{2,}")
_EMAIL_FULL = re.compile(r"\A" + _EMAIL_CH + r"+@" + _EMAIL_CH + r"+\." + _EMAIL_CH + r"{2,}\Z")


def _looks_like_email(value: str) -> bool:
    v = value.strip()
    # ровно одна «собака» и структура local@domain.tld — этого достаточно, чтобы
    # отличить адрес от пароля вида «p@ssw0rd» (у того нет домена с точкой-TLD).
    return v.count("@") == 1 and bool(_EMAIL_FULL.match(v))


# --- словари распознавания --------------------------------------------------
_GENDER_VALUES = {
    "male", "female", "m", "f",
    "мужской", "женский", "мужчина", "женщина", "муж", "жен",
    "мужик", "man", "woman", "boy", "girl",
    "mostly_male", "mostly_female", "andy", "unknown",
}

_COUNTRY_VALUES = {
    "afghanistan", "albania", "algeria", "andorra", "angola", "argentina", "armenia",
    "australia", "austria", "azerbaijan", "bahamas", "bahrain", "bangladesh", "barbados",
    "belarus", "belgium", "belize", "benin", "bhutan", "bolivia", "bosnia", "botswana",
    "brazil", "brunei", "bulgaria", "burkina faso", "burundi", "cambodia", "cameroon",
    "canada", "chad", "chile", "china", "colombia", "comoros", "congo", "costa rica",
    "croatia", "cuba", "cyprus", "czech republic", "czechia", "denmark", "djibouti",
    "dominica", "dominican republic", "ecuador", "egypt", "el salvador", "eritrea",
    "estonia", "ethiopia", "fiji", "finland", "france", "gabon", "gambia", "georgia",
    "germany", "ghana", "greece", "grenada", "guatemala", "guinea", "guyana", "haiti",
    "honduras", "hungary", "iceland", "india", "indonesia", "iran", "iraq", "ireland",
    "israel", "italy", "jamaica", "japan", "jordan", "kazakhstan", "kenya", "kiribati",
    "korea", "south korea", "north korea", "kuwait", "kyrgyzstan", "laos", "latvia",
    "lebanon", "lesotho", "liberia", "libya", "liechtenstein", "lithuania", "luxembourg",
    "madagascar", "malawi", "malaysia", "maldives", "mali", "malta", "mauritania",
    "mauritius", "mexico", "moldova", "monaco", "mongolia", "montenegro", "morocco",
    "mozambique", "myanmar", "namibia", "nauru", "nepal", "netherlands", "new zealand",
    "nicaragua", "niger", "nigeria", "norway", "oman", "pakistan", "palau", "panama",
    "papua new guinea", "paraguay", "peru", "philippines", "poland", "portugal", "qatar",
    "romania", "russia", "russian federation", "rwanda", "samoa", "saudi arabia",
    "senegal", "serbia", "seychelles", "sierra leone", "singapore", "slovakia", "slovenia",
    "somalia", "south africa", "spain", "sri lanka", "sudan", "suriname", "sweden",
    "switzerland", "syria", "taiwan", "tajikistan", "tanzania", "thailand", "togo",
    "tonga", "trinidad", "trinidad and tobago", "tunisia", "turkey", "turkmenistan",
    "tuvalu", "uganda", "ukraine", "united arab emirates", "uae", "united kingdom", "uk",
    "united states", "united states of america", "usa", "us", "great britain",
    "uruguay", "uzbekistan", "vanuatu", "venezuela",
    "vietnam", "viet nam", "yemen", "zambia", "zimbabwe", "hong kong", "macao", "macau",
    "puerto rico", "turkiye", "türkiye", "america",
    "россия", "украина", "беларусь", "казахстан", "узбекистан", "таджикистан",
    "кыргызстан", "туркменистан", "азербайджан", "армения", "грузия", "молдова",
    "латвия", "литва", "эстония", "германия", "франция", "италия", "испания",
    "великобритания", "польша", "нидерланды", "бельгия", "швеция", "норвегия",
    "дания", "финляндия", "швейцария", "австрия", "португалия", "греция", "турция",
    "египет", "израиль", "иран", "ирак", "саудовская аравия", "оаэ", "индия",
    "китай", "япония", "южная корея", "таиланд", "вьетнам", "индонезия",
    "малайзия", "филиппины", "австралия", "канада", "мексика", "бразилия",
    "аргентина", "чили", "колумбия", "перу", "венесуэла", "куба", "сша", "юар",
    "нигерия", "кения", "марокко", "алжир", "тунис", "ливия", "румыния",
    "болгария", "хорватия", "сербия", "чехия", "словакия", "словения", "венгрия",
    "ирландия", "исландия", "кипр", "мальта", "люксембург", "монако", "сингапур",
    "пакистан", "бангладеш", "непал",
    "af", "al", "dz", "ad", "ao", "ar", "am", "au", "at", "az", "bs", "bh", "bd",
    "bb", "by", "be", "bz", "bj", "bt", "bo", "ba", "bw", "br", "bn", "bg", "bf",
    "bi", "kh", "cm", "ca", "td", "cl", "cn", "co", "km", "cg", "cr", "hr", "cu",
    "cy", "cz", "dk", "dj", "dm", "do", "ec", "eg", "sv", "er", "ee", "et", "fj",
    "fi", "fr", "ga", "gm", "ge", "de", "gh", "gr", "gd", "gt", "gn", "gy", "ht",
    "hn", "hu", "is", "in", "id", "ir", "iq", "ie", "il", "it", "jm", "jp", "jo",
    "kz", "ke", "ki", "kr", "kw", "kg", "la", "lv", "lb", "ls", "lr", "ly", "li",
    "lt", "lu", "mg", "mw", "my", "mv", "ml", "mt", "mr", "mu", "mx", "md", "mc",
    "mn", "me", "ma", "mz", "mm", "na", "nr", "np", "nl", "nz", "ni", "ne", "ng",
    "no", "om", "pk", "pw", "pa", "pg", "py", "pe", "ph", "pl", "pt", "qa", "ro",
    "ru", "rw", "ws", "sa", "sn", "rs", "sc", "sl", "sg", "sk", "si", "so", "za",
    "es", "lk", "sd", "sr", "se", "ch", "sy", "tw", "tj", "tz", "th", "tg", "to",
    "tt", "tn", "tr", "tm", "tv", "ug", "ua", "ae", "gb", "uy", "uz", "vu",
    "ve", "vn", "ye", "zm", "zw",
}

# Заголовки CSV (первая строка файла) — распознаём и RU, и EN.
_HEADER_EMAIL = {"email", "e-mail", "mail", "email_address", "emailaddress",
                 "email address", "почта", "емейл", "емайл", "адрес", "e_mail"}
_HEADER_NAME = {"name", "first_name", "firstname", "last_name", "lastname",
                "full_name", "fullname", "first name", "last name", "full name",
                "имя", "фамилия", "фио", "username", "user_name", "имя фамилия"}
_HEADER_GENDER = {"gender", "sex", "пол", "гендер"}
_HEADER_COUNTRY = {"country", "location", "region", "страна", "город",
                   "город/страна", "geo", "loc", "country_code", "country code",
                   "nationality", "гео", "регион"}


# --- канонизация значений (под рассыльщик английской ниши) --------------------
_MALE = {"male", "m", "man", "boy", "мужской", "муж", "мужчина", "мужик",
         "мужч", "mostly_male", "мужской пол", "мужск"}
_FEMALE = {"female", "f", "woman", "girl", "женский", "жен", "женщина",
           "женск", "mostly_female", "женский пол"}
_GENDER_UNKNOWN = {"unknown", "andy", "n/a", "na", "none", "null", "-", "?",
                   "unisex", "other", "неизвестно", "не указан"}


def canonical_gender(value: str) -> str:
    """male/female/'' — пустая строка для «unknown/andy» и мусора."""
    if not isinstance(value, str):
        return ""
    low = value.strip().lower()
    if not low:
        return ""
    if low in _MALE:
        return "male"
    if low in _FEMALE:
        return "female"
    if low in _GENDER_UNKNOWN:
        return ""
    return value.strip()


# Семейства, которые стоит привести к одному виду для стабильного {{country}}.
_COUNTRY_CANON = {
    "usa": "USA", "us": "USA", "u.s.": "USA", "u.s.a.": "USA",
    "united states": "USA", "united states of america": "USA",
    "america": "USA", "сша": "USA",
    "uk": "UK", "u.k.": "UK", "united kingdom": "UK", "great britain": "UK",
    "britain": "UK", "великобритания": "UK", "gb": "UK",
    "uae": "UAE", "оаэ": "UAE", "united arab emirates": "UAE",
    "russia": "Russia", "russian federation": "Russia", "россия": "Russia",
    "canada": "Canada", "канада": "Canada",
}


def canonical_country(value: str) -> str:
    """Семейство US/UK/UAE/RU → единый вид; остальное — как в файле (англ. ниша)."""
    if not isinstance(value, str):
        return ""
    v = value.strip()
    if not v:
        return ""
    return _COUNTRY_CANON.get(v.lower(), v)


# Каждое слово имени: первая буква заглавная, остальные строчные. Приводим регистр
# к единому виду при загрузке, потому что база приходит вперемешку (MAURICIO, dixie,
# mARY). Границы слов — любой не-буквенный символ (пробел, дефис, апостроф, запятая),
# чтобы «mary ann»→«Mary Ann», «jean-luc»→«Jean-Luc», «o'brien»→«O'Brien», а кириллица
# («иван»→«Иван») и цифры в прозвищах не ломались. \d и _ исключены, чтобы «_» и числа
# не считались началом слова.
_WORD_RE = re.compile(r"[^\W\d_]+", re.UNICODE)


def _cap_word(m):
    w = m.group(0)
    return w[:1].upper() + w[1:].lower()


def titlecase_name(name: str) -> str:
    if not isinstance(name, str) or not name:
        return name if isinstance(name, str) else ""
    return _WORD_RE.sub(_cap_word, name)


# --- компактный словарь частых имён -----------------------------------------
# Нужен только в редких спорах «имя совпало со страной» (Georgia, Chad, Jordan…)
# и чтобы колонка паролей не ушла в «Имя». На независимость от порядка не влияет.
_KNOWN_NAMES = {
    # частые англ. мужские
    "james", "john", "robert", "michael", "william", "david", "richard", "joseph",
    "thomas", "charles", "christopher", "daniel", "matthew", "anthony", "mark",
    "donald", "steven", "paul", "andrew", "joshua", "kenneth", "kevin", "brian",
    "george", "timothy", "ronald", "edward", "jason", "jeffrey", "ryan", "jacob",
    "gary", "nicholas", "eric", "jonathan", "stephen", "larry", "justin", "scott",
    "brandon", "benjamin", "samuel", "gregory", "frank", "alexander", "raymond",
    "patrick", "jack", "dennis", "jerry", "tyler", "aaron", "jose", "henry", "adam",
    "douglas", "nathan", "peter", "zachary", "kyle", "walter", "harold", "jeremy",
    "ethan", "carl", "keith", "roger", "gerald", "christian", "terry", "sean",
    "arthur", "austin", "noah", "lawrence", "jesse", "joe", "bryan", "billy",
    "jordan", "albert", "dylan", "bruce", "willie", "gabriel", "alan", "juan",
    "logan", "wayne", "roy", "ralph", "randy", "eugene", "vincent", "russell",
    "elijah", "louis", "bobby", "philip", "johnny", "marc", "eric", "stephen",
    # частые англ. женские
    "mary", "patricia", "jennifer", "linda", "elizabeth", "barbara", "susan",
    "jessica", "sarah", "karen", "nancy", "lisa", "margaret", "betty", "sandra",
    "ashley", "dorothy", "kimberly", "emily", "donna", "michelle", "carol",
    "amanda", "melissa", "deborah", "stephanie", "rebecca", "sharon", "laura",
    "cynthia", "kathleen", "amy", "angela", "shirley", "anna", "brenda", "pamela",
    "emma", "nicole", "helen", "samantha", "katherine", "christine", "debra",
    "rachel", "carolyn", "janet", "catherine", "maria", "heather", "diane", "ruth",
    "julie", "olivia", "joyce", "virginia", "victoria", "kelly", "lauren",
    "christina", "joan", "evelyn", "judith", "megan", "cheryl", "andrea", "hannah",
    "martha", "jacqueline", "frances", "gloria", "ann", "teresa", "kathryn", "sara",
    "janice", "jean", "alice", "madison", "doris", "abigail", "julia", "judy",
    "grace", "denise", "amber", "marilyn", "danielle", "beverly", "isabella",
    "theresa", "diana", "natalie", "brittany", "charlotte", "marie", "kayla",
    "alexis", "lori", "crystal", "deisy", "chasity", "kimberlee", "cory", "may",
    "eva", "leslie", "marsha", "jennifer", "betty", "bethany", "idiot",
    # имена, совпадающие с названиями стран (чтобы остались именем)
    "chad", "georgia", "jamaica", "jordan", "india", "kenya", "chelsea",
    "paris", "savannah", "dakota", "sydney", "jersey",
    # частые русские
    "иван", "пётр", "петр", "ольга", "анна", "мария", "сергей", "андрей",
    "алексей", "дмитрий", "николай", "владимир", "михаил", "александр", "елена",
    "наталья", "татьяна", "ирина", "светлана", "екатерина", "юлия", "анастасия",
    "дарья", "олег", "игорь", "роман", "павел", "денис", "максим", "артём",
    "артем", "евгений", "виктор", "юрий", "василий", "борис", "нина", "вера",
    "надежда", "галина", "валентина", "людмила", "оксана", "марина", "анатоль",
    "анатолий", "пётр", "смирнов", "петров", "орлова", "светлана",
}


def is_known_name(word: str) -> bool:
    if not isinstance(word, str):
        return False
    return word.strip().strip(".'-").lower() in _KNOWN_NAMES


# --- определение разделителя --------------------------------------------------
def detect_delimiter(sample_lines) -> str:
    """Один разделитель на весь список: берём тот, что даёт ОДИНАКОВОЕ число
    колонок во всех строках (это сильный признак таблицы). Иначе — по стабильности.
    По умолчанию ':' (частый формат email:пароль)."""
    candidates = [",", ";", ":", "|", "\t"]
    best_delim, best_score = ":", 0.0
    if not sample_lines or isinstance(sample_lines, (str, bytes)):
        return best_delim
    lines = [ln for ln in sample_lines if isinstance(ln, str) and ln.strip()]
    for delim in candidates:
        counts = [ln.count(delim) for ln in lines]
        if not counts:
            continue
        parts_counts = [c + 1 for c in counts]
        if len(set(parts_counts)) == 1 and parts_counts[0] > 1:
            score = parts_counts[0] * 100.0
        else:
            avg = sum(counts) / len(counts)
            stability = 1 - (max(counts) - min(counts)) / (max(counts) + 1)
            score = avg * stability
        if score > best_score:
            best_score, best_delim = score, delim
    return best_delim


# --- классификация одного поля ------------------------------------------------
def _classify_field(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        return "empty"
    v = value.strip()
    low = v.lower()

    if _looks_like_email(v):
        return "email"
    if low in _GENDER_VALUES:
        return "gender"
    if low in _COUNTRY_VALUES:
        return "country"

    has_special = bool(re.search(r"[!@#$%^&*()_+=\[\]{}<>?/\\|~`]", v))
    has_digit = bool(re.search(r"\d", v))
    has_alpha = bool(re.search(r"[a-zA-Zа-яА-ЯёЁ]", v))
    has_space = " " in v

    if has_special and has_digit:
        return "junk"
    if has_alpha and has_digit and not has_space and len(v) >= 4:
        stem = v.rstrip("0123456789")
        if len(stem) >= 3 and len(v) - len(stem) <= 4 and is_known_name(stem):
            return "name"
        return "junk"
    if v.isdigit():
        return "junk"
    # «слово: значение» — это служебная строка/подпись, не имя.
    if re.match(r'^"?[^\W\d_][\w .-]{0,30}:\s*\S', v):
        return "junk"
    if has_alpha and 1 < len(v) <= 60 and not has_special:
        return "name"
    return "junk"


# --- карта колонок ------------------------------------------------------------
def detect_column_map(sample_lines, delimiter):
    if not sample_lines or isinstance(sample_lines, (str, bytes)):
        return {0: "email"}, False
    lines = [ln for ln in sample_lines if isinstance(ln, str)]
    if not lines:
        return {0: "email"}, False
    if not isinstance(delimiter, str) or not delimiter:
        delimiter = ":"

    first_parts = [p.strip().lower() for p in lines[0].strip().split(delimiter)]
    header_map, is_header = {}, False
    for i, part in enumerate(first_parts):
        if part in _HEADER_EMAIL:
            header_map[i] = "email"; is_header = True
        elif part in _HEADER_NAME:
            header_map[i] = "name"; is_header = True
        elif part in _HEADER_GENDER:
            header_map[i] = "gender"; is_header = True
        elif part in _HEADER_COUNTRY:
            header_map[i] = "country"; is_header = True
    if is_header and "email" in header_map.values():
        return header_map, True

    analysis = [ln for ln in lines[:10] if ln.strip()]
    if not analysis:
        return {0: "email"}, False

    votes = {}
    for ln in analysis:
        for i, part in enumerate(ln.split(delimiter)):
            votes.setdefault(i, {})
            t = _classify_field(part.strip())
            votes[i][t] = votes[i].get(t, 0) + 1

    col_map, assigned = {}, set()
    # колонка адреса: сначала та, где адрес в большинстве; иначе первая с адресом.
    for i in sorted(votes):
        if votes[i].get("email", 0) > sum(votes[i].values()) * 0.5:
            col_map[i] = "email"; assigned.add("email"); break
    if "email" not in assigned:
        for i in sorted(votes):
            if votes[i].get("email", 0) > 0:
                col_map[i] = "email"; assigned.add("email"); break
    if "email" not in assigned:
        col_map[0] = "email"; assigned.add("email")

    for i in sorted(votes):
        if i in col_map:
            continue
        best = max(votes[i], key=votes[i].get) if votes[i] else "junk"
        if best == "email":
            best = "junk"
        if best in assigned and best in ("gender", "country"):
            best = "junk"
        if best not in ("empty", "junk"):
            assigned.add(best)
        col_map[i] = best
    return col_map, False


# --- извлечение адреса из части («Имя <email>», обёртки, пробел в домене) ------
_WRAP = set(" \t\r\n\"'<>[](){},;:|*!?«»“”‘’`")


def _take_full_address(part: str, match) -> str:
    try:
        start, end = match.start(), match.end()
    except Exception:
        return part
    if start and part[start - 1] == "<" and part.find(">", end) != -1:
        return match.group(0)
    if start and any(ch not in _WRAP for ch in part[:start]):
        return part
    if part[end:end + 1] == "@":
        return part
    return match.group(0)


def _fix_space_in_domain(part: str) -> str:
    if not isinstance(part, str) or part.count("@") != 1:
        return ""
    local, _, domain = part.partition("@")
    if " " not in domain:
        return ""
    glued = local + "@" + domain.replace(" ", "")
    return glued if _looks_like_email(glued) else ""


def _email_from_part(part: str) -> str:
    if not isinstance(part, str) or not part:
        return ""
    m = _EMAIL_RE.search(part)
    if m:
        return _take_full_address(part, m)
    if "@" in part and _looks_like_email(part):
        return part
    return _fix_space_in_domain(part)


_WRAP_RE = re.compile(r'^\s*"?(?P<name>[^<>@"]{1,80}?)"?\s*<[^<>]+>\s*$')


def _name_from_wrapper(part: str) -> str:
    if not isinstance(part, str) or "<" not in part:
        return ""
    m = _WRAP_RE.match(part)
    if not m:
        return ""
    name = m.group("name").strip().strip(",").strip()
    if not name or "@" in name or _classify_field(name) != "name":
        return ""
    return name


_NAME_SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "phd", "md", "esq", "dds",
                  "dvm", "ret", "мл", "ст"}

_WRAP_FULL_RE = re.compile(
    r'^\s*(?P<q>"?)(?P<name>[^<>@"]{1,80}?)(?P=q)\s*<(?P<addr>[^<>\s]+)>\s*$')


def _signature_with_comma(line: str):
    """«Имя, Jr <email>» → (email, «Имя, Jr»). Нужно, чтобы запятая в подписи не
    принималась за разделитель колонок."""
    if not isinstance(line, str) or "," not in line or "<" not in line:
        return None
    m = _WRAP_FULL_RE.match(line)
    if not m:
        return None
    addr = m.group("addr")
    if not _looks_like_email(addr):
        return None
    sign = m.group("name").strip()
    if sign.count(",") != 1:
        return None
    before, _, after = (s.strip() for s in sign.partition(","))
    if not before or not after:
        return None
    if after.lower().rstrip(".") in _NAME_SUFFIXES:
        return (addr, before + ", " + after) if _classify_field(before) == "name" else None
    if _classify_field(before) != "name" or _classify_field(after) != "name":
        return None
    if m.group("q") or (is_known_name(after.split()[0]) and not is_known_name(before.split()[0])):
        return addr, after + " " + before
    return addr, before + " " + after


def _join_name(parts) -> str:
    name = ""
    for chunk in parts:
        if not isinstance(chunk, str):
            continue
        chunk = chunk.strip().strip(",").strip()
        if chunk.count('"') % 2:
            chunk = chunk.strip('"').strip()
        elif len(chunk) >= 2 and chunk[0] == '"' == chunk[-1] and '"' not in chunk[1:-1]:
            chunk = chunk[1:-1].strip()
        if not chunk:
            continue
        if not name:
            name = chunk
        elif chunk.lower().rstrip(".") in _NAME_SUFFIXES:
            name += ", " + chunk       # «Robert John Miller, Sr» — хвост через запятую
        else:
            name += " " + chunk
    return name


def _sep_outside(line: str, delim: str) -> bool:
    """Есть ли разделитель ВНЕ кавычек и [скобок] (чтобы ':' внутри [IPv6:...] и
    запятая в "a,b"@x.com не считались разделителем колонок)."""
    if not isinstance(line, str) or not isinstance(delim, str) or not delim:
        return False
    if len(delim) != 1:
        return delim in line
    in_quotes = in_brackets = esc = False
    for ch in line:
        if esc:
            esc = False
            continue
        if ch == "\\":
            esc = True
            continue
        if ch == '"' and not in_brackets:
            in_quotes = not in_quotes
            continue
        if not in_quotes:
            if ch == "[":
                in_brackets = True
                continue
            if ch == "]":
                in_brackets = False
                continue
        if ch == delim and not in_quotes and not in_brackets:
            return True
    return False


def _resolve_dispute(parts, types, mine):
    """Споры «это страна/пол или имя?». Токен, совпавший со страной, но на деле
    являющийся именем (Georgia, Chad, Jamaica), возвращаем в имя по признакам:
    он входит в локалпарт адреса, либо в строке есть ДРУГАЯ бесспорная страна."""
    if not isinstance(parts, list) or not isinstance(types, list) or not isinstance(mine, list):
        return
    limit = min(len(parts), len(types))
    mine = [i for i in mine if isinstance(i, int) and not isinstance(i, bool)
            and 0 <= i < limit and isinstance(parts[i], str)]
    # Быстрый выход — главный выигрыш по скорости на большой базе. Спор трогает
    # только поля-страны/пол. Если их нет — выходим. Если есть, но каждое это
    # одиночная бесспорная страна/пол (длиннее 2 символов, не суффикс, не известное
    # имя) И в строке есть имя — полный разбор ниже всё равно ничего не изменит,
    # поэтому не гоняем его на каждой строке. Условия зеркалят ветки «без изменений».
    disputed_idx = [i for i in mine if types[i] in ("country", "gender")]
    if not disputed_idx:
        return
    has_name = "name" in types
    seen: dict = {}
    ambiguous = False
    for i in disputed_idx:
        t = types[i]
        seen[t] = seen.get(t, 0) + 1
        if (seen[t] > 1 or not has_name or len(parts[i]) <= 2
                or parts[i].lower().rstrip(".") in _NAME_SUFFIXES
                or is_known_name(parts[i])):
            ambiguous = True
            break
    if not ambiguous:
        return
    for disputed in ("country", "gender"):
        idxs = [i for i in mine if types[i] == disputed]
        if not idxs:
            continue
        for i in list(idxs):
            if parts[i].lower().rstrip(".") in _NAME_SUFFIXES:
                types[i] = "name"; idxs.remove(i)
        if any(len(parts[i]) > 2 for i in idxs):
            for i in list(idxs):
                if len(parts[i]) <= 2:
                    types[i] = "name" if is_known_name(parts[i]) else "junk"
                    idxs.remove(i)
        if len(idxs) > 1 or "name" not in types:
            local_chunks = set()
            for j, t in enumerate(types):
                if t == "email" and j < len(parts):
                    local = parts[j].rsplit("@", 1)[0].lower()
                    local_chunks = {c for c in re.split(r"[^a-zа-яё]+", local) if len(c) >= 3}
                    break
            if local_chunks:
                for i in list(idxs):
                    if parts[i].lower() in local_chunks:
                        types[i] = "name"; idxs.remove(i)
        undisputed = {i for i in idxs if not is_known_name(parts[i])}
        for i in list(idxs):
            if i in undisputed:
                continue
            if undisputed or "name" not in types:
                types[i] = "name"; idxs.remove(i)
        for i in idxs[:-1]:
            types[i] = "name"


def _field_types(parts, col_map, map_fits):
    if not isinstance(parts, list):
        return []
    if not isinstance(col_map, dict):
        col_map = {}
    types, mine = [], []
    for i, part in enumerate(parts):
        if not isinstance(part, str) or not part:
            types.append("empty")
            continue
        assigned = col_map.get(i) if map_fits else None
        # Навязываем карту ТОЛЬКО для email и name — это те типы, которые по одному
        # полю не распознать надёжно (email по месту в карте; имя — любой алфавит).
        # Пол/страну же карта лишь подсказывает: они самоопознаются по словарю, и
        # если содержимое ячейки явно другое (в «gender»-колонке лежит «USA»),
        # верить надо содержимому, иначе «USA» уедет в пол. Поэтому gender/country/
        # junk-колонки классифицируем по содержимому и пускаем в разрешение споров.
        if assigned in ("email", "name"):
            types.append(assigned)
            continue
        by_content = _classify_field(part)
        if assigned == "password":
            # Колонку заклеймил ДЕТЕКТОР паролей (>100 строк, см. parse_records):
            # из неё берём только пол/страну, имя — никогда (пароль-слово типа
            # «sunshine» иначе притворится именем).
            types.append(by_content if by_content in ("gender", "country") else "junk")
            if by_content in ("gender", "country"):
                mine.append(i)
            continue
        types.append(by_content)
        mine.append(i)
    _resolve_dispute(parts, types, mine)
    return types


def parse_line(line: str, delimiter: str, col_map: dict):
    """Строка → (email, {"name","gender","country"}) независимо от порядка полей."""
    if not isinstance(line, str):
        return "", {"name": "", "gender": "", "country": ""}
    if not isinstance(delimiter, str) or not delimiter:
        delimiter = ":"
    if not isinstance(col_map, dict):
        col_map = {}

    whole = line.strip()
    # Строка целиком — один адрес. Порядок условий критичен для скорости: сначала
    # дешёвый _looks_like_email (fullmatch мгновенно отваливается на строке с
    # несколькими полями), и ТОЛЬКО если похоже на один адрес — дорогой посимвольный
    # _sep_outside. Раньше _sep_outside стоял первым и крутил цикл по символам на
    # КАЖДОЙ из сотен тысяч строк — отсюда дикие лаги при загрузке большой базы.
    if whole and _looks_like_email(whole) and not _sep_outside(whole, delimiter):
        return whole, {"name": "", "gender": "", "country": ""}

    sig = _signature_with_comma(whole)
    if sig:
        return sig[0], {"name": sig[1], "gender": "", "country": ""}

    parts = [p.strip() for p in line.split(delimiter)]

    email_idx = next((i for i, t in sorted(col_map.items()) if t == "email"), None)
    # Адрес из колонки карты ищем ОДИН раз и переиспользуем ниже — на большой базе
    # это убирает второй regex-поиск на каждой строке.
    mapped_email = ""
    if email_idx is not None and 0 <= email_idx < len(parts):
        mapped_email = _email_from_part(parts[email_idx])
    map_fits = bool(mapped_email)

    types = _field_types(parts, col_map, map_fits)

    email = gender = country = ""
    name_parts = []
    email_cell = -1
    for i, part in enumerate(parts):
        if not part:
            continue
        t = types[i]
        if t == "email" and not email:
            if i == email_idx and mapped_email:
                email = mapped_email
            else:
                email = _email_from_part(part) or part
            email_cell = i
        elif t == "gender" and not gender:
            gender = part
        elif t == "country" and not country:
            country = part
        elif t == "name":
            name_parts.append(part)

    # запасные проходы: адрес могли не распознать по типу — ищем по содержимому.
    if not email or "@" not in email:
        for i, part in enumerate(parts):
            found = _email_from_part(part)
            if found:
                email, email_cell = found, i
                break
    if not email or "@" not in email:
        for i, part in enumerate(parts):
            if "@" in part:
                email, email_cell = part, i
                break

    if not name_parts and 0 <= email_cell < len(parts):
        wrapped = _name_from_wrapper(parts[email_cell])
        if wrapped:
            name_parts.append(wrapped)

    name = _join_name(name_parts)
    if name and email and name == email.strip():
        name = ""

    return email, {"name": name,
                   "gender": canonical_gender(gender),
                   "country": canonical_country(country)}


# --- защита от колонки паролей ------------------------------------------------
_PWD_MIN_SAMPLE = 100


def _looks_like_password_column(values) -> bool:
    vals = [v.strip() for v in values if isinstance(v, str) and v.strip()]
    if len(vals) < _PWD_MIN_SAMPLE:
        return False
    junk = names = 0
    for v in vals:
        c = _classify_field(v)
        if c == "junk":
            junk += 1
        elif c == "name":
            names += 1
    n = len(vals)
    # ПОЛОЖИТЕЛЬНЫЙ признак пароля: колонка почти целиком «junk» (буквы вперемешку
    # с цифрами/спецсимволами), и это НЕ имена. Прежний признак был «мало известных
    # имён» — и он ложно хоронил реальную колонку имён: словарь имён тут компактный,
    # разнообразные редкие имена в него не попадают, из-за чего в большой базе
    # терялась вся колонка имён. Теперь судим по содержимому, а не по словарю.
    return n > 0 and junk / n > 0.6 and names / n < 0.2


# --- нормализация строки ------------------------------------------------------
_INVISIBLE = dict.fromkeys(
    [0x200b, 0x200c, 0x200d, 0x2060, 0xfeff, 0x00ad, 0x200e, 0x200f], None)
_NUM_PREFIX_RE = re.compile(r"^\d+[-.)\]:й]*\s+")   # «12) ivan@…» → «ivan@…»


def _normalize(line: str) -> str:
    if not isinstance(line, str):
        return ""
    return line.translate(_INVISIBLE).strip()


# --- публичный вход -----------------------------------------------------------
def parse_records(lines):
    """Список сырых строк базы → список dict {email,name,gender,country}.
    Разделитель и карта колонок определяются по образцу всех строк, затем каждая
    строка разбирается независимо от порядка полей. Строки без адреса пропускаем."""
    if isinstance(lines, (str, bytes)):
        lines = lines.splitlines()
    try:
        all_lines = [ln for ln in lines if isinstance(ln, str)]
    except TypeError:
        return []

    # Образец берём ЛЕНИВО — первые 300 непустых строк, не материализуя весь файл
    # в ещё один большой список (лишний проход и память на ровном месте).
    sample_lines = []
    for ln in all_lines:
        s = ln.strip()
        if s:
            sample_lines.append(s)
            if len(sample_lines) >= 300:
                break
    if not sample_lines:
        return []

    sample = sample_lines[:20]
    deep = sample_lines
    delimiter = detect_delimiter(sample)
    col_map, has_header = detect_column_map(sample, delimiter)

    # колонка «Имя», которая на самом деле пароли — помечаем «password», и из неё
    # потом берём только пол/страну (но не имя). Отдельный маркер, а не «junk»:
    # обычная junk-колонка теперь классифицируется по содержимому и МОЖЕТ отдать имя,
    # а вот заклеймённую детектором колонку паролей так пускать нельзя.
    for idx in sorted(col_map):
        if col_map[idx] != "name":
            continue
        column = []
        for row in deep:
            cells = row.split(delimiter)
            if idx < len(cells):
                column.append(cells[idx])
        if _looks_like_password_column(column):
            col_map[idx] = "password"

    records = []
    header_skipped = not has_header
    for raw in all_lines:
        line = raw.strip()
        if not line:
            continue
        if not header_skipped:
            header_skipped = True   # первая непустая строка — это заголовок CSV
            continue
        line = _normalize(line)
        # Регэксп префикса «12) …» гоняем только на строках, начинающихся с цифры —
        # иначе это лишний вызов re.sub на каждой из сотен тысяч строк.
        if line[:1].isdigit():
            line = _NUM_PREFIX_RE.sub("", line)
        email, data = parse_line(line, delimiter, col_map)
        if email and "@" in email:
            records.append({
                "email": email.strip(),
                # Имя приводим к «Первая заглавная, остальные строчные» прямо здесь —
                # единая точка загрузки, так что {{name}} в письме и список в UI
                # всегда получают аккуратный регистр, как бы ни было записано в файле.
                "name": titlecase_name(data.get("name", "")),
                "gender": data.get("gender", ""),
                "country": data.get("country", ""),
            })
    return records
