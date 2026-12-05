"""Външни източници: AcoustID, Shazam, Deezer, MusicBrainz."""
import asyncio
import logging
import os
import re
import subprocess
import tempfile
import threading
import time

import requests

from . import config, translit

log = logging.getLogger("sources")

S = requests.Session()
S.headers["User-Agent"] = config.USER_AGENT


class RateLimit:
    def __init__(self, interval):
        self.interval = interval
        self.last = 0.0
        self.lock = threading.Lock()

    def wait(self):
        with self.lock:
            d = self.last + self.interval - time.time()
            if d > 0:
                time.sleep(d)
            self.last = time.time()


_mb_rl = RateLimit(1.1)       # MusicBrainz: 1 заявка/сек
_ac_rl = RateLimit(0.35)      # AcoustID: 3 заявки/сек
_dz_rl = RateLimit(0.15)      # Deezer: ~50 заявки / 5 сек
_sz_rl = RateLimit(config.SHAZAM_DELAY)


def _get(url, rl, params=None, retries=3):
    for attempt in range(retries):
        rl.wait()
        try:
            r = S.get(url, params=params, timeout=30)
            if r.status_code in (429, 503):
                time.sleep(5 * (attempt + 1))
                continue
            if r.status_code == 404:
                return None
            r.raise_for_status()
            return r.json()
        except requests.RequestException as e:
            log.warning("GET %s failed: %s", url, e)
            time.sleep(2 * (attempt + 1))
    return None


# ---------------------------------------------------------------- AcoustID
def fingerprint(path):
    try:
        out = subprocess.run(["fpcalc", "-json", path], capture_output=True, text=True, timeout=120)
        import json
        d = json.loads(out.stdout)
        return d["fingerprint"], float(d["duration"])
    except Exception as e:
        log.warning("fpcalc failed for %s: %s", path, e)
        return None, None


def acoustid_lookup(fp, duration):
    if not config.ACOUSTID_API_KEY or not fp:
        return None
    _ac_rl.wait()
    try:
        r = S.post("https://api.acoustid.org/v2/lookup", data={
            "client": config.ACOUSTID_API_KEY, "duration": int(duration),
            "fingerprint": fp, "meta": "recordingids", "format": "json"}, timeout=30)
        d = r.json()
    except Exception as e:
        log.warning("acoustid lookup failed: %s", e)
        return None
    best = None
    for res in d.get("results", []):
        if res.get("score", 0) < config.ACOUSTID_MIN_SCORE:
            continue
        for rec in res.get("recordings", []) or []:
            if best is None or res["score"] > best[1]:
                best = (rec["id"], res["score"])
    return best  # (recording_mbid, score) | None


def acoustid_submit(fp, duration, mbid):
    if not (config.ACOUSTID_API_KEY and config.ACOUSTID_USER_KEY):
        return False
    _ac_rl.wait()
    try:
        r = S.post("https://api.acoustid.org/v2/submit", data={
            "client": config.ACOUSTID_API_KEY, "user": config.ACOUSTID_USER_KEY,
            "duration.0": int(duration), "fingerprint.0": fp, "mbid.0": mbid,
            "format": "json"}, timeout=30)
        return r.json().get("status") == "ok"
    except Exception as e:
        log.warning("acoustid submit failed: %s", e)
        return False


# ---------------------------------------------------------------- Shazam
class ShazamUnavailable(Exception):
    """Shazam връща грешки (ограничение/мрежа) - не значи, че песента е непозната."""


class UnreadableFile(Exception):
    """Файлът не може да се декодира (повреден или не е истински mp3)."""


_DECODE_ERR = ("no reader", "unsupported feature", "malformed", "invalid data", "end of stream",
               "could not find codec", "decode")
SHAZAM_TIMEOUT = 45


