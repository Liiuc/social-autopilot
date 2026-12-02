"""
Social Autopilot - servizio "editing-hermes" (interno, chiamato da n8n via HTTP).

Endpoint:
  GET  /health                 stato e quali segreti sono impostati (mai i valori)
  POST /produce   {count}      Hermes sceglie la fonte, taglia 1..N clip verticali -> media/pronti
  POST /texts     {id}         Hermes (OpenAI) scrive titolo, descrizione, hashtag in inglese
  POST /notify    {id}         manda su Telegram anteprima + testi + pulsanti Approva/Scarta
  POST /telegram/handle        n8n inoltra qui l'update: /chatid, /lancia, Approva/Scarta (primo clic vince)
  POST /telegram/parse         (compat) valida un update
  POST /telegram/reply         (compat) risponde al pulsante
  POST /telegram/setup-webhook registra il webhook n8n presso Telegram
  POST /schedule  {id}         carica il video su Postiz e crea i post nei prossimi slot
  POST /move      {id, to}     sposta il file (scartati | pronti | pubblicati)
  POST /regenerate {id}        prepara una variante di una clip scartata e la manda nel gruppo (max REGEN_MAX per catena)
  GET  /videos                 elenco stato video
  POST /sync-drive             copia i nuovi video da Drive e scarica l'audio di link-song in media/musica
Stato in SQLite: /data/state.db
"""
import json, os, random, re, shutil, sqlite3, subprocess, threading, time, uuid
from datetime import datetime
from pathlib import Path

import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException
from pydantic import BaseModel

MEDIA = Path(os.getenv("MEDIA_DIR", "/media"))
DATA = Path(os.getenv("DATA_DIR", "/data"))
DIRS = {k: MEDIA / k for k in ["input", "da_editare", "pronti", "pubblicati", "scartati", "musica"]}
LINKS_FILE = MEDIA / "link.txt"
DB = DATA / "state.db"
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"}
AUDIO_EXT = {".mp3", ".m4a", ".wav", ".aac", ".ogg", ".flac", ".opus"}

def env(name, default=""):
    v = os.getenv(name, default)
    return (v or "").strip()

def is_set(v):
    # empty values and template placeholders ("INSERISCI...", "<YOUR_...>") count as "not set"
    return bool(v) and not v.startswith(("INSERISCI", "<YOUR_"))

CLIP_MIN = float(env("CLIP_MIN_SECONDS", "15"))
CLIP_MAX = float(env("CLIP_MAX_SECONDS", "45"))
CLIP_TARGET = float(env("CLIP_TARGET_SECONDS", "30"))
POSTIZ_URL = env("POSTIZ_API_URL", "http://postiz:5000/api/public/v1").rstrip("/")
PLATFORMS = [p.strip() for p in env("POSTIZ_PLATFORMS", "youtube,instagram,instagram-standalone,tiktok").split(",") if p.strip()]
SA_FILE = Path(env("GDRIVE_SA_FILE", "/secrets/gdrive-sa.json"))
RCLONE_CONF = Path(env("RCLONE_CONFIG", "/app/rclone.conf"))
GDRIVE_FOLDER_ID = env("GDRIVE_FOLDER_ID", "")
YOUTUBE_COOKIES = Path(env("YOUTUBE_COOKIES_FILE", "/secrets/youtube-cookies.txt"))
REGEN_MAX = int(env("REGEN_MAX", "3"))        # varianti automatiche max per clip scartata (catena)
CONTENT_ASPECT_TXT = env("CONTENT_ASPECT", "1:1")   # ritaglio centrale dei video orizzontali (larghezza:altezza), es. 1:1 o 4:3
OUT_W, OUT_H = 1080, 1920
SSIM_MIN = float(env("SSIM_MIN", "0.82"))           # soglia controllo "contenuto non deformato" (max su 3 frame)
CHECK_RETRIES = int(env("CHECK_RETRIES", "2"))      # finestre alternative se una clip non passa il controllo
REGEN_LOCK = threading.Lock()                  # una rigenerazione alla volta (niente segmenti doppi)
DAILY_LOCK = threading.Lock()                  # un solo giro Autopilot 1 alla volta (/lancia)


app = FastAPI(title="editing-hermes")

# ---------------------------------------------------------------- stato
def db():
    c = sqlite3.connect(DB, timeout=30)
    c.row_factory = sqlite3.Row
    return c

def init():
    DATA.mkdir(parents=True, exist_ok=True)
    for d in DIRS.values():
        d.mkdir(parents=True, exist_ok=True)
    if not LINKS_FILE.exists():
        LINKS_FILE.write_text("# Un link per riga (solo creator che hanno dato il consenso). Le righe con # sono ignorate.\n")
    with db() as c:
        c.execute("""create table if not exists videos(
            id text primary key, source text, start real, duration real, file text,
            status text, title text, description text, hashtags text, texts_source text,
            tg_message_id integer, postiz text, error text, created_at text, updated_at text)""")
        c.execute("""create table if not exists sources(
            path text primary key, url text, scenes text, used text, duration real, added_at text)""")
        c.execute("create table if not exists links(url text primary key, file text, status text, error text, at text)")
        c.execute("""create table if not exists songs(
            id text primary key, url text, file text, title text, status text, error text, at text)""")
        cols={r[1] for r in c.execute("pragma table_info(videos)")}
        if "approver" not in cols:
            c.execute("alter table videos add column approver text")
        for col, typ in (("parent_id", "text"), ("chain_id", "text"), ("regen_n", "integer"), ("music", "text")):
            if col not in cols:
                c.execute(f"alter table videos add column {col} {typ}")

init()

def now():
    return datetime.now().isoformat(timespec="seconds")

def get_video(vid):
    with db() as c:
        r = c.execute("select * from videos where id=?", (vid,)).fetchone()
    if not r:
        raise HTTPException(404, f"video {vid} non trovato")
    d = dict(r)
    d["hashtags"] = json.loads(d["hashtags"] or "[]")
    d["postiz"] = json.loads(d["postiz"] or "null")
    try:
        d["approver"] = json.loads(d["approver"] or "null")
    except Exception:
        pass
    return d

def upd_video(vid, **kw):
    kw["updated_at"] = now()
    for k in ("hashtags", "postiz", "approver"):
        if k in kw and not isinstance(kw[k], str):
            kw[k] = json.dumps(kw[k], ensure_ascii=False)
    sets = ",".join(f"{k}=?" for k in kw)
    with db() as c:
        c.execute(f"update videos set {sets} where id=?", (*kw.values(), vid))

# ---------------------------------------------------------------- fonti
def run(cmd, timeout=1800):
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(f"{cmd[0]} fallito: {p.stderr[-1500:]}")
    return p.stdout

def probe(path):
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type",
               "-of", "json", str(path)], timeout=120)
    j = json.loads(out)
    dur = float(j.get("format", {}).get("duration") or 0)
    types = {s.get("codec_type") for s in j.get("streams", [])}
    return dur, "audio" in types, "video" in types

LINKS_DRIVE_LOCAL = MEDIA / "link-drive.txt"
LINKS_DRIVE_NAMES = ("link-video.txt", "link-video", "link-video.doc", "link-video.docx")
SONGS_DRIVE_LOCAL = MEDIA / "link-song-drive.txt"
SONGS_DRIVE_NAMES = ("link-song.txt", "link-song", "link-song.doc", "link-song.docx")
SONG_SKIP_INTRO = float(env("SONG_SKIP_INTRO", "8"))  # secondi iniziali della canzone da saltare
MUSIC_LUFS = env("MUSIC_LOUDNORM", "-14")            # loudness target (LUFS)

def parse_link_lines(text):
    urls = []
    for line in (text or "").splitlines():
        s = line.replace("﻿", "").strip()
        if not s or s.startswith("#"):
            continue
        urls.append(s)
    return urls

def pull_drive_doc(names, dest, missing="file non trovato nella cartella Drive"):
    """Esporta da Drive un Doc/txt in sola lettura. Non modifica Drive."""
    if not SA_FILE.is_file():
        return {"ok": False, "error": "chiave assente"}
    last_err = None
    for name in names:
        cmd = ["rclone", "copyto", f"gdrive:{name}", str(dest),
               "--config", str(RCLONE_CONF),
               "--drive-root-folder-id", GDRIVE_FOLDER_ID,
               "--drive-export-formats", "txt",
               "--retries", "3", "--stats", "0"]
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if p.returncode == 0 and dest.is_file():
            n = len(parse_link_lines(dest.read_text(encoding="utf-8-sig", errors="replace")))
            return {"ok": True, "file": name, "links": n, "local": str(dest)}
        last_err = ((p.stderr or "") + " " + (p.stdout or "")).strip()[-400:]
    return {"ok": False, "error": last_err or missing}

def pull_drive_links():
    """Esporta da Drive il file link-video (Google Doc o txt) in sola lettura. Non modifica Drive."""
    return pull_drive_doc(LINKS_DRIVE_NAMES, LINKS_DRIVE_LOCAL, "file link-video non trovato nella cartella Drive")

def pull_drive_songs():
    """Esporta da Drive il file link-song (Google Doc o txt) in sola lettura. Non modifica Drive."""
    return pull_drive_doc(SONGS_DRIVE_NAMES, SONGS_DRIVE_LOCAL, "file link-song non trovato nella cartella Drive")

def youtube_id(url):
    """Estrae l'id di un video YouTube; se non c'è, un id stabile ricavato dall'URL."""
    m = re.search(r"(?:youtu\.be/|youtube\.com/(?:shorts/|embed/|live/))([A-Za-z0-9_-]{11})", url or "")
    if m:
        return m.group(1)
    m = re.search(r"[?&]v=([A-Za-z0-9_-]{11})", url or "")
    if m:
        return m.group(1)
    return "u" + uuid.uuid5(uuid.NAMESPACE_URL, url or "").hex[:11]


def yt_dlp_cookie_args(tmp_dir="/tmp"):
    """Se esiste il file Netscape dei cookie, lo copia in un temp scrivibile (yt-dlp lo aggiorna)."""
    if not YOUTUBE_COOKIES.is_file():
        return [], None
    try:
        data = YOUTUBE_COOKIES.read_bytes()
    except PermissionError:
        print("youtube-cookies: file non leggibile dal container (esegui bash /opt/autopilot/verifica-youtube.sh)", flush=True)
        return [], None
    dest = Path(tmp_dir) / f"yt-cookies-{uuid.uuid4().hex[:8]}.txt"
    dest.write_bytes(data)
    dest.chmod(0o600)
    return ["--cookies", str(dest)], dest

