import os
import re
import uuid
import shutil
import asyncio
import tempfile
import httpx
from pyrogram import Client, filters
from pyrogram.types import (Message, CallbackQuery,
                            InlineKeyboardMarkup, InlineKeyboardButton)
from playwright.async_api import async_playwright

SITE = "https://app.ytsave.to/en4/"
DL_DIR = "downloads"
os.makedirs(DL_DIR, exist_ok=True)

YT_REGEX = re.compile(r"(https?://)?(www\.|m\.|music\.)?(youtube\.com|youtu\.be)/\S+")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

MAX_MB = 1950           # Telegram bot upload limit ~2000 MB
PROCESS_TIMEOUT = 600   # "Needs processing" ke liye max wait (sec)
LOCK = asyncio.Semaphore(1)  # ek time pe ek browser
PENDING = {}  # key -> link aur formats (restart pe clear)

# Har Download button ka card text (quality, format, size) nikaalta hai
CARD_JS = """el => {
  let n = el;
  while (n.parentElement) {
    n = n.parentElement;
    if (/\\b(MP4|M4A|MP3|WEBM|OPUS)\\b/i.test(n.innerText)) return n.innerText;
  }
  return '';
}"""


def _size_mb(text):
    m = re.search(r"([\d.]+)\s*(KB|MB|GB)", text, re.I)
    if not m:
        return 0
    return float(m[1]) * {"KB": 1 / 1024, "MB": 1, "GB": 1024}[m[2].upper()]


def _label(text, mode):
    """Card text se button label, jaise '720p MP4 340 MB'. Galat/badi file pe None."""
    fmt = re.search(r"\b(MP4|M4A|MP3|WEBM|OPUS)\b", text, re.I)
    q = re.search(r"\b\d{3,4}p\d*" if mode == "v" else r"\b\d+\s*kbps", text, re.I)
    size = _size_mb(text)
    if not fmt or size > MAX_MB or (mode == "v" and (not q or fmt[1].upper() != "MP4")):
        return None
    parts = [q[0] if q else "", fmt[1].upper(), f"{size:.0f} MB" if size else ""]
    return " ".join(x for x in parts if x)


async def _open_site(context, yt_url):
    page = await context.new_page()
    await page.goto(SITE, wait_until="domcontentloaded", timeout=60000)
    inp = page.locator("input[type='url'], input[type='text'], input[type='search']").first
    await inp.fill(yt_url, timeout=20000)
    await inp.press("Enter")
    return page


async def _formats(page, mode):
    """Tab kholo aur {label: button} lautao."""
    name = "Video" if mode == "v" else "Audio"
    await page.get_by_text(re.compile(rf"^\s*{name}\s*\d+\s*$")).first.click(timeout=60000)
    await asyncio.sleep(2)
    buttons = page.locator("button:visible, a:visible").filter(
        has_text=re.compile(r"^\s*Download\s*$", re.I))
    await buttons.first.wait_for(timeout=20000)
    found = {}
    for i in range(await buttons.count()):
        label = _label(await buttons.nth(i).evaluate(CARD_JS), mode)
        if label:
            found.setdefault(label, buttons.nth(i))
    return found


async def get_menu(yt_url):
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox"])
        try:
            page = await _open_site(await browser.new_context(user_agent=UA), yt_url)
            menu = {}
            for mode in ("v", "a"):
                menu[mode] = list(await _formats(page, mode))[:8]
            return menu
        finally:
            await browser.close()


