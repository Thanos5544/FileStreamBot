
import os
import re
import uuid
import asyncio
import httpx
from pyrogram import Client, filters
from pyrogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton

DL_DIR = "downloads"
os.makedirs(DL_DIR, exist_ok=True)

API = "https://cnv.cx/v2"
ORIGIN = "https://iframe.y2meta-uk.com"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36"
)

BASE_HEADERS = {
    "User-Agent": UA,
    "Origin": ORIGIN,
    "Referer": ORIGIN + "/"
}

VID_RE = re.compile(
    r"(?:v=|/shorts/|youtu\.be/|/embed/|/live/)"
    r"([A-Za-z0-9_-]{11})"
)

LOCK = asyncio.Semaphore(1)

http = httpx.AsyncClient(
    headers=BASE_HEADERS,
    follow_redirects=True,
    timeout=httpx.Timeout(30, read=600)
)

QBTN = {
    "mp4": [
        ("1080p", "1080"),
        ("720p", "720"),
        ("360p", "360"),
        ("144p", "144")
    ],
    "mp3": [
        ("320kbps", "320"),
        ("128kbps", "128")
    ]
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

    if message.reply_to_message:
        return (
            message.reply_to_message.text
            or message.reply_to_message.caption
        )

    return None


async def get_title(vid: str):
    try:
        r = await http.get(
            "https://www.youtube.com/oembed",
            params={
                "url": f"https://www.youtube.com/watch?v={vid}",
                "format": "json"
            }
        )

        r.raise_for_status()
        j = r.json()

        return (
            j.get("title", ""),
            j.get("author_name", "")
        )

    except Exception:
        return "", ""


async def _convert(vid: str, fmt: str, quality: str):
    """
    Use only with an authorized converter API.
    """
    kr = await http.get(
        f"{API}/sanity/key",
        params={"id": vid}
    )
    kr.raise_for_status()

    key = (kr.json() or {}).get("key") or ""

    if not key:
        raise Exception("Converter API key nahi mili.")

    payload = {
        "link": f"https://youtu.be/{vid}",
        "format": fmt,
        "videoQuality": quality if fmt == "mp4" else "720",
        "audioBitrate": quality if fmt == "mp3" else "320",
        "filenameStyle": "pretty",
        "vCodec": "h264",
        "key": key
    }

    r = await http.post(
        f"{API}/converter",
        data=payload
    )
    r.raise_for_status()

    j = r.json()

    if not j.get("url"):
        raise Exception(
            f"Converter error: {str(j)[:300]}"
        )

    return (
        j["url"],
        j.get("filename") or ""
    )


async def _download(url: str, ext: str) -> str:
    path = os.path.join(
        DL_DIR,
        uuid.uuid4().hex + ext
    )

    try:
        async with http.stream("GET", url) as r:
            r.raise_for_status()

            content_type = r.headers.get(
                "content-type", ""
            ).lower()

            if "text/html" in content_type:
                raise Exception(
                    "Download URL valid nahi hai."
                )

            with open(path, "wb") as f:
                async for chunk in r.aiter_bytes(
                    256 * 1024
                ):
                    f.write(chunk)

        if os.path.getsize(path) < 10000:
            raise Exception("File incomplete hai.")

        return path

    except Exception:
        if os.path.exists(path):
            os.remove(path)
        raise


async def fix_video(path: str) -> str:
    """
    MP4 ko streaming-friendly banata hai.
    Original video/audio streams copy karta hai.
    """

    fixed = path.rsplit(".", 1)[0] + "_fixed.mp4"

    process = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-y",
        "-i", path,
        "-map", "0:v:0",
        "-map", "0:a?",
        "-c", "copy",
        "-movflags", "+faststart",
        "-f", "mp4",
        fixed,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE
    )

    _, stderr = await process.communicate()

    if (
        process.returncode != 0
        or not os.path.exists(fixed)
        or os.path.getsize(fixed) < 10000
    ):
        if os.path.exists(fixed):
            os.remove(fixed)

        error = stderr.decode(
            errors="ignore"
        )[-500:]

        raise Exception(
            f"FFmpeg processing failed: {error}"
        )

    os.replace(fixed, path)

    return path


def quality_kb(vid: str, fmt: str):
    labels = QBTN[fmt]
    rows = []

    for i in range(0, len(labels), 2):
        rows.append([
            InlineKeyboardButton(
                t,
                callback_data=f"dl:{vid}:{fmt}:{q}"
            )
            for t, q in labels[i:i + 2]
        ])

    return InlineKeyboardMarkup(rows)


async def _ask(message: Message, fmt: str):
    vid = vid_from(_get_url(message))

    if not vid:
        cmd = "song" if fmt == "mp3" else "yt"

        await message.reply_text(
            f"❌ Usage: `/{cmd} <youtube link>`"
        )
        return

    title, channel = await get_title(vid)

    if title:
        txt = (
            f"🎬 **{title}**\n"
            f"👤 {channel}\n\n"
            f"Quality select kar 👇"
        )
    else:
        txt = "Quality select kar 👇"

    await message.reply_text(
        txt,
        reply_markup=quality_kb(vid, fmt)
    )


@Client.on_message(
    filters.command(["yt", "ytv", "video"])
)
async def yt_video(client: Client, message: Message):
    await _ask(message, "mp4")


@Client.on_message(
    filters.command(["song", "yta", "audio"])
)
async def yt_audio(client: Client, message: Message):
    await _ask(message, "mp3")


@Client.on_callback_query(
    filters.regex(r"^dl:")
)
async def do_download(
    client: Client,
    cb: CallbackQuery
):
    _, vid, fmt, q = cb.data.split(":")

    await cb.answer()

    if fmt not in ("mp4", "mp3"):
        return

    status = await cb.message.reply_text(
        "⏳ Starting..."
    )

    path = None

    try:
        async with LOCK:

            await status.edit_text(
                "🔗 Download link mil raha hai..."
            )

            url, filename = await _convert(
                vid, fmt, q
            )

            await status.edit_text(
                "⬇️ Downloading..."
            )

            path = await _download(
                url,
                ".mp3" if fmt == "mp3" else ".mp4"
            )

            if fmt == "mp4":
                await status.edit_text(
                    "🔧 Video processing..."
                )

                path = await fix_video(path)

        title, channel = await get_title(vid)

        await status.edit_text(
            "📤 Telegram par upload ho raha hai..."
        )

        if fmt == "mp3":
            await cb.message.reply_audio(
                audio=path,
                title=title or filename or "audio",
                performer=channel or None,
                caption=f"🎵 {title}\n🎚 {q}kbps"
            )

        else:
            await cb.message.reply_video(
                video=path,
                caption=f"🎬 {title}\n📺 {q}p",
                supports_streaming=True
            )

        await status.delete()

    except Exception as e:
        try:
            await status.edit_text(
                f"❌ Error:\n`{str(e)[:700]}`"
            )
        except Exception:
            pass

    finally:
        if path and os.path.exists(path):
            os.remove(path)


async def close_http_client():
    if not http.is_closed:
        await http.aclose()
