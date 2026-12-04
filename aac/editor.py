"""ИИ-редактор: работает в связке с основным переводчиком (Microsoft / Google / DeepL).
Основной переводит быстро и надёжно, редактор правит черновик с учётом контекста:
падежи и род, имена по словарю, тон и «ты»/«вы» по описанию игры, связь с предыдущими репликами,
короткая «память сцены». Ждём его до EDITOR_WAIT секунд; не успел / лимит / нет сети — показываем
перевод основного переводчика (хуже, чем без редактора, не бывает), а поздний ответ тихо подменяет текст.
"""
import threading
import time

from . import config, core, glossary, tcache, voices

# кто может быть редактором: id → (название, переводчик в цепочке, чей ключ нужен)
EDITORS = {
    "groq": ("Groq — бесплатно, быстро", "groq"),
    "gemini": ("Gemini — бесплатный уровень", "gemini"),
    "mistral": ("Mistral — бесплатный уровень", "mistral"),
    "claude": ("Claude — платно, лучшее качество", "claude"),
}

PROMPT = """You are a professional video game localization editor (English → Russian) for {game}.
{about}A machine translator produced a Russian draft. Your job has two parts.

1) TEXT — the subtitle the player reads. Make the MINIMUM changes. Fix ONLY real errors:
- gender agreement: figure out who speaks and to whom (gender hints below, the speaker's name, the scene) and fix
  verb/adjective endings («я пришла» for a woman, «я готов» for a man);
- names and terms: the glossary spelling, declined correctly;
- "ты"/"вы": the same as in the previous lines;
- a clear mistranslation that changes the meaning.
Do NOT rephrase, do NOT pick synonyms, do NOT change word order, style, capitalization or punctuation
(keep ALL CAPS shouting and «…» as they are). Keep the same number of lines and the numbering of reply options.
If there is no real error — return the draft exactly as it is.

2) VOICE — the same line prepared for a Russian text-to-speech voice (it reads letters literally):
- never include the speaker's name (not as a prefix, not on its own line); no brackets, no markup, no emoji;
- write numbers, fractions, percents, "x2", "HP", "lvl", "3/5" etc. as Russian words, correctly declined;
- write any remaining Latin words in Russian letters the way they are pronounced;
{stress_rule}- use punctuation for natural pauses and intonation (commas, «—», «…», «!», «?»);
- if the line is longer than about {maxlen} characters, condense VOICE to the essential meaning.
{voice_only}
Also guess who is speaking (if a name is visible or obvious from context), their gender, the mood,
what kind of voice suits them and how they address the player. List proper names / game terms from this line
(not common words) with their Russian form in the nominative case.
{glossary}{gender}{stress}{scene}{history}
Original English:
{src}

Draft translation:
{draft}

(In the history above " / " only marks a line break. In your answer use real line breaks, never " / ".)
Answer strictly in this format, nothing else:
TEXT:
<final Russian subtitle>
VOICE:
<text for speech>
SPEAKER: <speaker's name in English as in the original, or ->
GENDER: <m, f or ->
MOOD: <calm, shout, whisper, question, sad or ->
TYPE: <young, adult, old, child, monster, noble or -> (judge by name/title, the scene and speech manner:
      elder, grandma, old archivist → old; beast, demon, undead, golem → monster; baron, queen, lord → noble;
      kid, boy, girl → child; youthful recruit, apprentice → young)
ADDRESS: <ты, вы or ->
TERMS: <English = Русский; English = Русский … or ->"""

SCENE_PROMPT = """Here are the latest dialogue lines from {game} (English original → Russian):
{lines}
{old}{shot}Write 1-2 short sentences in English: who is talking to whom and what is going on now. No intro."""

SHOT_NOTE = """The attached screenshot is the current game screen. Use it: say who is visible (man/woman/child/old/creature,
by name if the dialogue reveals it) and who is likely speaking.
"""

_state = {"scene": "", "since_scene": 0, "history": []}
_speech = {}            # показанный текст → {"voice", "speaker", "gender", "mood"} — для озвучки
_SPEECH_MAX = 200
_lock = threading.Lock()
stats = {"edited": 0, "same": 0, "late": 0, "failed": 0, "voice_up": 0, "skipped": 0, "rejected": 0}


