"""Tool definitions and sandboxed execution for the TDS Project 2 agent."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass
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
    r"(TELEGRAM_|LLM_|FALLBACK_LLM_|OPENAI_|OPENROUTER_|GEMINI_|ANTHROPIC_|API_KEY|SESSION|TOKEN|SECRET|PASSWORD)",
    re.IGNORECASE,
)

_HEX_HASH_RE = re.compile(r"\b[0-9a-fA-F]{32,128}\b")


@dataclass
class ToolResult:
    text: str
    image_b64: str | None = None
    image_caption: str | None = None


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
    """Strip secrets from child subprocess environment."""
    return {k: v for k, v in os.environ.items() if not _SECRET_ENV_PATTERNS.search(k)}


def _resolve_workspace_path(workspace_dir: Path, rel_path: str) -> Path:
    candidate = (workspace_dir / rel_path).resolve()
    ws = workspace_dir.resolve()
    if candidate != ws and not candidate.is_relative_to(ws):
        raise ValueError(f"Path '{rel_path}' escapes workspace directory")
    return candidate


def _extract_hex_tokens(text: str) -> set[str]:
    return {m.group(0).lower() for m in _HEX_HASH_RE.finditer(text or "")}


TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "tg_get_messages",
        "description": "Read recent messages (including message IDs, text, URLs, attachments, and inline buttons) from 'bot' (@tdsiitmbot DM) or 'group' (IITM TDS P2 group).",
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
        "description": "Click an inline keyboard button on a message in 'bot' or 'group' by matching button text (e.g. 'Open ...', 'Refresh games') and return recent messages.",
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
        "description": "Make an HTTP request (GET/POST/etc.) to read web pages, JSON APIs, or endpoints referenced by a task.",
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
        "name": "http_download",
        "description": "Download any URL (CSV, JSON, ZST, ZIP, PDF, image, binary) directly into workspace/ without truncation.",
        "parameters": {
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "filename": {"type": "string"},
            },
            "required": ["url", "filename"],
        },
    },
    {
        "name": "run_python",
        "description": "Execute Python 3 code in the isolated workspace directory to compute hashes, parse data, call git/sqlite3, or test solutions.",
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
        "name": "run_shell",
        "description": "Execute a shell command (git, sqlite3, curl, jq, unzip, etc.) inside the isolated workspace directory.",
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 60, "default": 30},
            },
            "required": ["command"],
        },
    },
    {
        "name": "inspect_image",
        "description": "Load an image file from workspace/ (e.g. chart, screenshot, diagram) and attach it visually for inspection.",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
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
        "description": "Record a game's status in persistent state so it is not re-attempted unnecessarily on future polls.",
        "parameters": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Short canonical game slug, e.g. 'split-marks-r2' or 'relay-d7d8c9650f'."},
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
        self._verified_hex: set[str] = set()

    def begin_session(self, initial_context: Any = None) -> None:
        """Reset per-session verified hex tokens and seed from initial trigger context."""
        self._verified_hex = set()
        if initial_context is not None:
            self._record_verified_hex(json.dumps(initial_context, ensure_ascii=False, default=str))

    def _record_verified_hex(self, text: str) -> None:
        self._verified_hex.update(_extract_hex_tokens(text))

    async def execute(self, name: str, args: dict[str, Any]) -> ToolResult:
        try:
            res = await self._dispatch(name, args or {})
            if isinstance(res, ToolResult):
                return res
            text = json.dumps(res, ensure_ascii=False, default=str)
        except Exception as exc:
            text = json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)
        if len(text) > 16000:
            text = text[:16000] + "... [truncated]"
        return ToolResult(text=text)

    async def _dispatch(self, name: str, args: dict[str, Any]) -> Any:
        if name == "tg_get_messages":
            msgs = await self.bridge.get_recent_messages(
                target=args["target"],
                limit=int(args.get("limit", 15)),
            )
            self._record_verified_hex(json.dumps(msgs, ensure_ascii=False, default=str))
            return msgs

        if name == "tg_send_message":
            text_to_send = str(args["text"])
            hex_tokens = _extract_hex_tokens(text_to_send)
            unverified = sorted(tok for tok in hex_tokens if tok not in self._verified_hex)
            if unverified:
                return {
                    "error": (
                        f"Refused to send unverified 32+ char hex hash(es): {unverified}. "
                        "You MUST compute hashes using run_python or run_shell first so the exact output is observed in stdout."
                    )
                }
            res = await self.bridge.send_message(
                target=args["target"],
                text=text_to_send,
                reply_to=int(args["reply_to"]) if args.get("reply_to") is not None else None,
                wait_seconds=float(args.get("wait_seconds", 2.5)),
            )
            self._record_verified_hex(json.dumps(res, ensure_ascii=False, default=str))
            return res

        if name == "tg_click_button":
            res = await self.bridge.click_button(
                target=args["target"],
                message_id=int(args["message_id"]),
                button_text=str(args["button_text"]),
                wait_seconds=float(args.get("wait_seconds", 2.5)),
            )
            self._record_verified_hex(json.dumps(res, ensure_ascii=False, default=str))
            return res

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
                self._record_verified_hex(content)
                if len(content) > 12000:
                    content = content[:12000] + "\n... [truncated — use http_download to save full file]"
                return {
                    "status_code": resp.status_code,
                    "url": str(resp.url),
                    "content_type": resp.headers.get("content-type"),
                    "body": content,
                }

        if name == "http_download":
            url = str(args["url"])
            dest = _resolve_workspace_path(self.settings.workspace_dir, str(args["filename"]))
            dest.parent.mkdir(parents=True, exist_ok=True)
            async with httpx.AsyncClient(follow_redirects=True, timeout=45.0) as client:
                resp = await client.get(url, headers={"User-Agent": "tds-p2-agent/0.1"})
                resp.raise_for_status()
                dest.write_bytes(resp.content)
            return {
                "saved_path": str(dest.relative_to(self.settings.workspace_dir)),
                "bytes": len(resp.content),
                "content_type": resp.headers.get("content-type"),
            }

        if name == "run_python":
            code = str(args["code"])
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
                return await self._collect_process(proc, timeout)
            finally:
                script_path.unlink(missing_ok=True)

        if name == "run_shell":
            command = str(args["command"])
            lowered = command.lower()
            if ".session" in lowered or ".env" in lowered:
                return {"error": "Access to .env and .session files is blocked."}

            timeout = min(max(int(args.get("timeout_seconds", 30)), 1), 60)
            if os.name == "nt":
                proc = await asyncio.create_subprocess_exec(
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    command,
                    cwd=str(self.settings.workspace_dir),
                    env=_sanitized_env(),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            else:
                proc = await asyncio.create_subprocess_exec(
                    "/bin/sh",
                    "-c",
                    command,
                    cwd=str(self.settings.workspace_dir),
                    env=_sanitized_env(),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            return await self._collect_process(proc, timeout)

        if name == "inspect_image":
            target = _resolve_workspace_path(self.settings.workspace_dir, str(args["path"]))
            if not target.exists():
                raise FileNotFoundError(f"Image not found: {args['path']}")
            raw = target.read_bytes()
            try:
                from PIL import Image

                with Image.open(io.BytesIO(raw)) as img:
                    buf = io.BytesIO()
                    img.convert("RGB").save(buf, format="PNG")
                    png_bytes = buf.getvalue()
                    dims = {"width": img.width, "height": img.height}
            except Exception:
                png_bytes = raw
                dims = {}
            meta = {"path": str(target.relative_to(self.settings.workspace_dir)), "bytes": len(png_bytes), **dims}
            return ToolResult(
                text=json.dumps(meta),
                image_b64=base64.b64encode(png_bytes).decode("ascii"),
                image_caption=f"Workspace image: {meta['path']}",
            )

        if name == "workspace_list":
            ws = self.settings.workspace_dir
            files = [str(p.relative_to(ws)) for p in sorted(ws.rglob("*")) if p.is_file()]
            return {"files": files[:200]}

        if name == "workspace_read":
            target = _resolve_workspace_path(self.settings.workspace_dir, str(args["path"]))
            content = target.read_text(encoding="utf-8")[:12000]
            self._record_verified_hex(content)
            return {"path": str(target.name), "content": content}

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

    async def _collect_process(self, proc: asyncio.subprocess.Process, timeout: int) -> dict[str, Any]:
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
            return {"error": f"Execution timed out after {timeout}s"}

        stdout = stdout_b.decode("utf-8", errors="replace")[:8000]
        stderr = stderr_b.decode("utf-8", errors="replace")[:4000]
        self._record_verified_hex(stdout)
        return {
            "returncode": proc.returncode,
            "stdout": stdout,
            "stderr": stderr,
        }