def normalize_song(path):
    """Normalizza a -14 LUFS (un passaggio) e rende il file .m4a. Se fallisce, lascia l'originale."""
    path = Path(path)
    tmp = path.with_name(path.stem + ".norm.m4a")
    dest = path.with_suffix(".m4a")
    try:
        run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(path),
             "-af", f"loudnorm=I={MUSIC_LUFS}:LRA=11:TP=-1.5",
             "-c:a", "aac", "-b:a", "192k", "-ar", "48000", str(tmp)], timeout=600)
        tmp.replace(dest)
        if dest.resolve() != path.resolve() and path.exists():
            path.unlink(missing_ok=True)
        return dest
    except Exception as e:
        print("loudnorm avviso:", path.name, e, flush=True)
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        return path

def is_auth_error(msg):
    s = (msg or "").lower()
    return any(k in s for k in ("not a bot", "no longer valid", "login_required",
                                "sign in to confirm", "use --cookies"))

def download_songs():
    """Scarica l'audio dei link in Drive link-song verso media/musica.
    Salta i già scaricati e quelli già falliti (niente retry automatico). Un tentativo per link, poche retries yt-dlp."""
    DIRS["musica"].mkdir(parents=True, exist_ok=True)
    pull = pull_drive_songs()
    urls = []
    if pull.get("ok") and SONGS_DRIVE_LOCAL.is_file():
        urls = parse_link_lines(SONGS_DRIVE_LOCAL.read_text(encoding="utf-8-sig", errors="replace"))
    out = {"ok": bool(pull.get("ok")), "doc": pull, "found": len(urls),
           "downloaded": [], "skipped": [], "errors": []}
    if not urls:
        if not pull.get("ok"):
            out["error"] = pull.get("error")
        return out
    cookie_args, cookie_tmp = yt_dlp_cookie_args()
    tried = False
    try:
        with db() as c:
            done = {r["id"]: dict(r) for r in c.execute("select * from songs where status='ok'")}
            failed = {r["id"] for r in c.execute("select id from songs where status='errore'")}
        for url in urls:
            vid = youtube_id(url)
            existing = [p for p in DIRS["musica"].glob(f"song_{vid}.*")
                        if p.is_file() and p.suffix.lower() in AUDIO_EXT and ".norm." not in p.name]
            known = done.get(vid)
            if existing or (known and Path(known["file"] or "").is_file()):
                f = existing[0] if existing else Path(known["file"])
                title = (known["title"] if known else None) or f.stem
                if vid not in done:
                    with db() as c:
                        c.execute("insert or replace into songs values(?,?,?,?,?,?,?)",
                                  (vid, url, str(f), title, "ok", None, now()))
                out["skipped"].append({"id": vid, "title": title, "file": f.name})
                continue
            if vid in failed:
                out["skipped"].append({"id": vid, "url": url, "reason": "gia fallito, nessun retry"})
                continue
            if tried:
                time.sleep(3)
            tried = True
            tmpl = str(DIRS["musica"] / f"song_{vid}.%(ext)s")
            try:
                printed = run([
                    "yt-dlp", "--no-playlist", "--restrict-filenames",
                    "--retries", "1", "--fragment-retries", "1",
                    *cookie_args,
                    "-x", "--audio-format", "m4a", "--audio-quality", "0",
                    "--print", "after_move:%(id)s|||%(title)s|||%(filepath)s",
                    "-o", tmpl, url
                ], timeout=1800)
                line = next((ln for ln in reversed((printed or "").splitlines()) if ln.strip()), "")
                parts = line.split("|||")
                real_id = parts[0].strip() if parts and parts[0].strip() else vid
                title = parts[1].strip() if len(parts) > 1 and parts[1].strip() else real_id
                fpath = Path(parts[2].strip()) if len(parts) > 2 and parts[2].strip() else None
                if not fpath or not fpath.is_file():
                    found = [p for p in list(DIRS["musica"].glob(f"song_{vid}.*")) + list(DIRS["musica"].glob(f"song_{real_id}.*"))
                             if p.is_file() and p.suffix.lower() in AUDIO_EXT and ".norm." not in p.name]
                    fpath = found[0] if found else None
                if not fpath:
                    raise RuntimeError("yt-dlp non ha prodotto un file audio")
                dest = DIRS["musica"] / f"song_{real_id}{fpath.suffix.lower()}"
                if fpath.resolve() != dest.resolve():
                    if dest.exists():
                        fpath.unlink(missing_ok=True)
                        fpath = dest
                    else:
                        fpath = fpath.rename(dest)
                fpath = normalize_song(fpath)
                with db() as c:
                    c.execute("insert or replace into songs values(?,?,?,?,?,?,?)",
                              (real_id, url, str(fpath), title, "ok", None, now()))
                out["downloaded"].append({"id": real_id, "title": title, "file": fpath.name})
            except Exception as e:
                with db() as c:
                    c.execute("insert or replace into songs values(?,?,?,?,?,?,?)",
                              (vid, url, None, None, "errore", str(e)[-500:], now()))
                out["errors"].append({"id": vid, "url": url, "error": str(e)[-300:]})
                if is_auth_error(str(e)):
                    out["stopped"] = "autenticazione YouTube fallita: interrompo gli altri download per non ruotare i cookie"
                    print("download_songs: stop per errore auth", flush=True)
                    break
        return out
    finally:
        if cookie_tmp:
            try:
                Path(cookie_tmp).unlink(missing_ok=True)
            except Exception:
                pass

def download_links():
    """Scarica con yt-dlp i link nuovi. Fonte principale: file Drive link-video; poi media/link.txt."""
    results = []
    pull = pull_drive_links()
    texts = []
    if pull.get("ok") and LINKS_DRIVE_LOCAL.is_file():
        texts.append(("drive", LINKS_DRIVE_LOCAL.read_text(encoding="utf-8-sig", errors="replace")))
    if LINKS_FILE.exists():
        texts.append(("locale", LINKS_FILE.read_text(encoding="utf-8-sig", errors="replace")))
    # Drive prima; i duplicati (stesso URL) si saltano
    urls, seen = [], set()
    for source, text in texts:
        for u in parse_link_lines(text):
            if u not in seen:
                seen.add(u)
                urls.append(u)
    cookie_args, cookie_tmp = yt_dlp_cookie_args()
    try:
        with db() as c:
            done = {r["url"] for r in c.execute("select url from links where status='ok'")}
        for url in urls:
            if url in done:
                continue
            name = "dl_" + uuid.uuid4().hex[:8]
            tmpl = str(DIRS["da_editare"] / f"{name}.%(ext)s")
            try:
                run(["yt-dlp", "--no-playlist", "--restrict-filenames", *cookie_args, "-f",
                     "bv*[height<=1080]+ba/b[height<=1080]/b", "--merge-output-format", "mp4",
                     "-o", tmpl, url], timeout=3600)
                files = sorted(DIRS["da_editare"].glob(f"{name}.*"))
                f = str(files[0]) if files else ""
                with db() as c:
                    c.execute("insert or replace into links values(?,?,?,?,?)", (url, f, "ok", None, now()))
                    if f:
                        c.execute("insert or ignore into sources(path,url,used,added_at) values(?,?,?,?)", (f, url, "[]", now()))
                results.append({"url": url, "file": f, "ok": True})
            except Exception as e:
                with db() as c:
                    c.execute("insert or replace into links values(?,?,?,?,?)", (url, None, "errore", str(e)[-500:], now()))
                results.append({"url": url, "ok": False, "error": str(e)[-300:]})
        return results
    finally:
        if cookie_tmp:
            try:
                Path(cookie_tmp).unlink(missing_ok=True)
            except Exception:
                pass


def list_sources():
    files = [p for d in ("input", "da_editare") for p in DIRS[d].iterdir()
             if p.is_file() and p.suffix.lower() in VIDEO_EXT]
    out = []
    with db() as c:
        for p in sorted(files):
            r = c.execute("select * from sources where path=?", (str(p),)).fetchone()
            if not r:
                c.execute("insert into sources(path,used,added_at) values(?,?,?)", (str(p), "[]", now()))
                r = c.execute("select * from sources where path=?", (str(p),)).fetchone()
            out.append(dict(r))
    return out

SCORES_DIR = DATA / "scores"
W_MOTION = float(env("W_MOTION", "0.6"))     # peso movimento / volume nel punteggio del momento
W_AUDIO = float(env("W_AUDIO", "0.4"))
SKIP_INTRO = float(env("SKIP_INTRO", "20"))  # secondi iniziali e finali ignorati (intro/outro)
SKIP_OUTRO = float(env("SKIP_OUTRO", "20"))

def _per_second(text, key, floor=None):
    """Legge l'output 'metadata=print' di ffmpeg e fa la media per secondo."""
    t, acc = None, {}
    for line in text.splitlines():
        m = re.search(r"pts_time:([0-9.]+)", line)
        if m:
            t = float(m.group(1))
        elif key in line and t is not None:
            try:
                v = float(line.split("=")[-1])
            except ValueError:
                continue
            acc.setdefault(int(t), []).append(max(v, floor) if floor is not None else v)
    return acc

def _norm(vals):
    """0..1 rispetto al 90° percentile della sorgente."""
    top = sorted(vals)[int(len(vals) * 0.9)] if vals else 0
    return [min(v / top, 1.0) if top > 0 else 0.0 for v in vals]

def moment_scores(src):
    """Movimento (differenza tra frame a 2 fps, 96 px) e volume (RMS a 8 kHz) per secondo, in cache JSON.
    Un passaggio ffmpeg per il video e uno per l'audio, a bassa risoluzione."""
    SCORES_DIR.mkdir(parents=True, exist_ok=True)
    f = SCORES_DIR / (Path(src["path"]).name + ".json")
    if f.is_file():
        out = json.loads(f.read_text())
        out["_file"] = str(f)
        return out
    dur, has_audio, _ = probe(src["path"])
    n = int(dur) + 1
    base = ["nice", "-n", "10", "ffmpeg", "-hide_banner", "-nostats", "-loglevel", "error", "-i", str(src["path"])]
    mot = _per_second(run(base + ["-an", "-vf", "fps=2,scale=96:-2,format=gray,tblend=all_mode=difference,signalstats,"
                                 "metadata=print:key=lavfi.signalstats.YAVG:file=-", "-f", "null", "-"], timeout=3600),
                      "signalstats.YAVG")
    aud = {}
    if has_audio:
        aud = _per_second(run(base + ["-vn", "-af", "aresample=8000,asetnsamples=n=4000,astats=metadata=1:reset=1,"
                                     "ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-", "-f", "null", "-"],
                              timeout=3600), "Overall.RMS_level", floor=-60.0)
    m = _norm([sum(mot[i]) / len(mot[i]) if i in mot else 0.0 for i in range(n)])
    a = _norm([(sum(aud[i]) / len(aud[i]) + 60) / 60 if i in aud else 0.0 for i in range(n)])
    out = {"dur": dur, "motion": [round(x, 3) for x in m], "audio": [round(x, 3) for x in a], "has_audio": has_audio}
    f.write_text(json.dumps(out))
    out["_file"] = str(f)
    return out