def _usable(e):
    from . import llm, translate
    return bool(e) and e in EDITORS and llm.provider_cooldown.get(e, 0) <= time.time() and translate.provider_has_key(e)


def candidates():
    """Основной редактор, потом запасной."""
    if not config.EDITOR_ON:
        return []
    out = [config.EDITOR] if config.EDITOR in EDITORS else []
    if config.EDITOR2 in EDITORS and config.EDITOR2 not in out:
        out.append(config.EDITOR2)
    return out


def name():
    """Нейросеть, которая сейчас редактирует (основной, а если он на паузе — запасной), иначе ""."""
    c = candidates()
    return next((e for e in c if _usable(e)), c[0] if c else "")


def ready():
    """Редактор включён и хотя бы у одной из его нейросетей есть ключ и нет паузы."""
    from . import bench
    if bench.active():          # на стенде редактор вызывается отдельно, чтобы показать его работу
        return False
    return any(_usable(e) for e in candidates())


def reset():
    """Сменилась игра — память сцены и прошлые реплики больше не нужны."""
    with _lock:
        _state.update(scene="", since_scene=0, history=[], last_speaker=None, last_line_at=0, scene_at=0)


def _game():
    from . import profiles
    p = profiles.active()
    return p.get("name") or "a video game", p.get("about", "")


def _ask_one(e, prompt):
    from . import llm
    if e == "claude":
        return llm.ask_claude(None, prompt)
    if e in llm.OPENAI_COMPAT:
        return llm.ask_openai_compat(e, None, prompt)
    return llm.ask_gemini(None, prompt)


def _ask_with_shot(prompt):
    """Заметка о сцене по скриншоту игры: видно, кто в кадре — точнее говорящий и его пол."""
    from . import capture, llm
    img = capture.grab(None)
    for e in candidates():
        if not _usable(e) or is_custom_id(e):
            continue                       # свои ИИ могут не понимать картинки — для них заметка только по тексту
        try:
            if e == "claude":
                return llm.ask_claude(capture.encode(img, 1024), prompt)
            if e in llm.OPENAI_COMPAT:
                return llm.ask_openai_compat(e, img, prompt)
            return llm.ask_gemini(capture.encode(img, 1024), prompt)
        except core.RateLimited:
            llm.provider_cooldown[e] = time.time() + config.PROVIDER_COOLDOWN.get(e, 60)
        except Exception as ex:
            if not _state.get("shot_warned"):
                _state["shot_warned"] = True
                core.log(f"🖼 ИИ-редактор не смог посмотреть на экран ({name_of(e)}): {str(ex)[:120]} — "
                         "заметка о сцене будет только по тексту", "warn")
    return None


def name_of(e):
    try:
        return EDITORS[e][0].split(" —")[0]
    except Exception:
        return str(e)


def is_custom_id(e):
    return str(e).startswith("c_")


def _ask(prompt):
    """Спросить основной редактор; лимит или сбой — запасной."""
    from . import llm
    err = None
    for e in candidates():
        if not _usable(e):
            continue
        try:
            return _ask_one(e, prompt)
        except core.RateLimited as ex:
            llm.provider_cooldown[e] = time.time() + config.PROVIDER_COOLDOWN.get(e, 60)
            err = ex
        except Exception as ex:
            err = ex
    if err:
        raise err
    raise core.ApiError("нет доступного редактора")


STRESS_RULES = {
    "names": '- put "+" right before the stressed vowel ONLY in character names, place names and invented game words\n'
             '  (Арг+ус, Эмберх+олд); never mark ordinary Russian words — the voice knows their stress;\n',
    "all": '- put "+" right before the stressed vowel in EVERY word of two or more syllables — names, places,\n'
           '  invented game words and ordinary words alike (Он вошёл в з+амок и з+апер дв+ерь на зам+ок); be careful\n'
           '  with homographs and forms that change stress (м+ука/мук+а, в+ыйти/выход+ить, г+ород/город+а);\n'
           '  one "+" per word, none in one-syllable words; keep «ё» as «ё»;\n',
    "off": '- do not put any stress marks;\n',
}


