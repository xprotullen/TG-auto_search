"""Lightweight client.listen() replacement (no kurimod needed)."""
import asyncio
from typing import Optional, Union

from pyrogram import Client, filters
from pyrogram.handlers import MessageHandler
from pyrogram.types import Message
from pyrogram import StopPropagation


class ListenerTimeout(Exception):
    """Raised when listen() times out."""


async def listen(
    client: Client,
    chat_id: Union[int, str],
    user_id: Optional[Union[int, str]] = None,
    timeout: Optional[float] = None,
) -> Message:
    """
    Wait for the next message in `chat_id` (optionally from `user_id`).

    Compatible drop-in for the old pyromod / kurimod Client.listen API
    used by this project.
    """
    loop = asyncio.get_running_loop()
    future: asyncio.Future = loop.create_future()

    async def _handler(c: Client, message: Message):
        if not future.done():
            future.set_result(message)
        # Prevent other handlers from also processing this message
        raise StopPropagation

    # Build filter
    f = filters.chat(chat_id)
    if user_id is not None:
        f = f & filters.user(user_id)

    handler = MessageHandler(_handler, f)
    # group=-1 so it runs before normal handlers
    client.add_handler(handler, group=-1)

    try:
        if timeout is not None:
            return await asyncio.wait_for(future, timeout=timeout)
        return await future
    except asyncio.TimeoutError:
        raise ListenerTimeout from None
    finally:
        client.remove_handler(handler, group=-1)
