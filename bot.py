"""Telegram video worker. Run one polling instance per token."""
import asyncio
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto
import logging
import os
import shutil
import tempfile
import sqlite3
from contextlib import closing
from pathlib import Path

from dotenv import load_dotenv
from telegram import ReplyKeyboardMarkup, ReplyParameters, Update
from telegram.error import TelegramError, NetworkError, BadRequest
from telegram.ext import Application, CallbackContext, CommandHandler, MessageHandler, TypeHandler, filters

from browser_upload import BrowserServer, BrowserUpload, LABELS, public_base

from image_post import read_still, render_image_post
from media import MediaError, inspect_video, render, prepare_logo, preview_mark, placement_preview

ROOT = Path(tempfile.gettempdir()) / "telegram-glass-video-jobs"
LIMIT = 20 * 1024 * 1024
UPLOAD = "Browser upload"
LOGO_GLASS = "Logo glass"
AUTO = "Auto-compress"
GLASS_ON, GLASS_OFF = "Glass on", "Glass off"
AUTO_ON, AUTO_OFF = "Auto-compress on", "Auto-compress off"
HELP_BUTTON = "How to use"
SET_BG = "Set background"
REMOVE_BG = "Remove background"
IMAGE_MENU = "Image to video"
BANNER = "Set username image"
WATERMARK = "Set watermark"
CLEAR_MARK = "Remove watermark"
BACK = "Main keyboard"
IMAGE_KEYS = ReplyKeyboardMarkup([[BANNER, WATERMARK], [CLEAR_MARK, BACK]], resize_keyboard=True)


async def image_menu(update, context):
    message = update.effective_message
    for key in ("editor", "pending_position", "pending_background_choice", "awaiting_logo", "awaiting_background", "image_prompt"):
        context.user_data.pop(key, None)
    action = message.text
    user = update.effective_user.id
    db = context.bot_data["database"]
    if action == BACK:
        await message.reply_text("Send a video or image when ready.", reply_markup=KEYBOARD)
        return
    if action in (BANNER, WATERMARK):
        context.user_data["image_prompt"] = (update.effective_chat.id, action)
        text = ("Send the username image as a file to preserve its original detail." if action == BANNER
                else "Send the watermark text for the bottom center (up to 80 characters).")
        await message.reply_text(text, reply_markup=IMAGE_KEYS)
        return
    if action == CLEAR_MARK:
        with db:
            db.execute("UPDATE image_posts SET watermark='' WHERE user_id=?", (user,))
    row = db.execute("SELECT banner, watermark FROM image_posts WHERE user_id=?", (user,)).fetchone()
    text = ("Username image saved. Send any main image to get a 12-second video." if row and row[0]
            else "Tap Set username image and upload your top banner once. Then send your main image.")
    mark = row[1] if row and row[1] else "off"
    await message.reply_text(f"{text}\nBottom watermark: {mark}", reply_markup=IMAGE_KEYS)


async def image_text(update, context):
    message = update.effective_message
    prompt = context.user_data.get("image_prompt")
    if prompt != (update.effective_chat.id, WATERMARK):
        if prompt == (update.effective_chat.id, BANNER):
            await message.reply_text("Send your username image, or use /cancel.", reply_markup=IMAGE_KEYS)
        else:
            await start(update, context)
        return
    name = " ".join(message.text.split())
    if not 1 <= len(name) <= 80:
        await message.reply_text("Use 1 to 80 characters.", reply_markup=IMAGE_KEYS)
        return
    db = context.bot_data["database"]
    with db:
        db.execute("INSERT INTO image_posts(user_id, watermark) VALUES(?,?) ON CONFLICT(user_id) "
                   "DO UPDATE SET watermark=excluded.watermark", (update.effective_user.id, name))
    context.user_data.pop("image_prompt")
    await message.reply_text("Bottom watermark saved.", reply_markup=IMAGE_KEYS)


async def process_image(update, context, item, saving):
    message = update.effective_message
    db = context.bot_data["database"]
    user = update.effective_user.id
    settings = db.execute("SELECT banner, watermark FROM image_posts WHERE user_id=?", (user,)).fetchone()
    if not saving and not (settings and settings[0]):
        await message.reply_text("Tap Set username image and upload your banner first.", reply_markup=IMAGE_KEYS)
        return
    status = await message.reply_text("Saving username image…" if saving else "⌛ Creating your 12-second video…")
    try:
        with tempfile.TemporaryDirectory(prefix="job-", dir=ROOT) as folder:
            source = Path(folder) / "input"
            remote = await context.bot.get_file(item.file_id)
            await remote.download_to_drive(source, read_timeout=120)
            if saving:
                await asyncio.to_thread(read_still, source)
                with db:
                    db.execute("INSERT INTO image_posts(user_id,banner) VALUES(?,?) ON CONFLICT(user_id) "
                               "DO UPDATE SET banner=excluded.banner", (user, item.file_id))
                context.user_data.pop("image_prompt", None)
                await message.reply_text("Username image saved. Send your main image now.", reply_markup=IMAGE_KEYS)
                return
            banner = Path(folder) / "banner"
            remote = await context.bot.get_file(settings[0])
            await remote.download_to_drive(banner, read_timeout=120)
            result = Path(folder) / "image-post.mp4"
            await asyncio.to_thread(render_image_post, source, banner, settings[1], result)
            with result.open("rb") as stream:
                await message.reply_video(stream, filename=result.name, supports_streaming=True,
                                          read_timeout=180, write_timeout=180, reply_markup=IMAGE_KEYS)
    except MediaError as exc:
        await message.reply_text(str(exc), reply_markup=IMAGE_KEYS)
    except TelegramError:
        await message.reply_text("Transfer failed. Please send the image again.", reply_markup=IMAGE_KEYS)
    except Exception:
        logging.exception("Image processing failed")
        await message.reply_text("Image processing failed. Try another image.", reply_markup=IMAGE_KEYS)
    finally:
        try:
            await status.delete()
        except TelegramError:
            pass


