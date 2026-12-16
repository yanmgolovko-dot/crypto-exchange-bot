"""One private Telegram panel per user. Do not edit receipts or admin notifications."""

import asyncio
import html
import re
import logging
import secrets
from contextvars import ContextVar
from weakref import WeakValueDictionary

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto

log = logging.getLogger(__name__)
current = ContextVar("client_panel", default=None)
_locks = WeakValueDictionary()


def panel_lock(bot_id, uid):
    return _locks.setdefault((bot_id, uid), asyncio.Lock())


def button(label, action):
    return InlineKeyboardButton(text=label, callback_data=action)


def keyboard(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[[button(*item) for item in row] for row in rows])


async def retire_panel(bot, uid, mid):
    """Only retire the previous tracked panel after its replacement was saved."""
    try:
        await bot.delete_message(chat_id=uid, message_id=mid)
    except TelegramAPIError:
        try:
            await bot.edit_message_reply_markup(chat_id=uid, message_id=mid, reply_markup=None)
        except TelegramAPIError:
            log.info("Previous panel already unavailable")


class Panel:
    def __init__(self, bot, uid, repo, data):
        self.bot = bot
        self.uid = uid
        self.repo = repo
        self.data = data
        self.rendered = False
        self.move_to_bottom = False
        self.watch = None

    @classmethod
    async def load(cls, bot, uid, repo):
        return cls(bot, uid, repo, await repo.load(bot.id, uid))

    async def save(self):
        await self.repo.save(self.bot.id, self.uid, self.data)

    def decode(self, callback):
        if callback.message.message_id != self.data.get("message"):
            return None
        return self.data.get("actions", {}).get(callback.data)

    def markup(self, source, scene):
        rows = [list(row) for row in source.inline_keyboard] if source else []
        names = {b.callback_data for row in rows for b in row}
        if scene != "home" and not names.intersection(
            {"user_back_main", "ticket_back_main", "reviews_back_main"}
        ):
            rows.append([button("⌂ Главное меню", "user_back_main")])
        # Do not place coupon codes, wallet addresses or draft IDs into callback_data.
        version = secrets.token_hex(6)
        mapping = {}
        # A burst of digit presses can arrive before Telegram paints the updated amount.
        # Reuse digit tokens only while the same keypad is open. Submit always rotates.
        previous = {v: k for k, v in self.data.get("actions", {}).items()}
        same_pad = "keypad:ok" in names and (names | {"user_back_main"}) == set(previous)
        for row in rows:
            for i, b in enumerate(row):
                if b.callback_data:
                    token = f"g:{version}:{len(mapping)}"
                    if same_pad and b.callback_data.startswith("keypad:") and b.callback_data != "keypad:ok":
                        token = previous[b.callback_data]
                    mapping[token] = b.callback_data
                    row[i] = b.model_copy(update={"callback_data": token})
        return InlineKeyboardMarkup(inline_keyboard=rows), mapping

    async def show_page(self, number):
        scene, pages, raw = self.data["pages"]
        markup = InlineKeyboardMarkup.model_validate(raw) if raw else InlineKeyboardMarkup(inline_keyboard=[])
        controls = []
        if number:
            controls.append(button("‹ Назад", f"page:{number - 1}"))
        if number + 1 < len(pages):
            controls.append(button("Далее ›", f"page:{number + 1}"))
        markup.inline_keyboard.insert(0, controls)
        text = f"{number + 1} / {len(pages)}\n\n{pages[number]}"
        return await self.draw(scene, text, markup, parse_mode=None, paging=True)

    async def draw(
        self, scene, text, reply_markup=None, parse_mode="HTML", *, custom_photo=None, paging=False
    ):
        from bot.utils.cards import _photo, _remember, _files

        if not paging:
            self.data.pop("pages", None)
            if len(text.encode("utf-16-le")) > 2048 and scene in {"profile", "reviews", "help", "bonus"}:
                plain = html.unescape(re.sub(r"<[^>]*>", "", text)) if parse_mode == "HTML" else text
                pages = []
                while plain:
                    end = min(len(plain), 960)
                    while len(plain[:end].encode("utf-16-le")) > 1920:
                        end -= 32
                    if end < len(plain):
                        split = plain.rfind("\n", end // 2, end)
                        if split >= 0:
                            end = split + 1
                    pages.append(plain[:end])
                    plain = plain[end:]
                if pages:
                    raw = reply_markup.model_dump(mode="json", exclude_none=True) if reply_markup else None
                    self.data["pages"] = [scene, pages, raw]
                    return await self.show_page(0)
        markup, actions = self.markup(reply_markup, scene)
        old_id = self.data.get("message")
        photo = custom_photo or _photo(self.bot, scene, text)
        if self.data.get("order_focus") and self.watch is None:
            self.data.pop("order_focus", None)
        opts = dict(chat_id=self.uid, reply_markup=markup)
        result = None
        if old_id and not self.move_to_bottom:
            try:
                if photo:
                    result = await self.bot.edit_message_media(
                        message_id=old_id,
                        **opts,
                        media=InputMediaPhoto(media=photo, caption=text, parse_mode=parse_mode),
                    )
                elif not self.data.get("photo"):
                    result = await self.bot.edit_message_text(
                        message_id=old_id, **opts, text=text, parse_mode=parse_mode
                    )
            except (TelegramBadRequest, OSError):
                # If Telegram cannot edit a deleted message, create one replacement.
                _files.pop((self.bot.id, scene), None)
        if not result and photo:
            try:
                result = await self.bot.send_photo(photo=photo, caption=text, parse_mode=parse_mode, **opts)
            except (TelegramBadRequest, OSError):
                _files.pop((self.bot.id, scene), None)
                photo = None
        if not result:
            result = await self.bot.send_message(text=text, parse_mode=parse_mode, **opts)
        if photo and not custom_photo:
            _remember(self.bot, scene, result)
        new_id = getattr(result, "message_id", old_id)
        self.data.update(message=new_id, actions=actions, scene=scene, photo=bool(photo), watch=self.watch)
        self.rendered = True
        self.move_to_bottom = False
        await self.save()
        if old_id and old_id != new_id:
            await retire_panel(self.bot, self.uid, old_id)
        return result

    async def change_buttons(self, source):
        markup, actions = self.markup(source, self.data["scene"])
        await self.bot.edit_message_reply_markup(
            chat_id=self.uid, message_id=self.data["message"], reply_markup=markup
        )
        self.data.update(actions=actions, watch=None)
        await self.save()
