"""Распознавание текста на ПК (OCR Windows / RapidOCR) и фильтр мусора."""


import re

import threading


from PIL import Image

from . import config, core, glossary


# ---------- распознавание текста на ПК (OCR) + машинный перевод ----------
_ocr_engine = None
_ocr_kind = None        # "windows" или "rapid"
_rapid = None


_ocr_lang = None


def lang_code():
    """Язык распознавания: «Только озвучка» русской игры — русский, иначе язык из настроек."""
    if config.VOICE_ONLY and config.VOICE_ONLY_LANG == "ru":
        return "ru-RU"
    return config.OCR_LANGUAGE


def _init_ocr():
    """Встроенный OCR Windows; если не установлен — RapidOCR (если есть)."""
    global _ocr_engine, _ocr_kind, _rapid, _ocr_lang
    want = lang_code()
    if _ocr_kind and (_ocr_kind != "windows" or _ocr_lang == want):
        return
    try:
        from winrt.windows.media.ocr import OcrEngine
        from winrt.windows.globalization import Language
        lang = Language(want)
        if not OcrEngine.is_language_supported(lang):
            raise core.ApiError(
                f"В Windows не установлено распознавание языка {want}. Откройте PowerShell от имени "
                f"администратора и выполните: Add-WindowsCapability -Online -Name "
                f"\"Language.OCR~~~{want}~0.0.1.0\" — затем перезапустите переводчик.")
        _ocr_engine = OcrEngine.try_create_from_language(lang)
        _ocr_kind, _ocr_lang = "windows", want
        core.log(f"Распознавание текста: встроенный OCR Windows ({want})", "ok")
        return
    except ImportError:
        pass
    try:
        from rapidocr import RapidOCR
        _rapid = RapidOCR()
        _ocr_kind = "rapid"
        core.log("Распознавание текста: RapidOCR", "ok")
    except ImportError:
        raise core.ApiError("Не установлены пакеты распознавания текста. Выполните в командной строке:\n"
                       "py -m pip install winrt-Windows.Media.Ocr winrt-Windows.Graphics.Imaging "
                       "winrt-Windows.Globalization winrt-Windows.Foundation winrt-Windows.Storage.Streams")


_ocr_lock = threading.Lock()   # распознаватель Windows не умеет читать две картинки одновременно


def ocr_lines(img):
    """Возвращает список строк текста с картинки."""
    from . import bench
    if bench.active():                  # стенд проверки: текст из поля ввода, а не с экрана
        return list(bench.lines())
    with _ocr_lock:
        return [_fix_line(ln) for ln in _ocr_lines(img)]


def _fix_line(ln):
    """Частые ошибки распознавания: «40%» читается как «4096» перед HP/MP/XP."""
    import re
    return re.sub(r"\b(\d{1,3})96(?=\s*(?:HP|MP|XP|SP|ОЗ)\b)", r"\1%", ln)


def _looks_like_garbage(line):
    """Русский текст, прочитанный английским распознавателем, выглядит как «PeHaJ1bA», «3T0 TaM?!»:
    цифры внутри слов и заглавные буквы посреди слова. Такие строки выбрасываем."""
    words = [w for w in re.split(r"\s+", line) if sum(ch.isalpha() for ch in w) >= 2]
    if not words:
        return True
    weird = sum(1 for w in words
                if re.search(r"[a-z][A-Z]", w) or re.search(r"[A-Za-z][0-9]|[0-9][A-Za-z]", w))
    return weird * 3 >= len(words)


def _ocr_raw(img):
    """Сырые строки с рамками: [(текст, (x0, y0, x1, y1))] в координатах исходной картинки."""
    _init_ocr()
    img = img.convert("RGB")
    scale = 1.0
    # мелкий текст OCR читает хуже — увеличиваем (буквы m, w в мелком шрифте с засечками иначе рассыпаются: «Il'.»)
    if img.height < 150 or (img.height < 400 and max(img.size) * 2 <= 2600):
        img = img.resize((img.width * 2, img.height * 2), Image.LANCZOS)
        scale = 2.0
    if _ocr_kind == "windows":
        from winrt.windows.graphics.imaging import SoftwareBitmap, BitmapPixelFormat, BitmapAlphaMode
        from winrt.windows.media.ocr import OcrEngine
        limit = OcrEngine.max_image_dimension  # статическое свойство класса
        if max(img.size) > limit:
            w0 = img.width
            img.thumbnail((limit, limit))
            scale *= img.width / w0
        data = img.convert("RGBA").tobytes("raw", "BGRA")
        bmp = SoftwareBitmap.create_copy_from_buffer(data, BitmapPixelFormat.BGRA8, img.width, img.height,
                                                     BitmapAlphaMode.PREMULTIPLIED)
        result = _ocr_engine.recognize_async(bmp).get()
        out = []
        for ln in result.lines:
            box = None
            try:
                rects = [w.bounding_rect for w in ln.words]
                box = (min(r.x for r in rects), min(r.y for r in rects),
                       max(r.x + r.width for r in rects), max(r.y + r.height for r in rects))
            except Exception:
                pass
            out.append((ln.text, box))
    else:
        import numpy as np
        res = _rapid(np.array(img))
        boxes, texts = getattr(res, "boxes", None), getattr(res, "txts", None) or []
        items = []
        if boxes is not None:
            for b, t in zip(boxes, texts):
                xs, ys = [p[0] for p in b], [p[1] for p in b]
                items.append((min(ys), min(xs), t, (min(xs), min(ys), max(xs), max(ys))))
        items.sort()
        # склеиваем куски на одной строке
        out, cur_y = [], None
        for y, x, t, bx in items:
            if cur_y is not None and abs(y - cur_y) < 12:
                pt, pb = out[-1]
                out[-1] = (pt + " " + t, (min(pb[0], bx[0]), min(pb[1], bx[1]), max(pb[2], bx[2]), max(pb[3], bx[3])))
            else:
                out.append((t, bx))
                cur_y = y
    # координаты — целые пиксели (OCR Windows отдаёт дробные, Tk такие не принимает)
    out = [(t, tuple(int(v / scale) for v in b) if b else None) for t, b in out]
    return out