KEYBOARD = ReplyKeyboardMarkup(
    [[SET_BG, REMOVE_BG], ["Logo mode", "Background + logo"],
     ["Change logo", "Adjust logo", "Logo off"], [LOGO_GLASS, AUTO],
     [IMAGE_MENU, HELP_BUTTON], [UPLOAD, "/cancel"]],
    resize_keyboard=True, is_persistent=True,
)
GLASS_KEYS = ReplyKeyboardMarkup([[GLASS_ON, GLASS_OFF], [BACK]], resize_keyboard=True)
AUTO_KEYS = ReplyKeyboardMarkup([[AUTO_ON, AUTO_OFF], [BACK]], resize_keyboard=True)
REMOVE = "Yes, remove background"
KEEP = "No, keep original"
BACKGROUND_KEYS = ReplyKeyboardMarkup([[REMOVE], [KEEP], ["/cancel"]], resize_keyboard=True)
POSITION_KEYS = ReplyKeyboardMarkup([["Top half", "Bottom half"], ["/cancel"]], resize_keyboard=True)
EDIT_ROWS = [["Top", "Bottom"], ["↑ Up", "↓ Down", "← Left", "→ Right"],
             ["− Smaller", "+ Larger"], ["Save placement", "Discard"]]
EDIT_KEYS = ReplyKeyboardMarkup(EDIT_ROWS, resize_keyboard=True)
GUIDE = (
    "How to use\n\n"
    "1. Send a video for a glass frame. For videos over 20 MB tap Browser upload in private chat "
    "or send /upload. Select the original on your device. Keep the page open until uploaded. "
    "Auto-compress is on by default. The result comes back here. You can send a batch in chat.\n\n"
    "2. Set background → send a photo, JPEG, PNG, WebP or video. Leave the top fifth for your "
    "username. Set background again to replace it, or tap Remove background.\n\n"
    "3. Logo mode uses the video's shape. Background + logo uses your saved background in 9:16. "
    "Tap Logo glass to turn the frame on or off for both logo modes.\n\n"
    "4. Upload a tightly cropped logo with its full animation inside the crop. Choose whether "
    "to remove a solid colour, then choose Top half or Bottom half. The 9:16 preview may "
    "differ from a landscape video. Arrows move by 2%, size changes by 5% (10–100%). "
    "Top and Bottom reset the position. Save placement applies it to future videos. "
    "Discard keeps your old settings.\n\n"
    "5. Adjust logo reopens the preview. Change logo replaces it. Logo off keeps it saved. "
    "Use /cancel to stop setup. If the preview looks unusual, open the MP4 in your gallery.\n\n"
    "6. Image to video → Set username image. Upload your banner once and optionally set a "
    "bottom watermark. Send a main image as a file for a 12-second portrait MP4."
)


def video_options(db, user):
    row = db.execute("SELECT glass, auto_compress FROM video_options WHERE user_id=?", (user,)).fetchone()
    # None preserves the original defaults until the first explicit choice.
    return (row[0], bool(row[1])) if row else (None, True)


def logo_glass(db, user, mode):
    glass, _ = video_options(db, user)
    return mode == "both" if glass is None else bool(glass)


def glass_hint(db, user, mode):
    state = "on" if logo_glass(db, user, mode) else "off"
    return f"Glass is {state}. Tap Logo glass to change it."


def large_credentials():
    api_id = os.getenv("TELEGRAM_API_ID") or os.getenv("API_ID", "")
    api_hash = os.getenv("TELEGRAM_API_HASH") or os.getenv("API_HASH", "")
    try:
        number = int(api_id)
    except ValueError:
        return None
    return (number, api_hash.strip()) if number > 0 and api_hash.strip() else None


LARGE_SETUP = ("Browser upload needs a public domain. On Railway, open Settings → Networking → "
               "Generate Domain and redeploy. Other hosts can set PUBLIC_BASE_URL to the bot's HTTPS address. "
               "You can still send videos up to 20 MB here.")


class BrowserRequired(Exception):
    """Let the Telegram handler issue a link when the cloud download is unavailable."""


async def start_uploads(app):
    base = public_base()
    if not base and not os.getenv("PORT") and not os.getenv("RAILWAY_SERVICE_ID"):
        logging.info("Add a public domain to enable browser uploads.")
        return
    try:
        port = int(os.getenv("PORT", "8080"))
        limit = int(os.getenv("MAX_UPLOAD_MB", "500"))
        if not 1 <= port <= 65535 or limit < 1:
            raise ValueError
        server = BrowserServer(ROOT, app.update_queue, base, limit * 1_000_000)
        try:
            await server.start("0.0.0.0", port)
        except Exception:
            await server.stop()
            raise
        app.bot_data["uploads"] = server
        logging.info("Upload server listening on port %s", port)
    except (ValueError, OSError) as exc:
        logging.warning("Browser upload could not start. Check PORT and MAX_UPLOAD_MB (%s).", type(exc).__name__)


async def stop_uploads(app):
    server = app.bot_data.pop("uploads", None)
    if server:
        await server.stop()


