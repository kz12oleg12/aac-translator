"""Стенд проверки: перевести свою фразу всеми выбранными переводчиками сразу — без игры.

Фраза идёт по тому же пути, что и в игре (словарь, подсказки о поле, тот же запрос к нейросети), только текст
не распознаётся с экрана, а берётся из поля ввода. Кэш не используется — каждый раз настоящий запрос.
Редактор показывается отдельно: что он поправил и что подготовил для озвучки.
"""
import threading
import time

from . import config, core

_local = threading.local()
state = {"busy": False, "rows": [], "src": "", "started": 0.0}
_lock = threading.Lock()


def active():
    """Идёт ли сейчас стендовый перевод в этом потоке (OCR берёт текст отсюда, кэш выключен)."""
    return getattr(_local, "lines", None) is not None


def lines():
    return getattr(_local, "lines", None)


def _one(pid, src, kind):
    from . import editor, translate
    t0 = time.time()
    row = {"id": pid, "name": _name(pid), "text": "", "time": 0.0, "error": "", "ed": None}
    prompt = (config.ANSWERS_PROMPT if kind == "answers" else None)
    _local.lines = [ln for ln in src.split("\n") if ln.strip()]
    try:
        out = translate._ask(pid, None, prompt)
        out = translate.clean_translation(out or "", strict=False) or (out or "")
        row["text"] = out.strip()
    except Exception as e:
        row["error"] = str(e)[:200]
    finally:
        _local.lines = None
    row["time"] = round(time.time() - t0, 2)
    if row["text"] and config.EDITOR_ON and editor.candidates():
        t1 = time.time()
        try:
            info = editor.parse(editor._ask(editor.build_prompt(src, row["text"], kind)))
            fixed = editor._clean(info.get("text"), row["text"]) or row["text"]       # как в игре: строгий режим
            rejected = fixed == row["text"] and editor.similarity(info.get("text", ""), row["text"]) < 0.999
            info["text"] = fixed
            row["ed"] = {"text": info.get("text", ""), "voice": editor.filter_stress(info.get("voice", "")),
                         "speaker": info.get("speaker", ""), "gender": info.get("gender", ""),
                         "mood": info.get("mood", ""), "type": info.get("type", ""),
                         "time": round(time.time() - t1, 2), "by": editor.name_of(editor.name()),
                         "diff": editor.diff_words(row["text"], fixed), "rejected": rejected}
        except Exception as e:
            row["ed"] = {"error": str(e)[:200], "time": round(time.time() - t1, 2)}
    return row


def _name(pid):
    try:
        from . import custom_ai, ui_panel
        if custom_ai.is_custom(pid):
            return custom_ai.get(pid)["name"]
        return ui_panel.PROVIDER_NAMES.get(pid, pid)
    except Exception:
        return pid


def run(src, providers, kind="subs"):
    """Запустить проверку в фоне; результаты появляются в state["rows"] по мере готовности."""
    from . import translate
    src = (src or "").strip()
    if not src or state["busy"]:
        return
    providers = [p for p in providers if translate.provider_has_key(p)]
    state.update(busy=True, rows=[{"id": p, "name": _name(p), "wait": True} for p in providers], src=src,
                 started=time.time())
    saved = list(translate.dialogue_history)

    def worker(i, pid):
        r = _one(pid, src, kind)
        with _lock:
            state["rows"][i] = r
        core.events.put(("panel", None))

    def main():
        try:
            ts = [threading.Thread(target=worker, args=(i, p), daemon=True) for i, p in enumerate(providers)]
            for t in ts:
                t.start()
            for t in ts:
                t.join(120)
        finally:
            translate.dialogue_history[:] = saved      # проверка не попадает в историю разговора
            state["busy"] = False
            core.events.put(("panel", None))
    threading.Thread(target=main, daemon=True).start()


# ---------- подбор связки «переводчик + ИИ-редактор»: быстро и хорошо ----------
TUNE_SAMPLES = [
    "Rotild\nA rental fee is required. Settlement leases last for 30 days and may be renewed at the Resident Board.",
    "Lyra\nI came here alone. I was so tired, but I'm ready now.",
    "Merchant\nThat'll be 250 gold for 3 potions. Each restores 40% HP.",
    "Old Bram\nDon't you dare touch that lever, boy! The whole mine will come down on our heads.",
    "Captain Vela\nWe sail at dawn. If the storm catches us in the strait, may the Tide Mother have mercy on us all.",
]
tune = {"busy": False, "step": "", "rows": [], "judge": "", "lines": 0, "source": "", "error": ""}

