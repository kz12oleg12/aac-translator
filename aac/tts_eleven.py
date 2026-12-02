"""Озвучка голосами ElevenLabs — самые живые голоса на сегодня; по-русски звучат естественно.

Голоса — из вашей библиотеки ElevenLabs (готовые голоса есть у всех; добавленные вами из Voice Library
тоже появятся). Модель — самая выразительная из доступных (Eleven v4 / v3 с «аудиотегами»: [whispers],
[shouts], [sad] — их ставит программа по настроению, которое понял ИИ-редактор), иначе Multilingual v2.

Ключ — в переменной Windows ELEVENLABS_API_KEY (кнопка «Ключ» в «Озвучке»). Кончились символы тарифа,
нет сети или ключа — реплика читается нейроголосом Microsoft (tts.py), озвучка не пропадает."""
import threading
import time

import requests

from . import config, core

API = "https://api.elevenlabs.io"
PREFER = ["eleven_v4", "eleven_v3", "eleven_multilingual_v2", "eleven_turbo_v2_5", "eleven_flash_v2_5"]
TAGGED = ("eleven_v4", "eleven_v3")      # модели, понимающие [аудиотеги]

# готовые голоса ElevenLabs — на случай, если список голосов ещё не загружен (id, имя, пол, возраст)
FALLBACK = [
    ("JBFqnCBsd6RMkjVDRZzb", "George", "m", "middle_aged"), ("pNInz6obpgDQGcFmaJgB", "Adam", "m", "middle_aged"),
    ("nPczCjzI2devNBz1zQrb", "Brian", "m", "middle_aged"), ("onwK4e9ZLuTAKqWW03F9", "Daniel", "m", "middle_aged"),
    ("N2lVS1w4EtoT3dr4eOWO", "Callum", "m", "middle_aged"), ("IKne3meq5aSn9XLyUdCD", "Charlie", "m", "young"),
    ("TX3LPaxmHKxFdv7VOQHJ", "Liam", "m", "young"), ("pqHfZKP75CvOlQylNhV4", "Bill", "m", "old"),
    ("EXAVITQu4vr4xnSDxMaL", "Sarah", "f", "young"), ("FGY2WhTYpPnrIDTdsKH5", "Laura", "f", "young"),
    ("XB0fDUnXU5powFXDhCwa", "Charlotte", "f", "young"), ("Xb7hH8MSUJpSbSDYk0k2", "Alice", "f", "middle_aged"),
    ("XrExE9yKIg1WjnnlVkGX", "Matilda", "f", "middle_aged"), ("pFZP5JQG7iQjIQuC4Bku", "Lily", "f", "middle_aged"),
    ("cgSgspJ2msm6clMCkdW9", "Jessica", "f", "young"),
]

state = {"voices": None, "t": 0.0, "model": None, "cool_until": 0.0, "out_until": 0.0, "warned": 0.0, "ok": False}
_lock = threading.Lock()
# ElevenLabs пускает лишь несколько запросов одновременно (бесплатный тариф — 2): лишние ждут в очереди,
# а не получают 429 и не уходят в запасной голос
MAX_PARALLEL = 2
_slots = threading.BoundedSemaphore(MAX_PARALLEL)


def ready():
    k = (config.ELEVEN_API_KEY or "").strip()
    return bool(k) and "ВСТАВЬТЕ" not in k


def _h():
    return {"xi-api-key": config.ELEVEN_API_KEY.strip()}


def _age(lbl):
    a = (lbl or "").lower().replace("-", "_").replace(" ", "_")
    return "old" if "old" in a else "young" if "young" in a else "middle_aged"


def voices(refresh=False):
    """[(id, имя, пол, возраст, описание)] — голоса вашей библиотеки (раз в час с сервера)."""
    with _lock:
        if state["voices"] and not refresh and time.time() - state["t"] < 3600:
            return state["voices"]
    got = []
    if ready():
        try:
            tok = None
            for _ in range(5):
                params = {"page_size": 100}
                if tok:
                    params["next_page_token"] = tok
                r = requests.get(f"{API}/v2/voices", headers=_h(), params=params, timeout=15)
                if r.status_code != 200:
                    break
                d = r.json()
                for v in d.get("voices") or []:
                    lb = v.get("labels") or {}
                    g = "f" if str(lb.get("gender", "")).lower().startswith("f") else \
                        "m" if str(lb.get("gender", "")).lower().startswith("m") else ""
                    desc = ", ".join(x for x in (lb.get("description") or lb.get("descriptive") or "",
                                                 lb.get("accent") or "") if x)
                    got.append((v["voice_id"], v.get("name") or v["voice_id"], g, _age(lb.get("age")), desc))
                tok = d.get("next_page_token")
                if not d.get("has_more") or not tok:
                    break
        except Exception:
            got = []
    if not got:
        got = [(i, n, g, a, "") for i, n, g, a in FALLBACK]
    with _lock:
        state["voices"], state["t"] = got, time.time()
    return got


def cached():
    """Голоса без ожидания сети (для окна настроек): что уже загружено, а пока нет — готовые; загрузка — в фоне."""
    with _lock:
        vs, fresh = state["voices"], time.time() - state["t"] < 3600
    if not vs or not fresh:
        if ready() and not state.get("loading"):
            state["loading"] = True

            def bg():
                try:
                    voices(refresh=True)
                finally:
                    state["loading"] = False
                    core.events.put(("panel", None))
            threading.Thread(target=bg, daemon=True).start()
    return vs or [(i, n, g, a, "") for i, n, g, a in FALLBACK]