CAR_CHECK = env("CAR_CHECK", "1") == "1"          # verifica con OpenAI (vision) che l'auto si veda
CAR_CHECK_TOPN = int(env("CAR_CHECK_TOPN", "4"))   # quante finestre migliori controllare

def car_verdict(src_path, st, length):
    """3 frame piccoli (512 px, 25/50/75%) in UNA chiamata vision a basso dettaglio -> {car_visible, high_speed}."""
    import base64
    imgs = []
    for frac in (0.25, 0.5, 0.75):
        p = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", f"{st + length * frac:.2f}",
                            "-i", str(src_path), "-frames:v", "1", "-vf", "scale=512:-2", "-q:v", "6",
                            "-f", "image2pipe", "-vcodec", "mjpeg", "-"], capture_output=True, timeout=120)
        if p.stdout:
            imgs.append({"type": "input_image", "detail": "low",
                         "image_url": "data:image/jpeg;base64," + base64.b64encode(p.stdout).decode()})
    cl = openai_client()
    if not cl or len(imgs) < 2:
        return None
    prompt = (f"These are frames from a few seconds of {GAME_NAME} gameplay. Is the player's car clearly visible from outside "
              "(third-person view of a car driving) in most frames? Rate how fast it seems to be going, 0 (parked/"
              "walking/menu) to 10 (very high speed). Reply only with the JSON.")
    r = cl.responses.create(model=MODEL, input=[{"role": "user", "content": [{"type": "input_text", "text": prompt}] + imgs}],
                            text={"format": {"type": "json_schema", "name": "car", "strict": True, "schema": {
                                "type": "object", "additionalProperties": False, "required": ["car_visible", "high_speed"],
                                "properties": {"car_visible": {"type": "boolean"}, "high_speed": {"type": "integer"}}}}})
    out = json.loads(r.output_text)
    u = getattr(r, "usage", None)
    out["tokens"] = [getattr(u, "input_tokens", 0), getattr(u, "output_tokens", 0)] if u else None
    return out

def pick_window(sc, used, prev_len=None, vary=False, src_path=None):
    """Finestra con il punteggio medio più alto (movimento + volume), senza intro/outro e senza sovrapporsi a segmenti
    già usati/scartati (1 s di margine). vary=True (dopo uno scarto): durata diversa di >=3 s dalla clip scartata.
    Con CAR_CHECK e src_path: tra le migliori CAR_CHECK_TOPN finestre (non sovrapposte) sceglie quella dove l'auto si vede,
    ordinando per punteggio*0.5 + velocità/10*0.5. Se nessuna passa o l'API fallisce: la migliore per punteggio."""
    dur = sc["dur"]
    if dur < CLIP_MIN:
        return None
    if vary:
        lo, hi = max(CLIP_MIN, CLIP_TARGET - 6), min(CLIP_MAX, CLIP_TARGET + 8, dur)
        lens = [l for l in (round(random.uniform(lo, max(lo, hi)) * 2) / 2 for _ in range(8))
                if abs(l - (prev_len or 0)) >= 3][:3]
    else:
        lens = []
    wm, wa = (W_MOTION, W_AUDIO) if sc.get("has_audio") else (1.0, 0.0)
    score = [wm * m + wa * a for m, a in zip(sc["motion"], sc["audio"])]
    for length in lens + [min(CLIP_TARGET, dur), CLIP_MIN]:
        lo_s = SKIP_INTRO if dur - SKIP_INTRO - SKIP_OUTRO >= length else 0.0
        hi_s = dur - length - (SKIP_OUTRO if lo_s else 0.0)
        cands = []
        for st in range(int(lo_s), int(hi_s) + 1, 2):
            e = st + length
            if any(st < u[1] + 1 and e > u[0] - 1 for u in used):
                continue
            seg = score[st:int(e)]
            cands.append((float(st), sum(seg) / len(seg) if seg else 0))   # deterministico: la cache dei verdetti regge
        if not cands:
            continue
        cands.sort(key=lambda x: -x[1])
        if not (CAR_CHECK and src_path and openai_client()):
            return (cands[0][0], length)
        top = []
        for st, v in cands:                      # migliori N non sovrapposte tra loro
            if all(abs(st - t[0]) >= length for t in top):
                top.append((st, v))
            if len(top) >= CAR_CHECK_TOPN:
                break
        cache = sc.setdefault("car", {})
        best, checked = None, []
        for st, v in top:
            key = f"{st:g}:{length:g}"
            if key not in cache:
                try:
                    cache[key] = car_verdict(src_path, st, length)
                except Exception as e:
                    print("car_check errore API:", str(e)[:200], flush=True)
                    cache[key] = None
            verdict = cache[key] or {}
            checked.append({"start": st, "score": round(v, 3), **{k: verdict.get(k) for k in ("car_visible", "high_speed")}})
            if verdict.get("car_visible"):
                rank = v * 0.5 + min(max(verdict.get("high_speed") or 0, 0), 10) / 10 * 0.5
                if best is None or rank > best[1]:
                    best = (st, rank)
        if sc.get("_file"):
            try:
                Path(sc["_file"]).write_text(json.dumps({k: x for k, x in sc.items() if not k.startswith("_")}))
            except Exception as e:
                print("car_check cache:", e, flush=True)
        sc["_last_check"] = checked
        if best:
            print(f"car_check {Path(src_path).name}: scelta {best[0]:g}s fra {checked}", flush=True)
            return (best[0], length)
        print(f"car_check {Path(src_path).name}: nessuna finestra con auto visibile, uso la migliore per punteggio {checked}",
              flush=True)
        return (cands[0][0], length)
    return None

class ClipCheckError(Exception):
    """La clip renderizzata non supera il controllo proporzioni: non va mandata su Telegram."""

def even(x):
    return max(2, int(round(x / 2.0)) * 2)

def content_aspect():
    try:
        w, h = CONTENT_ASPECT_TXT.split(":")
        a = float(w) / float(h)
        return a if 0.5 <= a <= 2.5 else 1.0
    except Exception:
        return 1.0

def video_geometry(path):
    """Dimensioni 'di visualizzazione' (rotazione e SAR applicati) e prefisso filtro che corregge il SAR."""
    out = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
               "stream=width,height,sample_aspect_ratio:stream_side_data=rotation:stream_tags=rotate",
               "-of", "json", str(path)], timeout=120)
    st = (json.loads(out).get("streams") or [{}])[0]
    w, h = int(st["width"]), int(st["height"])
    sar = 1.0
    try:
        n, d = str(st.get("sample_aspect_ratio") or "1:1").split(":")
        if float(d) > 0 and float(n) > 0:
            sar = float(n) / float(d)
    except Exception:
        sar = 1.0
    rot = 0
    for sd in st.get("side_data_list") or []:
        if "rotation" in sd:
            rot = int(round(float(sd["rotation"])))
    if not rot:
        try:
            rot = int((st.get("tags") or {}).get("rotate") or 0)
        except Exception:
            rot = 0
    dw, dh = int(round(w * sar)), h
    if abs(rot) % 180 == 90:          # ffmpeg ruota in automatico: i filtri vedono i frame già ruotati
        dw, dh = dh, dw
    pre = "scale=trunc(iw*sar/2)*2:ih,setsar=1," if abs(sar - 1.0) > 0.001 else "setsar=1,"
    return dw, dh, pre

