from __future__ import annotations

import os
from pathlib import Path

from telethon.sessions import SQLiteSession, StringSession

from .config import session_file_for


def open_private_session(session_path: Path) -> SQLiteSession:
    """Open the Telethon SQLite session with owner-only permissions.

    The file holds the personal account's authorization key, so it is created 0600 before SQLite
    touches it (SQLite journals inherit the database mode) and tightened if it already exists.
    """
    session_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    session_file = session_file_for(session_path)
    fd = os.open(session_file, os.O_CREAT | os.O_RDWR, 0o600)
    os.close(fd)
    session_file.chmod(0o600)
    return SQLiteSession(str(session_path))


def normalize_string_session(session_string: str | None, session_path: Path) -> bool:
    """Import a string session into the SQLite file only when no session file exists yet."""
    if not session_string or session_file_for(session_path).exists():
        return False

    source = StringSession(session_string)
    if source.auth_key is None:
        return False

    target = open_private_session(session_path)
    target.set_dc(source.dc_id, source.server_address, source.port)
    target.auth_key = source.auth_key
    if hasattr(source, "takeout_id"):
        target.takeout_id = source.takeout_id
    target.save()
    target.close()
    return True
