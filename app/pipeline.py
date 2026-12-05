"""Логиката: разпознаване -> обогатяване -> решение -> (прилагане)."""
import difflib
import logging
import os
import re
import threading
import time

from . import config, db, filetools, sources, tags, translit

log = logging.getLogger("pipeline")

FIELDS = ("artist", "title", "album", "album_artist", "year", "track", "disc", "genre",
          "isrc", "cover_url", "deezer_track_id", "deezer_album_id", "upc",
          "mb_recording_id", "mb_release_id", "mb_releasegroup_id", "mb_artist_id", "mb_track_id")


# ------------------------------------------------------------------ scan
def scan():
    seen = 0
    dupes = os.path.normpath(filetools.DUPES_DIR)
    for root, dirs, files in os.walk(config.MUSIC_DIR):
        dirs[:] = [d for d in dirs if os.path.normpath(os.path.join(root, d)) != dupes]
        for fn in files:
            if not fn.lower().endswith(config.EXTENSIONS):
                continue
            p = os.path.join(root, fn)
            try:
                mt = os.path.getmtime(p)
            except OSError:
                continue
            seen += 1
            row = db.one("SELECT mtime, status FROM files WHERE path=?", (p,))
            if row is None:
                db.ex("INSERT INTO files(path, mtime, status, updated) VALUES(?,?, 'new', ?)",
                      (p, mt, time.time()))
    # файлове, които Lidarr е преместил -> махаме ги от базата
    for r in db.q("SELECT path FROM files"):
        if not os.path.exists(r["path"]):
            db.ex("DELETE FROM files WHERE path=?", (r["path"],))
    log.info("scan: %d files in %s", seen, config.MUSIC_DIR)


# ------------------------------------------------------------------ helpers
def _credit(ac):
    """Име на изпълнителя от MB artist-credit. Ако в изданието е отпечатан на латиница
    ("Sofi Marinova"), а официалното име в MB е на кирилица ("Софи Маринова") - взима кирилицата."""
    parts = []
    for a in ac or []:
        name = a.get("name") or ""
        canon = (a.get("artist") or {}).get("name") or name
        if (translit.is_latin(name) and translit.is_cyrillic(canon)
                and not translit.is_serbian(canon) and not translit.is_serbian(name)):
            name = canon
        parts.append(name + (a.get("joinphrase") or ""))
    return "".join(parts)


def _from_mb_release(rel, recording_id):
    """Попълва полета от MB release за конкретния recording."""
    out = {"mb_release_id": rel["id"], "album": rel.get("title"),
           "year": (rel.get("date") or "")[:4] or None}
    if (rel.get("cover-art-archive") or {}).get("front"):
        out["cover_url"] = f"https://coverartarchive.org/release/{rel['id']}/front-500"
    rg = rel.get("release-group") or {}
    out["mb_releasegroup_id"] = rg.get("id")
    ac = rel.get("artist-credit") or []
    if ac:
        out["album_artist"] = _credit(ac)
    for medium in rel.get("media", []):
        for t in medium.get("tracks", []) or []:
            rec = t.get("recording") or {}
            if rec.get("id") == recording_id:
                out["track"] = t.get("position")
                out["disc"] = medium.get("position")
                out["mb_track_id"] = t.get("id")
                out["title"] = rec.get("title") or t.get("title")
                tac = rec.get("artist-credit") or t.get("artist-credit") or ac
                out["artist"] = _credit(tac)
                if tac:
                    out["mb_artist_id"] = tac[0]["artist"]["id"]
                isrcs = rec.get("isrcs") or []
                if isrcs:
                    out["isrc"] = isrcs[0]
    return out


def _pick_release(recording):
    rels = recording.get("releases") or []
    rels = sorted(rels, key=lambda r: (r.get("status") != "Official", r.get("date") or "9999"))
    return rels[0]["id"] if rels else None


def _from_deezer(track, album):
    out = {"deezer_track_id": str(track["id"]), "title": track.get("title"),
           "artist": (track.get("artist") or {}).get("name"),
           "isrc": track.get("isrc"),
           "track": track.get("track_position"), "disc": track.get("disk_number")}
    if album:
        out.update({
            "deezer_album_id": str(album["id"]), "album": album.get("title"),
            "album_artist": (album.get("artist") or {}).get("name"),
            "year": (album.get("release_date") or "")[:4] or None,
            "upc": album.get("upc"), "cover_url": album.get("cover_xl"),
            "genre": ((album.get("genres") or {}).get("data") or [{}])[0].get("name"),
        })
    return out


def _best_deezer(results, artist, title, duration):
    """Избира най-добрия резултат от търсене в Deezer."""
    best, best_score = None, -1
    na, nt = translit.norm(artist), translit.norm(title)
    for r in results:
        sc = 0
        if translit.norm(r.get("title")) == nt or translit.norm(r.get("title_short")) == nt:
            sc += 2
        if translit.norm((r.get("artist") or {}).get("name")) == na:
            sc += 2
        if duration and r.get("duration") and abs(r["duration"] - duration) <= config.DURATION_TOLERANCE:
            sc += 2
        if (r.get("album") or {}).get("record_type") == "album":
            sc += 0.5
        if sc > best_score:
            best, best_score = r, sc
    return best, best_score


_pa_cache = {}


def preferred_artist(name, title=None):
    """Латинско име -> кирилица (кеширано за целия процес, вкл. отрицателните резултати).
    title помага за чуждите изпълнители: английско заглавие -> оставя латиницата (Pantera)."""
    if not name:
        return name, None, True
    if translit.is_cyrillic(name):
        return name, _artist_id_cyr(name), True
    if translit.is_serbian(name) or translit.is_serbian(title):
        return name, None, True          # сръбска/хърватска песен: остава на латиница
    english = translit.is_english(title)
    k = (translit.norm(name), english)
    if k in _pa_cache:
        return _pa_cache[k]
    r = _preferred_artist(name, english)
    if len(_pa_cache) > 5000:
        _pa_cache.clear()
    _pa_cache[k] = r
    return r


