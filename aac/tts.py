"""Озвучка перевода субтитров.

Два движка:
  * neural  — нейроголоса Microsoft (как «Читать вслух» в Edge): живые, приятные, нужен интернет,
              пакет edge-tts; звук играется через встроенный в Windows MCI (без лишних библиотек);
  * silero  — офлайн-нейроголоса Silero (tts_silero.py): быстро, без интернета, нужен PyTorch;
  * windows — встроенный синтезатор Windows (System.Speech), работает без интернета.
Если нейроголос недоступен, реплика читается голосом Windows.
"""
import asyncio
import base64
import ctypes
import os
import queue
import tempfile
import re
import subprocess
import sys
import threading
import time

from . import config, core, tts_eleven, tts_gemini, tts_openai, tts_silero, voices

# PowerShell-процесс, который держит синтезатор речи и читает команды построчно: «команда<TAB>текст».
_PS_SCRIPT = r"""
$ErrorActionPreference = 'SilentlyContinue'
[Console]::InputEncoding = [Text.Encoding]::UTF8
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
$s.SetOutputToDefaultAudioDevice()
[Console]::Out.WriteLine('ready')
while (($line = [Console]::In.ReadLine()) -ne $null) {
    $p = $line.Split("`t", 2)
    $cmd = $p[0]; $arg = if ($p.Length -gt 1) { $p[1] } else { '' }
    switch ($cmd) {
        'say'   { $s.SpeakAsyncCancelAll(); [void]$s.SpeakAsync($arg) }
        'add'   { [void]$s.SpeakAsync($arg) }
        'stop'  { $s.SpeakAsyncCancelAll() }
        'rate'  { $s.Rate = [int]$arg }
        'vol'   { $s.Volume = [int]$arg }
        'voice' { try { $s.SelectVoice($arg) } catch {} }
        'list'  {
            foreach ($v in $s.GetInstalledVoices()) {
                if ($v.Enabled) { [Console]::Out.WriteLine('voice' + "`t" + $v.VoiceInfo.Name + "`t" + $v.VoiceInfo.Culture.Name) }
            }
            [Console]::Out.WriteLine('end')
        }
    }
}
"""

_proc = None
_lock = threading.Lock()
_voices = []
_voices_ready = threading.Event()
_ready = threading.Event()
_failed = False


def available():
    return sys.platform == "win32" and not _failed


def _reader(proc):
    """Читает ответы PowerShell (список голосов)."""
    buf = []
    for raw in proc.stdout:
        line = raw.decode("utf-8", "replace").strip()
        if line == "ready":
            _ready.set()
        elif line.startswith("voice\t"):
            _, name, lang = (line.split("\t") + ["", ""])[:3]
            buf.append((name, lang))
        elif line == "end":
            _voices[:] = buf
            buf = []
            _voices_ready.set()


