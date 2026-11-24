from __future__ import annotations

from typing import Any
from urllib.parse import quote, urlencode

import httpx

GITLAB_BASE = "https://gitlab.com"
GITLAB_API_BASE = f"{GITLAB_BASE}/api/v4"
GITLAB_AUTHORIZE_URL = f"{GITLAB_BASE}/oauth/authorize"
GITLAB_TOKEN_URL = f"{GITLAB_BASE}/oauth/token"

_TIMEOUT = httpx.Timeout(20.0, read=20.0)


def build_authorize_url(client_id: str, redirect_uri: str, state: str) -> str:
    return f"{GITLAB_AUTHORIZE_URL}?{urlencode({
        'client_id': client_id,
        'redirect_uri': redirect_uri,
        'response_type': 'code',
        'scope': 'read_user read_api',
        'state': state,
    })}"


async def exchange_code_for_token(
    client_id: str, client_secret: str, code: str, redirect_uri: str
) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        response = await client.post(GITLAB_TOKEN_URL, data={
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
        })
        response.raise_for_status()
        return response.json()


async def refresh_access_token(
    client_id: str, client_secret: str, refresh_token: str, redirect_uri: str
) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        response = await client.post(GITLAB_TOKEN_URL, data={
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
            "redirect_uri": redirect_uri,
        })
        response.raise_for_status()
        return response.json()


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _get(path: str, token: str, params: dict[str, Any] | None = None) -> Any:
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        response = await client.get(f"{GITLAB_API_BASE}{path}", headers=_headers(token), params=params)
        response.raise_for_status()
        return response.json()


async def _get_all(path: str, token: str, params: dict[str, Any] | None = None) -> list[Any]:
    results: list[Any] = []
    page = 1
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        while True:
            query = {**(params or {}), "per_page": 100, "page": page}
            response = await client.get(f"{GITLAB_API_BASE}{path}", headers=_headers(token), params=query)
            response.raise_for_status()
            results.extend(response.json())
            next_page = response.headers.get("x-next-page", "")
            if not next_page:
                break
            page = int(next_page)
    return results


async def get_authenticated_user(token: str) -> dict[str, str]:
    data = await _get("/user", token)
    return {
        "id": str(data["id"]),
        "login": data["username"],
        "avatar_url": data.get("avatar_url") or "",
    }


async def list_projects(token: str) -> list[dict[str, Any]]:
    projects = await _get_all(
        "/projects", token,
        {"membership": "true", "simple": "true", "order_by": "last_activity_at", "sort": "desc"},
    )
    return [{
        "id": str(project["id"]),
        "full_name": project["path_with_namespace"],
        "private": project.get("visibility") == "private",
        "default_branch": project.get("default_branch") or "main",
    } for project in projects]


async def list_projects_page(
    token: str, page: int, per_page: int = 30
) -> tuple[list[dict[str, Any]], bool, int | None]:
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        response = await client.get(
            f"{GITLAB_API_BASE}/projects",
            headers=_headers(token),
            params={
                "membership": "true",
                "simple": "true",
                "order_by": "last_activity_at",
                "sort": "desc",
                "page": page,
                "per_page": per_page,
            },
        )
        response.raise_for_status()
        projects = response.json()
        repositories = [{
            "id": str(project["id"]),
            "full_name": project["path_with_namespace"],
            "private": project.get("visibility") == "private",
            "default_branch": project.get("default_branch") or "main",
        } for project in projects]
        next_page = response.headers.get("x-next-page", "")
        total_header = response.headers.get("x-total", "")
        return repositories, bool(next_page), int(total_header) if total_header.isdigit() else None


async def list_branches(token: str, project_id: str) -> list[str]:
    project = quote(project_id, safe="")
    branches = await _get_all(f"/projects/{project}/repository/branches", token)
    return [branch["name"] for branch in branches]


async def list_python_files(token: str, project_id: str, branch: str) -> list[str]:
    project = quote(project_id, safe="")
    tree = await _get_all(
        f"/projects/{project}/repository/tree", token,
        {"ref": branch, "recursive": "true"},
    )
    return sorted(
        item["path"] for item in tree
        if item.get("type") == "blob" and item.get("path", "").endswith(".py")
    )


async def get_file_content(token: str, project_id: str, path: str, branch: str) -> str:
    project = quote(project_id, safe="")
    file_path = quote(path, safe="")
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        response = await client.get(
            f"{GITLAB_API_BASE}/projects/{project}/repository/files/{file_path}/raw",
            headers=_headers(token), params={"ref": branch},
        )
        response.raise_for_status()
        return response.text