_cyr_cache = {}


def _artist_id_cyr(name):
    """MBID на изпълнител с кирилско име (точно съвпадение), кеширано."""
    k = translit.norm(name)
    if k not in _cyr_cache:
        hit = sources.mb_artist_exact(name, countries=None)
        _cyr_cache[k] = hit[1] if hit else None
    return _cyr_cache[k]


def _preferred_artist(name, english=False):
    if not translit.is_latin(name):
        return name, None, True
    key = translit.norm(name)
    a = db.one("SELECT preferred, mb_artist_id FROM artist_alias WHERE latin=?", (key,))
    # ръчно зададените (без mbid) важат винаги; автоматичните - само за български песни
    if a and (not a["mb_artist_id"] or not english):
        return a["preferred"], a["mb_artist_id"], True
    if english:
        # английско заглавие: чужд изпълнител, ако MB или Deezer го познават с това име
        hit = sources.mb_artist_lookup(name, english=True)
        if hit and translit.is_latin(hit[0]):
            return hit[0], hit[1], True
        for d in sources.deezer_artist_search(name):
            if translit.norm(d.get("name")) == key and (d.get("nb_fan") or 0) >= 1000:
                return name, None, True
        if hit:
            return hit[0], hit[1], False      # кирилски с такъв псевдоним - за преглед
        return name, None, True
    hit = sources.mb_artist_lookup(name)
    if hit:
        if translit.is_cyrillic(hit[0]):
            db.ex("INSERT OR REPLACE INTO artist_alias(latin, preferred, mb_artist_id) VALUES(?,?,?)",
                  (key, hit[0], hit[1]))
        return hit[0], hit[1], True
    # кирилски вариант, който съществува в MB като български изпълнител
    for cand in translit.candidates(name, limit=4):
        hit = sources.mb_artist_exact(cand)
        if hit:
            db.ex("INSERT OR REPLACE INTO artist_alias(latin, preferred, mb_artist_id) VALUES(?,?,?)",
                  (key, hit[0], hit[1]))
            return hit[0], hit[1], True
    # чужд изпълнител, който Deezer познава с това име (и има публика) -> оставяме латиницата
    for d in sources.deezer_artist_search(name):
        if translit.norm(d.get("name")) == key and (d.get("nb_fan") or 0) >= 1000:
            return name, None, True
    # проверка в Deezer за кирилски вариант
    for cand in translit.candidates(name, limit=6):
        for d in sources.deezer_artist_search(cand):
            if translit.norm(d.get("name")) == translit.norm(cand):
                return cand, None, False   # вероятно, но го пращаме за преглед
    return name, None, False


def cyrillize_titles(res):
    """Ако изпълнителят е на кирилица, а заглавието/албумът на латиница (шльокавица) -> кирилица.
    Английските заглавия ("The King", "Best Video Selection 2") остават както са.
    Връща списък с бележки; празен = всичко е сигурно."""
    notes = []
    if not translit.is_cyrillic(res.get("artist")) or res.get("mb_recording_id"):
        return notes
    if translit.is_serbian(res.get("artist")) or any(translit.is_serbian(res.get(k)) for k in ("title", "album")):
        return notes
    for k in ("title", "album"):
        v = res.get(k)
        if not v or not translit.is_latin(v) or translit.is_english(v):
            continue
        what = "заглавие" if k == "title" else "албум"
        new, ok = translit.text_to_cyrillic(v)
        res[k] = new
        if not ok:
            notes.append(f"{what}: провери „{new}“ (от „{v}“)")
    return notes


# ------------------------------------------------------------------ identify
_sz_errors = {}


def _hints_from_file(path, old_a, old_t):
    """Изпълнител/заглавие от таговете или от името на файла (без водни знаци)."""
    fa, ft = tags.guess_from_filename(path)
    a = tags.clean(old_a) if not tags.is_missing(old_a) else fa
    t = tags.clean(old_t) if not tags.is_missing(old_t) else ft
    if t and " - " in t and (not a or a == fa):        # "Galena - Razdavai se" в заглавието
        a2, t2 = t.split(" - ", 1)
        a, t = a or a2.strip(), t2.strip()
    return a, t


_GENERIC = re.compile(r"^(music|mp3|flac|cd ?\d*|disc ?\d*|various|va|сборни|\d+\.?\s*ungrouped|new folder|нова папка)$", re.I)


def _folder_artists(path):
    """Имената на папката и на папката над нея - възможни изпълнители (проверяват се с дължината в MB)."""
    out = []
    d = os.path.dirname(path)
    for _ in range(2):
        name = os.path.basename(d)
        if not name or os.path.normpath(d) == os.path.normpath(config.MUSIC_DIR):
            break
        name = re.sub(r"^\d{4}\s*[-–]\s*|\s*[\(\[]\d{4}[\)\]]\s*$", "", name).strip()
        if name and not _GENERIC.match(name) and " - " not in name:
            out.append(name)
        d = os.path.dirname(d)
    return out


def _mb_find(artist, title, isrc, dur):
    """Търси запис в MusicBrainz: по ISRC, после с ЕДНА заявка по изпълнител + заглавие
    (латиница и кирилица наведнъж). Връща recording MBID или None."""
    if isrc:
        for r in sources.mb_recordings_by_isrc(isrc):
            ln = r.get("length")
            if not dur or not ln or abs(ln / 1000 - dur) <= config.DURATION_TOLERANCE * 2:
                return r["id"]
    if not (artist and title):
        return None
    artists, titles = [artist], [title]
    # "Deep Zone Project & Aia", "X feat. Y" -> и само първият изпълнител
    main = re.split(r"\s+(?:feat\.?|ft\.?|featuring|&|и|vs\.?|x)\s+|,\s*", artist, flags=re.I)[0].strip()
    if main and main != artist:
        artists.append(main)
    plain = sources.album_key(title)          # без "(remix)", "(live)" ...
    if plain and plain != title:
        titles.append(plain)
    for a in list(artists):
        if translit.is_latin(a):
            artists.append(translit.text_to_cyrillic(a)[0])
    if translit.is_latin(artist):
        a = db.one("SELECT preferred FROM artist_alias WHERE latin=?", (translit.norm(artist),))
        if a:
            artists.append(a["preferred"])
    for t in list(titles):
        if translit.is_latin(t):
            titles.append(translit.text_to_cyrillic(t)[0])
    return sources.mb_recording_by_names(artists, titles, dur, tolerance=config.DURATION_TOLERANCE)