def stress_mode():
    """Ударения ИИ-редактора: "names" — только имена и термины, "all" — во всех словах, "off" — нет.
    Маленькие локальные модели ставят их почти наугад — от них не берём."""
    m = config.EDITOR_STRESS_MODE if config.EDITOR_STRESS else "off"
    if m != "off" and not trusted_stress():
        return "off"
    return m if m in STRESS_RULES else "names"


def build_prompt(src, draft, kind):
    game, about = _game()
    gl = glossary.glossary_prompt(src)
    gender = "" if kind != "subs" else voices.gender_hint(src)
    with _lock:
        scene = _state["scene"]
        hist = list(_state["history"][-config.HISTORY_LINES:])
    st = stress_prompt(src + "\n" + draft)
    mem = voices.memory_hint(src)
    bad = bad_hint()
    if mem:
        st = (st + "\n" if st else "") + mem
    if bad:
        st = (st + "\n" if st else "") + bad
    return PROMPT.format(
        game=game, about=(f"About the game: {about}\n" if about else ""),
        maxlen=config.EDITOR_VOICE_MAX, stress_rule=STRESS_RULES[stress_mode()],
        voice_only=("These are reply options of a dialogue menu: in VOICE keep them as separate lines without numbers.\n"
                    if kind == "answers" else ""),
        stress=(st + "\n" if st else ""),
        glossary=(gl + "\n" if gl else ""), gender=(gender + "\n" if gender else ""),
        scene=(f"What is happening now: {scene}\n" if scene else ""),
        history=("Previous lines (context only):\n" + "\n".join(f"EN: {a}\nRU: {b}" for a, b in hist) + "\n"
                 if hist and kind == "subs" else ""),
        src=src, draft=draft)


def trivial(draft):
    """Короткая реплика без имён и цифр («Да.», «Хм…», «Спасибо!») — редактору нечего править, бережём лимит."""
    import re
    words = re.findall(r"[А-Яа-яЁёA-Za-z]+", draft or "")
    if len(words) > 2 or sum(map(len, words)) > 12 or re.search(r"\d|[A-Za-z]", draft or ""):
        return False
    return not any(w[:1].isupper() for w in words[1:])


def _norm(t):
    import re
    return re.sub(r"[^\wё]", "", (t or "").lower())


def parse(out):
    """Ответ редактора → {"text", "voice", "speaker", "gender", "mood"}. Старый формат (просто текст) тоже понимаем."""
    import re
    out = (out or "").strip().strip("`").strip()
    m = re.search(r"TEXT:\s*(.*?)\s*VOICE:\s*(.*?)\s*(?=SPEAKER:|GENDER:|MOOD:|$)", out, re.S)
    if not m:
        return {"text": out}
    unslash = lambda t: re.sub(r"\s+/\s+", "\n", t)     # «Имя / Реплика» — это перенос строки, не знак
    res = {"text": re.sub(r"\+(?=[аеёиоуыэюяАЕЁИОУЫЭЮЯ])", "", unslash(m.group(1).strip())),   # «+» — только голосу
           "voice": unslash(m.group(2).strip())}
    for k in ("speaker", "gender", "mood"):
        mm = re.search(k.upper() + r":\s*([^\n]*)", out)
        v = (mm.group(1).strip().strip("<>\"' ") if mm else "")
        res[k] = "" if v in ("-", "—", "none", "unknown", "u") else v
    for k in ("type", "address", "terms"):
        mm = re.search(k.upper() + r":\s*([^\n]*)", out)
        v = (mm.group(1).strip().strip("<>\"' ") if mm else "")
        res[k] = "" if v in ("-", "—", "none") else v
    res["type"] = res["type"].lower() if res["type"].lower() in ("young", "old", "child", "monster", "noble") else ""
    res["address"] = res["address"].lower() if res["address"].lower() in ("ты", "вы") else ""
    terms = []
    for part in res["terms"].split(";"):
        if "=" in part:
            a, b = (x.strip(" .\"'«»") for x in part.split("=", 1))
            if a and b and len(a) <= 40 and len(b) <= 50:
                terms.append((a, b))
    res["terms"] = terms[:6]
    res["gender"] = res["gender"][:1].lower() if res["gender"][:1].lower() in ("m", "f") else ""
    res["mood"] = res["mood"].lower() if res["mood"].lower() in ("shout", "whisper", "question", "sad") else ""
    if len(res["speaker"]) > 30:
        res["speaker"] = ""
    return res


