import os
import re
import uuid
import shutil   # 👈 NAYA (ffmpeg dhundne ke liye)
import subprocess  # 👈 NAYA (ffmpeg chalane ke liye)
import asyncio
import httpx
from pyrogram import Client, filters
from pyrogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton

DL_DIR = "downloads"
os.makedirs(DL_DIR, exist_ok=True)

API = "https://cnv.cx/v2"
ORIGIN = "https://iframe.y2meta-uk.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
BASE_HEADERS = {"User-Agent": UA, "Origin": ORIGIN, "Referer": ORIGIN + "/"}

# 👈 NAYA: ffmpeg dhundo
FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
print(f"[yty2mate] ffmpeg: {FFMPEG or 'NAHI MILA'} | ffprobe: {FFPROBE or 'NAHI MILA'}")

VID_RE = re.compile(r"(?:v=|/shorts/|youtu\.be/|/embed/|/live/)([A-Za-z0-9_-]{11})")
LOCK = asyncio.Semaphore(1)
WORKING_VARIANT = None

http = httpx.AsyncClient(headers=BASE_HEADERS, follow_redirects=True,
                         timeout=httpx.Timeout(30, read=600))

QBTN = {
    "mp4": [("1080p", "1080"), ("720p", "720"), ("360p", "360"), ("144p", "144")],
    "mp3": [("320kbps", "320"), ("128kbps", "128")],
}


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


# 👇 NAYA: yeh 3 function hi 00 problem ka ilaaj hai
def _ffprobe_duration(path: str):
    """File ki asli duration nikaalo (0:00 fix)."""
    if not FFPROBE:
        return 0
    try:
        r = subprocess.run(
            [FFPROBE, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", path],
            capture_output=True, timeout=60)
        return int(float(r.stdout.decode().strip() or 0))
    except Exception:
        return 0


def _ytdlp_duration(vid: str):
    """ffmpeg na mile to yt-dlp se sirf duration ka metadata lo (download nahi hota)."""
    try:
        import yt_dlp
        opts = {"quiet": True, "no_warnings": True, "noplaylist": True}
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={vid}",
                                    download=False)
            return int(info.get("duration") or 0)
    except Exception:
        return 0


def _remux(path: str):
    """faststart repack -> video Telegram me smooth chalegi, aage badhegi."""
    if not FFMPEG:
        return path, 0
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
# 👆 NAYA yaha tak


async def _convert(vid: str, fmt: str, quality: str):
    """cnv.cx API se tunnel link nikaalo (y2mate ka andar wala engine)."""
    global WORKING_VARIANT

    # Step 1: sanity key
    kr = await http.get(f"{API}/sanity/key", params={"id": vid})
    kr.raise_for_status()
    key = (kr.json() or {}).get("key") or ""

    # Step 2: converter request (bilkul site jaisi)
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


async def _download(url: str, ext: str) -> str:
    path = os.path.join(DL_DIR, uuid.uuid4().hex + ext)
    async with http.stream("GET", url) as r:
        r.raise_for_status()
        if "text/html" in r.headers.get("content-type", "").lower():
            raise Exception("Link expire ho gaya, dobara try kar")
        with open(path, "wb") as f:
            async for chunk in r.aiter_bytes(256 * 1024):
                f.write(chunk)
    if os.path.getsize(path) < 10_000:
        os.remove(path)
        raise Exception("File adhoori aayi, dobara try kar")
    return path


def quality_kb(vid: str, fmt: str):
    labels, rows = QBTN[fmt], []
    for i in range(0, len(labels), 2):
        rows.append([InlineKeyboardButton(t, callback_data=f"dl:{vid}:{fmt}:{q}")
                     for t, q in labels[i:i + 2]])
    return InlineKeyboardMarkup(rows)


async def _ask(message: Message, fmt: str):
    vid = vid_from(_get_url(message))
    if not vid:
        cmd = "song" if fmt == "mp3" else "yt"
        return await message.reply_text(f"❌ Usage: `/{cmd} <youtube link>`")

    title, channel = await get_title(vid)
    txt = (f"🎧 **{title}**\n👤 {channel}\n\nQuality select kar 👇"
           if title else "Quality select kar 👇")
    await message.reply_text(txt, reply_markup=quality_kb(vid, fmt))


@Client.on_message(filters.command(["yt", "ytv", "video"]))
async def yt_video(client: Client, message: Message):
    await _ask(message, "mp4")


@Client.on_message(filters.command(["song", "yta", "audio"]))
async def yt_audio(client: Client, message: Message):
    await _ask(message, "mp3")


@Client.on_callback_query(filters.regex(r"^dl:"))
async def do_download(client: Client, cb: CallbackQuery):
    _, vid, fmt, q = cb.data.split(":")
    await cb.answer()
    status = await cb.message.reply_text("⏳ Shuru kar raha hu...")

    path = None
    dur = 0   # 👈 NAYA
    try:
        async with LOCK:
            await status.edit_text("🔗 Link nikaal raha hu...")
            url, filename = await _convert(vid, fmt, q)

            await status.edit_text("⬇️ Downloading...")
            path = await _download(url, ".mp3" if fmt == "mp3" else ".mp4")

            # 👈 NAYA: download ke baad ffmpeg repack (video smooth + seek fix)
            if fmt == "mp4":
                path, dur = await asyncio.to_thread(_remux, path)
            else:
                dur = _ffprobe_duration(path)

        title, channel = await get_title(vid)

        # 👈 NAYA: duration ab bhi 0 hai to yt-dlp metadata se lo
        if not dur:
            dur = await asyncio.to_thread(_ytdlp_duration, vid)

        await status.edit_text("📤 Uploading...")
        if fmt == "mp3":
            await cb.message.reply_audio(
                audio=path, title=title or filename or "audio",
                performer=channel or None,
                duration=dur or None,   # 👈 NAYA
                caption=f"🎵 {title}\n🎚 {q}kbps")
        else:
            await cb.message.reply_video(
                video=path,
                duration=dur or None,   # 👈 NAYA (0:00 ka asli fix)
                caption=f"🎬 {title}\n📺 {q}p",
                supports_streaming=True)
        await status.delete()

    except Exception as e:
        await status.edit_text(f"❌ Error: `{str(e)[:300]}`")
    finally:
        if path and os.path.exists(path):
            os.remove(path)
