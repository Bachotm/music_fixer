"""Резервни копия на таговете (за „Върни“), разпознаване на реалния формат, дубликати."""
import hashlib
import logging
import os
import shutil
import struct
import time

from . import config, db

log = logging.getLogger("filetools")

BACKUP_DIR = os.path.join(config.DATA_DIR, "backup")
DUPES_DIR = os.getenv("DUPES_DIR", os.path.join(config.DATA_DIR, "duplicates"))


# ------------------------------------------------------------------ тагове: къде са във файла
def _syncsafe(b):
    return (b[0] << 21) | (b[1] << 14) | (b[2] << 7) | b[3]


def _id3v2_len(data):
    if data[:3] != b"ID3" or len(data) < 10:
        return 0
    n = _syncsafe(data[6:10]) + 10
    if data[5] & 0x10:          # footer
        n += 10
    return n


def tag_region(data, ext):
    """(дължина на таговете в началото, дължина на таговете в края) - всичко между тях е звук."""
    head = 0
    # понякога има няколко ID3v2 тага един след друг
    while True:
        n = _id3v2_len(data[head:head + 10])
        if not n:
            break
        head += n
    if ext == ".flac" and data[head:head + 4] == b"fLaC":
        pos = head + 4
        while pos + 4 <= len(data):
            hdr = data[pos]
            ln = int.from_bytes(data[pos + 1:pos + 4], "big")
            pos += 4 + ln
            if hdr & 0x80:
                break
        head = pos
    tail = 0
    if len(data) - tail >= 128 and data[len(data) - 128:len(data) - 125] == b"TAG":
        tail += 128
    # APEv2 преди ID3v1
    end = len(data) - tail
    if end >= 32 and data[end - 32:end - 24] == b"APETAGEX":
        size = struct.unpack("<I", data[end - 20:end - 16])[0]
        flags = struct.unpack("<I", data[end - 12:end - 8])[0]
        tail += size + (32 if flags & 0x80000000 else 0)
    return head, tail


def _bk_path(path):
    return os.path.join(BACKUP_DIR, hashlib.sha1(path.encode("utf-8", "surrogateescape")).hexdigest() + ".bak")


def backup(path):
    """Преди първото записване: пази оригиналните тагове (точните байтове) и оригиналното име."""
    row = db.one("SELECT backup FROM files WHERE path=?", (path,))
    if row and row["backup"] and os.path.exists(row["backup"]):
        return
    os.makedirs(BACKUP_DIR, exist_ok=True)
    with open(path, "rb") as f:
        data = f.read()
    head, tail = tag_region(data, os.path.splitext(path)[1].lower())
    audio = len(data) - head - tail
    bk = _bk_path(path)
    with open(bk, "wb") as f:
        f.write(struct.pack("<QQQ", head, tail, audio))
        f.write(data[:head])
        f.write(data[len(data) - tail:] if tail else b"")
    db.update_file(path, backup=bk, orig_path=path)


def restore(path):
    """Връща оригиналните тагове и оригиналното име. Връща (нов път, грешка)."""
    row = db.one("SELECT * FROM files WHERE path=?", (path,))
    if not row:
        return None, "файлът не е в базата"
    bk = row["backup"]
    if not bk or not os.path.exists(bk):
        return None, "няма резервно копие (приложена е преди тази версия)"
    if not os.path.exists(path):
        return None, "файлът вече го няма (вероятно Lidarr го е преместил)"
    with open(bk, "rb") as f:
        head, tail, audio = struct.unpack("<QQQ", f.read(24))
        ohead = f.read(head)
        otail = f.read(tail)
    with open(path, "rb") as f:
        data = f.read()
    h, t = tag_region(data, os.path.splitext(path)[1].lower())
    body = data[h:len(data) - t]
    if len(body) != audio:
        return None, f"звукът във файла е различен от оригинала ({len(body)} / {audio} байта) — не пипам"
    tmp = path + ".restore.tmp"
    with open(tmp, "wb") as f:
        f.write(ohead)
        f.write(body)
        f.write(otail)
    os.replace(tmp, path)
    new_path = path
    orig = row["orig_path"]
    if orig and orig != path:
        if os.path.exists(orig):
            warn = f"таговете са върнати, но името не: вече има файл „{os.path.basename(orig)}“"
        else:
            os.makedirs(os.path.dirname(orig), exist_ok=True)
            os.rename(path, orig)
            db.ex("UPDATE files SET path=? WHERE path=?", (orig, path))
            new_path, warn = orig, None
    else:
        warn = None
    os.remove(bk)
    db.update_file(new_path, backup=None, status="review", confidence="low",
                   note="върната в оригинал — провери данните и приложи наново или пропусни")
    log.info("restored: %s", new_path)
    return new_path, warn


# ------------------------------------------------------------------ реален формат
FORMATS = {"mp3": ".mp3", "flac": ".flac", "m4a": ".m4a", "mp4": ".mp4", "aac": ".aac", "wav": ".wav",
           "wma": ".wma", "ogg": ".ogg", "ape": ".ape", "wv": ".wv", "mkv": ".mkv"}
NAMES = {"m4a": "M4A (AAC)", "mp4": "MP4 видео", "aac": "AAC", "wav": "WAV", "wma": "WMA", "ogg": "OGG/Opus",
         "ape": "APE (Monkey's Audio)", "wv": "WavPack", "mkv": "MKV/WebM видео", "html": "уеб страница (HTML)",
         "empty": "празен файл", "zeros": "само нули (недоизтеглен)", "mp3": "MP3", "flac": "FLAC"}


