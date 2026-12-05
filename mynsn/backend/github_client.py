"""GitHub REST API 薄客戶端。"""
from __future__ import annotations

import base64
from typing import Any
from urllib.parse import urlencode

import httpx

GITHUB_API_BASE = "https://api.github.com"
GITHUB_AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
GITHUB_ACCESS_TOKEN_URL = "https://github.com/login/oauth/access_token"

_TIMEOUT = httpx.Timeout(20.0, read=20.0)


def build_authorize_url(client_id: str, redirect_uri: str, state: str,
                        select_account: bool = False) -> str:
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": "repo",
        "state": state,
        "allow_signup": "false",
    }
    # 新增帳號時強制顯示 GitHub 的帳號選擇畫面：瀏覽器已經登入某個 GitHub 帳號、
    # 而且它授權過這個應用程式時，GitHub 預設會直接把那個帳號送回來，使用者沒機會換成別的帳號
    if select_account:
        params["prompt"] = "select_account"
    return f"{GITHUB_AUTHORIZE_URL}?{urlencode(params)}"


async def exchange_code_for_token(
    client_id: str, client_secret: str, code: str, redirect_uri: str
) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        resp = await client.post(
            GITHUB_ACCESS_TOKEN_URL,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "code": code,
                "redirect_uri": redirect_uri,
            },
            headers={"Accept": "application/json"},
        )
        resp.raise_for_status()
        return resp.json()


async def refresh_access_token(
    client_id: str, client_secret: str, refresh_token: str
) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        resp = await client.post(
            GITHUB_ACCESS_TOKEN_URL,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            },
            headers={"Accept": "application/json"},
        )
        resp.raise_for_status()
        return resp.json()


async def get_authenticated_user(token: str) -> dict[str, Any]:
    data = await _get("/user", token)
    return {"id": str(data["id"]), "login": data["login"], "avatar_url": data["avatar_url"]}


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


async def _get(path: str, token: str, params: dict[str, Any] | None = None) -> Any:
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        resp = await client.get(
            f"{GITHUB_API_BASE}{path}", headers=_headers(token), params=params
        )
        resp.raise_for_status()
        return resp.json()


async def list_repos(token: str) -> list[dict[str, Any]]:
    data = await _get(
        "/user/repos", token, params={"per_page": 100, "sort": "updated"}
    )
    return [
        {
            "full_name": r["full_name"],
            "owner": r["owner"]["login"],
            "name": r["name"],
            "private": r["private"],
            "default_branch": r["default_branch"],
        }
        for r in data
    ]


async def list_repos_page(
    token: str, page: int, per_page: int = 30
) -> tuple[list[dict[str, Any]], bool]:
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        response = await client.get(
            f"{GITHUB_API_BASE}/user/repos",
            headers=_headers(token),
            params={
                "page": page,
                "per_page": per_page,
                "sort": "updated",
            },
        )
        response.raise_for_status()
        data = response.json()
        repositories = [
            {
                "full_name": repo["full_name"],
                "owner": repo["owner"]["login"],
                "name": repo["name"],
                "private": repo["private"],
                "default_branch": repo["default_branch"],
            }
            for repo in data
        ]
        has_more = 'rel="next"' in response.headers.get("link", "")
        return repositories, has_more


async def list_branches(token: str, owner: str, repo: str) -> list[str]:
    data = await _get(f"/repos/{owner}/{repo}/branches", token, params={"per_page": 100})
    return [b["name"] for b in data]


async def list_python_files(token: str, owner: str, repo: str, branch: str) -> list[str]:
    data = await _get(
        f"/repos/{owner}/{repo}/git/trees/{branch}", token, params={"recursive": 1}
    )
    tree = data.get("tree", [])
    return sorted(
        item["path"] for item in tree if item.get("type") == "blob" and item["path"].endswith(".py")
    )


async def get_file_content(token: str, owner: str, repo: str, path: str, branch: str) -> str:
    data = await _get(f"/repos/{owner}/{repo}/contents/{path}", token, params={"ref": branch})
    if data.get("encoding") != "base64":
        raise ValueError(f"unexpected encoding: {data.get('encoding')}")
    return base64.b64decode(data["content"]).decode("utf-8")