JUDGE_PROMPT = """You are a strict judge of video game localization (English → Russian).
Original line (first line may be the speaker's name):
{src}

Russian candidates:
{cands}

Rate each candidate from 1 to 10: meaning is accurate and complete, Russian is natural and fluent,
correct gender agreement for the speaker, names/numbers kept right, tone fits the character.
Answer ONLY lines in the form «A: 7», one per candidate, nothing else."""


def _judge_id():
    """Судья — самая сильная доступная нейросеть (Claude → Gemini → Mistral → Groq)."""
    from . import editor
    for e in ("claude", "gemini", "mistral", "groq"):
        if e in editor.EDITORS and editor._usable(e):
            return e
    return None


def _translate_line(pid, src):
    from . import translate
    _local.lines = [ln for ln in src.split("\n") if ln.strip()]
    t0 = time.time()
    try:
        out = translate._ask(pid, None, None)
        out = translate.clean_translation(out or "", strict=False) or (out or "")
        return out.strip(), round(time.time() - t0, 2), ""
    except Exception as e:
        return "", round(time.time() - t0, 2), str(e)[:160]
    finally:
        _local.lines = None


def _edit_line(e, src, draft):
    from . import editor
    t0 = time.time()
    try:
        info = editor.parse(editor._ask_one(e, editor.build_prompt(src, draft, "subs")))
        fixed = editor._clean(info.get("text"), draft) or draft
        return fixed, round(time.time() - t0, 2), ""
    except Exception as ex:
        return draft, round(time.time() - t0, 2), str(ex)[:160]


def _judge(judge, src, texts):
    """Оценки 1–10 для списка вариантов (по порядку); None — судья не ответил."""
    import re
    from . import editor
    letters = [chr(ord("A") + i) for i in range(len(texts))]
    cands = "\n".join(f"{l}) {t.replace(chr(10), ' / ')}" for l, t in zip(letters, texts))
    try:
        out = editor._ask_one(judge, JUDGE_PROMPT.format(src=src, cands=cands)) or ""
    except Exception:
        return [None] * len(texts)
    got = {m.group(1): float(m.group(2)) for m in re.finditer(r"\b([A-Z])\s*[:)\-—]\s*(\d+(?:[.,]\d)?)", out.replace(",", "."))}
    return [min(10.0, got[l]) if l in got else None for l in letters]


def _my_lines(n=5):
    """Реплики из «Истории» (оригиналы субтитров этой сессии) — подбор на вашей игре."""
    try:
        from . import history
        seen, out = set(), []
        for _t, kind, src, _tr in reversed(history.translation_history):
            s = (src or "").strip()
            if "убтитр" not in str(kind) or len(s) < 25 or s in seen:
                continue
            seen.add(s)
            out.append(s)
            if len(out) >= n:
                break
        return out
    except Exception:
        return []


