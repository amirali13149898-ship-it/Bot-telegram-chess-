import logging
import os
import re
from urllib.parse import urlparse

import httpx
from telegram import Update
from telegram.error import BadRequest
from telegram.ext import ApplicationBuilder, ContextTypes, MessageHandler, filters

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("postimg-bot")

TOKEN = os.environ["BOT_TOKEN"]

URL_RE = re.compile(r"https?://(?:[\w-]+\.)?postimg\.(?:cc|org)/[^\s<>\"']+", re.I)
OG_RES = [
    re.compile(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)', re.I),
    re.compile(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']', re.I),
]
IMG_EXTS = (".jpg", ".jpeg", ".png", ".gif", ".webp")
MAX_BYTES = 45 * 1024 * 1024  # Telegram bot upload limit is 50MB
PHOTO_LIMIT = 10 * 1024 * 1024
MAX_LINKS_PER_MESSAGE = 5
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; PostimgBot/1.0)"}


def ext_of(url: str) -> str:
    path = urlparse(url).path.lower()
    for e in IMG_EXTS:
        if path.endswith(e):
            return e
    return ""


async def resolve_image_url(client: httpx.AsyncClient, url: str) -> str | None:
    """Direct image links are returned as is; page links are resolved via og:image."""
    if ext_of(url):
        return url
    r = await client.get(url)
    r.raise_for_status()
    for rx in OG_RES:
        m = rx.search(r.text)
        if m:
            return m.group(1).replace("&amp;", "&")
    return None


async def download(client: httpx.AsyncClient, url: str) -> tuple[bytes, str]:
    async with client.stream("GET", url) as r:
        r.raise_for_status()
        ctype = r.headers.get("content-type", "")
        if not ctype.startswith("image/"):
            raise ValueError("not an image")
        data = bytearray()
        async for chunk in r.aiter_bytes():
            data.extend(chunk)
            if len(data) > MAX_BYTES:
                raise ValueError("file too large")
    return bytes(data), ctype


def extract_urls(msg) -> list[str]:
    text = msg.text or msg.caption or ""
    urls = [u.rstrip(".,;:!?)»”") for u in URL_RE.findall(text)]
    for ent in list(msg.entities or []) + list(msg.caption_entities or []):
        if ent.type == "text_link" and ent.url and URL_RE.match(ent.url):
            urls.append(ent.url)
    seen, out = set(), []
    for u in urls:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out[:MAX_LINKS_PER_MESSAGE]


async def handle(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if not msg:
        return
    urls = extract_urls(msg)
    if not urls:
        return

    async with httpx.AsyncClient(
        headers=HEADERS, follow_redirects=True, timeout=httpx.Timeout(30.0)
    ) as client:
        for url in urls:
            try:
                img_url = await resolve_image_url(client, url)
                if not img_url:
                    log.warning("no image found for %s", url)
                    continue
                data, ctype = await download(client, img_url)
                ext = ext_of(img_url) or "." + ctype.split("/")[-1].split(";")[0]
                name = "image" + ext

                if ext == ".gif":
                    await msg.reply_animation(animation=(name, data))
                elif ext == ".webp" or len(data) > PHOTO_LIMIT:
                    await msg.reply_document(document=(name, data))
                else:
                    try:
                        await msg.reply_photo(photo=data)
                    except BadRequest:
                        # e.g. extreme dimensions: send as a file instead
                        await msg.reply_document(document=(name, data))
            except Exception as e:  # keep the bot alive on any single failure
                log.warning("failed for %s: %s", url, e)


def main():
    app = ApplicationBuilder().token(TOKEN).build()
    app.add_handler(MessageHandler((filters.TEXT | filters.CAPTION) & ~filters.COMMAND, handle))
    log.info("bot started")
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
