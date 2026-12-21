"""Shared pytest configuration for unit tests.

Sets a deterministic loopback capability secret before `app.main` is imported so
unit tests exercise the real fail-closed `BridgeAuthorizer` path.
"""

from __future__ import annotations

import os

TEST_BRIDGE_CAPABILITY = "pytest_bridge_capability_secret_value_0123456789"
os.environ.setdefault("PILL_BRIDGE_CAPABILITY", TEST_BRIDGE_CAPABILITY)
