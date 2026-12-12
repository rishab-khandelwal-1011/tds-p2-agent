"""Interactive Telegram login helper to create a user session and StringSession."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.sessions import StringSession


async def _run_auth() -> None:
    root = Path.cwd().resolve()
    load_dotenv(root / ".env", override=False)

    api_id_raw = (os.getenv("TELEGRAM_API_ID") or "").strip()
    api_hash = (os.getenv("TELEGRAM_API_HASH") or "").strip()

    if not api_id_raw:
        api_id_raw = input("Enter TELEGRAM_API_ID (from https://my.telegram.org): ").strip()
    if not api_hash:
        api_hash = input("Enter TELEGRAM_API_HASH (from https://my.telegram.org): ").strip()

    api_id = int(api_id_raw)
    session_file = (root / (os.getenv("TELEGRAM_SESSION_FILE") or "data/user.session")).resolve()
    session_file.parent.mkdir(parents=True, exist_ok=True)

    # Start using StringSession so we can export a portable token for cloud hosting too.
    client = TelegramClient(StringSession(), api_id, api_hash)
    await client.start()
    me = await client.get_me()
    session_str = client.session.save()

    # Also save a local file session for convenience.
    file_client = TelegramClient(str(session_file), api_id, api_hash)
    file_client.session.set_dc(
        client.session.dc_id,
        client.session.server_address,
        client.session.port,
    )
    file_client.session.auth_key = client.session.auth_key
    file_client.session.save()

    print("\nSigned in successfully!")
    print(f"Account: {getattr(me, 'first_name', '')} (@{getattr(me, 'username', '')})")
    print(f"Local session file saved to: {session_file}")
    print("\nKeep this StringSession PRIVATE (never commit or share it):")
    print(f"TELEGRAM_SESSION={session_str}\n")

    await client.disconnect()


def cli() -> None:
    asyncio.run(_run_auth())


if __name__ == "__main__":
    cli()