def _clip(path, duration, start_frac):
    start = max(0, int((duration or 180) * start_frac))
    fd, out = tempfile.mkstemp(suffix=".wav")
    os.close(fd)
    p = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", str(start), "-t", "15",
                        "-i", path, "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", out],
                       capture_output=True, text=True, timeout=60)
    if p.returncode != 0 or os.path.getsize(out) < 1000:
        log.warning("ffmpeg clip failed for %s: %s", path, (p.stderr or "")[-300:])
    return out


async def _shazam_async(src):
    from shazamio import Shazam
    sz = Shazam()
    fn = getattr(sz, "recognize", None) or getattr(sz, "recognize_song")
    return await fn(src)


def _parse_track(tr):
    meta = {}
    for sec in tr.get("sections", []):
        for m in sec.get("metadata", []) or []:
            meta[m.get("title")] = m.get("text")
    return {
        "artist": tr.get("subtitle"), "title": tr.get("title"),
        "isrc": tr.get("isrc"), "album": meta.get("Album"),
        "year": meta.get("Released"),
        "cover_url": (tr.get("images") or {}).get("coverart"),
    }


def shazam(path, duration):
    """Пробва целия файл (shazamio сам избира парче), после едно парче от средата.
    Връща dict при съвпадение, None ако Shazam отговори "не я знам".
    UnreadableFile - файлът не се декодира; ShazamUnavailable - Shazam не отговаря/ограничава."""
    answered, decode_errors, attempts = False, 0, [None, 0.5]
    for frac in attempts:
        src = path if frac is None else _clip(path, duration, frac)
        if frac is not None and (not os.path.exists(src) or os.path.getsize(src) < 1000):
            decode_errors += 1
            continue
        try:
            _sz_rl.wait()
            res = asyncio.run(asyncio.wait_for(_shazam_async(src), SHAZAM_TIMEOUT))
        except asyncio.TimeoutError:
            log.warning("shazam timeout (%ss) for %s", SHAZAM_TIMEOUT, os.path.basename(path))
            res = None
        except Exception as e:
            msg = str(e).lower()
            if any(k in msg for k in _DECODE_ERR):
                decode_errors += 1
            else:
                log.warning("shazam error for %s: %s", os.path.basename(path), e)
            res = None
        finally:
            if frac is not None:
                try:
                    os.remove(src)
                except OSError:
                    pass
        if isinstance(res, dict) and "matches" in res:
            answered = True
            if res.get("track"):
                return _parse_track(res["track"])
        elif res is not None:
            log.warning("shazam unexpected answer for %s: %s", os.path.basename(path), str(res)[:200])
    if decode_errors == len(attempts):
        raise UnreadableFile(path)
    if not answered:
        raise ShazamUnavailable(path)
    log.info("shazam: no match for %s", os.path.basename(path))
    return None


# ---------------------------------------------------------------- Deezer
DZ = "https://api.deezer.com"


def deezer_by_isrc(isrc):
    d = _get(f"{DZ}/track/isrc:{isrc}", _dz_rl)
    if d and not d.get("error"):
        return d
    return None


def deezer_search(artist, title):
    queries = ([f'artist:"{artist}" track:"{title}"', f"{artist} {title}"] if artist
               else [f'track:"{title}"', title])
    for qs in queries:
        d = _get(f"{DZ}/search", _dz_rl, {"q": qs, "limit": 10})
        if d and d.get("data"):
            return d["data"]
    return []


def deezer_track(tid):
    return _get(f"{DZ}/track/{tid}", _dz_rl)


def deezer_album(aid):
    d = _get(f"{DZ}/album/{aid}", _dz_rl)
    if d and not d.get("error"):
        return d
    return None


def deezer_artist_search(name):
    d = _get(f"{DZ}/search/artist", _dz_rl, {"q": name, "limit": 5})
    return (d or {}).get("data", [])


# ---------------------------------------------------------------- MusicBrainz
MB = "https://musicbrainz.org/ws/2"


