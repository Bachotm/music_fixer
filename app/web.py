import html
import threading
import logging
import os
import time
from urllib.parse import quote

from fastapi import FastAPI, Form, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

from . import config, db, filetools, pipeline, sources, translit, worker

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
for _n, _lvl in (("asyncio", logging.CRITICAL), ("aiohttp_retry", logging.ERROR),
                 ("shazamio_core", logging.WARNING), ("symphonia_bundle_mp3", logging.ERROR),
                 ("symphonia_bundle_mp3.layer3", logging.ERROR),
                 ("symphonia_bundle_mp3.layer3.requantize", logging.ERROR),
                 ("symphonia_bundle_mp3.demuxer", logging.ERROR), ("symphonia_metadata", logging.ERROR),
                 ("symphonia_metadata.id3v2.frames", logging.ERROR), ("symphonia_core", logging.ERROR)):
    logging.getLogger(_n).setLevel(_lvl)
os.makedirs(config.DATA_DIR, exist_ok=True)
db.conn()

app = FastAPI(title="music-fixer")

STATUS_BG = {"new": "нови", "pending_shazam": "чакат Shazam", "identified": "разпознати (сигурни)", "waiting_mb": "чакат MusicBrainz",
             "review": "за преглед",
             "applied": "приложени", "unmatched": "неразпознати", "error": "грешки",
             "skipped": "пропуснати"}

CSS = """
body{font-family:system-ui,sans-serif;margin:0;background:#f6f6f4;color:#222}
header{background:#1f2933;color:#fff;padding:10px 14px;display:flex;gap:14px;flex-wrap:wrap;align-items:center}
header a{color:#fff;text-decoration:none;font-weight:500}
main{padding:12px;max-width:1100px;margin:auto}
.card{background:#fff;border-radius:8px;padding:10px 12px;margin:8px 0;box-shadow:0 1px 2px #0001}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.muted{color:#777;font-size:.85em}.warn{color:#b45309;font-size:.9em}
.old{color:#999;text-decoration:line-through}
input[type=text]{padding:6px;border:1px solid #ccc;border-radius:5px;min-width:0;flex:1 1 160px}
button,.btn{padding:6px 10px;border:0;border-radius:5px;background:#2563eb;color:#fff;cursor:pointer;text-decoration:none;font-size:.9em}
.sec{background:#e5e7eb;color:#111}.ok{background:#15803d}.bad{background:#b91c1c}
.banner{background:#fef3c7;padding:8px 12px;border-radius:6px;margin:8px 0}
.stats{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:8px}
.stats a{text-decoration:none;color:inherit}.stats b{font-size:1.6em;display:block}
.done{color:#15803d;font-weight:500}.flash{color:#15803d;margin-top:6px}.err{color:#b91c1c}
button[disabled]{opacity:.6}
.songs{font-size:.88em;margin:6px 0;padding-left:18px}.songs li{margin:2px 0}
.tabs a{margin-right:6px}
#player{position:fixed;left:0;right:0;bottom:0;background:#fff;border-top:1px solid #ddd;padding:6px 10px;
  box-shadow:0 -2px 8px rgba(0,0,0,.08);display:none;z-index:10}
#player.on{display:block}#player audio{width:100%;height:36px}#player .t{font-size:.85em;margin-bottom:2px;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}#player .x{float:right;cursor:pointer;padding:0 6px}
body.playing main{padding-bottom:90px}
.play{cursor:pointer;border:none;background:#eef2ff;border-radius:6px;padding:2px 8px;margin-right:4px;font-size:.9em}
.play.now{background:#3b6ae0;color:#fff}
"""


