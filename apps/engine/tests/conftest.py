import os
import sys
from pathlib import Path

ENGINE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ENGINE_DIR))

os.environ.setdefault("APPROVAL_SIGNING_KEY", "test-signing-key-for-unit-tests-only-0123456789")
for var in ("GOOGLE_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
    os.environ.pop(var, None)
