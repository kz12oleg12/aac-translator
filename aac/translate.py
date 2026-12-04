"""Выбор переводчика, цепочка запасных, режим «OCR + ИИ», очистка перевода."""


import re

import threading
import time


import requests


from . import capture, config, core, glossary, history, llm, mt, ocr, tcache, voices


def provider_has_key(name):
    from . import custom_ai
    if custom_ai.is_custom(name):
        return custom_ai.ready(name)
    name = OCR_AI.get(name, name)
    keys = {"gemini": config.API_KEY, "claude": config.CLAUDE_API_KEY, "mistral": config.MISTRAL_API_KEY, "groq": config.GROQ_API_KEY,
            "deepl": config.DEEPL_API_KEY}
    key = (keys.get(name) or "").strip()
    if name == "offline":
        from . import offline_mt
        return offline_mt.ready()
    return name in ("ollama", "google", "microsoft") or (bool(key) and "ВСТАВЬТЕ" not in key)


def provider_chain():
    chain = []
    for p in [config.PROVIDER] + list(config.FALLBACK_PROVIDERS):
        if p not in chain and provider_has_key(p):
            chain.append(p)
    return chain


def provider_ready_in(name):
    """Через сколько секунд переводчик снова сможет принять запрос (0 — уже может)."""
    now = time.time()
    wait = llm.provider_cooldown.get(name, 0) - now
    name = OCR_AI.get(name, name)
    models = (config.MODELS if name == "gemini" else
              llm.OPENAI_COMPAT[name][2]() if name in llm.OPENAI_COMPAT else None)
    if models:
        alive = [m for m in models if m not in llm.dead_models]
        if not alive:
            return 10 ** 9
        wait = max(wait, min(llm.model_cooldown.get(m, 0) - now for m in alive))
    return max(0.0, wait)


def chain_ready_in():
    """Через сколько секунд хоть один переводчик из цепочки освободится."""
    if config.VOICE_ONLY:
        return 0                          # «Только озвучка» переводчики не нужны
    chain = provider_chain()
    return min((provider_ready_in(p) for p in chain), default=0)


OCR_AI = {  # режим «OCR + ИИ»: текст распознаётся на ПК, нейросеть получает только текст (в разы меньше токенов)
    "groq_ocr": "groq", "gemini_ocr": "gemini", "claude_ocr": "claude", "mistral_ocr": "mistral",
}
OCR_BASED = ("google", "microsoft", "deepl", "offline") + tuple(OCR_AI)  # переводчики, которые сначала распознают текст на ПК
dialogue_history = []                     # [(оригинал, перевод)] последних реплик субтитров


def _history_context():
    if not dialogue_history:
        return ""
    lines = "\n".join(f"EN: {src.replace(chr(10), ' / ')}\nRU: {tr.replace(chr(10), ' / ')}"
                      for src, tr in dialogue_history[-config.HISTORY_LINES:])
    return "Previous lines of this conversation (context only, do NOT translate them again):\n" + lines


def ask_ocr_ai(name, img, prompt):
    """OCR на ПК + перевод нейросетью по тексту."""
    base = OCR_AI[name]
    t0 = time.time()
    lines = ocr.ocr_lines(img)
    t_ocr = time.time() - t0
    from . import timeline
    timeline.mark("ocr", t_ocr)
    if not lines:
        return "НЕТ_ТЕКСТА"
    src = "\n".join(lines)
    history._last_src[threading.get_ident()] = src
    is_answers = prompt is not None and prompt.startswith("Screenshot of the player's dialogue reply options")
    is_tooltip = prompt is not None and prompt.startswith("Screenshot of a tooltip")
    if config.SHOW_OCR_IN_LOG:
        core.log(f"OCR прочитал: {src.replace(chr(10), ' / ')[:150]}")
    kind = "tip" if is_tooltip else "answers" if is_answers else "subs"
    hint = "" if (is_tooltip or is_answers) else voices.gender_hint(src)
    gl = glossary.glossary_prompt(src)
    key = tcache.make_key(kind, src, hint + gl)   # другой пол говорящего или словарь — другой перевод
    cached = tcache.get(key)
    if cached:
        if kind == "subs":
            dialogue_history.append((src, cached))
            del dialogue_history[:-config.HISTORY_LINES]
        core.stats["last"] = f"{time.strftime('%H:%M:%S')} · OCR {t_ocr:.2f} с + перевод из кэша (0 запросов)"
        core.events.put(("panel", None))
        timeline.mark("tr", 0, "кэш")
        return cached
    if is_tooltip:   # подсказка — без истории диалога
        text_prompt = config.TEXT_TOOLTIP_PROMPT.replace("{context}", gl).replace("{text}", src)
    else:
        tpl = config.TEXT_ANSWERS_PROMPT if is_answers else config.TEXT_PROMPT
        text_prompt = tpl.replace("{context}", _history_context() + gl + hint).replace("{text}", src)
    t_tr = time.time()
    if base == "claude":
        out = llm.ask_claude(None, text_prompt)
    elif base in llm.OPENAI_COMPAT:
        out = llm.ask_openai_compat(base, None, text_prompt)
    else:
        out = llm.ask_gemini(None, text_prompt)
    timeline.mark("tr", time.time() - t_tr, provider_title(name))
    out = (out or "").strip()
    if out and "НЕТ_ТЕКСТА" not in out:
        try:
            tcache.put(key, clean_translation(out), "ai")   # в кэш — только настоящий перевод на русский
        except core.ApiError:
            pass
        if not is_answers and not is_tooltip:
            dialogue_history.append((src, out))
            del dialogue_history[:-config.HISTORY_LINES]
    core.stats["last"] = f"OCR {t_ocr:.2f} с + " + core.stats["last"]
    core.events.put(("panel", None))
    return out


