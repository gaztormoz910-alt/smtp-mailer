# -*- coding: utf-8 -*-
"""
Проверка универсального разбора базы в Pinion (core/recipient_parse) с
каноном рассыльщика (страна US-семейства → "USA", пол → male/female):
английская ниша, русский «США/Мужской» был бы неуместен в теле письма.

Запуск: python test_universal_parse.py
"""
import itertools
import sys

# Консоль Windows по умолчанию cp1252 и падает на кириллице/тире в print().
# Переключаем явно, иначе отчёт о провале упадёт сам, пряча настоящую ошибку.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from core.recipient_parse import (parse_records, parse_line, detect_delimiter,
                                   detect_column_map, canonical_country,
                                   canonical_gender, titlecase_name)

_passed = 0
_failed = 0
_failures = []


def check(cond, label):
    global _passed, _failed
    if cond:
        _passed += 1
    else:
        _failed += 1
        _failures.append(label)


def eq(got, want, label):
    check(got == want, f"{label}: получили {got!r}, ждали {want!r}")


# Шапка-образец: 10 строк «email,Имя» без заголовка — ставит карту {0:email,1:name},
# чтобы проверять разбор ОДНОЙ следующей строки в этом контексте.
HEAD = "\n".join([
    "USER01@EXAMPLE.COM,MAURICIO",
    "user02@example.com,Crystal",
    "USER03@EXAMPLE.ORG,DIXIE",
    "user04@example.net,Stephen",
    "user05@example.com,Deborah",
    "user06@example.net,Daniel",
    "user07@example.org,Theresa",
    "user08@example.com,Idiot",
    "user09@example.com,Betty",
    "user10@example.net,Bethany",
])


def last(line):
    recs = parse_records((HEAD + "\n" + line).splitlines())
    check(len(recs) == 11, f"строка не доехала ({line!r}): получили {len(recs)} записей")
    return recs[-1] if recs else {"email": "", "name": "", "gender": "", "country": ""}


# ---------------------------------------------------------------------------
# 1. 49 комбинаций × 4 разделителя — порядок/комбинация полей не важны
# ---------------------------------------------------------------------------
FIELDS = {
    "почта": ["ivan@gmail.com", "maria@yandex.ru", "petr@mail.ru", "olga@bk.ru"],
    "имя": ["Иван", "Мария", "Пётр", "Ольга"],
    "гендер": ["Мужской", "Женский", "Мужской", "Женский"],
    "гео": ["Россия", "Россия", "Россия", "Россия"],
}


def all_combos():
    names = ["почта", "имя", "гендер", "гео"]
    c4 = list(itertools.permutations(names))
    c3 = [p for p in itertools.permutations(names, 3) if "почта" in p]
    c2 = [p for p in itertools.permutations(names, 2) if "почта" in p]
    return c4 + c3 + c2 + [("почта",)]


combos = all_combos()
eq(len(combos), 49, "число комбинаций")

for delim in [",", ";", "|", "\t"]:
    for order in combos:
        text = "\n".join(
            delim.join(FIELDS[f][i] for f in order) for i in range(4))
        recs = parse_records(text.splitlines())
        check(len(recs) == 4,
              f"комбинация {order} разделитель {delim!r}: {len(recs)} записей из 4")
        if len(recs) != 4:
            continue
        for i, rec in enumerate(recs):
            tag = f"{order}/{delim!r}/строка{i}"
            eq(rec["email"], FIELDS["почта"][i], tag + " email")
            eq(rec["name"], FIELDS["имя"][i] if "имя" in order else "", tag + " name")
            eq(rec["gender"],
               canonical_gender(FIELDS["гендер"][i]) if "гендер" in order else "",
               tag + " gender")
            eq(rec["country"],
               canonical_country(FIELDS["гео"][i]) if "гео" in order else "",
               tag + " country")


# ---------------------------------------------------------------------------
# 2. Раскладка полей на строку в контексте шапки
# ---------------------------------------------------------------------------
d = detect_delimiter(HEAD.split("\n"))
eq(d, ",", "разделитель шапки")
cmap, is_hdr = detect_column_map(HEAD.split("\n"), d)
eq(cmap, {0: "email", 1: "name"}, "карта по шапке")
check(not is_hdr, "шапка не считается заголовком")