def _start():
    """Запускает синтезатор (один раз)."""
    global _proc, _failed
    if _proc is not None and _proc.poll() is None:
        return True
    if not available():
        return False
    try:
        encoded = base64.b64encode(_PS_SCRIPT.encode("utf-16-le")).decode()  # без проблем с кавычками
        _proc = subprocess.Popen(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception as e:
        _failed = True
        core.log(f"Озвучка недоступна: {e}", "error")
        return False
    threading.Thread(target=_reader, args=(_proc,), daemon=True).start()
    _ready.clear()

    def watchdog(proc=_proc):
        # если синтезатор Windows не ответил — сообщаем в журнал
        if not _ready.wait(10):
            code = proc.poll()
            core.log("Озвучка не запустилась: синтезатор речи Windows не ответил"
                     + (f" (код {code})" if code is not None else "") +
                     ". Проверьте, что PowerShell не заблокирован антивирусом.", "error")
        else:
            core.log("Озвучка готова", "ok")
    threading.Thread(target=watchdog, daemon=True).start()
    _send("rate", config.TTS_RATE)
    _send("vol", config.TTS_VOLUME)
    if config.TTS_VOICE:
        _send("voice", config.TTS_VOICE)
    return True


_out_q = queue.Queue()
_writer = {"t": None}


def _writer_loop():
    """Пишем команды озвучке Windows в отдельном потоке: если она подвиснет, окна программы не зависнут."""
    while True:
        line = _out_q.get()
        p = _proc
        if p is None or p.poll() is not None:
            continue
        try:
            p.stdin.write(line)
            p.stdin.flush()
        except Exception:
            pass


def _send(cmd, arg=""):
    if _proc is None or _proc.poll() is not None:
        return
    text = str(arg).replace("\t", " ").replace("\r", " ").replace("\n", ". ")
    if _writer["t"] is None:
        _writer["t"] = threading.Thread(target=_writer_loop, daemon=True)
        _writer["t"].start()
    _out_q.put(f"{cmd}\t{text}\n".encode("utf-8"))


_NAME_PREFIX = re.compile(r"^[A-ZА-ЯЁ][^\s:.!?…,]{0,24}(?:\s+[A-ZА-ЯЁ][^\s:.!?…,]{0,24}){0,2}\s*[:：]\s*(\S.*)$")


def _sounds_like(ru, en):
    """«Итан» похоже на «Ethan»? Сравниваем с грубой русской записью английского имени."""
    import difflib
    def norm(t):
        return re.sub(r"[^а-яё]", "", t.lower()).replace("ё", "е")
    a = norm(ru)
    b = norm(tts_silero.translit(en))
    if not a or not b:
        return False
    if difflib.SequenceMatcher(None, a, b).ratio() >= 0.6 or (len(a) >= 3 and a[:3] == b[:3]):
        return True
    # имя с должностью: «Архивариус Ротильд» ↔ «Archivist Rotild» — хватит совпадения самого имени
    ru_words = [norm(w) for w in ru.split() if len(norm(w)) >= 4]
    en_words = [norm(tts_silero.translit(w)) for w in en.split() if len(w) >= 4]
    return any(difflib.SequenceMatcher(None, x, y).ratio() >= 0.7 for x in ru_words for y in en_words)


def _strip_name_line(text, orig):
    """В оригинале первая строка — имя («Джиеллини», «Gianellini»), а перевод начинается с того же имени
    (иногда без переноса строки или с «+» ударения) — отрезаем его."""
    ol = [ln.strip() for ln in (orig or "").replace(" / ", "\n").splitlines() if ln.strip()]
    if len(ol) < 2:
        return text
    name = ol[0]
    if len(name.split()) > 3 or len(name) > 30 or re.search(r"[.!?…,:;]", name):
        return text
    plain = text.replace("+", "")
    k = len(name.split())
    words = plain.split()
    if len(words) <= k:
        return text
    head = " ".join(words[:k]).rstrip(":：—–-,.")
    same = head.lower() == name.lower() or (re.search(r"[a-z]", name.lower()) and _sounds_like(head, name))
    if not same:
        return text
    # вырезаем столько же слов из исходного текста (с «+»), плюс разделитель после имени
    m = re.match(r"\s*" + r"\s+".join([r"\S+"] * k) + r"\s*[:：—–\-,.]?\s*", text)
    rest = text[m.end():] if m else text
    return rest if sum(ch.isalpha() for ch in rest) >= 3 else text


def _strip_speaker(text, orig):
    """Имя говорящего осталось в начале перевода («Итан Аренда…», «Итан — Аренда…», «Ethan: …»)?
    Берём имя из оригинала (первая строка «Ethan»), смотрим, как его уже переводили, и отрезаем."""
    try:
        sp = voices.speaker("", orig)
    except Exception:
        sp = None
    if not sp:
        return text
    key, en, _ = sp
    names = [en]
    c = dict(voices.all_chars()).get(key)
    if c and c.get("ru"):
        names.append(c["ru"])
    for name in sorted({n for n in names if n}, key=len, reverse=True):
        m = re.match(r"\s*" + re.escape(name) + r"\s*(?:[:：—–\-/,.]\s*|\s+(?=[A-ZА-ЯЁ«\"„]))", text, re.I)
        if m and len(text) - m.end() >= 4:
            return text[m.end():]
    # имя ещё не знаем по-русски: в оригинале имя из N слов, а перевод начинается с N слов с заглавной
    # и дальше снова заглавная буква — значит, это «Имя Реплика…»
    k = len(en.split())
    m = re.match(r"\s*((?:[A-ZА-ЯЁ][\w'’-]*\s+){%d})?" % 0 + r"\s*([A-ZА-ЯЁ][\w'’-]*(?:\s+[A-ZА-ЯЁ][\w'’-]*){%d})\s*[:：—–]\s*(\S.*)$" % (k - 1),
                 text)
    if m and len(m.group(2)) <= 25 and _sounds_like(m.group(2), en):
        return m.group(3)                      # «Итан — Аренда…», «Итан: …»
    words = text.split()
    if len(words) > k and all(w[:1].isupper() for w in words[:k + 1]) and not re.search(r"[.!?,:]", " ".join(words[:k])):
        guess = " ".join(words[:k])
        if len(guess) <= 25 and _sounds_like(guess, en):
            return " ".join(words[k:])
    return text


def speech_text(translation, orig=None):
    """Что читать вслух: без имени говорящего (если не включено), без служебных значков."""
    # « / » — так строки склеены в журнале и в истории диалога; нейросеть иногда отвечает так же
    translation = re.sub(r"\s+/\s+", "\n", translation)
    translation = re.sub(r"[ \t]+/[ \t]+", "\n", translation)    # «Имя / Реплика» — так склеены строки субтитра
    lines = [ln.strip() for ln in translation.splitlines() if ln.strip()]
    if not config.TTS_READ_NAME and len(lines) > 1:
        first = lines[0]
        # первая строка — имя говорящего: короткая и без знаков конца предложения
        if len(first.split()) <= 3 and not re.search(r"[.!?…:,]", first):
            lines = lines[1:]
    if not config.TTS_READ_NAME and lines:
        # «Полдат: За твоё здоровье!» — имя через двоеточие в той же строке
        m = _NAME_PREFIX.match(lines[0])
        if m:
            lines[0] = m.group(1)
    # строка кончилась точкой/вопросом, а дальше новая — это новый абзац (перед ним озвучка делает паузу);
    # иначе это просто перенос длинной строки
    text = ""
    for ln in lines:
        text += ("\n" if text and re.search(r"[.!?…»\"]$", text) else (" " if text else "")) + ln
    if not config.TTS_READ_NAME and orig and len(lines) >= 1:
        text = _strip_speaker(text, orig)
        text = _strip_name_line(text, orig)
    text = re.sub(r"\s*\([^)]*\)", "", text)          # «Клинок (Dawn Blade)» → «Клинок»
    return re.sub(r"[⏳❌✅📜💬]", "", text).strip()


def speak_subtitle(translation, seen=None, orig=None):
    """Озвучить перевод субтитров (голосом персонажа, если включено «разные голоса»)."""
    if not config.TTS_ENABLED or not translation:
        return
    if config.SKIP_SYSTEM and orig and voices.is_system(orig):
        return  # системное сообщение игры — не озвучиваем
    text = speech_text(translation, orig)
    if sum(ch.isalpha() for ch in text) < 4:
        return  # обрывки и одиночные слова интерфейса не читаем
    info = None
    try:
        from . import editor
        info = editor.speech_for(translation)
        if info and info.get("voice"):
            text = _with_mood(speech_text(info["voice"], _with_speaker(info, orig)), info.get("mood"))   # имя — по настройке
        text = editor.apply_stress(text)
    except Exception:
        info = None
    vp = key = None
    try:
        if info and info.get("speaker") and not voices.speaker(translation, orig):
            orig = f"{info['speaker']}\n{orig or translation}"      # редактор понял, кто говорит
        key = voices.note_line(translation, orig)
        if key:
            _line_chars[_line_key(translation)] = key
            while len(_line_chars) > 100:
                _line_chars.pop(next(iter(_line_chars)))
        if info and key:
            voices.set_ai_gender(key, info.get("gender"))
            voices.set_traits(key, info.get("type"), info.get("address"))
        if config.TTS_PER_CHARACTER:
            vp = voices.voice_for(key)
            if vp is None and info:            # говорящий без имени — пол и характер подсказал ИИ-редактор
                vp = voices.line_voice(info.get("gender"), info.get("type"))
                if vp and vp[0] is None:
                    vp = None
    except Exception as e:
        core.log(f"Голоса персонажей: {e}", "error")
    if config.TTS_ENGINE in voices.EXPRESSIVE:
        vp = _gemini_vp(key, vp, info)
    if core.test_scene:
        _note_voice(key, vp, info)
    _key_box["key"] = _line_key(translation)
    try:
        _say(text, seen, vp)
    finally:
        _key_box["key"] = None


last_voice = None      # для «Тестовой сцены»: кто и каким голосом озвучен последним


def _gemini_vp(key, vp, info):
    """«Играющие» голоса (Gemini TTS, ElevenLabs): (голос, 0, режиссура) — кто говорит и как."""
    eng = config.TTS_ENGINE if config.TTS_ENGINE in voices.EXPRESSIVE else "gemini"
    mod = voices.expr(eng)
    c = {}
    if key:
        try:
            with voices._lock:
                voices._load()
                c = dict(voices._data["chars"].get(key) or {})
        except Exception:
            c = {}
    g = voices.gender(c) if c else (info or {}).get("gender", "")
    kind = c.get("type") or (info or {}).get("type", "")
    kind = "" if kind == "adult" or not config.TTS_TYPE_ON else kind
    narrator = not key and not (info or {}).get("speaker") and not (info or {}).get("gender")
    if not config.TTS_PER_CHARACTER:
        voice = None                               # «один голос для всех» — основной голос, но играет роль
    elif vp and vp[0]:
        voice = vp[0]
    else:
        voice = None if narrator else (voices.line_voice(g, kind, eng) or (None,))[0]
    style = mod.style_for(g, kind, (info or {}).get("mood", ""), narrator=narrator)
    return (voice or mod.main_voice(), 0, style)


def _note_voice(key, vp, info):
    """Описание голоса последней реплики: «Lyra · женский · молодая · голос Ксения, выше»."""
    global last_voice
    try:
        c = {}
        if key:
            with voices._lock:
                voices._load()
                c = dict(voices._data["chars"].get(key) or {})
        g = voices.gender(c) if c else (info or {}).get("gender", "")
        kind = c.get("type") or (info or {}).get("type", "")
        eng = config.TTS_ENGINE
        pool = (dict(tts_silero.VOICES) if eng == "silero" else dict(NEURAL_VOICES) if eng == "neural"
                else dict(tts_gemini.VOICES) if eng == "gemini" else dict(tts_eleven.voice_list()) if eng == "eleven"
                else dict(tts_openai.VOICES) if eng == "openai" else {})
        if vp and vp[0]:
            vname = pool.get(vp[0], vp[0]).split(" — ")[0]
        else:
            vname = "основной голос"
        shift = (vp[1] if vp else 0) or 0
        parts = [c.get("ru") or c.get("en") or "без имени",
                 {"m": "мужской", "f": "женский"}.get(g, "пол не понят"),
                 (voices.TYPE_NAMES.get(kind, kind) + (f" ({c['type_src']})" if c.get("type_src") else "")) if kind
                 else ("характер: обычный" if key else ""),
                 f"голос {vname}" + (" · ниже" if shift < 0 else " · выше" if shift > 0 else "")]
        if eng in ("gemini", "openai") and vp and len(vp) > 2:
            parts.append(("Gemini" if eng == "gemini" else "OpenAI") + ": «" + vp[2].split(" as ", 1)[-1] + "»")
        if eng == "eleven" and vp and len(vp) > 2 and vp[2]:
            parts.append("ElevenLabs: " + vp[2])
        fb = getattr(tts_silero, "fallback", None)
        if eng == "silero" and vp and vp[0] and tts_silero.is_cis(vp[0]) and fb:
            parts.append(f"доп. голос не работает — звучит {tts_silero.voice_name(fb['base'])}")
        last_voice = {"t": time.time(), "desc": " · ".join(p for p in parts if p)}
    except Exception as e:
        last_voice = {"t": time.time(), "desc": f"голос: {e}"}


_line_chars = {}       # реплика → персонаж, которого озвучка в ней узнала (для поздних подсказок редактора)


def char_of_line(translation):
    return _line_chars.get(_line_key(translation)) if translation else None


def _line_key(translation):
    try:
        from . import editor
        return editor._norm(translation)
    except Exception:
        return None


def _with_speaker(info, orig):
    """Оригинал для вырезания имени: если редактор понял, кто говорит, а в оригинале имени нет — добавим его."""
    sp = (info or {}).get("speaker") or ""
    if sp and sp.lower() not in (orig or "").lower()[:len(sp) + 5]:
        return f"{sp}\n{orig or ''}"
    return orig


def _prepare(info, orig=None):
    from . import editor
    return editor.apply_stress(_with_mood(speech_text(info["voice"], _with_speaker(info, orig)), info.get("mood")))


def upgrade(translation, info, orig=None):
    """ИИ-редактор ответил, когда реплика уже читается черновиком: ещё не прозвучавшие фразы — его вариантом."""
    if not config.TTS_ENABLED or not info or not info.get("voice") or not engine_ready():
        return
    _neural.upgrade(_line_key(translation), _prepare(info, orig))


def _with_mood(text, mood):
    """Настроение от редактора → знаки, по которым голос меняет интонацию (см. mood_of)."""
    t = text.rstrip()
    if not t:
        return t
    if mood == "shout" and not t.endswith(("!", "?!", "!?")):
        t = t.rstrip(".…") + "!"
    elif mood in ("whisper", "sad") and t.endswith("."):
        t = t[:-1] + "…"
    elif mood == "question" and t.endswith("."):
        t = t[:-1] + "?"
    return t


_key_box = {"key": None}     # какая реплика сейчас уходит в озвучку (для подмены вариантом редактора)


def _say(text, seen=None, voice_pitch=None, key=None):
    """Прочитать текст выбранным движком. voice_pitch — (голос, сдвиг высоты) персонажа или None."""
    if not text:
        return
    if engine_ready():
        _neural.say(text, seen, voice_pitch, key or _key_box["key"])
    else:
        _windows_queue(text.replace("+", ""))


def _windows_say(text):
    if _start():
        _send("say", text)


def _windows_queue(text):
    if _start():
        _send("add" if config.TTS_FINISH_LINE else "say", text)


def speaking():
    """Звучит ли (или готовится) сейчас реплика — для «Тестовой сцены», чтобы ждать конца озвучки."""
    try:
        return bool(getattr(_neural, "active", False)) or not _neural.q.empty()
    except Exception:
        return False


def stop():
    _neural.stop()
    _send("stop")


def apply_settings():
    """Голос, скорость и громкость из настроек — сразу в синтезатор."""
    if _proc is None:
        return
    _send("rate", config.TTS_RATE)
    _send("vol", config.TTS_VOLUME)
    if config.TTS_VOICE:
        _send("voice", config.TTS_VOICE)


def list_voices(timeout=5):
    """[(имя, язык)] установленных голосов Windows."""
    if not _start():
        return []
    _voices_ready.clear()
    _send("list")
    _voices_ready.wait(timeout)
    return list(_voices)


def toggle():
    """Горячая клавиша: озвучка вкл/выкл."""
    config.TTS_ENABLED = not config.TTS_ENABLED
    core.save_settings(tts_enabled=config.TTS_ENABLED)
    if config.TTS_ENABLED:
        core.log("Озвучка субтитров включена", "ok")
        if not engine_ready():
            _start()
        else:
            warm()
    else:
        stop()
        core.log("Озвучка субтитров выключена")
    core.events.put(("tts_changed", None))


def say_test(voice_pitch=None, text=None):
    """Кнопка «Проверить голос» в настройках (и ▶ у персонажа)."""
    _say(text or "Проверка голоса. Так будет звучать перевод субтитров.", None, voice_pitch)


def shutdown():
    global _proc
    try:
        from . import duck
        duck.restore_now()          # игра была приглушена — вернуть громкость перед выходом
    except Exception:
        pass
    _neural.quit()
    if _proc is not None:
        try:
            _send("stop")
            _proc.stdin.close()
            _proc.wait(timeout=2)
        except Exception:
            try:
                _proc.kill()
            except Exception:
                pass
        _proc = None


# небольшой запас: если игра шлёт одну и ту же реплику подряд, не читаем её повторно
_last = {"text": None, "t": 0.0}


def speak_text(translation):
    """Прочитать вслух переведённый текст (обведённая область): голосом «без имени», целиком."""
    text = re.sub(r"\s*\([^)]*\)", "", translation or "")          # «Клинок (Dawn Blade)» → «Клинок»
    text = re.sub(r"[⏳❌✅📜💬🔎]", "", text)
    text = " ".join(ln.strip() for ln in text.splitlines() if ln.strip())
    if sum(ch.isalpha() for ch in text) < 2:
        return
    stop()
    _say(text)


def repeat_line(translation, orig=None):
    """«Повторить реплику»: прервать то, что звучит, и прочитать заново голосом этого персонажа.
    Читает, даже если озвучка субтитров выключена — вы сами попросили."""
    stop()
    text = speech_text(translation, orig)
    if sum(ch.isalpha() for ch in text) < 2:
        return
    vp = None
    if config.TTS_PER_CHARACTER:
        try:
            sp = voices.speaker(translation, orig)
            if sp:
                vp = voices.voice_for(sp[0])
        except Exception as e:
            print("repeat voice:", e)
    _last.update(text=translation, t=time.time())
    _say(text, None, vp)


def _growth(prev, new):
    """Как новая реплика связана с прошлой: "same" — та же (перечитана, буквы чуть иначе), "grew" — та же,
    но дописалась (текст в игре появляется постепенно), None — другая реплика."""
    import difflib
    from . import editor
    a, b = editor._norm(prev), editor._norm(new)
    if len(a) < 6 or len(b) < 6:
        return None
    if len(b) <= len(a) * 1.12:
        head = a[:len(b)] if len(b) < len(a) else a
        if difflib.SequenceMatcher(None, head, b[:len(head)]).ratio() >= 0.78:
            return "same"
        return None
    if difflib.SequenceMatcher(None, a, b[:len(a)]).ratio() >= 0.72:
        return "grew"
    return None


def _tail(prev, new):
    """Что в дописавшейся реплике новое: фразы, которых в прошлом варианте не было."""
    import difflib
    from . import editor
    a = editor._norm(prev)
    lines = [ln for ln in (new or "").splitlines() if ln.strip()]
    body = " ".join(lines[1:]) if len(lines) > 1 and voices.speaker(new, new) else " ".join(lines)
    out = []
    for s in [p for p in re.split(r"(?<=[.!?…])\s+", body) if p.strip()]:
        ns = editor._norm(s)
        m = difflib.SequenceMatcher(None, ns, a).find_longest_match(0, len(ns), 0, len(a))
        if out or m.size < 0.7 * len(ns):
            out.append(s)
    return " ".join(out)


def _speech_only(translation, orig):
    """Текст для озвучки реплики (без выбора голоса) — как в speak_subtitle."""
    text = speech_text(translation, orig)
    try:
        from . import editor
        info = editor.speech_for(translation)
        if info and info.get("voice"):
            text = _with_mood(speech_text(info["voice"], _with_speaker(info, orig)), info.get("mood"))
        text = editor.apply_stress(text)
    except Exception:
        pass
    return text


def speak_subtitle_once(translation, seen=None, orig=None):
    """Озвучить реплику один раз. Текст в игре часто появляется постепенно (по буквам, по словам) —
    программа читает его несколько раз, и каждый раз он длиннее. Это одна реплика: не начинаем её
    заново, а дочитываем — недозвучавшие фразы заменяются полным текстом, а если всё уже прозвучало,
    читается только новое."""
    now = time.time()
    prev = _last["text"]
    if translation == prev and now - _last["t"] < 30:
        return
    rel = _growth(prev, translation) if prev and now - _last["t"] < 20 else None
    if rel == "same":
        _last["t"] = now
        if len(translation) > len(prev):
            _last["text"] = translation
        return
    if rel == "grew" and config.TTS_ENABLED:
        _last.update(text=translation, t=now)
        if engine_ready() and not _neural.q.empty():
            # прошлый вариант ещё не начал звучать (ждёт в очереди) — просто ставим полный вместо него
            _last["key"] = _line_key(translation)
            speak_subtitle(translation, seen, orig)
            return
        if engine_ready() and getattr(_neural, "active", False) and _last.get("key"):
            _neural.upgrade(_last["key"], _speech_only(translation, orig), grow=True)
            return
        tail = _tail(prev, translation)
        if tail and sum(ch.isalpha() for ch in tail) >= 4:
            _last["key"] = _line_key(tail)
            speak_subtitle(tail, seen, orig)
        return
    _last.update(text=translation, t=now, key=_line_key(translation))
    speak_subtitle(translation, seen, orig)


# ============================ нейроголоса ============================

# (id голоса, подпись в настройках). Русские — родные; «многоязычные» говорят по-русски с лёгким акцентом.
NEURAL_VOICES = [
    ("ru-RU-SvetlanaNeural", "Светлана — женский, русский"),
    ("ru-RU-DmitryNeural", "Дмитрий — мужской, русский"),
    ("en-US-AvaMultilingualNeural", "Ava — женский, многоязычный"),
    ("en-US-EmmaMultilingualNeural", "Emma — женский, многоязычный"),
    ("fr-FR-VivienneMultilingualNeural", "Vivienne — женский, многоязычный"),
    ("de-DE-SeraphinaMultilingualNeural", "Seraphina — женский, многоязычный"),
    ("en-US-AndrewMultilingualNeural", "Andrew — мужской, многоязычный"),
    ("en-US-BrianMultilingualNeural", "Brian — мужской, многоязычный"),
    ("fr-FR-RemyMultilingualNeural", "Remy — мужской, многоязычный"),
    ("de-DE-FlorianMultilingualNeural", "Florian — мужской, многоязычный"),
]


def neural_label(voice_id):
    for vid, label in NEURAL_VOICES:
        if vid == voice_id:
            return label
    return voice_id


def neural_id(label):
    for vid, lab in NEURAL_VOICES:
        if lab == label:
            return vid
    return label


_edge = {"mod": None, "checked": False}


def neural_available():
    """Есть ли пакет edge-tts (нейроголоса)."""
    if not _edge["checked"]:
        _edge["checked"] = True
        try:
            import edge_tts
            _edge["mod"] = edge_tts
        except Exception:
            core.log("Нейроголоса не установлены (нет пакета edge-tts) — читаю голосом Windows. "
                     "Запустите install.bat ещё раз.", "error")
    return _edge["mod"] is not None


_silero_warned = {"v": False}


def engine_ready():
    """Готов ли выбранный нейродвижок (иначе читаем голосом Windows)."""
    if config.TTS_ENGINE == "neural":
        return neural_available()
    if config.TTS_ENGINE == "gemini":
        if not tts_gemini.ready() and not _silero_warned.get("gemini"):
            _silero_warned["gemini"] = True
            core.log("Gemini TTS: нет ключа Gemini (Переводчики → Gemini → «добавить ключ»). Пока читаю нейроголосом "
                     "Microsoft.", "warn")
        return tts_gemini.ready() or neural_available()
    if config.TTS_ENGINE == "eleven":
        if not tts_eleven.ready() and not _silero_warned.get("eleven"):
            _silero_warned["eleven"] = True
            core.log("ElevenLabs: нет ключа (Озвучка → ElevenLabs → «Ключ»). Пока читаю нейроголосом Microsoft.",
                     "warn")
        return tts_eleven.ready() or neural_available()
    if config.TTS_ENGINE == "openai":
        if not tts_openai.ready() and not _silero_warned.get("openai"):
            _silero_warned["openai"] = True
            core.log("OpenAI TTS: нет ключа (Озвучка → OpenAI → «Ключ»). Пока читаю нейроголосом Microsoft.", "warn")
        return tts_openai.ready() or neural_available()
    if config.TTS_ENGINE == "silero":
        if tts_silero.installed():
            return True
        if not _silero_warned["v"]:
            _silero_warned["v"] = True
            core.log("Офлайн-голоса Silero не установлены — запустите install_silero.bat из папки программы. "
                     "Пока читаю голосом Windows.", "error")
    return False


def _rate_str(extra=0, pct=0):
    return f"{(int(config.TTS_RATE) + extra) * 10 + pct:+d}%"   # ползунок −5…6 → −50%…+60%


# ---------- интонация: восклицание звучит живее, «…» — медленнее, вопрос — чуть выше ----------
# нейроголос: (скорость %, высота Гц, громкость %); Silero: (шаг скорости, шаг высоты)
MOOD_EDGE = {"excl": (8, 10, 15), "ask": (0, 5, 0), "pause": (-12, -4, -5)}
MOOD_SILERO = {"excl": (1, 1), "ask": (0, 0), "pause": (-2, 0)}


def mood_of(phrase):
    """Настроение фразы по знакам: excl — «!» или КРИК, ask — «?», pause — «…», "" — обычная."""
    if not config.TTS_EXPRESSIVE:
        return ""
    s = phrase.strip().rstrip("»\"')» ")
    if s.endswith("!") or s.endswith("?!") or s.endswith("!?"):
        return "excl"
    letters = [c for c in s if c.isalpha()]
    if len(letters) >= 6 and sum(c.isupper() for c in letters) > 0.8 * len(letters):
        return "excl"
    if s.endswith("?"):
        return "ask"
    if s.endswith(("…", "...")):
        return "pause"
    return ""

CATCHUP_RATE = 2   # реплика ждала в очереди — читаем её на 20% быстрее, чтобы догнать диалог


def split_chunks(text, first_max=90, max_len=220):
    """Режем реплику на фразы: первая — короткая (быстрее синтезируется и раньше зазвучит).
    Абзацы (перенос строки после точки) не склеиваются: последняя фраза абзаца помечается «\n» — после неё пауза."""
    paras = [p.strip() for p in re.split(r"\n+", text or "") if p.strip()]
    if len(paras) > 1:
        out = []
        for k, para in enumerate(paras):
            ch = _split_para(para, first_max if not out else max_len, max_len)
            if ch and k < len(paras) - 1:
                ch[-1] += "\n"
            out += ch
        return out
    return _split_para(" ".join(paras), first_max, max_len)


def _split_para(text, first_max, max_len):
    parts = [p.strip() for p in re.split(r"(?<=[.!?…])\s+", text) if p.strip()]
    if not parts:
        return []
    first = parts[0]
    if len(first) > first_max:          # длинная первая фраза — режем по запятой
        m = re.search(r"^(.{25,%d}?[,;:—])\s+(.*)$" % first_max, first)
        if m:
            parts[0:1] = [m.group(1), m.group(2)]
    chunks = [parts[0]]
    for p in parts[1:]:                 # остальное склеиваем в куски покрупнее (но с одной интонацией)
        if len(chunks) > 1 and len(chunks[-1]) + len(p) < max_len and mood_of(chunks[-1]) == mood_of(p):
            chunks[-1] += " " + p
        else:
            chunks.append(p)
    return chunks


async def _synth_async(text, path, voice, rate, pitch="+0Hz", volume="+0%"):
    edge_tts = _edge["mod"]
    com = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch, volume=volume, connect_timeout=6,
                               receive_timeout=20)
    await com.save(path)
    if not os.path.exists(path) or os.path.getsize(path) < 200:
        raise RuntimeError("сервис вернул пустой звук")
    return path


