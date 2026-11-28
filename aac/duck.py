"""Приглушение игры, пока звучит озвучка: громкость только процесса игры (микшер Windows), потом — обратно.

Трогаем ТОЛЬКО громкость процесса текущей игры в микшере Windows (не устройства, не SteelSeries Sonar и
другие программы). Исходная громкость запоминается один раз и записывается в файл: даже если программу
закроют или она упадёт, пока игра приглушена, при следующем запуске громкость игры вернётся."""
import json
import os
import threading

from . import config, core

_lock = threading.Lock()
_saved = {}          # имя процесса игры → его громкость до приглушения
_on = False


def _file():
    return os.path.join(config.APP_DIR, "duck_restore.json")


def _store():
    try:
        if _saved:
            with open(_file(), "w", encoding="utf-8") as f:
                json.dump(_saved, f)
        elif os.path.exists(_file()):
            os.remove(_file())
    except Exception:
        pass


def _game_names():
    from . import profiles
    p = profiles.all_profiles().get(core.active_profile) if core.active_profile else None
    if not p:
        return [], ""
    return [e.lower() for e in p.get("exes", [])], (p.get("match") or "").lower()


def _all_sessions():
    from pycaw.pycaw import AudioUtilities           # Windows; без pycaw просто не приглушаем
    out = []
    for s in AudioUtilities.GetAllSessions():
        pr = s.Process
        if not pr or pr.pid == os.getpid():
            continue
        try:
            out.append(((pr.name() or "").lower(), s))
        except Exception:
            continue
    return out


def _sessions():
    exes, match = _game_names()
    if not exes and not match:
        return []
    return [(n, s) for n, s in _all_sessions() if n in exes or (match and len(match) >= 4 and match in n)]


def _restore_all():
    """Вернуть громкость всем приглушённым процессам (по имени — переживает перезапуск игры и программы)."""
    if not _saved:
        return
    for name, s in _all_sessions():
        if name in _saved:
            try:
                s.SimpleAudioVolume.SetMasterVolume(float(_saved[name]), None)
            except Exception:
                pass
    _saved.clear()
    _store()


def _worker(down):
    global _on
    try:
        import comtypes
        comtypes.CoInitialize()
    except Exception:
        pass
    with _lock:
        if down == _on:
            return
        try:
            if down:
                for name, s in _sessions():
                    try:
                        v = s.SimpleAudioVolume
                        if name not in _saved:                 # исходную громкость запоминаем один раз —
                            _saved[name] = v.GetMasterVolume()  # иначе приглушение «копилось» бы до нуля
                        v.SetMasterVolume(_saved[name] * config.TTS_DUCK_LEVEL, None)
                    except Exception:
                        continue
                _store()
            else:
                _restore_all()
            _on = down
        except Exception as e:
            print("duck:", e)
            _on = down


def set(down):
    """down=True — приглушить игру, False — вернуть громкость. Не блокирует поток озвучки."""
    if os.name != "nt" or (down and not config.TTS_DUCK):
        return
    if down == _on:
        return
    threading.Thread(target=_worker, args=(bool(down),), daemon=True).start()


def restore_now():
    """При выходе из программы и при запуске (если в прошлый раз закрылась, пока игра была приглушена)."""
    global _on
    try:
        import comtypes
        comtypes.CoInitialize()
    except Exception:
        pass
    with _lock:
        if not _saved:
            try:
                with open(_file(), encoding="utf-8") as f:
                    _saved.update({str(k): float(v) for k, v in json.load(f).items()})
            except Exception:
                pass
        if _saved:
            names = ", ".join(_saved)
            try:
                _restore_all()
                core.log(f"Громкость игры возвращена ({names})", "ok")
            except Exception as e:
                print("duck restore:", e)
        _on = False