def _save_mb_hit(path, res, source, note):
    status = "identified"
    db.update_file(path, status=status, source=source, confidence="high",
                   note="; ".join(note) or None, **{k: res.get(k) for k in FIELDS})
    if not config.DRY_RUN:
        apply(path)


def _siblings(path):
    """Другите файлове от същата папка (без подпапките)."""
    d = os.path.dirname(path)
    rows = db.q("SELECT * FROM files WHERE path > ? AND path < ?", (d + "/", d + "0"))
    return [r for r in rows if os.path.dirname(r["path"]) == d and r["path"] != path]


def _try_siblings(path, title, dur, artist=None):
    """Ако друга песен от папката вече е разпозната, търсим тази в същия албум (без Shazam)."""
    if not title or not dur:
        return False
    sib = _siblings(path)
    track = tags.track_from_filename(path)
    # а) албум в MusicBrainz
    seen = []
    for r in sib:
        rid = r["mb_release_id"]
        if rid and rid not in seen and len(seen) < 4:
            seen.append(rid)
            res = {"title": title, "track": track, "duration": dur}
            if _attach_mb(res, rid):
                _save_mb_hit(path, res, "folder", ["MusicBrainz (по албума на другите песни в папката)"])
                return True
    # б) албум в Deezer (още не е в MB)
    seen = []
    for r in sib:
        aid = r["deezer_album_id"]
        if not aid or str(aid).startswith("dc:") or aid in seen or len(seen) >= 3:
            continue
        seen.append(aid)
        album = sources.deezer_album_cached(aid) or {}
        want = {_title_key(title)}
        if translit.is_latin(title):
            want.add(_title_key(translit.text_to_cyrillic(title)[0]))
        for t in ((album.get("tracks") or {}).get("data") or []):
            if (({_title_key(t.get("title")), _title_key(t.get("title_short"))} & want
                 or translit.same_title(t.get("title_short") or t.get("title"), title))
                    and t.get("duration") and abs(t["duration"] - dur) <= config.DURATION_TOLERANCE):
                dz = sources.deezer_track(t["id"]) or t
                _finish(path, {}, ["по албума на другите песни в папката"], "folder", dz, dur,
                        artist, title)
                return True
    return False


def _dc_name(n):
    return re.sub(r"\s*\(\d+\)$", "", (n or "").replace("*", "")).strip()


def _dc_dur(s):
    m = re.match(r"^(\d+):(\d{2})$", (s or "").strip())
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None


def _try_discogs(path, artist, title, dur, mb_only=False):
    """Discogs: първо като мост към MusicBrainz (MB изданията често имат линк към Discogs),
    после като източник на данни (оригинални издания, често на кирилица).
    Връща True, ако файлът е обработен."""
    if not config.DISCOGS_TOKEN or not title:
        return False
    queries = [(artist, title)]
    if translit.is_latin(title):
        queries.append((translit.text_to_cyrillic(artist)[0] if artist and translit.is_latin(artist) else artist,
                        translit.text_to_cyrillic(title)[0]))
    want = {_title_key(title)} | ({_title_key(translit.text_to_cyrillic(title)[0])} if translit.is_latin(title) else set())
    checked = set()
    for qa, qt in queries:
        for hit in sources.discogs_search(qa, qt)[:3]:
            if hit["id"] in checked:
                continue
            checked.add(hit["id"])
            rel = sources.discogs_release(hit["id"])
            if not rel:
                continue
            tr = None
            for t in rel.get("tracklist", []):
                if t.get("type_", "track") != "track":
                    continue
                if _title_key(t.get("title")) in want or translit.same_title(sources.album_key(t.get("title")), title):
                    td = _dc_dur(t.get("duration"))
                    if td and dur and abs(td - dur) > config.DURATION_TOLERANCE * 2:
                        continue
                    tr = (t, td)
                    break
            if not tr:
                continue
            t, td = tr
            # мост към MusicBrainz
            rid = sources.mb_release_by_url(f"dc:{rel['id']}")
            if rid:
                res = {"title": t["title"], "duration": dur,
                       "track": int(t["position"]) if str(t.get("position", "")).isdigit() else None}
                if _attach_mb(res, rid):
                    _save_mb_hit(path, res, "discogs", ["Discogs → MusicBrainz"])
                    return True
            if mb_only:
                continue
            # без MB: данни от Discogs - ако дължината съвпада, или (без дължина в Discogs)
            # ако и изпълнителят съвпада
            arts = rel.get("artists") or []
            if not (td and dur):
                if not (artist and arts and translit.same_title(_dc_name(arts[0]["name"]), artist, 0.8)):
                    continue
            res = {
                "artist": _dc_name(arts[0]["name"]) if arts else artist,
                "album_artist": _dc_name(arts[0]["name"]) if arts else None,
                "title": t["title"], "album": rel.get("title"),
                "year": str(rel.get("year")) if rel.get("year") else None,
                "track": int(t["position"]) if str(t.get("position", "")).isdigit() else None,
                "cover_url": ((rel.get("images") or [{}])[0]).get("uri"),
                "upc": next((i.get("value") for i in rel.get("identifiers", []) if i.get("type") == "Barcode"), None),
                "deezer_album_id": f"dc:{rel['id']}",
            }
            _finish_discogs(path, res, rel)
            return True
    return False