JS = """
(function () {
  // плеър: бутон с data-play="път" пуска песента в общия плеър долу
  var pl = document.getElementById('player'), au = pl && pl.querySelector('audio'), cur = null;
  document.addEventListener('click', function (ev) {
    var b = ev.target.closest('[data-play]');
    if (b && au) {
      ev.preventDefault();
      if (cur === b && !au.paused) { au.pause(); return; }
      if (cur !== b) {
        if (cur) { cur.classList.remove('now'); cur.textContent = '▶'; }
        au.src = '/audio?path=' + encodeURIComponent(b.getAttribute('data-play'));
        pl.querySelector('.t').textContent = b.getAttribute('data-title') || '';
        cur = b;
      }
      au.play(); b.classList.add('now'); b.textContent = '⏸';
      pl.classList.add('on'); document.body.classList.add('playing');
      return;
    }
    if (ev.target.classList.contains('x') && au) {
      au.pause(); au.removeAttribute('src'); pl.classList.remove('on'); document.body.classList.remove('playing');
      if (cur) { cur.classList.remove('now'); cur.textContent = '▶'; cur = null; }
    }
  });
  if (au) {
    au.addEventListener('pause', function () { if (cur) cur.textContent = '▶'; });
    au.addEventListener('play', function () { if (cur) cur.textContent = '⏸'; });
    au.addEventListener('error', function () { pl.querySelector('.t').textContent = 'Файлът не може да се пусне (повреден или преместен)'; });
  }
  var key = 'scroll:' + location.pathname + location.search;
  var y = sessionStorage.getItem(key);
  if (y !== null) { sessionStorage.removeItem(key); window.scrollTo(0, +y); }
  document.addEventListener('submit', function (ev) {
    var f = ev.target, card = f.closest('.filecard');
    if (!card || f.hasAttribute('data-reload')) {     // обикновено изпращане: запомняме позицията
      sessionStorage.setItem(key, window.scrollY);
      return;
    }
    ev.preventDefault();                               // действие по един файл: без презареждане
    var fd = new FormData(f), b = ev.submitter;
    if (b && b.name) fd.append(b.name, b.value);
    card.style.opacity = 0.5;
    fetch(f.getAttribute('action'), {method: 'POST', body: fd, headers: {'X-Ajax': '1'}})
      .then(function (r) { return r.json(); })
      .then(function (j) {
        card.style.opacity = 1;
        if (j.remove) { card.innerHTML = '<div class="done ' + (j.ok ? '' : 'err') + '">' + j.msg + '</div>'; }
        else {
          var m = card.querySelector('.flash') || card.appendChild(document.createElement('div'));
          m.className = 'flash'; m.textContent = j.msg;
        }
      })
      .catch(function () {
        card.style.opacity = 1;
        var m = card.querySelector('.flash') || card.appendChild(document.createElement('div'));
        m.className = 'flash err'; m.textContent = 'Грешка при връзката - опитай пак';
      });
  });
})();
"""


def e(v):
    return html.escape("" if v is None else str(v))


def play_btn(path, title=None):
    t = title or os.path.basename(path)
    return f'<button type="button" class="play" data-play="{e(path)}" data-title="{e(t)}" title="Слушай">▶</button>'


def _allowed(path):
    rp = os.path.realpath(path)
    roots = [os.path.realpath(config.MUSIC_DIR), os.path.realpath(filetools.DUPES_DIR)]
    return any(rp == r or rp.startswith(r + os.sep) for r in roots)


@app.get("/audio")
def audio(path: str):
    """Пуска файла в браузъра (с превъртане). Само файлове от музикалната папка."""
    if not _allowed(path) or not os.path.isfile(path):
        return HTMLResponse("not found", status_code=404)
    kind = filetools.sniff(path)
    mt = {"mp3": "audio/mpeg", "flac": "audio/flac", "m4a": "audio/mp4", "mp4": "audio/mp4", "aac": "audio/aac",
          "wav": "audio/wav", "ogg": "audio/ogg"}.get(kind, "application/octet-stream")
    return FileResponse(path, media_type=mt)


def page(title, body):
    from . import __version__
    nav = (f'<header><b>🎵 music-fixer</b> <span class="muted" style="font-size:.75em">v{__version__}</span><a href="/">Табло</a>'
           '<a href="/files?status=waiting_mb">Чакат MB</a><a href="/files?status=review">За преглед</a><a href="/files?status=identified">Разпознати</a>'
           '<a href="/files?status=unmatched">Неразпознати</a><a href="/mb">MusicBrainz</a>'
           '<a href="/folders?status=identified">Папки</a><a href="/dupes">Дубликати</a>'
           '<a href="/aliases">Изпълнители</a></header>')
    dry = ('<div class="banner">Режим „само предлага“ (DRY_RUN): нищо не се записва по файловете, '
           'докато не натиснеш „Приложи“.</div>') if config.DRY_RUN else ""
    return HTMLResponse(f'<!doctype html><html lang="bg"><head><meta charset="utf-8">'
                        f'<meta name="viewport" content="width=device-width,initial-scale=1">'
                        f'<title>{e(title)}</title><style>{CSS}</style></head><body>{nav}<main>{dry}{body}</main>'
                        f'<div id="player"><span class="x" title="Затвори">✕</span><div class="t"></div>'
                        f'<audio controls preload="none"></audio></div>'
                        f'<script>{JS}</script></body></html>')


