import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
TEMP = Path(tempfile.mkdtemp(prefix="job-hunt-demo-test-"))
shutil.copytree(ROOT / "config", TEMP / "config")
os.environ.update({
    "DB_PATH": str(TEMP / "test.db"),
    "CONFIG_DIR": str(TEMP / "config"),
    "SEED_DIR": str(ROOT / "data" / "seed"),
    "EXPORTS_DIR": str(TEMP / "exports"),
    "APPLICATIONS_CSV": "",
    "SCHEDULER_ENABLED": "false",
    "GEMINI_API_KEY": "",
    "AUTO_APPLY_ENABLED": "false",
    "AUTO_APPLY_REVIEWED": "false",
})

@pytest.fixture(scope="session", autouse=True)
def demo_data():
    from scripts.seed_demo import seed
    seed()
    yield
    shutil.rmtree(TEMP, ignore_errors=True)