def _finish_discogs(path, res, rel):
    note = ["Discogs"]
    orig = res.get("artist")
    name, mbid, sure = preferred_artist(orig, res.get("title"))
    if name != orig:
        db.update_file(path, src_artist=orig)
        note.append(f"изпълнител: {orig} → {name}")
        if res.get("album_artist") in (None, orig):
            res["album_artist"] = name
        res["artist"] = name
    if mbid:
        res["mb_artist_id"] = mbid
    if not sure:
        db.update_file(path, src_artist=orig)
        note.append("потвърди изписването на изпълнителя")
    note += cyrillize_titles(res)
    key = res["deezer_album_id"]
    if not db.one("SELECT 1 FROM mb_queue WHERE deezer_album_id=?", (key,)):
        db.ex("INSERT INTO mb_queue(deezer_album_id, artist, album, upc, year, tracks, added) VALUES(?,?,?,?,?,?,?)",
              (key, res.get("album_artist") or res.get("artist"), res.get("album"), res.get("upc"),
               res.get("year"), len(rel.get("tracklist") or []), time.time()))
    note.append("албумът (от Discogs) е в опашката за MusicBrainz")
    db.update_file(path, status="waiting_mb", source="discogs", confidence="low",
                   note="; ".join(note), **{k: res.get(k) for k in FIELDS})


def identify(path):
    """Бърза фаза: MusicBrainz по звука и по име. Без Shazam -> статус 'pending_shazam'."""
    old_a, old_t, old_al = tags.read(path)
    row = db.one("SELECT source, artist, title, album FROM files WHERE path=?", (path,))
    manual = row and row["source"] == "hint"
    db.update_file(path, old_artist=old_a, old_title=old_t, old_album=old_al)
    fp, dur = sources.fingerprint(path)
    db.update_file(path, fingerprint=fp, duration=dur)
    if not fp and not dur:
        db.update_file(path, status="error", note=filetools.format_note(path))
        return
    res = {}

    # 1) MusicBrainz по звука (AcoustID)
    hit = sources.acoustid_lookup(fp, dur) if fp else None
    if hit and _attach_recording(res, hit[0]):
        return _save_mb_hit(path, res, "acoustid", ["MusicBrainz (по звука)"])

    hint_a, hint_t = _hints_from_file(path, old_a, old_t)
    if manual:
        hint_a, hint_t = row["artist"] or hint_a, row["title"] or hint_t

    # 1б) ръчно въведен албум: изданието в MB по изпълнител + албум, песента по заглавие
    if manual and row["album"] and hint_a and hint_t:
        for rid in sources.mb_releases_by_name(hint_a, row["album"]):
            res = {"title": hint_t, "duration": dur, "track": tags.track_from_filename(path)}
            if _attach_mb(res, rid):
                return _save_mb_hit(path, res, "mb-name", ["MusicBrainz (по въведения албум)"])
        res = {}

    # 2) по албума на другите песни в папката (без заявки, ако албумът вече е зареден)
    if _try_siblings(path, hint_t, dur, hint_a):
        return

    # 2б) MusicBrainz по таговете / името на файла (българските - на кирилица)
    rec_id = _mb_find(hint_a, hint_t, None, dur) if dur else None
    # без изпълнител: името на папката (".../Nirvana/Marigold.mp3", ".../Nirvana/Nevermind/01 x.mp3")
    if not rec_id and dur and hint_t and not hint_a:
        for folder in _folder_artists(path):
            rec_id = _mb_find(folder, hint_t, None, dur)
            if rec_id:
                hint_a = folder
                break
    if rec_id and _attach_recording(res, rec_id):
        return _save_mb_hit(path, res, "mb-name", ["MusicBrainz (по име, дължината съвпада)"])
    # 2в) Discogs по името (само ако дължината потвърждава)
    if hint_a and hint_t and _try_discogs(path, hint_a, hint_t, dur):
        return

    fa, ft = tags.guess_from_filename(path)
    db.update_file(path, status="pending_shazam", artist=hint_a or fa, title=hint_t or ft,
                   note="чака Shazam")


def identify_slow(path):
    """Бавна фаза: Shazam -> MusicBrainz -> Deezer."""
    row = db.one("SELECT * FROM files WHERE path=?", (path,))
    if not row or not os.path.exists(path):
        return
    old_a, old_t = row["old_artist"], row["old_title"]
    dur = row["duration"]
    hint_a, hint_t = _hints_from_file(path, old_a, old_t)
    if row["source"] == "hint":
        hint_a, hint_t = row["artist"] or hint_a, row["title"] or hint_t
    res, note = {}, []
    if _try_siblings(path, hint_t, dur, hint_a):
        return

    # 3) Shazam -> MusicBrainz
    try:
        sz = sources.shazam(path, dur)
    except sources.UnreadableFile:
        db.update_file(path, status="error", note=filetools.format_note(path))
        return
    source = None
    if sz:
        source = "shazam"
        res.update({k: v for k, v in sz.items() if v})
        rec_id = _mb_find(sz["artist"], sz["title"], sz.get("isrc"), dur)
        if rec_id and _attach_recording(res, rec_id):
            return _save_mb_hit(path, res, "shazam", ["Shazam → MusicBrainz"])
        hint_a, hint_t = sz["artist"], sz["title"]
    elif hint_t:
        source = "tags"
        note.append("Shazam не я разпозна; търсено по тагове/име на файл")

    # 3б) Discogs -> MusicBrainz (по линка към Discogs в MB)
    if sz:
        dc = _try_discogs(path, sz["artist"], sz["title"], dur, mb_only=True)
        if dc:
            return

    # 4) Deezer -> MusicBrainz, после Discogs, накрая "чака MB"
    if not sz and hint_t and _try_discogs(path, hint_a, hint_t, dur):
        return
    _finish(path, res, note, source, None, dur, hint_a, hint_t)


