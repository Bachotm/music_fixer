import logging
import os
import re

import mutagen
import requests
from mutagen.flac import FLAC, Picture
from mutagen.id3 import (APIC, ID3, TALB, TCON, TDRC, TIT2, TPE1, TPE2, TPOS,
                         TRCK, TSRC, TXXX, UFID, ID3NoHeaderError)

from . import config

log = logging.getLogger("tags")

UNKNOWN = re.compile(r"^\s*(unknown|неизвестен|track\s*\d*|audiotrack|\d+)?\s*(artist|album|title)?\s*$", re.I)


JUNK = re.compile(
    r"[\(\[\{][^\)\]\}]*(?:www\.|\.net|\.com|\.bg|\.org|\.info|\.ru|mp3|download|zone)[^\)\]\}]*[\)\]\}]"
    r"|(?:https?://)?(?:www\.)?[\w\-]+\.(?:net|com|bg|org|info|ru|eu)\b\S*",
    re.I)


def clean(v):
    """Маха воден знак от сайтове: '(mp3zoneBG.net)', '[www.xxx.com]', 'muzika.bg'."""
    if v is None:
        return None
    v = JUNK.sub("", str(v))
    v = re.sub(r"[\(\[\{]\s*[\)\]\}]", "", v)
    v = re.sub(r"\s{2,}", " ", v).strip(" -_.,")
    return v or None


def is_missing(v):
    v = clean(v)
    return v is None or UNKNOWN.match(str(v)) is not None


def read(path):
    """Връща (artist, title, album)."""
    try:
        f = mutagen.File(path, easy=True)
    except Exception:
        f = None
    if not f or not f.tags:
        return None, None, None
    g = lambda k: (f.tags.get(k) or [None])[0]
    return g("artist"), g("title"), g("album")


def track_from_filename(path):
    m = re.match(r"^\s*(?:\(\d+\)\s*)?(\d{1,2})(?:[\s.\-_)]|$)", os.path.basename(path))
    return int(m.group(1)) if m else None


def guess_from_filename(path):
    """'01 - Artist - Title.mp3' / 'Artist - Title.mp3' -> (artist, title)."""
    name = clean(os.path.splitext(os.path.basename(path))[0]) or ""
    name = re.sub(r"^\s*\(\d+\)\s*", "", name)              # "(2) Ivana..."
    name = re.sub(r"^\s*\d{1,3}[\s.\-_)]+", "", name)       # "02.", "10-", "14. "
    name = name.replace("_", " ")
    if " " not in name.strip():                                # "AneliqDaTiVqrvamLi"
        name = re.sub(r"(?<=[a-zа-я])(?=[A-ZА-Я])", " ", name)
    parts = [p.strip() for p in re.split(r"\s+[-–]\s+", name) if p.strip()]
    # "Danijel Djuric - 2006 - 04 - Daira", "CIRA - Bonus - Klinika": махаме година/номер/"bonus"
    junk = re.compile(r"^(\d{1,4}|bonus(\s+track)?|cd\s*\d+|disc\s*\d+)$", re.I)
    while len(parts) > 2 and junk.match(parts[0]):
        parts.pop(0)
    if len(parts) > 2:
        idx = [i for i, p in enumerate(parts) if i > 0 and junk.match(p)]
        if idx and idx[-1] < len(parts) - 1:       # "Artist - Album - 05 - Title" -> заглавието е след номера
            parts = [parts[0]] + parts[idx[-1] + 1:]
        else:
            parts = [parts[0]] + ([p for p in parts[1:] if not junk.match(p)] or parts[1:])
    if len(parts) >= 2:
        title = re.sub(r"^\s*(?:0\d\s+|\d{1,3}[.\-_)]\s*)(?=\D)", "", " - ".join(parts[1:]))   # "D2 - 01 Ledeno momiche"
        return parts[0], title.strip() or " - ".join(parts[1:])
    if name.count("-") == 1 and not re.search(r"\d-\d", name):   # "Ivana-Ti si nai mila"
        a, t = (x.strip() for x in name.split("-"))
        if a and t:
            return a, t
    return None, name.strip() or None


