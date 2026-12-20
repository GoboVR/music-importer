#!/usr/bin/env python3
"""Music Importer: add songs to the family music library. Standard library + mutagen."""
import array, base64, hashlib, hmac, json, os, re, secrets, shutil, signal, subprocess, sys, threading, time, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import mutagen
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3, USLT, TALB, TCON, TDRC, TIT2, TPE1, TPE2, TRCK, ID3NoHeaderError
from mutagen.mp4 import MP4, MP4Cover
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis

APP = Path(__file__).resolve().parent
CFG = {"port": 8780, "library": "/DATA/Media/Music", "pin": "", "ma_url": "http://127.0.0.1:8095",
       "ma_token": "", "max_upload_mb": 500, "max_minutes": 180}
if (APP / "config.json").exists():
    CFG.update(json.loads((APP / "config.json").read_text()))
LIB = Path(CFG["library"]).resolve()
TMP = APP / "tmp"
HISTORY = APP / "history.json"
TRASH = APP / "trash"  # removed songs land here, never deleted
STAMP = APP / "last-update"
YTDLP = [sys.executable, str(APP / "bin/yt-dlp"), "--ignore-config", "--no-warnings",
         "--ies", "default,-generic", "--socket-timeout", "20"]
if (APP / "bin/deno").exists():  # JavaScript runtime that YouTube needs
    YTDLP += ["--js-runtimes", f"deno:{APP / 'bin/deno'}"]
FF = ["ffmpeg", "-v", "error", "-nostdin", "-y", "-protocol_whitelist", "file,pipe"]
AUDIO = {"mp3", "flac", "ogg", "opus", "m4a", "aac", "wav", "wma", "aif", "aiff", "webm"}
JOBS = {}
SAVE_LOCK = threading.Lock()
WORK = threading.Semaphore(2)  # downloads/conversions at once


class Oops(Exception):
    def __init__(self, msg, code=400, **extra):
        super().__init__(msg)
        self.code, self.extra = code, extra


def run(cmd, timeout=900):
    p = subprocess.run(cmd, capture_output=True, timeout=timeout)
    if p.returncode:
        sys.stderr.write(p.stderr.decode(errors="replace")[-2000:] + "\n")
        raise RuntimeError(p.stderr.decode(errors="replace")[-500:])
    return p.stdout


def new_job():
    jid = secrets.token_hex(12)
    d = TMP / jid
    d.mkdir(parents=True)
    JOBS[jid] = {"id": jid, "dir": d, "state": "working", "progress": 0, "made": time.time()}
    return JOBS[jid]


def drop_job(jid):
    job = JOBS.pop(jid, None)
    if job:
        shutil.rmtree(job["dir"], ignore_errors=True)


def cancel(jid):
    job = JOBS.get(jid)
    if job:
        job["cancelled"] = True
        if job.get("proc"):
            try:
                os.killpg(job["proc"].pid, signal.SIGKILL)  # the downloader and its helpers
            except ProcessLookupError:
                pass
        drop_job(jid)


def janitor():
    while True:
        for jid, j in list(JOBS.items()):
            if time.time() - j["made"] > 6 * 3600:
                drop_job(jid)
        time.sleep(600)


def duration(path):
    try:
        return float(run(["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-show_entries",
                          "format=duration", "-of", "csv=p=0", str(path)], 60))
    except Exception:
        raise Oops("That file doesn't look like music we can read.")


