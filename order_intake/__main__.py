"""Run: python -m order_intake            Reset: python -m order_intake reset-db"""

import logging
import sys
from pathlib import Path

import uvicorn
from dotenv import load_dotenv

from .app import create_app
from .config import ConfigError, Settings, db_path


def main():
    load_dotenv(Path(".env"))
    if sys.argv[1:] == ["reset-db"]:
        base = db_path()
        try:
            for suffix in ("", "-wal", "-shm"):
                Path(base + suffix).unlink(missing_ok=True)
        except PermissionError:
            sys.exit("The database is in use: stop the app first")
        print("database removed")
        return
    logging.basicConfig(level=logging.INFO)
    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        sys.exit(f"Cannot start: {exc}. See .env.example")
    uvicorn.run(create_app(settings), host="127.0.0.1", port=8000)


if __name__ == "__main__":
    main()
