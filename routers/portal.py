"""The Lipa10WIFI login page's content (db/portal_content.py).

GET /portal/content.json is public on purpose: the router's content-sync
script fetches it with no token, and everything in it is shown on the
public login page anyway. Customers' phones never call it.

The editor needs Roles > Sites > Edit Portal Content (sites:edit_portal;
the built-in admin always has it).
"""
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from db import portal_content as portal
from routers.auth import get_current_user
from routers.permissions import user_has_permission

router = APIRouter()
log = logging.getLogger(__name__)


@router.get("/portal/content.json")
def content_file():
    try:
        data = portal.file_bytes()
    except Exception as e:
        # Any answer but 200 leaves the router's file as it is. A blank or
        # default file here would wipe the page's announcement.
        log.warning("portal content.json unavailable: %s", e)
        return JSONResponse(status_code=503, content={"detail": "Portal content is unavailable right now."},
                            headers={"Cache-Control": "no-store"})
    return Response(content=data, media_type="application/json; charset=utf-8",
                    headers={"Cache-Control": "no-cache"})


def require_portal_editor(current_user: dict = Depends(get_current_user)):
    if not user_has_permission(current_user, "sites", "edit_portal"):
        raise HTTPException(status_code=403, detail="You don't have permission to edit the portal content")
    return current_user


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FaqItem(Strict):
    q: str = Field(default="", max_length=500)
    a: str = Field(default="", max_length=3000)


class PortalContent(Strict):
    phone: Optional[str] = Field(default=None, max_length=60)
    announcement: str = Field(default="", max_length=1500)
    faq: list[FaqItem] = Field(default_factory=list, max_length=60)


@router.get("/portal/content")
def get_content(current_user: dict = Depends(require_portal_editor)):
    return portal.for_editor()


@router.put("/portal/content")
def save_content(body: PortalContent, current_user: dict = Depends(require_portal_editor)):
    try:
        data = portal.save(body.phone, body.announcement, [item.model_dump() for item in body.faq],
                           current_user["id"])
    except portal.ContentError as e:
        raise HTTPException(status_code=400, detail=str(e))
    pushed = portal.push(data)
    return {**portal.for_editor(), "pushed": pushed}
