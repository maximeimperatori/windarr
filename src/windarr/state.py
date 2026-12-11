"""The state file: what windarr remembers between runs."""

import json
import os
import time
from . import settings

STATE_PATH = os.path.join(settings.HOME, ".local/state/windarr/state.json")


LOST = None    # (where an unreadable state file was moved, why): set by load_state, said by main()


def load_state():
    """The state, None without one. One that can't be read (cut short by a power cut, say) is
    moved aside (LOST), and windarr starts afresh rather than failing every run."""
    global LOST
    try:
        with open(STATE_PATH) as f:
            st = json.load(f)
        if not isinstance(st, dict):
            raise ValueError("not a JSON object")
        return st
    except FileNotFoundError:
        return None
    except (ValueError, UnicodeDecodeError) as e:
        aside = f"{STATE_PATH}.unreadable-{int(time.time())}"
        os.replace(STATE_PATH, aside)
        LOST = (aside, f"{type(e).__name__}: {str(e)[:100]}")
        return None


def save_state(st):
    """Written to a temp file, flushed to disk, then put in place: a crash leaves the old or new one."""
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=1, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, STATE_PATH)
    try:
        fd = os.open(os.path.dirname(STATE_PATH), os.O_RDONLY)
        try:
            os.fsync(fd)               # (the rename itself)
        finally:
            os.close(fd)
    except OSError:
        pass