def _finish(path, res, note, source, dz_track, dur, hint_a, hint_t):
    """Deezer -> MusicBrainz; ако не е в MB -> 'чака MB' (с кирилица за българските)."""
    # 4) Deezer -> MusicBrainz (по линка/баркода на албума)
    if not dz_track and res.get("isrc"):
        dz_track = sources.deezer_by_isrc(res["isrc"])
    if not dz_track and hint_t:
        queries = [(hint_a or "", hint_t)]
        if hint_a and translit.is_latin(hint_a):
            queries += [(c, hint_t) for c in translit.candidates(hint_a, 3)]
        if translit.is_latin(hint_t):
            queries += [(qa, translit.text_to_cyrillic(hint_t)[0]) for qa, _ in list(queries)[:2]]
        for qa, qt in queries:
            best, score = _best_deezer(sources.deezer_search(qa, qt), qa, qt, dur)
            if best and score >= 4:
                dz_track = sources.deezer_track(best["id"]) or best
                break
    if dz_track:
        album = sources.deezer_album((dz_track.get("album") or {}).get("id"))
        sz_year = res.get("year")
        res.update({k: v for k, v in _from_deezer(dz_track, album).items() if v})
        years = [y for y in (str(sz_year or "")[:4], str(res.get("year") or "")[:4]) if y.isdigit()]
        if years:
            res["year"] = min(years)
        dz_dur = dz_track.get("duration")
        if not (dur and dz_dur and abs(dz_dur - dur) <= config.DURATION_TOLERANCE):
            note.append(f"дължината се разминава ({dur and int(dur)}s / Deezer {dz_dur}s)")
        if not source:
            source = "deezer"
        res["duration"] = dur
        for rid in _mb_release_candidates(res.get("deezer_album_id"), res.get("upc"),
                                          res.get("album_artist") or res.get("artist"), res.get("album")):
            if _attach_mb(res, rid):
                return _save_mb_hit(path, res, source, ["Deezer → MusicBrainz (албум)"])
        # Deezer дава латиница -> опит отново в MB с кирилица
        rec_id = _mb_find(res.get("artist"), res.get("title"), res.get("isrc"), dur)
        if rec_id and _attach_recording(res, rec_id):
            return _save_mb_hit(path, res, source, ["Deezer → MusicBrainz (кирилица)"])
    elif source == "shazam" and _try_discogs(path, res.get("artist"), res.get("title"), dur):
        return
    elif source == "tags":
        res.setdefault("artist", hint_a)
        res.setdefault("title", hint_t)

    if not source or not (res.get("artist") and res.get("title")):
        fa, ft = tags.guess_from_filename(path)
        db.update_file(path, status="unmatched", source=source,
                       artist=res.get("artist") or fa, title=res.get("title") or ft,
                       note="; ".join(note) or "не е разпозната")
        return

    # 5) Няма я в MusicBrainz: данни от Shazam/Deezer, българските -> на кирилица
    orig = res.get("artist")
    name, mbid, sure = preferred_artist(orig, res.get("title"))
    if name != orig or not sure:
        db.update_file(path, src_artist=orig)
    if name != orig:
        note.append(f"изпълнител: {res['artist']} → {name}")
        if res.get("album_artist") in (None, res.get("artist")):
            res["album_artist"] = name
        res["artist"] = name
    if mbid:
        res["mb_artist_id"] = mbid
    if not sure:
        note.append("потвърди изписването на изпълнителя")
    note += cyrillize_titles(res)

    if res.get("year"):
        try:
            if int(str(res["year"])[:4]) > time.localtime(os.path.getmtime(path)).tm_year:
                note.append(f"година {res['year']} е от дигитално преиздаване — махната")
                res["year"] = None
        except (ValueError, OSError):
            pass

    if res.get("deezer_album_id"):
        _queue_album(res)
        note.append("албумът е в опашката за MusicBrainz")
    else:
        note.append("няма албум в Deezer — добави я в MusicBrainz ръчно")
    db.update_file(path, status="waiting_mb", source=source, confidence="low",
                   note="; ".join(note) or None, **{k: res.get(k) for k in FIELDS})


def _title_key(t):
    return translit.norm(sources.album_key(t))


def _attach_mb(res, release_id):
    """Намира песента в изданието: по ISRC, после по заглавие (+ дължина), накрая по позиция,
    ако и заглавието прилича."""
    rel = sources.mb_release(release_id)
    if not rel:
        return False
    want_t = _title_key(res.get("title"))
    want_t_cyr = _title_key(translit.text_to_cyrillic(res["title"])[0]) if translit.is_latin(res.get("title")) else want_t
    dur = res.get("duration")
    best = None
    for medium in rel.get("media", []):
        for t in medium.get("tracks", []) or []:
            rec = t.get("recording") or {}
            if res.get("isrc") and res["isrc"] in (rec.get("isrcs") or []):
                best = (0, rec["id"]); break
            tk = _title_key(rec.get("title") or t.get("title"))
            ln = (t.get("length") or rec.get("length") or 0) / 1000
            dur_ok = not dur or not ln or abs(ln - dur) <= config.DURATION_TOLERANCE * 2
            if tk and tk in (want_t, want_t_cyr) and dur_ok:
                best = min(best or (9, None), (1, rec["id"]))
            elif dur and ln and dur_ok and translit.same_title(rec.get("title") or t.get("title"), res.get("title"), 0.85):
                best = min(best or (9, None), (1.5, rec["id"]))
            elif (str(t.get("position")) == str(res.get("track"))
                  and str(medium.get("position")) == str(res.get("disc") or 1)
                  and want_t and difflib.SequenceMatcher(None, tk, want_t).ratio() > 0.6):
                best = min(best or (9, None), (2, rec["id"]))
        if best and best[0] == 0:
            break
    if not best:
        return False
    res["mb_release_id"] = release_id
    res["mb_releasegroup_id"] = (rel.get("release-group") or {}).get("id")
    res.update({k: v for k, v in _from_mb_release(rel, best[1]).items() if v})
    res["mb_recording_id"] = best[1]
    return True


