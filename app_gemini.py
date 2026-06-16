from __future__ import annotations

import os


os.environ.setdefault("AI_PROVIDER", "gemini")

from app import main


if __name__ == "__main__":
    main()
