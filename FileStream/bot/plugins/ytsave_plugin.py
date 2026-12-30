import os
import re
import uuid
import asyncio
import httpx
from pyrogram import Client, filters
from pyrogram.types import Message
from playwright.async_api import async_playwright

SITE = "https://app.ytsave.to/en4/"
DL_DIR = "downloads"
os.makedirs(DL_DIR, exist_ok=True)

YT_REGEX = re.compile(r"(https?://)?(www\.|m\.)?(youtube\.com|youtu\.be)/\S+")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

LINK_HINTS = ("googlevideo.com", ".mp4", ".mp3", ".m4a", "download", "dl=", "token=")


def _pick_best(links, mode):
    """Site pe mile links me se best choose karo."""
    def score(l):
        t = (l["text"] + " " + l["href"]).lower()
        s = 0
        if mode == "audio":
            if "mp3" in t: s += 10
            if "audio" in t or "m4a" in t: s += 6
            if "mp4" in t or "video" in t: s -= 5
        else:
            if "mp4" in t: s += 5
            if "720" in t: s += 10
            elif "480" in t: s += 7
            elif "360" in t: s += 5
            if "mp3" in t or "audio" in t: s -= 10
        return s

    good = [l for l in links
            if l["href"].startswith("http")
            and any(h in l["href"].lower() for h in LINK_HINTS)
            and "ytsave.to/en" not in l["href"]]
    if not good:
        return None
    return max(good, key=score)["href"]


async def ytsave_fetch(yt_url: str, mode: str):
    """
    Returns ("url", direct_link) ya ("file", local_path)
    Fail hone pe Exception, saath me screenshot path.
    """
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox"])
        context = await browser.new_context(user_agent=UA, accept_downloads=True)
        page = await context.new_page()

        # Ad popups / new tabs band karo
        async def _kill_popup(pg):
            if pg != page:
                try:
                    await pg.close()
                except Exception:
                    pass
        context.on("page", lambda pg: asyncio.ensure_future(_kill_popup(pg)))

        try:
            await page.goto(SITE, wait_until="domcontentloaded", timeout=60000)

            # Input box me link daalo
            inp = page.locator(
                "input[type='url'], input[type='text'], input[type='search'], "
                "input[name*='url' i], input[id*='url' i]"
            ).first
            await inp.wait_for(timeout=20000)
            await inp.fill(yt_url)
            await inp.press("Enter")

            # Submit button bhi try karo (agar Enter se kaam na ho)
            try:
                btn = page.locator(
                    "button[type='submit'], button:has-text('Download'), "
                    "button:has-text('Start'), button:has-text('Convert')"
                ).first
                if await btn.is_visible(timeout=3000):
                    await btn.click()
            except Exception:
                pass

            # 60 sec tak download links ka wait karo
            for _ in range(60):
                await asyncio.sleep(1)
                links = await page.evaluate(
                    """() => Array.from(document.querySelectorAll('a[href]'))
                         .map(a => ({href: a.href, text: (a.innerText || '').trim()}))"""
                )
                best = _pick_best(links, mode)
                if best:
                    return ("url", best)

                # Kuch sites pe pehle "Convert/Download" button dabana padta hai
                word = "MP3" if mode == "audio" else "MP4"
                cand = page.locator(
                    f"button:has-text('{word}'), a:has-text('{word}'), "
                    "button:has-text('Download'):visible"
                )
                if await cand.count() > 0:
                    try:
                        async with page.expect_download(timeout=8000) as dl_info:
                            await cand.first.click()
                        dl = await dl_info.value
                        ext = ".mp3" if mode == "audio" else ".mp4"
                        path = os.path.join(DL_DIR, f"{uuid.uuid4().hex}{ext}")
                        await dl.save_as(path)
                        return ("file", path)
                    except Exception:
                        pass  # Download trigger nahi hua, loop chalta rahega

            raise Exception("Site se download link nahi mila (timeout)")

        except Exception as e:
            shot = os.path.join(DL_DIR, f"debug_{uuid.uuid4().hex}.png")
            try:
                await page.screenshot(path=shot, full_page=True)
            except Exception:
                shot = None
            e.screenshot = shot
            raise
        finally:
            await browser.close()


async def _download_file(url: str, mode: str) -> str:
    ext = ".mp3" if mode == "audio" else ".mp4"
    path = os.path.join(DL_DIR, f"{uuid.uuid4().hex}{ext}")
    headers = {"User-Agent": UA, "Referer": SITE}
    async with httpx.AsyncClient(headers=headers, follow_redirects=True, timeout=None) as c:
        async with c.stream("GET", url) as r:
            r.raise_for_status()
            with open(path, "wb") as f:
                async for chunk in r.aiter_bytes(1024 * 512):
                    f.write(chunk)
    return path


def _get_url(message: Message):
    if len(message.command) > 1:
        return message.command[1]
    if message.reply_to_message and message.reply_to_message.text:
        m = YT_REGEX.search(message.reply_to_message.text)
        if m:
            return m.group(0)
    return None


async def _handle(message: Message, mode: str):
    url = _get_url(message)
    if not url or not YT_REGEX.match(url):
        cmd = "song" if mode == "audio" else "yt"
        return await message.reply_text(f"❌ Usage: `/{cmd} <youtube link>`")

    status = await message.reply_text("⏳ ytsave.to se link nikaal raha hu...")
    path = None
    try:
        kind, val = await ytsave_fetch(url, mode)
        if kind == "url":
            await status.edit_text("⬇️ Downloading...")
            path = await _download_file(val, mode)
        else:
            path = val

        await status.edit_text("📤 Uploading...")
        if mode == "audio":
            await message.reply_audio(audio=path, caption="🎵 via ytsave.to")
        else:
            await message.reply_video(video=path, caption="🎬 via ytsave.to",
                                      supports_streaming=True)
        await status.delete()

    except Exception as e:
        await status.edit_text(f"❌ Error: `{e}`")
        shot = getattr(e, "screenshot", None)
        if shot and os.path.exists(shot):
            await message.reply_photo(shot, caption="🐞 Debug screenshot (site pe kya dikha)")
            os.remove(shot)
    finally:
        if path and os.path.exists(path):
            os.remove(path)


@Client.on_message(filters.command(["yt", "ytv", "video"]))
async def yt_video(client: Client, message: Message):
    await _handle(message, "video")


@Client.on_message(filters.command(["song", "yta", "audio"]))
async def yt_audio(client: Client, message: Message):
    await _handle(message, "audio")