def _mb_release_candidates(deezer_album_id, upc, artist, album):
    """Всички начини да намерим изданието в MB: Deezer линк, баркод, име на албума."""
    out = []
    for rid in (sources.mb_release_by_url(deezer_album_id) if deezer_album_id else None,
                sources.mb_release_by_barcode(upc)):
        if rid:
            out.append(rid)
    for rid in sources.mb_releases_by_name(artist, album):
        if rid not in out:
            out.append(rid)
    return out


def _attach_recording(res, rec_id):
    rec = sources.mb_recording(rec_id)
    if not rec:
        return False
    # обединени записи в MB: старото ID пренасочва към новото, а в изданието е новото
    rec_id = rec.get("id") or rec_id
    rid = _pick_release(rec)
    if not rid:
        return False
    rel = sources.mb_release(rid)
    if not rel:
        return False
    out = _from_mb_release(rel, rec_id)
    if not out.get("title"):
        # записът не се намира в песните на изданието -> заглавие и изпълнител от самия запис
        out["title"] = rec.get("title")
        tac = rec.get("artist-credit") or []
        if tac:
            out["artist"] = _credit(tac)
            out["mb_artist_id"] = tac[0]["artist"]["id"]
        out.pop("track", None)
    if not out.get("title") or not out.get("artist"):
        return False
    res.update({k: v for k, v in out.items() if v})
    res["mb_recording_id"] = rec_id
    return True


def _queue_album(res):
    if db.one("SELECT 1 FROM mb_queue WHERE deezer_album_id=?", (res["deezer_album_id"],)):
        return
    album = sources.deezer_album(res["deezer_album_id"]) or {}
    db.ex("INSERT INTO mb_queue(deezer_album_id, artist, album, upc, year, tracks, added) "
          "VALUES(?,?,?,?,?,?,?)",
          (res["deezer_album_id"], res.get("album_artist") or res.get("artist"),
           res.get("album"), res.get("upc"), res.get("year"), album.get("nb_tracks"), time.time()))


# ------------------------------------------------------------------ apply
_apply_lock = threading.RLock()


def apply(path):
    """Записва таговете и преименува. Заключено, за да не се пише един файл от две места наведнъж."""
    with _apply_lock:
        row = db.one("SELECT * FROM files WHERE path=?", (path,))
        if not row:
            return None          # вече е преименуван от друго прилагане
        if not os.path.exists(path):
            log.info("skip (файлът вече го няма): %s", path)
            return None
        if not row["artist"] or not row["title"]:
            log.warning("skip (няма изпълнител или заглавие): %s", path)
            return None
        try:
            filetools.backup(path)
            tags.write(path, row)
            new_path = path
            if config.RENAME:
                new_path = tags.target_name(path, row)
                if new_path != path:
                    os.rename(path, new_path)
                    db.ex("UPDATE files SET path=? WHERE path=?", (new_path, path))
            db.update_file(new_path, status="applied", note=None)
            log.info("applied: %s", new_path)
        except Exception as e:
            log.exception("apply failed for %s", path)
            db.update_file(path, status="error", note=str(e))
            return None
    _maybe_submit(new_path)
    return new_path


def apply_all_identified():
    """Прилага всички "сигурни" една по една (взима следващата наново от базата)."""
    done = 0
    while True:
        row = db.one("SELECT path FROM files WHERE status='identified' ORDER BY path LIMIT 1")
        if not row:
            break
        if apply(row["path"]) is None:
            r2 = db.one("SELECT status FROM files WHERE path=?", (row["path"],))
            if r2 and r2["status"] == "identified":     # да не се върти безкрайно
                db.update_file(row["path"], status="error", note="не може да се приложи")
        done += 1
    return done


def _maybe_submit(path):
    row = db.one("SELECT * FROM files WHERE path=?", (path,))
    if (row and row["mb_recording_id"] and row["fingerprint"] and row["source"] != "acoustid"
            and not row["acoustid_submitted"]):
        if sources.acoustid_submit(row["fingerprint"], row["duration"], row["mb_recording_id"]):
            db.update_file(path, acoustid_submitted=1)


# ------------------------------------------------------------------ MB queue recheck
progress = {"recheck": None}
_recheck_lock = threading.Lock()


def recheck_in_background():
    """Пълна проверка на MB опашката в отделна нишка (не спира обработката на новите)."""
    if _recheck_lock.locked():
        return False
    def run():
        with _recheck_lock:
            try:
                recheck_mb_queue()
            except sources.MBUnavailable:
                log.warning("MB проверка: прекъсната (MusicBrainz не отговаря), ще се пусне пак по график")
            except Exception:
                log.exception("MB recheck failed")
            finally:
                progress["recheck"] = None
    threading.Thread(target=run, daemon=True, name="mb-recheck").start()
    return True


