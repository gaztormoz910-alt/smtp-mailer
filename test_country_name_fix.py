# -*- coding: utf-8 -*-
"""
Регрессия на баг «софт страну воспринимает как имя».
Строка базы вида email,Имя,Страна раньше давала {{name}} = "James,USA".
Проверяем: парсер кладёт имя и страну в РАЗНЫЕ поля, переменная {{country}}
работает в шаблоне, а старые форматы (только email; email,Имя) не сломались.
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Консоль Windows по умолчанию cp1252 и падает на кириллице/тире в print — форсим UTF-8.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from core.queue_manager import load_recipients, Recipient
from core.content import substitute

ok = True


def check(cond, msg):
    global ok
    print(("PASS" if cond else "FAIL") + " — " + msg)
    if not cond:
        ok = False


def parse_lines(lines):
    fd, path = tempfile.mkstemp(suffix=".txt")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines))
        return load_recipients(path)
    finally:
        os.remove(path)


# 1. Главный баг: email,Имя,Страна
recs = parse_lines(["james@example.com,James,USA"])
check(len(recs) == 1, "строка email,Имя,Страна -> один получатель")
r = recs[0]
check(r.email == "james@example.com", "email разобран верно: %r" % r.email)
check(r.name == "James", "имя БЕЗ страны: %r (раньше было 'James,USA')" % r.name)
check(r.country == "USA", "страна в отдельном поле: %r" % r.country)

# 2. Регрессия: email,Имя (формат Получатели.txt) — имя чистое, страна пустая
r = parse_lines(["crystal.s1@example.com,Crystal"])[0]
check(r.name == "Crystal" and r.country == "",
      "email,Имя: name=%r country=%r" % (r.name, r.country))

# 3. Регрессия: только email
r = parse_lines(["jeronimo.s2@example.com"])[0]
check(r.email == "jeronimo.s2@example.com" and r.name == "" and r.country == "",
      "только email: name и country пустые")

# 4. Обратный порядок: Имя,email
r = parse_lines(["Patricia,patricia.s3@example.com"])[0]
check(r.email == "patricia.s3@example.com" and r.name == "Patricia",
      "Имя,email: email=%r name=%r" % (r.email, r.name))

# 5. Лишние поля (пол/год) игнорируются, страна берётся второй
r = parse_lines(["kim@example.com,Kimberlee,USA,F,1987"])[0]
check(r.name == "Kimberlee" and r.country == "USA",
      "email,Имя,Страна,пол,год: name=%r country=%r" % (r.name, r.country))

# 6. Сквозная проверка шаблона: тема и тело с {{name}} и {{country}}
v = {"name": "James", "country": "USA", "email": "james@example.com", "senderName": "Emily"}
subj = substitute("I saved someone new for your inbox, {{name}}", v)
check(subj == "I saved someone new for your inbox, James", "тема без «,USA»: %r" % subj)
body = substitute("Hi {{name}}, singles in {{country}} are nearby.", v)
check(body == "Hi James, singles in USA are nearby.", "{{country}} подставился: %r" % body)

# 7. Пустая страна: {{country}} вычищается без «дыры» и двойных пробелов
v2 = {"name": "Crystal", "country": "", "email": "c@x.com", "senderName": ""}
body2 = substitute("singles in {{country}} near you", v2)
check("{{country}}" not in body2 and "  " not in body2,
      "пустой {{country}} вычищен: %r" % body2)

# 8. round-trip to_dict/from_dict сохраняет страну (пауза/резюм очереди)
r2 = Recipient.from_dict(Recipient(email="a@b.com", name="Jo", country="UK").to_dict())
check(r2.country == "UK" and r2.name == "Jo", "country переживает to_dict/from_dict")

print("\n" + ("ALL_COUNTRY_CHECKS_OK" if ok else "SOME_CHECKS_FAILED"))
sys.exit(0 if ok else 1)
