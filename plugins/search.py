import json
import hashlib
from html import escape
from bson import ObjectId
from pyrogram import Client, filters, enums
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery, LinkPreviewOptions
from utils.database import get_movies_async as get_movies, is_chat_linked_async
import redis.asyncio as redis
from info import REDIS_HOST, REDIS_PORT, REDIS_USERNAME, REDIS_PASSWORD
from pyrogram.errors import FloodWait, MessageNotModified
import asyncio

rdb = redis.Redis(
    host=REDIS_HOST,
    port=REDIS_PORT,
    username=REDIS_USERNAME,
    password=REDIS_PASSWORD,
    decode_responses=True,
    socket_connect_timeout=5,
    socket_timeout=5,
    retry_on_timeout=True,
)

CACHE_TTL = 600
RESULTS_PER_PAGE = 10
MAX_RESULTS = 500


class JSONEncoder(json.JSONEncoder):
    """Make ObjectId JSON serializable."""
    def default(self, o):
        if isinstance(o, ObjectId):
            return str(o)
        return super().default(o)


def make_cache_key(chat_id: int, query: str) -> str:
    """Generate a unique Redis key for a user's query."""
    raw = f"{chat_id}:{query.strip().lower()}"
    return "movie_search:" + hashlib.md5(raw.encode()).hexdigest()


async def get_cached_results(chat_id: int, query: str):
    """Fetch cached search results from Redis. Returns None on any Redis error."""
    try:
        key = make_cache_key(chat_id, query)
        raw = await rdb.get(key)
        return json.loads(raw) if raw else None
    except Exception:
        return None


async def set_cached_results(chat_id: int, query: str, results: list):
    """
    Cache search results in Redis with a per-chat tracking set.
    Silently skips on Redis errors so search still works via MongoDB.
    """
    try:
        key = make_cache_key(chat_id, query)
        payload = json.dumps({"results": results, "total": len(results)}, cls=JSONEncoder)
        set_key = f"chat_cache_keys:{chat_id}"

        await rdb.setex(key, CACHE_TTL, payload)
        await rdb.sadd(set_key, key)
        # Keep the tracking set alive at least as long as cache entries
        await rdb.expire(set_key, CACHE_TTL + 60)
    except Exception:
        pass


async def clear_redis_for_chat(chat_id: int):
    """
    Efficiently clear all Redis cache entries belonging to a chat.
    Deletes both cache keys and the chat tracking set.
    """
    set_key = f"chat_cache_keys:{chat_id}"
    try:
        keys = await rdb.smembers(set_key)
        if not keys:
            await rdb.delete(set_key)
            return 0

        await rdb.delete(*keys)
        await rdb.delete(set_key)
        return len(keys)
    except Exception:
        return 0
    
@Client.on_message(filters.group & filters.text)
async def search_movie(client, message):
    if not message.from_user:
        return
        
    chat_id = int(message.chat.id)
    query = message.text.strip()
    
    if not query or query.startswith(("/", ".", "!", ",")):
        return
    
    linked = await is_chat_linked_async(chat_id)
    if not linked:
        return
        
    user_id = message.from_user.id

    cache_data = await get_cached_results(chat_id, query)
    if cache_data:
        results = cache_data["results"]
        total = cache_data["total"]
    else:
        mongo_data = await get_movies(chat_id, query, page=1, limit=MAX_RESULTS)
        results = mongo_data["results"]
        total = mongo_data["total"]

        await set_cached_results(chat_id, query, results)

    if not results:
        return 
        
    pages = max(1, (len(results) + RESULTS_PER_PAGE - 1) // RESULTS_PER_PAGE)

    await send_results(
        message, query, chat_id, user_id, 1, results, total, pages,
        edit=False
    )

async def send_results(
    message, query, chat_id, user_id, page,
    all_results, total, pages, edit=False
):
    start = (page - 1) * RESULTS_PER_PAGE
    end = start + RESULTS_PER_PAGE
    movies = all_results[start:end]

    text = f"<b>Results for:</b> <code>{escape(query)}</code>\n"
    text += f"📄 Page {page}/{pages} — Total: {total}\n\n"

    for i, movie in enumerate(movies, start=start + 1):

        title = movie.get("title") or "Unknown"
        year = movie.get("year")
        quality = movie.get("quality")
        print_type = movie.get("print")
        lang = movie.get("lang")
        season = movie.get("season")
        episode = movie.get("episode")
        codec = movie.get("codec")
        link = movie.get("link")

        caption_parts = [title]
        if year: caption_parts.append(f"({year})")
        if quality: caption_parts.append(quality)
        if codec: caption_parts.append(codec)
        if print_type: caption_parts.append(print_type)
        if lang: caption_parts.append(lang)
        if season: caption_parts.append(f"S{str(season).zfill(2)}")
        if episode: caption_parts.append(f"E{str(episode).zfill(2)}")

        caption = " ".join(str(p) for p in caption_parts if p)
        text += f"{i}. <b>{escape(caption)}</b>\n"
        if link:
            text += f"<b>Link:</b> {link}\n\n"

    # Pagination buttons
    buttons = []
    row = []
    if page > 1:
        row.append(
            InlineKeyboardButton("⬅️ Prev", callback_data=f"page|{chat_id}|{query}|{page-1}|{user_id}")
        )
    if page < pages:
        row.append(
            InlineKeyboardButton("Next ➡️", callback_data=f"page|{chat_id}|{query}|{page+1}|{user_id}")
        )
    if row:
        buttons.append(row)

    markup = InlineKeyboardMarkup(buttons) if buttons else None

    try:
        if edit:
            await message.edit_text(
                text,
                reply_markup=markup,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
                parse_mode=enums.ParseMode.HTML
            )
        else:
            await message.reply_text(
                text,
                reply_markup=markup,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
                parse_mode=enums.ParseMode.HTML
            )

    except FloodWait as e:
        raise e
    except MessageNotModified:
        pass
        
@Client.on_callback_query(filters.regex(r"^page\|"))
async def pagination_handler(client, query: CallbackQuery):
    try:
        _, chat_id, search_query, page, owner_id = query.data.split("|", 4)
        chat_id = int(chat_id)
        page = int(page)
        owner_id = int(owner_id)
    except Exception:
        return await query.answer("⚠️ Invalid data.", show_alert=True)
        
    user_id = query.from_user.id
    if not user_id:
        return await query.answer("⚠️ Sorry I Can't Access Your User ID, Your Are Anonymous Admin!", show_alert=True)
        
    if user_id != owner_id:
        return await query.answer("⚠️ Not For You!", show_alert=True)

    cache_data = await get_cached_results(chat_id, search_query)
    if not cache_data:
        return await query.answer("⏳ Cache expired! Please search again.", show_alert=True)

    all_results = cache_data["results"]
    total = cache_data["total"]
    pages = max(1, (len(all_results) + RESULTS_PER_PAGE - 1) // RESULTS_PER_PAGE)

    if page < 1 or page > pages:
        return await query.answer("⚠️ Invalid page.", show_alert=True)

    try:
        await send_results(
            query.message, search_query, chat_id, owner_id, page,
            all_results, total, pages, edit=True
        )
        await query.answer()
    except FloodWait as e:
        return await query.answer(
            f"⚠️ Telegram FloodWait active!\nPlease wait {e.value} seconds before next click.",
            show_alert=True
        )
    except Exception as ex:
        return await query.answer(
            f"❌ Error: {ex}",
            show_alert=True
        )
