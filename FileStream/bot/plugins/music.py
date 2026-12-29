
import os
import re
import logging
import tempfile
import aiohttp

from urllib.parse import quote
from pyrogram import filters
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from FileStream.bot import FileStream


API = "https://jiosaavn-music-player.vercel.app/api"

pending_users = set()
search_cache = {}
song_cache = {}

MAX_SIZE = 49 * 1024 * 1024
PAGE_SIZE = 10


# ---------------- API REQUEST ----------------

async def api_request(path, params=None):
    timeout = aiohttp.ClientTimeout(total=45)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(
            API + path,
            params=params
        ) as response:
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

            if isinstance(value, dict):
                result = get_results(value)
                if result:
                    return result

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

    preferred = [320, 160, 96]
    selected = []

    for bitrate in preferred:
        match = next(
            (q for q in qualities if q["bitrate"] == bitrate),
            None
        )

        if match:
            selected.append(match)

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


# ---------------- SEARCH PAGE ----------------

async def fetch_search_page(query, page):
    data = await api_request(
        "/search/songs",
        {
            "query": query,
            "page": page,
            "limit": PAGE_SIZE
        }
    )

    if not data.get("success"):
        raise ValueError("Search failed")

    return get_results(data.get("data"))


def make_search_keyboard(user_id, songs, page):
    buttons = []

    for index, song in enumerate(songs):
        title = song.get("name", "Unknown Song")
        artist = get_artist(song)

        label = f"🎵 {title[:28]} - {artist[:20]}"

        buttons.append([
            InlineKeyboardButton(
                label[:60],
                callback_data=f"ms:{user_id}:{index}"
            )
        ])

    navigation = []

    if page > 0:
        navigation.append(
            InlineKeyboardButton(
                "⬅️ Previous",
                callback_data=f"mp:{user_id}:{page - 1}"
            )
        )

    if len(songs) == PAGE_SIZE:
        navigation.append(
            InlineKeyboardButton(
                "Next ➡️",
                callback_data=f"mp:{user_id}:{page + 1}"
            )
        )

    if navigation:
        buttons.append(navigation)

    return InlineKeyboardMarkup(buttons)


async def show_search_page(message, user_id, search_query, page):
    songs = await fetch_search_page(search_query, page)

    if not songs:
        return False

    search_cache[user_id] = {
        "query": search_query,
        "page": page,
        "songs": songs
    }

    keyboard = make_search_keyboard(user_id, songs, page)

    await message.edit_text(
        f"🎧 **Search results:** `{search_query}`\n"
        f"📄 **Page:** {page + 1}\n"
        f"🎵 **Songs:** {len(songs)}\n\n"
        "Select your song:",
        reply_markup=keyboard
    )

    return True


# ---------------- MUSIC COMMAND ----------------

@FileStream.on_message(
    filters.private & filters.command("music")
)
async def music_command(client, message):
    user_id = message.from_user.id
    args = message.text.split(maxsplit=1)

    if len(args) > 1:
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

async def search_music(message, query):
    status = await message.reply_text(
        "🔎 Searching JioSaavn..."
    )

    try:
        user_id = message.from_user.id

        songs = await fetch_search_page(query, 0)

        if not songs:
            await status.edit_text(
                "❌ No songs found. Try another name."
            )
            return

        search_cache[user_id] = {
            "query": query,
            "page": 0,
            "songs": songs
        }

        keyboard = make_search_keyboard(user_id, songs, 0)

        await status.edit_text(
            f"🎧 **Search results:** `{query}`\n"
            f"📄 **Page:** 1\n"
            f"🎵 **Songs:** {len(songs)}\n\n"
            "Select your song:",
            reply_markup=keyboard
        )

    except Exception:
        logging.exception("Music search error")

        await status.edit_text(
            "❌ Unable to search songs. Please try again."
        )


# ---------------- NEXT / PREVIOUS PAGE ----------------

@FileStream.on_callback_query(
    filters.regex(r"^mp:\d+:\d+$")
)
async def music_pagination(client, query):
    _, owner, page = query.data.split(":")

    owner = int(owner)
    page = int(page)

    if query.from_user.id != owner:
        await query.answer(
            "This search belongs to another user.",
            show_alert=True
        )
        return

    cache = search_cache.get(owner)

    if not cache:
        await query.answer(
            "Search expired. Use /music again.",
            show_alert=True
        )
        return

    await query.answer("Loading songs...")

    try:
        success = await show_search_page(
            query.message,
            owner,
            cache["query"],
            page
        )

        if not success:
            await query.answer(
                "No more songs found.",
                show_alert=True
            )

    except Exception:
        logging.exception("Pagination error")

        await query.answer(
            "Unable to load this page.",
            show_alert=True
        )


