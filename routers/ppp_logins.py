"""Hotspot Sites > PPPoE logins: the CCR2004's /ppp secrets (db/ppp_logins.py).

Everything here needs Roles > Sites > Manage PPPoE logins (sites:manage_pppoe;
the built-in admin always has it): the list shows which logins exist and the
Show button reveals passwords, so even reading is behind it.
"""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from db import ppp_logins as logins
from db import ppp_router
from routers.auth import get_current_user
from routers.permissions import user_has_permission

router = APIRouter()

NOT_SET_UP = ("PPPoE logins aren't connected to the CCR2004 yet: the router address, login and certificate "
              "pin still have to be set in Render ({missing}).")


def require_ppp_manager(current_user: dict = Depends(get_current_user)):
    if not user_has_permission(current_user, "sites", "manage_pppoe"):
        raise HTTPException(status_code=403, detail="You don't have permission to manage PPPoE logins")
    return current_user


def _run(call, *args, **kwargs):
    """The router's and the input's problems as plain answers."""
    try:
        return call(*args, **kwargs)
    except ppp_router.PppRouterNotSetUp as e:
        raise HTTPException(status_code=503, detail=NOT_SET_UP.format(missing=e))
    except ppp_router.PppRouterError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except logins.LoginError as e:
        raise HTTPException(status_code=400, detail=str(e))


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NewLogin(Strict):
    name: str = Field(max_length=64)
    password: str = Field(max_length=64)
    profile: str = Field(min_length=1, max_length=128)
    disabled: bool = False


class LoginChange(Strict):
    name: Optional[str] = Field(default=None, max_length=64)
    password: Optional[str] = Field(default=None, max_length=64)
    profile: Optional[str] = Field(default=None, min_length=1, max_length=128)
    disabled: Optional[bool] = None
    disconnect: bool = False


class Disconnect(Strict):
    name: str = Field(max_length=64)


@router.get("/hotspot/ppp-logins")
def list_logins(current_user: dict = Depends(require_ppp_manager)):
    return _run(logins.listing)


@router.get("/hotspot/ppp-logins/{secret_id}/password")
def show_password(secret_id: str, current_user: dict = Depends(require_ppp_manager)):
    return _run(logins.password, _secret_id(secret_id), current_user["id"])


@router.post("/hotspot/ppp-logins")
def create_login(body: NewLogin, current_user: dict = Depends(require_ppp_manager)):
    return _run(logins.create, current_user["id"], body.name.strip(), body.password, body.profile, body.disabled)


@router.patch("/hotspot/ppp-logins/{secret_id}")
def change_login(secret_id: str, body: LoginChange, current_user: dict = Depends(require_ppp_manager)):
    name = body.name.strip() if body.name is not None else None
    return _run(logins.update, current_user["id"], _secret_id(secret_id), name=name, password=body.password,
                profile=body.profile, disabled=body.disabled, disconnect_now=body.disconnect)


@router.post("/hotspot/ppp-logins/disconnect")
def disconnect_login(body: Disconnect, current_user: dict = Depends(require_ppp_manager)):
    return _run(logins.disconnect, current_user["id"], body.name)


@router.get("/hotspot/ppp-logins/changes")
def login_changes(login: Optional[str] = None, current_user: dict = Depends(require_ppp_manager)):
    return logins.recent_changes(login, limit=100)


def _secret_id(value):
    """RouterOS ids look like *1A. The page sends them without the star."""
    value = value.lstrip("*")
    if not value or not all(c in "0123456789ABCDEFabcdef" for c in value) or len(value) > 8:
        raise HTTPException(status_code=400, detail="Unknown login")
    return "*" + value
