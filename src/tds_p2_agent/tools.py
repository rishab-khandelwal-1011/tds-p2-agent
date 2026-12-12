"""Tool definitions and sandboxed execution for the TDS Project 2 agent."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

import httpx

from .config import Settings
from .state import StateStore
from .telegram_bridge import TelegramBridge

# Rotation schedule agreed in IITM TDS P2 group (1 + 0.5 + 0 = 1.5 marks per round).
SPLIT_MARKS_ROTATION: dict[int, dict[str, float]] = {
    1: {"Karthik Enumula": 1.0, "Rishab Khandelwal": 0.5, "Varshini": 0.0},
    2: {"Karthik Enumula": 0.0, "Rishab Khandelwal": 1.0, "Varshini": 0.5},
    3: {"Karthik Enumula": 0.5, "Rishab Khandelwal": 0.0, "Varshini": 1.0},
}

_SECRET_ENV_PATTERNS = re.compile(
    r"(TELEGRAM_|LLM_|OPENAI_|OPENROUTER_|GEMINI_|ANTHROPIC_|API_KEY|SESSION|TOKEN|SECRET|PASSWORD)",
    re.IGNORECASE,
)


def compute_split_marks_round(round_number: int, student_name: str = "Rishab Khandelwal") -> dict[str, Any]:
    """Return the agreed split for any 1-indexed rotation round."""
    if round_number < 1:
        raise ValueError("round_number must be >= 1")
    cycle_round = ((round_number - 1) % 3) + 1
    shares = SPLIT_MARKS_ROTATION[cycle_round]
    my_share = shares.get(student_name)
    if my_share is None:
        for name, val in shares.items():
            if student_name.casefold() in name.casefold() or name.casefold() in student_name.casefold():
                my_share = val
                break
    return {
        "round_number": round_number,
        "cycle_round": cycle_round,
        "shares": shares,
        "student_name": student_name,
        "student_share": my_share,
    }


def _sanitized_env() -> dict[str, str]:
    """Strip secrets from child Python subprocess environment."""
    return {k: v for k, v in os.environ.items() if not _SECRET_ENV_PATTERNS.search(k)}


def _resolve_workspace_path(workspace_dir: Path, rel_path: str) -> Path:
    candidate = (workspace_dir / rel_path).resolve()
    ws = workspace_dir.resolve()
    if candidate != ws and not candidate.is_relative_to(ws):
        raise ValueError(f"Path '{rel_path}' escapes workspace directory")
    return candidate


TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "tg_get_messages",
        "description": "Read recent messages (including message IDs, text, URLs, and inline buttons) from 'bot' (@tdsiitmbot DM) or 'group' (IITM TDS P2 group).",
        "parameters": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "enum": ["bot", "group"]},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 15},
            },
            "required": ["target"],
        },
    },
    {
        "name": "tg_send_message",
        "description": "Send a text message or slash command from the user's Telegram account to 'bot' or 'group', optionally replying to a specific message_id, and return the latest messages.",
        "parameters": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "enum": ["bot", "group"]},
                "text": {"type": "string"},
                "reply_to": {"type": "integer"},
                "wait_seconds": {"type": "number", "minimum": 0, "maximum": 10, "default": 2.5},
            },
            "required": ["target", "text"],
        },
    },
    {
        "name": "tg_click_button",
        "description": "Click an inline keyboard button on a message in 'bot' or 'group' by matching button text (e.g. 'Open Participation Guess 2', 'Refresh games') and return recent messages.",
        "parameters": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "enum": ["bot", "group"]},
                "message_id": {"type": "integer"},
                "button_text": {"type": "string"},
                "wait_seconds": {"type": "number", "minimum": 0, "maximum": 10, "default": 2.5},
            },
            "required": ["target", "message_id", "button_text"],
        },
    },
    {
        "name": "tg_download_attachment",
        "description": "Download media/file attached to a Telegram message into the agent workspace.",
        "parameters": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "enum": ["bot", "group"]},
                "message_id": {"type": "integer"},
                "filename": {"type": "string"},
            },
            "required": ["target", "message_id"],
        },
    },
    {
        "name": "http_fetch",
        "description": "Make an HTTP request (GET/POST/etc.) to read web pages, JSON APIs, or datasets referenced by a task.",
        "parameters": {
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "method": {"type": "string", "default": "GET"},
                "headers": {"type": "object"},
                "body": {"type": "string"},
            },
            "required": ["url"],
        },
    },
    {
        "name": "run_python",
        "description": "Execute Python 3 code in the isolated workspace directory to compute answers, parse data, or test solutions.",
        "parameters": {
            "type": "object",
            "properties": {
                "code": {"type": "string"},
                "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 60, "default": 30},
            },
            "required": ["code"],
        },
    },
    {
        "name": "workspace_list",
        "description": "List files inside the agent workspace directory.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "workspace_read",
        "description": "Read a text file from the workspace directory.",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
    {
        "name": "workspace_write",
        "description": "Write a text file into the workspace directory.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "state_get",
        "description": "Read a persistent state value or all handled games from state.json.",
        "parameters": {
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "Optional key; omit to return all kv values and handled games."},
            },
        },
    },
    {
        "name": "state_set",
        "description": "Save a persistent key-value pair in state.json (e.g. split_marks_last_completed_round).",
        "parameters": {
            "type": "object",
            "properties": {
                "key": {"type": "string"},
                "value": {},
            },
            "required": ["key", "value"],
        },
    },
    {
        "name": "mark_game_handled",
        "description": "Record a game's status in persistent state so it is not re-attempted unnecessarily on future 5-minute polls.",
        "parameters": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Short canonical game slug, e.g. 'split-marks-r2' or 'attendance'."},
                "status": {"type": "string", "enum": ["completed", "attempted", "skipped", "in_progress"]},
                "summary": {"type": "string"},
            },
            "required": ["slug", "status", "summary"],
        },
    },
    {
        "name": "split_marks_next_share",
        "description": "Compute the exact agreed Split the Marks rotation share for Rishab, Karthik, and Varshini for a given round number (or next round after split_marks_last_completed_round).",
        "parameters": {
            "type": "object",
            "properties": {
                "round_number": {"type": "integer", "minimum": 1},
            },
        },
    },
]


class ToolExecutor:
    """Dispatches tool calls from the LLM cleanly and safely."""

    def __init__(self, settings: Settings, bridge: TelegramBridge, state: StateStore) -> None:
        self.settings = settings
        self.bridge = bridge
        self.state = state

    async def execute(self, name: str, args: dict[str, Any]) -> str:
        try:
            result = await self._dispatch(name, args or {})
        except Exception as exc:
            result = {"error": f"{type(exc).__name__}: {exc}"}
        text = json.dumps(result, ensure_ascii=False, default=str)
        if len(text) > 16000:
            text = text[:16000] + "... [truncated]"
        return text

    async def _dispatch(self, name: str, args: dict[str, Any]) -> Any:
        if name == "tg_get_messages":
            return await self.bridge.get_recent_messages(
                target=args["target"],
                limit=int(args.get("limit", 15)),
            )

        if name == "tg_send_message":
            return await self.bridge.send_message(
                target=args["target"],
                text=str(args["text"]),
                reply_to=int(args["reply_to"]) if args.get("reply_to") is not None else None,
                wait_seconds=float(args.get("wait_seconds", 2.5)),
            )

        if name == "tg_click_button":
            return await self.bridge.click_button(
                target=args["target"],
                message_id=int(args["message_id"]),
                button_text=str(args["button_text"]),
                wait_seconds=float(args.get("wait_seconds", 2.5)),
            )

        if name == "tg_download_attachment":
            return await self.bridge.download_attachment(
                target=args["target"],
                message_id=int(args["message_id"]),
                filename=args.get("filename"),
            )

        if name == "http_fetch":
            url = str(args["url"])
            method = str(args.get("method", "GET")).upper()
            headers = args.get("headers") or {"User-Agent": "tds-p2-agent/0.1"}
            body = args.get("body")
            async with httpx.AsyncClient(follow_redirects=True, timeout=20.0) as client:
                resp = await client.request(method, url, headers=headers, content=body)
                content = resp.text
                if len(content) > 12000:
                    content = content[:12000] + "\n... [truncated]"
                return {
                    "status_code": resp.status_code,
                    "url": str(resp.url),
                    "content_type": resp.headers.get("content-type"),
                    "body": content,
                }

        if name == "run_python":
            code = str(args["code"])
            # Prevent obvious attempts to read .env or Telegram session files.
            lowered = code.lower()
            if ".session" in lowered or ".env" in lowered:
                return {"error": "Access to .env and .session files is blocked."}

            timeout = min(max(int(args.get("timeout_seconds", 30)), 1), 60)
            with tempfile.NamedTemporaryFile(
                mode="w",
                suffix=".py",
                dir=self.settings.workspace_dir,
                encoding="utf-8",
                delete=False,
            ) as tmp:
                tmp.write(code)
                script_path = Path(tmp.name)

            try:
                proc = await asyncio.create_subprocess_exec(
                    sys.executable,
                    str(script_path),
                    cwd=str(self.settings.workspace_dir),
                    env=_sanitized_env(),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                try:
                    stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.communicate()
                    return {"error": f"Python execution timed out after {timeout}s"}

                return {
                    "returncode": proc.returncode,
                    "stdout": stdout_b.decode("utf-8", errors="replace")[:8000],
                    "stderr": stderr_b.decode("utf-8", errors="replace")[:4000],
                }
            finally:
                script_path.unlink(missing_ok=True)

        if name == "workspace_list":
            ws = self.settings.workspace_dir
            files = [str(p.relative_to(ws)) for p in sorted(ws.rglob("*")) if p.is_file()]
            return {"files": files[:200]}

        if name == "workspace_read":
            target = _resolve_workspace_path(self.settings.workspace_dir, str(args["path"]))
            return {"path": str(target.name), "content": target.read_text(encoding="utf-8")[:12000]}

        if name == "workspace_write":
            target = _resolve_workspace_path(self.settings.workspace_dir, str(args["path"]))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(str(args["content"]), encoding="utf-8")
            return {"written": str(target.relative_to(self.settings.workspace_dir))}

        if name == "state_get":
            key = args.get("key")
            if key:
                return {"key": key, "value": self.state.get(str(key))}
            return {"kv": self.state.all_kv(), "games": self.state.all_games()}

        if name == "state_set":
            self.state.set(str(args["key"]), args.get("value"))
            return {"ok": True, "key": str(args["key"]), "value": args.get("value")}

        if name == "mark_game_handled":
            slug = str(args["slug"]).strip()
            self.state.set_game(
                slug,
                {
                    "status": str(args["status"]),
                    "summary": str(args["summary"]),
                },
            )
            return {"ok": True, "slug": slug, "status": str(args["status"])}

        if name == "split_marks_next_share":
            round_num = args.get("round_number")
            if round_num is None:
                last_done = int(self.state.get("split_marks_last_completed_round", 1) or 1)
                round_num = last_done + 1
            return compute_split_marks_round(int(round_num), self.settings.student_name)

        raise ValueError(f"Unknown tool: {name}")
