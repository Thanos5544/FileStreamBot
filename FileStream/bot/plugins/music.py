import os
import re
import time
import logging
import tempfile
import aiohttp
import functools

from urllib.parse import quote
from pyrogram import filters
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from FileStream.bot import FileStream


API = "https://jiosaavn-music-player.vercel.app/api"

pending_users = set()
search_cache = {}
query_cache = {}
song_cache = {}

PER_PAGE = 10
MAX_RESULTS = 30
MAX_SIZE = 49 * 1024 * 1024


# Bot ke doosre callback handlers tak music ke buttons na pahunche
def stop_after(func):
    @functools.wraps(func)
    async def wrapper(client, query):
        try:
            await func(client, query)
        finally:
            query.stop_propagation()
    return wrapper


# ---------------- API REQUEST ----------------

async def api_request(path, params=None):
    timeout = aiohttp.ClientTimeout(total=45)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(API + path, params=params) as response:
            response.raise_for_status()
            return await response.json()


# ---------------- DATA HELPERS ----------------

def get_results(data):
    if isinstance(data, list):
        return data

    if isinstance(data, dict):
        for key in ("results", "songs", "data"):
            value = data.get(key)
            if isinstance(value, list):
                return value

    return []


def get_artist(song):
    for key in ("primaryArtists", "artists", "artist"):
        value = song.get(key)

        if isinstance(value, str):
            return value

        if isinstance(value, list):
            names = [
                x.get("name", "") if isinstance(x, dict) else str(x)
                for x in value
            ]
            return ", ".join(filter(None, names))

        if isinstance(value, dict):
            primary = value.get("primary", [])
            if isinstance(primary, list):
                return ", ".join(
                    x.get("name", "")
                    for x in primary
                    if isinstance(x, dict)
                )

    return "Unknown Artist"


def get_qualities(song):
    urls = song.get("downloadUrl") or song.get("download_url") or []

    if isinstance(urls, dict):
        urls = list(urls.values())

    qualities = []
    seen = set()

    if isinstance(urls, list):
        for item in urls:
            if not isinstance(item, dict):
                continue

            url = item.get("url") or item.get("link")
            quality = str(item.get("quality", "Audio"))

            if not url or url in seen:
                continue

            seen.add(url)

            match = re.search(r"\d+", quality)
            bitrate = int(match.group()) if match else 0

            qualities.append({
                "url": url,
                "quality": quality,
                "bitrate": bitrate
            })

    # Prefer 320, 160 and 96 when available.
    selected = []

    for bitrate in (320, 160, 96):
        match = next(
            (q for q in qualities if q["bitrate"] == bitrate),
            None
        )
        if match:
            selected.append(match)

    # If preferred qualities aren't available, use the best available.
    if len(selected) < 3:
        for item in sorted(
            qualities,
            key=lambda x: x["bitrate"],
            reverse=True
        ):
            if item not in selected:
                selected.append(item)

            if len(selected) >= 3:
                break

    return selected[:3]


# ---------------- PROGRESS ----------------

def fmt_size(n):
    if n < 1024 * 1024:
        return f"{n / 1024:.2f} KB"
    return f"{n / (1024 * 1024):.2f} MB"


def fmt_time(sec):
    m, s = divmod(int(sec), 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}h {m}m {s}s"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


async def show_progress(current, total, status, header, title, state):
    now = time.monotonic()
    if now - state["last"] < 3 and current != total:
        return
    state["last"] = now

    speed = current / max(now - state["start"], 0.001)
    text = f"{header}\n🎵 Track: {title}\n"

    if total:
        percent = min(current * 100 / total, 100)
        filled = int(percent * 12 / 100)
        bar = "▰" * filled + "▱" * (12 - filled)
        eta = fmt_time(max(total - current, 0) / speed) if speed else "--"
        text += (
            f"[{bar}] {percent:.1f}%\n"
            f"📦 Progress: {fmt_size(current)} / {fmt_size(total)}\n"
            f"🚀 Speed: {fmt_size(speed)}/s | ⏳ ETA: {eta}"
        )
    else:
        text += (
            f"📦 Progress: {fmt_size(current)}\n"
            f"🚀 Speed: {fmt_size(speed)}/s"
        )

    try:
        await status.edit_text(text)
    except Exception:
        pass


# ---------------- MUSIC COMMAND ----------------