def label(v):
    for i, n, g, a, d in cached():
        if i == v:
            return f"{n} ({'жен.' if g == 'f' else 'муж.' if g == 'm' else '?'}{', ' + d if d else ''})"
    return v


def voice_list():
    return [(i, label(i)) for i, *_ in cached()]


class _Pool:
    def __getitem__(self, g):
        vs = [i for i, _n, vg, *_ in cached() if vg == g] or [i for i, *_ in cached()]
        return vs or [FALLBACK[0][0]]


POOL = _Pool()


def gender_of(v):
    return next((g for i, _n, g, *_ in cached() if i == v), "m") or "m"


def type_voice(g, kind):
    """Голос под характер, если в таблице «авто»: по возрасту из описания голоса."""
    g = g if g in ("m", "f") else "m"
    vs = [x for x in cached() if x[2] == g] or cached()
    want = {"old": "old", "young": "young", "child": "young"}.get(kind or "", "middle_aged")
    if kind == "monster":
        deep = [x for x in vs if any(w in (x[4] or "").lower() for w in ("deep", "gravel", "raspy", "gruff"))]
        if deep:
            return deep[0][0]
    hit = [x for x in vs if x[3] == want]
    return (hit or vs)[0][0]


def main_voice():
    return config.TTS_ELEVEN_VOICE or POOL["m"][0]


_MOOD_TAG = {"shout": "[shouts]", "whisper": "[whispers]", "sad": "[sad]", "angry": "[angry]", "happy": "[happily]",
             "excited": "[excited]", "fear": "[nervously]", "worried": "[worried]", "tired": "[tired]",
             "mysterious": "[mysteriously]", "thoughtful": "[thoughtfully]", "calm": ""}


def style_for(gender, kind, mood="", narrator=False):
    """Для ElevenLabs «режиссура» — аудиотеги перед текстом (понимают только модели v3/v4)."""
    return _MOOD_TAG.get(mood or "", "")


def model():
    """Самая выразительная модель, доступная вашему ключу и умеющая русский."""
    if state["model"]:
        return state["model"]
    m = config.TTS_ELEVEN_MODEL or ""
    try:
        r = requests.get(f"{API}/v1/models", headers=_h(), timeout=15)
        if r.status_code == 200:
            ok = {x.get("model_id") for x in r.json()
                  if x.get("can_do_text_to_speech", True)
                  and (not x.get("languages") or any((lg.get("language_id") or "") == "ru" for lg in x["languages"]))}
            m = next((p for p in ([m] if m else []) + PREFER if p in ok), m or "eleven_multilingual_v2")
    except Exception:
        pass
    state["model"] = m or "eleven_multilingual_v2"
    return state["model"]


def synth(text, path, voice=None, style=""):
    """Фраза → .mp3. Ошибка (символы тарифа, сеть, ключ) — исключение: озвучка возьмёт запасной голос."""
    import re
    if not ready():
        raise RuntimeError("нет ключа ElevenLabs")
    now = time.time()
    if now < state["out_until"]:
        raise RuntimeError("символы тарифа ElevenLabs закончились")
    if now < state["cool_until"]:
        raise RuntimeError("ElevenLabs просит подождать пару секунд")
    text = re.sub(r"(?<=\w)\+|\+(?=[а-яёА-ЯЁ])", "", text or "").strip()
    mdl = model()
    tagged = mdl in TAGGED
    body = {"text": (f"{style} {text}" if style and tagged else text), "model_id": mdl,
            "voice_settings": {"stability": 0.4 if tagged else 0.45, "similarity_boost": 0.8}}
    if mdl != "eleven_multilingual_v2":
        body["language_code"] = "ru" if not (config.VOICE_ONLY and config.VOICE_ONLY_LANG == "en") else "en"
    r = None
    for attempt in range(4):                     # «слишком много запросов сразу» — подождать и повторить
        with _slots:
            r = requests.post(f"{API}/v1/text-to-speech/{voice or main_voice()}", headers=_h(), json=body,
                              params={"output_format": "mp3_44100_128"}, timeout=max(25, config.REQUEST_TIMEOUT))
        if r.status_code != 429 or "quota" in (r.text or ""):
            break
        if attempt < 3:
            time.sleep(0.6 * (attempt + 1))
    now = time.time()
    if r.status_code == 200 and len(r.content) > 500:
        with open(path, "wb") as f:
            f.write(r.content)
        if not state["ok"]:
            state["ok"] = True
            core.log(f"ElevenLabs: голос работает ({mdl})", "ok")
        return path
    msg = r.text[:200]
    if r.status_code == 401 and "quota" not in msg:
        raise RuntimeError("ключ ElevenLabs не принят")
    if "quota_exceeded" in msg or r.status_code == 402:
        state["out_until"] = now + 3600
        raise RuntimeError("символы тарифа ElevenLabs закончились (проверю снова через час)")
    if r.status_code == 429:
        state["cool_until"] = now + 3
        why = "сервис перегружен" if "busy" in msg else "слишком много запросов одновременно"
        raise RuntimeError(f"{why} (429), символы тарифа не закончились")
    if r.status_code in (400, 422) and "model" in msg.lower() and mdl != "eleven_multilingual_v2":
        state["model"] = "eleven_multilingual_v2"           # модель недоступна этому ключу — попроще
        return synth(text, path, voice, style)
    raise RuntimeError(f"ElevenLabs: код {r.status_code}: {msg}")