def upload_target(context, chat):
    data = context.user_data
    if any(data.get(key) for key in ("editor", "pending_position", "pending_background_choice", "image_prompt")):
        return None, None
    logo = data.get("awaiting_logo")
    if logo and logo[0] == chat:
        return "logo", logo[1]
    if data.get("awaiting_background") == chat:
        return "background", None
    return "main", None


async def offer_browser(context, message, user, *, oversized=False):
    if message.chat_id != user or user <= 0:
        await message.reply_text("For a private upload link, open the bot in a direct chat and send /upload.")
        return
    target, mode = upload_target(context, message.chat_id)
    if not target:
        await message.reply_text("Finish the current setup first, or use /cancel and then /upload.")
        return
    if not video_options(context.bot_data["database"], user)[1]:
        await message.reply_text("Tap Auto-compress → Auto-compress on, then use /upload.", reply_markup=KEYBOARD)
        return
    server = context.bot_data.get("uploads")
    if not server or not server.base:
        await message.reply_text(LARGE_SETUP, reply_markup=KEYBOARD)
        return
    try:
        url = server.issue(user, message, target, mode)
    except ValueError as exc:
        await message.reply_text(str(exc), reply_markup=KEYBOARD)
        return
    prefix = "This video is too large for a direct download. " if oversized else ""
    end = ("Your MP4 will arrive here." if target == "main" else "Continue setup here after the upload.")
    text = (f"{LABELS[target]} · up to {server.limit // 1_000_000} MB\n"
            f"{prefix}Open the link and select the video from your device. {end}\n\n"
            "Private link · one upload · expires in 30 minutes. Do not share it. Use /cancel to revoke it.")
    keys = InlineKeyboardMarkup([[InlineKeyboardButton("Upload video ↗", url=url)]])
    await message.reply_text(text, reply_markup=keys, protect_content=True)


async def browser_link(update, context):
    await offer_browser(context, update.effective_message, update.effective_user.id)


async def browser_received(job, context):
    # A custom queued update goes through the same sequential worker as Telegram messages.
    server = context.bot_data.get("uploads")
    if not server or not server.claim(job):
        job.cleanup()
        return
    try:
        ctx = CallbackContext(context.application, chat_id=job.message.chat_id, user_id=job.user)
        if upload_target(ctx, job.message.chat_id) != (job.target, job.mode):
            await job.message.reply_text("Setup changed during upload. Use /upload again in your chosen mode.")
            return
        setup = (job.message.chat_id, job.mode) if job.target == "logo" else None
        await process_video(ctx, job.message, job, job.user, setup, job.target == "background", False, True)
    except TelegramError:
        logging.warning("Could not deliver a browser upload response to Telegram.")
    except Exception:
        logging.exception("Browser upload processing failed")
        await job.message.reply_text("Could not process that video. Send /upload to try again.")
    finally:
        job.cleanup()


async def video_settings(update, context):
    message = update.effective_message
    db = context.bot_data["database"]
    user = update.effective_user.id
    action = message.text
    glass, auto = video_options(db, user)
    if action == LOGO_GLASS:
        state = ("Off in Logo mode, on in Background + logo" if glass is None
                 else "On" if glass else "Off")
        await message.reply_text(
            f"Logo glass · {state}\nChoose whether to frame the main video in both logo modes. "
            "Your logo and its placement stay the same.", reply_markup=GLASS_KEYS)
        return
    if action == AUTO:
        server = context.bot_data.get("uploads")
        direct = bool(large_credentials())
        ready = direct or bool(server and server.base)
        state = ("On" if ready else "Setup needed") if auto else "Off"
        info = ("Use Browser upload for videos over 20 MB. The bot compresses them during export."
                if ready else LARGE_SETUP)
        if direct:
            info = "Send your video directly. Videos over 20 MB are compressed during export."
        await message.reply_text(f"Auto-compress · {state}\n{info}", reply_markup=AUTO_KEYS)
        return
    with db:
        if action in (GLASS_ON, GLASS_OFF):
            db.execute("INSERT INTO video_options(user_id,glass) VALUES(?,?) ON CONFLICT(user_id) "
                       "DO UPDATE SET glass=excluded.glass", (user, action == GLASS_ON))
            text = f"{action} for Logo mode and Background + logo."
        else:
            db.execute("INSERT INTO video_options(user_id,auto_compress) VALUES(?,?) ON CONFLICT(user_id) "
                       "DO UPDATE SET auto_compress=excluded.auto_compress", (user, action == AUTO_ON))
            text = f"{action}."
            if action == AUTO_ON and not large_credentials():
                text += " Tap Browser upload or use /upload for videos over 20 MB."
    if context.user_data.get("awaiting_logo"):
        text += " Send your cropped logo."
    elif context.user_data.get("awaiting_background") is not None:
        text += " Send your background photo or video."
    await message.reply_text(text, reply_markup=KEYBOARD)