r = last("Jennifer,jennifer.u1@example.com,United States")
eq(r["email"], "jennifer.u1@example.com", "почта во 2-й колонке")
eq(r["name"], "Jennifer", "имя при почте во 2-й колонке")
eq(r["country"], "USA", "страна United States → USA")

r = last("united states,user11@example.com")
eq(r["email"], "user11@example.com", "страна первой колонкой: email")
eq(r["country"], "USA", "страна первой колонкой: country")
eq(r["name"], "", "страна первой колонкой: имя пустое")

r = last("may.u12@example.com,May,USA")
eq(r["email"], "may.u12@example.com", "страна вне карты: email")
eq(r["name"], "May", "страна вне карты: имя")
eq(r["country"], "USA", "страна вне карты: country")

r = last("eva.u13@example.com,eva,female,united states")
eq(r["name"], "Eva", "4 поля: имя (регистр приводится: eva→Eva)")
eq(r["gender"], "female", "4 поля: пол")
eq(r["country"], "USA", "4 поля: страна")

r = last("leslie.u14@example.com,leslie,,united states")
eq(r["gender"], "", "пустая ячейка пола")
eq(r["country"], "USA", "пустая ячейка пола не ломает страну")

r = last("Marsha,user15@example.net,male,USA")
eq(r["email"], "user15@example.net", "имя/почта/пол/страна: email")
eq(r["name"], "Marsha", "имя/почта/пол/страна: имя")
eq(r["gender"], "male", "имя/почта/пол/страна: пол")
eq(r["country"], "USA", "имя/почта/пол/страна: страна")

r = last("united states,user16@example.com")
check("@" not in r["name"], "собственный адрес не уезжает в имя")


# ---------------------------------------------------------------------------
# 3. Колонка паролей
# ---------------------------------------------------------------------------
PWD = "\n".join([
    "john@gmail.com:p@ssw0rd1", "mary@yahoo.com:qwerty123",
    "pete@mail.ru:letmein99", "anna@bk.ru:sunshine7",
    "oleg@list.ru:football1", "iva@inbox.ru:baseball2",
    "kat@rambler.ru:monkey33", "sem@ya.ru:dragon44",
    "tim@aol.com:shadow55", "zoe@msn.com:master66",
])
for rec in parse_records(PWD.splitlines()):
    eq(rec["name"], "", "пароль не стал именем")

recs = parse_records((PWD + "\nnew@x.com:qwerty123:USA").splitlines())
r = recs[-1]
eq(r["email"], "new@x.com", "страна в мусорной колонке: email")
eq(r["country"], "USA", "страна в мусорной колонке: country")
check(r["name"] != "qwerty123", "пароль из мусорной колонки не стал именем")

# Детектор колонки паролей (>100 строк): пароли-СЛОВА поодиночке выглядят как
# имена, и только колоночный детектор (много уникальных, без пробелов, не имена)
# не даёт им стать именем. Проверяем именно этот путь — иначе правка «junk по
# содержимому» могла бы тихо пустить пароли-слова в {{name}}.
_words = ["sunshine", "dragon", "shadow", "master", "freedom", "whisper",
          "thunder", "crimson", "velvet", "falcon", "harbor", "glacier",
          "maple", "cobalt", "ember", "quartz", "willow", "cedar"]
big_pwd = []
for i in range(130):
    big_pwd.append(f"user{i}@gmail.com:{_words[i % len(_words)]}{i}x")
pwd_recs = parse_records(big_pwd)
eq(len(pwd_recs), 130, "детектор паролей: все адреса на месте")
_names_leaked = sum(1 for x in pwd_recs if x["name"])
eq(_names_leaked, 0, "детектор паролей: ни один пароль-слово не стал именем")

# РЕГРЕССИЯ (большая база): колонка РАЗНООБРАЗНЫХ имён, которых
# почти нет в компактном словаре, НЕ должна опознаваться как пароли. Раньше
# детектор судил «мало известных имён => пароли» и хоронил ВСЕ имена в большой базе.
import random as _rnd
_rnd.seed(7)
_s1 = ["Mau", "Dix", "Ther", "Del", "Lav", "Odel", "Thel", "Bern", "Haz", "Mab",
       "Clet", "Orv", "Wilm", "Myrt", "Alv", "Eul", "Vern", "Cec", "Elm", "Harv",
       "Lonn", "Marl", "Gert", "Hor", "Lest", "Merv", "Octa", "Perc", "Reub", "Seym"]