def recheck_mb_queue(only_id=None):
    """Проверява дали албумите от опашката вече са в MB (линк, баркод или име)."""
    sql = "SELECT * FROM mb_queue WHERE status='pending'"
    args = ()
    if only_id:
        sql += " AND deezer_album_id=?"
        args = (only_id,)
    changed = False
    matched_total = 0
    queue = db.q(sql, args)
    if not only_id:
        log.info("MB проверка: %d албума в опашката", len(queue))
    for i, q in enumerate(queue, 1):
        if not only_id:
            progress["recheck"] = f"проверка на MB опашката: {i}/{len(queue)}"
        db.ex("UPDATE mb_queue SET checked=? WHERE deezer_album_id=?", (time.time(), q["deezer_album_id"]))
        files = db.q("SELECT * FROM files WHERE deezer_album_id=?", (q["deezer_album_id"],))
        found_rid, matched = None, 0
        cands = _mb_release_candidates(q["deezer_album_id"], q["upc"], q["artist"], q["album"])
        for alt in {f["src_artist"] for f in files if f["src_artist"]} - {q["artist"]}:
            cands += [r for r in sources.mb_releases_by_name(alt, q["album"]) if r not in cands]
        for rid in cands:
            for f in files:
                res = {k: f[k] for k in FIELDS}
                res["mb_recording_id"] = None
                res["duration"] = f["duration"]
                if _attach_mb(res, rid):
                    res.pop("duration", None)
                    _promote(f, res)
                    matched += 1
                    found_rid = found_rid or rid
            if matched:
                break
            files = db.q("SELECT * FROM files WHERE deezer_album_id=? AND status!='identified' "
                         "AND status!='applied'", (q["deezer_album_id"],))
        if matched:
            db.ex("UPDATE mb_queue SET status='imported', mb_release_id=? WHERE deezer_album_id=?",
                  (found_rid, q["deezer_album_id"]))
            changed = True
            matched_total += matched
        elif not files:
            # всичките ѝ песни вече са разпознати по друг път
            db.ex("UPDATE mb_queue SET status='imported' WHERE deezer_album_id=?", (q["deezer_album_id"],))
    if not only_id:
        log.info("MB проверка: опашката готова, %d песни намерени; проверка на „чакат MB“", matched_total)
        changed = recheck_waiting() or changed
        log.info("MB проверка: готово")
    if changed:
        sources.lidarr_rescan_later()
    return matched_total


def _promote(f, res):
    """Файлът вече е в MB -> данните от MB, статус "разпознати (сигурни)"."""
    was_applied = f["status"] == "applied"
    db.update_file(f["path"], status="identified", confidence="high",
                   note="намерена в MusicBrainz след импорта", **{k: res.get(k) for k in FIELDS})
    if was_applied or not config.DRY_RUN:
        apply(f["path"])


def recheck_waiting(limit=200):
    """Песни, които чакат MB, но не са по албум от опашката (или са добавени по друг начин)."""
    changed = False
    rows = db.q("SELECT * FROM files WHERE status='waiting_mb' ORDER BY updated LIMIT ?", (limit,))
    for i, f in enumerate(rows, 1):
        progress["recheck"] = f"проверка на „чакат MB“: {i}/{len(rows)}"
        rec_id = _mb_find(f["src_artist"] or f["artist"], f["title"], f["isrc"], f["duration"])
        db.update_file(f["path"])   # само обновява времето -> следващия път другите
        if rec_id:
            res = {k: f[k] for k in FIELDS}
            if _attach_recording(res, rec_id):
                _promote(f, res)
                changed = True
    return changed


def refresh_artist_names():
    """Еднократно при старт: разпознатите от MB с латинско име на изпълнителя -> кирилица,
    ако официалното име в MB е на кирилица (използва кеша на изданията)."""
    flag = os.path.join(config.DATA_DIR, "artist_names_v1.done")
    if os.path.exists(flag):
        return
    rows = db.q("SELECT * FROM files WHERE status IN ('identified','applied') AND mb_release_id IS NOT NULL "
                "AND mb_recording_id IS NOT NULL")
    rows = [r for r in rows if translit.is_latin(r["artist"]) or translit.is_latin(r["album_artist"])]
    if not rows:
        open(flag, "w").close()
        return
    log.info("проверка на имената на изпълнителите: %d песни", len(rows))
    changed = 0
    for i, r in enumerate(rows, 1):
        progress["recheck"] = f"кирилица за изпълнителите: {i}/{len(rows)}"
        while True:
            try:
                rel = sources.mb_release(r["mb_release_id"])
                break
            except sources.MBUnavailable:
                progress["recheck"] = f"кирилица за изпълнителите: {i}/{len(rows)} (чака MusicBrainz)"
                sources.mb_wait()
        if not rel:
            continue
        out = _from_mb_release(rel, r["mb_recording_id"])
        new = {k: out[k] for k in ("artist", "album_artist") if out.get(k) and out[k] != r[k]}
        if not new:
            continue
        db.update_file(r["path"], **new)
        changed += 1
        if r["status"] == "applied":
            apply(r["path"])
    progress["recheck"] = None
    open(flag, "w").close()
    log.info("кирилица за изпълнителите: поправени %d", changed)


def fix_names():
    """Еднократно: преизчислява имената в "чакат MB"/"за преглед" по новите правила
    (английските заглавия остават на латиница, Pantera не става "Пантера")."""
    flag = os.path.join(config.DATA_DIR, "fix_names_v2.done")
    if os.path.exists(flag):
        return
    rows = db.q("SELECT * FROM files WHERE status IN ('waiting_mb','review') "
                "AND (deezer_track_id IS NOT NULL OR deezer_album_id LIKE 'dc:%')")
    log.info("поправка на имената (английски заглавия, чужди изпълнители): %d песни", len(rows))
    fixed = 0
    for i, r in enumerate(rows, 1):
        progress["recheck"] = f"поправка на имената: {i}/{len(rows)}"
        while True:
            try:
                fixed += _fix_row(dict(r))
                break
            except sources.MBUnavailable:
                progress["recheck"] = f"поправка на имената: {i}/{len(rows)} (чака MusicBrainz)"
                sources.mb_wait()
            except Exception as e:
                log.warning("поправка на имената: %s: %s", r["path"], e)
                break
    # опашката за MB - имената от песните
    for q in db.q("SELECT deezer_album_id FROM mb_queue WHERE status='pending'"):
        f = db.one("SELECT artist, album_artist, album FROM files WHERE deezer_album_id=? "
                   "ORDER BY updated DESC LIMIT 1", (q["deezer_album_id"],))
        if f:
            db.ex("UPDATE mb_queue SET artist=?, album=? WHERE deezer_album_id=?",
                  (f["album_artist"] or f["artist"], f["album"], q["deezer_album_id"]))
    for r in db.q("SELECT path FROM files WHERE status='error' AND note LIKE 'Файлът не може да се%'"):
        if os.path.exists(r["path"]):
            db.update_file(r["path"], note=filetools.format_note(r["path"]))
    progress["recheck"] = None
    open(flag, "w").close()
    log.info("поправка на имената: %d песни променени", fixed)