def back(request: Request, default="/"):
    return RedirectResponse(request.headers.get("referer") or default, status_code=303)


def reply(request: Request, msg, remove=False, ok=True):
    """Отговор за действие по един файл: JSON (без презареждане) или връщане назад."""
    if request.headers.get("x-ajax"):
        return JSONResponse({"msg": msg, "remove": remove, "ok": ok})
    return back(request)


@app.on_event("startup")
def _start():
    worker.start()


@app.get("/")
def index():
    c = db.counts()
    c["new"] = c.get("new", 0) + c.get("working", 0)
    tiles = "".join(f'<a class="card" href="/files?status={k}"><b>{c.get(k, 0)}</b>{v}</a>'
                    for k, v in STATUS_BG.items())
    tiles += f'<a class="card" href="/mb"><b>{c.get("mb_pending", 0)}</b>албума за MusicBrainz</a>'
    st = worker.state
    cur = "".join(f'<p class="muted">{e(k)}: {e(os.path.basename(v))}</p>'
                  for k, v in sorted(dict(st["current"]).items()))
    keys = (f'AcoustID: {"✓" if config.ACOUSTID_API_KEY else "✗ няма ключ"} · '
            f'Discogs: {"✓" if config.DISCOGS_TOKEN else "✗ няма ключ"} · '
            f'нишки: {config.WORKERS}')
    cur += f'<p class="muted">{keys}</p>'
    if pipeline.progress.get("recheck"):
        cur += f'<p class="muted">Във фонов режим: {e(pipeline.progress["recheck"])}</p>'
    if st.get("paused"):
        cur += '<p class="warn">Обработката е на пауза.</p>'
    if sources.mb_state["down_until"] > time.time():
        since = sources.mb_state.get("since") or time.time()
        cur += (f'<p class="warn">MusicBrainz не отговаря от {time.strftime("%H:%M", time.localtime(since))} — '
                f'обработката чака и продължава сама, щом MB отговори. Нищо не се губи. '
                f'Последна проверка: {e(sources.mb_state.get("last_probe") or "—")} (на всеки 2 мин)</p>')
    if st.get("shazam_until", 0) > time.time():
        cur += (f'<p class="warn">Shazam ограничава заявките — пауза до '
                f'{time.strftime("%H:%M", time.localtime(st["shazam_until"]))}. Останалото продължава.</p>')
    last = time.strftime("%d.%m %H:%M", time.localtime(st["last_scan"])) if st["last_scan"] else "—"
    body = f"""
    <div class="stats">{tiles}</div>
    <div class="card">{cur}<p class="muted">Последно сканиране: {last} · папка: {e(config.MUSIC_DIR)}</p>
    <div class="row">
      <form method="post" action="/scan"><button>Сканирай сега</button></form>
      <form method="post" action="/pause"><button class="sec">{"Продължи" if st["paused"] else "Пауза"}</button></form>
      <form method="post" action="/apply-identified"><button class="ok" {"disabled" if _bulk["running"] else ""}>{"Прилага се…" if _bulk["running"] else "Приложи всички сигурни"}</button></form>
      <form method="post" action="/recheck-mb"><button class="sec">Провери MB опашката</button></form>
      <form method="post" action="/reprocess"><button class="sec">Обработи отново несигурните</button></form>
      <form method="post" action="/retry-review"><button class="sec">Опитай пак всички „за преглед“</button></form>
    </div></div>"""
    return page("Табло", body)


@app.post("/scan")
def scan(request: Request):
    worker.state["force_scan"] = True
    worker.wake()
    return back(request)


@app.post("/pause")
def pause(request: Request):
    worker.state["paused"] = not worker.state["paused"]
    worker.wake()
    return back(request)


_bulk = {"running": False}


def _apply_bg():
    try:
        pipeline.apply_all_identified()
        sources.lidarr_rescan()
    finally:
        _bulk["running"] = False


@app.post("/apply-identified")
def apply_identified(request: Request):
    # върви във фонов процес: заявката не чака (иначе Traefik я прекъсва и браузърът я праща пак)
    if not _bulk["running"]:
        _bulk["running"] = True
        threading.Thread(target=_apply_bg, daemon=True).start()
    return back(request)


@app.post("/retry-review")
def retry_review(request: Request):
    db.ex("UPDATE files SET status='new', note=NULL WHERE status IN ('review','unmatched')")
    worker.wake()
    return back(request)


@app.post("/reprocess")
def reprocess(request: Request):
    db.ex("UPDATE files SET status='new', note=NULL WHERE status IN ('review','unmatched','waiting_mb','error')")
    worker.wake()
    return back(request)