def sniff(path):
    """Какво е файлът всъщност: 'mp3', 'm4a', 'html'... или None, ако не е ясно."""
    try:
        with open(path, "rb") as f:
            data = f.read(256 * 1024)
    except OSError:
        return None
    if not data:
        return "empty"
    pos = 0
    while True:
        n = _id3v2_len(data[pos:pos + 10])
        if not n:
            break
        pos += n
    d = data[pos:]
    if not d.strip(b"\0"):
        return "zeros"
    if d[:4] == b"fLaC":
        return "flac"
    if d[4:8] == b"ftyp":
        brand = d[8:12]
        return "m4a" if brand in (b"M4A ", b"M4B ", b"M4P ", b"dash") else "mp4"
    if d[:4] == b"RIFF" and d[8:12] == b"WAVE":
        return "wav"
    if d[:4] == b"\x30\x26\xb2\x75":
        return "wma"
    if d[:4] == b"OggS":
        return "ogg"
    if d[:4] == b"MAC ":
        return "ape"
    if d[:4] == b"wvpk":
        return "wv"
    if d[:4] == b"\x1a\x45\xdf\xa3":
        return "mkv"
    low = d[:200].lstrip().lower()
    if low.startswith((b"<!doctype", b"<html", b"<?xml", b"{")):
        return "html"
    if len(d) > 1 and d[0] == 0xFF and d[1] in (0xF1, 0xF9):
        return "aac"
    # MP3 кадър (може да има боклук отпред)
    for i in range(min(len(d) - 4, 64 * 1024)):
        if d[i] == 0xFF and (d[i + 1] & 0xE0) == 0xE0 and (d[i + 1] & 0x06) != 0 and (d[i + 2] & 0xF0) != 0xF0:
            return "mp3"
    return None


def format_note(path):
    """Бележка за файл, който не се чете: какво е всъщност."""
    kind = sniff(path)
    ext = os.path.splitext(path)[1].lower()
    if kind is None:
        return "Файлът не може да се прочете и не прилича на аудио — вероятно е повреден"
    if FORMATS.get(kind) == ext:
        return f"Файлът е {NAMES.get(kind, kind)}, но е повреден (не може да се декодира)"
    if kind in FORMATS:
        return f"Файлът всъщност е {NAMES.get(kind, kind)}, а не {ext} — смени разширението на {FORMATS[kind]}"
    return f"Това не е музика, а {NAMES.get(kind, kind)} — може да се изтрие"


def fix_extension(path):
    kind = sniff(path)
    ext = FORMATS.get(kind)
    if not ext or path.lower().endswith(ext):
        return None
    new = os.path.splitext(path)[0] + ext
    i = 2
    while os.path.exists(new):
        new = f"{os.path.splitext(path)[0]} ({i}){ext}"
        i += 1
    os.rename(path, new)
    if new.lower().endswith(config.EXTENSIONS):
        db.ex("UPDATE files SET path=?, status='new', note=NULL WHERE path=?", (new, path))
    else:
        db.ex("DELETE FROM files WHERE path=?", (path,))
    return new


# ------------------------------------------------------------------ дубликати
def audio_info(path):
    try:
        import mutagen
        m = mutagen.File(path)
        info = m.info if m else None
        br = int(getattr(info, "bitrate", 0) or 0) // 1000
        lossless = path.lower().endswith(".flac")
        return {"bitrate": br, "lossless": lossless, "size": os.path.getsize(path)}
    except Exception:
        try:
            return {"bitrate": 0, "lossless": False, "size": os.path.getsize(path)}
        except OSError:
            return None


def quality_key(path):
    i = audio_info(path) or {"bitrate": 0, "lossless": False, "size": 0}
    return (i["lossless"], i["bitrate"], i["size"])


def find_duplicates():
    """Групи от файлове с един и същ запис: по MBID, после по изпълнител+заглавие+дължина."""
    from . import translit, sources
    rows = db.q("SELECT path, artist, title, album, duration, mb_recording_id, status FROM files "
                "WHERE status IN ('identified','applied','waiting_mb','review') AND title IS NOT NULL")
    groups, used = [], set()
    by_mb = {}
    for r in rows:
        if r["mb_recording_id"]:
            by_mb.setdefault(r["mb_recording_id"], []).append(r)
    for g in by_mb.values():
        if len(g) > 1:
            groups.append(g)
            used.update(x["path"] for x in g)
    by_name = {}
    for r in rows:
        if r["path"] in used or not r["artist"]:
            continue
        k = (translit.lat_key(r["artist"]), translit.lat_key(sources.album_key(r["title"])))
        by_name.setdefault(k, []).append(r)
    for g in by_name.values():
        if len(g) < 2:
            continue
        g.sort(key=lambda x: x["duration"] or 0)
        cur = [g[0]]
        for r in g[1:]:
            if r["duration"] and cur[-1]["duration"] and abs(r["duration"] - cur[-1]["duration"]) <= 3:
                cur.append(r)
            else:
                if len(cur) > 1:
                    groups.append(cur)
                cur = [r]
        if len(cur) > 1:
            groups.append(cur)
    groups.sort(key=lambda g: ((g[0]["artist"] or "").lower(), (g[0]["title"] or "").lower()))
    return groups


def move_duplicate(path):
    """Мести файла в папката за дубликати (със същата подпапка). Нищо не се трие."""
    rel = os.path.relpath(path, config.MUSIC_DIR)
    dest = os.path.join(DUPES_DIR, rel)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    base, ext = os.path.splitext(dest)
    i = 2
    while os.path.exists(dest):
        dest = f"{base} ({i}){ext}"
        i += 1
    shutil.move(path, dest)
    db.ex("DELETE FROM files WHERE path=?", (path,))
    log.info("duplicate moved: %s -> %s", path, dest)
    return dest
