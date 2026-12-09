from __future__ import annotations

import asyncio
from getpass import getpass

from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError

from .config import get_settings
from .session import normalize_string_session, open_private_session


async def _authenticate() -> None:
    settings = get_settings()
    settings.validate_telegram_credentials()
    try:
        settings.telegram_session_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as exc:
        raise SystemExit(f"Cannot create Telegram session directory '{settings.telegram_session_dir}': {exc}") from exc

    session_string = settings.telegram_session_string
    if normalize_string_session(session_string.get_secret_value() if session_string else None, settings.session_path):
        print(f"Stored session string in {settings.session_file_path}")
        return

    try:
        session = open_private_session(settings.session_path)
    except OSError as exc:
        raise SystemExit(f"Cannot open Telegram session file '{settings.session_file_path}': {exc}") from exc
    client = TelegramClient(session, settings.telegram_api_id, settings.telegram_api_hash.get_secret_value())
    await client.connect()
    if await client.is_user_authorized():
        print(f"Telegram session is already authorized: {settings.session_file_path}")
        await client.disconnect()
        return

    # Prompt in a thread so the event loop keeps the Telegram connection alive while the user types.
    phone = (await asyncio.to_thread(input, "Telegram phone number (international format): ")).strip()
    await client.send_code_request(phone)
    code = (await asyncio.to_thread(input, "Telegram login code: ")).strip()
    try:
        await client.sign_in(phone=phone, code=code)
    except SessionPasswordNeededError:
        password = await asyncio.to_thread(getpass, "Telegram two-step verification password: ")
        await client.sign_in(password=password)

    if not await client.is_user_authorized():
        await client.disconnect()
        raise SystemExit("Telegram authentication failed.")

    print(f"Telegram session saved to {settings.session_file_path}")
    await client.disconnect()


def main() -> None:
    asyncio.run(_authenticate())


if __name__ == "__main__":
    main()
