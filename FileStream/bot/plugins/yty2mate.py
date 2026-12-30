import os
import re
import time
import uuid
import shutil
import asyncio
import subprocess
import httpx
import yt_dlp
from pyrogram import Client, filters
from pyrogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton

DL_DIR = "downloads"
os.makedirs(DL_DIR, exist_ok=True)

API = "https://cnv.cx/v2"
ORIGIN = "https://iframe.y2meta-uk.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
HEADERS = {
    "User-Agent": UA,
    "Origin": ORIGIN,
    "Referer": ORIGIN + "/",
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "cross-site",
    "Sec-Ch-Ua": '"Chromium";v="124", "Google Chrome";v="124"',
    "Sec-Ch-Ua-Mobile": "?0",
    "Sec-Ch-Ua-Platform": '"Windows"',
}

VID_RE = re.compile(r"(?:v=|/shorts/|youtu\.be/|/embed/|/live/)([A-Za-z0-9_-]{11})")
LOCK = asyncio.Semaphore(1)
WORKING_VARIANT = None
FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
DUR_CACHE = {}

http = httpx.AsyncClient(headers=HEADERS, follow_redirects=True,
                         timeout=httpx.Timeout(30, read=600))

QBTN = {
    "mp4": [("1080p", "1080"), ("720p", "720"), ("360p", "360"),
            ("240p", "240"), ("144p", "144")],
    "mp3": [("320kbps", "320"), ("256kbps", "256"), ("128kbps", "128")],
}

BAR_LEN = 12
EDIT_GAP = 2

print(f"[yty2mate] ffmpeg: {FFMPEG or '❌ NAHI MILA (Dockerfile use kar!)'} | "
      f"ffprobe: {FFPROBE or '❌ NAHI MILA'}")


# ---------------- formatting ----------------
def hsize(n: float) -> str:
    if n < 1024:
        return f"{int(n)} B"
    for u in ("KB", "MB", "GB"):
        n /= 1024
        if n < 1024 or u == "GB":
            return f"{n:.2f} {u}"


def heta(s: float) -> str:
    s = int(max(s, 0))
    if s >= 3600:
        return f"{s // 3600}h {s % 3600 // 60}m"
    if s >= 60:
        return f"{s // 60}m {s % 60}s"
    return f"{s}s"


def bar_text(done: float, total: float, speed: float) -> str:
    if total > 0:
        pct = done / total * 100
        filled = min(int(pct / 100 * BAR_LEN), BAR_LEN)
        bar = "▰" * filled + "▱" * (BAR_LEN - filled)
        eta = heta((total - done) / speed if speed > 0 else 0)
        body = (f"[{bar}] {pct:.1f}%\n"
                f"📦 Progress: {hsize(done)} / {hsize(total)}")
    else:
        eta = "0s"
        body = f"[{'▱' * BAR_LEN}] ?%\n📦 Progress: {hsize(done)}"
    body += f"\n🚀 Speed: {hsize(speed)}/s | ⏳ ETA: {eta}"
    return body


# ---------------- helpers ----------------
def vid_from(text: str):
    m = VID_RE.search(text or "")
    if m:
        return m.group(1)
    t = (text or "").strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", t):
        return t
    return None


def _get_url(message: Message):
    if len(message.command) > 1:
        return message.command[1]
    if message.reply_to_message and message.reply_to_message.text:
        return message.reply_to_message.text
    return None


async def get_title(vid: str):
    try:
        r = await http.get("https://www.youtube.com/oembed",
                           params={"url": f"https://www.youtube.com/watch?v={vid}",
                                   "format": "json"})
        j = r.json()
        return j.get("title", ""), j.get("author_name", "")
    except Exception:
        return "", ""


async def get_thumb(vid: str):
    for name in ("maxresdefault", "hqdefault"):
        try:
            r = await http.get(f"https://i.ytimg.com/vi/{vid}/{name}.jpg")
            if r.status_code == 200 and 1000 < len(r.content) < 190000:
                p = os.path.join(DL_DIR, f"thumb_{vid}.jpg")
                with open(p, "wb") as f:
                    f.write(r.content)
                return p
        except Exception:
            pass
    return None


def _ffprobe_duration(path: str):
    if not FFPROBE:
        return 0
    try:
        r = subprocess.run([FFPROBE, "-v", "error", "-show_entries",
                            "format=duration", "-of", "default=nw=1:nk=1", path],
                           capture_output=True, timeout=60)
        return int(float(r.stdout.decode().strip() or 0))
    except Exception:
        return 0


def _probe_duration_online(vid: str):
    """yt-dlp se sirf metadata (download nahi) — bina ffmpeg ke bhi chalega."""
    opts = {"quiet": True, "no_warnings": True, "noplaylist": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"https://www.youtube.com/watch?v={vid}",
                                download=False)
        return int(info.get("duration") or 0)


async def get_duration(vid: str):
    if vid in DUR_CACHE:
        return DUR_CACHE[vid]
    try:
        dur = await asyncio.to_thread(_probe_duration_online, vid)
    except Exception:
        dur = 0
    if dur:
        DUR_CACHE[vid] = dur
    return dur


