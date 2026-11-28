import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

for key, value in list(os.environ.items()):
    if key.startswith("DEEPSEEK") or key.startswith("BRIGHTO"):
        del os.environ[key]

import main  # noqa: E402

print("no keys      ->", main.DEEPSEEK_URL, "|", main.MODEL, "| key:", main.API_KEY_NAME if main.API_KEY else "none")
print("healthz      ->", main.healthz())

os.environ["BRIGHTO_API_KEY"] = "sk-probe-only"
import importlib  # noqa: E402

main = importlib.reload(main)
print("brighto key  ->", main.DEEPSEEK_URL, "|", main.MODEL, "| key:", main.API_KEY_NAME)
os.environ["DEEPSEEK_API_KEY"] = "sk-other"
main = importlib.reload(main)
print("both keys    ->", main.DEEPSEEK_URL, "|", main.MODEL, "| key:", main.API_KEY_NAME)