@FileStream.on_message(filters.private & filters.command("music"))
async def music_command(client, message):
    user_id = message.from_user.id
    args = message.text.split(maxsplit=1)

    if len(args) > 1:
        pending_users.discard(user_id)
        await search_music(message, args[1].strip())
        return

    pending_users.add(user_id)

    await message.reply_text(
        "🎵 **JioSaavn Music Player**\n\n"
        "Send me the song name to search."
    )


# ---------------- SONG NAME HANDLER ----------------

@FileStream.on_message(
    filters.private & filters.text & ~filters.regex(r"^/")
)
async def music_text_handler(client, message):
    user_id = message.from_user.id

    if user_id not in pending_users:
        return

    pending_users.discard(user_id)

    query = message.text.strip()

    if query:
        await search_music(message, query)


# ---------------- SEARCH SONGS ----------------

async def fetch_all_songs(query):
    songs, seen = [], set()
    page = 0
    empty = 0

    while len(songs) < MAX_RESULTS and empty < 2:
        try:
            data = await api_request(
                "/search/songs",
                {"query": query, "page": page, "limit": 40}
            )
        except Exception:
            if songs:
                break
            raise

        if not data.get("success"):
            break

        added = 0
        for song in get_results(data.get("data")):
            song_id = song.get("id") or song.get("songId")
            if song_id and song_id not in seen:
                seen.add(song_id)
                songs.append(song)
                added += 1

        empty = 0 if added else empty + 1
        page += 1

    return songs[:MAX_RESULTS]


def build_page(user_id, msg_id, page):
    songs = search_cache[(user_id, msg_id)]
    pages = (len(songs) - 1) // PER_PAGE + 1
    page = max(0, min(page, pages - 1))
    start = page * PER_PAGE

    buttons = []

    for index in range(start, min(start + PER_PAGE, len(songs))):
        song = songs[index]
        title = song.get("name", "Unknown Song")

        buttons.append([
            InlineKeyboardButton(
                f"🎵 {title[:30]} - {get_artist(song)[:20]}",
                callback_data=f"ms:{user_id}:{index}"
            )
        ])

    nav = []

    if page > 0:
        nav.append(InlineKeyboardButton(
            "⬅️ Prev", callback_data=f"mp:{user_id}:{page - 1}"
        ))

    nav.append(InlineKeyboardButton(
        f"{page + 1}/{pages}", callback_data="mnoop"
    ))

    if page < pages - 1:
        nav.append(InlineKeyboardButton(
            "Next ➡️", callback_data=f"mp:{user_id}:{page + 1}"
        ))

    buttons.append(nav)

    text = (
        f"🎧 **Search results:** `{query_cache[(user_id, msg_id)]}`\n"
        f"Total: {len(songs)}\n\n"
        "Select your song:"
    )
    return text, InlineKeyboardMarkup(buttons)


async def search_music(message, query):
    status = await message.reply_text("🔎 Searching JioSaavn...")

    try:
        songs = await fetch_all_songs(query)

        if not songs:
            await status.edit_text("❌ No songs found. Try another name.")
            return

        user_id = message.from_user.id
        search_cache[(user_id, status.id)] = songs
        query_cache[(user_id, status.id)] = query

        text, markup = build_page(user_id, status.id, 0)
        await status.edit_text(text, reply_markup=markup)

    except Exception:
        logging.exception("Music search error")
        await status.edit_text("❌ Unable to search songs. Please try again.")


# ---------------- PAGE BUTTONS ----------------

@FileStream.on_callback_query(filters.regex(r"^mp:\d+:\d+$"), group=-1)
@stop_after
async def change_page(client, query):
    _, owner, page = query.data.split(":")
    owner, page = int(owner), int(page)

    if query.from_user.id != owner:
        await query.answer(
            "This search belongs to another user.",
            show_alert=True
        )
        return

    if (owner, query.message.id) not in search_cache:
        await query.answer(
            "Search expired. Use /music again.",
            show_alert=True
        )
        return

    await query.answer()
    text, markup = build_page(owner, query.message.id, page)
    await query.message.edit_text(text, reply_markup=markup)


@FileStream.on_callback_query(filters.regex(r"^mnoop$"), group=-1)
@stop_after
async def page_count_button(client, query):
    await query.answer()


# ---------------- SELECT SONG ----------------