@app.post("/recheck-mb")
def recheck(request: Request):
    pipeline.recheck_in_background()
    return back(request)


def _file_card(r):
    p = quote(r["path"])
    old = " · ".join(x for x in (r["old_artist"], r["old_title"], r["old_album"]) if x) or "без тагове"
    alias_btn = ""
    if r["src_artist"] and r["status"] in ("review", "identified", "waiting_mb"):
        alias_btn = (f'<form method="post" action="/alias" data-reload><input type="hidden" name="latin" value="{e(r["src_artist"])}">'
                     f'<input type="hidden" name="preferred" value="{e(r["artist"])}">'
                     f'<button class="sec" title="Важи за всички песни на този изпълнител">'
                     f'Запомни: {e(r["src_artist"])} → {e(r["artist"])}</button></form>')
    extra = ""
    if r["status"] == "applied" and r["backup"]:
        extra += '<button class="sec" name="action" value="undo" title="Връща оригиналните тагове и име">↶ Върни</button>'
    if r["status"] == "error":
        kind = filetools.sniff(r["path"])
        ext = filetools.FORMATS.get(kind)
        if ext and not r["path"].lower().endswith(ext):
            extra += f'<button class="ok" name="action" value="fixext">Смени на {e(ext)}</button>'
    return f"""
    <div class="card filecard">
      <div class="muted">{play_btn(r["path"], (r["artist"] or "") + " — " + (r["title"] or os.path.basename(r["path"])))}{e(r["path"])}</div>
      <div class="old">{e(old)}</div>
      <form method="post" action="/file/save" class="row">
        <input type="hidden" name="path" value="{e(r["path"])}">
        <input type="text" name="artist" value="{e(r["artist"])}" placeholder="Изпълнител">
        <input type="text" name="title" value="{e(r["title"])}" placeholder="Песен">
        <input type="text" name="album" value="{e(r["album"])}" placeholder="Албум">
        <input type="text" name="year" value="{e(r["year"])}" placeholder="Година" style="flex:0 0 70px">
        <button class="ok" name="action" value="apply">Приложи</button>
        <button class="sec" name="action" value="save">Запази</button>
        <button class="sec" name="action" value="search">Търси с тези данни</button>
      </form>
      <div class="row" style="margin-top:6px">
        <span class="muted">източник: {e(r["source"])} · {e(r["confidence"])}{" · MB ✓" if r["mb_release_id"] else ""}</span>
        {f'<span class="warn">{e(r["note"])}</span>' if r["note"] else ""}
      </div>
      <div class="row" style="margin-top:6px">
        {alias_btn}
        <form method="post" action="/file/action"><input type="hidden" name="path" value="{e(r["path"])}">
          {extra}
          <button class="sec" name="action" value="retry">Опитай пак</button>
          <button class="bad" name="action" value="skip">Пропусни</button></form>
      </div>
    </div>"""


@app.get("/files")
def files(status: str = "review", offset: int = 0):
    rows = db.q("SELECT * FROM files WHERE status=? ORDER BY artist, album, track LIMIT 100 OFFSET ?",
                (status, offset))
    total = db.one("SELECT COUNT(*) n FROM files WHERE status=?", (status,))["n"]
    nav = ""
    if offset + 100 < total:
        nav = f'<a class="btn sec" href="/files?status={e(status)}&offset={offset + 100}">Следващи →</a>'
    body = (f'<h3>{e(STATUS_BG.get(status, status))} ({total})</h3>'
            f'<p><a class="btn sec" href="/folders?status={e(status)}">Виж по папки</a></p>'
            + "".join(_file_card(r) for r in rows) + nav)
    return page(STATUS_BG.get(status, status), body)


@app.post("/file/save")
def file_save(request: Request, path: str = Form(...), artist: str = Form(""), title: str = Form(""),
              album: str = Form(""), year: str = Form(""), action: str = Form("save")):
    row = db.one("SELECT * FROM files WHERE path=?", (path,))
    if not row:
        return reply(request, "Файлът вече не е в списъка (обработен или преместен)", remove=True, ok=False)
    if action == "search":
        if not title.strip():
            return reply(request, "Попълни поне името на песента", ok=False)
        db.update_file(path, artist=artist.strip() or None, title=title.strip(), album=album.strip() or None,
                       year=year.strip() or None, status="new", source="hint", note="търсене по ръчно въведени данни")
        worker.wake()
        return reply(request, "🔍 Ще се търси с въведените данни", remove=True)
    changed = (artist, title, album, year) != (row["artist"], row["title"], row["album"], row["year"])
    fields = dict(artist=artist or None, title=title or None, album=album or None, year=year or None,
                  status="identified", confidence="high")
    if changed:
        fields["source"] = "manual"
    db.update_file(path, **fields)
    if action == "apply":
        new_path = pipeline.apply(path)
        if not new_path:
            r = db.one("SELECT note FROM files WHERE path=?", (path,))
            return reply(request, "✗ Не можа да се приложи: " + ((r and r["note"]) or "файлът липсва"),
                         remove=False, ok=False)
        sources.lidarr_rescan_later()
        return reply(request, "✓ Приложено: " + os.path.basename(new_path), remove=True)
    return reply(request, "✓ Запазено (в „Разпознати“)")