def run_tune(translators=None, editors=None, use_history=True):
    """Подобрать связку: все переводчики на 5 репликах → судья оценивает → 2 лучших переводчика с каждым
    ИИ-редактором → судья снова. Итог: время (перевод + редактор) и оценка каждой связки."""
    from . import editor, translate
    if tune["busy"]:
        return
    lines = _my_lines() if use_history else []
    source = "ваши реплики из «Истории»" if len(lines) >= 3 else "встроенные примеры"
    if len(lines) < 3:
        lines = list(TUNE_SAMPLES)
    trs = [p for p in (translators or []) if translate.provider_has_key(p)]
    eds = [e for e in (editors if editors is not None else list(editor.EDITORS)) if e in editor.EDITORS
           and editor._usable(e)]
    judge = _judge_id()
    tune.update(busy=True, step="перевожу всеми переводчиками…", rows=[], lines=len(lines), source=source,
                judge=editor.name_of(judge) if judge else "", error="" if judge else
                "нет нейросети-судьи (нужен ключ Groq, Gemini, Mistral или Claude) — покажу только время")
    saved = list(translate.dialogue_history)
    core.events.put(("panel", None))

    def main():
        try:
            # 1) переводчики: каждый — свои реплики по очереди, переводчики параллельно
            res = {p: [None] * len(lines) for p in trs}

            def tr_worker(p):
                for i, s in enumerate(lines):
                    res[p][i] = _translate_line(p, s)
            ts = [threading.Thread(target=tr_worker, args=(p,), daemon=True) for p in trs]
            for t in ts:
                t.start()
            for t in ts:
                t.join(180)
            # 2) судья — переводы без редактора
            score = {p: [] for p in trs}
            if judge:
                tune["step"] = f"судья ({editor.name_of(judge)}) оценивает переводы…"
                core.events.put(("panel", None))
                for i, s in enumerate(lines):
                    ok = [p for p in trs if res[p][i] and res[p][i][0]]
                    for p, sc in zip(ok, _judge(judge, s, [res[p][i][0] for p in ok]) if ok else []):
                        if sc is not None:
                            score[p].append(sc)
            rows = []
            for p in trs:
                done = [r for r in res[p] if r]
                errs = sum(1 for r in done if r[2] or not r[0])
                rows.append({"tr": p, "tr_name": _name(p), "ed": "", "ed_name": "без редактора",
                             "time": round(sum(r[1] for r in done) / max(1, len(done)), 2),
                             "score": round(sum(score[p]) / len(score[p]), 1) if score[p] else None,
                             "errors": errs})
            tune["rows"] = sorted(rows, key=lambda r: (-(r["score"] or 0), r["time"]))
            # 3) 2 лучших переводчика × каждый редактор
            best = [r["tr"] for r in tune["rows"] if r["errors"] < len(lines)][:2]
            if eds and best:
                tune["step"] = "проверяю ИИ-редакторы на лучших переводах…"
                core.events.put(("panel", None))
                eres = {}

                def ed_worker(e):
                    for p in best:
                        out = []
                        for i, s in enumerate(lines):
                            draft = res[p][i][0] if res[p][i] else ""
                            out.append(_edit_line(e, s, draft) if draft else ("", 0.0, "нет перевода"))
                        eres[(p, e)] = out
                ts = [threading.Thread(target=ed_worker, args=(e,), daemon=True) for e in eds]
                for t in ts:
                    t.start()
                for t in ts:
                    t.join(300)
                esc = {k: [] for k in eres}
                if judge:
                    tune["step"] = f"судья ({editor.name_of(judge)}) оценивает связки…"
                    core.events.put(("panel", None))
                    for i, s in enumerate(lines):
                        keys = [k for k in eres if eres[k][i][0]]
                        for k, sc in zip(keys, _judge(judge, s, [eres[k][i][0] for k in keys]) if keys else []):
                            if sc is not None:
                                esc[k].append(sc)
                for (p, e), out in eres.items():
                    t_tr = [res[p][i][1] for i in range(len(lines)) if res[p][i]]
                    rows.append({"tr": p, "tr_name": _name(p), "ed": e, "ed_name": editor.name_of(e),
                                 "time": round((sum(t_tr) + sum(o[1] for o in out)) / max(1, len(lines)), 2),
                                 "score": round(sum(esc[(p, e)]) / len(esc[(p, e)]), 1) if esc[(p, e)] else None,
                                 "errors": sum(1 for o in out if o[2])})
            rows.sort(key=lambda r: (-(r["score"] or 0), r["time"]))
            _badges(rows)
            tune["rows"] = rows
            tune["step"] = ""
        except Exception as e:
            tune["error"] = f"проверка прервалась: {e}"
        finally:
            translate.dialogue_history[:] = saved
            tune["busy"] = False
            core.events.put(("panel", None))
    threading.Thread(target=main, daemon=True).start()


def _badges(rows):
    """Метки: лучшее качество, быстрее всех (из нормальных по качеству), лучший баланс."""
    ok = [r for r in rows if r["errors"] == 0] or rows
    if not ok:
        return
    for r in rows:
        r["badges"] = []
    scored = [r for r in ok if r["score"] is not None]
    if scored:
        top = max(r["score"] for r in scored)
        best = min((r for r in scored if r["score"] == top), key=lambda r: r["time"])
        best["badges"].append("лучшее качество")
        decent = [r for r in scored if r["score"] >= top - 1.0]
        min(decent, key=lambda r: r["time"])["badges"].append("быстро и хорошо")
        bal = max(scored, key=lambda r: r["score"] - 0.6 * r["time"])
        if "лучшее качество" not in bal["badges"] and "быстро и хорошо" not in bal["badges"]:
            bal["badges"].append("баланс")
    min(ok, key=lambda r: r["time"])["badges"].append("быстрее всех")
