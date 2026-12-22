"""Tests must never touch the real data file."""
import os
import tempfile

os.environ["SHIP_NO_NOTIFY"] = "1"  # no real desktop notifications from tests
os.environ["SHIP_DB"] = os.path.join(tempfile.mkdtemp(prefix="ship-test-"), "default.db")