def synthesize(text, path, voice=None):
    """Нейроголос → mp3-файл (синхронно; для проверки и тестов)."""
    return asyncio.run(_synth_async(text, path, voice or config.TTS_NEURAL_VOICE, _rate_str()))


class _Mci:
    """Проигрывание mp3 встроенным в Windows MCI. Вызывается только из потока _Neural.
    Два «слота»: пока звучит одна фраза, следующая уже открыта и стартует без паузы."""

    def __init__(self):
        self.slots = {}                 # alias -> открыт ли

    def cmd(self, text):
        buf = ctypes.create_unicode_buffer(256)
        err = ctypes.windll.winmm.mciSendStringW(text, buf, 255, 0)
        return err, buf.value

    def load(self, path):
        alias = "aac_tts_a" if not self.slots.get("aac_tts_a") else "aac_tts_b"
        self.close(alias)
        err, _ = self.cmd(f'open "{path}" type mpegvideo alias {alias}')
        if err:
            raise RuntimeError(f"не удалось открыть звук (MCI {err})")
        self.slots[alias] = True
        return alias

    def play(self, alias, volume):
        self.cmd(f"setaudio {alias} volume to {max(0, min(1000, int(volume) * 10))}")
        err, _ = self.cmd(f"play {alias}")
        if err:
            raise RuntimeError(f"не удалось проиграть звук (MCI {err})")

    def busy(self, alias):
        err, mode = self.cmd(f"status {alias} mode")
        return not err and mode.lower() in ("playing", "seeking")

    def close(self, alias):
        if self.slots.get(alias):
            self.cmd(f"stop {alias}")
            self.cmd(f"close {alias}")
        self.slots[alias] = False

    def close_all(self):
        for a in list(self.slots):
            self.close(a)