def _note_traits(info, shown=None):
    """Пол и характер говорящего — сразу в карточку персонажа (даже если ответ редактора опоздал к озвучке)."""
    if not (info.get("gender") or info.get("type") or info.get("address")):
        return
    try:
        key = None
        try:
            from . import tts
            key = tts.char_of_line(shown)          # кого озвучка уже узнала в этой реплике
        except Exception:
            pass
        sp = info.get("speaker")
        if not key and sp:
            found = voices.speaker("", f"{sp}\nHello there.")
            key = found[0] if found else None
        if key:
            voices.set_ai_gender(key, info.get("gender"))
            voices.set_traits(key, info.get("type"), info.get("address"))
    except Exception:
        pass


def _keep_speech(shown, info):
    if not shown or not info.get("voice"):
        return
    info["voice"] = filter_stress(info["voice"])
    if _norm(shown) not in _speech:
        _note_traits(info, shown)
    with _lock:
        _speech[_norm(shown)] = info
        while len(_speech) > _SPEECH_MAX:
            _speech.pop(next(iter(_speech)))
    _learn_stress(info["voice"])
    for en, ru in info.get("terms") or []:
        if not all(w[:1].isupper() for w in en.split() if w[:1].isalpha()):
            continue                     # в словарь — только имена и названия, не обычные слова (archive, scrolls)
        try:
            if glossary.learn(en, ru, "ИИ-редактор"):
                pass
        except Exception:
            pass


# ---------- «плохой перевод» по горячей клавише: редактор учитывает такие примеры ----------
def _bad():
    return core.SETTINGS.setdefault("bad_lines", [])


def mark_bad(src, shown):
    """Игрок отметил последнюю реплику как плохо переведённую."""
    if not shown:
        return False
    b = _bad()
    b.append({"en": (src or "")[:300], "ru": shown[:300], "t": int(time.time())})
    del b[:-30]
    core.save_settings()
    tcache_keys = [k for k in list(_speech) if k == _norm(shown)]
    for k in tcache_keys:
        _speech.pop(k, None)
    return True


def bad_hint():
    b = _bad()[-4:]
    if not b:
        return ""
    return ("The player marked these earlier translations as bad — avoid the same mistakes:\n"
            + "\n".join(f"EN: {x['en']} → RU (bad): {x['ru']}" for x in b))


def speech_for(shown):
    """Подготовленный редактором текст для озвучки показанной реплики (или None)."""
    with _lock:
        return _speech.get(_norm(shown))


# ---------- ударения: редактор отметил «+» в имени или редком слове — запоминаем для всех следующих реплик ----------
def _stress_map():
    return core.SETTINGS.setdefault("stress", {})


def _known_names():
    """Русские имена и термины игры: персонажи и словарь (в нижнем регистре, по словам)."""
    out = set()
    try:
        for _k, c in voices.all_chars():
            for w in (c.get("ru") or "").split():
                out.add(w.lower())
    except Exception:
        pass
    try:
        for _en, ru, _a in glossary.entries():
            for w in ru.split():
                out.add(w.lower().strip(".,!?«»\"'"))
    except Exception:
        pass
    return out


def _name_words(voice):
    """Позиции слов-имён в тексте: с большой буквы не в начале предложения — или известное имя/термин."""
    import re
    names = _known_names()
    res = []
    for m in re.finditer(r"[А-Яа-яЁё+]+", voice or ""):
        w = m.group(0)
        plain = w.replace("+", "")
        if not plain[:1].isupper():
            continue
        before = voice[:m.start()].rstrip()
        start = not before or before[-1] in ".!?…\n—-:«\""
        if not start or plain.lower() in names:
            res.append((m.start(), m.end()))
    return res


