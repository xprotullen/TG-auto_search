import os
import time
import humanize
import asyncio
from pyrogram import Client, filters, enums
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton, LinkPreviewOptions
from pyrogram.errors import RPCError, FloodWait
# Optional error classes (names can vary slightly across forks)
try:
    from pyrogram.errors import (
        InviteHashExpired,
        InviteHashInvalid,
        UserAlreadyParticipant,
        UserBannedInChannel,
        ChannelPrivate,
        UsernameNotOccupied,
        UsernameInvalid,
    )
except ImportError:
    InviteHashExpired = type("InviteHashExpired", (RPCError,), {})
    InviteHashInvalid = type("InviteHashInvalid", (RPCError,), {})
    UserAlreadyParticipant = type("UserAlreadyParticipant", (RPCError,), {})
    UserBannedInChannel = type("UserBannedInChannel", (RPCError,), {})
    ChannelPrivate = type("ChannelPrivate", (RPCError,), {})
    UsernameNotOccupied = type("UsernameNotOccupied", (RPCError,), {})
    UsernameInvalid = type("UsernameInvalid", (RPCError,), {})
from utils.listen import listen, ListenerTimeout
from utils.database import collection, ensure_indexes, INDEXED_COLL, RESTART_COLL, add_restart_message
from redis.exceptions import ConnectionError as RedisConnectionError
from motor.motor_asyncio import AsyncIOMotorClient
from .search import rdb, clear_redis_for_chat
from info import AUTHORIZED_USERS, start_uptime
import logging

logger = logging.getLogger(__name__)

@Client.on_message(filters.command("start") & filters.private)
async def start_command(client, message):
    user_id = message.from_user.id
    if user_id not in AUTHORIZED_USERS:
        return
        
    text = (
        "✨ <b>Welcome to <u>Wroxen Bot</u>!</b>\n\n"
        "<b>How to Use Me</b>\n"
        "<b>1. Index Source Chats:</b>\n"
        "→ <code>/index &lt;target_chat_id&gt; &lt;source_chat_id&gt;</code>\n"
        "   Link your group with a source channel.\n\n"

        "<b>2. Delete Indexed Data:</b>\n"
        "→ <code>/delete &lt;target_chat_id&gt; &lt;source_chat_id&gt;</code>\n"
        "   Unlink a group and source channel.\n\n"

        "<b>3. Search Movies or Series:</b>\n"
        "→ Just send a movie name in your linked group.\n"
        "   I’ll fetch results instantly!\n\n"

        "<b>Utility Commands</b>\n"
        "<code>/resetdb</code> – Clean MongoDB database\n"
        "<code>/reindex</code> – Reindex all chat messages\n"
        "<code>/clearcache</code> – Clear Redis cache (specific chat)\n"
        "<code>/restart</code> – Pull latest commits & restart bot\n"
        "<code>/flushredis</code> – Clear <b>entire</b> Redis database\n"
        "<code>/joinuser</code> – Join userbot to a group/channel via link\n\n"

        "<b>Important Notes</b>\n"
        "• Works only in <b>authorized & linked</b> chats\n"
        "• Use <code>/checkbot</code> to verify MongoDB & Redis health\n"
        "• Userbot must be admin in the source channel\n"
        "• Avoid rapid button clicks to prevent FloodWaits\n\n"

        "💡 <i>Tip:</i> Stay organized — keep your chats clean and synced effortlessly!"
    )

    buttons = InlineKeyboardMarkup([
        [InlineKeyboardButton("👨‍💻 Developer", url="https://t.me/thelx0980")]
    ])
    await message.reply_text(
        text,
        reply_markup=buttons,
        link_preview_options=LinkPreviewOptions(is_disabled=True)
    )

@Client.on_message(filters.command("flushredis") & filters.user(AUTHORIZED_USERS))
async def confirm_flush_redis(client, message):
    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Yes, clear all", callback_data=f"confirm_flush_{message.from_user.id}"),
            InlineKeyboardButton("❌ Cancel", callback_data=f"cancel_flush_{message.from_user.id}")
        ]
    ])
    await message.reply_text(
        "⚠️ <b>Are you sure you want to clear the entire Redis database?</b>\n"
        "This will remove <b>ALL</b> cached data for all chats — and cannot be undone!",
        reply_markup=keyboard
    )