async def download_large(context, message, item, path):
    """Get the original message over MTProto, without starting another update consumer."""
    credentials = large_credentials()
    if not credentials:
        raise BrowserRequired
    try:
        from telethon import TelegramClient, types, utils
        client = context.bot_data.get("video_client")
        async with asyncio.timeout(1200):
            if client is None:
                # In-memory bot authorization only. No phone login or session file.
                client = TelegramClient(None, *credentials, receive_updates=False, connection_retries=2)
                context.bot_data["video_client"] = client
            if not client.is_connected():
                await client.start(bot_token=context.bot.token)
            chat_id = message.chat_id
            peer_id, kind = utils.resolve_id(chat_id)
            # Private and basic group message IDs are scoped to this bot.
            peer = types.InputPeerChannel(peer_id, 0) if kind is types.PeerChannel else None
            original = await client.get_messages(peer, ids=message.message_id)
            if (not original or original.chat_id != chat_id or original.id != message.message_id
                    or not original.document or not original.document.size
                    or (item.file_size and original.document.size != item.file_size)):
                raise MediaError("The original video changed or is unavailable. Send it again.")
            size = original.document.size
            if shutil.disk_usage(path.parent).free < size + 80_000_000:
                raise MediaError("The bot has too little free disk space. Send a smaller file or try later.")
            with path.open("wb") as stream:
                await client.download_media(original, file=stream)
            if path.stat().st_size != size:
                raise MediaError("The video download was incomplete. Please resend it.")
    except MediaError:
        raise
    except Exception as exc:
        # Avoid exposing credentials or connection details in the chat or log.
        logging.warning("Large video transfer failed (%s)", type(exc).__name__)
        await close_video_client(context)
        if context.bot_data.get("uploads") and context.bot_data["uploads"].base:
            raise BrowserRequired from None
        raise MediaError("Large video download failed. Retry in a private chat with the bot, "
                         "or ask the owner to check the Telegram API settings.") from None


async def close_video_client(app):
    client = app.bot_data.pop("video_client", None)
    if client is not None:
        await client.disconnect()


async def set_status(status, text):
    try:
        await status.edit_text(text)
    except TelegramError:
        pass


async def download_input(context, message, item, user, path, status, *, is_video, asset=False):
    """Return whether the input was oversized. Templates are compressed before storage."""
    if isinstance(item, BrowserUpload):
        item.path.replace(path)
        if path.stat().st_size <= LIMIT:
            return False
    elif not item.file_size or item.file_size <= LIMIT:
        try:
            remote = await context.bot.get_file(item.file_id)
            await remote.download_to_drive(path, read_timeout=120)
            if path.stat().st_size <= LIMIT:
                return False
        except BadRequest as exc:
            if "file is too big" not in str(exc).lower() and "file too big" not in str(exc).lower():
                raise
    if not is_video:
        raise MediaError("Please send an image or GIF up to 20 MB.")
    if not video_options(context.bot_data["database"], user)[1]:
        raise MediaError("This video exceeds 20 MB. Tap Auto-compress → Auto-compress on, then resend it.")
    if not path.exists() or path.stat().st_size <= LIMIT:
        if not large_credentials():
            raise BrowserRequired
        await set_status(status, "Downloading large video…")
        await download_large(context, message, item, path)
    await set_status(status, "Compressing and saving video…" if asset else "Compressing and rendering video…")
    if asset:
        # Compressed templates must still work after a restart or a Telegram file reference expires.
        smaller = path.with_suffix(".mp4")
        await asyncio.to_thread(render, path, smaller, glass=False, compress=True)
        smaller.replace(path)
    return True


def prepare_background(source, target):
    """Use the same EXIF, transparency and image validation as Image to video."""
    with read_still(source) as image:
        if min(image.size) < 8:
            raise MediaError("That background is too small. Please send a larger image.")
        bound = (2160, 3840) if image.height >= image.width else (3840, 2160)
        image.thumbnail(bound)
        if min(image.size) < 8:
            raise MediaError("Please send a less narrow background.")
        image.save(target, format="PNG", compress_level=2)


class StartupApplication(Application):
    async def initialize(self):
        for attempt in range(1, 4):
            try:
                await super().initialize()
                return
            except BadRequest:
                raise
            except NetworkError:
                if attempt == 3:
                    raise
                delay = 3 * attempt
                print(f"Could not connect to Telegram. Retrying in {delay} seconds.", flush=True)
                await asyncio.sleep(delay)


async def start(update: Update, context):
    context.user_data.pop("image_prompt", None)
    context.user_data.pop("editor", None)
    await update.effective_message.reply_text(
        "Send a video for a glass frame, or choose a mode below. Set background accepts a photo or video. "
        "Use Logo glass to change the frame. For videos over 20 MB tap Browser upload or send /upload.",
        reply_markup=KEYBOARD)


async def show_commands(update, context):
    context.user_data.pop("image_prompt", None)
    await update.effective_message.reply_text(
        "Set background saves or replaces a photo or video. Remove background clears it. "
        "Use /cancel to exit setup.", reply_markup=KEYBOARD)


async def show_help(update: Update, context):
    context.user_data.pop("image_prompt", None)
    await update.effective_message.reply_text(GUIDE, reply_markup=KEYBOARD)


async def logo_mode(update, context):
    context.user_data.pop("image_prompt", None)
    context.user_data.pop("editor", None)
    user = update.effective_user.id
    db = context.bot_data["database"]
    text = update.effective_message.text
    context.user_data.pop("pending_background_choice", None)
    context.user_data.pop("pending_position", None)
    context.user_data.pop("awaiting_logo", None)
    context.user_data.pop("awaiting_background", None)
    if text == "Logo off":
        with db:
            db.execute("UPDATE logos SET mode='off' WHERE user_id=?", (user,))
        await update.effective_message.reply_text("Logo off. Your saved logo is available for next time.", reply_markup=KEYBOARD)
        return
    mode = "both" if text == "Background + logo" else "logo"
    if mode == "both" and not db.execute("SELECT 1 FROM backgrounds WHERE user_id=?", (user,)).fetchone():
        await update.effective_message.reply_text("Tap Set background and save a photo or video first, then tap Background + logo.", reply_markup=KEYBOARD)
        return
    row = db.execute("SELECT mode FROM logos WHERE user_id=?", (user,)).fetchone()
    if text == "Change logo" or row is None:
        if text == "Change logo" and row:
            mode = "both" if row[0] == "both" else "logo"
        context.user_data["awaiting_logo"] = (update.effective_chat.id, mode)
        await update.effective_message.reply_text(
            "Send a tightly cropped PNG, JPEG, GIF or MP4 logo. Include its full motion. "
            "Send transparent PNGs or GIFs as files (up to 20 MB). "
            f"{glass_hint(db, user, mode)} For large MP4s tap Browser upload. Use /cancel to exit.", reply_markup=KEYBOARD)
        return
    with db:
        db.execute("UPDATE logos SET mode=? WHERE user_id=?", (mode, user))
    await update.effective_message.reply_text(
        f"{text} enabled. {glass_hint(db, user, mode)} Send your main video.", reply_markup=KEYBOARD)


