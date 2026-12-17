"""Unit and integration tests for tds-p2-agent."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from types import SimpleNamespace

from tds_p2_agent.agent import Project2Agent
from tds_p2_agent.config import Settings
from tds_p2_agent.llm import LLMResponse, ToolCall, _sanitize_gemini_schema
from tds_p2_agent.main import compute_games_fingerprint, has_in_progress_games
from tds_p2_agent.state import StateStore
from tds_p2_agent.telegram_bridge import TelegramBridge
from tds_p2_agent.tools import TOOL_SPECS, ToolExecutor, compute_split_marks_round


def _make_settings(tmp_path: Path) -> Settings:
    data_dir = tmp_path / "data"
    ws_dir = tmp_path / "workspace"
    data_dir.mkdir(parents=True, exist_ok=True)
    ws_dir.mkdir(parents=True, exist_ok=True)
    rules = tmp_path / "AGENTS.md"
    rules.write_text("Follow Split the Marks rotation.", encoding="utf-8")
    return Settings(
        telegram_api_id=12345,
        telegram_api_hash="hash123",
        telegram_session="session_secret_value",
        telegram_session_file=data_dir / "user.session",
        bot_username="tdsiitmbot",
        p2_group_title="IITM TDS P2",
        p2_group_id=None,
        student_name="Rishab Khandelwal",
        student_email="24f3003368@ds.study.iitm.ac.in",
        poll_interval_seconds=300,
        llm_provider="openai",
        llm_base_url="https://api.openai.com/v1",
        llm_model="gpt-4o-mini",
        llm_api_key="sk-test-secret",
        llm_max_tokens=4096,
        fallback_llm_provider=None,
        fallback_llm_base_url=None,
        fallback_llm_model=None,
        fallback_llm_api_key=None,
        max_agent_turns=10,
        dry_run=False,
        root_dir=tmp_path,
        data_dir=data_dir,
        workspace_dir=ws_dir,
        rules_file=rules,
    )


class FakeBridge:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.clicked: list[dict[str, Any]] = []
        self.group_messages = [
            {
                "id": 100,
                "sender": "Varshini",
                "sender_is_bot": False,
                "text": "Round 1 of Split the Marks is done: Karthik 1, Rishab 0.5, Varshini 0.",
                "buttons": [],
            },
            {
                "id": 101,
                "sender": "TDS IITM (@tdsiitmbot)",
                "sender_is_bot": True,
                "text": "Split the Marks Round 2. Reply to this message with Format: 0.5 REASON",
                "buttons": [],
            },
        ]

    async def get_recent_messages(self, target: str, limit: int = 15) -> list[dict[str, Any]]:
        if target == "group":
            return self.group_messages[-limit:]
        return []

    async def send_message(
        self, target: str, text: str, reply_to: int | None = None, wait_seconds: float = 2.0
    ) -> dict[str, Any]:
        self.sent.append({"target": target, "text": text, "reply_to": reply_to})
        return {
            "sent_message_id": 102,
            "target": target,
            "recent_messages": [
                {
                    "id": 103,
                    "sender": "TDS IITM (@tdsiitmbot)",
                    "sender_is_bot": True,
                    "text": f"Recorded your answer: {text}",
                }
            ],
        }

    async def click_button(
        self, target: str, message_id: int, button_text: str, wait_seconds: float = 2.5
    ) -> dict[str, Any]:
        self.clicked.append({"target": target, "message_id": message_id, "button_text": button_text})
        return {"clicked": button_text, "recent_messages": []}

    async def download_attachment(self, target: str, message_id: int, filename: str | None = None) -> dict[str, Any]:
        return {"saved_path": str(filename or "file.bin")}


class FakeLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)
        self.calls = 0

    async def complete(self, system_prompt: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> LLMResponse:
        resp = self._responses[self.calls]
        self.calls += 1
        return resp


def test_split_marks_rotation() -> None:
    r1 = compute_split_marks_round(1, "Rishab Khandelwal")
    assert r1["shares"] == {"Karthik Enumula": 1.0, "Rishab Khandelwal": 0.5, "Varshini": 0.0}
    assert r1["student_share"] == 0.5

    r2 = compute_split_marks_round(2, "Rishab Khandelwal")
    assert r2["shares"] == {"Karthik Enumula": 0.0, "Rishab Khandelwal": 1.0, "Varshini": 0.5}
    assert r2["student_share"] == 1.0

    r3 = compute_split_marks_round(3, "Rishab Khandelwal")
    assert r3["shares"] == {"Karthik Enumula": 0.5, "Rishab Khandelwal": 0.0, "Varshini": 1.0}
    assert r3["student_share"] == 0.0

    r4 = compute_split_marks_round(4, "Rishab Khandelwal")
    assert r4["cycle_round"] == 1
    assert r4["student_share"] == 0.5


def test_games_fingerprint_detects_changes() -> None:
    msgs_a = [
        {"sender_is_bot": True, "text": "old message that will slide out", "buttons": []},
        {"sender_is_bot": False, "text": "/games", "buttons": []},
        {"sender_is_bot": True, "text": "1 game", "buttons": [{"text": "Open A"}]},
    ]
    msgs_a_slid = [
        {"sender_is_bot": False, "text": "/games", "buttons": []},
        {"sender_is_bot": True, "text": "1 game", "buttons": [{"text": "Open A"}]},
    ]
    msgs_b = [
        {"sender_is_bot": False, "text": "/games", "buttons": []},
        {"sender_is_bot": True, "text": "2 games", "buttons": [{"text": "Open A"}, {"text": "Open B"}]},
    ]
    assert compute_games_fingerprint(msgs_a) == compute_games_fingerprint(msgs_a_slid)
    assert compute_games_fingerprint(msgs_a) != compute_games_fingerprint(msgs_b)


async def test_tool_executor_sandbox_and_python(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_SESSION", "super_secret_session")
    monkeypatch.setenv("LLM_API_KEY", "sk-secret-key")
    settings = _make_settings(tmp_path)
    state = StateStore(settings.data_dir / "state.json")
    executor = ToolExecutor(settings, FakeBridge(), state)  # type: ignore[arg-type]

    # Path traversal is rejected.
    escape = json.loads((await executor.execute("workspace_read", {"path": "../.env"})).text)
    assert "error" in escape

    # Direct .env / .session Python code is blocked.
    blocked = json.loads((await executor.execute("run_python", {"code": "print(open('.env').read())"})).text)
    assert "blocked" in blocked["error"].lower()

    # Secret environment variables are stripped from run_python.
    env_check = json.loads(
        (
            await executor.execute(
                "run_python",
                {"code": "import os; print(os.getenv('TELEGRAM_SESSION', 'MISSING'), os.getenv('LLM_API_KEY', 'MISSING'))"},
            )
        ).text
    )
    assert env_check["returncode"] == 0
    assert env_check["stdout"].strip() == "MISSING MISSING"

    # Next split marks round defaults to Round 2 after Round 1.
    next_share = json.loads((await executor.execute("split_marks_next_share", {})).text)
    assert next_share["round_number"] == 2
    assert next_share["student_share"] == 1.0


async def test_agent_handles_split_marks_round2(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    state = StateStore(settings.data_dir / "state.json")
    bridge = FakeBridge()
    executor = ToolExecutor(settings, bridge, state)  # type: ignore[arg-type]

    llm = FakeLLM(
        [
            LLMResponse(
                text="",
                tool_calls=[
                    ToolCall(id="1", name="tg_get_messages", arguments={"target": "group", "limit": 10}),
                    ToolCall(id="2", name="split_marks_next_share", arguments={}),
                ],
                raw_assistant_message={"role": "assistant", "content": None, "tool_calls": [{"id": "1", "type": "function", "function": {"name": "tg_get_messages", "arguments": "{\"target\":\"group\"}"}}, {"id": "2", "type": "function", "function": {"name": "split_marks_next_share", "arguments": "{}"}}]},
            ),
            LLMResponse(
                text="",
                tool_calls=[
                    ToolCall(
                        id="3",
                        name="tg_send_message",
                        arguments={"target": "group", "text": "1 Round 2 rotation per team plan", "reply_to": 101},
                    )
                ],
                raw_assistant_message={"role": "assistant", "content": None, "tool_calls": [{"id": "3", "type": "function", "function": {"name": "tg_send_message", "arguments": "{\"target\":\"group\",\"text\":\"1 Round 2 rotation per team plan\",\"reply_to\":101}"}}]},
            ),
            LLMResponse(
                text="",
                tool_calls=[
                    ToolCall(id="4", name="state_set", arguments={"key": "split_marks_last_completed_round", "value": 2}),
                    ToolCall(
                        id="5",
                        name="mark_game_handled",
                        arguments={"slug": "split-marks-r2", "status": "completed", "summary": "Claimed 1 mark for Round 2"},
                    ),
                ],
                raw_assistant_message={"role": "assistant", "content": None, "tool_calls": [{"id": "4", "type": "function", "function": {"name": "state_set", "arguments": "{\"key\":\"split_marks_last_completed_round\",\"value\":2}"}}, {"id": "5", "type": "function", "function": {"name": "mark_game_handled", "arguments": "{\"slug\":\"split-marks-r2\",\"status\":\"completed\",\"summary\":\"Claimed 1 mark for Round 2\"}"}}]},
            ),
            LLMResponse(
                text="Completed Split the Marks Round 2 with 1 mark.",
                tool_calls=[],
                raw_assistant_message={"role": "assistant", "content": "Completed Split the Marks Round 2 with 1 mark."},
            ),
        ]
    )

    agent = Project2Agent(settings, llm, executor, state)  # type: ignore[arg-type]
    summary = await agent.handle_event("realtime_group_bot_message", {"id": 101})

    assert "Round 2" in summary
    assert len(bridge.sent) == 1
    assert bridge.sent[0]["target"] == "group"
    assert bridge.sent[0]["reply_to"] == 101
    assert bridge.sent[0]["text"].startswith("1 ")
    assert state.get("split_marks_last_completed_round") == 2
    assert state.get_game("split-marks-r2")["status"] == "completed"


def test_gemini_schema_sanitization() -> None:
    for spec in TOOL_SPECS:
        sanitized = _sanitize_gemini_schema(spec["parameters"])
        assert "default" not in json.dumps(sanitized)
        for prop in sanitized.get("properties", {}).values():
            assert "type" in prop


async def test_poll_games_menu_clicks_refresh_in_place(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    clicks: list[tuple[int, int, int]] = []
    sent_texts: list[str] = []

    class FakeBotMsg:
        def __init__(self, msg_id: int, text: str, buttons: list[list[Any]], sender: Any = None, out: bool = False) -> None:
            self.id = msg_id
            self.date = None
            self.out = out
            self.sender = sender
            self.reply_to = None
            self.raw_text = text
            self.entities = None
            self.buttons = buttons
            self.media = None

        async def click(self, r: int, c: int) -> None:
            clicks.append((self.id, r, c))
            self.raw_text = "Refreshed games list"

    menu_msg = FakeBotMsg(
        500,
        "Initial games list",
        [[SimpleNamespace(text="Open Task 1", url=None)], [SimpleNamespace(text="Refresh games", url=None)]],
    )

    class FakeTelethonClient:
        def __init__(self, msgs: list[Any]) -> None:
            self._msgs = msgs

        async def get_messages(self, entity: Any, limit: int | None = None, ids: int | None = None) -> Any:
            if ids is not None:
                for m in self._msgs:
                    if m.id == ids:
                        return m
                return None
            return self._msgs[: (limit or 15)]

        async def send_message(self, entity: Any, text: str, reply_to: int | None = None) -> Any:
            sent_texts.append(text)
            return FakeBotMsg(501, text, [])

    client = FakeTelethonClient([menu_msg])
    bridge = TelegramBridge(client, settings)  # type: ignore[arg-type]
    bridge.bot_entity = SimpleNamespace(id=99)

    res = await bridge.poll_games_menu()
    assert clicks == [(500, 1, 0)]
    assert sent_texts == []
    assert len(res) == 1
    assert res[0]["text"] == "Refreshed games list"
    assert compute_games_fingerprint(res) != compute_games_fingerprint([{"sender_is_bot": True, "text": "Initial games list", "buttons": [{"text": "Open Task 1"}, {"text": "Refresh games"}]}])


async def test_poll_games_menu_falls_back_when_no_button(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    sent_texts: list[str] = []

    class FakeTelethonClient:
        async def get_messages(self, entity: Any, limit: int | None = None, ids: int | None = None) -> Any:
            return []

        async def send_message(self, entity: Any, text: str, reply_to: int | None = None) -> Any:
            sent_texts.append(text)
            return SimpleNamespace(id=600)

    bridge = TelegramBridge(FakeTelethonClient(), settings)  # type: ignore[arg-type]
    bridge.bot_entity = SimpleNamespace(id=99)

    await bridge.poll_games_menu()
    assert sent_texts == ["/games"]


async def test_hash_guard_run_shell_and_image_inspection(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    state = StateStore(settings.data_dir / "state.json")
    bridge = FakeBridge()
    executor = ToolExecutor(settings, bridge, state)  # type: ignore[arg-type]
    executor.begin_session({"note": "test"})

    # Hallucinated 40-char hex hash is refused when not produced by run_python/run_shell.
    fake_hash = "2a6a7f1e1e2a4a7a8b9c3d4e5f6a7b8c9d0e1f2a"
    blocked_send = json.loads(
        (await executor.execute("tg_send_message", {"target": "bot", "text": f"/answer awake {fake_hash}"})).text
    )
    assert "error" in blocked_send
    assert len(bridge.sent) == 0

    # Once run_python computes the real Git blob hash, sending that exact hash is allowed.
    py_res = json.loads(
        (
            await executor.execute(
                "run_python",
                {
                    "code": "import hashlib; d=b'The penguins have taken over. B39012CFB14D'; print(hashlib.sha1(f'blob {len(d)}\\0'.encode()+d).hexdigest())"
                },
            )
        ).text
    )
    real_hash = py_res["stdout"].strip()
    ok_send = json.loads(
        (await executor.execute("tg_send_message", {"target": "bot", "text": f"/answer awake {real_hash}"})).text
    )
    assert ok_send["sent_message_id"] == 102

    # run_shell blocks .env and executes normal commands cleanly.
    shell_blocked = json.loads((await executor.execute("run_shell", {"command": "cat .env"})).text)
    assert "blocked" in shell_blocked["error"].lower()
    shell_ok = json.loads((await executor.execute("run_shell", {"command": "echo hello_shell"})).text)
    assert "hello_shell" in shell_ok["stdout"]

    # inspect_image loads PNG from workspace and returns image_b64.
    from PIL import Image

    img_path = settings.workspace_dir / "sample.png"
    Image.new("RGB", (4, 4), color="red").save(img_path)
    img_res = await executor.execute("inspect_image", {"path": "sample.png"})
    assert img_res.image_b64 is not None
    assert "sample.png" in img_res.text

    assert has_in_progress_games({"relay": {"status": "in_progress"}}) is True
    assert has_in_progress_games({"relay": {"status": "completed"}}) is False
