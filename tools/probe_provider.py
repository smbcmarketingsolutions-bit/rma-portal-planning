import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import main

os.environ["DEEPSEEK_API_KEY"] = "sk-invalid-probe"
for base in (
    "https://api.deepseek.com",
    "https://llm.brighto.io",
    "https://llm.brighto.io/api",
    "https://llm.brighto.io/api/chat/completions",
):
    main.DEEPSEEK_URL = main.provider_route(base)
    main.DEEPSEEK_VENDOR = "DeepSeek" if "deepseek.com" in main.DEEPSEEK_URL else "The AI service"
    out = main.ask_deepseek("What did Ramon say about the $50 threshold?", None, [])
    print(f"{base:48} -> {main.DEEPSEEK_URL:52} {out['error']}")