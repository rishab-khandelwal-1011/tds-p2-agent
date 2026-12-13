"""Telethon client wrapper for reading, replying, and clicking buttons as the user."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.custom.message import Message
from telethon.tl.types import MessageEntityTextUrl, MessageEntityUrl

from .config import Settings

logger = logging.getLogger(__name__)


@dataclass
class FormattedMessage:
    id: int
    date: str
    sender: str
    sender_is_bot: bool
    reply_to_msg_id: int | None
    text: str
    urls: list[str]
    buttons: list[dict[str, Any]]
    has_media: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "date": self.date,
            "sender": self.sender,
            "sender_is_bot": self.sender_is_bot,
            "reply_to_msg_id": self.reply_to_msg_id,
            "text": self.text,
            "urls": self.urls,
            "buttons": self.buttons,
            "has_media": self.has_media,
        }


def build_client(settings: Settings) -> TelegramClient:
    """Create a Telethon client from StringSession (preferred for cloud) or local session file."""
    if settings.telegram_session:
        session: Any = StringSession(settings.telegram_session)
    else:
        session = str(settings.telegram_session_file)
    return TelegramClient(session, settings.telegram_api_id, settings.telegram_api_hash)


def format_telethon_message(msg: Message) -> FormattedMessage:
    """Extract readable text, URLs, reply target, and inline buttons from a Telethon Message."""
    text = msg.raw_text or ""
    urls: list[str] = []
    if msg.entities:
        for ent in msg.entities:
            if isinstance(ent, MessageEntityTextUrl) and ent.url:
                urls.append(ent.url)
            elif isinstance(ent, MessageEntityUrl):
                snippet = text[ent.offset : ent.offset + ent.length]
                if snippet:
                    urls.append(snippet)

    buttons: list[dict[str, Any]] = []
    if msg.buttons:
        for r_idx, row in enumerate(msg.buttons):
            for c_idx, btn in enumerate(row):
                buttons.append(
                    {
                        "row": r_idx,
                        "col": c_idx,
                        "text": getattr(btn, "text", "") or "",
                        "url": getattr(btn, "url", None),
                    }
                )

    sender_name = "unknown"
    sender_is_bot = False
    sender = msg.sender
    if sender is not None:
        first = getattr(sender, "first_name", "") or ""
        last = getattr(sender, "last_name", "") or ""
        uname = getattr(sender, "username", "") or ""
        sender_is_bot = bool(getattr(sender, "bot", False))
        full = " ".join(part for part in (first, last) if part).strip()
        sender_name = f"{full} (@{uname})".strip() if uname else (full or str(sender.id))

    reply_to = None
    if msg.reply_to is not None:
        reply_to = getattr(msg.reply_to, "reply_to_msg_id", None)

    return FormattedMessage(
        id=msg.id,
        date=msg.date.isoformat() if msg.date else "",
        sender=sender_name,
        sender_is_bot=sender_is_bot,
        reply_to_msg_id=reply_to,
        text=text,
        urls=list(dict.fromkeys(urls)),
        buttons=buttons,
        has_media=bool(msg.media and not getattr(msg.media, "webpage", None)),
    )


def _find_button(buttons: Any, button_text: str) -> tuple[tuple[int, int], str] | None:
    """Locate an inline button position by exact (then substring) case-insensitive text."""
    if not buttons:
        return None
    wanted = button_text.strip().casefold()
    for exact in (True, False):
        for r_idx, row in enumerate(buttons):
            for c_idx, btn in enumerate(row):
                label = (getattr(btn, "text", "") or "").strip()
                if (label.casefold() == wanted) if exact else (wanted in label.casefold()):
                    return (r_idx, c_idx), label
    return None


class TelegramBridge:
    """High-level interface for interacting with @tdsiitmbot and the P2 group."""

    def __init__(self, client: TelegramClient, settings: Settings) -> None:
        self.client = client
        self.settings = settings
        self.bot_entity: Any = None
        self.group_entity: Any = None
        self.me_id: int | None = None

    async def initialize(self) -> None:
        me = await self.client.get_me()
        self.me_id = me.id
        self.bot_entity = await self.client.get_entity(self.settings.bot_username)
        self.group_entity = await self._resolve_group()
        logger.info(
            "Telegram initialized as %s (bot=@%s, group=%s, group_id=%s)",
            getattr(me, "username", me.id),
            self.settings.bot_username,
            getattr(self.group_entity, "title", None) if self.group_entity else "NOT FOUND",
            getattr(self.group_entity, "id", None) if self.group_entity else None,
        )

    async def _resolve_group(self) -> Any:
        target_id = self.settings.p2_group_id
        target_title = self.settings.p2_group_title.casefold()

        # Populate Telethon's entity cache via iter_dialogs() (needed for fresh StringSession on cloud).
        dialogs = [d async for d in self.client.iter_dialogs()]

        if target_id is not None:
            for d in dialogs:
                ent_id = getattr(d.entity, "id", None)
                if d.id == target_id or ent_id == abs(target_id):
                    return d.entity
            try:
                return await self.client.get_entity(target_id)
            except Exception as exc:
                logger.warning("Could not resolve P2_GROUP_ID=%s (%s); falling back to title", target_id, exc)

        for d in dialogs:
            if d.is_group and (d.title or "").strip().casefold() == target_title:
                return d.entity
        for d in dialogs:
            if d.is_group and target_title in (d.title or "").casefold():
                return d.entity
        return None

    def _resolve_target(self, target: str) -> Any:
        normalized = target.strip().lower()
        if normalized in {"bot", "dm", f"@{self.settings.bot_username.lower()}", self.settings.bot_username.lower()}:
            if self.bot_entity is None:
                raise RuntimeError("Bot entity is not initialized")
            return self.bot_entity
        if normalized in {"group", "p2_group", "p2"}:
            if self.group_entity is None:
                raise RuntimeError(
                    f"P2 group '{self.settings.p2_group_title}' not found. Set P2_GROUP_ID in .env if needed."
                )
            return self.group_entity
        raise ValueError(f"Unknown Telegram target '{target}'. Use 'bot' or 'group'.")

    async def get_recent_messages(self, target: str, limit: int = 15) -> list[dict[str, Any]]:
        entity = self._resolve_target(target)
        msgs = await self.client.get_messages(entity, limit=min(max(limit, 1), 50))
        formatted = [format_telethon_message(m).to_dict() for m in reversed(msgs)]
        return formatted

    async def send_message(
        self,
        target: str,
        text: str,
        reply_to: int | None = None,
        wait_seconds: float = 2.0,
    ) -> dict[str, Any]:
        entity = self._resolve_target(target)
        if self.settings.dry_run:
            logger.info("[DRY_RUN] Would send to %s (reply_to=%s): %s", target, reply_to, text)
            return {"dry_run": True, "target": target, "text": text, "reply_to": reply_to}

        sent = await self.client.send_message(entity, text, reply_to=reply_to)
        if wait_seconds > 0:
            await asyncio.sleep(min(wait_seconds, 10.0))
        recent = await self.get_recent_messages(target, limit=5)
        return {
            "sent_message_id": sent.id,
            "target": target,
            "recent_messages": recent,
        }

    async def click_button(
        self,
        target: str,
        message_id: int,
        button_text: str,
        wait_seconds: float = 2.5,
    ) -> dict[str, Any]:
        entity = self._resolve_target(target)
        msg = await self.client.get_messages(entity, ids=message_id)
        if msg is None:
            raise ValueError(f"Message {message_id} not found in {target}")
        if not msg.buttons:
            raise ValueError(f"Message {message_id} has no inline buttons")

        found = _find_button(msg.buttons, button_text)
        if found is None:
            available = [getattr(b, "text", "") for row in msg.buttons for b in row]
            raise ValueError(f"Button '{button_text}' not found. Available: {available}")
        match_pos, matched_label = found

        if self.settings.dry_run:
            logger.info("[DRY_RUN] Would click button '%s' on msg %s in %s", matched_label, message_id, target)
            return {"dry_run": True, "clicked": matched_label, "message_id": message_id}

        callback_res = await msg.click(match_pos[0], match_pos[1])
        if wait_seconds > 0:
            await asyncio.sleep(min(wait_seconds, 10.0))

        recent = await self.get_recent_messages(target, limit=6)
        return {
            "clicked": matched_label,
            "callback_message": getattr(callback_res, "message", None),
            "recent_messages": recent,
        }

    async def download_attachment(self, target: str, message_id: int, filename: str | None = None) -> dict[str, Any]:
        entity = self._resolve_target(target)
        msg = await self.client.get_messages(entity, ids=message_id)
        if msg is None or not msg.media:
            raise ValueError(f"Message {message_id} in {target} has no downloadable media")

        dest: Path
        if filename:
            safe_name = Path(filename).name
            dest = (self.settings.workspace_dir / safe_name).resolve()
        else:
            dest = self.settings.workspace_dir

        saved = await self.client.download_media(msg, file=str(dest))
        return {"saved_path": str(saved)}

    async def poll_games_menu(self) -> list[dict[str, Any]]:
        """Refresh the existing /games menu in-place without sending a new /games message, falling back to /games only when needed."""
        bot = self._resolve_target("bot")
        recent_raw = await self.client.get_messages(bot, limit=25)

        for label in ("Refresh games", "Back to games"):
            for msg in recent_raw:
                if getattr(msg, "out", False):
                    continue
                found = _find_button(getattr(msg, "buttons", None), label)
                if found is None:
                    continue
                pos, matched = found
                try:
                    logger.info("Clicking '%s' in-place on msg %d", matched, msg.id)
                    await msg.click(pos[0], pos[1])
                    await asyncio.sleep(2.5)
                    updated = await self.client.get_messages(bot, ids=msg.id)
                    if updated is not None:
                        item = format_telethon_message(updated).to_dict()
                        item["sender_is_bot"] = True
                        return [item]
                except Exception as exc:
                    logger.warning("In-place '%s' click failed on msg %d (%s); falling back.", matched, msg.id, exc)
                break

        logger.info("No refreshable games message found; sending /games once to create one.")
        await self.client.send_message(bot, "/games")
        await asyncio.sleep(3.0)
        return await self.get_recent_messages("bot", limit=8)