async def fetch(yt_url, mode, label, folder, status):
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox"])
        try:
            context = await browser.new_context(user_agent=UA, accept_downloads=True)
            downloads = []
            context.on("page", lambda pg: pg.on("download", downloads.append))
            page = await _open_site(context, yt_url)

            found = await _formats(page, mode)
            if label not in found:
                raise Exception("Ye quality ab site pe nahi mili, link dobara bhejo")
            downloads.clear()
            await found[label].click()
            await status.edit_text(f"⚙️ {label} process ho raha hai, ruko...")

            exts = (".mp4",) if mode == "v" else (".mp3", ".m4a", ".opus", ".webm")
            loop = asyncio.get_running_loop()
            end = loop.time() + PROCESS_TIMEOUT
            while loop.time() < end:
                for d in list(downloads):
                    name = os.path.basename(d.suggested_filename)
                    if name.lower().endswith(exts):
                        path = os.path.join(folder, name[-100:])
                        await d.save_as(path)
                        return path
                    downloads.remove(d)  # ad wali file ignore
                for pg in context.pages:
                    try:
                        links = await pg.eval_on_selector_all(
                            "a[href*='googlevideo.com']", "els => els.map(a => a.href)")
                    except Exception:
                        continue
                    if links:
                        return await _download_file(links[0], folder, exts[0])
                await asyncio.sleep(2)
            raise Exception("Processing ke baad download start nahi hua")
        except Exception:
            try:
                shot = os.path.join(folder, "debug.png")
                await context.pages[0].screenshot(path=shot)
            except Exception:
                pass
            raise
        finally:
            await browser.close()


async def _download_file(url: str, folder: str, ext: str) -> str:
    path = os.path.join(folder, "file" + ext)
    headers = {"User-Agent": UA, "Referer": SITE}
    async with httpx.AsyncClient(headers=headers, follow_redirects=True, timeout=60) as c:
        async with c.stream("GET", url) as r:
            r.raise_for_status()
            with open(path, "wb") as f:
                async for chunk in r.aiter_bytes(1024 * 512):
                    f.write(chunk)
    return path


def _get_url(message: Message):
    texts = [message.text or ""]
    if message.reply_to_message:
        r = message.reply_to_message
        texts.append(r.text or r.caption or "")
    for t in texts:
        m = YT_REGEX.search(t)
        if m:
            return m.group(0)
    return None


@Client.on_message(filters.command(["yt", "ytv", "video", "song", "yta", "audio"])
                   | (filters.private & filters.regex(YT_REGEX) & ~filters.regex(r"^/")))
async def yt_menu(client: Client, message: Message):
    url = _get_url(message)
    if not url:
        return await message.reply_text("❌ YouTube link bhejo")
    status = await message.reply_text("🔎 Qualities nikaal raha hu...")
    try:
        async with LOCK:
            menu = await get_menu(url)
        key = uuid.uuid4().hex[:10]
        PENDING[key] = {"url": url, "user": message.from_user.id, "menu": menu}
        rows = []
        for mode, icon in (("v", "🎬"), ("a", "🎵")):
            btns = [InlineKeyboardButton(f"{icon} {lbl}", callback_data=f"yts|{key}|{mode}|{i}")
                    for i, lbl in enumerate(menu[mode])]
            rows += [btns[i:i + 2] for i in range(0, len(btns), 2)]
        if not rows:
            raise Exception("Koi format nahi mila")
        await status.edit_text("👇 Quality chuno:", reply_markup=InlineKeyboardMarkup(rows))
    except Exception as e:
        await status.edit_text(f"❌ Error: `{str(e)[:500]}`")


@Client.on_callback_query(filters.regex(r"^yts\|"))
async def yt_pick(client: Client, query: CallbackQuery):
    _, key, mode, i = query.data.split("|")
    job = PENDING.get(key)
    if not job:
        return await query.answer("Purana button hai, link dobara bhejo", show_alert=True)
    if query.from_user.id != job["user"]:
        return await query.answer("Ye tumhara request nahi hai", show_alert=True)
    PENDING.pop(key)  # double click se bachao
    await query.answer()

    status = query.message
    label = job["menu"][mode][int(i)]
    await status.edit_text("⏳ Queue mein...")
    folder = tempfile.mkdtemp(dir=DL_DIR)
    try:
        async with LOCK:
            path = await fetch(job["url"], mode, label, folder, status)
        await status.edit_text("📤 Uploading...")
        title = os.path.splitext(os.path.basename(path))[0]
        if mode == "a":
            await status.reply_audio(audio=path, caption=f"🎵 {title}")
        else:
            await status.reply_video(video=path, caption=f"🎬 {title}", supports_streaming=True)
        await status.delete()
    except Exception as e:
        await status.edit_text(f"❌ Error: `{str(e)[:500]}`")
        shot = os.path.join(folder, "debug.png")
        if os.path.exists(shot):
            await status.reply_photo(shot, caption="🐞 Debug screenshot")
    finally:
        shutil.rmtree(folder, ignore_errors=True)