@Client.on_callback_query(filters.regex(r"^(confirm_flush|cancel_flush)_(\d+)$"))
async def handle_flush_callback(client, query):
    action = query.matches[0].group(1)
    user_id = int(query.matches[0].group(2))

    if query.from_user.id != user_id:
        return await query.answer("⛔ Not your confirmation request!", show_alert=True)

    if action == "cancel_flush":
        await query.message.edit_text("❌ Redis flush cancelled.")
        return

    try:
        await rdb.flushdb()
        await query.message.edit_text("✅ Successfully cleared the entire Redis database.")
    except Exception as e:
        await query.message.edit_text(f"❌ Error while flushing Redis:\n<code>{e}</code>")
        
@Client.on_message(filters.command("clearcache"))
async def clear_cache_cmd(client, message):
    user_id = message.from_user.id
    if user_id not in AUTHORIZED_USERS:
        return await message.reply_text("🚫 You are not authorized to use this command.")

    parts = message.text.split()
    if len(parts) < 2:
        return await message.reply_text("Usage: `/clearcache <chat_id>`")

    try:
        chat_id = int(parts[1])
    except ValueError:
        return await message.reply_text("❌ Invalid chat ID!")

    msg = await message.reply_text("🧹 Clearing Redis cache, please wait...")

    try:
        deleted = await clear_redis_for_chat(chat_id)
        if deleted == 0:
            await msg.edit_text(f"ℹ️ No Redis keys found for `{chat_id}`.")
        else:
            await msg.edit_text(f"✅ Cleared `{deleted}` Redis cache keys for chat `{chat_id}`.")
    except RPCError as e:
        await msg.edit_text(f"⚠️ Telegram RPC Error: {e}")
    except Exception as e:
        await msg.edit_text(f"❌ Unexpected error: {e}")    
        
@Client.on_message(filters.command("resetdb") & filters.private)
async def resetdb_handler(client, message):
    """Drop full movie database only after confirmation."""
    user_id = message.from_user.id
    if user_id not in AUTHORIZED_USERS:
        return 
        
    s = await message.reply("This will permanently delete all movie data and indexes\n\nType `<code>confirm</code>` to delete")
    try:
        skip_msg = await listen(client, chat_id=message.chat.id, user_id=message.from_user.id, timeout=60)
    except ListenerTimeout:
        await s.delete()
        return await message.reply_text("⏰ Timed out. Reset cancelled.")
    await s.delete()

    try:
        if skip_msg.text.strip().lower() != "confirm":
            return await message.reply("❌ Reset cancelled.")
        msg = await message.reply("🧹 Resetting database... please wait.")
        await collection.drop()            
        await INDEXED_COLL.drop()
        await RESTART_COLL.drop()
        await ensure_indexes()
        await rdb.flushdb()
        await msg.edit_text("✅ Database reset successfully!\nAll data wiped and indexes rebuilt.")

        logger.info("✅ Database reset by user %s", user_id)
    except Exception as e:
        logger.exception("❌ Database reset failed")
        await message.reply_text(f"❌ Reset failed: {e}")


@Client.on_message(filters.command("restart") & filters.user(AUTHORIZED_USERS))
async def restart_bot(client, message):
    """Restart bot using bash script (updates + relaunches)."""
    msg = await message.reply_text("♻️ Restarting bot, please wait...")
    try:
        await add_restart_message(msg.id, message.chat.id)
    except Exception:
        pass

    await asyncio.sleep(2)
    try:
        os.execv("/bin/bash", ["bash", "start.sh"])
    except Exception as e:
        await message.reply_text(f"❌ Failed to restart: {e}")
        
