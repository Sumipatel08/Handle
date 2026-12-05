"""One poller per token on a VPS. Containers must share the lock directory."""
import fcntl
import hashlib
import os
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def poller_lock(token):
    directory = Path(os.environ.get("MEGABOT_LOCK_DIR", "/tmp/megabot-poller"))
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / hashlib.sha256(token.encode()).hexdigest()
    with path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another MEGA bot poller already holds the instance lock") from None
        yield