def provider_title(name):
    try:
        from . import ui_panel
        return ui_panel.PROVIDER_NAMES.get(name, name)
    except Exception:
        return name


def ask_text(prompt):
    """Короткий текстовый вопрос нейросети из вашей цепочки переводчиков (например, пол персонажа).
    None — в цепочке нет нейросетей (только Google/Microsoft) или все на паузе."""
    from . import editor
    if editor.ready():
        try:
            return editor._ask(prompt)          # нейросеть ИИ-редактора
        except Exception:
            pass
    for name in provider_chain():
        base = OCR_AI.get(name, name)
        if (base not in ("groq", "gemini", "claude", "mistral") and base not in llm.OPENAI_COMPAT) or \
                llm.provider_cooldown.get(name, 0) > time.time():
            continue
        try:
            if base == "claude":
                return llm.ask_claude(None, prompt)
            if base in llm.OPENAI_COMPAT:
                return llm.ask_openai_compat(base, None, prompt)
            return llm.ask_gemini(None, prompt)
        except Exception:
            continue
    return None


def ask_character(prompt):
    """Вопрос о новом персонаже (пол, характер голоса) — дело ИИ-редактора. Выключен — None: тогда пол и
    характер берутся только из имени, титула и описания игры, другие нейросети без спроса не вызываются."""
    from . import editor
    if not editor.ready():
        return None
    try:
        return editor._ask(prompt)
    except Exception:
        return None


voices.ask_ai = ask_character


def translate_short(src):
    """Короткая надпись (имя НПС, табличка, вывеска, кнопка) → перевод. Кэш, затем нейросеть, затем Google."""
    src = " ".join(src.split())
    gl = glossary.glossary_prompt(src)
    key = tcache.make_key("word", src, gl)
    cached = tcache.get(key)
    if cached:
        return cached
    prompt = (f"Translate this short label from the MMORPG ArcheAge Chronicles (an NPC name, sign, place, "
              f"item or button) into {config.TARGET_LANG_EN}. Names of people: transliterate. "
              f"Reply with the translation only, no quotes, no explanations.{gl}\n\n{src}")
    out = None
    try:
        out = ask_text(prompt)
        out = out.strip().splitlines()[0].strip() if out and out.strip() else None
        for a, b in (('"', '"'), ("«", "»"), ("'", "'")):
            if out and len(out) > 2 and out[0] == a and out[-1] == b:
                out = out[1:-1].strip()       # убираем кавычки вокруг всего ответа, но не внутри
        out = clean_translation(out) if out else None
        quality = "ai"
    except Exception:
        out = None
    if not out:
        quality = "mt"
        try:
            out = mt._mt_google(glossary.glossary_apply_source(src)).strip()
        except Exception as e:
            raise core.ApiError(f"не удалось перевести: {e}")
    tcache.put(key, out, quality)
    return out


def _ask(name, img_b64, prompt):
    if name in OCR_AI:
        return ask_ocr_ai(name, img_b64, prompt)
    if name in ("google", "microsoft", "deepl", "offline"):
        return mt.ask_ocr_mt(name, img_b64, prompt)
    if name == "ollama":
        return llm.ask_ollama(img_b64, prompt)
    if name == "claude":
        return llm.ask_claude(img_b64, prompt)
    if name in llm.OPENAI_COMPAT:
        return llm.ask_openai_compat(name, img_b64, prompt)
    return llm.ask_gemini(img_b64, prompt)


MT_PROVIDERS = ("google", "microsoft", "deepl", "offline")


def clean_translation(text, strict=True):
    """Убираем водяной знак Windows и повторы; проверяем, что это действительно перевод."""
    lines, seen = [], set()
    for line in text.splitlines():
        low = line.strip().lower()
        if any(w in low for w in config.WATERMARK_WORDS):
            continue
        key = low.lstrip("0123456789.-) ")
        if key and key in seen:
            continue  # повтор строки — модель зациклилась
        if key:
            seen.add(key)
        lines.append(line.rstrip())
    text = "\n".join(lines).strip()
    # проверка: перевод на русский должен быть в основном кириллицей (имена в скобках — не в счёт)
    # (только для нейросетей: машинный переводчик честно оставляет имена и непереводимое латиницей)
    if strict and config.TARGET_LANG == "русский" and text and "НЕТ_ТЕКСТА" not in text:
        plain = re.sub(r"\([^)]*\)", "", text)
        cyr = sum(1 for ch in plain if "а" <= ch.lower() <= "я" or ch.lower() == "ё")
        lat = sum(1 for ch in plain if "a" <= ch.lower() <= "z")
        if cyr + lat > 10 and cyr < 0.5 * (cyr + lat):
            raise core.ApiError("модель не перевела текст (ответ не на русском)")
    return text


