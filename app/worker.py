"""Работни нишки.

- WORKERS нишки обработват "нови" файлове, всяка взима цяла папка наведнъж
  (така разпознаването по албум в папката работи и няма конкуренция за една папка).
- Shazam (бавната фаза) се пуска само от една нишка наведнъж и само когато няма нови.
- Заявките към MusicBrainz/Discogs/Deezer са с общи ограничители, така че паралелността
  не нарушава лимитите им - просто докато една нишка чака MB, друга смята отпечатък и т.н.
"""
import logging
import os
import threading
import time

from . import config, db, pipeline, sources

log = logging.getLogger("worker")

state = {"current": {}, "last_scan": None, "paused": False}
_wake = threading.Event()
_claim_lock = threading.Lock()
_shazam_lock = threading.Lock()
_stats = {"done": 0, "t0": time.time()}
_stats_lock = threading.Lock()


def wake():
    _wake.set()


def _claim_folder():
    """Взима всички нови файлове от първата папка (по азбучен ред) и ги маркира 'working'."""
    with _claim_lock:
        # ръчно въведените ("Търси с тези данни") - веднага, преди всичко останало
        hint = db.one("SELECT path FROM files WHERE status='new' AND source='hint' LIMIT 1")
        if hint:
            db.update_file(hint["path"], status="working")
            return [hint["path"]]
        row = db.one("SELECT path FROM files WHERE status='new' ORDER BY path LIMIT 1")
        if not row:
            return []
        d = os.path.dirname(row["path"])
        rows = db.q("SELECT path FROM files WHERE status='new' AND path > ? AND path < ? ORDER BY path",
                    (d + "/", d + "0"))
        paths = [r["path"] for r in rows if os.path.dirname(r["path"]) == d][:50] or [row["path"]]
        for p in paths:
            db.update_file(p, status="working")
        return paths


def _count(path, t, name):
    r = db.one("SELECT status, source FROM files WHERE path=?", (path,))
    st = f"{r['status']}/{r['source'] or '-'}" if r else "?"
    log.info("%-22s %5.1fs  %s", st, time.time() - t, os.path.basename(path))
    with _stats_lock:
        _stats["done"] += 1
        n = _stats["done"]
    if n % 100 == 0:
        c = db.counts()
        rate = n / max((time.time() - _stats["t0"]) / 60, 0.01)
        log.info("прогрес: %.0f файла/мин · нови %d · сигурни %d · чакат Shazam %d · чакат MB %d · "
                 "неразпознати %d · грешки %d · приложени %d", rate,
                 c.get("new", 0) + c.get("working", 0), c.get("identified", 0), c.get("pending_shazam", 0),
                 c.get("waiting_mb", 0), c.get("unmatched", 0), c.get("error", 0), c.get("applied", 0))


def _process(path, slow, name):
    state["current"][name] = path
    t = time.time()
    try:
        if slow:
            pipeline.identify_slow(path)
            state["shazam_fail"] = 0
        else:
            pipeline.identify(path)
    except sources.MBUnavailable:
        db.update_file(path, status="pending_shazam" if slow else "new")   # обратно в опашката
        return
    except sources.ShazamUnavailable:
        n = state["shazam_fail"] = state.get("shazam_fail", 0) + 1
        wait = min(60 * 2 ** n, 3600)          # 2, 4, 8 ... до 60 мин
        state["shazam_until"] = time.time() + wait
        db.update_file(path)                    # отива накрая на опашката
        log.warning("Shazam не отговаря - Shazam пауза %d мин (другото продължава)", wait // 60)
        return
    except Exception as e:
        log.exception("identify failed: %s", path)
        db.update_file(path, status="error", note=str(e))
    finally:
        state["current"].pop(name, None)
    _count(path, t, name)


def _worker(name):
    while True:
        try:
            if state["paused"] or time.time() < sources.mb_state["down_until"]:
                time.sleep(5)
                continue
            # ръчно въведените, които чакат Shazam - без да чакат всички нови
            if time.time() >= state.get("shazam_until", 0) and \
                    db.one("SELECT 1 FROM files WHERE status='pending_shazam' AND source='hint' LIMIT 1") and \
                    _shazam_lock.acquire(blocking=False):
                try:
                    row = db.one("SELECT path FROM files WHERE status='pending_shazam' AND source='hint' LIMIT 1")
                    if row:
                        _process(row["path"], True, name)
                        continue
                finally:
                    _shazam_lock.release()
            paths = _claim_folder()
            if paths:
                for p in paths:
                    _process(p, False, name)
                continue
            # няма нови -> Shazam (само една нишка наведнъж)
            if time.time() >= state.get("shazam_until", 0) and _shazam_lock.acquire(blocking=False):
                try:
                    row = db.one("SELECT path FROM files WHERE status='pending_shazam' ORDER BY updated LIMIT 1")
                    if row:
                        _process(row["path"], True, name)
                        continue
                finally:
                    _shazam_lock.release()
        except Exception:
            log.exception("worker %s error", name)
        _wake.wait(timeout=30)
        _wake.clear()


def _scheduler():
    last_scan = 0.0
    last_mb = time.time()          # първата проверка на MB опашката - след интервала, не при старт
    last_probe = 0.0
    while True:
        try:
            now = time.time()
            since = sources.mb_state.get("since") or now
            if sources.mb_state["down_until"] > now and now - since > 60 and now - last_probe > 120:
                last_probe = now
                if sources.mb_probe():
                    wake()
            if state.pop("force_scan", False) or now - last_scan > config.SCAN_INTERVAL:
                pipeline.scan()
                last_scan = now
                state["last_scan"] = now
                wake()
            if now - last_mb > config.MB_RECHECK_INTERVAL:
                pipeline.recheck_in_background()
                last_mb = now
        except Exception:
            log.exception("scheduler error")
        time.sleep(20)


def start():
    # файлове, останали "working" от прекъснато пускане -> отново "new"
    db.ex("UPDATE files SET status='new' WHERE status='working'")
    threading.Thread(target=_scheduler, daemon=True, name="scheduler").start()
    def _names():
        pipeline.repair_empty_names()
        pipeline.refresh_artist_names()
        pipeline.fix_names()
    threading.Thread(target=_names, daemon=True, name="names").start()
    for i in range(config.WORKERS):
        threading.Thread(target=_worker, args=(f"w{i + 1}",), daemon=True, name=f"w{i + 1}").start()
    log.info("стартирани %d работни нишки; Discogs: %s; AcoustID: %s", config.WORKERS,
             "да" if config.DISCOGS_TOKEN else "НЕ (няма DISCOGS_TOKEN)",
             "да" if config.ACOUSTID_API_KEY else "НЕ (няма ACOUSTID_API_KEY)")