# ---------------- ENGINE 1: y2mate (cnv.cx) ----------------
async def _get_key(vid: str):
    last = None
    for _ in range(3):
        try:
            r = await http.get(f"{API}/sanity/key", params={"id": vid},
                               headers={"Accept": "application/json"})
            if r.status_code == 200:
                return (r.json() or {}).get("key") or ""
            last = f"HTTP {r.status_code}"
        except Exception as e:
            last = str(e)
        await asyncio.sleep(2)
    raise Exception(f"key nahi mili ({last})")


async def _convert(vid: str, fmt: str, quality: str):
    global WORKING_VARIANT
    key = await _get_key(vid)

    payload = {
        "link": f"https://youtu.be/{vid}",
        "format": fmt,
        "videoQuality": quality if fmt == "mp4" else "720",
        "audioBitrate": quality if fmt == "mp3" else "320",
        "filenameStyle": "pretty",
        "vCodec": "h264",
    }

    variants = ["none", "data", "header", "auth", "both"]
    if WORKING_VARIANT:
        variants = [WORKING_VARIANT] + [v for v in variants if v != WORKING_VARIANT]

    last = ""
    for v in variants:
        data, hdrs = dict(payload), {}
        if v in ("data", "both"):
            data["key"] = key
        if v in ("header", "both"):
            hdrs["key"] = key
        if v == "auth":
            hdrs["Authorization"] = f"Api-Key {key}"

        r = await http.post(f"{API}/converter", data=data, headers=hdrs)
        try:
            j = r.json()
        except Exception:
            j = {}
        if j.get("url"):
            WORKING_VARIANT = v
            return j["url"], j.get("filename") or ""
        last = f"HTTP {r.status_code}: {(j.get('text') or r.text)[:200]}"

    raise Exception(f"Converter ne link nahi diya -> {last}")


async def _download(url: str, ext: str, status: Message) -> str:
    path = os.path.join(DL_DIR, uuid.uuid4().hex + ext)
    async with http.stream("GET", url) as r:
        r.raise_for_status()
        if "text/html" in r.headers.get("content-type", "").lower():
            raise Exception("Link expire ho gaya")
        total = int(r.headers.get("content-length") or 0)
        done, last_edit, t0 = 0, 0.0, time.time()
        with open(path, "wb") as f:
            async for chunk in r.aiter_bytes(256 * 1024):
                f.write(chunk)
                done += len(chunk)
                now = time.time()
                if now - last_edit >= EDIT_GAP:
                    last_edit = now
                    speed = done / max(now - t0, 0.001)
                    try:
                        await status.edit_text(bar_text(done, total, speed))
                    except Exception:
                        pass
    return path


def _remux(path: str):
    """faststart repack -> Telegram me seek sahi chalti hai."""
    if FFMPEG:
        out = path + ".fix.mp4"
        try:
            subprocess.run([FFMPEG, "-y", "-i", path, "-c", "copy",
                            "-movflags", "+faststart", out],
                           capture_output=True, timeout=1800)
            if os.path.exists(out) and os.path.getsize(out) > 10_000:
                os.remove(path)
                os.rename(out, path)
        except Exception:
            pass
    return path, _ffprobe_duration(path)


# ---------------- ENGINE 2: yt-dlp (fallback) ----------------
def _ytdl_job(vid: str, fmt: str, q: str, status: Message, loop):
    out = os.path.join(DL_DIR, uuid.uuid4().hex + ".%(ext)s")
    st = {"last": 0.0}

    def hook(d):
        if d.get("status") != "downloading":
            return
        now = time.time()
        if now - st["last"] < EDIT_GAP:
            return
        st["last"] = now
        done = d.get("downloaded_bytes") or 0
        total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
        speed = d.get("speed") or 0
        asyncio.run_coroutine_threadsafe(
            status.edit_text(bar_text(done, total, speed)), loop)

    opts = {
        "outtmpl": out,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "max_filesize": 1900 * 1024 * 1024,
        "progress_hooks": [hook],
    }
    if fmt == "mp3":
        opts["format"] = "bestaudio[ext=m4a]/bestaudio[ext=mp3]/bestaudio"
        if FFMPEG:
            opts["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": q,
            }]
    else:
        if FFMPEG:
            opts["format"] = (f"bv*[height<={q}][ext=mp4]+ba[ext=m4a]"
                              f"/b[ext=mp4][height<={q}]/b")
            opts["merge_output_format"] = "mp4"
        else:
            opts["format"] = f"b[ext=mp4][height<={q}]/b[ext=mp4]/b"

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"https://www.youtube.com/watch?v={vid}",
                                download=True)
        path = ydl.prepare_filename(info)

    if fmt == "mp3":
        fixed = os.path.splitext(path)[0] + (".mp3" if FFMPEG else ".m4a")
        if os.path.exists(fixed):
            path = fixed
    return path, int(info.get("duration") or 0)


