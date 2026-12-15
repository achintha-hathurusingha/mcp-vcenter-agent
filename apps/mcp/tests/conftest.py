import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("APPROVAL_SIGNING_KEY", "test-signing-key-for-unit-tests-only-0123456789")
os.environ["ENABLE_WRITE_ACTIONS"] = "true"  # read when the registry is imported