_KEY_NAMES = {"esc", "tab", "shift", "ctrl", "alt", "enter", "space", "spacebar", "del", "lmb", "rmb", "mmb"}


def _is_key(tok):
    t = tok.strip("[](){}<>|:")
    if not t:
        return False
    return (t.lower() in _KEY_NAMES or (len(t) == 1 and (t.isupper() or t.isdigit()))
            or re.fullmatch(r"F\d{1,2}", t) is not None)


def is_key_hints(ln):
    """Строка подсказок клавиш внизу экрана: «Esc Close  T Track  F Fast Travel  H Destination List».
    Клавиша + слово с заглавной; таких пар 2 и больше (или одна короткая «F Talk»), без знаков предложения."""
    if re.search(r"[.!?,;\"«»]", ln):
        return False
    toks = ln.split()
    pairs = 0
    for a, b in zip(toks, toks[1:]):
        if _is_key(a) and b[:1].isupper() and not _is_key(b):
            pairs += 1
    if pairs >= 2:
        return True
    if pairs == 1 and len(toks) <= 3 and _is_key(toks[0]) and toks[0].strip("[](){}<>|:") not in ("I", "A"):
        return True
    return False


_VOWELS = set("AEIOUYaeiouyАЕЁИОУЫЭЮЯаеёиоуыэюя")


def _has_real_word(ln):
    """Есть ли хоть одно похожее на слово: 2+ буквы, есть гласная и есть буква кроме I/l
    (узор мостовой и травы OCR читает как «Il lI», «rn»)."""
    for w in re.findall(r"[^\W\d_]{2,}", ln):
        if any(ch in _VOWELS for ch in w) and any(ch not in "Iil" for ch in w):
            return True
    return False


def _clean_line(ln, clean):
    """Отфильтровать строку OCR: мусор, водяной знак, слова интерфейса. None — выбросить."""
    ln = ln.strip()
    low = ln.lower()
    letters = sum(ch.isalpha() for ch in ln)
    if letters < 2 or letters < 0.5 * len(ln.replace(" ", "")):
        return None  # мусор с фона
    if letters < 6 and not _has_real_word(ln):
        return None  # «Il II», «rn .» — узор мостовой/травы, прочитанный как буквы
    if any(w in low for w in config.WATERMARK_WORDS) or "windows" in low:
        return None  # водяной знак Windows (в т.ч. русский, прочитанный как латиница)
    if config.SOURCE_LANG == "en" and lang_code().startswith("en") and _looks_like_garbage(ln):
        return None  # не английский текст (наш же перевод, водяной знак, мусор с фона)
    if is_key_hints(ln):
        return None  # подсказки клавиш внизу экрана (карта, инвентарь, «F Talk»)
    # слова интерфейса (Skip, Next…): строка целиком — выбрасываем; в конце строки — отрезаем
    ignore = glossary.ignored_words()
    if glossary.normalize(ln) in ignore:
        return None
    words = ln.split()
    while len(words) > 1 and glossary.normalize(words[-1]) in ignore:
        words.pop()
    ln = " ".join(words)
    if ln in clean:
        return None  # одинаковые строки — один раз
    return ln


def _clean_all(raw):
    clean = []
    for t, _ in raw:
        ln = _clean_line(t, clean)
        if ln:
            clean.append(ln)
    return clean


def bright_text(img):
    """Светлый текст (белые, кремовые субтитры) — чёрным по белому, всё остальное — белым.
    Пёстрый фон (трава, одежда, огни) исчезает, и распознаватель видит буквы целиком."""
    g = img.convert("RGB")
    try:
        import numpy as np
        a = np.asarray(g).astype(np.int16)
        mx, mn = a.max(2), a.min(2)
        mask = (mx > 185) & (mx - mn < 60)
        return Image.fromarray(np.where(mask, 0, 255).astype("uint8"))
    except ImportError:
        hsv = g.convert("HSV")
        h, s_, v = hsv.split()
        m = Image.eval(v, lambda x: 255 if x > 185 else 0)
        m2 = Image.eval(s_, lambda x: 255 if x < 70 else 0)
        from PIL import ImageChops
        return ImageChops.invert(ImageChops.multiply(m, m2))