def _make_player():
    return _Mci() if sys.platform == "win32" else None


# ---------- готовый звук фраз: повторы («Привет, путник», торговцы, бой) звучат сразу и без запросов ----------
CACHE_DIR = os.path.join(tempfile.gettempdir(), "aac_translator_tts", "cache")
CACHE_MAX = 3000


def _cache_key(text, faster, voice_pitch):
    import hashlib
    raw = repr((config.TTS_ENGINE, text, voice_pitch, bool(faster), config.TTS_RATE, config.TTS_SILERO_VOICE,
                config.TTS_NEURAL_VOICE, config.TTS_EXPRESSIVE, config.TTS_PUNCT_PAUSES))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _cache_get(key, base):
    if not config.TTS_CACHE:
        return None
    import shutil
    for ext in (".mp3", ".wav"):
        src = os.path.join(CACHE_DIR, key + ext)
        if os.path.exists(src) and os.path.getsize(src) > 100:
            try:
                shutil.copyfile(src, base + ext)
                return base + ext
            except Exception:
                return None
    return None


def _cache_put(key, path):
    if not config.TTS_CACHE or not path or not os.path.exists(path):
        return
    import shutil
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        shutil.copyfile(path, os.path.join(CACHE_DIR, key + os.path.splitext(path)[1]))
        _cache_put.n = getattr(_cache_put, "n", 0) + 1
        if _cache_put.n % 100 == 1:
            _cache_prune()
    except Exception:
        pass