def _fix_row(r):
    path = r["path"]
    if not os.path.exists(path):
        return 0
    if str(r["deezer_album_id"] or "").startswith("dc:"):
        rel = sources.discogs_release(r["deezer_album_id"][3:])
        if not rel:
            return 0
        arts = rel.get("artists") or []
        tracks = [t for t in rel.get("tracklist", []) if t.get("type_", "track") == "track"]
        t = next((t for t in tracks if str(t.get("position")) == str(r["track"])), None) \
            or next((t for t in tracks if translit.same_title(t.get("title"), r["title"])), None)
        raw_a = _dc_name(arts[0]["name"]) if arts else (r["src_artist"] or r["artist"])
        res = {"artist": raw_a, "album_artist": raw_a, "album": rel.get("title"),
               "title": t["title"] if t else r["title"]}
    else:
        tr = sources.deezer_track(r["deezer_track_id"])
        if not tr:
            return 0
        album = sources.deezer_album_cached((tr.get("album") or {}).get("id"))
        res = _from_deezer(tr, album)
    name, mbid, sure = preferred_artist(res["artist"], res["title"])
    new = dict(res)
    if name != res["artist"]:
        if new.get("album_artist") in (None, res["artist"]):
            new["album_artist"] = name
        new["artist"] = name
    tnotes = cyrillize_titles(new)
    if all(new.get(k) == r[k] for k in ("artist", "album_artist", "title", "album")):
        return 0
    if not str(r["deezer_album_id"] or "").startswith("dc:"):
        # Deezer: целият край на обработката отново (MB с правилното име, после "чакат MB")
        _finish(path, {"year": r["year"]}, [], r["source"], tr, r["duration"], None, None)
        return 1
    note = ["Discogs"]
    if name != res["artist"]:
        note.append(f"изпълнител: {res['artist']} → {name}")
    if not sure:
        note.append("потвърди изписването на изпълнителя")
    note += tnotes + ["албумът (от Discogs) е в опашката за MusicBrainz"]
    db.update_file(path, artist=new["artist"], album_artist=new["album_artist"], title=new["title"],
                   album=new["album"], src_artist=res["artist"] if name != res["artist"] else None,
                   note="; ".join(note))
    return 1


_MBID = re.compile(r"(release-group|release)/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})|"
                   r"^\s*([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\s*$", re.I)


def link_queue_release(qid, text):
    """Ръчно: албумът от опашката е в MB като <линк или MBID>. Връща (намерени, общо, грешка)."""
    m = _MBID.search(text or "")
    if not m:
        return 0, 0, "Не виждам MBID — постави линк към издание в MusicBrainz (…/release/…)"
    kind, mbid = (m.group(1) or "release").lower(), (m.group(2) or m.group(3)).lower()
    if kind == "release-group":
        rg = sources.mb(f"release-group/{mbid}", inc="releases")
        rids = [r["id"] for r in (rg or {}).get("releases", [])][:10]
        if not rids:
            return 0, 0, "Тази група издания няма издания (или линкът е грешен)"
    else:
        rids = [mbid]
    files = db.q("SELECT * FROM files WHERE deezer_album_id=? AND status NOT IN ('identified','applied')", (qid,))
    if not files:
        return 0, 0, "Няма песни от този албум, които да чакат"
    best = (0, None, [])
    for rid in rids:
        if not sources.mb_release(rid):
            continue
        hits = []
        for f in files:
            res = {k: f[k] for k in FIELDS}
            res["mb_recording_id"] = None
            res["duration"] = f["duration"]
            if _attach_mb(res, rid):
                res.pop("duration", None)
                hits.append((f, res))
        if len(hits) > best[0]:
            best = (len(hits), rid, hits)
        if len(hits) == len(files):
            break
    n, rid, hits = best
    if not rid:
        return 0, len(files), "Изданието не се намира в MusicBrainz (провери линка)"
    for f, res in hits:
        _promote(f, res)
        db.update_file(f["path"], note="свързана ръчно с издание в MusicBrainz")
    if n == len(files):
        db.ex("UPDATE mb_queue SET status='imported', mb_release_id=? WHERE deezer_album_id=?", (rid, qid))
    if n:
        sources.lidarr_rescan_later()
    return n, len(files), None


def repair_empty_names():
    """Песни, разпознати в MB без изпълнител/заглавие (обединени записи в MB) -> попълва ги наново."""
    rows = db.q("SELECT * FROM files WHERE status IN ('identified','applied') AND mb_recording_id IS NOT NULL "
                "AND (artist IS NULL OR artist='' OR title IS NULL OR title='')")
    if not rows:
        return
    log.info("поправка на песни без изпълнител/заглавие: %d", len(rows))
    fixed = 0
    for i, r in enumerate(rows, 1):
        progress["recheck"] = f"поправка на празни имена: {i}/{len(rows)}"
        res = {k: r[k] for k in FIELDS}
        while True:
            try:
                ok = _attach_recording(res, r["mb_recording_id"])
                break
            except sources.MBUnavailable:
                sources.mb_wait()
        if ok:
            db.update_file(r["path"], **{k: res.get(k) for k in FIELDS})
            fixed += 1
            if r["status"] == "applied":
                apply(r["path"])
        else:
            db.update_file(r["path"], status="review", confidence="low",
                           note="MB не даде изпълнител/заглавие — попълни ръчно или „Търси с тези данни“")
    progress["recheck"] = None
    log.info("поправени празни имена: %d от %d", fixed, len(rows))
