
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

pending = set()
search_cache = {}
song_cache = {}

MAX_SIZE = 49 * 1024 * 1024


async def api_get(path, params=None):
    timeout = aiohttp.ClientTimeout(total=45)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(
            API + path,
            params=params
        ) as response:
            response.raise_for_status()
            return await response.json()


def get_results(data):
    if isinstance(data, list):
        return data

    if isinstance(data, dict):
        for key in ("results", "songs", "data"):
            if isinstance(data.get(key), list):
                return data[key]

    return []


def get_artist(song):
    for key in ("primaryArtists", "artists", "artist"):
        value = song.get(key)

        if isinstance(value, str):
            return value

        if isinstance(value, dict):
            names = value.get("primary", [])
            if isinstance(names, list):
                return ", ".join(
                    x.get("name", "")
                    for x in names if isinstance(x, dict)
                )

        if isinstance(value, list):
            return ", ".join(
                x.get("name", str(x))
                if isinstance(x, dict) else str(x)
                for x in value
            )

    return "Unknown Artist"


def get_qualities(song):
    urls = song.get("downloadUrl") or song.get("download_url") or []

    if isinstance(urls, dict):
        urls = list(urls.values())

    result = []

    if isinstance(urls, list):
        for item in urls:
            if not isinstance(item, dict):
                continue

            url = item.get("url") or item.get("link")
            quality = str(item.get("quality", ""))

            if url:
                result.append({
                    "url": url,
                    "quality": quality or "Audio"
                })

    # Remove duplicate qualities
    unique = []
    seen = set()

    for item in result:
        if item["url"] not in seen:
            seen.add(item["url"])
            unique.append(item)

    return unique


@FileStream.on_message(
    filters.private & filters.command("music")
)
async def music_command(client, message):

    args = message.text.split(maxsplit=1)
    user_id = message.from_user.id

    if len(args) > 1:
        await search_music(message, args[1].strip())
        return

    pending.add(user_id)

    await message.reply_text(
        "🎵 **JioSaavn Music Search**\n\n"
        "Send me the song name."
    )


@FileStream.on_message(
    filters.private & filters.text & ~filters.command
)
async def music_text(client, message):

    user_id = message.from_user.id

    if user_id not in pending:
        return

    pending.discard(user_id)

    await search_music(message, message.text.strip())


async def search_music(message, query):

    status = await message.reply_text(
        "🔎 Searching JioSaavn..."
    )

    try:
        data = await api_get(
            "/search/songs",
            {
                "query": query,
                "page": 0,
                "limit": 5
            }
        )

        if not data.get("success"):
            await status.edit_text("❌ Search failed.")
            return

        songs = get_results(data.get("data"))

        if not songs:
            await status.edit_text("❌ No songs found.")
            return

        user_id = message.from_user.id
        search_cache[user_id] = songs

        buttons = []

        for i, song in enumerate(songs[:5]):

            title = song.get("name", "Unknown")
            artist = get_artist(song)

            buttons.append([
                InlineKeyboardButton(
                    f"🎵 {title[:30]} - {artist[:20]}",
                    callback_data=f"ms:{user_id}:{i}"
                )
            ])

        await status.edit_text(
            f"🎧 **Results for:** `{query}`\n\n"
            "Select your song:",
            reply_markup=InlineKeyboardMarkup(buttons)
        )

    except Exception:
        logging.exception("Music search error")
        await status.edit_text(
            "❌ Unable to search songs. Try again later."
        )


@FileStream.on_callback_query(
    filters.regex(r"^ms:\d+:\d+$")
)
async def select_song(client, query):

    parts = query.data.split(":")
    owner = int(parts[1])
    index = int(parts[2])

    if query.from_user.id != owner:
        await query.answer(
            "This search belongs to another user.",
            show_alert=True
        )
        return

    songs = search_cache.get(owner, [])

    if index >= len(songs):
        await query.answer("Search expired.", show_alert=True)
        return

    song = songs[index]
    song_id = song.get("id")

    if not song_id:
        await query.answer("Song ID missing.", show_alert=True)
        return

    await query.answer("Fetching song qualities...")

    try:
        data = await api_get(
            f"/songs/{quote(str(song_id), safe='')}"
        )

        if not data.get("success"):
            await query.message.edit_text("❌ Song details unavailable.")
            return

        details = get_results(data.get("data"))

        if not details:
            await query.message.edit_text("❌ Song not found.")
            return

        selected = details[0]
        qualities = get_qualities(selected)

        if not qualities:
            await query.message.edit_text(
                "❌ No downloadable audio available."
            )
            return

        song_cache[owner] = selected

        buttons = []

        for i, item in enumerate(qualities[:3]):
            buttons.append([
                InlineKeyboardButton(
                    f"⬇️ {item['quality']}",
                    callback_data=f"mq:{owner}:{i}"
                )
            ])

        title = selected.get("name", "Unknown Song")

        await query.message.edit_text(
            f"🎵 **{title}**\n"
            f"👤 {get_artist(selected)}\n\n"
            "Select audio quality:",
            reply_markup=InlineKeyboardMarkup(buttons)
        )

    except Exception:
        logging.exception("Song details error")
        await query.message.edit_text(
            "❌ Could not fetch song details."
        )


@FileStream.on_callback_query(
    filters.regex(r"^mq:\d+:\d+$")
)
async def download_song(client, query):

    parts = query.data.split(":")
    owner = int(parts[1])
    index = int(parts[2])

    if query.from_user.id != owner:
        await query.answer(
            "This selection belongs to another user.",
            show_alert=True
        )
        return

    song = song_cache.get(owner)

    if not song:
        await query.answer("Song expired.", show_alert=True)
        return

    qualities = get_qualities(song)

    if index >= min(len(qualities), 3):
        await query.answer("Invalid quality.")
        return

    item = qualities[index]
    audio_url = item["url"]

    await query.answer("Downloading...")

    status = await query.message.edit_text(
        f"⬇️ Downloading {item['quality']}..."
    )

    file_path = None

    try:
        title = song.get("name", "Song")

        # Use the website's own download endpoint
        download_url = API + "/download"

        fd, file_path = tempfile.mkstemp(suffix=".mp3")
        os.close(fd)

        timeout = aiohttp.ClientTimeout(total=300)

        async with aiohttp.ClientSession(
            timeout=timeout
        ) as session:

            async with session.get(
                download_url,
                params={
                    "url": audio_url,
                    "name": title
                }
            ) as response:

                response.raise_for_status()

                total = 0

                with open(file_path, "wb") as f:

                    async for chunk in response.content.iter_chunked(65536):

                        total += len(chunk)

                        if total > MAX_SIZE:
                            raise ValueError(
                                "Audio exceeds Telegram upload limit"
                            )

                        f.write(chunk)

        if total == 0:
            raise ValueError("Empty audio file")

        await status.edit_text(
            "📤 Uploading audio to Telegram..."
        )

        await query.message.reply_audio(
            audio=file_path,
            title=title,
            performer=get_artist(song),
            duration=int(song.get("duration") or 0),
            caption=f"🎵 {title}\nQuality: {item['quality']}"
        )

        await status.delete()

    except Exception:
        logging.exception("Music download error")

        try:
            await status.edit_text(
                "❌ Download failed. Please try another quality."
            )
        except Exception:
            pass

    finally:
        if file_path and os.path.exists(file_path):
            os.remove(file_path)