def _cache_prune():
    try:
        files = [os.path.join(CACHE_DIR, f) for f in os.listdir(CACHE_DIR)]
        if len(files) > CACHE_MAX:
            files.sort(key=os.path.getmtime)
            for f in files[:len(files) - CACHE_MAX]:
                os.remove(f)
    except Exception:
        pass


def cache_clear():
    import shutil
    shutil.rmtree(CACHE_DIR, ignore_errors=True)


class _Neural:
    """Очередь озвучки.
    Реплика режется на фразы, все фразы синтезируются параллельно; первая — самая короткая,
    поэтому голос начинает звучать почти сразу, а следующие фразы готовы к своему моменту.
    Новая реплика прерывает старую."""

    def __init__(self):
        self.q = queue.Queue()
        self.gen = 0
        self.thread = None
        self.loop = None
        self.ok_logged = False
        self.last_err = 0.0
        self.warm_req = False
        self.warmed = False
        self.warm_fut = None
        self.dir = os.path.join(tempfile.gettempdir(), "aac_translator_tts")
        self.ups = []
        self.up_lock = threading.Lock()
        self.n_up = 0

    def _ensure(self):
        if self.thread is None or not self.thread.is_alive():
            self.thread = threading.Thread(target=self._run, daemon=True)
            self.thread.start()

    def say(self, text, seen=None, voice_pitch=None, key=None):
        self.gen += 1
        self._ensure()
        self.q.put(("say", (text, seen or time.time(), voice_pitch, key), self.gen))

    def upgrade(self, key, text, grow=False):
        """Подменить ещё не прозвучавшие фразы реплики key (обрабатывается в потоке озвучки).
        grow — реплика дописалась в игре (не вариант редактора): заменяем, даже если текст стал намного длиннее."""
        if key and text:
            with self.up_lock:
                self.ups.append((key, text, grow))

    def stop(self):
        if self.thread is None:
            return
        self.gen += 1
        self.q.put(("stop", None, self.gen))

    def quit(self):
        if self.thread is not None:
            self.q.put(("quit", None, -1))

    def warm(self):
        """Прогрев в фоне: соединение с сервисом голосов и звуковой декодер Windows —
        чтобы первая реплика не ждала их запуска."""
        if self.warmed:
            return
        self.warm_req = True
        self._ensure()
        self.q.put(("noop", None, -1))

    def _warm_step(self, player):
        if self.warm_req and self.loop and config.TTS_ENGINE in voices.EXPRESSIVE:
            self.warm_req = False                  # не тратим лимит Gemini на прогрев
            self.warmed = True
        if self.warm_req and self.loop:
            self.warm_req = False
            self.warmed = True
            self.warm_fut = asyncio.run_coroutine_threadsafe(
                self._synth_coro("Готово.", os.path.join(self.dir, "warm")), self.loop)
        f = self.warm_fut
        if f is not None and f.done():
            self.warm_fut = None
            try:
                path = f.result()
                if player:
                    player.close(player.load(path))   # открыть-закрыть: Windows загрузит mp3-декодер
            except Exception:
                self.warmed = False   # не вышло (нет сети?) — попробуем при следующем случае

    # --- поток озвучки ---
    def _start_loop(self):
        """Отдельный постоянный цикл asyncio для синтеза (не создаём его заново на каждую фразу)."""
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()

    def _synth_coro(self, text, path_base, faster=False, voice_pitch=None):
        """Корутина синтеза фразы выбранным движком → путь к звуковому файлу."""
        extra = CATCHUP_RATE if faster else 0
        pv, pitch = tuple(voice_pitch[:2]) if voice_pitch else (None, 0)
        mood = mood_of(text)
        if config.TTS_ENGINE in voices.EXPRESSIVE:
            return self._gemini_coro(text, path_base, voice_pitch, mood, extra)
        if config.TTS_ENGINE == "silero":
            d_rate, d_pitch = MOOD_SILERO.get(mood, (0, 0))
            voice, level = pv or config.TTS_SILERO_VOICE, int(config.TTS_RATE) + extra + d_rate
            pitch_s = pitch + d_pitch

            async def run():
                return await asyncio.get_running_loop().run_in_executor(
                    tts_silero.executor, tts_silero.synth_to_wav, text, path_base + ".wav", voice, level, pitch_s)
            return run()
        text = re.sub(r"(?<=\w)\+|\+(?=[а-яёА-ЯЁ])", "", text)   # «+» — ударение для Silero, этот голос ставит сам
        d_rate, d_hz, d_vol = MOOD_EDGE.get(mood, (0, 0, 0))
        voice, rate = pv or config.TTS_NEURAL_VOICE, _rate_str(extra, d_rate)
        kw = {"volume": f"{d_vol:+d}%"} if d_vol else {}

        async def run():
            await _synth_async(text, path_base + ".mp3", voice, rate, f"{int(pitch) + d_hz:+d}Hz", **kw)
            return path_base + ".mp3"
        return run()

    def _gemini_coro(self, text, path_base, voice_pitch, mood, extra):
        """«Играющий» голос (Gemini TTS / ElevenLabs); не вышло (лимит, сеть, ключ) — эта фраза
        нейроголосом Microsoft того же пола (файл «…_fb.mp3» — такой не кэшируем)."""
        eng = config.TTS_ENGINE
        mod = voices.expr(eng)
        name = {"gemini": "Gemini TTS", "eleven": "ElevenLabs", "openai": "OpenAI TTS"}[eng]
        voice = (voice_pitch[0] if voice_pitch else None) or mod.main_voice()
        style = voice_pitch[2] if voice_pitch and len(voice_pitch) > 2 else mod.style_for("", "", "", True)
        if eng in ("gemini", "openai"):
            if mood == "excl" and "shout" not in style:
                style += ", with energy"
            elif mood == "pause" and "," not in style.split(" as ", 1)[-1]:
                style += ", slowly with pauses"
        out = path_base + (".wav" if eng == "gemini" else ".mp3")

        async def run():
            loop = asyncio.get_running_loop()
            try:
                return await loop.run_in_executor(None, mod.synth, text, out, voice, style)
            except Exception as e:
                now = time.time()
                if now - mod.state["warned"] > 60:
                    mod.state["warned"] = now
                    core.log(f"{name}: {str(e)[:160]} — эту реплику читаю нейроголосом Microsoft", "warn")
                if not neural_available():
                    raise
                g = tts_eleven.gender_of(voice) if eng == "eleven" else mod.GENDER.get(voice)
                g = g or "m"
                ev = voices.default_voice("neural", g) or voices.NEURAL_POOL[g][0]
                t = re.sub(r"(?<=\w)\+|\+(?=[а-яёА-ЯЁ])", "", text)
                await _synth_async(t, path_base + "_fb.mp3", ev, _rate_str(extra))
                return path_base + "_fb.mp3"
        return run()

    def _synth_futs(self, chunks, tag, faster, voice_pitch):
        async def timed(c, base):
            c = c.strip()
            key = _cache_key(c, faster, voice_pitch)
            hit = _cache_get(key, base)
            if hit:
                return hit, time.time()
            path = await self._synth_coro(c, base, faster, voice_pitch)
            if not str(path).endswith("_fb.mp3"):     # запасной голос (не вышло у Gemini/ElevenLabs) не кэшируем
                _cache_put(key, path)
            return path, time.time()
        return [asyncio.run_coroutine_threadsafe(timed(c, os.path.join(self.dir, f"{tag}_{i}")), self.loop)
                for i, c in enumerate(chunks)]

    def _new_job(self, text, seen, gen, faster=False, voice_pitch=None, key=None):
        # Gemini играет реплику целиком (одна интонация на всю фразу) — режем только очень длинные
        chunks = split_chunks(text, 500, 500) if config.TTS_ENGINE in voices.EXPRESSIVE else split_chunks(text)
        futs = self._synth_futs(chunks, f"g{gen % 4}", faster, voice_pitch)
        return {"gen": gen, "chunks": chunks, "futs": futs, "idx": 0, "cur": None, "next": None,
                "seen": seen, "t0": time.time(), "dead": False, "faster": faster, "vp": voice_pitch, "key": key}

    def _duck(self, speaking):
        """Игра тише, пока звучит голос; громкость возвращается через полсекунды тишины (без «качелей» между фразами)."""
        now = time.time()
        if speaking:
            self.quiet_since = None
            if not getattr(self, "ducked", False):
                self.ducked = True
                try:
                    from . import duck
                    duck.set(True)
                except Exception:
                    pass
        elif getattr(self, "ducked", False):
            if self.quiet_since is None:
                self.quiet_since = now
            elif now - self.quiet_since > 0.6:
                self.ducked = False
                try:
                    from . import duck
                    duck.set(False)
                except Exception:
                    pass

    def _apply_upgrade(self, job, text, player, grow=False):
        """Фразы, которые ещё не начали звучать, заменить вариантом редактора (уже прозвучавшее — не трогаем)."""
        i = job["idx"]                                    # фразы [0, i) уже звучат/прозвучали
        if i > 0 and not grow:
            from . import editor
            rest_old = " ".join(job["chunks"][i - 1:])
            if editor.similarity(rest_old, text) < 0.35 and editor.similarity(" ".join(job["chunks"]), text) < 0.6:
                return            # вариант редактора совсем другой — дочитываем как начали, без «склейки»
        played = " ".join(job["chunks"][:i]).strip()
        sent = [p.strip() for p in re.split(r"(?<=[.!?…])\s+", text) if p.strip()]
        if played and grow:
            # реплика дописалась: в полном тексте пропускаем столько слов, сколько уже прозвучало
            from . import editor
            need, got, words = len(editor._norm(played)), 0, text.split()
            k = 0
            while k < len(words) and got < need * 0.97:
                got += len(editor._norm(words[k]))
                k += 1
            rest = [" ".join(words[k:])] if k < len(words) else []
        elif played:
            done = [p for p in re.split(r"(?<=[.!?…])\s+", played) if p.strip()]
            n = len(done)
            if played.endswith((".", "!", "?", "…")):
                rest = sent[n:]
            else:                                         # фраза оборвана на запятой — дочитываем её хвост
                cur = sent[n - 1] if 0 < n <= len(sent) else ""
                m = re.search(r"[,;:—]\s+(.*)$", cur)
                rest = ([m.group(1)] if m else []) + sent[n:]
        else:
            rest = sent
        for f in job["futs"][i:]:
            f.cancel()
        if job["next"] is not None and player:
            player.close(job["next"])
        job["next"] = None
        new = split_chunks(" ".join(rest)) if rest else []
        self.n_up += 1
        if i == 0:
            new = split_chunks(text)
        job["chunks"] = job["chunks"][:i] + new
        job["futs"] = job["futs"][:i] + self._synth_futs(new, f"u{self.n_up % 8}", job["faster"], job["vp"])

    def _take_upgrades(self, jobs, player):
        with self.up_lock:
            ups, self.ups = self.ups, []
        for key, text, grow in ups:
            for jb in jobs:
                if jb and not jb["dead"] and jb.get("key") == key:
                    self._apply_upgrade(jb, text, player, grow)
                    if grow:
                        continue
                    try:
                        from . import editor
                        editor.stats["voice_up"] = editor.stats.get("voice_up", 0) + 1
                    except Exception:
                        pass

    def _cancel(self, job):
        job["dead"] = True
        for f in job["futs"]:
            f.cancel()

    def _fail(self, job, e):
        if time.time() - self.last_err > 60:
            self.last_err = time.time()
            why = str(e)[:160] or type(e).__name__
            if config.TTS_ENGINE == "silero":
                core.log(f"Silero: ошибка ({why}) — читаю голосом Windows.", "error")
            else:
                core.log(f"Нейроголос не ответил ({why}) — читаю голосом Windows. Нужен интернет.", "error")
        alive = not job["dead"]
        self._cancel(job)
        if alive:
            _windows_say(" ".join(job["chunks"][job["idx"]:]))

    def _step(self, job, player):
        """Продвинуть реплику: True — ещё звучит, False — закончилась."""
        i, futs = job["idx"], job["futs"]
        if job["cur"] is not None and player and player.busy(job["cur"]):
            # пока звучит фраза — заранее открываем следующую
            if job["next"] is None and i < len(futs) and futs[i].done() and not futs[i].exception():
                try:
                    job["next"] = player.load(futs[i].result()[0])
                except Exception:
                    pass
            return True
        if job["cur"] is not None and player:
            player.close(job["cur"])
            job["cur"] = None
            if i < len(futs) and i > 0 and job["chunks"][i - 1].endswith("\n") and config.TTS_PARAGRAPH_PAUSE > 0:
                job["hold"] = time.time() + config.TTS_PARAGRAPH_PAUSE     # новый абзац — короткий вдох
        if i >= len(futs):
            return False
        if job.get("hold", 0) > time.time():
            return True
        if not futs[i].done():
            return True
        try:
            path, t_synth = futs[i].result()
            alias = job["next"] or (player.load(path) if player else None)
            job["next"] = None
            if player:
                player.play(alias, config.TTS_VOLUME)
            job["cur"] = alias
        except Exception as e:
            self._fail(job, e)
            return False
        if i == 0:
            now = time.time()
            try:
                from . import timeline
                timeline.voice(job["seen"], t_synth - job["t0"], now, voice_title())
            except Exception:
                pass
            msg = (f"🔊 голос через {now - job['t0']:.1f} с после перевода: синтез {t_synth - job['t0']:.1f} с, "
                   f"запуск звука {now - t_synth:.1f} с")
            if job["faster"]:
                msg += " (ждала конца прошлой реплики, читаю чуть быстрее)"
            elif job["t0"] - 30 < job["seen"] < job["t0"] - 0.05:     # старше 30 с — замер сбился, не пишем
                msg += f"; от появления текста {now - job['seen']:.1f} с"
            if not self.ok_logged:
                self.ok_logged = True
                core.log(f"Озвучка: «{voice_title()}». {msg}", "ok")
            elif config.SHOW_OCR_IN_LOG:
                core.log(msg)
        job["idx"] = i + 1
        return True

    def _run(self):
        os.makedirs(self.dir, exist_ok=True)
        self._start_loop()
        player = _make_player()
        job = None        # реплика, которая звучит (или готовится первой)
        waiting = None    # следующая реплика: уже синтезируется, ждёт конца текущей
        while True:
            self._warm_step(player)
            if self.ups:
                self._take_upgrades((job, waiting), player)
            try:
                item = self.q.get(timeout=0.04) if (job or waiting or self.warm_fut) else self.q.get()
            except queue.Empty:
                item = None
            if item is not None:
                while True:                   # берём только самое свежее (пустые «noop» не в счёт)
                    try:
                        nxt = self.q.get_nowait()
                    except queue.Empty:
                        break
                    if nxt[0] != "noop" or item[0] == "noop":
                        item = nxt
                cmd, data, gen = item
                if cmd == "say" and gen == self.gen and job is not None and config.TTS_FINISH_LINE:
                    # дочитываем текущую; новая синтезируется уже сейчас и зазвучит сразу после неё
                    if waiting and config.TTS_SKIP_FAST:
                        # игрок листает диалог быстрее, чем мы читаем: обрываем устаревшую и читаем свежую
                        for jb in (job, waiting):
                            self._cancel(jb)
                        if player:
                            player.close_all()
                        job, waiting = self._new_job(data[0], data[1], gen, voice_pitch=data[2], key=data[3]), None
                    else:
                        if waiting:
                            self._cancel(waiting)     # в очереди держим только самую свежую реплику
                        waiting = self._new_job(data[0], data[1], gen, faster=True, voice_pitch=data[2], key=data[3])
                elif cmd != "noop":
                    for jb in (job, waiting):
                        if jb:
                            self._cancel(jb)
                    job = waiting = None
                    if player:
                        player.close_all()
                    if cmd == "quit":
                        self.loop.call_soon_threadsafe(self.loop.stop)
                        return
                    if cmd == "say" and gen == self.gen:
                        job = self._new_job(data[0], data[1], gen, voice_pitch=data[2], key=data[3])
            if job and not self._step(job, player):
                job, waiting = waiting, None
                if job:
                    job["t0"] = min(job["t0"], time.time())
            self._duck(job is not None and (job["cur"] is not None or job["idx"] > 0))
            self.active = job is not None or waiting is not None