@app.post("/file/action")
def file_action(request: Request, path: str = Form(...), action: str = Form(...)):
    if action == "retry":
        db.update_file(path, status="new", note=None)
        worker.wake()
        return reply(request, "↻ Ще се обработи отново", remove=True)
    if action == "skip":
        db.update_file(path, status="skipped")
        return reply(request, "Пропусната", remove=True)
    if action == "undo":
        new, err = filetools.restore(path)
        if not new:
            return reply(request, "✗ " + err, ok=False)
        sources.lidarr_rescan_later()
        return reply(request, "↶ Върната: " + os.path.basename(new) + (f" ({err})" if err else ""), remove=True)
    if action == "fixext":
        try:
            new = filetools.fix_extension(path)
        except OSError as ex:
            return reply(request, f"✗ {ex}", ok=False)
        if not new:
            return reply(request, "Не знам какво е разширението", ok=False)
        worker.wake()
        return reply(request, "✓ Преименуван на " + os.path.basename(new), remove=True)
    return reply(request, "?")


@app.get("/mb")
def mb_queue(status: str = "pending"):
    rows = db.q("SELECT q.*, (SELECT COUNT(*) FROM files f WHERE f.deezer_album_id=q.deezer_album_id) mine "
                "FROM mb_queue q WHERE status=? ORDER BY artist, year", (status,))
    cards = ""
    for r in rows:
        aid = str(r["deezer_album_id"])
        if aid.startswith("dc:"):
            src_btns = (f'<a class="btn" href="https://www.discogs.com/release/{e(aid[3:])}" target="_blank">'
                        f'Discogs → импорт в MB</a>')
            src_lbl = '<span class="muted"> · източник: Discogs</span>'
        else:
            link = sources.harmony_link(aid, r["upc"])
            src_btns = (f'<a class="btn" href="{e(link)}" target="_blank">Импортирай с Harmony</a>'
                        f'<a class="btn sec" href="https://www.deezer.com/album/{e(aid)}" target="_blank">Deezer</a>')
            src_lbl = ""
        from urllib.parse import quote_plus
        src_btns += (f'<a class="btn sec" target="_blank" href="https://musicbrainz.org/search?type=release&method=indexed'
                     f'&query={quote_plus((r["album"] or "") + " " + (r["artist"] or ""))}">Търси в MB</a>')
        if status == "ignored":
            ignore_btn = (f'<form method="post" action="/mb/unignore"><input type="hidden" name="id" '
                          f'value="{e(r["deezer_album_id"])}"><button class="sec">Върни в чакащи</button></form>')
        else:
            ignore_btn = (f'<form method="post" action="/mb/ignore"><input type="hidden" name="id" '
                          f'value="{e(r["deezer_album_id"])}"><button class="bad">Игнорирай</button></form>')
        cards += f"""<div class="card filecard"><b>{e(r["artist"])}</b> — {e(r["album"])} <span class="muted">({e(r["year"])},
          {e(r["tracks"])} песни, твои: {r["mine"]})</span>{src_lbl}
          <div class="row" style="margin-top:6px">
            {src_btns}
            <form method="post" action="/mb/check"><input type="hidden" name="id" value="{e(r["deezer_album_id"])}">
              <button class="ok">Добавих го — провери</button></form>
            {ignore_btn}
          </div>
          <form method="post" action="/mb/link" class="row" style="margin-top:6px">
            <input type="hidden" name="id" value="{e(r["deezer_album_id"])}">
            <input type="text" name="mbid" placeholder="Вече е в MB? Постави линк към изданието (…/release/…)">
            <button class="sec">Свържи</button></form></div>"""
    tabs = ('<div class="row"><a class="btn sec" href="/mb?status=pending">Чакащи</a>'
            '<a class="btn sec" href="/mb?status=imported">Добавени</a>'
            '<a class="btn sec" href="/mb?status=ignored">Игнорирани</a></div>')
    help_ = ('<p class="muted">Harmony отваря попълнен редактор в MusicBrainz. Провери кирилицата, '
             'изпълнителя и типа на албума, след това натисни „Enter edit“. Като се появи в MB, '
             'контейнерът сам ще допише MBID в твоите файлове. Албумите от Discogs се импортират със '
             'userscript-а „Import Discogs releases to MusicBrainz“ (бутон на страницата в Discogs).</p>')
    return page("MusicBrainz", f"<h3>Албуми, които липсват в MusicBrainz ({len(rows)})</h3>{help_}{tabs}{cards}")


