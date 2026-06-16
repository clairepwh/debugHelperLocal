from __future__ import annotations

import os


os.environ.setdefault("AI_PROVIDER", "local")
os.environ.setdefault("LOCAL_MODEL_URL", "http://127.0.0.1:8000/analyze")

from app import main


if __name__ == "__main__":
    main()