async def choose_background(update: Update, context):
    context.user_data.pop("image_prompt", None)
    context.user_data.pop("editor", None)
    context.user_data.pop("pending_background_choice", None)
    context.user_data.pop("pending_position", None)
    context.user_data.pop("awaiting_logo", None)
    db = context.bot_data["database"]
    exists = db.execute("SELECT 1 FROM backgrounds WHERE user_id=?", (update.effective_user.id,)).fetchone()
    context.user_data["awaiting_background"] = update.effective_chat.id
    intro = "Send a replacement" if exists else "Send a background"
    await update.effective_message.reply_text(
        f"{intro} photo or video. JPEG, PNG and WebP files work too. "
        "For large videos tap Browser upload. Keep your username in the top fifth. "
        "Use /cancel to keep the current setting.",
        reply_markup=KEYBOARD)


async def cancel_setup(update: Update, context):
    server = context.bot_data.get("uploads")
    if server and update.effective_user.id == update.effective_chat.id:
        server.cancel(update.effective_user.id)
    context.user_data.pop("image_prompt", None)
    context.user_data.pop("editor", None)
    context.user_data.pop("awaiting_background", None)
    context.user_data.pop("pending_background_choice", None)
    context.user_data.pop("pending_position", None)
    context.user_data.pop("awaiting_logo", None)
    await update.effective_message.reply_text("Setup closed.", reply_markup=KEYBOARD)


async def remove_background(update: Update, context):
    for key in ("editor", "pending_position", "pending_background_choice", "awaiting_logo",
                "image_prompt", "awaiting_background"):
        context.user_data.pop(key, None)
    db = context.bot_data["database"]
    with db:
        db.execute("UPDATE logos SET mode='logo' WHERE mode='both' AND user_id=?", (update.effective_user.id,))
        db.execute("DELETE FROM backgrounds WHERE user_id = ?", (update.effective_user.id,))
    cached = context.bot_data.get("recent_background")
    if cached and cached[0] == update.effective_user.id:
        context.bot_data.pop("recent_background", None)
    await update.effective_message.reply_text("Background removed.", reply_markup=KEYBOARD)


async def choose_logo_background(update, context):
    pending = context.user_data.get("pending_background_choice")
    if not pending or pending[0] != update.effective_chat.id:
        await update.effective_message.reply_text("Use Change logo to upload a cropped logo first.", reply_markup=KEYBOARD)
        return
    remove_bg = update.effective_message.text == REMOVE
    context.user_data["pending_position"] = (*pending, remove_bg)
    context.user_data.pop("pending_background_choice")
    await update.effective_message.reply_text("Where should this logo appear?", reply_markup=POSITION_KEYS)


async def open_editor(update, context):
    message = update.effective_message
    chat = update.effective_chat.id
    user = update.effective_user.id
    db = context.bot_data["database"]
    pending = context.user_data.get("pending_position")
    new = message.text in ("Top half", "Bottom half")
    if new:
        if not pending or pending[0] != chat:
            await message.reply_text("Use Adjust logo to edit your saved logo.", reply_markup=KEYBOARD)
            return
        _, file_id, mode, clip, remove = pending
        size, x, y = 95, 50, 12 if message.text == "Top half" else 88
    else:
        row = db.execute("SELECT file_id, mode, remove_bg, size_pct, x_pct, y_pct, clip FROM logos WHERE user_id=?",
                         (user,)).fetchone()
        if not row:
            await message.reply_text("Tap Logo mode and upload your logo first.", reply_markup=KEYBOARD)
            return
        file_id, mode, remove, size, x, y, clip = row
    try:
        with tempfile.TemporaryDirectory(prefix="job-", dir=ROOT) as folder:
            path = Path(folder) / "logo"
            cached = context.bot_data.get("recent_logo")
            if clip is not None:
                path.write_bytes(clip)
            elif cached and cached[0] == file_id:
                path.write_bytes(cached[1])
            else:
                remote = await context.bot.get_file(file_id)
                await remote.download_to_drive(path, read_timeout=120)
            mark = await asyncio.to_thread(preview_mark, path, bool(remove))
        draft = dict(chat=chat, file=file_id, mode=mode, remove=remove,
                     size=size, x=x, y=y, mark=mark, clip=clip)
        picture = await message.reply_photo(placement_preview(mark, size, x, y),
                                            caption=editor_caption(draft), reply_markup=EDIT_KEYS)
    except (MediaError, TelegramError):
        await message.reply_text("Could not open the preview. Try again.", reply_markup=POSITION_KEYS if new else KEYBOARD)
        return
    draft["message"] = picture.message_id
    for key in ("awaiting_logo", "awaiting_background", "pending_background_choice", "pending_position"):
        context.user_data.pop(key, None)
    context.user_data["editor"] = draft


