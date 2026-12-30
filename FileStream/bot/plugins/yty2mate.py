import os
import re
import time    # 👈 NAYA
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

BAR_LEN = 12   # 👈 NAYA
EDIT_GAP = 2   # 👈 NAYA


# ---------------- 👇 NAYA: progress bar helpers ----------------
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


def bar_text(head: str, sub: str, done: float, total: float, speed: float) -> str:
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
    t = f"{sub}\n" if sub else ""
    return f"{head}\n{t}{body}"
# ---------------- 👆 NAYA yaha tak ----------------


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


async def get_thumb(vid: str):   # 👈 NAYA: YouTube thumbnail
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


async def _download(url: str, ext: str, status: Message, sub: str) -> str:
    # 👆 NAYA: progress ke liye status + sub line
    path = os.path.join(DL_DIR, uuid.uuid4().hex + ext)
    async with http.stream("GET", url) as r:
        r.raise_for_status()
        if "text/html" in r.headers.get("content-type", "").lower():
            raise Exception("Link expire ho gaya, dobara try kar")
        total = int(r.headers.get("content-length") or 0)
        done, last_edit, t0 = 0, 0.0, time.time()   # 👈 NAYA
        with open(path, "wb") as f:
            async for chunk in r.aiter_bytes(256 * 1024):
                f.write(chunk)
                done += len(chunk)                   # 👈 NAYA
                now = time.time()
                if now - last_edit >= EDIT_GAP:
                    last_edit = now
                    speed = done / max(now - t0, 0.001)
                    try:
                        await status.edit_text(
                            bar_text("⬇️ Downloading...", sub, done, total, speed))
                    except Exception:
                        pass
    if os.path.getsize(path) < 10_000:
        os.remove(path)
        raise Exception("File adhoori aayi, dobara try kar")
    return path


def quality_kb(vid: str, fmt: str):
    labels, rows = QBTN[fmt], []
    for i in range(0, len(labels), 2):
        rows.append([InlineKeyboardButton(t, callback_data=f"dl:{vid}:{fmt}:{q}")
                     for t, q in labels[i:i + 2]])
    # 👇 NAYA: quality ke niche audio/video switch button
    other = "mp3" if fmt == "mp4" else "mp4"
    rows.append([InlineKeyboardButton(
        "🎵 Audio" if other == "mp3" else "🎬 Video",
        callback_data=f"q:{vid}:{other}")])
    return InlineKeyboardMarkup(rows)


async def _ask(message: Message, fmt: str):
    vid = vid_from(_get_url(message))
    if not vid:
        cmd = "song" if fmt == "mp3" else "yt"
        return await message.reply_text(f"❌ Usage: `/{cmd} <youtube link>`")

    title, channel = await get_title(vid)
    icon = "🎬" if fmt == "mp4" else "🎧"
    txt = (f"{icon} **{title}**\n👤 {channel}\n\nQuality select kar 👇"
           if title else "Quality select kar 👇")
    await message.reply_text(txt, reply_markup=quality_kb(vid, fmt))


@Client.on_message(filters.command(["yt", "ytv", "video"]))
async def yt_video(client: Client, message: Message):
    await _ask(message, "mp4")


@Client.on_message(filters.command(["song", "yta", "audio"]))
async def yt_audio(client: Client, message: Message):
    await _ask(message, "mp3")


@Client.on_callback_query(filters.regex(r"^q:"))   # 👈 NAYA: menu switch
async def switch_menu(client: Client, cq: CallbackQuery):
    _, vid, fmt = cq.data.split(":")
    title, channel = await get_title(vid)
    icon = "🎬" if fmt == "mp4" else "🎧"
    txt = (f"{icon} **{title}**\n👤 {channel}\n\nQuality select kar 👇"
           if title else "Quality select kar 👇")
    await cq.message.edit_text(txt, reply_markup=quality_kb(vid, fmt))
    await cq.answer()


@Client.on_callback_query(filters.regex(r"^dl:"))
async def do_download(client: Client, cb: CallbackQuery):
    _, vid, fmt, q = cb.data.split(":")
    await cb.answer()
    status = await cb.message.reply_text("⏳ Shuru kar raha hu...")

    path = thumb = None
    try:
        title, channel = await get_title(vid)   # 👈 NAYA: pehle title le lo

        async with LOCK:
            await status.edit_text("🔗 Link nikaal raha hu...")
            url, filename = await _convert(vid, fmt, q)

            # 👇 NAYA: download me bhi bar + track name
            sub = (f"🎵 Track: {title[:100]}" if title
                   else (f"🎵 Track: {filename[:100]}" if filename else ""))
            await status.edit_text("⬇️ Downloading...")
            path = await _download(url, ".mp3" if fmt == "mp3" else ".mp4",
                                   status, sub)

        title = title or filename or "audio"
        mb = hsize(os.path.getsize(path))       # 👈 NAYA: file size
        thumb = await get_thumb(vid)            # 👈 NAYA

        # 👇 NAYA: upload progress bar
        st = {"t0": time.time(), "last": 0.0}

        async def prog(cur: int, tot: int):
            now = time.time()
            if now - st["last"] < EDIT_GAP and cur < tot:
                return
            st["last"] = now
            speed = cur / max(now - st["t0"], 0.001)
            try:
                await status.edit_text(
                    bar_text("📤 Uploading to Telegram...", sub, cur, tot, speed))
            except Exception:
                pass

        if fmt == "mp3":
            await cb.message.reply_audio(
                audio=path, title=title,
                performer=channel or None,
                thumb=thumb,                                  # 👈 NAYA
                caption=f"🎵 {title}\n🎚 {q}kbps | 💾 {mb}\n\n@Patrick_Botz",  # 👈 NAYA
                progress=prog)                                # 👈 NAYA
        else:
            await cb.message.reply_video(
                video=path,
                thumb=thumb,                                  # 👈 NAYA
                caption=f"🎬 {title}\n📺 {q}p | 💾 {mb}\n\n@Patrick_Botz",     # 👈 NAYA
                supports_streaming=True,
                progress=prog)                                # 👈 NAYA
        await status.delete()

    except Exception as e:
        await status.edit_text(f"❌ Error: `{str(e)[:300]}`")
    finally:
        if path and os.path.exists(path):
            os.remove(path)
        if thumb and os.path.exists(thumb):   # 👈 NAYA
            os.remove(thumb)