# ---------------- SELECT SONG ----------------

@FileStream.on_callback_query(
    filters.regex(r"^ms:\d+:\d+$")
)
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

    cache = search_cache.get(owner)

    if not cache:
        await query.answer(
            "Search expired. Use /music again.",
            show_alert=True
        )
        return

    songs = cache["songs"]

    if index >= len(songs):
        await query.answer(
            "Song not found.",
            show_alert=True
        )
        return

    song = songs[index]
    song_id = song.get("id") or song.get("songId")

    if not song_id:
        await query.answer(
            "Song ID not found.",
            show_alert=True
        )
        return

    await query.answer("Fetching song details...")

    try:
        data = await api_request(
            f"/songs/{quote(str(song_id), safe='')}"
        )

        if not data.get("success"):
            await query.message.edit_text(
                "❌ Song details unavailable."
            )
            return

        details = get_results(data.get("data"))

        if not details:
            await query.message.edit_text(
                "❌ Song not found."
            )
            return

        selected_song = details[0]
        qualities = get_qualities(selected_song)

        if not qualities:
            await query.message.edit_text(
                "❌ No downloadable qualities available."
            )
            return

        song_cache[owner] = selected_song

        buttons = []

        for i, item in enumerate(qualities):
            buttons.append([
                InlineKeyboardButton(
                    f"⬇️ {item['quality']}",
                    callback_data=f"mq:{owner}:{i}"
                )
            ])

        title = selected_song.get("name", "Unknown Song")

        await query.message.edit_text(
            f"🎵 **{title}**\n"
            f"👤 {get_artist(selected_song)}\n\n"
            "Choose audio quality:",
            reply_markup=InlineKeyboardMarkup(buttons)
        )

    except Exception:
        logging.exception("Song details error")

        await query.message.edit_text(
            "❌ Could not fetch song details."
        )


# ---------------- DOWNLOAD AUDIO ----------------

@FileStream.on_callback_query(
    filters.regex(r"^mq:\d+:\d+$")
)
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

    song = song_cache.get(owner)

    if not song:
        await query.answer(
            "Song expired. Search again.",
            show_alert=True
        )
        return

    qualities = get_qualities(song)

    if index >= len(qualities):
        await query.answer(
            "Invalid quality.",
            show_alert=True
        )
        return

    selected = qualities[index]
    audio_url = selected["url"]

    await query.answer("Downloading audio...")

    status = await query.message.edit_text(
        f"⬇️ Downloading **{selected['quality']}**..."
    )

    file_path = None

    try:
        title = song.get("name", "AudioTrack")

        fd, file_path = tempfile.mkstemp(suffix=".mp3")
        os.close(fd)

        timeout = aiohttp.ClientTimeout(total=300)

        async with aiohttp.ClientSession(
            timeout=timeout
        ) as session:

            async with session.get(
                API + "/download",
                params={
                    "url": audio_url,
                    "name": title
                }
            ) as response:

                response.raise_for_status()

                total = 0

                with open(file_path, "wb") as audio_file:
                    async for chunk in response.content.iter_chunked(65536):
                        total += len(chunk)

                        if total > MAX_SIZE:
                            raise ValueError(
                                "Audio exceeds Telegram upload limit."
                            )

                        audio_file.write(chunk)

        if total == 0:
            raise ValueError("Downloaded file is empty.")

        await status.edit_text(
            "📤 Uploading audio to Telegram..."
        )

        await query.message.reply_audio(
            audio=file_path,
            title=title,
            performer=get_artist(song),
            duration=int(song.get("duration") or 0),
            caption=(
                f"🎵 **{title}**\n"
                f"👤 {get_artist(song)}\n"
                f"🎧 Quality: {selected['quality']}"
            )
        )

        await status.delete()

    except Exception:
        logging.exception("Music download error")

        try:
            await status.edit_text(
                "❌ Download failed. Please try again."
            )
        except Exception:
            pass

    finally:
        if file_path and os.path.exists(file_path):
            try:
                os.remove(file_path)
            except OSError:
                pass