def subs_text(img, prompt=None):
    """Субтитры: перевод — или, в режиме «Только озвучка», текст с экрана как есть."""
    if config.VOICE_ONLY:
        try:
            return voice_only_text(img)
        except core.ApiError as e:
            return None, str(e)
    return safe_translate(img, prompt)


def voice_only_text(img):
    """«Только озвучка»: текст субтитров с экрана как есть, без перевода."""
    from . import ocr
    history._last_src.pop(threading.get_ident(), None)
    t0 = time.time()
    lines = ocr.ocr_lines(img)
    if not lines:
        return None, None
    text = re.sub(r"[ \t]+/[ \t]+", "\n", "\n".join(lines))
    history._last_src[threading.get_ident()] = text
    from . import timeline
    timeline.mark("ocr", time.time() - t0)
    core.stats["last"] = f"{time.strftime('%H:%M:%S')} · OCR {time.time() - t0:.2f} с · только озвучка, без перевода"
    core.events.put(("panel", None))
    if config.SHOW_OCR_IN_LOG:
        core.log(f"OCR прочитал: {text.replace(chr(10), ' / ')[:150]}")
    if config.VOICE_ONLY_LANG == "ru":
        # русский текст: ИИ-редактор (если включён) готовит озвучку — кто говорит, пол, ударения, настроение
        try:
            from . import editor
            better = editor.improve(text, text, "subs")
            if better:
                text = better
        except Exception:
            pass
    return text, None


def safe_translate(img, prompt=None):
    """Пробует основной переводчик, при лимите/сбое — запасные.
    Возвращает (текст или None если текста нет, сообщение об ошибке или None)."""
    history._last_src.pop(threading.get_ident(), None)
    img_b64 = capture.encode(img)
    prompt = prompt or config.PROMPT
    if prompt.startswith(("Screenshot from the MMORPG", "Screenshot of the player's", "Screenshot of a tooltip")):
        prompt = prompt + glossary.glossary_prompt()   # для перевода по картинке — весь словарь
    chain = provider_chain()
    if not chain:
        return None, "Нет ни одного ключа: впишите ключ хотя бы одного переводчика в файле aac/config.py или через setx."
    errors = []
    all_rate = True
    for name in chain:
        if llm.provider_cooldown.get(name, 0) > time.time():
            continue  # отдыхает после лимита
        try:
            text = _ask(name, img if (name in ("ollama",) + OCR_BASED or name in llm.OPENAI_COMPAT) else img_b64,
                        prompt)
            text = clean_translation(text, strict=name not in MT_PROVIDERS) if text else text
            if not text or "НЕТ_ТЕКСТА" in text:
                return None, None
            text = re.sub(r"[ \t]+/[ \t]+", "\n", text)   # «Имя / Реплика» из истории диалога — это перенос строки
            if name not in MT_PROVIDERS and not prompt.startswith("Screenshot of a tooltip"):
                # переводила нейросеть — ИИ-редактор всё равно проверяет род, ударения и готовит озвучку
                from . import editor
                is_ans = prompt.startswith("Screenshot of the player's dialogue reply options")
                src = history._last_src.get(threading.get_ident(), "")
                better = editor.improve(src, text, "answers" if is_ans else "subs",
                                        on_late=lambda txt, d=text: core.events.put(("text_improve", (d, txt))))
                if better:
                    text = better
            return text, None
        except core.RateLimited as e:
            pause = config.PROVIDER_COOLDOWN.get(name, 60)
            llm.provider_cooldown[name] = time.time() + pause
            err = f"лимит запросов, пауза {pause} с" + (f" [{e.detail}]" if e.detail else "")
        except core.ApiError as e:
            err, all_rate = str(e), False
        except requests.exceptions.Timeout:
            all_rate = False
            err = (f"Ollama не ответила за {config.OLLAMA_TIMEOUT} с — видеокарта не справляется" if name == "ollama"
                   else f"не ответил за {config.REQUEST_TIMEOUT} с")
        except requests.exceptions.ConnectionError as e:
            print(e)
            all_rate = False
            err = ("Ollama не запущена — запустите приложение Ollama" if name == "ollama"
                   else "нет соединения (интернет / VPN)")
        except Exception as e:
            all_rate = False
            err = f"ошибка: {e!r}"
        errors.append(f"{name}: {err}")
        if name != chain[-1]:
            core.log(f"{name}: {err} — пробую запасной переводчик", "warn")
    core.stats["errors"] += 1
    if not errors:
        active = [t for t in llm.provider_cooldown.values() if t > time.time()] or [time.time()]
        wait = int(min(active) - time.time()) + 1
        return None, f"Все переводчики на паузе после лимита. Ближайший освободится через {wait} с."
    if all_rate and len(errors) == 1:
        core.log(errors[0], "warn")  # покажем, что именно ответил сервис
        return None, "rate"
    return None, "; ".join(errors)