@app.post("/mb/check")
def mb_check(request: Request, id: str = Form(...)):
    try:
        n = pipeline.recheck_mb_queue(only_id=id)
    except sources.MBUnavailable:
        return reply(request, "MusicBrainz не отговаря в момента — опитай след малко", ok=False)
    if n:
        return reply(request, f"✓ Намерен в MusicBrainz — {n} песни отидоха в „Разпознати“", remove=True)
    q = db.one("SELECT status FROM mb_queue WHERE deezer_album_id=?", (id,))
    if q and q["status"] == "imported":
        return reply(request, "✓ Песните вече са разпознати", remove=True)
    return reply(request, "Още не го намирам в MusicBrainz. Ако току-що си го добавил, "
                          "изчакай минута и опитай пак.", ok=False)


@app.post("/mb/link")
def mb_link(request: Request, id: str = Form(...), mbid: str = Form("")):
    try:
        n, total, err = pipeline.link_queue_release(id, mbid)
    except sources.MBUnavailable:
        return reply(request, "MusicBrainz не отговаря в момента — опитай след малко", ok=False)
    if err:
        return reply(request, "✗ " + err, ok=False)
    if n == total:
        return reply(request, f"✓ Свързан — всички {n} песни отидоха в „Разпознати (сигурни)“", remove=True)
    if n:
        return reply(request, f"Свързани {n} от {total} песни. Останалите не съвпадат по заглавие/дължина "
                              f"с това издание — пробвай друго издание от същия албум.")
    return reply(request, "Нито една песен не съвпада с това издание (заглавия/дължини). "
                          "Пробвай друго издание или ги оправи ръчно от „Чакат MB“.", ok=False)


@app.post("/mb/unignore")
def mb_unignore(request: Request, id: str = Form(...)):
    db.ex("UPDATE mb_queue SET status='pending' WHERE deezer_album_id=?", (id,))
    return reply(request, "Върнат в чакащи", remove=True)


@app.post("/mb/ignore")
def mb_ignore(request: Request, id: str = Form(...)):
    db.ex("UPDATE mb_queue SET status='ignored' WHERE deezer_album_id=?", (id,))
    return reply(request, "Игнориран", remove=True)


@app.get("/aliases")
def aliases():
    rows = db.q("SELECT * FROM artist_alias ORDER BY preferred")
    lst = "".join(f'<div class="card row"><span>{e(r["latin"])} → <b>{e(r["preferred"])}</b></span>'
                  f'<form method="post" action="/alias/delete"><input type="hidden" name="latin" value="{e(r["latin"])}">'
                  f'<button class="bad">×</button></form></div>' for r in rows)
    form = """<form method="post" action="/alias" class="card row">
      <input type="text" name="latin" placeholder="Латиница (Slavi Trifonov)">
      <input type="text" name="preferred" placeholder="Как да се пише (Слави Трифонов)">
      <button>Добави</button></form>"""
    return page("Изпълнители", f"<h3>Изписване на изпълнители</h3>"
                f"<p class='muted'>Веднъж зададено, важи автоматично за всички песни.</p>{form}{lst}")


@app.post("/alias")
def alias_add(request: Request, latin: str = Form(...), preferred: str = Form(...)):
    key = translit.norm(latin)
    db.ex("INSERT OR REPLACE INTO artist_alias(latin, preferred) VALUES(?,?)", (key, preferred.strip()))
    # прилагаме веднага към чакащите песни
    for r in db.q("SELECT path, artist, album_artist, src_artist, note FROM files "
                  "WHERE status IN ('review','identified','waiting_mb')"):
        if key in (translit.norm(r["artist"]), translit.norm(r["src_artist"])):
            fields = {"artist": preferred.strip()}
            if key in (translit.norm(r["album_artist"]), translit.norm(r["src_artist"])) or not r["album_artist"]:
                fields["album_artist"] = preferred.strip()
            note = (r["note"] or "").replace("потвърди изписването на изпълнителя", "").strip("; ")
            row = dict(db.one("SELECT * FROM files WHERE path=?", (r["path"],)))
            row.update(fields)
            tnotes = pipeline.cyrillize_titles(row)
            fields.update(title=row["title"], album=row["album"])
            note = "; ".join(x for x in [note] + tnotes if x)
            fields["note"] = note or None
            if not note and row.get("source") in ("shazam", "acoustid"):
                fields.update(status="identified", confidence="high")
            db.update_file(r["path"], **fields)
    return back(request, "/aliases")


