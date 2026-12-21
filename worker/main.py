"""CLI entrypoint for the optional Agent PC Guest Worker (authenticated loopback/LAN only, no public shell)."""

from __future__ import annotations

import os
import sys

from .executor import GuestExecutor
from .session import GuestSession
from .watchdog import LeaseWatchdog


def main() -> int:
    worker_id = os.environ.get("PILL_GUEST_WORKER_ID", "").strip()
    secret = os.environ.get("PILL_GUEST_SHARED_SECRET", "").strip()
    if not worker_id or len(secret) < 32:
        print("Refusing to start unauthenticated Guest Worker: set PILL_GUEST_WORKER_ID and 32+ char PILL_GUEST_SHARED_SECRET.", file=sys.stderr)
        return 2
    session = GuestSession(worker_id=worker_id, shared_secret=secret.encode("utf-8"))
    watchdog = LeaseWatchdog(ttl_seconds=1.0)
    _executor = GuestExecutor(session=session, watchdog=watchdog)
    print(f"Guest worker '{worker_id}' initialized (session={session.session_id}, lease_ttl=1.0s).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