def trusted_stress():
    """Ставить ли ударения ИИ-редактора: маленькие локальные модели ставят их почти наугад — тогда не ставим,
    ударения расставит сам голос (Silero делает это хорошо)."""
    try:
        from . import custom_ai
        e = name()
        return not (custom_ai.is_custom(e) and custom_ai.is_local((custom_ai.get(e) or {}).get("url")))
    except Exception:
        return True


def filter_stress(voice):
    """Оставить «+» только в именах и терминах игры. В обычных словах ударение лучше знает сам голос —
    а ИИ часто ошибается. От локальной модели — убрать все."""
    import re
    if not voice or "+" not in voice:
        return voice
    mode = stress_mode()
    if mode == "off":
        return voice.replace("+", "")
    if mode == "all":
        return voice                                   # все ударения — как поставил редактор
    keep = _name_words(voice)
    out, pos = [], 0
    for m in re.finditer(r"\+", voice):
        i = m.start()
        if any(a <= i < b for a, b in keep):
            continue
        out.append(voice[pos:i])
        pos = i + 1
    out.append(voice[pos:])
    return "".join(out)


def _learn_stress(voice):
    import re
    d = _stress_map()
    changed = False
    if stress_mode() == "off":
        return
    spans = _name_words(voice)
    for m in re.finditer(r"[А-Яа-яЁё+]+", voice):
        w = m.group(0)
        if w.count("+") != 1 or len(w) < 4:
            continue
        plain = w.replace("+", "")
        if not any(a <= m.start() < b for a, b in spans):     # только имена и термины игры
            continue
        k = plain.lower()
        if d.get(k) != w.lower():
            d[k] = w.lower()
            changed = True
    if changed:
        while len(d) > 600:
            d.pop(next(iter(d)))
        try:
            core.save_settings()
        except Exception:
            pass


def migrate_stress():
    """Раньше запоминались и обычные слова (с большой буквы в начале предложения) — часто с неверным ударением.
    Один раз чистим: оставляем только имена и термины игры (персонажи, словарь)."""
    if core.SETTINGS.get("stress_v2"):
        return
    d = core.SETTINGS.get("stress") or {}
    names = _known_names()
    keep = {k: v for k, v in d.items() if k in names}
    core.SETTINGS["stress"] = keep
    core.SETTINGS["stress_v2"] = True
    if len(keep) != len(d):
        core.log(f"Ударения: забыл {len(d) - len(keep)} обычных слов с неверным ударением, имена оставил ({len(keep)})")
    core.save_settings()


def clear_stress():
    core.SETTINGS["stress"] = {}
    core.save_settings()


def stress_prompt(text):
    d = _stress_map()
    low = (text or "").lower()
    hits = [v for k, v in d.items() if k[:-2] and k[:-2] in low][:15]
    return ("Known stresses (keep them): " + ", ".join(hits)) if hits else ""


def apply_stress(text):
    """Подставить запомненные ударения (для озвучки без редактора или если он не отметил)."""
    import re
    d = _stress_map()
    if not d:
        return text

    def rep(m):
        w = m.group(0)
        v = d.get(w.lower())
        if not v or "+" in w:
            return w
        i = v.index("+")
        return w[:i] + "+" + w[i:]
    return re.sub(r"(?<![+\w])[А-Яа-яЁё]{4,}(?![+\w])", rep, text)


def similarity(a, b):
    """Похожесть двух текстов по буквам (0..1) — без регистра, знаков и «+» ударений.
    Исправленное окончание («пришёл» → «пришла») — почти 1, переписанная фраза — около 0.5."""
    import difflib
    import re
    na = re.sub(r"[^\w ]", "", (a or "").replace("+", "").lower())
    nb = re.sub(r"[^\w ]", "", (b or "").replace("+", "").lower())
    if not na and not nb:
        return 1.0
    return difflib.SequenceMatcher(None, na, nb).ratio()


def diff_words(a, b):
    """Что поменял редактор: [(op, текст)], op — "=", "-", "+" (для подсветки на стенде)."""
    import difflib
    import re
    ta, tb = re.findall(r"\S+|\s+", a or ""), re.findall(r"\S+|\s+", b or "")
    out = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, ta, tb).get_opcodes():
        if op == "equal":
            out.append(("=", "".join(ta[i1:i2])))
        else:
            if i2 > i1:
                out.append(("-", "".join(ta[i1:i2])))
            if j2 > j1:
                out.append(("+", "".join(tb[j1:j2])))
    return out


