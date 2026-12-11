"""A download client's refused login, remembered: repeated failed logins get an address banned
(qBittorrent, Transmission 4), and that would shut out Sonarr and Radarr on it too. A refused login
is remembered next to the state file, as a hash of the url, username and password, and not tried
again until one of them changes. See qbittorrent.py and transmission.py."""

import hashlib
import os
from .. import util, state


class LoginFailed(util.ApiError):
    """A download client refused the username and password (now, or in an earlier run)."""


def _marker(client):
    return os.path.join(os.path.dirname(state.STATE_PATH), f"{client}-login-failed")


def _key(parts):
    return hashlib.sha256("\0".join(p or "" for p in parts).encode()).hexdigest()


def refused_before(client, *parts):
    """Was this login (`parts`: url, username, password) refused before?"""
    try:
        with open(_marker(client)) as f:
            return f.read().strip() == _key(parts)
    except FileNotFoundError:
        return False


def remember_refused(client, *parts):
    path = _marker(client)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)   # (private: a hash of the password)
    with os.fdopen(fd, "w") as f:
        f.write(_key(parts) + "\n")


def forget_refused(client):
    try:
        os.remove(_marker(client))
    except FileNotFoundError:
        pass