def detect_content_box(path, start, length, dw, dh, pre):
    """Area di contenuto reale (senza bande nere incorporate): cropdetect su 5 punti, unione dei riquadri.
    Se il risultato non è plausibile (troppo piccolo o differenza trascurabile) si usa il frame intero."""
    full = (0, 0, dw - dw % 2, dh - dh % 2)
    boxes = []
    for frac in (0.1, 0.3, 0.5, 0.7, 0.9):
        t = max(0.0, start + length * frac)
        try:
            p = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-ss", f"{t:.2f}", "-t", "1.5", "-i", str(path),
                                "-an", "-vf", pre + "cropdetect=limit=24:round=2:reset=0", "-f", "null", "-"],
                               capture_output=True, text=True, timeout=300)
            m = re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)", p.stderr)
            if m:
                w, h, x, y = map(int, m[-1])
                boxes.append((x, y, x + w, y + h))
        except Exception as e:
            print("cropdetect:", e, flush=True)
    if len(boxes) < 3:
        return full
    x0, y0 = min(b[0] for b in boxes), min(b[1] for b in boxes)
    x1, y1 = max(b[2] for b in boxes), max(b[3] for b in boxes)
    w, h = x1 - x0, y1 - y0
    if w * h >= dw * dh * 0.98:                       # niente bande significative
        return full
    if w < dw * 0.5 or h < dh * 0.5:                  # implausibile (scena molto scura?): ignora
        return full
    x0, y0 = x0 - x0 % 2, y0 - y0 % 2
    w, h = (w // 2) * 2, (h // 2) * 2
    return (x0, y0, w, h)

def plan_layout(cw, ch):
    """Dato il contenuto reale cw x ch decide ritaglio e dimensione finale. Le proporzioni non si deformano mai.
    - verticale (<=0.70): riempie tutto il frame 1080x1920 (taglia solo il minimo)
    - orizzontale: ritaglio centrale al rapporto CONTENT_ASPECT (default 1:1), larghezza 1080, sfondo sfocato
    - quasi quadrato/4:5: nessun ritaglio, larghezza 1080
    Ritorna dict: crop=(x,y,w,h) relativo al contenuto, fg=(w,h) dimensione dopo scala, mode."""
    a = cw / float(ch)
    if a <= 0.70:
        target = OUT_W / float(OUT_H)
        if a > target:
            nw, nh = min(cw, even(ch * target)), ch
        else:
            nw, nh = cw, min(ch, even(cw / target))
        return {"mode": "verticale", "crop": ((cw - nw) // 2 // 2 * 2, (ch - nh) // 2 // 2 * 2, nw, nh), "fg": (OUT_W, OUT_H)}
    ca = content_aspect()
    if a > ca:
        nw, nh = min(cw, even(ch * ca)), ch
        mode = "orizzontale ritagliato " + CONTENT_ASPECT_TXT
    else:
        nw, nh = cw, ch
        mode = "intero"
    fw = OUT_W
    fh = min(OUT_H, even(OUT_W * nh / float(nw)))
    return {"mode": mode, "crop": ((cw - nw) // 2 // 2 * 2, (ch - nh) // 2 // 2 * 2, nw, nh), "fg": (fw, fh)}

def content_chain(pre, box, lay):
    """Parte comune del filtro: SAR -> contenuto reale -> ritaglio di layout."""
    bx, by, bw, bh = box
    cx, cy, cw2, ch2 = lay["crop"]
    ch = pre + f"crop={bw}:{bh}:{bx}:{by}"
    if (cx, cy, cw2, ch2) != (0, 0, bw, bh):
        ch += f",crop={cw2}:{ch2}:{cx}:{cy}"
    return ch

def list_music_files():
    return [p for p in DIRS["musica"].iterdir()
            if p.is_file() and p.suffix.lower() in AUDIO_EXT
            and not p.name.startswith(".") and ".norm." not in p.name]

def pick_song():
    """Sceglie la canzone meno usata (a parità, a caso)."""
    files = list_music_files()
    if not files:
        return None
    with db() as c:
        rows = c.execute("select music, count(*) as n from videos where music is not null and music!='' group by music").fetchall()
    counts = {r["music"]: r["n"] for r in rows}
    min_c = min(counts.get(p.name, 0) for p in files)
    pool = [p for p in files if counts.get(p.name, 0) == min_c]
    return random.choice(pool)

def song_start(path, clip_len):
    """Salta i primi secondi della canzone; se è più corta della clip, ffmpeg la ripete in loop."""
    try:
        dur, _, _ = probe(path)
    except Exception:
        return SONG_SKIP_INTRO
    skip = SONG_SKIP_INTRO
    if dur <= 0:
        return 0.0
    if dur <= clip_len + skip:
        return min(skip, max(0.0, dur * 0.15)) if dur > 4 else 0.0
    return round(random.uniform(skip, dur - clip_len - 0.25), 2)

def render(src_path, start, duration, out_path, has_audio, pre="setsar=1,", box=None, lay=None):
    track = pick_song()
    offset = song_start(track, duration) if track else 0.0
    cmd = ["nice", "-n", "10", "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
           "-ss", f"{start:.2f}", "-t", f"{duration:.2f}", "-i", str(src_path)]
    if track:
        cmd += ["-ss", f"{offset:.2f}", "-stream_loop", "-1", "-t", f"{duration:.2f}", "-i", str(track)]
    else:
        cmd += ["-f", "lavfi", "-t", f"{duration:.2f}", "-i", "anullsrc=r=48000:cl=stereo"]
    fade_out = 1.0
    fade_st = max(duration - fade_out, 0)
    fw, fh = lay["fg"]
    vf = (f"[0:v]{content_chain(pre, box, lay)},split=2[a][b];"
          f"[a]scale={OUT_W // 4}:{OUT_H // 4}:force_original_aspect_ratio=increase,crop={OUT_W // 4}:{OUT_H // 4},"
          f"boxblur=10:2,scale={OUT_W}:{OUT_H},setsar=1[bg];"
          f"[b]scale={fw}:{fh}:flags=lanczos,setsar=1[fg];"
          "[bg][fg]overlay=(W-w)/2:(H-h)/2,fps=30,format=yuv420p,setsar=1[v]")
    mvol = env("MUSIC_VOLUME", "0dB")
    gvol = env("GAME_VOLUME", "") or env("GAME_AUDIO_VOLUME", "-12dB")
    if track and has_audio:
        af = (f";[1:a]volume={mvol},afade=t=in:d=0.5,afade=t=out:st={fade_st:.2f}:d={fade_out}[m];"
              f"[0:a]volume={gvol}[g];[m][g]amix=inputs=2:duration=first:normalize=0[aout]")
    elif track:
        af = f";[1:a]volume={mvol},afade=t=in:d=0.5,afade=t=out:st={fade_st:.2f}:d={fade_out}[aout]"
    elif has_audio:
        af = ";[0:a]anull[aout]"
    else:
        af = ";[1:a]anull[aout]"
    cmd += ["-filter_complex", vf + af, "-map", "[v]", "-map", "[aout]", "-t", f"{duration:.2f}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", "-crf", env("VIDEO_CRF", "23"), "-threads", "2",
            "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-movflags", "+faststart", str(out_path)]
    run(cmd, timeout=1800)
    if track:
        print(f"render music: {track.name} from {offset:.1f}s, mix music={mvol} game={gvol}", flush=True)
    return track.name if track else None

def check_output(out_path, src_path, start, duration, pre, box, lay):
    """Controllo dopo il render: 1080x1920, SAR 1:1, durata, proporzioni del contenuto e confronto SSIM tra il
    riquadro in uscita e lo stesso frame sorgente ritagliato/scalato (una clip deformata ha SSIM molto basso)."""
    out = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
               "stream=width,height,sample_aspect_ratio:format=duration", "-of", "json", str(out_path)], timeout=120)
    j = json.loads(out)
    st = (j.get("streams") or [{}])[0]
    res = {"size": f"{st.get('width')}x{st.get('height')}", "sar": st.get("sample_aspect_ratio")}
    if (st.get("width"), st.get("height")) != (OUT_W, OUT_H):
        raise ClipCheckError(f"dimensioni {res['size']} invece di {OUT_W}x{OUT_H}")
    if (st.get("sample_aspect_ratio") or "1:1") not in ("1:1", "N/A", "0:1"):
        raise ClipCheckError(f"SAR {st.get('sample_aspect_ratio')} invece di 1:1")
    dur = float((j.get("format") or {}).get("duration") or 0)
    if abs(dur - duration) > 1.5:
        raise ClipCheckError(f"durata {dur:.1f}s invece di {duration:.1f}s")
    cw2, ch2 = lay["crop"][2], lay["crop"][3]
    fw, fh = lay["fg"]
    asp_src, asp_fg = cw2 / float(ch2), fw / float(fh)
    res["aspect_sorgente"], res["aspect_contenuto"] = round(asp_src, 4), round(asp_fg, 4)
    if abs(asp_fg / asp_src - 1) > 0.01:
        raise ClipCheckError(f"contenuto deformato: proporzione {asp_fg:.3f} invece di {asp_src:.3f}")
    fx, fy = (OUT_W - fw) // 2, (OUT_H - fh) // 2
    vals = []
    tmp = Path("/tmp") / f"ssim-{uuid.uuid4().hex[:8]}"
    tmp.mkdir(parents=True, exist_ok=True)
    try:
        for i, frac in enumerate((0.25, 0.5, 0.75)):
            t = duration * frac
            a, b = tmp / f"o{i}.png", tmp / f"s{i}.png"
            # UN solo frame per lato, stesso istante (seek in input = decodifica esatta fino a t)
            run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{t:.3f}", "-i", str(out_path),
                 "-frames:v", "1", "-vf", f"crop={fw}:{fh}:{fx}:{fy},setsar=1,format=yuv420p", str(a)], timeout=120)
            run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{start + t:.3f}", "-i", str(src_path),
                 "-frames:v", "1", "-vf", f"{content_chain(pre, box, lay)},scale={fw}:{fh}:flags=lanczos,setsar=1,format=yuv420p",
                 str(b)], timeout=120)
            p = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(a), "-i", str(b),
                                "-filter_complex", "ssim=stats_file=-", "-f", "null", "-"],
                               capture_output=True, text=True, timeout=120)
            m = re.findall(r"All:([0-9.]+)", (p.stdout or "") + (p.stderr or ""))
            vals.append(float(m[-1]) if m else 0.0)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    best = max(vals) if vals else 0.0
    res["ssim"] = round(best, 3)
    res["ssim_frames"] = [round(v, 3) for v in vals]
    if best < SSIM_MIN:
        raise ClipCheckError(f"il contenuto non corrisponde alla sorgente (SSIM {best:.2f} < {SSIM_MIN})")
    return res

def make_clip(src_path, start, duration, out_path):
    """Pipeline unica per /produce e /regenerate: geometria -> contenuto reale -> layout -> render -> controllo.
    Se il controllo fallisce cancella il file e solleva ClipCheckError."""
    dw, dh, pre = video_geometry(src_path)
    _, has_audio, _ = probe(src_path)
    box = detect_content_box(src_path, start, duration, dw, dh, pre)
    lay = plan_layout(box[2], box[3]) if len(box) == 4 and box[2] > 2 else None
    if lay is None:
        raise ClipCheckError("contenuto video non valido")
    track = render(src_path, start, duration, out_path, has_audio, pre, box, lay)
    info = {"source_size": f"{dw}x{dh}", "content_box": list(box), "layout": lay["mode"],
            "crop": list(lay["crop"]), "fg": list(lay["fg"])}
    try:
        info["check"] = check_output(out_path, src_path, start, duration, pre, box, lay)
    except ClipCheckError:
        try:
            Path(out_path).unlink(missing_ok=True)
        except Exception:
            pass
        raise
    return track, info

# ---------------------------------------------------------------- OpenAI (Hermes)
def openai_client():
    key = env("OPENAI_API_KEY")
    if not is_set(key):
        return None
    from openai import OpenAI
    return OpenAI(api_key=key)

MODEL = env("OPENAI_MODEL", "gpt-6-luna")
GAME_NAME = env("GAME_NAME", "open-world racing game")  # shown to the LLM and in fallback titles
MAIN_HASHTAGS = env("CHANNEL_HASHTAGS", "#Shorts #Gaming")  # hashtags the LLM must always include

def ask_json(prompt, schema):
    cl = openai_client()
    if not cl:
        return None
    r = cl.responses.create(model=MODEL, input=prompt,
                            text={"format": {"type": "json_schema", "name": "out", "schema": schema, "strict": True}})
    return json.loads(r.output_text)