@app.post("/alias/delete")
def alias_delete(request: Request, latin: str = Form(...)):
    db.ex("DELETE FROM artist_alias WHERE latin=?", (latin,))
    return back(request, "/aliases")


# ------------------------------------------------------------------ по папки
FOLDER_STATUSES = ("identified", "review", "waiting_mb", "pending_shazam", "unmatched", "applied", "error")


def _rel(d):
    r = os.path.relpath(d, config.MUSIC_DIR)
    return "/" if r == "." else r


@app.get("/folders")
def folders(status: str = "identified", offset: int = 0):
    rows = db.q("SELECT path, artist, title, album, year, track, note, backup FROM files WHERE status=? ORDER BY path",
                (status,))
    groups = {}
    for r in rows:
        groups.setdefault(os.path.dirname(r["path"]), []).append(r)
    keys = sorted(groups)
    tabs = "".join(f'<a class="btn sec" href="/folders?status={k}">{e(STATUS_BG[k])}</a>' for k in FOLDER_STATUSES)
    cards = ""
    for d in keys[offset:offset + 30]:
        fs = groups[d]
        fs.sort(key=lambda r: (r["track"] or 999, r["path"]))
        arts = sorted({r["artist"] for r in fs if r["artist"]})
        albs = sorted({r["album"] for r in fs if r["album"]})
        songs = "".join(
            f'<li>{play_btn(r["path"], (r["artist"] or "") + " — " + (r["title"] or ""))}{e(r["track"]) + ". " if r["track"] else ""}<b>{e(r["artist"] or "?")}</b> — {e(r["title"] or os.path.basename(r["path"]))}'
            f'{" <span class=muted>(" + e(r["album"]) + ")</span>" if r["album"] and len(albs) > 1 else ""}</li>'
            for r in fs[:40])
        if len(fs) > 40:
            songs += f'<li class="muted">… и още {len(fs) - 40}</li>'
        btns = ""
        if status in ("identified", "review"):
            btns += '<button class="ok" name="action" value="apply">Приложи папката</button>'
        if status == "applied" and any(r["backup"] for r in fs):
            btns += '<button class="sec" name="action" value="undo">↶ Върни папката</button>'
        if status != "applied":
            btns += '<button class="bad" name="action" value="skip">Пропусни папката</button>'
        search = ""
        if status != "applied":
            search = f"""<div class="row" style="margin-top:6px">
              <input type="text" name="artist" value="{e(arts[0] if len(arts) == 1 else "")}" placeholder="Изпълнител за цялата папка">
              <input type="text" name="album" value="{e(albs[0] if len(albs) == 1 else "")}" placeholder="Албум (по желание)">
              <button name="action" value="search">Търси папката с тези данни</button></div>"""
        cards += f"""<div class="card filecard"><form method="post" action="/folder/action">
          <input type="hidden" name="folder" value="{e(d)}"><input type="hidden" name="status" value="{e(status)}">
          <b>{e(_rel(d))}</b> <span class="muted">({len(fs)} песни{" · " + e(", ".join(albs[:2])) if albs else ""})</span>
          <ul class="songs">{songs}</ul>
          <div class="row">{btns}</div>{search}</form></div>"""
    nav = ""
    if offset + 30 < len(keys):
        nav = f'<a class="btn sec" href="/folders?status={e(status)}&offset={offset + 30}">Следващи папки →</a>'
    head = (f'<h3>{e(STATUS_BG.get(status, status))} — по папки ({len(keys)} папки, {len(rows)} песни)</h3>'
            f'<div class="row tabs">{tabs}</div>'
            '<p class="muted">„Търси папката“ задава изпълнителя (и албума) на всички песни в папката и ги търси '
            'отново с предимство. Заглавията се взимат от всяка песен.</p>')
    return page("Папки", head + cards + nav)