_s2 = ["rice", "ie", "esa", "mar", "ern", "ma", "ice", "el", "ard", "us", "on",
       "a", "vin", "ton", "bert", "as", "da", "nie", "lene", "win"]
_pool = sorted({a + b for a in _s1 for b in _s2})
_rnd.shuffle(_pool)
_pool = _pool[:600]
_diverse = [f"u{i}k{_rnd.randint(0, 99999)}@aol.com,{_pool[i % len(_pool)]},USA"
            for i in range(500)]
_dr = parse_records(_diverse)
eq(len(_dr), 500, "разнообразные имена: все адреса на месте")
_with_name = sum(1 for x in _dr if x["name"])
eq(_with_name, 500, "разнообразные имена НЕ пропали (баг детектора паролей)")
eq(sum(1 for x in _dr if x["country"] == "USA"), 500, "разнообразные имена: страна на месте")


# ---------------------------------------------------------------------------
# 4. Запятая в имени
# ---------------------------------------------------------------------------
comma_cases = [
    ("user17@example.com,Robert John Miller, Sr,United States",
     "user17@example.com", "Robert John Miller, Sr", "USA"),
    ("user18@example.com,William H Baker,Jr.,United States",
     "user18@example.com", "William H Baker, Jr.", "USA"),
    ("user19@example.com,Eric D Carter,Jr,United States",
     "user19@example.com", "Eric D Carter, Jr", "USA"),
]
for line, mail, nm, ctry in comma_cases:
    r = last(line)
    eq(r["email"], mail, f"запятая в имени email ({nm})")
    eq(r["name"], nm, f"запятая в имени name ({nm})")
    eq(r["country"], ctry, f"запятая в имени country ({nm})")
    check(r["country"] not in ("Sr", "Jr", "Jr."), f"хвост не стал страной ({nm})")

r = last("x@y.com,John,Smith")
eq(r["name"], "John Smith", "лишняя фамилия склеивается пробелом")


# ---------------------------------------------------------------------------
# 5. Канон значений (наш, английский)
# ---------------------------------------------------------------------------
for v in ["USA", "usa", "united states", "United States", "US", "us", "america"]:
    eq(canonical_country(v), "USA", f"canonical_country({v!r})")
for v in ["male", "Male", "M", "m", "муж", "мужской"]:
    eq(canonical_gender(v), "male", f"canonical_gender({v!r})")
for v in ["female", "Female", "F", "f", "жен", "женский"]:
    eq(canonical_gender(v), "female", f"canonical_gender({v!r})")
for v in ["unknown", "andy", "n/a", "-", ""]:
    eq(canonical_gender(v), "", f"неизвестный пол ({v!r}) → пусто")
eq(canonical_country("Freedonia"), "Freedonia", "незнакомая страна как есть")
eq(canonical_gender("небинарный"), "небинарный", "незнакомый пол как есть")
eq(canonical_country("Indiana"), "Indiana", "подстрока Indiana не страна")
eq(canonical_country("Chadron"), "Chadron", "подстрока Chadron не страна")
for v in [None, 42, [], {}]:
    eq(canonical_country(v), "", f"мусор страна ({v!r})")
    eq(canonical_gender(v), "", f"мусор пол ({v!r})")

recs = parse_records(["ivan@gmail.com,Ivan,male,USA",
                      "mary@x.com,Mary,female,united states"])
eq([x["gender"] for x in recs], ["male", "female"], "в таблицу приходит канон пола")
eq([x["country"] for x in recs], ["USA", "USA"], "в таблицу приходит канон страны")


# ---------------------------------------------------------------------------
# 6. Спорные слова: имя == название страны
# ---------------------------------------------------------------------------
for line, nm in [("Chad,chad@gmail.com", "Chad"),
                 ("Georgia,g@x.com,USA", "Georgia"),
                 ("Jamaica,jamaica.u20@example.net,male,USA", "Jamaica")]:
    r = last(line)
    eq(r["name"], nm, f"имя-страна остаётся именем ({line!r})")

r = last("Jamaica,jamaica.u20@example.net,male,USA")
eq(r["country"], "USA", "настоящая страна при споре не теряется")
eq(r["gender"], "male", "пол при споре не теряется")