def editor_caption(d):
    return (f"9:16 placement preview · Size {d['size']}%\n"
            f"Target center: {d['x']}% from left, {d['y']}% from top. "
            "Edges stop at the frame. Tap Save placement when ready.")


async def edit_logo(update, context):
    message = update.effective_message
    draft = context.user_data.get("editor")
    if not draft or draft["chat"] != update.effective_chat.id:
        await message.reply_text("Tap Adjust logo to open the preview.", reply_markup=KEYBOARD)
        return
    action = message.text
    if action in ("Save placement", "Discard"):
        if action == "Save placement":
            db = context.bot_data["database"]
            with db:
                db.execute("INSERT OR REPLACE INTO logos(user_id,file_id,mode,position,remove_bg,size_pct,x_pct,y_pct,clip) "
                           "VALUES(?,?,?,?,?,?,?,?,?)", (update.effective_user.id, draft["file"], draft["mode"],
                           "top" if draft["y"] <= 50 else "bottom", draft["remove"], draft["size"], draft["x"], draft["y"], draft["clip"]))
        context.user_data.pop("editor")
        text = "Draft discarded."
        if action == "Save placement":
            text = "Placement saved for future videos."
            if draft["mode"] != "off":
                text += " " + glass_hint(db, update.effective_user.id, draft["mode"])
        await message.reply_text(text, reply_markup=KEYBOARD)
        return
    updated = draft.copy()
    if action in ("Top", "Bottom"):
        updated.update(x=50, y=12 if action == "Top" else 88)
    else:
        key, delta = {"↑ Up": ("y", -2), "↓ Down": ("y", 2), "← Left": ("x", -2),
                      "→ Right": ("x", 2), "− Smaller": ("size", -5), "+ Larger": ("size", 5)}[action]
        updated[key] = min(100, max(10 if key == "size" else 0, updated[key] + delta))
    if updated == draft:
        return
    photo = placement_preview(updated["mark"], updated["size"], updated["x"], updated["y"])
    try:
        await context.bot.edit_message_media(chat_id=draft["chat"], message_id=draft["message"],
                                             media=InputMediaPhoto(photo, caption=editor_caption(updated)))
    except TelegramError:
        sent = await message.reply_photo(photo, caption=editor_caption(updated), reply_markup=EDIT_KEYS)
        updated["message"] = sent.message_id
    context.user_data["editor"] = updated