@Client.on_message(filters.command("checkbot") & filters.private)
async def checkbot_handler(client, message):
    """Self-diagnostic command to check bot health and resource usage."""
    user_id = message.from_user.id
    if user_id not in AUTHORIZED_USERS:
        return

    start_time = time.time()
    status_lines = []

    # ---------- MongoDB ----------
    try:
        movies_count = await collection.estimated_document_count()
        linked_count = await INDEXED_COLL.estimated_document_count()
        stats = await collection.database.command("dbStats")

        mongo_storage_raw = stats.get("storageSize", 0) or 0
        mongo_data_raw = stats.get("dataSize", 0) or 0
        mongo_index_raw = stats.get("indexSize", 0) or 0
        coll_count = stats.get("collections", 0) or 0
        db_objects = stats.get("objects", 0) or 0

        mongo_storage = humanize.naturalsize(mongo_storage_raw, binary=True)
        mongo_data = humanize.naturalsize(mongo_data_raw, binary=True)
        mongo_index = humanize.naturalsize(mongo_index_raw, binary=True)
        total_used = mongo_data_raw + mongo_index_raw
        total_used_h = humanize.naturalsize(total_used, binary=True)

        status_lines.append("🟢 MongoDB: Connected")
        status_lines.append(f"   ├─ Movies: {movies_count:,}")
        status_lines.append(f"   ├─ Linked chats: {linked_count:,}")
        status_lines.append(f"   ├─ DB collections: {coll_count}")
        status_lines.append(f"   ├─ DB total docs: {db_objects:,}")
        status_lines.append(f"   ├─ Data size: {mongo_data}")
        status_lines.append(f"   ├─ Index size: {mongo_index}")
        status_lines.append(f"   ├─ Storage size: {mongo_storage}")
        status_lines.append(f"   └─ Data+Index: {total_used_h}")
        # Note: Atlas free (M0) is 512 MiB — only shown as reference, not as hard limit
        status_lines.append("   <i>(Atlas free M0 limit ≈ 512 MiB if applicable)</i>")
    except Exception as e:
        status_lines.append(f"🔴 MongoDB: Failed ({e})")

    # ---------- Redis ----------
    try:
        info = await rdb.info()
        used_memory_raw = info.get("used_memory", 0) or 0
        maxmemory_raw = info.get("maxmemory", 0) or 0
        total_keys = await rdb.dbsize()

        hits = info.get("keyspace_hits", 0) or 0
        misses = info.get("keyspace_misses", 0) or 0
        total_access = hits + misses
        hit_ratio = (hits / total_access * 100) if total_access > 0 else 0.0

        used_memory = humanize.naturalsize(used_memory_raw, binary=True)

        if maxmemory_raw > 0:
            used_percent = (used_memory_raw / maxmemory_raw) * 100
            free_mem = max(maxmemory_raw - used_memory_raw, 0)
            max_mem_h = humanize.naturalsize(maxmemory_raw, binary=True)
            free_mem_h = humanize.naturalsize(free_mem, binary=True)
            mem_line = f"   ├─ Used: {used_memory} / {max_mem_h} ({used_percent:.2f}%)"
            free_line = f"   ├─ Free: {free_mem_h}"
        else:
            # maxmemory = 0 means no limit set (common on many providers)
            mem_line = f"   ├─ Used: {used_memory}"
            free_line = "   ├─ Max memory: not set / unlimited"

        status_lines.append("🟢 Redis: Connected")
        status_lines.append(mem_line)
        status_lines.append(free_line)
        status_lines.append(f"   ├─ Cached keys: {total_keys:,}")
        status_lines.append(f"   └─ Cache hit ratio: {hit_ratio:.2f}%")
    except RedisConnectionError:
        status_lines.append("🔴 Redis: Failed (Connection error)")
    except Exception as e:
        status_lines.append(f"🔴 Redis: Failed ({e})")

    # ---------- Index ----------
    try:
        indexes = await collection.index_information()
        if "movie_text_index" in indexes:
            status_lines.append("🟢 Mongo text index: OK ✅")
        else:
            status_lines.append("🟡 Mongo text index: Missing (run ensure_indexes)")
    except Exception as e:
        status_lines.append(f"🔴 Index check failed: {e}")

    # ---------- Uptime & response ----------
    uptime_sec = int(time.time() - start_uptime)
    days, rem = divmod(uptime_sec, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days:
        uptime_str = f"{days}d {hours}h {mins}m"
    elif hours:
        uptime_str = f"{hours}h {mins}m {secs}s"
    else:
        uptime_str = f"{mins}m {secs}s"

    response_time = round((time.time() - start_time) * 1000, 2)
    status_lines.append(f"⏱ Uptime: {uptime_str}")
    status_lines.append(f"⚙️ Check response: {response_time} ms")

    report = "<b>🤖 Wroxen System Health Report</b>\n\n" + "\n".join(status_lines)
    await message.reply_text(report, parse_mode=enums.ParseMode.HTML)


@Client.on_message(filters.command("joinuser") & filters.user(AUTHORIZED_USERS))
async def joinuser_command(client, message):
    """Make the userbot join a group/channel via invite link or username."""
    args = message.command[1:] if message.command else []
    if not args:
        return await message.reply_text(
            "Usage:\n"
            "<code>/joinuser https://t.me/+xxxxx</code>\n"
            "<code>/joinuser https://t.me/joinchat/xxxxx</code>\n"
            "<code>/joinuser @channelusername</code>\n"
            "<code>/joinuser -100xxxxxxxxxx</code>"
        )

    link = args[0].strip()
    status = await message.reply_text("⏳ Joining with userbot, please wait...")

    userbot = client.USER
    if userbot is None:
        return await status.edit_text("❌ Userbot is not started.")

    async def _format_chat(chat) -> str:
        title = getattr(chat, "title", None) or getattr(chat, "first_name", None) or "Unknown"
        chat_type = getattr(chat, "type", None)
        type_str = str(chat_type).split(".")[-1] if chat_type else "Unknown"
        uname = getattr(chat, "username", None)
        username = f"@{uname}" if uname else "Private"
        return (
            f"<b>Name:</b> {title}\n"
            f"<b>Chat ID:</b> <code>{chat.id}</code>\n"
            f"<b>Type:</b> {type_str}\n"
            f"<b>Username:</b> {username}"
        )

    async def _resolve_chat_after_join():
        """join_chat may return ChatJoinResultSuccess (no .id) — fetch real Chat."""
        try:
            return await userbot.get_chat(link)
        except Exception:
            return None

    try:
        result = await userbot.join_chat(link)

        # Kurigram may return Chat OR ChatJoinResultSuccess / similar wrapper
        chat = result
        if not hasattr(chat, "id"):
            # e.g. ChatJoinResultSuccess — resolve via get_chat
            chat = await _resolve_chat_after_join()

        if chat is not None and hasattr(chat, "id"):
            details = await _format_chat(chat)
            await status.edit_text(f"✅ <b>Successfully joined!</b>\n\n{details}")
        else:
            await status.edit_text(
                "✅ <b>Successfully joined!</b>\n\n"
                f"Link: <code>{link}</code>\n"
                "(Could not fetch chat details — userbot is in the chat.)"
            )

    except UserAlreadyParticipant:
        try:
            chat = await userbot.get_chat(link)
            details = await _format_chat(chat)
            await status.edit_text(f"ℹ️ <b>Already a member</b> of this chat.\n\n{details}")
        except Exception:
            await status.edit_text("ℹ️ Userbot is already a participant of this chat.")

    except UserBannedInChannel:
        await status.edit_text(
            "🚫 <b>Banned</b> from this channel/group.\n"
            "Userbot cannot join."
        )

    except (InviteHashExpired, InviteHashInvalid):
        await status.edit_text(
            "❌ <b>Link expired or invalid.</b>\n"
            "Please generate a fresh invite link."
        )

    except ChannelPrivate:
        await status.edit_text(
            "🔒 <b>Private chat</b> — no access with this link/username."
        )

    except UsernameNotOccupied:
        await status.edit_text("❌ Username does not exist.")

    except UsernameInvalid:
        await status.edit_text("❌ Invalid username.")

    except FloodWait as e:
        wait = getattr(e, "value", None) or getattr(e, "x", None) or "?"
        await status.edit_text(f"⚠️ FloodWait: try again after <b>{wait}</b> seconds.")

    except RPCError as e:
        # Prefer structured error name/message over generic matching
        err_name = type(e).__name__
        err = str(e)
        low = f"{err_name} {err}".lower()

        # Banned first (must come before invite_hash checks)
        if any(x in low for x in (
            "user_banned_in_channel",
            "userbannedinchannel",
            "banned_from_chat",
            "you were banned",
            "user is banned",
            "banned from the channel",
            "banned from the group",
        )) or err_name in ("UserBannedInChannel", "ChannelBanned", "UserBanned"):
            await status.edit_text(
                "🚫 <b>Banned</b> from this channel/group.\n"
                "Userbot cannot join."
            )
        elif any(x in low for x in (
            "invite_hash_expired",
            "invite_hash_invalid",
            "invitehashexpired",
            "invitehashinvalid",
            "expired",
        )) or err_name in ("InviteHashExpired", "InviteHashInvalid"):
            await status.edit_text(
                "❌ <b>Link expired or invalid.</b>\n"
                "Please generate a fresh invite link."
            )
        elif "already" in low and "participant" in low:
            await status.edit_text("ℹ️ Userbot is already a participant of this chat.")
        elif "join_request" in low or "invite_request" in low:
            await status.edit_text(
                "📩 <b>Join request sent.</b>\n"
                "Admin approval is required for this chat."
            )
        else:
            await status.edit_text(
                f"❌ Failed to join:\n"
                f"<code>{err_name}: {err}</code>"
            )

    except Exception as e:
        err_name = type(e).__name__
        await status.edit_text(
            f"❌ Unexpected error:\n<code>{err_name}: {e}</code>"
        )
