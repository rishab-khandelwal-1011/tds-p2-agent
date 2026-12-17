"""Configuration loading for the TDS Project 2 agent."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(value: str | None, default: int | None = None) -> int | None:
    if value is None or not value.strip():
        return default
    return int(value.strip())


@dataclass(frozen=True)
class Settings:
    telegram_api_id: int
    telegram_api_hash: str
    telegram_session: str | None
    telegram_session_file: Path
    bot_username: str
    p2_group_title: str
    p2_group_id: int | None
    student_name: str
    student_email: str
    poll_interval_seconds: int
    llm_provider: str
    llm_base_url: str
    llm_model: str
    llm_api_key: str
    llm_max_tokens: int
    fallback_llm_provider: str | None
    fallback_llm_base_url: str | None
    fallback_llm_model: str | None
    fallback_llm_api_key: str | None
    max_agent_turns: int
    dry_run: bool
    root_dir: Path
    data_dir: Path
    workspace_dir: Path
    rules_file: Path

    @classmethod
    def load(cls, root_dir: Path | None = None) -> "Settings":
        root = (root_dir or Path.cwd()).resolve()
        load_dotenv(root / ".env", override=False)

        api_id = _parse_int(os.getenv("TELEGRAM_API_ID"))
        if api_id is None:
            raise ValueError("TELEGRAM_API_ID is required in .env or environment")

        api_hash = (os.getenv("TELEGRAM_API_HASH") or "").strip()
        if not api_hash:
            raise ValueError("TELEGRAM_API_HASH is required in .env or environment")

        provider = (os.getenv("LLM_PROVIDER") or "openai").strip().lower()
        api_key = (
            os.getenv("LLM_API_KEY")
            or os.getenv("OPENAI_API_KEY")
            or os.getenv("OPENROUTER_API_KEY")
            or os.getenv("GEMINI_API_KEY")
            or os.getenv("ANTHROPIC_API_KEY")
            or ""
        ).strip()
        if not api_key:
            raise ValueError(
                "LLM_API_KEY (or provider key such as OPENAI_API_KEY / GEMINI_API_KEY / ANTHROPIC_API_KEY) is required"
            )

        default_urls = {
            "openai": "https://api.openai.com/v1",
            "gemini": "https://generativelanguage.googleapis.com/v1beta",
            "anthropic": "https://api.anthropic.com/v1",
        }
        default_models = {
            "openai": "gpt-4o-mini",
            "gemini": "gemini-2.5-flash",
            "anthropic": "claude-sonnet-4-5",
        }

        base_url = (os.getenv("LLM_BASE_URL") or default_urls.get(provider, "https://api.openai.com/v1")).strip().rstrip("/")
        model = (os.getenv("LLM_MODEL") or default_models.get(provider, "gpt-4o-mini")).strip()

        data_dir = (root / (os.getenv("DATA_DIR") or "data")).resolve()
        workspace_dir = (root / (os.getenv("WORK_DIR") or "workspace")).resolve()
        data_dir.mkdir(parents=True, exist_ok=True)
        workspace_dir.mkdir(parents=True, exist_ok=True)

        session_file_raw = os.getenv("TELEGRAM_SESSION_FILE") or "data/user.session"
        session_file = (root / session_file_raw).resolve()
        session_file.parent.mkdir(parents=True, exist_ok=True)

        fallback_key = (os.getenv("FALLBACK_LLM_API_KEY") or "").strip() or None
        fallback_provider = (os.getenv("FALLBACK_LLM_PROVIDER") or "gemini").strip().lower() if fallback_key else None
        fallback_url = (
            (os.getenv("FALLBACK_LLM_BASE_URL") or default_urls.get(fallback_provider or "", "")).strip().rstrip("/")
            if fallback_provider
            else None
        )
        fallback_model = (
            (os.getenv("FALLBACK_LLM_MODEL") or default_models.get(fallback_provider or "", "")).strip()
            if fallback_provider
            else None
        )

        return cls(
            telegram_api_id=api_id,
            telegram_api_hash=api_hash,
            telegram_session=(os.getenv("TELEGRAM_SESSION") or "").strip() or None,
            telegram_session_file=session_file,
            bot_username=(os.getenv("BOT_USERNAME") or "tdsiitmbot").strip().lstrip("@"),
            p2_group_title=(os.getenv("P2_GROUP_TITLE") or "IITM TDS P2").strip(),
            p2_group_id=_parse_int(os.getenv("P2_GROUP_ID")),
            student_name=(os.getenv("STUDENT_NAME") or "Rishab Khandelwal").strip(),
            student_email=(os.getenv("STUDENT_EMAIL") or "24f3003368@ds.study.iitm.ac.in").strip(),
            poll_interval_seconds=max(60, _parse_int(os.getenv("POLL_INTERVAL_SECONDS"), 300) or 300),
            llm_provider=provider,
            llm_base_url=base_url,
            llm_model=model,
            llm_api_key=api_key,
            llm_max_tokens=max(256, _parse_int(os.getenv("LLM_MAX_TOKENS"), 4096) or 4096),
            fallback_llm_provider=fallback_provider,
            fallback_llm_base_url=fallback_url,
            fallback_llm_model=fallback_model,
            fallback_llm_api_key=fallback_key,
            max_agent_turns=max(4, _parse_int(os.getenv("MAX_AGENT_TURNS"), 25) or 25),
            dry_run=_parse_bool(os.getenv("DRY_RUN"), False),
            root_dir=root,
            data_dir=data_dir,
            workspace_dir=workspace_dir,
            rules_file=(root / "AGENTS.md").resolve(),
        )
