from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from dataclasses import dataclass
from urllib.parse import urlparse

from cryptography.fernet import Fernet, InvalidToken
from fastapi import Depends, Header, HTTPException, Request, Response

from . import storage


SESSION_COOKIE_NAME = "mynsn_session"
SESSION_TTL_SECONDS = int(os.environ.get("MYNSN_SESSION_TTL_SECONDS", str(7 * 24 * 60 * 60)))
_REDIRECT_URI = os.environ.get(
    "GITHUB_OAUTH_REDIRECT_URI", "http://127.0.0.1:8200/api/github/oauth/callback"
)
_REDIRECT_PARTS = urlparse(_REDIRECT_URI)
PUBLIC_ORIGIN = os.environ.get("MYNSN_PUBLIC_ORIGIN", "").rstrip("/") or (
    f"{_REDIRECT_PARTS.scheme}://{_REDIRECT_PARTS.netloc}"
)
_callback_path = _REDIRECT_PARTS.path
COOKIE_PATH = _callback_path.split("/api/", 1)[0].rstrip("/") + "/" if "/api/" in _callback_path else "/"
COOKIE_SECURE = urlparse(PUBLIC_ORIGIN).scheme == "https"


@dataclass(frozen=True)
class CurrentAccount:
    id: str
    session_id: str
    display_name: str
    avatar_url: str | None
    providers: list[dict]


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _fernet() -> Fernet:
    key = os.environ.get("MYNSN_TOKEN_ENCRYPTION_KEY", "")
    if not key:
        raise HTTPException(503, "伺服器尚未設定 MYNSN_TOKEN_ENCRYPTION_KEY")
    try:
        return Fernet(key.encode("ascii"))
    except (ValueError, TypeError) as exc:
        raise HTTPException(503, "MYNSN_TOKEN_ENCRYPTION_KEY 格式無效") from exc


def encrypt_provider_token(token: str) -> str:
    return _fernet().encrypt(token.encode("utf-8")).decode("ascii")


def decrypt_provider_token(token: str) -> str:
    try:
        return _fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except InvalidToken as exc:
        raise HTTPException(503, "無法解密 OAuth 憑證，請重新連結帳號") from exc


def create_session(account_id: str) -> tuple[str, str]:
    session_token = secrets.token_urlsafe(32)
    csrf_token = secrets.token_urlsafe(32)
    storage.create_auth_session(
        account_id,
        _hash_token(session_token),
        _hash_token(csrf_token),
        int(time.time()) + SESSION_TTL_SECONDS,
    )
    return session_token, csrf_token


def set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE_NAME,
        token,
        max_age=SESSION_TTL_SECONDS,
        path=COOKIE_PATH,
        secure=COOKIE_SECURE,
        httponly=True,
        samesite="lax",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(
        SESSION_COOKIE_NAME,
        path=COOKIE_PATH,
        secure=COOKIE_SECURE,
        httponly=True,
        samesite="lax",
    )


def delete_session_from_request(request: Request) -> None:
    token = request.cookies.get(SESSION_COOKIE_NAME, "")
    if token:
        storage.delete_auth_session(_hash_token(token))


def get_session_from_request(request: Request) -> tuple[str, dict] | None:
    token = request.cookies.get(SESSION_COOKIE_NAME, "")
    if not token:
        return None
    session = storage.get_auth_session(_hash_token(token), int(time.time()))
    if session is None:
        return None
    return token, session


def get_session_from_token(token: str) -> dict | None:
    if not token:
        return None
    return storage.get_auth_session(_hash_token(token), int(time.time()))


def require_current_account(request: Request) -> CurrentAccount:
    result = get_session_from_request(request)
    if result is None:
        raise HTTPException(401, "請先登入")
    _, session = result
    return CurrentAccount(
        id=session["account_id"],
        session_id=session["id"],
        display_name=session["display_name"],
        avatar_url=session["avatar_url"],
        providers=session["providers"],
    )


def require_csrf(
    request: Request,
    account: CurrentAccount = Depends(require_current_account),
    x_csrf_token: str = Header("", alias="X-CSRF-Token"),
) -> CurrentAccount:
    origin = request.headers.get("origin", "").rstrip("/")
    if not origin or origin != PUBLIC_ORIGIN:
        raise HTTPException(403, "請求來源驗證失敗")
    result = get_session_from_request(request)
    if result is None:
        raise HTTPException(401, "請先登入")
    _, session = result
    if not x_csrf_token or not hmac.compare_digest(
        _hash_token(x_csrf_token), session["csrf_token_hash"]
    ):
        raise HTTPException(403, "CSRF 驗證失敗")
    return account


def rotate_csrf(session_id: str) -> str:
    token = secrets.token_urlsafe(32)
    storage.update_session_csrf(session_id, _hash_token(token))
    return token
