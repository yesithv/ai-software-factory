"""Start the AI Software Factory on the local loopback interface.

Usage (PowerShell, from the project folder):
    .\\.venv\\Scripts\\python.exe run.py
"""

from __future__ import annotations

import sys

from dotenv import load_dotenv

from app import create_app
from app.config import PROJECT_ROOT, ConfigError, load_settings


def main() -> int:
    load_dotenv(PROJECT_ROOT / ".env", override=False)
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    from waitress import serve

    app = create_app(settings)
    url = f"http://{settings.host}:{settings.port}"
    print(f"AI Software Factory is running at {url}  (press Ctrl+C to stop)", flush=True)
    serve(app, host=settings.host, port=settings.port, threads=8, ident="ai-software-factory")
    return 0


if __name__ == "__main__":
    sys.exit(main())