@FileStream.on_callback_query(filters.regex(r"^ms:\d+:\d+$"), group=-1)
@stop_after
async def select_music(client, query):
    _, owner, index = query.data.split(":")
    owner = int(owner)
    index = int(index)

    if query.from_user.id != owner:
        await query.answer(
            "This search belongs to another user.",
            show_alert=True
        )
        return

    songs = search_cache.get((owner, query.message.id))

    if not songs or index >= len(songs):
        await query.answer(
            "Search expired. Use /music again.",
            show_alert=True
        )
        return

    song = songs[index]
    song_id = song.get("id") or song.get("songId")

    if not song_id:
        await query.answer("Song ID not found.", show_alert=True)
        return

    await query.answer("Fetching song details...")

    try:
        data = await api_request(
            f"/songs/{quote(str(song_id), safe='')}"
        )

        if not data.get("success"):
            await query.message.reply_text("❌ Song details unavailable.")
            return

        details = get_results(data.get("data"))

        if not details:
            await query.message.reply_text("❌ Song not found.")
            return

        selected_song = details[0]
        qualities = get_qualities(selected_song)

        if not qualities:
            await query.message.reply_text(
                "❌ No downloadable qualities available."
            )
            return

        buttons = []

        for i, item in enumerate(qualities):
            buttons.append([
                InlineKeyboardButton(
                    f"⬇️ {item['quality']}",
                    callback_data=f"mq:{owner}:{i}"
                )
            ])

        title = selected_song.get("name", "Unknown Song")

        sent = await query.message.reply_text(
            f"🎵 **{title}**\n"
            f"👤 {get_artist(selected_song)}\n\n"
            "Choose audio quality:",
            reply_markup=InlineKeyboardMarkup(buttons)
        )
        song_cache[(owner, sent.id)] = selected_song

    except Exception:
        logging.exception("Song details error")
        await query.message.reply_text("❌ Could not fetch song details.")


# ---------------- DOWNLOAD AUDIO ----------------

@FileStream.on_callback_query(filters.regex(r"^mq:\d+:\d+$"), group=-1)
@stop_after
async def download_music(client, query):
    _, owner, index = query.data.split(":")
    owner = int(owner)
    index = int(index)

    if query.from_user.id != owner:
        await query.answer(
            "This selection belongs to another user.",
            show_alert=True
        )
        return

    song = song_cache.get((owner, query.message.id))

    if not song:
        await query.answer("Song expired. Search again.", show_alert=True)
        return

    qualities = get_qualities(song)

    if index >= len(qualities):
        await query.answer("Invalid quality.")
        return

    selected = qualities[index]
    audio_url = selected["url"]

    await query.answer("Downloading audio...")

    status = await query.message.reply_text(
        f"⬇️ Downloading **{selected['quality']}**..."
    )

    file_path = None

    try:
        title = song.get("name", "AudioTrack")

        fd, file_path = tempfile.mkstemp(suffix=".mp3")
        os.close(fd)

        timeout = aiohttp.ClientTimeout(total=300)

        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                API + "/download",
                params={"url": audio_url, "name": title}
            ) as response:

                response.raise_for_status()

                total = 0
                size = response.content_length or 0
                state = {"start": time.monotonic(), "last": 0}

                with open(file_path, "wb") as audio_file:
                    async for chunk in response.content.iter_chunked(65536):
                        total += len(chunk)

                        if total > MAX_SIZE:
                            raise ValueError(
                                "Audio exceeds Telegram upload limit."
                            )

                        audio_file.write(chunk)

                        await show_progress(
                            total, size, status,
                            "⬇️ Downloading Audio...", title, state
                        )

        if total == 0:
            raise ValueError("Downloaded file is empty.")

        await status.edit_text("📤 Uploading audio to Telegram...")

        await query.message.reply_audio(
            audio=file_path,
            title=title,
            performer=get_artist(song),
            duration=int(song.get("duration") or 0),
            caption=(
                f"🎵 **{title}**\n"
                f"👤 {get_artist(song)}\n"
                f"🎧 Quality: {selected['quality']}\n"
                f"📦 Size: {fmt_size(os.path.getsize(file_path))}\n\n"
                "@Patrick_Botz"
            ),
            progress=show_progress,
            progress_args=(
                status, "⬆️ Uploading to Telegram...", title,
                {"start": time.monotonic(), "last": 0}
            )
        )

        await status.delete()

    except Exception:
        logging.exception("Music download error")

        try:
            await status.edit_text("❌ Download failed. Please try again.")
        except Exception:
            pass

    finally:
        if file_path and os.path.exists(file_path):
            try:
                os.remove(file_path)
            except OSError:
                pass