def codec(path):
    return run(["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-select_streams", "a:0",
                "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(path)], 60).decode().strip().strip(",")


def prepare(job):
    """Make a browser-friendly preview and a waveform for the trim editor."""
    src = job["src"]
    job["duration"] = duration(src)
    run(FF + ["-i", str(src), "-vn", "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart",
              str(job["dir"] / "preview.m4a")])
    pcm = array.array("h", run(FF + ["-i", str(src), "-vn", "-ac", "1", "-ar", "2000", "-f", "s16le", "pipe:1"]))
    step = max(1, len(pcm) // 600)
    peaks = [max(map(abs, pcm[i:i + step])) for i in range(0, len(pcm), step)]
    top = max(peaks, default=1) or 1
    job["peaks"] = [round(p / top, 2) for p in peaks]
    job["state"] = "ready"


def public(job):
    return {k: v for k, v in job.items() if k not in ("dir", "src", "made", "proc", "cancelled")}


def read_tags(path):
    try:
        m = mutagen.File(path, easy=True)
        t = (m.tags if m else None) or {}
        get = lambda k: str((t.get(k) or [""])[0])
        return {"title": get("title"), "artist": get("artist"), "album": get("album"),
                "albumartist": get("albumartist"), "year": get("date")[:4],
                "track": get("tracknumber").split("/")[0], "genre": get("genre")}
    except Exception:
        return {}


# ---------- what we already have ----------
def norm(text):
    text = re.sub(r"[\(\[][^)\]]*(official|video|audio|lyric|remaster)[^)\]]*[\)\]]", "", str(text or ""), flags=re.I)
    return " ".join(re.findall(r"\w+", text.lower()))


def library_songs():
    """(artist, title) of every song, going by folder and file names."""
    songs = []
    for f in LIB.rglob("*"):
        if f.suffix[1:].lower() in AUDIO and not f.name.startswith("."):
            title = re.sub(r"^\d{1,3}\s*[-.]\s*", "", f.stem)
            parts = f.relative_to(LIB).parts
            artist = parts[0] if len(parts) > 1 else ""
            if not artist and " - " in title:
                artist, title = title.split(" - ", 1)
            songs.append((norm(artist), norm(title)))
    return songs


def have(songs, text):
    text = f" {norm(text)} "
    return any(a and t and f" {a} " in text and f" {t} " in text for a, t in songs)


# ---------- lyrics (LRCLIB) ----------
LRC_TIME = re.compile(r"\[(\d{1,3}):(\d{2}(?:\.\d{1,3})?)\]")


def find_lyrics(body):
    title, artist, query = (str(body.get(k) or "").strip()[:200] for k in ("title", "artist", "q"))
    short = re.sub(r"\s*[\(\[][^)\]]*[\)\]]", "", title).strip()
    if query:
        tries = [{"q": query}]
    elif title:
        tries = [{"track_name": t, "artist_name": artist} for t in dict.fromkeys((title, short)) if t]
        tries.append({"q": f"{artist} {short or title}".strip()})
    else:
        raise Oops("Fill in the song title first.")
    found = []
    for params in tries:
        req = urllib.request.Request("https://lrclib.net/api/search?" + urllib.parse.urlencode(params),
                                     headers={"User-Agent": "music-importer/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                found = json.loads(r.read(4 * 1048576))
        except Exception as e:
            sys.stderr.write(f"lyrics search failed: {e!r}\n")
            raise Oops("Couldn't reach the lyrics website. Try again in a moment.", 502)
        found = [f for f in found if f.get("syncedLyrics") or f.get("plainLyrics")]
        if found:
            break
    try:
        length = float(body.get("duration") or 0)
    except ValueError:
        length = 0
    # closest length first, timed lyrics before plain ones
    found.sort(key=lambda f: (bool(length) and abs((f.get("duration") or 0) - length) > 3, not f.get("syncedLyrics")))
    return {"items": [{"title": f.get("trackName"), "artist": f.get("artistName"), "album": f.get("albumName"),
                       "duration": f.get("duration"), "synced": f.get("syncedLyrics") or "",
                       "plain": f.get("plainLyrics") or ""} for f in found[:8]]}


def sponsor_segments(video_id):
    """Non-music parts of a YouTube video, from SponsorBlock. Empty on any problem."""
    cats = ["sponsor", "selfpromo", "interaction", "intro", "outro", "preview", "music_offtopic", "filler"]
    prefix = hashlib.sha256(video_id.encode()).hexdigest()[:4]
    url = "https://sponsor.ajay.app/api/skipSegments/" + prefix + "?" + urllib.parse.urlencode(
        {"categories": json.dumps(cats)})
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "music-importer/1.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            found = json.loads(r.read(8 * 1048576))
    except Exception as e:
        sys.stderr.write(f"SponsorBlock lookup failed: {e!r}\n")
        return []
    for entry in found:
        if entry.get("videoID") == video_id:
            segs = [{"start": round(float(s["segment"][0]), 2), "end": round(float(s["segment"][1]), 2),
                     "category": s.get("category") or ""}
                    for s in entry.get("segments") or []
                    if s.get("actionType", "skip") != "mute" and len(s.get("segment") or []) == 2]
            return sorted(segs, key=lambda s: s["start"])
    return []


def line_by_line(text):
    """Drop word-by-word timing, which Music Assistant can't show. The line times stay."""
    # a separate "<word:start:end|word:start:end>" line under each line
    text = re.sub(r"(?m)^[ \t]*<.*:\d+(\.\d+)?:\d+(\.\d+)?>[ \t]*(\n|$)", "", text)
    # times inside the line: "[00:01.00]<00:01.00>one <00:01.50>two"
    text = re.sub(r"[ \t]*<\d{1,3}:\d{2}(\.\d{1,3})?>[ \t]*", " ", text)
    text = re.sub(r"\{(agent:[^}\n]*|bg)\}", "", text)  # who is singing
    return "\n".join(re.sub(r"^((\[[\d:.]+\])*) +| +$", r"\1", l) for l in text.split("\n"))


def shift_lrc(text, offset):
    """Move timestamps earlier after the start of a song was cut off."""
    out = []
    for line in text.splitlines():
        times = LRC_TIME.findall(line)
        if not times:
            out.append(line)
            continue
        words = LRC_TIME.sub("", line)
        kept = [t for t in (int(m) * 60 + float(s) - offset for m, s in times) if t >= 0]
        if kept:
            out.append("".join(f"[{int(t // 60):02d}:{t % 60:05.2f}]" for t in kept) + words)
    return "\n".join(out)


def read_lyrics(data, start=0.0, end=0.0, total=0.0):
    """(timed, plain) text from what the page sent. Both empty means none chosen."""
    if not isinstance(data, dict):
        return "", ""
    # converted before the length limit, since word timing makes lyrics several times longer
    clean = lambda k: line_by_line(re.sub(r"[\x00-\x08\x0b-\x1f]", "", str(data.get(k) or "").replace("\r\n", "\n")))[:20000].strip()
    synced, plain = clean("synced"), clean("plain")
    if not synced and LRC_TIME.search(plain):
        synced, plain = plain, ""
    length = float(data.get("duration") or 0)
    # Shift only if the lyrics were timed for the uncut song, not for the part that was kept.
    if synced and start and length and abs(length - total) < abs(length - (end - start)):
        synced = shift_lrc(synced, start)
    if synced and not plain:
        plain = "\n".join(LRC_TIME.sub("", l).strip() for l in synced.splitlines() if LRC_TIME.search(l)).strip()
    return synced, plain


def embed_lyrics(path, text):
    ext = path.suffix[1:].lower()
    if ext in ("mp3", "aiff", "aif"):
        if ext == "mp3":
            try:
                tags = ID3(path)
            except ID3NoHeaderError:
                tags = ID3()
        else:
            from mutagen.aiff import AIFF
            a = AIFF(path)
            if a.tags is None:
                a.add_tags()
            tags = a.tags
        tags.delall("USLT")
        if text:
            tags.add(USLT(encoding=3, lang="eng", desc="", text=text))
        tags.save(path) if ext == "mp3" else a.save()
        return
    if ext == "m4a":
        a, key = MP4(path), "\xa9lyr"
    elif ext in ("flac", "opus", "ogg"):
        a, key = {"flac": FLAC, "opus": OggOpus, "ogg": OggVorbis}[ext](path), "lyrics"
        if a.tags is None:
            a.add_tags()
    else:
        return
    if key in a:
        del a[key]
    if text:
        a[key] = [text]
    a.save()


def trash(path):
    TRASH.mkdir(exist_ok=True)
    shutil.move(str(path), str(TRASH / f"{int(time.time())} {path.name}"))


def write_lrc(song, synced):
    """The .lrc file next to a song, which Music Assistant reads for scrolling lyrics."""
    lrc = song.with_suffix(".lrc")
    if lrc.exists():
        trash(lrc)
    if synced:
        lrc.write_text(synced + "\n", encoding="utf-8")
        os.chmod(lrc, 0o644)


def set_lyrics(body):
    """Change the lyrics of a song that was already added."""
    with SAVE_LOCK:
        rel = str(body.get("path") or "")
        song = LIB / rel
        if not rel or not any(h.get("path") == rel for h in history()) or not song.is_file() \
                or not song.resolve().is_relative_to(LIB):
            raise Oops("That song can't be changed here.")
        synced, plain = read_lyrics(body.get("lyrics"))
        if not plain and not synced:
            raise Oops("Pick or paste some lyrics first.")
        embed_lyrics(song, plain)
        write_lrc(song, synced)
        os.utime(song)  # so Music Assistant reads it again
    sync()
    return {"message": "Lyrics saved."}


# ---------- cover art (iTunes catalog) ----------
def find_art(body):
    artist, title, album, query = (str(body.get(k) or "").strip()[:200] for k in ("artist", "title", "album", "q"))
    # an album name means album art; otherwise look the song up
    kind = "album" if body.get("whole") else "song"
    term = query or f"{artist} {album if kind == 'album' else title}".strip()
    if not term:
        return {"items": []}
    url = "https://itunes.apple.com/search?" + urllib.parse.urlencode(
        {"term": term, "media": "music", "entity": kind, "limit": 25})
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            found = json.loads(r.read(4 * 1048576))["results"]
    except Exception as e:
        sys.stderr.write(f"cover search failed: {e!r}\n")
        raise Oops("Couldn't look up cover pictures. Try again in a moment.", 502)
    want_artist, want_album = norm(artist), norm(album)
    items = {}
    for f in found:
        small = f.get("artworkUrl100")
        if not small:
            continue
        a, c = norm(f.get("artistName")), norm(f.get("collectionName"))
        match = bool(want_artist) and f" {want_artist} " in f" {a} "
        items.setdefault(small, {"artist": f.get("artistName"), "album": f.get("collectionName"), "small": small,
                                 "url": small.replace("100x100bb", "1000x1000bb"), "match": match,
                                 "rank": (not match, not (want_album and c == want_album))})
    return {"items": sorted(items.values(), key=lambda i: i["rank"])[:6]}


def use_art(body):
    """Put a picture picked from the catalog on a song that is waiting to be saved."""
    job = JOBS.get(body.get("id"))
    if not job:
        raise Oops("This song expired. Please add it again.")
    u = urllib.parse.urlparse(str(body.get("url") or ""))
    if u.scheme != "https" or not (u.hostname or "").endswith(".mzstatic.com") or u.netloc != u.hostname:
        raise Oops("That picture can't be used.")
    try:
        with urllib.request.urlopen(u.geturl(), timeout=30) as r:
            data = r.read(10 * 1048576)
    except Exception as e:
        sys.stderr.write(f"cover download failed: {e!r}\n")
        raise Oops("Couldn't download that cover picture. Try again.", 502)
    if not image_mime(data):
        raise Oops("That picture can't be used.")
    (job["dir"] / "cover").write_bytes(data)
    return {}


# ---------- updates ----------
def update_downloader():
    out = run([sys.executable, str(APP / "bin/yt-dlp"), "--ignore-config", "-U"], 300).decode()
    if (APP / "bin/deno").exists():
        run([str(APP / "bin/deno"), "upgrade"], 600)
    STAMP.touch()
    return "up to date" in out


def weekly_update():
    time.sleep(300)
    while True:
        if not STAMP.exists() or time.time() - STAMP.stat().st_mtime > 7 * 86400:
            try:
                update_downloader()
            except Exception as e:
                sys.stderr.write(f"weekly update failed: {e!r}\n")
        time.sleep(6 * 3600)


def history():
    return json.loads(HISTORY.read_text()) if HISTORY.exists() else []


def remove(body):
    with SAVE_LOCK:
        hist = history()
        rel = str(body.get("path") or "")
        if not any(h.get("path") == rel for h in hist) or not rel:
            raise Oops("That song can't be removed here.")
        src = LIB / rel
        if src.is_file() and src.resolve().is_relative_to(LIB):
            trash(src)
            if src.with_suffix(".lrc").is_file():
                trash(src.with_suffix(".lrc"))
            art = src.parent / "cover.jpg"
            if art.is_file() and not any(f.suffix[1:].lower() in AUDIO for f in src.parent.iterdir()):
                trash(art)
            for folder in (src.parent, src.parent.parent):
                if folder != LIB and folder.is_relative_to(LIB) and not any(folder.iterdir()):
                    folder.rmdir()
        HISTORY.write_text(json.dumps([h for h in hist if h.get("path") != rel]))
    sync()
    return {"message": "Removed."}


# ---------- links ----------
def check_url(url):
    url = str(url).strip()
    u = urllib.parse.urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname or len(url) > 2000:
        raise Oops("Please paste a full web link, starting with https://")
    if u.hostname.endswith("spotify.com") or u.hostname == "spotify.link":
        raise Oops("Spotify links aren't supported (Spotify doesn't allow downloading). "
                   "Try finding the song on YouTube or SoundCloud and paste that link.")
    return url


def friendly(err):
    e = str(err).lower()
    if "unsupported url" in e or "no suitable" in e:
        return "Sorry, that website isn't supported."
    if "private" in e or "sign in" in e or "log in" in e:
        return "That one is private or needs a login, so we can't get it."
    if "unavailable" in e or "not available" in e or "404" in e:
        return "That song or video isn't available."
    return "Couldn't get that link. Check it and try again. If it keeps happening, tap 'Update downloader' at the bottom."


def search(query):
    query = re.sub(r"[\x00-\x1f]", " ", str(query or "")).strip()[:150]
    if not query:
        raise Oops("Type a song or artist name.")
    result = link_info(None, "ytsearch10:" + query)
    songs = library_songs()
    for i in result.get("items", []):
        i["have"] = have(songs, f"{i.pop('uploader', '')} {i['title']}")
    return result


def link_info(url, target=None):
    try:
        d = json.loads(run(YTDLP + ["-J", "--flat-playlist", "--playlist-end", "100", "--", target or check_url(url)], 90))
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        raise Oops(friendly(e))
    thumb = lambda x: x.get("thumbnail") or ((x.get("thumbnails") or [{}])[-1].get("url"))
    if d.get("_type") == "playlist":
        items = [{"url": e.get("url") or e.get("webpage_url"), "title": e.get("title") or e.get("url"),
                  "duration": e.get("duration"), "thumbnail": thumb(e),
                  "uploader": e.get("uploader") or e.get("channel") or ""} for e in d.get("entries") or [] if e]
        return {"playlist": d.get("title") or "Playlist", "items": items}
    return {"url": url, "title": d.get("title"), "duration": d.get("duration"), "thumbnail": thumb(d)}


def cancel_process(p):
    os.killpg(p.pid, signal.SIGKILL)
    p.wait()


def fetch(job, url):
    try:
        with WORK:
            if job.get("cancelled"):
                return
            cmd = YTDLP + ["--no-playlist", "-f", "bestaudio/best", "--newline", "--progress",
                           "--match-filters", f"!is_live & duration <=? {CFG['max_minutes'] * 60}",
                           "--max-filesize", f"{CFG['max_upload_mb']}M", "--write-info-json",
                           "--write-thumbnail", "--convert-thumbnails", "jpg",
                           "-o", str(job["dir"] / "dl.%(ext)s"), "--", url]
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
                                 start_new_session=True)
            job["proc"] = p
            if job.get("cancelled"):
                return cancel_process(p)
            killer = threading.Timer(1800, p.kill)
            killer.start()
            log = []
            for line in p.stdout:
                log = (log + [line])[-15:]
                m = re.search(r"\[download\]\s+([\d.]+)%", line)
                if m:
                    job["progress"] = float(m[1])
            killer.cancel()
            files = [f for f in job["dir"].glob("dl.*") if f.suffix not in (".json", ".jpg", ".part", ".webp", ".png")]
            if p.wait() or not files:
                sys.stderr.write("".join(log))
                raise Oops(friendly("".join(log)) if p.returncode else
                           "That one is too long, too big, or a live stream.")
            job["src"] = files[0]
            info = json.loads((job["dir"] / "dl.info.json").read_text())
            title, artist = info.get("track"), info.get("artist") or info.get("creator")
            if not title:
                title = re.sub(r"\s*[\(\[][^)\]]*(official|video|audio|lyric)[^)\]]*[\)\]]", "", info.get("title") or "", flags=re.I)
                if not artist and " - " in title:
                    artist, title = title.split(" - ", 1)
            artist = artist or re.sub(r" - Topic$", "", info.get("uploader") or "")
            job["tags"] = {"title": title.strip(), "artist": artist.strip(), "album": info.get("album") or "",
                           "year": str(info.get("release_year") or "")}
            if (job["dir"] / "dl.jpg").exists():
                shutil.copy(job["dir"] / "dl.jpg", job["dir"] / "cover")
                job["has_cover"] = True
            if info.get("id") and (str(info.get("extractor_key") or "").startswith("Youtube")
                                   or "youtube.com" in str(info.get("webpage_url") or "")
                                   or "youtu.be" in str(info.get("webpage_url") or "")):
                job["segments"] = sponsor_segments(info["id"])
            prepare(job)
    except Exception as e:
        sys.stderr.write(f"fetch failed: {e!r}\n")
        job.update(state="error", error=str(e) if isinstance(e, Oops) else "Something went wrong getting that song.")


# ---------- saving ----------
def safe(name, fallback):
    name = re.sub(r'[\x00-\x1f<>:"/\\|?*]', "_", str(name or "")).strip(" .")
    while len(name.encode()) > 150:
        name = name[:-1]
    return name.strip(" .") or fallback


def image_mime(data):
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    return None


def write_tags(path, t, cover):
    ext = path.suffix[1:]
    mime = cover and image_mime(cover)
    fields = {"title": t["title"], "artist": t["artist"], "album": t["album"], "albumartist": t["albumartist"],
              "date": t["year"], "tracknumber": t["track"], "genre": t["genre"]}
    if ext in ("mp3", "aiff", "aif"):
        if ext == "mp3":
            try:
                tags = ID3(path)
            except ID3NoHeaderError:
                tags = ID3()
        else:
            from mutagen.aiff import AIFF
            a = AIFF(path)
            if a.tags is None:
                a.add_tags()
            tags = a.tags
        for key, frame in zip(fields, (TIT2, TPE1, TALB, TPE2, TDRC, TRCK, TCON)):
            tags.delall(frame.__name__)
            if fields[key]:
                tags.add(frame(encoding=3, text=fields[key]))
        if mime:
            tags.delall("APIC")
            tags.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=cover))
        if ext == "mp3":
            tags.save(path)
        else:
            a.save()
    elif ext == "m4a":
        a = MP4(path)
        for key, atom in zip(fields, ("\xa9nam", "\xa9ART", "\xa9alb", "aART", "\xa9day", None, "\xa9gen")):
            if atom:
                a.pop(atom, None)
                if fields[key]:
                    a[atom] = [fields[key]]
        a.pop("trkn", None)
        if t["track"]:
            a["trkn"] = [(int(t["track"]), 0)]
        if mime:
            a["covr"] = [MP4Cover(cover, imageformat=MP4Cover.FORMAT_PNG if mime == "image/png" else MP4Cover.FORMAT_JPEG)]
        a.save()
    else:
        a = {"flac": FLAC, "opus": OggOpus, "ogg": OggVorbis}[ext](path)
        if a.tags is None:
            a.add_tags()
        for key, value in fields.items():
            if key in a:
                del a[key]
            if value:
                a[key] = value
        if mime:
            pic = Picture()
            pic.type, pic.mime, pic.data = 3, mime, cover
            if ext == "flac":
                a.clear_pictures()
                a.add_picture(pic)
            else:
                a["metadata_block_picture"] = base64.b64encode(pic.write()).decode()
        a.save()


def kept_ranges(start, end, cuts):
    """The parts of [start, end] left after taking out the cut pieces (seconds)."""
    merged = []
    for c in cuts or []:
        try:
            a, b = max(start, float(c[0])), min(end, float(c[1]))
        except (TypeError, ValueError, IndexError):
            continue
        if b - a < 0.05:
            continue
        if merged and a <= merged[-1][1] + 0.05:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    ranges, pos = [], start
    for a, b in merged:
        if a > pos + 0.05:
            ranges.append((pos, a))
        pos = max(pos, b)
    if end > pos + 0.05:
        ranges.append((pos, end))
    return ranges


def convert(job, ranges):
    """Cut (one or more kept pieces) and convert into a taggable format, without re-encoding when possible."""
    src, total = job["src"], job["duration"]
    start, end = ranges[0]
    cut = len(ranges) > 1 or start > 0.05 or end < total - 0.05
    ext = src.suffix[1:].lower()
    c = codec(src)
    copy = ["-c:a", "copy"]
    if job.get("kind") == "upload" and not cut and ext in ("mp3", "flac", "ogg", "opus", "m4a", "aiff", "aif"):
        out = job["dir"] / f"out.{ext}"
        shutil.copy(src, out)
        return out
    if c == "opus":
        out, args = "opus", copy
    elif c == "aac":
        out, args = "m4a", copy
    elif c == "mp3":
        out, args = "mp3", copy
    elif c in ("flac", "alac") or c.startswith("pcm_"):
        out, args = "flac", ["-c:a", "flac"]
    elif c == "vorbis":
        out, args = "ogg", copy
    else:
        out, args = "mp3", ["-c:a", "libmp3lame", "-b:a", "320k"]
    dest = job["dir"] / f"out.{out}"
    if len(ranges) == 1:
        trim = ["-ss", f"{start:.3f}", "-t", f"{end - start:.3f}"] if cut else []
        run(FF + ["-i", str(src)] + trim + ["-map", "0:a:0", "-map_metadata", "0"] + args + [str(dest)])
        return dest
    # several pieces joined together: re-encode the audio
    again = {"opus": ["-c:a", "libopus", "-b:a", "160k"], "m4a": ["-c:a", "aac", "-b:a", "256k"],
             "ogg": ["-c:a", "libvorbis", "-q:a", "6"], "flac": ["-c:a", "flac"],
             "mp3": ["-c:a", "libmp3lame", "-b:a", "320k"]}[out]
    parts, labels = [], []
    for i, (a, b) in enumerate(ranges):
        parts.append(f"[0:a:0]atrim=start={a:.3f}:end={b:.3f},asetpts=PTS-STARTPTS[a{i}]")
        labels.append(f"[a{i}]")
    fc = ";".join(parts) + ";" + "".join(labels) + f"concat=n={len(ranges)}:v=0:a=1[out]"
    run(FF + ["-i", str(src), "-filter_complex", fc, "-map", "[out]", "-map_metadata", "0"] + again + [str(dest)])
    return dest


def save(body):
    job = JOBS.get(body.get("id"))
    if not job or job["state"] != "ready":
        raise Oops("This song expired. Please add it again.")
    t = {k: re.sub(r"[\x00-\x1f]", " ", str((body.get("tags") or {}).get(k) or "")).strip()[:200]
         for k in ("title", "artist", "album", "albumartist", "year", "track", "genre")}
    if not t["title"] or not t["artist"]:
        raise Oops("Please fill in the song title and the artist.")
    t["albumartist"] = t["albumartist"] or t["artist"]  # or Music Assistant says "Various Artists"
    if t["year"] and not re.fullmatch(r"\d{4}", t["year"]):
        raise Oops("Year should be 4 numbers, like 1999.")
    if t["track"] and not re.fullmatch(r"\d{1,3}", t["track"]):
        raise Oops("Track number should be a number.")
    try:
        start = max(0.0, float(body.get("start") or 0))
        end = min(job["duration"], float(body.get("end") or job["duration"]))
    except ValueError:
        raise Oops("Check the start and end times.")
    if not end - start >= 1:
        raise Oops("The end time has to be after the start time.")
    cuts = body.get("remove") if isinstance(body.get("remove"), list) else []
    ranges = kept_ranges(start, end, cuts)
    if sum(b - a for a, b in ranges) < 1:
        raise Oops("That would cut out all of the song.")
    with SAVE_LOCK:
        if body.get("exists") not in ("both", "replace") and (norm(t["artist"]), norm(t["title"])) in library_songs():
            raise Oops("You already have this song.", 409, exists=True)
        out = convert(job, ranges)
        cover = (job["dir"] / "cover").read_bytes() if (job["dir"] / "cover").exists() else None
        write_tags(out, t, cover)
        synced, plain = read_lyrics(body.get("lyrics"), start, end, job["duration"])
        if plain:
            embed_lyrics(out, plain)
        folder = LIB / safe(t["artist"], "Unknown Artist") / safe(t["album"], "Singles")
        name = (f"{int(t['track']):02d} - " if t["track"] else "") + safe(t["title"], "Song")
        if not folder.resolve().is_relative_to(LIB):
            raise Oops("That name can't be used.")
        folder.mkdir(parents=True, exist_ok=True)
        os.chmod(folder, 0o755)
        os.chmod(folder.parent, 0o755) if folder.parent.stat().st_uid == os.getuid() else None
        dest = folder / f"{name}{out.suffix}"
        mode = body.get("exists")
        if dest.exists() and mode == "both":
            n = 2
            while dest.exists():
                dest = folder / f"{name} ({n}){out.suffix}"
                n += 1
        elif dest.exists() and mode != "replace":
            raise Oops("You already have a song with this name.", 409, exists=True)
        art = folder / "cover.jpg"  # the album's own picture, so a song's isn't used for it
        if body.get("album_art") and t["album"] and cover and image_mime(cover) == "image/jpeg" and not art.exists():
            art.write_bytes(cover)
            os.chmod(art, 0o644)
        write_lrc(dest, synced)  # before the song, so a scan finds both
        part = folder / f".{job['id']}.part"
        try:
            shutil.copyfile(out, part)
            os.chmod(part, 0o644)
            os.replace(part, dest)
        finally:
            part.unlink(missing_ok=True)
        rel = str(dest.relative_to(LIB))
        hist = [h for h in history() if h.get("path") != rel]
        hist.insert(0, {"path": rel, "title": t["title"], "artist": t["artist"], "album": t["album"], "when": int(time.time())})
        HISTORY.write_text(json.dumps(hist[:50]))
    drop_job(job["id"])
    sync()
    return {"message": "Added! It should show up in Music Assistant shortly."}


def sync():
    if not CFG["ma_token"]:
        return
    try:
        req = urllib.request.Request(CFG["ma_url"] + "/api", json.dumps(
            {"message_id": "1", "command": "music/sync", "args": {}}).encode(),
            {"Content-Type": "application/json", "Authorization": "Bearer " + CFG["ma_token"]})
        urllib.request.urlopen(req, timeout=10).read()
    except Exception as e:
        sys.stderr.write(f"Music Assistant sync failed: {e}\n")


# ---------- web ----------
class Handler(BaseHTTPRequestHandler):
    timeout = 120

    def send(self, code, data, ctype="application/json", extra=()):
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.send_response(code)
        for k, v in (("Content-Type", ctype), ("Content-Length", str(len(body))),
                     ("X-Content-Type-Options", "nosniff"), ("Cache-Control", "no-store"), *extra):
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def authed(self):
        if not CFG["pin"]:
            return True
        m = re.search(r"(?:^|; )pin=([^;]*)", self.headers.get("Cookie", ""))
        return bool(m) and hmac.compare_digest(urllib.parse.unquote(m[1]).encode(), str(CFG["pin"]).encode())

    def body(self, limit):
        n = int(self.headers.get("Content-Length") or 0)
        if not 0 < n <= limit:
            self.close_connection = True
            raise Oops(f"That file is too big (limit {limit // 1048576} MB)." if n > limit else "Nothing was sent.", 413)
        return n

    def json_body(self):
        return json.loads(self.rfile.read(self.body(262144)))

    def handle_any(self):
        try:
            self.route()
        except Oops as e:
            self.send(e.code, {"error": str(e), **e.extra})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            sys.stderr.write(f"error: {e!r}\n")
            self.send(500, {"error": "Something went wrong. Please try again."})

    do_GET = do_POST = do_HEAD = handle_any

    def route(self):
        u = urllib.parse.urlparse(self.path)
        parts = u.path.strip("/").split("/")
        if self.command != "POST":
            if u.path == "/":
                return self.send(200, (APP / "index.html").read_bytes(), "text/html; charset=utf-8")
            apk = APP / "android/out/add-music.apk"
            if u.path == "/add-music.apk" and apk.exists():
                return self.send(200, apk.read_bytes(), "application/vnd.android.package-archive",
                                 [("Content-Disposition", "attachment; filename=add-music.apk")])
            if not self.authed():
                raise Oops("PIN needed", 401)
            if u.path == "/api/recent":
                return self.send(200, history())
            if len(parts) == 3 and parts[0] == "api" and parts[2] in JOBS:
                job = JOBS[parts[2]]
                if parts[1] == "job":
                    return self.send(200, public(job))
                if parts[1] == "cover" and (job["dir"] / "cover").exists():
                    data = (job["dir"] / "cover").read_bytes()
                    return self.send(200, data, image_mime(data) or "application/octet-stream")
                if parts[1] == "audio" and job["state"] == "ready":
                    return self.audio(job["dir"] / "preview.m4a")
            raise Oops("Not found", 404)
        # A custom header stops other websites from posting here.
        if self.headers.get("X-App") != "importer":
            self.close_connection = True
            raise Oops("Not allowed", 403)
        if u.path == "/api/login":
            pin = str(self.json_body().get("pin", ""))
            if CFG["pin"] and not hmac.compare_digest(pin.encode(), str(CFG["pin"]).encode()):
                time.sleep(2)
                raise Oops("Wrong PIN", 401)
            return self.send(200, {}, extra=[("Set-Cookie",
                             f"pin={urllib.parse.quote(pin)}; Path=/; Max-Age=31536000; HttpOnly; SameSite=Strict")])
        if not self.authed():
            self.close_connection = True
            raise Oops("PIN needed", 401)
        if u.path == "/api/upload":
            return self.upload()
        if len(parts) == 3 and parts[1] == "cover" and parts[2] in JOBS:
            data = self.rfile.read(self.body(10 * 1048576))
            if not image_mime(data):
                raise Oops("Cover art needs to be a JPG or PNG picture.")
            (JOBS[parts[2]]["dir"] / "cover").write_bytes(data)
            return self.send(200, {})
        data = self.json_body()
        if u.path == "/api/search":
            return self.send(200, search(data.get("q")))
        if u.path == "/api/link":
            return self.send(200, link_info(data.get("url")))
        if u.path == "/api/fetch":
            url = check_url(data.get("url"))
            if sum(j["state"] == "working" for j in JOBS.values()) >= 5:
                raise Oops("Busy with other songs. Try again in a minute.")
            job = new_job()
            threading.Thread(target=fetch, args=(job, url), daemon=True).start()
            return self.send(200, {"id": job["id"]})
        if u.path == "/api/remove":
            return self.send(200, remove(data))
        if u.path == "/api/cancel":
            cancel(str(data.get("id")))
            return self.send(200, {})
        if u.path == "/api/art":
            return self.send(200, find_art(data))
        if u.path == "/api/use-art":
            return self.send(200, use_art(data))
        if u.path == "/api/lyrics":
            return self.send(200, find_lyrics(data))
        if u.path == "/api/set-lyrics":
            return self.send(200, set_lyrics(data))
        if u.path == "/api/save":
            return self.send(200, save(data))
        if u.path == "/api/update":
            try:
                current = update_downloader()
            except Exception:
                raise Oops("Update failed. Try again later.")
            return self.send(200, {"message": "Already up to date." if current else "Downloader updated."})
        raise Oops("Not found", 404)

    def upload(self):
        name = Path(urllib.parse.unquote(self.headers.get("X-Filename", ""))).name
        ext = name.rsplit(".", 1)[-1].lower()
        if "." not in name or ext not in AUDIO:
            self.close_connection = True
            raise Oops("That isn't a music file we support (MP3, FLAC, M4A, OGG, OPUS, AAC, WAV, WMA, AIFF).")
        left = self.body(CFG["max_upload_mb"] * 1048576)
        if shutil.disk_usage(APP).free < left * 3 + 2 * 1024 ** 3:
            self.close_connection = True
            raise Oops("The server is low on disk space.", 507)
        job = new_job()
        try:
            job["src"], job["kind"] = job["dir"] / f"up.{ext}", "upload"
            with open(job["src"], "wb") as f:
                while left:
                    chunk = self.rfile.read(min(left, 1 << 20))
                    if not chunk:
                        raise Oops("The upload was interrupted. Try again.")
                    f.write(chunk)
                    left -= len(chunk)
            job["tags"] = read_tags(job["src"])
            if not job["tags"].get("title"):
                job["tags"]["title"] = name.rsplit(".", 1)[0]
            try:
                with WORK:
                    prepare(job)
            except RuntimeError:
                raise Oops("That file doesn't look like music we can read.")
            # keep existing cover art if the file gets converted
            try:
                run(FF + ["-i", str(job["src"]), "-an", "-frames:v", "1", "-f", "mjpeg", str(job["dir"] / "cover")], 60)
                job["has_cover"] = True
            except RuntimeError:
                (job["dir"] / "cover").unlink(missing_ok=True)
        except Exception:
            drop_job(job["id"])
            raise
        self.send(200, public(job))

    def audio(self, path):
        size = path.stat().st_size
        a, b = 0, size - 1
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if m and (m[1] or m[2]):
            if m[1]:
                a, b = int(m[1]), min(int(m[2] or b), b)
            else:
                a = max(0, size - int(m[2]))
        if a > b:
            raise Oops("Bad range", 416)
        with open(path, "rb") as f:
            f.seek(a)
            data = f.read(b - a + 1)
        extra = [("Accept-Ranges", "bytes")] + ([("Content-Range", f"bytes {a}-{b}/{size}")] if m else [])
        self.send(206 if m else 200, data, "audio/mp4", extra)


if __name__ == "__main__":
    shutil.rmtree(TMP, ignore_errors=True)
    TMP.mkdir(parents=True)
    threading.Thread(target=janitor, daemon=True).start()
    threading.Thread(target=weekly_update, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", CFG["port"]), Handler).serve_forever()
