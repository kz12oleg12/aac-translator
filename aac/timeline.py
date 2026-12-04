"""Замер каждой реплики субтитров по шагам: считывание → перевод → ИИ-редактор → показ → голос.
Видно в панели: на главной (последняя реплика) и в «Перевод и голос» (последние 10 и среднее)."""
import collections
import threading
import time

lines = collections.deque(maxlen=30)
_cur = threading.local()
_lock = threading.Lock()


def begin(seen, sent):
    """Реплика ушла на перевод. seen — когда текст появился на экране (если знаем)."""
    if not seen or seen > sent or sent - seen > 30:
        seen = sent                        # момент появления не знаем — считаем с отправки
    rec = {"seen": seen, "sent": sent, "steps": {}, "text": "", "shown": None, "voice": None}
    with _lock:
        lines.append(rec)
    _cur.rec = rec
    return rec


def end():
    _cur.rec = None


def current():
    return getattr(_cur, "rec", None)


def mark(step, dt, note=""):
    """Шаг текущей реплики (в потоке, который её переводит): ocr / tr / ed."""
    rec = current()
    if rec is not None and dt is not None and dt >= 0:
        rec["steps"][step] = {"dt": round(dt, 2), "note": note}


def shown(rec, text):
    if rec is not None:
        rec["shown"] = time.time()
        rec["text"] = (text or "").replace("\n", " / ")[:140]


def voice(seen, synth, started, note=""):
    """Голос зазвучал. seen — тот же момент, что передан в speak_subtitle_once."""
    with _lock:
        for rec in reversed(lines):
            if rec["voice"] is None and seen and abs(rec["seen"] - seen) < 1e-3:
                rec["voice"] = {"synth": round(max(synth, 0), 2), "at": round(started - rec["seen"], 2), "note": note}
                return


def _row(rec):
    st = rec["steps"]
    wait = rec["sent"] - rec["seen"]
    ocr = st.get("ocr", {}).get("dt", 0)
    out = {
        "text": rec["text"],
        "read": round(wait + ocr, 2), "wait": round(wait, 2), "ocr": ocr,
        "tr": st.get("tr"), "ed": st.get("ed"),
        "shown": round(rec["shown"] - rec["seen"], 2) if rec["shown"] else None,
        "voice": rec["voice"],
    }
    parts = {"read": out["read"], "tr": (out["tr"] or {}).get("dt", 0), "ed": (out["ed"] or {}).get("dt", 0),
             "voice": (out["voice"] or {}).get("synth", 0)}
    out["slow"] = max(parts, key=parts.get) if any(parts.values()) else ""
    out["parts"] = parts
    out["total"] = (out["voice"] or {}).get("at") or out["shown"]
    return out


def snapshot(n=10):
    with _lock:
        recs = [r for r in lines if r["shown"]][-n:]
    rows = [_row(r) for r in reversed(recs)]
    avg = None
    if rows:
        def mean(vals):
            vals = [v for v in vals if v]
            return round(sum(vals) / len(vals), 2) if vals else None
        avg = {"read": mean(r["read"] for r in rows), "tr": mean((r["tr"] or {}).get("dt") for r in rows),
               "ed": mean((r["ed"] or {}).get("dt") for r in rows),
               "shown": mean(r["shown"] for r in rows), "voice": mean((r["voice"] or {}).get("at") for r in rows),
               "n": len(rows)}
    return {"rows": rows, "avg": avg}
