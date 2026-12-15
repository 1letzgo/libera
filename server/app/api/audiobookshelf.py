"""The connected Audiobookshelf server: settings, status and a manual refresh."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ..deps import AbsSvc
from ..services.audiobookshelf import AbsError

router = APIRouter()


class AbsSettings(BaseModel):
    url: str | None = None  # "" disconnects
    token: str | None = None  # None keeps the saved token; never returned


@router.get("/audiobookshelf")
def get_status(abs_svc: AbsSvc):
    return abs_svc.status()


@router.put("/audiobookshelf")
async def configure(req: AbsSettings, abs_svc: AbsSvc):
    try:
        abs_svc.configure(req.url, req.token)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if abs_svc.configured:
        return await abs_svc.sync()
    return abs_svc.status()


@router.post("/audiobookshelf/sync")
async def sync(abs_svc: AbsSvc):
    try:
        return await abs_svc.sync()
    except AbsError as e:
        raise HTTPException(400, str(e))