_WORD = re.compile(r"[^\W\d_]{2,}")


def text_score(lines):
    """Насколько строки похожи на настоящий текст: буквы в словах с гласными минус мусор."""
    good = bad = 0
    for ln in lines:
        for w in _WORD.findall(ln):
            mixed = re.search(r"[a-zа-яё][A-ZА-ЯЁ]", w) or (re.search(r"[A-Za-z]", w) and re.search(r"[А-Яа-яЁё]", w))
            if any(ch in _VOWELS for ch in w) and not mixed:
                good += len(w)
            else:
                bad += len(w)
        bad += len(re.findall(r"[^\w\s.,!?…:;'\"«»()\-—–/]", ln)) * 2
    return good - bad


def _ocr_lines(img):
    """Две попытки: картинка как есть и «только светлый текст» — берём ту, что больше похожа на текст.
    На пёстром фоне вторая читает строку целиком, где первая теряет буквы («окси» вместо «Фокси»).
    В окне реплик игры, где под репликой сразу варианты ответа, варианты отбрасываются (skip_options)."""
    raw1 = _ocr_raw(img)
    raw = raw1
    if _ocr_kind == "windows" and config.OCR_BRIGHT_PASS:
        try:
            big = img.resize((img.width * 2, img.height * 2), Image.LANCZOS) if img.height < 400 else img
            raw2 = _ocr_raw(bright_text(big))
            if big is not img:                        # рамки строк — в координатах исходной картинки
                raw2 = [(t, tuple(v / 2 for v in b) if b else b) for t, b in raw2]
            if text_score(_clean_all(raw2)) > text_score(_clean_all(raw1)) + 2:
                raw = raw2
        except Exception:
            pass
    if skip_options_now():
        raw = drop_options(img, raw)
    return _clean_all(raw)


# ---------- варианты ответа в том же окне, что и реплика ----------
_ctx = threading.local()


class subs_reading:
    """with ocr.subs_reading(): — читаем область реплик (только там отбрасываем варианты ответа)."""

    def __init__(self, on=True):
        self.on = on

    def __enter__(self):
        self.prev = getattr(_ctx, "subs", False)
        _ctx.subs = self.on

    def __exit__(self, *a):
        _ctx.subs = self.prev


def skip_options_now():
    return bool(config.SKIP_OPTIONS and getattr(_ctx, "subs", False))


def _gold_rule(a, ys):
    """Есть ли на этих строках пикселей длинная золотистая черта (рамка выделенного варианта)."""
    best = 0.0
    for y in ys:
        if 0 <= y < a.shape[0]:
            row = a[y]
            g = (row[:, 0] > 140) & (row[:, 0] - row[:, 2] > 50) & (row[:, 1] > 80)
            best = max(best, float(g.mean()))
    return best


def drop_options(img, raw):
    """Отбросить строки-варианты ответа: тусклые (серые) строки и выделенный вариант (между двумя
    золотистыми чертами). Реплика (белая) и имя (цветное) остаются. Остался одно имя — текста нет."""
    try:
        import numpy as np
    except ImportError:
        return raw
    a = np.asarray(img.convert("RGB")).astype(np.int16)
    info = []
    for t, b in raw:
        if not b:
            info.append((t, b, None, None, False))
            continue
        x0, y0, x1, y1 = (max(0, int(v)) for v in b)
        band = a[y0:max(y0 + 1, y1), x0:max(x0 + 1, x1)]
        if band.size == 0:
            info.append((t, b, None, None, False))
            continue
        lum = band.mean(2)
        top = float(np.percentile(lum, 92))
        bright = lum >= top
        sat = float((band.max(2) - band.min(2))[bright].mean()) if bright.any() else 0.0
        h = max(4, y1 - y0)
        ring = _gold_rule(a, range(y0 - int(0.7 * h), y0)) > 0.35 and _gold_rule(a, range(y1, y1 + int(0.7 * h))) > 0.35
        info.append((t, b, top, sat, ring))
    plain = [i[2] for i in info if i[2] is not None and i[3] < 60]          # не цветные строки (не имя)
    ref = max(plain) if plain else 255
    out, dropped = [], 0
    for t, b, top, sat, ring in info:
        grey = top is not None and sat < 60 and (top < 170 or top < 0.72 * ref)
        if ring or grey:
            dropped += 1
            continue
        out.append((t, b))
    if dropped and len(out) == 1:
        t = out[0][0].strip()
        if len(t.split()) <= 4 and not re.search(r"[.!?…,:;]", t):
            return []                    # осталось только имя над вариантами — реплики нет
    return out


def ocr_boxes(img):
    """Строки текста с рамками (для поиска подсказки под мышкой): [(текст, (x0, y0, x1, y1))]."""
    with _ocr_lock:
        raw = _ocr_raw(img)
    clean, out = [], []
    for t, b in raw:
        ln = _clean_line(t, clean)
        if ln and b:
            clean.append(ln)
            out.append((ln, b))
    return out