async def process(update: Update, context):
    message = update.effective_message
    draft = context.user_data.get("editor")
    if draft and draft["chat"] == update.effective_chat.id:
        await message.reply_text("Save or discard the placement before sending a video.", reply_markup=EDIT_KEYS)
        return
    choice = context.user_data.get("pending_background_choice")
    if choice and choice[0] == update.effective_chat.id:
        await message.reply_text("Remove the logo background?", reply_markup=BACKGROUND_KEYS)
        return
    pending = context.user_data.get("pending_position")
    if pending and pending[0] == update.effective_chat.id:
        await message.reply_text("Choose a position or use /cancel.", reply_markup=POSITION_KEYS)
        return
    setup = context.user_data.get("awaiting_logo")
    saving_logo = setup and setup[0] == update.effective_chat.id
    item = message.video or message.animation or message.document or (message.photo[-1] if message.photo else None)
    chat = update.effective_chat.id
    prompt = context.user_data.get("image_prompt")
    photo = bool(message.photo or (message.document and (
        (message.document.mime_type or "").startswith("image/") or
        Path(message.document.file_name or "").suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tiff"})))
    saving = context.user_data.get("awaiting_background") == chat
    video = bool(message.video or (message.document and (
        (message.document.mime_type or "").startswith("video/") or
        Path(message.document.file_name or "").suffix.lower() in {".mp4", ".mov", ".mkv", ".webm", ".avi"})))
    if not saving_logo and not saving:
        if prompt == (chat, WATERMARK):
            await message.reply_text("Send your watermark as text, or use /cancel.", reply_markup=IMAGE_KEYS)
            return
        if photo:
            if item.file_size and item.file_size > LIMIT:
                await message.reply_text("Please send an image up to 20 MB.", reply_markup=IMAGE_KEYS)
                return
            await process_image(update, context, item, prompt == (chat, BANNER))
            return
        if prompt == (chat, BANNER):
            await message.reply_text("Send a still image for the banner, or use /cancel.", reply_markup=IMAGE_KEYS)
            return
    if not saving_logo and not video and not (saving and photo):
        if saving:
            await message.reply_text("Send a photo, JPEG, PNG, WebP or video, or use /cancel.", reply_markup=KEYBOARD)
        else:
            await start(update, context)
        return
    await process_video(context, message, item, update.effective_user.id,
                        setup if saving_logo else None, saving, photo, video)


async def process_video(context, message, item, user_id, setup, saving, photo, video):
    db = context.bot_data["database"]
    chat = message.chat_id
    if setup:
        status = await message.reply_text("Checking logo…")
        try:
            with tempfile.TemporaryDirectory(prefix="job-", dir=ROOT) as folder:
                path = Path(folder) / "logo"
                large = await download_input(context, message, item, user_id, path, status,
                                             is_video=video, asset=True)
                await asyncio.to_thread(prepare_logo, path, False)
                data = path.read_bytes()
            context.bot_data["recent_logo"] = (item.file_id, data, None, None)
            context.user_data.pop("awaiting_logo", None)
            context.user_data["pending_background_choice"] = (chat, item.file_id, setup[1],
                                                               data if large or isinstance(item, BrowserUpload) else None)
            await message.reply_text("Remove the solid background from this logo?", reply_markup=BACKGROUND_KEYS)
        except BrowserRequired:
            await offer_browser(context, message, user_id, oversized=True)
        except MediaError as exc:
            await message.reply_text(str(exc), reply_markup=KEYBOARD)
        except TelegramError:
            await message.reply_text("Could not load that logo. Send a PNG, JPEG, GIF or MP4, or use /cancel.", reply_markup=KEYBOARD)
        finally:
            try:
                await status.delete()
            except TelegramError:
                pass
        return
    if saving:
        await process_file(context, message, item, user_id, None, True, saving_image=photo)
        return
    logo = db.execute("SELECT file_id, mode, position, remove_bg, size_pct, x_pct, y_pct, clip "
                      "FROM logos WHERE user_id=? AND mode!='off'", (user_id,)).fetchone()
    row = None
    if not logo or logo[1] != "logo":
        row = db.execute("SELECT file_id, kind, clip FROM backgrounds WHERE user_id=?", (user_id,)).fetchone()
    # Sequential update handling keeps the indicator, render and delivery in order.
    await process_file(context, message, item, user_id, row, False, logo)


async def process_file(context, message, item, user_id, row, saving, logo=None, saving_image=False):
    db = context.bot_data["database"]
    status = None
    try:
        status = await message.reply_text("Checking background…" if saving else "Preparing video…")
        with tempfile.TemporaryDirectory(prefix="job-", dir=ROOT) as folder:
            source = Path(folder) / "input"
            large = await download_input(context, message, item, user_id, source, status,
                                         is_video=not saving_image, asset=saving)
            if saving:
                kind = "image" if saving_image else "video"
                if saving_image:
                    await asyncio.to_thread(prepare_background, source, Path(folder) / "check.png")
                else:
                    await asyncio.to_thread(inspect_video, source)
                data = source.read_bytes()
                with db:
                    db.execute("INSERT OR REPLACE INTO backgrounds(user_id,file_id,kind,clip) VALUES (?,?,?,?)",
                               (user_id, item.file_id, kind, data if large or isinstance(item, BrowserUpload) else None))
                context.bot_data["recent_background"] = (user_id, item.file_id, data)
                context.user_data.pop("awaiting_background", None)
                active = db.execute("SELECT mode FROM logos WHERE user_id=?", (user_id,)).fetchone()
                hint = ("Tap Background + logo to use both." if active and active[0] == "logo"
                        else "Send your main video when ready.")
                await message.reply_text(f"Background {kind} saved. {hint}", reply_markup=KEYBOARD)
                return
            background = None
            still = False
            if row:
                background = Path(folder) / "background"
                still = row[1] == "image"
                cached = context.bot_data.get("recent_background")
                if cached and cached[:2] == (user_id, row[0]):
                    background.write_bytes(cached[2])
                elif row[2] is not None:
                    background.write_bytes(row[2])
                else:
                    file = await context.bot.get_file(row[0])
                    await file.download_to_drive(background, read_timeout=120)
                    context.bot_data["recent_background"] = (user_id, row[0], background.read_bytes())
                if still:
                    normalized = Path(folder) / "template.png"
                    await asyncio.to_thread(prepare_background, background, normalized)
                    background = normalized
            logo_path = None
            details = None
            if logo:
                logo_path = Path(folder) / "logo"
                cached = context.bot_data.get("recent_logo")
                if cached and cached[0] == logo[0]:
                    logo_path.write_bytes(cached[1])
                    if cached[3] == logo[3]:
                        details = cached[2]
                elif logo[7] is not None:
                    logo_path.write_bytes(logo[7])
                else:
                    mark = await context.bot.get_file(logo[0])
                    await mark.download_to_drive(logo_path, read_timeout=120)
                if details is None:
                    details = await asyncio.to_thread(prepare_logo, logo_path, bool(logo[3]))
                    context.bot_data["recent_logo"] = (logo[0], logo_path.read_bytes(), details, logo[3])
            glass = logo_glass(db, user_id, logo[1]) if logo else True
            result = Path(folder) / ("glass-video.mp4" if glass else "logo-video.mp4")
            await asyncio.to_thread(render, source, result, background, logo_path, details,
                                    logo[2] if logo else "top", *(logo[4:7] if logo else (95, 50, None)),
                                    glass=glass, background_is_image=still, compress=large)
            caption = "Your framed video is ready." if glass else "Your video is ready."
            if large:
                caption += f" Compressed to {result.stat().st_size / 1_000_000:.1f} MB."
            with result.open("rb") as stream:
                await message.reply_video(stream, filename=result.name, supports_streaming=True,
                                          caption=caption,
                                          reply_parameters=ReplyParameters(
                                              message_id=message.message_id, allow_sending_without_reply=True),
                                          read_timeout=180, write_timeout=180, reply_markup=KEYBOARD)
    except BrowserRequired:
        await offer_browser(context, message, user_id, oversized=True)
    except MediaError as exc:
        await message.reply_text(str(exc), reply_markup=KEYBOARD)
    except TelegramError:
        await message.reply_text("The Telegram transfer failed. Please try sending the video again.", reply_markup=KEYBOARD)
    except Exception:
        logging.exception("Video processing failed")
        await message.reply_text("Processing failed. Please try another video export.", reply_markup=KEYBOARD)
    finally:
        if status is not None:
            try:
                await status.delete()
            except TelegramError:
                logging.debug("The processing indicator could not be removed.")


def initialize_database(db):
    db.execute("CREATE TABLE IF NOT EXISTS backgrounds "
               "(user_id INTEGER PRIMARY KEY, file_id TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS logos (user_id INTEGER PRIMARY KEY, file_id TEXT NOT NULL, mode TEXT NOT NULL)")
    if "position" not in {col[1] for col in db.execute("PRAGMA table_info(logos)")}:
        with db:
            db.execute("ALTER TABLE logos ADD COLUMN position TEXT NOT NULL DEFAULT 'top'")
    if "remove_bg" not in {col[1] for col in db.execute("PRAGMA table_info(logos)")}:
        with db:
            db.execute("ALTER TABLE logos ADD COLUMN remove_bg INTEGER NOT NULL DEFAULT 1")
    columns = {col[1] for col in db.execute("PRAGMA table_info(logos)")}
    with db:
        if "size_pct" not in columns:
            db.execute("ALTER TABLE logos ADD COLUMN size_pct INTEGER NOT NULL DEFAULT 95")
        if "x_pct" not in columns:
            db.execute("ALTER TABLE logos ADD COLUMN x_pct INTEGER NOT NULL DEFAULT 50")
        if "y_pct" not in columns:
            db.execute("ALTER TABLE logos ADD COLUMN y_pct INTEGER NOT NULL DEFAULT 12")
            db.execute("UPDATE logos SET y_pct=88 WHERE position='bottom'")
    db.execute("CREATE TABLE IF NOT EXISTS image_posts (user_id INTEGER PRIMARY KEY, "
               "banner TEXT, watermark TEXT NOT NULL DEFAULT '')")
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS video_options (user_id INTEGER PRIMARY KEY, "
                   "glass INTEGER, auto_compress INTEGER NOT NULL DEFAULT 1)")
        background_columns = {col[1] for col in db.execute("PRAGMA table_info(backgrounds)")}
        if "kind" not in background_columns:
            db.execute("ALTER TABLE backgrounds ADD COLUMN kind TEXT NOT NULL DEFAULT 'video'")
        if "clip" not in background_columns:
            db.execute("ALTER TABLE backgrounds ADD COLUMN clip BLOB")
        if "clip" not in columns:
            db.execute("ALTER TABLE logos ADD COLUMN clip BLOB")


def main():
    load_dotenv()
    token = os.environ.get("BOT_TOKEN")
    if not token or token == "YOUR_BOT_TOKEN":
        raise SystemExit("Set BOT_TOKEN in .env or in your Railway variables.")
    if not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")):
        raise SystemExit("Install FFmpeg and make ffmpeg and ffprobe available on PATH.")
    ROOT.mkdir(mode=0o700, exist_ok=True)
    # Reclaim interrupted jobs on restart. Use a separate temp root per deployment.
    for folder in ROOT.glob("job-*"):
        if folder.is_dir() and not folder.is_symlink():
            shutil.rmtree(folder)
    app = (Application.builder().application_class(StartupApplication).token(token)
           .connect_timeout(20).get_updates_connect_timeout(20)
           .post_init(start_uploads).post_stop(stop_uploads)
           .post_shutdown(close_video_client).concurrent_updates(False).build())
    app.add_handler(TypeHandler(BrowserUpload, browser_received))
    app.add_handler(CommandHandler("upload", browser_link))
    app.add_handler(MessageHandler(filters.Text([UPLOAD]), browser_link))
    app.add_handler(MessageHandler(filters.Text([LOGO_GLASS, GLASS_ON, GLASS_OFF,
                                                 AUTO, AUTO_ON, AUTO_OFF]), video_settings))
    app.add_handler(MessageHandler(filters.Text([REMOVE, KEEP]), choose_logo_background))
    app.add_handler(MessageHandler(filters.Text(["Adjust logo", "Top half", "Bottom half"]), open_editor))
    app.add_handler(MessageHandler(filters.Text([label for row in EDIT_ROWS for label in row]), edit_logo))
    app.add_handler(CommandHandler("image", image_menu))
    app.add_handler(MessageHandler(filters.Text([IMAGE_MENU, BANNER, WATERMARK, CLEAR_MARK, BACK]), image_menu))
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("commands", show_commands))
    app.add_handler(MessageHandler(filters.Text(["Commands"]), show_commands))
    app.add_handler(CommandHandler("background", choose_background))
    app.add_handler(CommandHandler("removebackground", remove_background))
    app.add_handler(CommandHandler("cancel", cancel_setup))
    app.add_handler(MessageHandler(filters.Text([SET_BG]), choose_background))
    app.add_handler(MessageHandler(filters.Text([REMOVE_BG]), remove_background))
    app.add_handler(CommandHandler(["help", "howto"], show_help))
    app.add_handler(MessageHandler(filters.Text([HELP_BUTTON]), show_help))
    app.add_handler(MessageHandler(filters.Text(["Logo mode", "Background + logo", "Change logo", "Logo off"]), logo_mode))
    app.add_handler(MessageHandler(filters.VIDEO | filters.Document.ALL | filters.ANIMATION | filters.PHOTO, process))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, image_text))
    app.add_handler(MessageHandler(filters.ALL, start))
    data_dir = Path(os.environ.get("BOT_DATA_DIR", "data"))
    data_dir.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(data_dir / "backgrounds.sqlite3")) as db:
        initialize_database(db)
        app.bot_data["database"] = db
        try:
            app.run_polling(allowed_updates=["message"])
        except BadRequest:
            raise
        except NetworkError:
            raise SystemExit("Could not connect to Telegram. Check connectivity to api.telegram.org and restart.") from None


if __name__ == "__main__":
    main()
