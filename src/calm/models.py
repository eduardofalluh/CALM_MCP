from __future__ import annotations

from pydantic import BaseModel


class CALMHeaders(BaseModel):
    token: str
    base_url: str
    token_source: str | None = None
    user_email: str | None = None  # User email for audit logging
    read_only: bool = False  # the person may only read this tenant (Access = read in its access file)
    signed_in_user: str | None = None  # the person whose own SAP sign-in this is (OAuth); CALM records them
    verified_person: bool = False  # user_email is the person whose sign-in the server verified
