import asyncio
import json
import os
import re
import shutil
import stat
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

from aiohttp import web
from telegram import Update
from telegram.ext import (
    Application, CommandHandler, ContextTypes, MessageHandler, filters
)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or "0")
PORT = int(os.getenv("PORT", "8080"))
DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
SITES_DIR = DATA_DIR / "sites"
META_FILE = DATA_DIR / "sites.json"

MAX_ZIP_BYTES = 19 * 1024 * 1024       # Telegram Bot API download limit safety margin
MAX_FILES = 300
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_TOTAL_BYTES = 80 * 1024 * 1024
MAX_COMPRESSION_RATIO = 200

pending_uploads = {}  # user_id -> downloaded zip path


def load_metadata():
    try:
        return json.loads(META_FILE.read_text("utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def save_metadata(data):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    temp = META_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
    temp.replace(META_FILE)


def make_slug(name):
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if not slug:
        raise ValueError("নাম থেকে বৈধ Website URL তৈরি করা যাচ্ছে না। ইংরেজি অক্ষর/সংখ্যা ব্যবহার করো।")
    return slug[:45]


def safe_extract(zip_path: Path, destination: Path):
    """Extract a static site while blocking traversal, symlinks and ZIP bombs."""
    destination.mkdir(parents=True, exist_ok=False)
    total_size = 0
    count = 0

    with zipfile.ZipFile(zip_path) as archive:
        infos = archive.infolist()
        if not infos:
            raise ValueError("ZIP ফাইলটি খালি।")

        for info in infos:
            if info.is_dir():
                continue
            count += 1
            if count > MAX_FILES:
                raise ValueError(f"একটি ZIP-এ সর্বোচ্চ {MAX_FILES}টি ফাইল রাখা যাবে।")
            if info.file_size > MAX_FILE_BYTES:
                raise ValueError(f"একটি ফাইলের সাইজ 20 MB-এর বেশি: {info.filename}")
            total_size += info.file_size
            if total_size > MAX_TOTAL_BYTES:
                raise ValueError("ZIP Extract করার মোট সাইজ 80 MB-এর বেশি।")
            if info.file_size and info.compress_size == 0:
                raise ValueError("ZIP ফাইলের compression তথ্য নিরাপদ নয়।")
            if info.compress_size and info.file_size / info.compress_size > MAX_COMPRESSION_RATIO:
                raise ValueError("ZIP-এ অস্বাভাবিক compression ratio পাওয়া গেছে।")

            raw_name = info.filename.replace("\\", "/")
            path = PurePosixPath(raw_name)
            if path.is_absolute() or not path.parts or any(p in ("", ".", "..") for p in path.parts):
                raise ValueError(f"নিরাপত্তার কারণে এই ZIP path গ্রহণ করা হয়নি: {info.filename}")
            if ":" in path.parts[0]:
                raise ValueError("ZIP-এ অবৈধ path পাওয়া গেছে।")

            # Reject symbolic links and other special file types.
            mode = (info.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(mode) or (mode and not (stat.S_ISREG(mode) or stat.S_ISDIR(mode))):
                raise ValueError(f"নিরাপত্তার কারণে special file গ্রহণ করা হয়নি: {info.filename}")

            target = destination.joinpath(*path.parts)
            resolved_parent = target.parent.resolve()
            if destination.resolve() not in (resolved_parent, *resolved_parent.parents):
                raise ValueError("ZIP path নিরাপদ নয়।")
            target.parent.mkdir(parents=True, exist_ok=True)

            with archive.open(info, "r") as source, target.open("wb") as output:
                shutil.copyfileobj(source, output, length=1024 * 1024)

    if not (destination / "index.html").is_file():
        raise ValueError("ZIP-এর মূল ফোল্ডারে index.html পাওয়া যায়নি। index.html-টি ZIP-এর root-এ রাখো।")


def get_base_url(request=None):
    domain = os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip()
    if domain:
        if not domain.startswith(("http://", "https://")):
            domain = "https://" + domain
        return domain.rstrip("/")
    if request is not None:
        return f"{request.scheme}://{request.host}"
    return f"http://localhost:{PORT}"


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "🌐 FS TEAM ZIP TO WEBSITE BOT\n\n"
        "তোমার HTML/CSS/JS Website ZIP আকারে এখানে পাঠাও।\n"
        "আমি Extract করে Website Name চাইব, তারপর Public Link তৈরি করব।\n\n"
        "📌 ZIP-এর root-এ index.html থাকতে হবে।\n"
        "📦 ZIP সর্বোচ্চ 19 MB।\n\n"
        "কমান্ড:\n"
        "/mysites — তোমার তৈরি Website\n"
        "/cancel — বর্তমান কাজ বাতিল"
    )
    await update.message.reply_text(text)


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    old = pending_uploads.pop(user_id, None)
    if old:
        old.unlink(missing_ok=True)
    await update.message.reply_text("বর্তমান কাজ বাতিল করা হয়েছে। নতুন ZIP পাঠাতে পারো।")


async def zip_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user_id = update.effective_user.id
    document = message.document

    if not document or not document.file_name.lower().endswith(".zip"):
        await message.reply_text("শুধু .zip ফাইল পাঠাও।")
        return
    if document.file_size and document.file_size > MAX_ZIP_BYTES:
        await message.reply_text("ZIP ফাইল সর্বোচ্চ 19 MB হতে পারবে।")
        return

    previous = pending_uploads.pop(user_id, None)
    if previous:
        previous.unlink(missing_ok=True)

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    temp_path = DATA_DIR / f"upload_{user_id}_{update.update_id}.zip"
    await message.reply_text("⏳ ZIP গ্রহণ করা হয়েছে। ফাইল ডাউনলোড করছি...")
    try:
        telegram_file = await context.bot.get_file(document.file_id)
        await telegram_file.download_to_drive(custom_path=str(temp_path))
        if temp_path.stat().st_size > MAX_ZIP_BYTES:
            temp_path.unlink(missing_ok=True)
            await message.reply_text("ZIP ফাইল 19 MB সীমা অতিক্রম করেছে।")
            return
        # Test ZIP integrity before asking for a name.
        with zipfile.ZipFile(temp_path) as zf:
            bad = zf.testzip()
            if bad:
                raise ValueError(f"ZIP-এর একটি ফাইল নষ্ট: {bad}")
        pending_uploads[user_id] = temp_path
        await message.reply_text("✅ ZIP প্রস্তুত!\nএখন Website-এর নাম পাঠাও। (ইংরেজি নাম দিলে URL সুন্দর হবে)")
    except Exception as exc:
        temp_path.unlink(missing_ok=True)
        await message.reply_text(f"❌ ZIP পড়তে সমস্যা হয়েছে: {exc}")


async def name_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    zip_path = pending_uploads.get(user_id)
    if not zip_path or not zip_path.exists():
        await update.message.reply_text("আগে একটি ZIP ফাইল পাঠাও।")
        return

    name = (update.message.text or "").strip()
    if not name or len(name) > 60:
        await update.message.reply_text("Website-এর নাম 1–60 অক্ষরের মধ্যে দাও।")
        return

    try:
        base_slug = make_slug(name)
        metadata = load_metadata()
        slug = base_slug
        suffix = 2
        while (SITES_DIR / slug).exists():
            slug = f"{base_slug}-{suffix}"
            suffix += 1

        SITES_DIR.mkdir(parents=True, exist_ok=True)
        temp_dir = SITES_DIR / f".tmp_{slug}_{user_id}"
        if temp_dir.exists():
            shutil.rmtree(temp_dir)
        try:
            safe_extract(zip_path, temp_dir)
            final_dir = SITES_DIR / slug
            temp_dir.replace(final_dir)
        except Exception:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise

        metadata[slug] = {
            "name": name,
            "owner_id": user_id,
            "created_at": __import__("datetime").datetime.now().isoformat(timespec="seconds")
        }
        save_metadata(metadata)
        url = f"{get_base_url()}/sites/{slug}/"
        await update.message.reply_text(
            "🎉 তোমার Website তৈরি হয়েছে!\n\n"
            f"🌐 নাম: {name}\n"
            f"🔗 Website Link:\n{url}\n\n"
            "লিংকটি ব্রাউজারে খুলে পরীক্ষা করো।"
        )
    except (ValueError, zipfile.BadZipFile, OSError) as exc:
        await update.message.reply_text(f"❌ Website তৈরি করা যায়নি:\n{exc}")
    except Exception:
        await update.message.reply_text("❌ অপ্রত্যাশিত সমস্যা হয়েছে। আবার চেষ্টা করো।")
    finally:
        pending_uploads.pop(user_id, None)
        zip_path.unlink(missing_ok=True)


async def mysites_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    metadata = load_metadata()
    rows = [
        f"• {item.get('name', slug)} — {get_base_url()}/sites/{slug}/"
        for slug, item in metadata.items() if item.get("owner_id") == user_id
    ]
    if not rows:
        await update.message.reply_text("তোমার তৈরি কোনো Website নেই।")
    else:
        await update.message.reply_text("🌐 তোমার Websites:\n\n" + "\n".join(rows))


async def delete_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not context.args:
        await update.message.reply_text("ব্যবহার: /delete website-name")
        return
    slug = context.args[0].lower()
    metadata = load_metadata()
    item = metadata.get(slug)
    if not item:
        await update.message.reply_text("এই Website পাওয়া যায়নি।")
        return
    if user_id != ADMIN_ID and item.get("owner_id") != user_id:
        await update.message.reply_text("এই Website মুছে ফেলার অনুমতি তোমার নেই।")
        return
    shutil.rmtree(SITES_DIR / slug, ignore_errors=True)
    metadata.pop(slug, None)
    save_metadata(metadata)
    await update.message.reply_text(f"✅ Website '{slug}' মুছে ফেলা হয়েছে।")


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not ADMIN_ID or update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("এই কমান্ড শুধু Admin-এর জন্য।")
        return
    metadata = load_metadata()
    users = {item.get("owner_id") for item in metadata.values()}
    await update.message.reply_text(
        f"📊 Hosting Stats\n\nUsers: {len(users)}\nWebsites: {len(metadata)}"
    )


async def website_handler(request: web.Request):
    slug = request.match_info["slug"]
    tail = request.match_info.get("tail", "")
    if not re.fullmatch(r"[a-z0-9-]{1,60}", slug):
        raise web.HTTPNotFound()

    root = (SITES_DIR / slug).resolve()
    if not root.is_dir():
        raise web.HTTPNotFound()

    # Decode and validate the requested relative path.
    relative = tail or ""
    parts = PurePosixPath(relative.replace("\\", "/")).parts
    if any(p in ("..", ".") for p in parts) or relative.startswith(("/", "\\")):
        raise web.HTTPForbidden()

    target = root.joinpath(*parts).resolve() if parts else root
    if root not in (target, *target.parents):
        raise web.HTTPForbidden()
    if target.is_dir():
        target = target / "index.html"
    if not target.is_file():
        raise web.HTTPNotFound()

    # Do not expose common secrets or hidden metadata files.
    if any(part.startswith(".") for part in target.relative_to(root).parts):
        raise web.HTTPNotFound()

    response = web.FileResponse(target)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Content-Security-Policy"] = "frame-ancestors 'self'"
    return response


async def health_handler(request):
    return web.Response(text="FS TEAM Hosting is online")


async def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable সেট করা হয়নি।")
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SITES_DIR.mkdir(parents=True, exist_ok=True)

    application = Application.builder().token(BOT_TOKEN).build()
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("cancel", cancel_command))
    application.add_handler(CommandHandler("mysites", mysites_command))
    application.add_handler(CommandHandler("delete", delete_command))
    application.add_handler(CommandHandler("stats", stats_command))
    application.add_handler(MessageHandler(filters.Document.ALL, zip_handler))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, name_handler))

    web_app = web.Application(client_max_size=1024 * 1024)
    web_app.router.add_get("/", health_handler)
    web_app.router.add_get("/health", health_handler)
    web_app.router.add_get("/sites/{slug}/{tail:.*}", website_handler)
    web_app.router.add_get("/sites/{slug}", website_handler)

    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()

    await application.initialize()
    await application.start()
    await application.updater.start_polling(drop_pending_updates=True)

    print(f"Bot and website server running on port {PORT}")
    try:
        await asyncio.Event().wait()
    finally:
        await application.updater.stop()
        await application.stop()
        await application.shutdown()
        await runner.cleanup()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
