"""ReAct / tool-calling AI agent loop for solving @tdsiitmbot tasks."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import Settings
from .llm import LLMClient
from .state import StateStore
from .tools import TOOL_SPECS, ToolExecutor

logger = logging.getLogger(__name__)
try:
    IST = ZoneInfo("Asia/Kolkata")
except ZoneInfoNotFoundError:
    IST = timezone(timedelta(hours=5, minutes=30), "IST")


def _load_rules_markdown(settings: Settings) -> str:
    if settings.rules_file.exists():
        return settings.rules_file.read_text(encoding="utf-8")
    return ""


def _build_system_prompt(settings: Settings, state: StateStore) -> str:
    now_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S %Z")
    rules_md = _load_rules_markdown(settings)
    handled = json.dumps(state.all_games(), ensure_ascii=False)
    kv = json.dumps(state.all_kv(), ensure_ascii=False)
    return f"""You are an autonomous AI agent running on behalf of {settings.student_name} ({settings.student_email}) for IITM TDS 2026-09 Project 2.
Current India time (IST): {now_ist}
Dry-run mode: {settings.dry_run}

{rules_md}

## Current Persistent State
KV: {kv}
Handled Games: {handled}

## Operating Procedure
1. Inspect the trigger context carefully. If needed, call `tg_get_messages` on `'bot'` and/or `'group'` to see the full conversation and inline buttons.
2. Check if there is an actionable, unhandled game, a `/test_agent` challenge, or a group task (`Split the Marks`, etc.).
   - If all listed games are already `Completed`, `Graded`, or `Attempted` (and no new round or test challenge is open), do NOT modify or re-submit them; simply call `mark_game_handled` if not yet recorded and report `NO_ACTION_NEEDED`.
3. To open a game from `/games`, click its inline button (`tg_click_button`) or send `/open <slug>`.
4. Read the full question, any linked URLs (`http_fetch`), and any attachments (`tg_download_attachment`). You MUST use `run_python` to compute and verify any hash, git command, calculation, or data parsing — NEVER invent or guess computed values or hashes.
5. For group tasks requiring all 3 members (Rishab, Kartik, Varshini): NEVER fabricate a teammate's input or guess missing fragments. If a teammate hasn't posted their real input in `group` yet, ask once if needed, mark `in_progress`, and STOP to wait for their message.
6. Submit ONLY the exact format requested (no conversational prefix) in the exact place requested (DM vs `group`, and `reply_to` the bot's message ID when requested).
7. ALWAYS check the bot's response after submitting. If the bot rejects the answer, diagnose the actual cause with `run_python` rather than repeating or guessing similar inputs (max 3 attempts).
8. Once confirmed (or if waiting on a teammate), call `mark_game_handled` (and `state_set` if a Split the Marks round completed) and return a concise summary of what happened.
"""


class Project2Agent:
    """Runs bounded tool-calling sessions for Telegram triggers and scheduled polls."""

    def __init__(self, settings: Settings, llm: LLMClient, executor: ToolExecutor, state: StateStore) -> None:
        self.settings = settings
        self.llm = llm
        self.executor = executor
        self.state = state

    async def handle_event(self, trigger_reason: str, context_payload: dict) -> str:
        system_prompt = _build_system_prompt(self.settings, self.state)
        user_prompt = (
            f"Trigger: {trigger_reason}\n"
            f"Context JSON:\n```json\n{json.dumps(context_payload, indent=2, ensure_ascii=False)}\n```\n"
            "Analyze the situation, take any required actions via tools, verify the bot's reply, "
            "update state, and conclude with a short status summary."
        )
        messages: list[dict] = [{"role": "user", "content": user_prompt}]

        for turn in range(1, self.settings.max_agent_turns + 1):
            logger.info("Agent turn %d/%d (%s)", turn, self.settings.max_agent_turns, trigger_reason)
            response = await self.llm.complete(system_prompt, messages, TOOL_SPECS)

            if not response.tool_calls:
                summary = response.text or "(no text summary)"
                self.state.append_history("agent_done", {"trigger": trigger_reason, "summary": summary[:500]})
                return summary

            if self.settings.llm_provider == "openai":
                messages.append(response.raw_assistant_message)
            else:
                messages.append(response.raw_assistant_message)

            for tc in response.tool_calls:
                logger.info("Tool call: %s(%s)", tc.name, json.dumps(tc.arguments, ensure_ascii=False)[:200])
                tool_output = await self.executor.execute(tc.name, tc.arguments)
                if self.settings.llm_provider == "openai":
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": tool_output,
                        }
                    )
                elif self.settings.llm_provider == "gemini":
                    messages.append(
                        {
                            "role": "tool",
                            "name": tc.name,
                            "content": tool_output,
                        }
                    )
                else:
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": tool_output,
                        }
                    )

        summary = f"Reached MAX_AGENT_TURNS ({self.settings.max_agent_turns}) during {trigger_reason}"
        self.state.append_history("agent_turn_limit", {"trigger": trigger_reason})
        return summary
