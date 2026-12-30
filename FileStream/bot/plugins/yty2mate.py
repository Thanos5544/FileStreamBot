import os
import re
import json
import time
import uuid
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

VID_RE = re.compile(r"(?:v=|/shorts/|youtu\.be/|/embed/|/live/)([A-Za-z0-9_-]{11})")
LOCK = asyncio.Semaphore(1)      # ek time pe 1 download (512MB RAM safe)
WORKING_VARIANT = None           # jo tarika chal jaye, wohi agli baar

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

    # Key kahin bhejni ho to saare tarike try karo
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


async def progress(done, total, status, title, state):
    """Download/upload bar. Har 4 sec pe hi edit (FloodWait se bachne ke liye)."""
    now = time.time()
    if now - state.get("t", 0) < 4 and done != total:
        return
    state["t"] = now
    mb = done / 1048576
    if total:
        pct = min(done * 100 / total, 100)
        fill = int(pct // 10)
        text = (f"{title}\n[{'█' * fill}{'░' * (10 - fill)}] {pct:.0f}%\n"
                f"{mb:.1f} / {total / 1048576:.1f} MB")
    else:
        text = f"{title}\n{mb:.1f} MB ho gaya..."
    try:
        await status.edit_text(text)
    except Exception:
        pass


async def _run(*cmd):
    p = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await p.communicate()
    if p.returncode:
        raise Exception(f"{cmd[0]} fail: {err.decode(errors='ignore')[-200:]}")
    return out


async def fix_video(path):
    """MP4 ko remux karo (duration/seek theek) aur duration, width, height nikaalo."""
    fixed = path[:-4] + "_fix.mp4"
    try:
        await _run("ffmpeg", "-y", "-v", "error", "-i", path, "-map", "0:v:0",
                   "-map", "0:a:0?", "-c", "copy", "-movflags", "+faststart", fixed)
        os.replace(fixed, path)
    finally:
        if os.path.exists(fixed):
            os.remove(fixed)
    info = json.loads(await _run(
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height:format=duration", "-of", "json", path))
    st = info["streams"][0]
    return int(float(info["format"].get("duration", 0))), st["width"], st["height"]


async def get_thumb(vid):
    """320x180 JPG, Telegram thumbnail limit ke andar."""
    try:
        r = await http.get(f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg")
        r.raise_for_status()
        path = os.path.join(DL_DIR, uuid.uuid4().hex + ".jpg")
        with open(path, "wb") as f:
            f.write(r.content)
        return path
    except Exception:
        return None


async def _download(url: str, path: str, status):
    state = {}
    async with http.stream("GET", url) as r:
        r.raise_for_status()
        if "text/html" in r.headers.get("content-type", "").lower():
            raise Exception("Link expire ho gaya, dobara try kar")
        total = int(r.headers.get("content-length")
                    or r.headers.get("estimated-content-length") or 0)
        done = 0
        with open(path, "wb") as f:
            async for chunk in r.aiter_bytes(256 * 1024):
                f.write(chunk)
                done += len(chunk)
                await progress(done, total, status, "⬇️ Downloading...", state)
    if os.path.getsize(path) < 10_000:
        raise Exception("File adhoori aayi, dobara try kar")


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
        return await message.reply_text(f"❌ Usage: /{cmd} youtube_link")

    title, channel = await get_title(vid)
    txt = (f"🎧 **{title}**\n👤 {channel}\n\nQuality select kar 👇"
           if title else "Quality select kar 👇")
    try:
        await message.reply_photo(f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                                  caption=txt, reply_markup=quality_kb(vid, fmt))
    except Exception:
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

    path = os.path.join(DL_DIR, uuid.uuid4().hex + (".mp3" if fmt == "mp3" else ".mp4"))
    thumb = None
    try:
        async with LOCK:
            await status.edit_text("🔗 Link nikaal raha hu...")
            url, filename = await _convert(vid, fmt, q)
            await _download(url, path, status)

            title, channel = await get_title(vid)
            thumb = await get_thumb(vid)
            if fmt == "mp4":
                await status.edit_text("🛠 Video theek kar raha hu...")
                duration, width, height = await fix_video(path)

            await status.edit_text("📤 Uploading...")
            up = ("📤 Uploading...", {})
            if fmt == "mp3":
                await cb.message.reply_audio(
                    audio=path, title=title or filename or "audio",
                    performer=channel or None, thumb=thumb,
                    caption=f"🎵 {title}\n🎚 {q}kbps",
                    progress=progress, progress_args=(status, *up))
            else:
                await cb.message.reply_video(
                    video=path, caption=f"🎬 {title}\n📺 {q}p",
                    duration=duration, width=width, height=height,
                    thumb=thumb, supports_streaming=True,
                    progress=progress, progress_args=(status, *up))
        await status.delete()

    except Exception as e:
        await status.edit_text(f"❌ Error: `{str(e)[:300]}`")
    finally:
        for p in (path, thumb):
            if p and os.path.exists(p):
                os.remove(p)