class MBUnavailable(Exception):
    """MusicBrainz не отговаря (timeout, прекъсната връзка, 503) - файлът се връща в опашката."""


mb_state = {"down_until": 0.0, "fails": 0}


def mb_wait():
    """Изчаква, докато MusicBrainz отново е достъпен (за фоновите проверки)."""
    while time.time() < mb_state["down_until"]:
        time.sleep(min(30, mb_state["down_until"] - time.time() + 1))


def mb(path, **params):
    # паузата е за търсенето (то е претовареното); взимането по ID работи и по време на нея
    if "query" in params and time.time() < mb_state["down_until"]:
        raise MBUnavailable()
    params["fmt"] = "json"
    url = f"{MB}/{path}"
    # MB често връща 503 за момент при натоварване - търпим ~1 мин, преди да паузираме всичко
    waits = (5, 10, 20, 30, 0)
    for attempt, w in enumerate(waits):
        _mb_rl.wait()
        try:
            r = S.get(url, params=params, timeout=15)
            if r.status_code in (429, 502, 503, 504):
                time.sleep(w)
                continue
            mb_state["fails"] = 0
            if r.status_code in (400, 404):
                return None
            r.raise_for_status()
            return r.json()
        except requests.RequestException as e:
            log.warning("MB %s: %s", path, str(e)[:120])
            time.sleep(w)
    # три неуспешни опита -> пауза за всичко, което ползва MB. Проверката (mb_probe) на всеки
    # 2 мин я маха веднага щом MB отговори. Няколко нишки, гръмнали едновременно = една пауза.
    with _mb_lock:
        if time.time() >= mb_state["down_until"]:
            mb_state["fails"] += 1
            mb_state["down_until"] = time.time() + 24 * 3600
            mb_state["since"] = mb_state.get("since") or time.time()
            log.warning("MusicBrainz не отговаря - пауза; проверка на всеки 2 мин, файловете остават в опашката")
    raise MBUnavailable()


_mb_lock = threading.Lock()