def hermes_choose(sources):
    """Hermes sceglie la fonte. Senza chiave: la meno usata."""
    cand = sorted(sources, key=lambda s: (len(json.loads(s["used"] or "[]")), s["added_at"]))
    if len(cand) > 1 and openai_client():
        try:
            lst = [{"n": i, "file": Path(s["path"]).name, "clips_already_made": len(json.loads(s["used"] or "[]"))}
                   for i, s in enumerate(cand[:20])]
            out = ask_json(f"You run a YouTube Shorts channel about people driving at full speed across the {GAME_NAME} map. "
                           "Pick the source video for the next Short: prefer sources with fewer clips already made, "
                           "keep variety. Candidates: " + json.dumps(lst),
                           {"type": "object", "properties": {"n": {"type": "integer"}, "reason": {"type": "string"}},
                            "required": ["n", "reason"], "additionalProperties": False})
            if out and 0 <= out["n"] < len(lst):
                return cand[out["n"]]
        except Exception as e:
            print("hermes_choose fallback:", e)
    return cand[0] if cand else None

# ---------------------------------------------------------------- modelli richieste
class ProduceReq(BaseModel):
    count: int = 1
    source: str | None = None   # nome file opzionale in input/ o da_editare/

class IdReq(BaseModel):
    id: str

class MoveReq(BaseModel):
    id: str
    to: str = "scartati"

class TgUpdate(BaseModel):
    secret: str | None = None
    update: dict = {}
    dry_run: bool = False   # solo test: non manda messaggi e non avvia la produzione

class TgReply(BaseModel):
    callback_id: str | None = None
    chat_id: str | int | None = None
    message_id: int | None = None
    text: str

# ---------------------------------------------------------------- endpoint
@app.get("/health")
def health():
    return {"ok": True, "model": MODEL, "openai": is_set(env("OPENAI_API_KEY")),
            "telegram_token": is_set(env("TELEGRAM_BOT_TOKEN")), "telegram_chat": is_set(env("TELEGRAM_CHAT_ID")),
            "postiz_key": is_set(env("POSTIZ_API_KEY")),
            "gdrive_key": SA_FILE.is_file(),
            "youtube_cookies": YOUTUBE_COOKIES.is_file(),
            "gdrive_folder_id": GDRIVE_FOLDER_ID,
            "publish_privacy": env("PUBLISH_PRIVACY", "public") or "public",
            "publish_mode": env("PUBLISH_MODE", "now") or "now",
            "music_files": len([p for p in DIRS["musica"].iterdir() if p.suffix.lower() in AUDIO_EXT])}


def rclone_filters():
    """Solo file video, mai documenti Drive o altri tipi. --ignore-case per .MP4/.mp4."""
    args = ["--ignore-case"]
    for ext in sorted(VIDEO_EXT):
        args += ["--filter", f"+ *{ext}"]
    args += ["--filter", "- *"]
    return args

@app.post("/sync-drive")
def sync_drive():
    """Copia da Google Drive verso /media/input. Non sposta e non cancella nulla su Drive.
    I file già presenti (stesso nome) vengono saltati (--ignore-existing)."""
    if not SA_FILE.is_file():
        raise HTTPException(503, "manca la chiave del service account in /opt/autopilot/segreti/gdrive-sa.json")
    try:
        SA_FILE.read_bytes()[:8]
    except PermissionError:
        raise HTTPException(503, "chiave non leggibile dal container: sul server esegui bash /opt/autopilot/verifica-gdrive.sh")
    dest = DIRS["input"]
    dest.mkdir(parents=True, exist_ok=True)
    before = {p.name for p in dest.iterdir() if p.is_file()}
    cmd = [
        "rclone", "copy", "gdrive:", str(dest),
        "--config", str(RCLONE_CONF),
        "--drive-root-folder-id", GDRIVE_FOLDER_ID,
        *rclone_filters(),
        "--ignore-existing",
        "--transfers", "2",
        "--checkers", "4",
        "--retries", "3",
        "--stats", "0",
        "--fast-list",
        "-v",
    ]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
    after = {f.name for f in dest.iterdir() if f.is_file()}
    copied = sorted(after - before)
    log = ((p.stderr or "") + "\n" + (p.stdout or "")).strip()
    # mai includere il contenuto della chiave; rclone di solito stampa solo percorsi
    if p.returncode != 0:
        raise HTTPException(502, f"rclone uscita {p.returncode}: {log[-800:]}")
    links = pull_drive_links()
    songs = download_songs()
    return {"ok": True, "copied": copied, "copied_count": len(copied),
            "already_in_input": len(before), "destination": str(dest),
            "links": links, "songs": songs, "log": log[-800:]}

@app.post("/produce")
def produce(req: ProduceReq):
    downloads = download_links()
    songs = download_songs()
    items, errors = [], []
    for _ in range(max(1, min(req.count, 6))):
        sources = list_sources()
        if req.source:
            sources = [s for s in sources if Path(s["path"]).name == req.source]
        src, win = None, None
        tried = set()
        while True:
            pool = [s for s in sources if s["path"] not in tried]
            if not pool:
                break
            src = hermes_choose(pool)
            tried.add(src["path"])
            try:
                sc = moment_scores(src)
            except Exception as e:
                errors.append(f"{Path(src['path']).name}: {e}")
                continue
            win = pick_window(sc, json.loads(src["used"] or "[]"), src_path=src["path"])
            if win:
                break
        if not win:
            errors.append("nessuna fonte con materiale nuovo (aggiungi video in media/input o link in media/link.txt)")
            break
        bad, done_clip, fail_msg = [], False, None
        for attempt in range(CHECK_RETRIES + 1):
            start, length = win
            vid = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
            out = DIRS["pronti"] / f"{vid}.mp4"
            try:
                track, clip_info = make_clip(src["path"], start, length, out)
                done_clip = True
                break
            except ClipCheckError as e:
                fail_msg = str(e)
                print(f"controllo proporzioni FALLITO (tentativo {attempt + 1}/{CHECK_RETRIES + 1}, "
                      f"{Path(src['path']).name} @{start:.0f}s):", e, flush=True)
            except Exception as e:
                fail_msg = str(e)[-500:]
                print("make_clip errore:", fail_msg, flush=True)
            bad.append([start, start + length])
            if attempt == CHECK_RETRIES:
                break
            win = pick_window(sc, json.loads(src["used"] or "[]") + bad, src_path=src["path"])
            if not win:
                break
        if not done_clip:
            errors.append(f"clip non prodotta dopo {len(bad)} tentativi: {fail_msg}")
            tg_say(f"⚠️ Una clip non ha superato il controllo dopo {len(bad)} tentativi ({fail_msg}). Non è stata inviata.")
            continue
        used = json.loads(src["used"] or "[]") + [[start, start + length]]
        with db() as c:
            c.execute("update sources set used=? where path=?", (json.dumps(used), src["path"]))
            c.execute("insert into videos(id,source,start,duration,file,status,created_at,updated_at,music) values(?,?,?,?,?,?,?,?,?)",
                      (vid, src["path"], start, length, str(out), "pronto", now(), now(), track))
        items.append({"id": vid, "file": str(out), "source": Path(src["path"]).name,
                      "start": round(start, 2), "duration": round(length, 2), "music": track,
                      "layout": clip_info["layout"], "check": clip_info["check"]})
    return {"items": items, "errors": errors, "downloads": downloads, "songs": songs}

FALLBACK_TITLES = [f"Full Speed Across the {GAME_NAME} Map 🔥", "Flat Out, No Brakes", f"No Brakes in {GAME_NAME}",
                   f"{GAME_NAME}: Driving at the Limit", f"Pedal to the Floor in {GAME_NAME}"]

def make_texts(v, avoid=None):
    """Hermes (OpenAI) scrive titolo/descrizione/hashtag. avoid = titoli già scartati da non ripetere."""
    avoid = [a for a in (avoid or []) if a]
    src = Path(v["source"]).name
    out, origin = None, "openai"
    extra = ""
    with db() as c:
        recent = [r[0] for r in c.execute("select title from videos where title is not null and id<>? "
                                          "order by created_at desc limit 30", (v["id"],))]
    if recent:
        extra += (" Titles already used on the channel (do NOT reuse them or lightly rephrase them; pick a fresh angle): "
                  + json.dumps(recent, ensure_ascii=False) + ".")
    if avoid:
        extra += (" IMPORTANT: an earlier version of this clip was rejected by the reviewers, so write a clearly different "
                 "title and a different hook/angle. Do NOT reuse or lightly rephrase these titles: "
                 + json.dumps(avoid, ensure_ascii=False) + ".")
    try:
        out = ask_json(
            "Write the texts for a YouTube Short / Instagram Reel / TikTok in ENGLISH. Content: a "
            f"{round(v['duration'])}-second gameplay clip of someone driving at full speed across the {GAME_NAME} map "
            f"(source file: {src}). Rules: title max 70 characters, punchy, no clickbait lies, no emojis spam (max 1); "
            "description 1-2 short sentences with a call to follow; 5-8 relevant hashtags without spaces, each starting "
            f"with #, always include {MAIN_HASHTAGS}. Do not claim facts about the game you are not sure of." + extra,
            {"type": "object", "properties": {"title": {"type": "string"}, "description": {"type": "string"},
                                              "hashtags": {"type": "array", "items": {"type": "string"}}},
             "required": ["title", "description", "hashtags"], "additionalProperties": False})
    except Exception as e:
        print("texts fallback:", e)
        origin = f"fallback (errore OpenAI: {str(e)[:150]})"
    if not out:
        if origin == "openai":
            origin = "fallback (manca OPENAI_API_KEY)"
        free = [t for t in FALLBACK_TITLES if t not in avoid] or FALLBACK_TITLES
        out = {"title": random.choice(free),
               "description": f"Flooring it. Follow for daily {GAME_NAME} driving clips!",
               "hashtags": MAIN_HASHTAGS.split() + ["#Speed"]}
    tags = [("#" + re.sub(r"[^\w]", "", h.lstrip("#"))) for h in out["hashtags"] if re.sub(r"[^\w]", "", h)][:10]
    upd_video(v["id"], title=out["title"][:100], description=out["description"], hashtags=tags, texts_source=origin)
    return {"id": v["id"], "title": out["title"][:100], "description": out["description"], "hashtags": tags, "source": origin}

@app.post("/texts")
def texts(req: IdReq):
    return make_texts(get_video(req.id))

def person_label(user):
    if not user:
        return "qualcuno"
    name = " ".join(x for x in [user.get("first_name"), user.get("last_name")] if x).strip()
    un = user.get("username")
    if name and un:
        return f"{name} (@{un})"
    return (f"@{un}" if un else name) or f"utente {user.get('id')}"