@app.post("/folder/action")
def folder_action(request: Request, folder: str = Form(...), status: str = Form(...), action: str = Form(...),
                  artist: str = Form(""), album: str = Form("")):
    rows = [r for r in db.q("SELECT * FROM files WHERE status=? AND path > ? AND path < ?",
                            (status, folder + "/", folder + "0"))
            if os.path.dirname(r["path"]) == folder]
    if not rows:
        return reply(request, "Няма песни (вече обработени?)", remove=True)
    n = 0
    if action == "apply":
        for r in rows:
            if r["title"] and r["artist"] and pipeline.apply(r["path"]):
                n += 1
        sources.lidarr_rescan_later()
        return reply(request, f"✓ Приложени {n} от {len(rows)}", remove=True)
    if action == "undo":
        errs = []
        for r in rows:
            new, err = filetools.restore(r["path"])
            if new:
                n += 1
            elif err:
                errs.append(err)
        sources.lidarr_rescan_later()
        return reply(request, f"↶ Върнати {n} от {len(rows)}" + (f" ({errs[0]})" if errs else ""), remove=True)
    if action == "skip":
        for r in rows:
            db.update_file(r["path"], status="skipped")
        return reply(request, f"Пропуснати {len(rows)}", remove=True)
    if action == "search":
        artist, album = artist.strip(), album.strip()
        if not artist and not album:
            return reply(request, "Попълни изпълнител и/или албум", ok=False)
        from . import tags as _tags
        for r in rows:
            title = r["title"] or _tags.guess_from_filename(r["path"])[1]
            if not title:
                continue
            db.update_file(r["path"], artist=artist or r["artist"], album=album or None, title=title,
                           status="new", source="hint", note="търсене по ръчно въведени данни (папка)")
            n += 1
        worker.wake()
        return reply(request, f"🔍 {n} песни ще се търсят с тези данни", remove=True)
    return reply(request, "?")


# ------------------------------------------------------------------ дубликати
@app.get("/dupes")
def dupes(offset: int = 0):
    groups = filetools.find_duplicates()
    cards = ""
    for i, g in enumerate(groups[offset:offset + 40], offset):
        items = []
        for r in g:
            inf = filetools.audio_info(r["path"]) or {"bitrate": 0, "lossless": False, "size": 0}
            items.append((r, inf))
        best = max(items, key=lambda x: (x[1]["lossless"], x[1]["bitrate"], x[1]["size"]))[0]["path"]
        lst = ""
        for r, inf in items:
            q = "FLAC" if inf["lossless"] else f'{inf["bitrate"]} kbps'
            mark = " ⭐" if r["path"] == best else ""
            lst += (f'<li>{play_btn(r["path"], _rel(r["path"]))}{e(_rel(r["path"]))} <span class="muted">· {q} · {inf["size"] / 1e6:.1f} MB · '
                    f'{int(r["duration"] or 0) // 60}:{int(r["duration"] or 0) % 60:02d} · {e(STATUS_BG.get(r["status"], r["status"]))}</span>{mark}</li>')
        first = g[0]
        cards += f"""<div class="card filecard"><form method="post" action="/dupe/keep">
          <b>{e(first["artist"])}</b> — {e(first["title"])} <span class="muted">({len(g)} файла)</span>
          <ul class="songs">{lst}</ul>
          <input type="hidden" name="paths" value="{e(chr(10).join(r["path"] for r in g))}">
          <input type="hidden" name="keep" value="{e(best)}">
          <div class="row"><button class="ok">Остави ⭐, премести другите</button></div></form></div>"""
    nav = ""
    if offset + 40 < len(groups):
        nav = f'<a class="btn sec" href="/dupes?offset={offset + 40}">Следващи →</a>'
    head = (f"<h3>Дубликати ({len(groups)} групи)</h3>"
            f'<p class="muted">⭐ = най-доброто качество (FLAC, после най-висок битрейт). Другите се местят в '
            f'<code>{e(filetools.DUPES_DIR)}</code> — нищо не се трие, можеш да ги прегледаш и изтриеш ръчно.</p>')
    return page("Дубликати", head + cards + nav)


@app.post("/dupe/keep")
def dupe_keep(request: Request, paths: str = Form(...), keep: str = Form(...)):
    moved = 0
    for p in paths.split("\n"):
        p = p.strip()
        if p and p != keep and os.path.exists(p):
            try:
                filetools.move_duplicate(p)
                moved += 1
            except OSError as ex:
                return reply(request, f"✗ {ex}", ok=False)
    sources.lidarr_rescan_later()
    return reply(request, f"✓ Преместени {moved}", remove=True)