def mb_probe():
    """Една лека заявка към MB; при успех маха паузата. Връща True/False."""
    try:
        r = S.get(f"{MB}/artist", params={"query": "artist:Azis", "limit": 1, "fmt": "json"}, timeout=20)
        ok = r.status_code == 200
        mb_state["last_probe"] = f"{time.strftime('%H:%M')} → HTTP {r.status_code}"
    except requests.RequestException as e:
        ok = False
        mb_state["last_probe"] = f"{time.strftime('%H:%M')} → {type(e).__name__}"
    if ok:
        log.info("MusicBrainz отново отговаря - продължаваме (паузата беше %d мин)",
                 (time.time() - (mb_state.get("since") or time.time())) // 60)
        mb_state.update(down_until=0.0, fails=0, since=None)
    return ok


def mb_release_by_barcode(upc):
    if not upc:
        return None
    d = mb("release", query=f"barcode:{upc}", limit=5)
    for r in (d or {}).get("releases", []):
        if r.get("score", 0) >= 95:
            return r["id"]
    return None


def mb_releases_by_name(artist, album, limit=5):
    """Издания в MB по изпълнител + име на албум (името е вече почистено от "(PA Version)" и т.н.).
    Връща до `limit` release ID, официалните и с повече песни първи."""
    if not (artist and album):
        return []
    a, t = artist.replace('"', ""), album_key(album).replace('"', "")
    d = mb("release", query=f'release:"{t}" AND artist:"{a}"', limit=25)
    cands = []
    for r in (d or {}).get("releases", []):
        if r.get("score", 0) < 85:
            continue
        if translit.norm(album_key(r.get("title"))) != translit.norm(album_key(album)):
            continue
        cands.append((r.get("status") != "Official", -(r.get("track-count") or 0), r.get("date") or "9999", r["id"]))
    return [c[-1] for c in sorted(cands)[:limit]]


_EDITION = re.compile(r"\s*[\(\[][^\)\]]*(version|edition|remaster|deluxe|explicit|clean|bonus|expanded|"
                      r"anniversary|pa\b|single|ep\b|remix|rmx|mix|live|edit|radio)[^\)\]]*[\)\]]"
                      r"|\s+-\s+(ep|single)$", re.I)


def album_key(title):
    """'Invitation To The Dance (PA Version)' -> 'Invitation To The Dance'."""
    return _EDITION.sub("", title or "").strip()


def mb_release_by_url(album_id):
    """album_id: Deezer ID или 'dc:<Discogs release ID>'."""
    if str(album_id).startswith("dc:"):
        url = f"https://www.discogs.com/release/{str(album_id)[3:]}"
    else:
        url = f"https://www.deezer.com/album/{album_id}"
    d = mb("url", resource=url, inc="release-rels")
    for rel in (d or {}).get("relations", []):
        if rel.get("release"):
            return rel["release"]["id"]
    return None


def mb_recordings_by_isrc(isrc):
    d = mb(f"isrc/{isrc}", inc="releases")
    return (d or {}).get("recordings", [])


def mb_recording_search(arid, title, duration=None, tolerance=6):
    """Търси запис в MB по ID на изпълнителя + заглавие (латиница или кирилица)."""
    t = title.replace('"', "")
    d = mb("recording", query=f'arid:{arid} AND recording:"{t}"', limit=15)
    best = None
    for r in (d or {}).get("recordings", []):
        if r.get("score", 0) < 85:
            continue
        ln = r.get("length")
        if duration and ln and abs(ln / 1000 - duration) > tolerance:
            continue
        if best is None or r.get("score", 0) > best.get("score", 0):
            best = r
    return best["id"] if best else None


def mb_recording_by_names(artists, titles, duration, tolerance=6):
    """Една заявка: (заглавие1 ИЛИ заглавие2) И (изпълнител1 ИЛИ изпълнител2), после строга проверка
    на заглавие, изпълнител и дължина. Връща recording MBID или None."""
    artists = [a.replace('"', "") for a in dict.fromkeys(a for a in artists if a)]
    titles = [t.replace('"', "") for t in dict.fromkeys(t for t in titles if t)]
    if not artists or not titles:
        return None
    q = ("(" + " OR ".join(f'recording:"{t}"' for t in titles) + ") AND ("
         + " OR ".join(f'artist:"{a}"' for a in artists) + ")")
    d = mb("recording", query=q, limit=25)
    best = None
    for r in (d or {}).get("recordings", []):
        ln = r.get("length")
        if duration and ln and abs(ln / 1000 - duration) > tolerance:
            continue
        rt = r.get("title")
        if not any(translit.same_title(rt, t, 0.85) or translit.same_title(album_key(rt), album_key(t), 0.85)
                   for t in titles):
            continue
        ac = [c for c in r.get("artist-credit", []) if isinstance(c, dict)]
        names = [c.get("name") for c in ac] + [(c.get("artist") or {}).get("name") for c in ac]
        names.append("".join((c.get("name") or "") + (c.get("joinphrase") or "") for c in ac))
        if not any(translit.same_title(n, a, 0.85) for n in names if n for a in artists):
            continue
        sc = r.get("score", 0) + (10 if ln else 0)
        if best is None or sc > best[0]:
            best = (sc, r["id"])
    return best[1] if best else None


_mb_rel_cache = {}


def mb_release(rid):
    if rid in _mb_rel_cache:
        return _mb_rel_cache[rid]
    r = mb(f"release/{rid}", inc="recordings+artist-credits+release-groups+isrcs+genres")
    if r:
        if len(_mb_rel_cache) > 500:
            _mb_rel_cache.clear()
        _mb_rel_cache[rid] = r
    return r


def mb_recording(rid):
    return mb(f"recording/{rid}", inc="releases+artist-credits+isrcs")


def mb_artist_lookup(latin_name, english=False):
    """Търси изпълнител в MB по латинско име (MB търси и в aliases).
    Ако има и латински изпълнител с точно това име, и кирилски с такъв псевдоним
    ("Pantera" / "Пантера") - english=True избира латинския, иначе кирилския.
    Връща (име, mbid) или None."""
    d = mb("artist", query=f'artist:"{latin_name}" OR alias:"{latin_name}"', limit=8)
    key = translit.norm(latin_name)
    lat, cyr = None, None
    for a in (d or {}).get("artists", []):
        if a.get("score", 0) < 90:
            continue
        name = a.get("name") or ""
        if translit.is_cyrillic(name):
            cyr = cyr or (name, a["id"])
        elif translit.norm(name) == key or translit.norm(a.get("sort-name")) == key:
            lat = lat or (name, a["id"])
    if english:
        return lat or cyr
    return cyr or lat


def mb_artist_exact(name, countries=("BG",)):
    """Изпълнител в MB с точно това име (и българска държава/район, ако countries е зададено)."""
    d = mb("artist", query=f'artist:"{name}"', limit=10)
    hits = [a for a in (d or {}).get("artists", [])
            if translit.norm(a.get("name")) == translit.norm(name)
            and (countries is None or a.get("country") in countries
                 or (a.get("area") or {}).get("name") in ("Bulgaria", "България"))]
    if len(hits) == 1:          # само ако е еднозначно
        return hits[0]["name"], hits[0]["id"]
    return None


def harmony_link(deezer_album_id, upc=None):
    if str(deezer_album_id).startswith("dc:"):
        return f"https://www.discogs.com/release/{str(deezer_album_id)[3:]}"
    from urllib.parse import quote
    url = quote(f"https://www.deezer.com/album/{deezer_album_id}", safe="")
    link = f"{config.HARMONY_URL}/release?url={url}&category=default"
    if upc:
        link += f"&gtin={upc}"
    return link


# ---------------------------------------------------------------- Discogs
DC = "https://api.discogs.com"
_dc_rl = RateLimit(1.1)          # 60 заявки/мин с ключ
_dc_cache = {}


def discogs_search(artist, title):
    if not config.DISCOGS_TOKEN or not title:
        return []
    params = {"type": "release", "track": title, "per_page": 8, "token": config.DISCOGS_TOKEN}
    if artist:
        params["artist"] = artist
    d = _get(f"{DC}/database/search", _dc_rl, params)
    return (d or {}).get("results", [])


def discogs_release(rid):
    if rid in _dc_cache:
        return _dc_cache[rid]
    d = _get(f"{DC}/releases/{rid}", _dc_rl, {"token": config.DISCOGS_TOKEN})
    if d:
        if len(_dc_cache) > 300:
            _dc_cache.clear()
        _dc_cache[rid] = d
    return d


_dz_album_cache = {}


def deezer_album_cached(aid):
    if aid not in _dz_album_cache:
        if len(_dz_album_cache) > 300:
            _dz_album_cache.clear()
        _dz_album_cache[aid] = deezer_album(aid)
    return _dz_album_cache[aid]


# ---------------------------------------------------------------- Lidarr
_rescan_timer = None


def lidarr_rescan_later(delay=60):
    """Обединява много единични промени в един rescan след минута."""
    global _rescan_timer
    if _rescan_timer and _rescan_timer.is_alive():
        return
    _rescan_timer = threading.Timer(delay, lidarr_rescan)
    _rescan_timer.daemon = True
    _rescan_timer.start()


def lidarr_rescan():
    if not (config.LIDARR_URL and config.LIDARR_API_KEY):
        return
    try:
        S.post(f"{config.LIDARR_URL}/api/v1/command",
               json={"name": config.LIDARR_COMMAND},
               headers={"X-Api-Key": config.LIDARR_API_KEY}, timeout=15)
    except Exception as e:
        log.warning("lidarr rescan failed: %s", e)