def cmd_name(text):
    if not text or not str(text).startswith("/"):
        return ""
    return str(text).split()[0].split("@")[0].lower()

def video_caption(v, extra=""):
    base = (f"🎬 {v.get('title') or '(senza titolo)'}\n\n{v.get('description') or ''}\n"
            f"{' '.join(v.get('hashtags') or [])}\n\n"
            f"id {v['id']} · {round(v.get('duration') or 0)}s · da {Path(v.get('source') or '').name}")
    if v.get("regen_n"):
        base += f"\n🔁 Variante {v['regen_n']}/{REGEN_MAX} dopo uno scarto"
    if extra:
        base = base + "\n\n" + extra
    return base[:1024]

def log_update(u):
    def info(chat, kind, extra=""):
        if not chat:
            return
        print(f"telegram {kind}: chat_id={chat.get('id')} type={chat.get('type')} "
              f"title={chat.get('title') or '-'} {extra}", flush=True)
    if u.get("message"):
        m = u["message"]
        info(m.get("chat"), "message", f"cmd={cmd_name(m.get('text') or '')}")
    if u.get("callback_query"):
        cq = u["callback_query"]
        info((cq.get("message") or {}).get("chat"), "callback",
             f"by={person_label(cq.get('from'))} data={cq.get('data')}")
    if u.get("my_chat_member"):
        info(u["my_chat_member"].get("chat"), "my_chat_member")

def already_text(row):
    who = "un altro membro"
    try:
        ap = row.get("approver") if isinstance(row.get("approver"), dict) else json.loads(row.get("approver") or "{}")
        if isinstance(ap, dict):
            who = ap.get("label") or who
    except Exception:
        pass
    verb = {"approvato": "approvato", "programmato": "approvato", "scartato": "scartato",
            "errore": "già preso in carico"}.get(row.get("status") if row else "", "già gestito")
    return f"Già {verb} da {who}. Il primo clic vince."

def claim_video(vid, new_status, approver):
    """Primo clic vince (update atomico). Ritorna (vinto, riga attuale)."""
    with db() as c:
        cur = c.execute(
            "update videos set status=?, approver=?, updated_at=? where id=? and status='in_approvazione'",
            (new_status, json.dumps(approver, ensure_ascii=False), now(), vid))
        row = c.execute("select * from videos where id=?", (vid,)).fetchone()
    d = dict(row) if row else None
    if d:
        try:
            d["approver"] = json.loads(d.get("approver") or "null")
        except Exception:
            pass
    return cur.rowcount == 1, d

def tg(method, **kw):
    tok = env("TELEGRAM_BOT_TOKEN")
    if not is_set(tok):
        raise HTTPException(503, "TELEGRAM_BOT_TOKEN mancante in /opt/autopilot/segreti.env")
    r = httpx.post(f"https://api.telegram.org/bot{tok}/{method}", timeout=30, **kw)
    j = r.json()
    if not j.get("ok"):
        raise HTTPException(502, f"Telegram {method}: {j.get('description')}")
    return j["result"]

def answer_cb(cid, text, alert=False):
    if not cid:
        return
    try:
        data = {"callback_query_id": cid, "text": (text or "")[:190]}
        if alert:
            data["show_alert"] = True
        tg("answerCallbackQuery", data=data)
    except Exception as e:
        print("answerCallbackQuery:", e)

def edit_result(chat, mid, v, extra):
    try:
        tg("editMessageCaption", data={
            "chat_id": chat, "message_id": mid,
            "caption": video_caption(v, extra),
            "reply_markup": json.dumps({"inline_keyboard": []}),
        })
    except Exception as e:
        print("editMessageCaption:", e)
        try:
            tg("sendMessage", data={"chat_id": chat, "text": extra[:4000], "reply_to_message_id": mid})
        except Exception as e2:
            print("sendMessage fallback:", e2)

def video_meta(path):
    """Larghezza/altezza/durata reali del file (per dirle a Telegram, che altrimenti indovina e sbaglia)."""
    out = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
               "stream=width,height:format=duration", "-of", "json", str(path)], timeout=120)
    j = json.loads(out)
    st = (j.get("streams") or [{}])[0]
    return int(st["width"]), int(st["height"]), int(round(float((j.get("format") or {}).get("duration") or 0)))

def make_thumb(path, w, h):
    """JPEG dal file, lato lungo max 320 px, proporzioni del video (9:16 -> 180x320)."""
    th = Path("/tmp") / f"thumb-{uuid.uuid4().hex[:8]}.jpg"
    scale = "scale=-2:320" if h >= w else "scale=320:-2"
    run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-ss", "1", "-i", str(path), "-frames:v", "1",
         "-vf", scale + ",setsar=1", "-q:v", "4", str(th)], timeout=120)
    return th

def tg_send_video(chat, path, caption, reply_markup=None):
    """sendVideo con width/height/duration/thumbnail espliciti; verifica che Telegram registri le dimensioni giuste.
    Se Telegram restituisce dimensioni diverse cancella il messaggio e solleva errore."""
    w, h, dur = video_meta(path)
    th = make_thumb(path, w, h)
    data = {"chat_id": chat, "caption": caption[:1024], "supports_streaming": "true",
            "width": str(w), "height": str(h), "duration": str(dur)}
    if reply_markup is not None:
        data["reply_markup"] = json.dumps(reply_markup)
    try:
        with open(path, "rb") as f, open(th, "rb") as t:
            res = tg("sendVideo", data=data, files={"video": (Path(path).name, f, "video/mp4"),
                                                    "thumbnail": (th.name, t, "image/jpeg")})
    finally:
        th.unlink(missing_ok=True)
    vid = res.get("video") or {}
    print(f"telegram sendVideo: message_id={res.get('message_id')} inviato {w}x{h} {dur}s -> "
          f"Telegram {vid.get('width')}x{vid.get('height')} {vid.get('duration')}s "
          f"thumb={'si' if (vid.get('thumbnail') or vid.get('thumb')) else 'no'}", flush=True)
    if (vid.get("width"), vid.get("height")) != (w, h):
        try:
            tg("deleteMessage", data={"chat_id": chat, "message_id": res["message_id"]})
        except Exception as e:
            print("deleteMessage dopo dimensioni errate:", e, flush=True)
        raise HTTPException(502, f"Telegram ha registrato il video come {vid.get('width')}x{vid.get('height')} "
                                 f"invece di {w}x{h}: anteprima ritirata")
    return res

def send_preview(v, extra=""):
    chat = env("TELEGRAM_CHAT_ID")
    if not is_set(chat):
        raise HTTPException(503, "TELEGRAM_CHAT_ID mancante in /opt/autopilot/segreti.env")
    kb = {"inline_keyboard": [[{"text": "✅ Approva", "callback_data": f"ok:{v['id']}"},
                               {"text": "🗑 Scarta", "callback_data": f"no:{v['id']}"}]]}
    res = tg_send_video(chat, v["file"], video_caption(v, extra), kb)
    upd_video(v["id"], status="in_approvazione", tg_message_id=res["message_id"])
    return res

@app.post("/notify")
def notify(req: IdReq):
    res = send_preview(get_video(req.id))
    return {"id": req.id, "message_id": res["message_id"]}

# ---------------------------------------------------------------- rigenerazione dopo "Scarta"
def chain_info(v):
    """(radice, rigenerazioni già fatte, titoli già usati) della catena a cui appartiene la clip."""
    root = v.get("chain_id") or v["id"]
    with db() as c:
        n = c.execute("select count(*) from videos where chain_id=? and parent_id is not null", (root,)).fetchone()[0]
        titles = [r[0] for r in c.execute("select title from videos where (id=? or chain_id=?) and title is not null",
                                          (root, root))]
    return root, n, titles

def tg_say(text):
    try:
        tg("sendMessage", data={"chat_id": env("TELEGRAM_CHAT_ID"), "text": text[:4000]})
    except Exception as e:
        print("tg_say:", e, flush=True)

def regenerate(vid):
    """Prepara UNA variante della clip scartata vid e la manda nel gruppo con Approva/Scarta. Non pubblica nulla."""
    with REGEN_LOCK:
        try:
            v = get_video(vid)
            root, n, titles = chain_info(v)
            if n >= REGEN_MAX:
                tg_say(f"⛔ Ho già provato {REGEN_MAX} varianti per questa clip: mi fermo qui. "
                       "Il prossimo giro automatico parte alle 9:00.")
                return {"ok": False, "reason": "limite varianti raggiunto", "regen_n": n}
            all_src = list_sources()
            same = [s for s in all_src if s["path"] == v["source"]]
            others = [s for s in all_src if s["path"] != v["source"]]
            order = list(same)
            while others:                      # altre fonti: scelta di Hermes, poi le restanti
                pick = hermes_choose(others)
                order.append(pick)
                others = [s for s in others if s["path"] != pick["path"]]
            src, win = None, None
            for cand in order:
                try:
                    sc = moment_scores(cand)
                except Exception as e:
                    print("regenerate scores:", cand["path"], e, flush=True)
                    continue
                win = pick_window(sc, json.loads(cand["used"] or "[]"), v.get("duration") or 0, vary=True, src_path=cand["path"])
                if win:
                    src = cand
                    break
            if not win:
                tg_say("⚠️ Non ho più materiale nuovo per rigenerare questa clip. "
                       "Aggiungi video nella cartella Drive o link nel Doc link-video.")
                return {"ok": False, "reason": "nessun materiale"}
            bad, done_clip, fail_msg = [], False, None
            for attempt in range(CHECK_RETRIES + 1):
                start, length = win
                nid = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
                out = DIRS["pronti"] / f"{nid}.mp4"
                try:
                    track, clip_info = make_clip(src["path"], start, length, out)
                    done_clip = True
                    break
                except ClipCheckError as e:
                    fail_msg = str(e)
                    print(f"controllo proporzioni FALLITO (variante, tentativo {attempt + 1}):", e, flush=True)
                bad.append([start, start + length])
                if attempt == CHECK_RETRIES:
                    break
                sc = moment_scores(src)
                win = pick_window(sc, json.loads(src["used"] or "[]") + bad, v.get("duration") or 0,
                                  vary=True, src_path=src["path"])
                if not win:
                    break
            if not done_clip:
                tg_say(f"⚠️ La variante non ha superato il controllo dopo {len(bad)} tentativi ({fail_msg}). Non l'ho inviata.")
                return {"ok": False, "error": f"controllo fallito: {fail_msg}"}
            used = json.loads(src["used"] or "[]") + [[start, start + length]]
            with db() as c:
                c.execute("update sources set used=? where path=?", (json.dumps(used), src["path"]))
                c.execute("insert into videos(id,source,start,duration,file,status,created_at,updated_at,parent_id,chain_id,regen_n,music)"
                          " values(?,?,?,?,?,?,?,?,?,?,?,?)",
                          (nid, src["path"], start, length, str(out), "pronto", now(), now(), vid, root, n + 1, track))
            t = make_texts(get_video(nid), avoid=titles)
            res = send_preview(get_video(nid))
            return {"ok": True, "id": nid, "parent": vid, "regen_n": n + 1, "source": Path(src["path"]).name,
                    "start": round(start, 2), "duration": round(length, 2), "title": t["title"],
                    "texts": t["source"], "music": track, "message_id": res["message_id"],
                    "layout": clip_info["layout"], "check": clip_info["check"]}
        except Exception as e:
            print("regenerate errore:", repr(e)[:500], flush=True)
            tg_say("⚠️ Non sono riuscito a preparare la variante: " + str(getattr(e, "detail", e))[:300])
            return {"ok": False, "error": str(getattr(e, "detail", e))[:300]}