def _clean(out, draft):
    """Ответ редактора → текст. Пусто, не по-русски, сильно длиннее черновика — значит, что-то пошло не так."""
    from . import translate
    out = (out or "").strip().strip("`").strip()
    if out.lower().startswith(("final", "here", "вот", "итог")) and "\n" in out:
        out = out.split("\n", 1)[1].strip()
    if not out or "НЕТ_ТЕКСТА" in out:
        return None
    try:
        out = translate.clean_translation(out)
    except core.ApiError:
        return None
    if len(out) > 2.2 * len(draft) + 40:
        return None
    letters = [ch for ch in draft if ch.isalpha()]
    if letters and sum(ch.isupper() for ch in letters) > 0.8 * len(letters):
        out = out.upper()        # крик (ВСЁ ЗАГЛАВНЫМИ) — оставляем криком
    if config.EDITOR_STRICT and similarity(out, draft) < config.EDITOR_MAX_REWRITE:
        stats["rejected"] = stats.get("rejected", 0) + 1
        core.log(f"✏️ Редактор переписал слишком много — оставил перевод: {out.replace(chr(10), ' / ')[:90]}")
        return draft             # строгий режим: правки только точечные (род, имена, «ты/вы»)
    return out


def _remember(src, final, kind):
    if kind != "subs":
        return
    with _lock:
        _state["history"].append((src.replace("\n", " / "), final.replace("\n", " / ")))
        del _state["history"][:-config.HISTORY_LINES]
        _state["since_scene"] += 1
        now = time.time()
        try:
            sp = voices.speaker(final, src)
            who = sp[0] if sp else None
        except Exception:
            who = None
        new_talk = now - _state.get("last_line_at", 0) > 20          # долго было тихо — новый разговор
        new_npc = bool(who) and who != _state.get("last_speaker")   # заговорил другой персонаж
        _state["last_line_at"] = now
        if who:
            _state["last_speaker"] = who
        need = (_state["since_scene"] >= config.EDITOR_SCENE_EVERY or new_talk or new_npc) \
            and now - _state.get("scene_at", 0) > 8                  # но не чаще раза в 8 с
        if need:
            _state["since_scene"] = 0
            _state["scene_at"] = now
    if need:
        threading.Thread(target=_update_scene, daemon=True).start()


def _update_scene():
    """Память сцены: раз в несколько реплик — короткая заметка «что сейчас происходит»."""
    game, _ = _game()
    with _lock:
        lines = "\n".join(f"{a} → {b}" for a, b in _state["history"][-8:])
        old = _state["scene"]
    fmt = dict(game=game, lines=lines, old=(f"Previous note: {old}\n" if old else ""))
    out = None
    by_shot = False
    if config.EDITOR_SCENE_IMAGE:
        try:
            out = _ask_with_shot(SCENE_PROMPT.format(shot=SHOT_NOTE, **fmt))
            by_shot = bool(out)
        except Exception:
            out = None
    if not out:
        try:
            out = _ask(SCENE_PROMPT.format(shot="", **fmt))
        except Exception:
            return
    out = (out or "").strip()
    if out and len(out) < 400:
        with _lock:
            _state["scene"] = out
            _state["scene_shot"] = by_shot
            _state["scene_at_t"] = time.time()
        stats["scenes"] = stats.get("scenes", 0) + 1
        core.log(("🖼 ИИ-редактор посмотрел на экран: " if by_shot else "📝 Заметка о сцене (по тексту): ") + out[:160])


def improve(src, draft, kind, on_late=None):
    """Замер для «Последних реплик» — сам редактор в _improve."""
    from . import timeline
    t0 = time.time()
    was_on = config.EDITOR_ON and ready()
    res = _improve(src, draft, kind, on_late)
    if was_on and kind == "subs" and not trivial(draft or ""):
        dt = time.time() - t0
        late = res is None and dt >= max(0.0, getattr(config, "EDITOR_WAIT", 99) - 0.05)
        timeline.mark("ed", dt, name_of(name()) + (" · не успел — показан перевод" if late else ""))
    return res