# ---------------- keyboards ----------------
def quality_kb(vid: str, fmt: str):
    labels = QBTN[fmt]
    rows = []
    for i in range(0, len(labels), 2):
        rows.append([InlineKeyboardButton(t, callback_data=f"dl:{vid}:{fmt}:{q}")
                     for t, q in labels[i:i + 2]])
    other = "mp3" if fmt == "mp4" else "mp4"
    rows.append([InlineKeyboardButton(
        "🎵 Audio (MP3)" if other == "mp3" else "🎬 Video (MP4)",
        callback_data=f"q:{vid}:{other}")])
    return InlineKeyboardMarkup(rows)


def _up_progress(status: Message):
    st = {"t0": time.time(), "last": 0.0}

    async def prog(cur: int, tot: int):
        now = time.time()
        if now - st["last"] < EDIT_GAP and cur < tot:
            return
        st["last"] = now
        speed = cur / max(now - st["t0"], 0.001)
        try:
            await status.edit_text(bar_text(cur, tot, speed))
        except Exception:
            pass

    return prog


# ---------------- commands ----------------
async def _ask(message: Message, fmt: str):
    vid = vid_from(_get_url(message))
    if not vid:
        cmd = "song" if fmt == "mp3" else "yt"
        return await message.reply_text(f"❌ Usage: `/{cmd} <youtube link>`")

    title, channel = await get_title(vid)
    icon = "🎬" if fmt == "mp4" else "🎧"
    head = f"{icon} **{title}**\n👤 {channel}\n\n" if title else ""
    await message.reply_text(head + "Quality select kar 👇",
                             reply_markup=quality_kb(vid, fmt))


@Client.on_message(filters.command(["yt", "ytv", "video"]))
async def yt_video(client: Client, message: Message):
    await _ask(message, "mp4")


@Client.on_message(filters.command(["song", "yta", "audio"]))
async def yt_audio(client: Client, message: Message):
    await _ask(message, "mp3")


# ---------------- callbacks ----------------
@Client.on_callback_query(filters.regex(r"^q:"))
async def switch_menu(client: Client, cq: CallbackQuery):
    _, vid, fmt = cq.data.split(":")
    title, channel = await get_title(vid)
    icon = "🎬" if fmt == "mp4" else "🎧"
    head = f"{icon} **{title}**\n👤 {channel}\n\n" if title else ""
    await cq.message.edit_text(head + "Quality select kar 👇",
                               reply_markup=quality_kb(vid, fmt))
    await cq.answer()


@Client.on_callback_query(filters.regex(r"^dl:"))
async def do_download(client: Client, cb: CallbackQuery):
    _, vid, fmt, q = cb.data.split(":")
    await cb.answer()
    status = await cb.message.reply_text("⏳ Shuru kar raha hu...")

    path = thumb = None
    dur = 0
    try:
        async with LOCK:
            ext = ".mp3" if fmt == "mp3" else ".mp4"
            try:
                # ENGINE 1: y2mate
                await status.edit_text("🔗 Link nikaal raha hu...")
                url, filename = await _convert(vid, fmt, q)

                await status.edit_text("⬇️ Downloading...")
                path = await _download(url, ext, status)

                if fmt == "mp4":
                    path, dur = await asyncio.to_thread(_remux, path)
                else:
                    dur = _ffprobe_duration(path)
            except Exception as e1:
                # ENGINE 2: yt-dlp
                await status.edit_text(
                    f"🔄 y2mate fail ({str(e1)[:60]})\nyt-dlp se try kar raha hu...")
                loop = asyncio.get_running_loop()
                path, dur = await asyncio.to_thread(
                    _ytdl_job, vid, fmt, q, status, loop)
                if fmt == "mp4" and FFMPEG:
                    path, dur = await asyncio.to_thread(_remux, path)

        # Duration ab bhi 0 hai to yt-dlp metadata se le (ffmpeg ke bina bhi chalega)
        if not dur:
            dur = await get_duration(vid)

        thumb = await get_thumb(vid)
        title, channel = await get_title(vid)
        title = title or "YouTube"
        await status.edit_text("📤 Uploading...")
        prog = _up_progress(status)

        if fmt == "mp3":
            await cb.message.reply_audio(
                audio=path, title=title, performer=channel or None,
                thumb=thumb, duration=dur or None,
                caption=f"🎵 {title}\n🎚 {q}kbps",
                progress=prog)
        else:
            await cb.message.reply_video(
                video=path, thumb=thumb, duration=dur or None,
                caption=f"🎬 {title}\n📺 {q}p",
                supports_streaming=True, progress=prog)
        await status.delete()

    except Exception as e:
        err = str(e)
        if "Sign in to confirm" in err or "not a bot" in err:
            err = "YouTube ne IP block kiya (bot check). Thodi der baad try kar."
        await status.edit_text(f"❌ Error: `{err[:300]}`")
    finally:
        if path and os.path.exists(path):
            os.remove(path)
        if thumb and os.path.exists(thumb):
            os.remove(thumb)
