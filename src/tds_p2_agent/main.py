"""Main daemon: 5-minute /games refresher + real-time Telegram listener for @tdsiitmbot and P2 group."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import sys
from typing import Any

from telethon import events

from .agent import Project2Agent
from .config import Settings
from .llm import LLMClient
from .state import StateStore
from .telegram_bridge import TelegramBridge, build_client, format_telethon_message
from .tools import ToolExecutor

logger = logging.getLogger("tds_p2_agent")


def compute_games_fingerprint(messages: list[dict[str, Any]]) -> str:
    """Hash only the latest /games bot reply (after the most recent user message) so history sliding never triggers false polls."""
    last_user_idx = -1
    for idx, m in enumerate(messages):
        if not m.get("sender_is_bot"):
            last_user_idx = idx

    tail = messages[last_user_idx + 1 :] if last_user_idx >= 0 else messages[-1:]
    bot_msgs = [m for m in tail if m.get("sender_is_bot")]
    if not bot_msgs:
        bot_msgs = [m for m in messages if m.get("sender_is_bot")][-1:]

    relevant = [
        {
            "text": m.get("text", ""),
            "buttons": [b.get("text", "") for b in m.get("buttons", [])],
        }
        for m in bot_msgs
    ]
    raw = json.dumps(relevant, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def has_in_progress_games(games: dict[str, Any]) -> bool:
    return any(isinstance(v, dict) and v.get("status") == "in_progress" for v in games.values())


class AgentRunner:
    """Coordinates periodic polling and real-time Telegram events without dropping mid-turn messages."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.state = StateStore(settings.data_dir / "state.json")
        self.client = build_client(settings)
        self.bridge = TelegramBridge(self.client, settings)
        self.llm = LLMClient(settings)
        self.executor = ToolExecutor(settings, self.bridge, self.state)
        self.agent = Project2Agent(settings, self.llm, self.executor, self.state)
        self._agent_lock = asyncio.Lock()
        self._pending_event = asyncio.Event()
        self._pending_reasons: list[dict[str, Any]] = []
        self._suppress_dm_during_poll_or_turn = False
        self._last_group_msg_id: int = 0

    async def start(self, run_once: bool = False, trigger_test_agent: bool = False) -> None:
        await self.client.start()
        await self.bridge.initialize()

        if self.bridge.group_entity is not None:
            recent_group = await self.bridge.get_recent_messages("group", limit=1)
            if recent_group:
                self._last_group_msg_id = int(recent_group[-1]["id"])

        try:
            if trigger_test_agent:
                await self._run_test_agent()
                return

            if run_once:
                await self._poll_once(force_agent=True)
                return

            self._register_listeners()
            logger.info(
                "Agent running 24/7. Polling /games every %ds and listening to @%s + '%s'.",
                self.settings.poll_interval_seconds,
                self.settings.bot_username,
                self.settings.p2_group_title,
            )

            tasks = [
                self._poll_loop(),
                self._realtime_worker(),
                self.client.run_until_disconnected(),
            ]
            port_raw = (os.getenv("PORT") or "").strip()
            if port_raw:
                tasks.append(self._health_server(int(port_raw)))

            await asyncio.gather(*tasks)
        finally:
            await self.llm.close()
            await self.client.disconnect()

    def _register_listeners(self) -> None:
        bot_id = getattr(self.bridge.bot_entity, "id", None)
        group_id = getattr(self.bridge.group_entity, "id", None)

        @self.client.on(events.NewMessage(chats=self.bridge.bot_entity))
        async def on_bot_dm(event: events.NewMessage.Event) -> None:
            if self._suppress_dm_during_poll_or_turn:
                return
            msg = format_telethon_message(event.message)
            if not msg.sender_is_bot and getattr(event.message, "out", False):
                return
            if not msg.sender_is_bot:
                return
            logger.info("Real-time DM from @%s (msg %d)", self.settings.bot_username, msg.id)
            self._queue_realtime("realtime_bot_dm", msg.to_dict())

        if self.bridge.group_entity is not None:

            @self.client.on(events.NewMessage(chats=self.bridge.group_entity))
            async def on_group_msg(event: events.NewMessage.Event) -> None:
                # Never drop incoming group messages (e.g. a teammate sharing a fragment while agent lock is held).
                msg = format_telethon_message(event.message)
                sender_id = getattr(event.message, "sender_id", None)
                if sender_id == self.bridge.me_id or getattr(event.message, "out", False):
                    self._last_group_msg_id = max(self._last_group_msg_id, msg.id)
                    return
                if bot_id is not None and sender_id == bot_id:
                    reason = "realtime_group_bot_message"
                elif group_id is not None:
                    reason = "realtime_group_teammate_message"
                else:
                    reason = "realtime_group_message"
                logger.info("Real-time group message in P2 group from %s (msg %d)", msg.sender, msg.id)
                self._queue_realtime(reason, msg.to_dict())

    def _queue_realtime(self, reason: str, payload: dict[str, Any]) -> None:
        msg_id = payload.get("id")
        if any(ev["reason"] == reason and ev["message"].get("id") == msg_id for ev in self._pending_reasons):
            return
        self._pending_reasons.append({"reason": reason, "message": payload})
        self._pending_event.set()

    async def _realtime_worker(self) -> None:
        while True:
            await self._pending_event.wait()
            # Small debounce window so burst messages (e.g. bot + teammate) batch together.
            await asyncio.sleep(3.0)
            self._pending_event.clear()
            batch = self._pending_reasons[:]
            self._pending_reasons.clear()
            if not batch:
                continue
            async with self._agent_lock:
                self._suppress_dm_during_poll_or_turn = True
                try:
                    summary = await self.agent.handle_event("realtime_messages", {"events": batch})
                    logger.info("Realtime agent summary: %s", summary)
                    for ev in batch:
                        if "group" in ev["reason"]:
                            self._last_group_msg_id = max(self._last_group_msg_id, int(ev["message"].get("id", 0)))
                except Exception:
                    logger.exception("Error handling realtime event batch")
                finally:
                    self._suppress_dm_during_poll_or_turn = False

    async def _poll_loop(self) -> None:
        await asyncio.sleep(2.0)
        while True:
            try:
                await self._poll_once(force_agent=False)
            except Exception:
                logger.exception("Error during 5-minute /games poll")
            await asyncio.sleep(self.settings.poll_interval_seconds)

    async def _poll_once(self, force_agent: bool = False) -> None:
        async with self._agent_lock:
            self._suppress_dm_during_poll_or_turn = True
            try:
                logger.info("Refreshing games menu on @%s...", self.settings.bot_username)
                messages = await self.bridge.poll_games_menu()
                fp = compute_games_fingerprint(messages)
                prev_fp = self.state.get_last_games_fingerprint()
                self.state.record_poll(fp)

                group_wake_messages: list[dict[str, Any]] = []
                if self.bridge.group_entity is not None and has_in_progress_games(self.state.all_games()):
                    recent_group = await self.bridge.get_recent_messages("group", limit=10)
                    new_group = [m for m in recent_group if int(m["id"]) > self._last_group_msg_id]
                    if new_group:
                        group_wake_messages = new_group
                        self._last_group_msg_id = max(int(m["id"]) for m in new_group)

                if not force_agent and prev_fp == fp and not group_wake_messages:
                    logger.info("Poll check complete: games menu unchanged (fingerprint=%s). Skipping LLM call.", fp)
                    return

                logger.info(
                    "Games menu changed or active group update (fp=%s -> %s, new_group=%d). Invoking agent...",
                    prev_fp,
                    fp,
                    len(group_wake_messages),
                )
                payload: dict[str, Any] = {"fingerprint": fp, "recent_bot_messages": messages}
                if group_wake_messages:
                    payload["new_group_messages"] = group_wake_messages
                summary = await self.agent.handle_event("scheduled_games_poll", payload)
                logger.info("Poll agent summary: %s", summary)
            finally:
                self._suppress_dm_during_poll_or_turn = False

    async def _run_test_agent(self) -> None:
        async with self._agent_lock:
            self._suppress_dm_during_poll_or_turn = True
            try:
                logger.info("Sending /test_agent to @%s...", self.settings.bot_username)
                res = await self.bridge.send_message("bot", "/test_agent", wait_seconds=3.5)
                summary = await self.agent.handle_event("manual_test_agent", res)
                logger.info("/test_agent summary: %s", summary)
            finally:
                self._suppress_dm_during_poll_or_turn = False

    async def _health_server(self, port: int) -> None:
        """Minimal HTTP health endpoint when a PaaS sets PORT."""

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                await reader.read(1024)
                body = b'{"status":"ok"}\n'
                headers = (
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                )
                writer.write(headers + body)
                await writer.drain()
            finally:
                writer.close()

        server = await asyncio.start_server(handle, "0.0.0.0", port)
        logger.info("Health endpoint listening on 0.0.0.0:%d", port)
        async with server:
            await server.serve_forever()


def _setup_logging(data_dir: Any) -> None:
    log_file = data_dir / "agent.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(log_file, encoding="utf-8"),
        ],
    )


def cli() -> None:
    parser = argparse.ArgumentParser(description="Autonomous AI agent for IITM TDS 2026-09 Project 2")
    parser.add_argument("--once", action="store_true", help="Run a single /games check and exit")
    parser.add_argument("--test-agent", action="store_true", help="Send /test_agent to @tdsiitmbot and solve it")
    parser.add_argument("--dry-run", action="store_true", help="Log outgoing Telegram messages/clicks without sending")
    args = parser.parse_args()

    settings = Settings.load()
    if args.dry_run:
        settings = Settings(**{**settings.__dict__, "dry_run": True})

    _setup_logging(settings.data_dir)
    runner = AgentRunner(settings)
    try:
        asyncio.run(runner.start(run_once=args.once, trigger_test_agent=args.test_agent))
    except KeyboardInterrupt:
        logger.info("Shutting down on keyboard interrupt.")


if __name__ == "__main__":
    cli()
