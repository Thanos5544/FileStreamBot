import os
import re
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
LOCK = asyncio.Semaphore(1)
WORKING_VARIANT = None

http = httpx.AsyncClient(headers=BASE_HEADERS, follow_redirects=True,
                         timeout=httpx.Timeout(30, read=600))

QBTN = {
    "mp4": [("360p", "360"), ("480p", "480"), ("720p", "720"), ("1080p", "1080")],
    "mp3": [("320kbps", "320"), ("256kbps", "256"), ("128kbps", "128")],
}

BAR_LEN = 12
EDIT_GAP = 2
WM = "@Patrick_Botz"   # 👈 watermark yahan


# ---------------- progress bar ----------------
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
        pct = min(done / total * 100, 100)
        filled = int(pct / 100 * BAR_LEN)
        bar = "▰" * filled + "▱" * (BAR_LEN - filled)
        eta = heta((total - done) / speed if speed > 0 else 0)
        body = (f"[{bar}] {pct:.1f}%\n"
                f"📦 Progress: {hsize(done)} / {hsize(total)}")
    else:
        eta = "?"
        body = f"[{'▱' * BAR_LEN}] ?%\n📦 Progress: {hsize(done)}"
    body += f"\n🚀 Speed: {hsize(speed)}/s | ⏳ ETA: {eta}"
    t = f"{sub}\n" if sub else ""
    return f"{head}\n{t}{body}"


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
    reply = message.reply_to_message
    if reply:
        return reply.text or reply.caption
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


async def get_thumb(vid: str, names=("mqdefault",)):
    """mqdefault = 320x180, Telegram upload thumbnail ki limit ke andar."""
    for name in names:
        try:
            r = await http.get(f"https://i.ytimg.com/vi/{vid}/{name}.jpg")
            if r.status_code == 200 and 1000 < len(r.content) < 190000:
                p = os.path.join(DL_DIR, f"thumb_{uuid.uuid4().hex}.jpg")
                with open(p, "wb") as f:
                    f.write(r.content)
                return p
        except Exception:
            pass
    return None


async def _convert(vid: str, fmt: str, quality: str):
    global WORKING_VARIANT

    kr = await http.get(f"{API}/sanity/key", params={"id": vid})
    kr.raise_for_status()
    key = (kr.json() or {}).get("key") or ""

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


async def _download(url: str, ext: str, status: Message, sub: str) -> str:
    path = os.path.join(DL_DIR, uuid.uuid4().hex + ext)
    try:
        async with http.stream("GET", url) as r:
            r.raise_for_status()
            if "text/html" in r.headers.get("content-type", "").lower():
                raise Exception("Link expire ho gaya, dobara try kar")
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
                            await status.edit_text(
                                bar_text("⬇️ Downloading...", sub, done, total, speed))
                        except Exception:
                            pass
        if os.path.getsize(path) < 10_000:
            raise Exception("File adhoori aayi, dobara try kar")
    except BaseException:
        if os.path.exists(path):
            os.remove(path)
        raise
    return path


# ---------------- keyboards ----------------
def quality_kb(vid: str, fmt: str):
    labels, rows = QBTN[fmt], []
    icon = "🎬" if fmt == "mp4" else "🎵"
    for i in range(0, len(labels), 2):
        rows.append([InlineKeyboardButton(f"{icon} {t}",
                                          callback_data=f"dl:{vid}:{fmt}:{q}")
                     for t, q in labels[i:i + 2]])
    other = "mp3" if fmt == "mp4" else "mp4"
    label = "🎵 Audio" if other == "mp3" else "🎬 Video"
    rows.append([InlineKeyboardButton(label, callback_data=f"q:{vid}:{other}")])
    return InlineKeyboardMarkup(rows)


async def _caption(vid: str, fmt: str) -> str:
    title, _ = await get_title(vid)
    icon = "🎬" if fmt == "mp4" else "🎧"
    return f"{icon} **{title}**" if title else "Quality select kar 👇"