for line in ["USA,x@y.com", "united states,user11@example.com"]:
    r = last(line)
    eq(r["country"], "USA", f"страна без соперника ({line!r})")
    eq(r["name"], "", f"страна без соперника: имя пустое ({line!r})")


# ---------------------------------------------------------------------------
# 7. Ни один адрес не пропал / строка без @ не адрес
# ---------------------------------------------------------------------------
broken = [
    "USER21@EXAMPLE,Isabel,USA",
    "USER22@MAILHOST,Anthony,USA",
    "user23@example. com,E.j.,USA",
    "USER24.@EXAMPLE.COM,Debra,USA",
    "user25.dots....@example.net,Chaille,USA",
]
for line in broken:
    recs = parse_records((HEAD + "\n" + line).splitlines())
    check(len(recs) == 11, f"битый адрес пропал: {line!r} ({len(recs)} записей)")
    if recs:
        check("@" in recs[-1]["email"], f"битый адрес без @: {line!r}")

junk = ["jfdkjfk,joe,USA", "N/A,Barbara,USA", "None,Frank,USA",
        "email1,fname,USA", "www.example-site.net,Felisa,USA"]
recs = parse_records((HEAD + "\n" + "\n".join(junk)).splitlines())
eq(len(recs), 10, "строки без @ не стали адресами (осталась только шапка)")


# ---------------------------------------------------------------------------
# 8. Мусор не роняет разбор
# ---------------------------------------------------------------------------
for line in [None, "", 42, [], "a" * 5000, ",,,,,", "@@@@", "\x00\x01"]:
    for dd in [",", ":", None, "", 42]:
        for mp in [{0: "email"}, {}, None, "не карта"]:
            try:
                email, data = parse_line(line, dd, mp)
                check(isinstance(email, str) and isinstance(data, dict),
                      f"parse_line вернул не то на {line!r}/{dd!r}")
            except Exception as e:
                check(False, f"parse_line упал на {line!r}/{dd!r}/{mp!r}: {e!r}")

try:
    check(parse_records(None) == [], "parse_records(None) → []")
    check(parse_records("") == [], "parse_records('') → []")
    check(isinstance(parse_records(["a@b.com", None, 42]), list),
          "parse_records с мусором в списке не падает")
except Exception as e:
    check(False, f"parse_records упал на мусоре: {e!r}")


# ---------------------------------------------------------------------------
# 9. Регистр имени: первая буква заглавная, остальные строчные
# ---------------------------------------------------------------------------
for src, want in [
    ("MAURICIO", "Mauricio"), ("dixie", "Dixie"), ("dEbOrAh", "Deborah"),
    ("mary ann", "Mary Ann"), ("JEAN-LUC", "Jean-Luc"), ("o'brien", "O'Brien"),
    ("Robert John Miller, Sr", "Robert John Miller, Sr"),
    ("ИВАН", "Иван"), ("пётр", "Пётр"), ("анна-мария", "Анна-Мария"),
    ("mc donald", "Mc Donald"), ("", ""), ("  ", "  "),
]:
    eq(titlecase_name(src), want, f"titlecase_name({src!r})")

# мусор не роняет
for bad in [None, 42, [], {}]:
    try:
        check(isinstance(titlecase_name(bad), str), f"titlecase_name({bad!r}) → str")
    except Exception as e:
        check(False, f"titlecase_name упал на {bad!r}: {e!r}")

# сквозь parse_records: как бы ни был записан регистр в файле — на выходе аккуратно
cap_recs = parse_records([
    "a@x.com,mAURICIO,USA",
    "b@y.com,DIXIE,USA",
    "c@z.com,mary ann,USA",
    "Georgia,g@flash.net,USA",   # спорное имя-страна тоже причёсывается
])
eq([r["name"] for r in cap_recs],
   ["Mauricio", "Dixie", "Mary Ann", "Georgia"],
   "parse_records приводит регистр имён")


# ---------------------------------------------------------------------------
print(f"\n{'=' * 60}")
print(f"ИТОГО: пройдено {_passed}, провалено {_failed}")
if _failures:
    print(f"\nПРОВАЛЫ ({len(_failures)}):")
    for f in _failures[:60]:
        print(f"  - {f}")
    if len(_failures) > 60:
        print(f"  ... и ещё {len(_failures) - 60}")
    sys.exit(1)
print("ВСЁ ЗЕЛЁНОЕ")
sys.exit(0)