@app.post("/regenerate")
def regenerate_ep(req: IdReq):
    """Manuale/test: rigenera (sincrono) una variante della clip indicata."""
    get_video(req.id)
    return regenerate(req.id)

def run_daily_flow(requested_by="qualcuno"):
    """Stessa sequenza del workflow Autopilot 1: /sync-drive -> /produce count=2 -> /texts -> /notify."""
    try:
        sync_drive()
        prod = produce(ProduceReq(count=2))
        errors = list(prod.get("errors") or [])
        sent = 0
        for it in prod.get("items") or []:
            vid = it["id"]
            try:
                make_texts(get_video(vid))
                send_preview(get_video(vid))
                sent += 1
            except Exception as e:
                errors.append(f"{vid}: {e}")
                print("run_daily_flow item:", vid, e, flush=True)
        if sent == 0:
            tg_say(f"⚠️ Il giro richiesto da {requested_by} non è riuscito: "
                   + ("; ".join(str(x) for x in errors) if errors else "nessuna clip prodotta")[:1500])
        elif errors:
            tg_say(f"⚠️ Giro richiesto da {requested_by}: inviate {sent} clip su 2, con errori: "
                   + "; ".join(str(x) for x in errors)[:1200])
    except Exception as e:
        print("run_daily_flow:", repr(e)[:500], flush=True)
        tg_say("⚠️ Il giro richiesto da " + requested_by + " non è riuscito: "
               + str(getattr(e, "detail", e))[:1500])
    finally:
        try:
            DAILY_LOCK.release()
        except RuntimeError:
            pass

@app.post("/telegram/handle")
def tg_handle(req: TgUpdate, background: BackgroundTasks):
    """Unico ingresso da n8n: /chatid, /lancia, Approva/Scarta solo dal gruppo autorizzato."""
    secret = env("TELEGRAM_WEBHOOK_SECRET")
    if not is_set(secret) or req.secret != secret:
        return {"action": "ignore", "reason": "secret non valido"}
    u = req.update or {}
    log_update(u)
    chat_ok = env("TELEGRAM_CHAT_ID")
    dry = bool(req.dry_run)

    msg = u.get("message")
    if msg:
        chat = msg.get("chat") or {}
        cmd = cmd_name(msg.get("text") or "")
        if cmd == "/lancia":
            who = person_label(msg.get("from"))
            if not is_set(chat_ok) or str(chat.get("id")) != str(chat_ok):
                if not dry:
                    try:
                        tg("sendMessage", data={"chat_id": chat["id"],
                                                "text": "Questo comando si usa solo nel gruppo fidato."})
                    except Exception as e:
                        print("lancia chat non autorizzata:", e, flush=True)
                return {"action": "ignore", "reason": "chat non autorizzata", "requested_by": who}
            if not DAILY_LOCK.acquire(blocking=False):
                if not dry:
                    tg("sendMessage", data={"chat_id": chat["id"], "text": "⏳ Il giro è già in corso."})
                return {"action": "lancia_busy", "requested_by": who, "already_running": True}
            if dry:
                DAILY_LOCK.release()
                return {"action": "lancia", "requested_by": who, "would_run": True, "dry_run": True}
            try:
                tg("sendMessage", data={"chat_id": chat["id"],
                                        "text": f"Avvio il giro… (richiesto da {who})"})
            except Exception as e:
                try:
                    DAILY_LOCK.release()
                except RuntimeError:
                    pass
                print("lancia ack:", e, flush=True)
                return {"action": "lancia_error", "error": str(e)[:300]}
            background.add_task(run_daily_flow, who)
            return {"action": "lancia", "requested_by": who, "started": True}
        if cmd == "/chatid":
            tipo = {"group": "gruppo", "supergroup": "gruppo", "private": "chat privata",
                    "channel": "canale"}.get(chat.get("type"), chat.get("type") or "chat")
            titolo = chat.get("title") or "—"
            tg("sendMessage", data={"chat_id": chat["id"],
                                    "text": f"Chat id di questo {tipo}: {chat['id']}\nTitolo: {titolo}"})
            return {"action": "chatid", "chat_id": chat.get("id"), "type": chat.get("type"), "title": chat.get("title")}
        if cmd == "/start" and chat.get("type") == "private":
            tg("sendMessage", data={"chat_id": chat["id"],
                                    "text": "Le approvazioni avvengono nel gruppo fidato. Scrivi /chatid nel gruppo per vedere l'id."})
            return {"action": "ignore", "reason": "start"}
        return {"action": "ignore", "reason": "messaggio ignorato"}

    cq = u.get("callback_query")
    if not cq:
        return {"action": "ignore", "reason": "nessun pulsante"}
    chat = str((cq.get("message") or {}).get("chat", {}).get("id", ""))
    mid = (cq.get("message") or {}).get("message_id")
    cid = cq.get("id")
    user = cq.get("from") or {}
    who = {"id": user.get("id"), "label": person_label(user)}
    if not is_set(chat_ok) or chat != str(chat_ok):
        answer_cb(cid, "Questo pulsante non è per questa chat.", alert=True)
        return {"action": "ignore", "reason": "chat non autorizzata"}
    data = cq.get("data") or ""
    kind, _, vid = data.partition(":")
    if kind not in ("ok", "no"):
        answer_cb(cid, "Pulsante sconosciuto.")
        return {"action": "ignore", "reason": "pulsante sconosciuto"}
    try:
        get_video(vid)
    except HTTPException:
        answer_cb(cid, "Video non trovato.", alert=True)
        return {"action": "ignore", "reason": "video sconosciuto"}

    new_status = "approvato" if kind == "ok" else "scartato"
    won, row = claim_video(vid, new_status, who)
    if not won:
        txt = already_text(row) if row else "Già gestito. Il primo clic vince."
        answer_cb(cid, txt, alert=True)
        return {"action": "already", "id": vid, "reason": txt}

    if kind == "ok":
        try:
            res = schedule(IdReq(id=vid))
            extra = f"✅ Approvato da {who['label']}\n{res.get('summary') or ''}"
            ack = "Approvato: pubblicazione su YouTube avviata"
            action = "approve"
        except HTTPException as e:
            extra = f"✅ Approvato da {who['label']}\n❌ Errore nella programmazione: {e.detail}"
            ack = "Approvato, ma errore su Postiz"
            action = "approve_error"
        except Exception as e:
            extra = f"✅ Approvato da {who['label']}\n❌ Errore: {e}"
            ack = "Approvato, ma errore"
            action = "approve_error"
    else:
        try:
            move(MoveReq(id=vid, to="scartati"))
            extra = f"🗑 Scartato da {who['label']}"
            ack = "Scartato"
            action = "discard"
            _, n_done, _ = chain_info(get_video(vid))
            if n_done >= REGEN_MAX:
                extra += f"\n⛔ Limite di {REGEN_MAX} varianti raggiunto: non ne preparo altre."
                action = "discard_cap"
                background.add_task(tg_say, f"⛔ Ho già provato {REGEN_MAX} varianti per questa clip: mi fermo qui. "
                                            "Il prossimo giro automatico parte alle 9:00.")
            else:
                extra += f"\n🔄 Preparo una variante ({n_done + 1}/{REGEN_MAX}), arriva qui tra poco."
                action = "discard_regenerate"
                background.add_task(regenerate, vid)
        except Exception as e:
            extra = f"🗑 Scartato da {who['label']}\n❌ Errore nello spostamento: {e}"
            ack = "Scartato, con errore"
            action = "discard_error"

    answer_cb(cid, ack)
    try:
        v2 = get_video(vid)
    except HTTPException:
        v2 = {"id": vid, "title": "", "description": "", "hashtags": [], "duration": 0, "source": ""}
    edit_result(chat, mid, v2, extra.strip())
    return {"action": action, "id": vid, "by": who["label"]}

@app.post("/telegram/parse")
def tg_parse(req: TgUpdate):
    """Solo validazione (non esegue schedule/move). Usato al più come fallback."""
    secret = env("TELEGRAM_WEBHOOK_SECRET")
    if not is_set(secret) or req.secret != secret:
        return {"action": "ignore", "reason": "secret non valido"}
    u = req.update or {}
    log_update(u)
    chat_ok = env("TELEGRAM_CHAT_ID")
    msg = u.get("message")
    if msg and cmd_name(msg.get("text") or "") == "/chatid":
        chat = msg.get("chat") or {}
        tipo = {"group": "gruppo", "supergroup": "gruppo", "private": "chat privata",
                "channel": "canale"}.get(chat.get("type"), chat.get("type") or "chat")
        tg("sendMessage", data={"chat_id": chat["id"],
                                "text": f"Chat id di questo {tipo}: {chat['id']}\nTitolo: {chat.get('title') or '—'}"})
        return {"action": "chatid", "chat_id": chat.get("id"), "type": chat.get("type"), "title": chat.get("title")}
    cq = u.get("callback_query")
    if not cq:
        return {"action": "ignore", "reason": "nessun pulsante"}
    chat = str((cq.get("message") or {}).get("chat", {}).get("id", ""))
    base = {"callback_id": cq.get("id"), "chat_id": chat, "message_id": (cq.get("message") or {}).get("message_id"),
            "by": person_label(cq.get("from"))}
    if not is_set(chat_ok) or chat != str(chat_ok):
        return {**base, "action": "ignore", "reason": "chat non autorizzata"}
    kind, _, vid = (cq.get("data") or "").partition(":")
    try:
        v = get_video(vid)
    except HTTPException:
        return {**base, "action": "ignore", "reason": "video sconosciuto"}
    if v["status"] != "in_approvazione":
        return {**base, "action": "already", "id": vid, "reason": already_text(v)}
    if kind == "ok":
        return {**base, "action": "approve", "id": vid}
    if kind == "no":
        return {**base, "action": "discard", "id": vid}
    return {**base, "action": "ignore", "reason": "pulsante sconosciuto"}