async def _show_menu(message: Message, vid: str, fmt: str):
    """Thumbnail photo + title caption + buttons."""
    cap = await _caption(vid, fmt)
    kb = quality_kb(vid, fmt)

    thumb = await get_thumb(vid, ("maxresdefault", "hqdefault"))
    if thumb:
        try:
            await message.reply_photo(thumb, caption=cap, reply_markup=kb)
            return
        except Exception:
            pass
        finally:
            if os.path.exists(thumb):
                os.remove(thumb)
    await message.reply_text(cap, reply_markup=kb)


# ---------------- commands ----------------
@Client.on_message(filters.command(["yt", "ytv", "video"]))
async def yt_video(client: Client, message: Message):
    vid = vid_from(_get_url(message))
    if not vid:
        return await message.reply_text("🔗 Link bhi saath mein bhejo:\n\n`/yt your_link`")
    await _show_menu(message, vid, "mp4")


@Client.on_message(filters.command(["song", "yta", "audio"]))
async def yt_audio(client: Client, message: Message):
    vid = vid_from(_get_url(message))
    if not vid:
        return await message.reply_text("🔗 Link bhi saath mein bhejo:\n\n`/song your_link`")
    await _show_menu(message, vid, "mp3")


@Client.on_message(filters.regex(r"(?i)^\s*(yt|song)\s*$"))
async def usage_hint(client: Client, message: Message):
    cmd = message.text.strip().lower()
    await message.reply_text(
        f"🔗 Link bhi saath mein bhejo:\n\n`/{cmd} your_link`")


# ---------------- callbacks ----------------
@Client.on_callback_query(filters.regex(r"^q:"), group=-10)
async def switch_menu(client: Client, cq: CallbackQuery):
    """Audio <-> Video menu switch."""
    await cq.answer()
    _, vid, fmt = cq.data.split(":")
    cap = await _caption(vid, fmt)
    kb = quality_kb(vid, fmt)
    try:
        if cq.message.photo:
            await cq.message.edit_caption(cap, reply_markup=kb)
        else:
            await cq.message.edit_text(cap, reply_markup=kb)
    except Exception as e:
        print(f"Menu switch error: {e}")
    cq.stop_propagation()


@Client.on_callback_query(filters.regex(r"^dl:"), group=-10)
async def do_download(client: Client, cb: CallbackQuery):
    _, vid, fmt, q = cb.data.split(":")
    await cb.answer("⏳ Downloading...")
    status = await cb.message.reply_text("⏳ Shuru kar raha hu...")

    path = thumb = None
    try:
        title, channel = await get_title(vid)

        async with LOCK:
            await status.edit_text("🔗 Link nikaal raha hu...")
            url, filename = await _convert(vid, fmt, q)

            name = title or filename
            sub = f"🎵 Track: {name[:100]}" if name else ""
            path = await _download(url, ".mp3" if fmt == "mp3" else ".mp4",
                                   status, sub)

        title = title or filename or "audio"
        mb = hsize(os.path.getsize(path))
        thumb = await get_thumb(vid)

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
                audio=path, title=title, performer=channel or None,
                thumb=thumb,
                caption=f"🎵 {title}\n🎚 {q}kbps | 💾 {mb}\n\n{WM}",
                progress=prog)
        else:
            await cb.message.reply_video(
                video=path, thumb=thumb,
                caption=f"🎬 {title}\n📺 {q}p | 💾 {mb}\n\n{WM}",
                supports_streaming=True,
                progress=prog)

        await status.delete()   # sirf progress message delete hota hai

    except Exception as e:
        await status.edit_text(f"❌ Error: `{str(e)[:300]}`")
    finally:
        if path and os.path.exists(path):
            os.remove(path)
        if thumb and os.path.exists(thumb):
            os.remove(thumb)

    cb.stop_propagation()
