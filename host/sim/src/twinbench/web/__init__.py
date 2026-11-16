"""Local static page adapter for the live board API."""

from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

STATIC_ROOT = Path(__file__).resolve().parents[4] / "web" / "static"


def mount_page(app: FastAPI) -> None:
    app.mount("/", StaticFiles(directory=STATIC_ROOT, html=True), name="board")