@app.post("/telegram/reply")
def tg_reply(req: TgReply):
    if req.callback_id:
        answer_cb(req.callback_id, req.text or "")
    if req.chat_id:
        data = {"chat_id": req.chat_id, "text": (req.text or "")[:4000]}
        if req.message_id:
            data["reply_to_message_id"] = req.message_id
        tg("sendMessage", data=data)
    return {"ok": True}

@app.post("/telegram/setup-webhook")
def tg_setup():
    url = env("TELEGRAM_WEBHOOK_URL")
    secret = env("TELEGRAM_WEBHOOK_SECRET")
    if not url or not is_set(secret):
        raise HTTPException(503, "TELEGRAM_WEBHOOK_URL o TELEGRAM_WEBHOOK_SECRET mancanti")
    tg("setWebhook", data={"url": url, "secret_token": secret,
                           "allowed_updates": json.dumps(["message", "callback_query"])})
    cmds = tg_register_commands()
    return {"ok": True, "webhook": url, "commands": cmds,
            "info": {k: v for k, v in tg("getWebhookInfo").items() if k != "url"}}

def tg_register_commands():
    """Registra /lancia e /chatid nel menu dei gruppi (privacy mode: i comandi arrivano comunque)."""
    cmds = [
        {"command": "lancia", "description": "Avvia ora il giro delle 9:00 (due clip da approvare)"},
        {"command": "chatid", "description": "Mostra l'id di questa chat"},
    ]
    return tg("setMyCommands", data={
        "commands": json.dumps(cmds, ensure_ascii=False),
        "scope": json.dumps({"type": "all_group_chats"}),
    })

def postiz(method, path, **kw):
    key = env("POSTIZ_API_KEY")
    if not is_set(key):
        raise HTTPException(503, "POSTIZ_API_KEY mancante in /opt/autopilot/segreti.env")
    timeout = kw.pop("timeout", 30)
    r = httpx.request(method, POSTIZ_URL + path, headers={"Authorization": key}, timeout=timeout, **kw)
    if r.status_code >= 300:
        raise HTTPException(502, f"Postiz {method} {path}: {r.status_code} {r.text[:400]}")
    return r.json()

PRIVACY_OK = ("private", "unlisted", "public")

def publish_privacy():
    """Visibilità YouTube da PUBLISH_PRIVACY (default public). Valore non valido -> errore (nessun post)."""
    p = env("PUBLISH_PRIVACY", "public").lower()
    if p not in PRIVACY_OK:
        raise HTTPException(409, f"PUBLISH_PRIVACY='{p}' non valido (private | unlisted | public): nessun post creato")
    return p

def publish_mode():
    """Quando pubblicare: now (subito) o schedule (prossimo slot). Valore non valido -> errore (nessun post)."""
    m = env("PUBLISH_MODE", "now").lower()
    if m not in ("now", "schedule"):
        raise HTTPException(409, f"PUBLISH_MODE='{m}' non valido (now | schedule): nessun post creato")
    return m

def settings_for(provider, v):
    tags = [h.lstrip("#") for h in v["hashtags"]]
    if provider == "youtube":
        return {"__type": "youtube", "title": v["title"][:100], "type": publish_privacy(),
                "selfDeclaredMadeForKids": "no", "tags": [{"value": t, "label": t} for t in tags]}
    if provider in ("instagram", "instagram-standalone"):
        return {"__type": provider, "post_type": "post", "collaborators": []}
    if provider == "tiktok":
        return {"__type": "tiktok", "title": v["title"][:90], "privacy_level": env("TIKTOK_PRIVACY", "PUBLIC_TO_EVERYONE"),
                "duet": False, "stitch": False, "comment": True, "autoAddMusic": "no",
                "brand_content_toggle": False, "brand_organic_toggle": False, "video_made_with_ai": False,
                "content_posting_method": env("TIKTOK_METHOD", "DIRECT_POST")}
    return None

PUBLISH_NOW_FLAG = DATA / "publish_now_once"   # se esiste: il prossimo /schedule riuscito pubblica SUBITO, poi si cancella

def build_post(v, ch, media, slot, now=False):
    """Corpo per POST /public/v1/posts (docs.postiz.com/public-api/providers/youtube): settings.type = visibilità."""
    content = f"{v['description']}\n\n{' '.join(v['hashtags'])}".strip()
    st = settings_for(ch["identifier"], v)
    body = {"type": "now" if now else "schedule", "date": slot, "shortLink": False, "tags": [],
            "posts": [{"integration": {"id": ch["id"]},
                       "value": [{"content": content, "image": [{"id": media["id"], "path": media["path"]}]}],
                       "settings": st}]}
    # fail safe: per YouTube la visibilità deve esserci ed essere esattamente quella di PUBLISH_PRIVACY
    if ch["identifier"] == "youtube":
        got = (body["posts"][0]["settings"] or {}).get("type")
        if got != publish_privacy():
            raise HTTPException(409, f"visibilità YouTube non impostata correttamente ({got!r}): nessun post creato")
    return body

@app.post("/schedule")
def schedule(req: IdReq):
    """Solo dopo 'Approva' su Telegram: upload su Postiz + un post YouTube.
    Visibilità da PUBLISH_PRIVACY (default public), momento da PUBLISH_MODE (default now).
    Il flag publish_now_once resta un override 'now' se la modalità è schedule; se è già now è innocuo.
    Se visibilità o modalità non sono valide: nessun post."""
    v = get_video(req.id)
    if v["status"] not in ("approvato",):
        raise HTTPException(409, f"il video è '{v['status']}', serve 'approvato'")
    privacy = publish_privacy()                     # prima di qualsiasi upload
    mode = publish_mode()
    chans = [i for i in postiz("GET", "/integrations")
             if not i.get("disabled") and i.get("identifier") in PLATFORMS and i.get("identifier") == "youtube"]
    if not chans:
        raise HTTPException(409, "nessun canale YouTube attivo su Postiz")
    # verifica il payload prima dell'upload (media fittizio solo per il controllo)
    for ch in chans:
        build_post(v, ch, {"id": "check", "path": "check"}, "1970-01-01T00:00:00.000Z", now=(mode == "now"))
    # interruttore "una volta sola": lo prendo in modo atomico (rename); se PUBLISH_MODE è già now non cambia nulla
    claimed = PUBLISH_NOW_FLAG.with_name(f"publish_now_once.in-uso-{req.id}")
    try:
        os.rename(PUBLISH_NOW_FLAG, claimed)
        flag_now = True
    except FileNotFoundError:
        flag_now = False
    now_mode = (mode == "now") or flag_now
    try:
        with open(v["file"], "rb") as f:
            media = postiz("POST", "/upload", files={"file": (Path(v["file"]).name, f, "video/mp4")}, timeout=600)
    except Exception:
        if now_mode:
            os.rename(claimed, PUBLISH_NOW_FLAG)   # upload fallito: l'interruttore resta armato
        raise
    done = []
    for ch in chans:
        try:
            if now_mode:
                slot = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:00")
            else:
                slot = postiz("GET", f"/find-slot/{ch['id']}")["date"]
            body = build_post(v, ch, media, slot, now=now_mode)
            print(f"postiz: creo post {ch['identifier']} slot={slot} visibilità={body['posts'][0]['settings'].get('type')}",
                  flush=True)
            res = postiz("POST", "/posts", json=body, timeout=120)
            done.append({"channel": ch.get("name"), "platform": ch["identifier"], "date": slot, "privacy": privacy,
                         "now": now_mode, "ok": True, "result": res})
        except HTTPException as e:
            done.append({"channel": ch.get("name"), "platform": ch["identifier"], "ok": False, "error": e.detail})
    ok = any(d["ok"] for d in done)
    if now_mode:
        if ok:
            claimed.unlink(missing_ok=True)        # usato: si disarma da solo
            print("publish_now_once: usato e disarmato", flush=True)
        else:
            os.rename(claimed, PUBLISH_NOW_FLAG)   # post non creato: resta armato per la prossima approvazione
    dest = DIRS["pubblicati"] / Path(v["file"]).name
    if ok:
        shutil.move(v["file"], dest)
    upd_video(req.id, status="programmato" if ok else "errore", postiz=done,
              file=str(dest) if ok else v["file"], error=None if ok else json.dumps(done)[:1000])
    summary = "; ".join(f"{d['platform']}: {'subito' if d.get('now') else slot_label(d['date'])} ({d['privacy']})" if d["ok"] else f"{d['platform']}: ERRORE"
                        for d in done)
    return {"id": req.id, "ok": ok, "posts": done, "summary": summary}

def slot_label(iso):
    """Data Postiz (UTC) -> ora di Roma leggibile."""
    try:
        from zoneinfo import ZoneInfo
        d = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        if d.tzinfo is None:                    # Postiz (find-slot, dayjs.utc) restituisce l'ora UTC senza "Z"
            from datetime import timezone
            d = d.replace(tzinfo=timezone.utc)
        d = d.astimezone(ZoneInfo("Europe/Rome"))
        return d.strftime("%d/%m %H:%M") + " (ora di Roma)"
    except Exception:
        return iso

@app.post("/move")
def move(req: MoveReq):
    if req.to not in ("scartati", "pronti", "pubblicati"):
        raise HTTPException(400, "to deve essere scartati | pronti | pubblicati")
    v = get_video(req.id)
    dest = DIRS[req.to] / Path(v["file"]).name
    if Path(v["file"]).exists() and Path(v["file"]) != dest:
        shutil.move(v["file"], dest)
    status = {"scartati": "scartato", "pronti": "pronto", "pubblicati": "programmato"}[req.to]
    upd_video(req.id, file=str(dest), status=status)
    return {"id": req.id, "file": str(dest), "status": status}

@app.get("/videos")
def videos(limit: int = 50):
    with db() as c:
        rows = [dict(r) for r in c.execute("select id,status,title,duration,file,updated_at from videos order by created_at desc limit ?", (limit,))]
    return {"videos": rows}
