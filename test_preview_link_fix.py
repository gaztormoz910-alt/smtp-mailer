# -*- coding: utf-8 -*-
# Регрессионный тест под баги превью, тем и ссылок.
# БАГ 3a — тема начиналась с запятой при пустом {{name}}.
# БАГ 5/C — сырой URL в plain-text тащил хвостовую пунктуацию в href (битая ссылка).
# Плюс регресс: plain_to_html сохраняет переводы строк и не плодит entity-мусор.
import sys, io
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
sys.path.insert(0, ".")
from core.content import render, plain_to_html

ok = True
def check(name, cond, detail=""):
    global ok
    mark = "OK " if cond else "FAIL"
    line = f"  [{mark}] {name}"
    if not cond and detail:
        line += f"  ->  {detail}"
    print(line)
    if not cond:
        ok = False

V0 = {"name": "", "email": "", "senderName": ""}
VA = {"name": "Alex", "email": "", "senderName": ""}

print("=== БАГ 3a: пустое {{name}} не даёт запятую в начале темы ===")
s = render("{{name}}, 3 singles in your area viewed your bio", V0, is_subject=True)
check("нет запятой в начале", not s.lstrip().startswith(","), repr(s))
check("текст темы сохранён", s == "3 singles in your area viewed your bio", repr(s))
s2 = render("{{name}}, 3 singles in your area viewed your bio", VA, is_subject=True)
check("с именем запятая на месте", s2 == "Alex, 3 singles in your area viewed your bio", repr(s2))
s3 = render("hey {{name}}, how are you?", V0, is_subject=True)
check("hey {{name}}, -> без висячих знаков", s3 == "hey how are you?", repr(s3))
s4 = render("view {{name}} profile", V0, is_subject=True)
check("слова не слипаются при пустом имени", s4 == "view profile", repr(s4))
s5 = render("hey {{name}}, how are you?", VA, is_subject=True)
check("с именем всё как было", s5 == "hey Alex, how are you?", repr(s5))

print("\n=== БАГ 5/C: сырой URL не тащит хвостовую пунктуацию в href ===")
h = plain_to_html("check this https://example.com/track?id=1.")
check("точка НЕ попала в href", 'href="https://example.com/track?id=1"' in h, h)
check("точка осталась текстом после ссылки", h.rstrip().endswith("</a>."), h)
h2 = plain_to_html("here (https://example.com/p)")
check("скобка НЕ попала в href", 'href="https://example.com/p"' in h2, h2)
h3 = plain_to_html("plain https://example.com/a?b=c&d=e ok")
check("нормальный URL кликабелен целиком",
      'href="https://example.com/a?b=c&amp;d=e"' in h3, h3)

print("\n=== РЕГРЕСС: plain_to_html сохраняет переводы строк, не плодит мусор ===")
h4 = plain_to_html("line one\nline two")
check("перевод строки -> <br>", "<br>" in h4, h4)
check("нет осиротевших entity букв", "&lt;" not in h4 and "&gt;" not in h4, h4)
h5 = plain_to_html("no links here, just text")
check("текст без ссылок не ломается", "<a " not in h5 and "just text" in h5, h5)

print("\nИТОГ: OK" if ok else "\nИТОГ: ПРОВАЛ")
sys.exit(0 if ok else 1)