def _improve(src, draft, kind, on_late=None):
    """Поправить черновик основного переводчика и подготовить текст для озвучки. kind: "subs" или "answers".
    Возвращает исправленный текст, если редактор успел за EDITOR_WAIT с, иначе None (показывайте черновик).
    on_late(текст) — вызовется, если ответ пришёл позже (подменить показанный черновик)."""
    import json
    if trivial(draft):
        stats["skipped"] = stats.get("skipped", 0) + 1
        _remember(src, draft, kind)
        return None
    src = src or "(original not available — the translator read it from a screenshot)"
    if not ready() or not draft:
        if draft:
            _remember(src, draft, kind)
        return None
    game, about = _game()
    key = tcache.make_key("ed2-" + kind, src, draft + "|" + name() + "|" + about + glossary.glossary_prompt(src)
                          + (voices.gender_hint(src) if kind == "subs" else ""))
    cached = tcache.get(key)
    if cached:
        try:
            info = json.loads(cached)
        except Exception:
            info = {"text": cached}
        _keep_speech(info["text"], info)
        _keep_speech(draft, info)
        _remember(src, info["text"], kind)
        return None if info["text"].strip() == draft.strip() else info["text"]
    box = {}
    done = threading.Event()
    st = {"phase": "waiting"}           # waiting → done (успел) | gave_up (не дождались — ответ «поздний»)
    lk = threading.Lock()
    prompt = build_prompt(src, draft, kind)

    def work():
        try:
            info = parse(_ask(prompt))
            txt = _clean(info.get("text"), draft)
            if txt:
                info["text"] = txt
                if info.get("voice") and similarity(info["voice"], txt) < 0.45:
                    info["voice"] = ""       # текст для голоса «уехал» от субтитра — читаем сам субтитр
                if info.get("voice"):
                    info["voice"] = info["voice"] if len(info["voice"]) <= 3 * len(draft) + 60 else ""
                box["info"] = info
        except Exception as e:
            box["err"] = e
        info = box.get("info")
        if info:
            tcache.put(key, json.dumps(info, ensure_ascii=False), "ai")
            _keep_speech(info["text"], info)
            _keep_speech(draft, info)
        with lk:
            gave_up = st["phase"] == "gave_up"
            st["phase"] = "done"
        done.set()
        if gave_up:
            stats["late"] += 1
            out = info and info["text"]
            if out and out.strip() != draft.strip() and on_late:
                on_late(out)
            if info and info.get("voice") and kind == "subs":
                try:      # реплика уже звучит черновиком — оставшиеся фразы дочитать вариантом редактора
                    from . import tts
                    tts.upgrade(draft, info, src)
                except Exception:
                    pass
            _remember(src, out or draft, kind)

    threading.Thread(target=work, daemon=True).start()
    voice_fast = config.TTS_NO_WAIT and config.TTS_ENABLED and kind == "subs"
    done.wait(min(config.EDITOR_WAIT, config.EDITOR_WAIT_VOICE) if voice_fast else config.EDITOR_WAIT)
    with lk:
        if st["phase"] != "done":
            st["phase"] = "gave_up"
            return None
    info = box.get("info")
    if "err" in box or not info:
        stats["failed"] += 1
        _remember(src, draft, kind)
        return None
    out = info["text"]
    _remember(src, out, kind)
    if config.EDITOR_LOG and info.get("voice"):
        core.log(f"🔊 Для озвучки: {info['voice'].replace(chr(10), ' / ')[:110]}"
                 + (f" · {info['speaker']}" if info.get("speaker") else "")
                 + (f" · {info['mood']}" if info.get("mood") else ""))
    if out.strip() == draft.strip():
        stats["same"] += 1
        return None
    stats["edited"] += 1
    if config.EDITOR_LOG:
        core.log(f"✏️ Редактор: {draft.replace(chr(10), ' / ')[:90]} → {out.replace(chr(10), ' / ')[:90]}")
    return out
