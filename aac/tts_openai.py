"""Озвучка OpenAI gpt-4o-mini-tts: голос понимает указания, как читать («старик, устало», «мальчик, взахлёб»).

Указания собирает программа по тому, что поняли ИИ-редактор и таблица «Кто каким голосом» (как у Gemini TTS).
Ключ — в переменной Windows OPENAI_API_KEY (кнопка «Ключ» в «Озвучке»). Оплата у OpenAI — по факту, примерно
1,5 цента за минуту речи. Кончились деньги, нет сети или ключа — реплика читается нейроголосом Microsoft."""
import time

import requests

from . import config, core, tts_gemini

URL = "https://api.openai.com/v1/audio/speech"
MODEL = "gpt-4o-mini-tts"

VOICES_F = [("coral", "тёплый"), ("nova", "живой"), ("shimmer", "мягкий"), ("sage", "спокойный"),
            ("alloy", "ровный"), ("marin", "естественный")]
VOICES_M = [("onyx", "низкий"), ("ash", "уверенный"), ("echo", "ровный"), ("ballad", "мелодичный"),
            ("verse", "выразительный"), ("fable", "рассказчик"), ("cedar", "естественный")]
VOICES = ([(v, f"{v.capitalize()} — {d} (жен.)") for v, d in VOICES_F] +
          [(v, f"{v.capitalize()} — {d} (муж.)") for v, d in VOICES_M])
POOL = {"f": [v for v, _ in VOICES_F], "m": [v for v, _ in VOICES_M]}
GENDER = {v: "f" for v, _ in VOICES_F} | {v: "m" for v, _ in VOICES_M}
TYPE_VOICE = {"m_": "ash", "f_": "coral", "m_young": "verse", "f_young": "nova", "m_old": "fable",
              "f_old": "sage", "m_child": "verse", "f_child": "shimmer", "m_noble": "ballad", "f_noble": "alloy",
              "m_monster": "onyx", "f_monster": "sage"}

state = {"cool_until": 0.0, "out_until": 0.0, "warned": 0.0, "ok": False}


def ready():
    k = (config.OPENAI_API_KEY or "").strip()
    return bool(k) and "ВСТАВЬТЕ" not in k


def label(v):
    return dict(VOICES).get(v, v)


def type_voice(g, kind):
    g = g if g in ("m", "f") else "m"
    return TYPE_VOICE.get(f"{g}_{kind or ''}") or TYPE_VOICE[f"{g}_"]


def main_voice():
    return config.TTS_OPENAI_VOICE or "fable"


def style_for(gender, kind, mood="", narrator=False):
    """Указания голосу — как у Gemini: кто говорит и с каким настроением."""
    return tts_gemini.style_for(gender, kind, mood, narrator)


def synth(text, path, voice=None, style=""):
    """Фраза → .mp3. Ошибка (деньги, сеть, ключ) — исключение: озвучка возьмёт запасной голос."""
    import re
    if not ready():
        raise RuntimeError("нет ключа OpenAI")
    now = time.time()
    if now < state["out_until"]:
        raise RuntimeError("на счёте OpenAI закончились деньги")
    if now < state["cool_until"]:
        raise RuntimeError("лимит запросов OpenAI — пауза")
    text = re.sub(r"(?<=\w)\+|\+(?=[а-яёА-ЯЁ])", "", text or "").strip()
    body = {"model": MODEL, "input": text, "voice": voice or main_voice(), "response_format": "mp3"}
    if style:
        body["instructions"] = style + ". Read only the given text, in its language, naturally like a game " \
                                       "voice actor."
    r = requests.post(URL, headers={"Authorization": f"Bearer {config.OPENAI_API_KEY.strip()}"}, json=body,
                      timeout=max(25, config.REQUEST_TIMEOUT))
    if r.status_code == 200 and len(r.content) > 500:
        with open(path, "wb") as f:
            f.write(r.content)
        if not state["ok"]:
            state["ok"] = True
            core.log(f"OpenAI TTS: голос работает ({MODEL})", "ok")
        return path
    msg = r.text[:200]
    if r.status_code == 401:
        raise RuntimeError("ключ OpenAI не принят")
    if r.status_code == 429 and ("insufficient_quota" in msg or "billing" in msg):
        state["out_until"] = now + 3600
        raise RuntimeError("на счёте OpenAI закончились деньги (проверю снова через час)")
    if r.status_code == 429:
        state["cool_until"] = now + 20
        raise RuntimeError("лимит запросов OpenAI (429)")
    raise RuntimeError(f"OpenAI TTS: код {r.status_code}: {msg}")