_neural = _Neural()


def warm():
    """Подготовить озвучку заранее (вызывается при запуске и при включении)."""
    if config.TTS_ENABLED and engine_ready():
        _neural.warm()
        if config.TTS_ENGINE == "silero" and tts_silero.cis_available():
            def preload():
                try:
                    tts_silero._load_cis()       # доп. голоса: скачать/загрузить заранее, а не на первой реплике
                except Exception:
                    pass
            tts_silero.executor.submit(preload)


def voice_title():
    """Короткая подпись голоса для панели."""
    if config.TTS_ENGINE == "neural":
        return neural_label(config.TTS_NEURAL_VOICE).split(" — ")[0] + " (нейроголос онлайн)"
    if config.TTS_ENGINE == "silero":
        return tts_silero.label(config.TTS_SILERO_VOICE).split(" — ")[0] + " (Silero, офлайн)"
    if config.TTS_ENGINE == "gemini":
        return config.TTS_GEMINI_VOICE + " (Gemini TTS, онлайн)"
    if config.TTS_ENGINE == "eleven":
        return tts_eleven.label(tts_eleven.main_voice()).split(" (")[0] + " (ElevenLabs, онлайн)"
    if config.TTS_ENGINE == "openai":
        return tts_openai.label(tts_openai.main_voice()).split(" — ")[0] + " (OpenAI TTS, онлайн)"
    return config.TTS_VOICE or "голос Windows по умолчанию"