def _cover(url):
    if not url:
        return None
    try:
        r = requests.get(url, timeout=20)
        if r.ok and r.content:
            return r.content
    except requests.RequestException:
        pass
    return None


def write(path, row):
    ext = os.path.splitext(path)[1].lower()
    cover = _cover(row["cover_url"])
    if ext == ".mp3":
        _write_mp3(path, row, cover)
    elif ext == ".flac":
        _write_flac(path, row, cover)
    else:
        raise ValueError(f"unsupported format {ext}")


def _write_mp3(path, r, cover):
    try:
        t = ID3(path)
    except ID3NoHeaderError:
        t = ID3()

    def s(frame_cls, key, val):
        t.delall(key)
        if val:
            t.add(frame_cls(encoding=3, text=str(val)))

    s(TPE1, "TPE1", r["artist"])
    s(TIT2, "TIT2", r["title"])
    s(TALB, "TALB", r["album"])
    s(TPE2, "TPE2", r["album_artist"] or r["artist"])
    s(TDRC, "TDRC", r["year"])
    s(TRCK, "TRCK", r["track"])
    s(TPOS, "TPOS", r["disc"])
    s(TCON, "TCON", r["genre"])
    s(TSRC, "TSRC", r["isrc"])
    for desc, key in (("MusicBrainz Album Id", "mb_release_id"),
                      ("MusicBrainz Release Group Id", "mb_releasegroup_id"),
                      ("MusicBrainz Artist Id", "mb_artist_id"),
                      ("MusicBrainz Album Artist Id", "mb_artist_id"),
                      ("MusicBrainz Release Track Id", "mb_track_id")):
        t.delall(f"TXXX:{desc}")
        if r[key]:
            t.add(TXXX(encoding=3, desc=desc, text=r[key]))
    t.delall("UFID:http://musicbrainz.org")
    if r["mb_recording_id"]:
        t.add(UFID(owner="http://musicbrainz.org", data=r["mb_recording_id"].encode()))
    if cover:
        t.delall("APIC")
        t.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=cover))
    t.save(path, v2_version=4)


def _write_flac(path, r, cover):
    f = FLAC(path)
    m = {"artist": r["artist"], "title": r["title"], "album": r["album"],
         "albumartist": r["album_artist"] or r["artist"], "date": r["year"],
         "tracknumber": r["track"], "discnumber": r["disc"], "genre": r["genre"],
         "isrc": r["isrc"], "musicbrainz_trackid": r["mb_recording_id"],
         "musicbrainz_albumid": r["mb_release_id"],
         "musicbrainz_releasegroupid": r["mb_releasegroup_id"],
         "musicbrainz_artistid": r["mb_artist_id"],
         "musicbrainz_albumartistid": r["mb_artist_id"],
         "musicbrainz_releasetrackid": r["mb_track_id"]}
    for k, v in m.items():
        if v:
            f[k] = str(v)
        elif k in f:
            del f[k]
    if cover:
        f.clear_pictures()
        p = Picture()
        p.type, p.mime, p.data = 3, "image/jpeg", cover
        f.add_picture(p)
    f.save()


_BAD = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def target_name(path, row):
    ext = os.path.splitext(path)[1].lower()
    name = config.RENAME_PATTERN.format(
        artist=row["artist"] or "Unknown", title=row["title"] or "Unknown",
        album=row["album"] or "", year=row["year"] or "",
        track=f"{int(row['track']):02d}" if row["track"] else "")
    name = _BAD.sub("_", name).strip(" .")[:180]
    d = os.path.dirname(path)
    cand = os.path.join(d, name + ext)
    i = 2
    while os.path.exists(cand) and os.path.abspath(cand) != os.path.abspath(path):
        cand = os.path.join(d, f"{name} ({i}){ext}")
        i += 1
    return cand
