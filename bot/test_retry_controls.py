import asyncio
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import bot


class RetryControls(unittest.IsolatedAsyncioTestCase):
    async def test_old_prompt_cannot_clear_new_keyboard(self):
        order = []

        async def clear(**kwargs):
            order.append("clear")

        async def answer(*args):
            await asyncio.sleep(0.01)

        status = NS(chat_id=42, edit_text=AsyncMock(), edit_reply_markup=clear)

        async def wait():
            choice = await bot.request_r2_retry_decision(status, 1, 1)
            order.append(choice)

        with patch.object(bot, "_pending_r2_decisions", {}), patch.object(bot, "user_is_allowed", return_value=True):
            task = asyncio.create_task(wait())
            await asyncio.sleep(0)
            key = next(iter(bot._pending_r2_decisions))
            query = NS(data=f"eh|r2|{key}|retry", answer=answer)
            await bot.handle_r2_retry_decision(NS(callback_query=query, effective_message=status, effective_user=NS(id=1)))
            await asyncio.wait_for(task, 1)
            self.assertEqual(order, ["clear", "retry"])
            self.assertFalse(bot._pending_r2_decisions)

    async def test_phone_stop_targets_current_gallery(self):
        import phone_images
        from contextvars import ContextVar
        gallery = NS(gid="123", token="abc", page_url="url")
        status = NS(chat_id=42, edit_text=AsyncMock())

        async def store(urls, **kw):
            await kw["edit"]("progress")
            button = status.edit_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
            self.assertEqual(button.callback_data, "eh|stop|123|abc|u1")
            self.assertTrue(bot.stop_running_download((42, 1, "123", "abc")))
            self.assertTrue(kw["stop_event"].is_set())
            return {}

        with (patch.object(bot, "_running_downloads", {}),
              patch.object(bot, "_eh_owner", ContextVar("owner", default=1)),
              patch.object(bot, "_eh_gallery_job", ContextVar("job", default=("123", "abc"))),
              patch.object(bot.r2, "r2_settings", return_value=None),
              patch.object(bot.r2, "b2_settings", return_value=None),
              patch.object(phone_images, "public_base", return_value="https://img.example"),
              patch.object(phone_images, "store_with_progress", store)):
            with self.assertRaises(bot.R2UploadStopped):
                await bot.host_on_r2(["a"], gallery, "view", status, user_id=1, archive_only=True)
            self.assertFalse(bot._running_downloads)
