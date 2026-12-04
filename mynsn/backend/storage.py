"""環境（Environment）持久化：輕量 sqlite3（標準庫），維持 mynsn 一貫的薄後端風格，
不引入 ORM／新依賴。

三張表：
  environments — 一份原始碼＋測試設定（函式名稱、domain_types/bounds…）
  versions     — 環境的原始碼歷程；同一份原始碼（sha256 相同）不會重複建版本
  runs         — 每次針對某個環境、某個版本送出的測試生成，完成後把 ifl_api 的完整
                 結果整包存進 result_json——ifl_api 自己的 JobStore 是純記憶體＋1 小時
                 TTL（見 ifl_api/jobs.py），run 完成後這裡存的資料才是真正持久的。

所有函式都用「一次呼叫開一條連線、做完就關」的方式，不維護長駐連線／連線池——
這是單人本機工具，不需要處理連線併發，圖的是簡單、不會有奇怪的執行緒共用問題。
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

DB_PATH = Path(
    os.environ.get(
        "MYNSN_DB_PATH",
        str(Path(__file__).resolve().parent / "data" / "mynsn.db"),
    )
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS environments (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    language TEXT NOT NULL DEFAULT 'python',
    test_type TEXT NOT NULL DEFAULT 'mcdc',
    func_name TEXT NOT NULL,
    func_signature TEXT NOT NULL,
    domain_context TEXT DEFAULT '',
    domain_types TEXT NOT NULL,
    domain_bounds TEXT NOT NULL,
    parsed_requirements TEXT NOT NULL DEFAULT '[]',
    owner_account_id TEXT REFERENCES accounts(id),
    current_version_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    avatar_url TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_identities (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    provider_user_id TEXT NOT NULL,
    provider_login TEXT,
    avatar_url TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(provider, provider_user_id)
);
CREATE TABLE IF NOT EXISTS auth_sessions (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    token_hash TEXT NOT NULL UNIQUE,
    csrf_token_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    last_seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_credentials (
    identity_id TEXT PRIMARY KEY REFERENCES oauth_identities(id) ON DELETE CASCADE,
    access_token_encrypted TEXT NOT NULL,
    refresh_token_encrypted TEXT,
    access_token_expires_at INTEGER,
    refresh_token_expires_at INTEGER,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS versions (
    id TEXT PRIMARY KEY,
    env_id TEXT NOT NULL REFERENCES environments(id) ON DELETE CASCADE,
    source_code TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS requirement_versions (
    id TEXT PRIMARY KEY,
    env_id TEXT NOT NULL REFERENCES environments(id) ON DELETE CASCADE,
    requirements_json TEXT NOT NULL,
    requirements_hash TEXT NOT NULL,
    domain_context TEXT NOT NULL DEFAULT '',
    domain_types TEXT NOT NULL DEFAULT '{}',
    domain_bounds TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    env_id TEXT NOT NULL REFERENCES environments(id) ON DELETE CASCADE,
    version_id TEXT NOT NULL REFERENCES versions(id),
    requirement_version_id TEXT REFERENCES requirement_versions(id),
    ifl_job_id TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    llm_provider TEXT,
    llm_model TEXT,
    created_at TEXT NOT NULL,
    finished_at TEXT,
    result_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_versions_env ON versions(env_id);
CREATE INDEX IF NOT EXISTS idx_requirement_versions_env ON requirement_versions(env_id);
CREATE INDEX IF NOT EXISTS idx_runs_env ON runs(env_id);
CREATE INDEX IF NOT EXISTS idx_runs_ifl_job ON runs(ifl_job_id);
CREATE INDEX IF NOT EXISTS idx_auth_sessions_account ON auth_sessions(account_id);
"""
# idx_runs_requirement_version 刻意不放進 _SCHEMA：舊資料庫的 runs 表這時候還沒有
# requirement_version_id 欄位（要等下面 _MIGRATIONS 的 ALTER TABLE 先補上），在
# executescript(_SCHEMA) 當下就對這欄建索引會直接撞 "no such column"。新資料庫走
# CREATE TABLE 時欄位就已經在，不受影響，所以搬到 _MIGRATIONS、排在補欄位之後即可。


def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def _session() -> Iterator[sqlite3.Connection]:
    conn = _connect()
    try:
        with conn:  # 交易範圍：成功自動 commit、例外自動 rollback
            yield conn
    finally:
        conn.close()


# 給「_SCHEMA 建表時就有」之後才新增的欄位用的手動 migration——CREATE TABLE IF NOT
# EXISTS 不會幫已存在的舊表補欄位，所以新欄位要額外用 ALTER TABLE 補上。用
# try/except 包起來讓它可以重複執行：欄位已存在時 sqlite 會丟錯，直接忽略即可。
_MIGRATIONS = [
    "ALTER TABLE environments ADD COLUMN test_type TEXT NOT NULL DEFAULT 'mcdc'",
    "ALTER TABLE environments ADD COLUMN parsed_requirements TEXT NOT NULL DEFAULT '[]'",
    "ALTER TABLE environments ADD COLUMN current_requirement_version_id TEXT",
    "ALTER TABLE runs ADD COLUMN requirement_version_id TEXT REFERENCES requirement_versions(id)",
    "ALTER TABLE requirement_versions ADD COLUMN domain_context TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE requirement_versions ADD COLUMN domain_types TEXT NOT NULL DEFAULT '{}'",
    "ALTER TABLE requirement_versions ADD COLUMN domain_bounds TEXT NOT NULL DEFAULT '{}'",
    "CREATE INDEX IF NOT EXISTS idx_runs_requirement_version ON runs(requirement_version_id)",
    "ALTER TABLE runs ADD COLUMN partial_progress_json TEXT",
    "ALTER TABLE environments ADD COLUMN owner_account_id TEXT REFERENCES accounts(id)",
    "CREATE INDEX IF NOT EXISTS idx_environments_owner ON environments(owner_account_id)",
    "ALTER TABLE oauth_identities ADD COLUMN avatar_url TEXT",
]


def init_db() -> None:
    conn = _connect()
    try:
        conn.executescript(_SCHEMA)
        conn.commit()
        for stmt in _MIGRATIONS:
            try:
                conn.execute(stmt)
                conn.commit()
            except sqlite3.OperationalError:
                pass  # 欄位已存在（舊資料庫升級後常見），忽略即可
    finally:
        conn.close()


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _new_id() -> str:
    return uuid.uuid4().hex


def _hash_source(source_code: str) -> str:
    return hashlib.sha256(source_code.encode("utf-8")).hexdigest()


def _hash_requirements(
    requirements: list[dict[str, Any]], domain_context: str = "",
    domain_types: dict[str, str] | None = None,
    domain_bounds: dict[str, list[int | float]] | None = None,
) -> str:
    return hashlib.sha256(
        json.dumps({"requirements": requirements, "domain_context": domain_context,
                    "domain_types": domain_types or {}, "domain_bounds": domain_bounds or {}},
                   sort_keys=True).encode("utf-8")
    ).hexdigest()


# ── accounts and sessions ───────────────────────────────────────────────────


def upsert_oauth_account(
    provider: str,
    provider_user_id: str,
    provider_login: str,
    avatar_url: str | None,
    target_account_id: str | None = None,
) -> tuple[dict[str, Any], str]:
    now = _now()
    with _session() as conn:
        identity = conn.execute(
            "SELECT * FROM oauth_identities WHERE provider=? AND provider_user_id=?",
            (provider, provider_user_id),
        ).fetchone()
        if identity is None:
            account_id = target_account_id or _new_id()
            identity_id = _new_id()
            if target_account_id is None:
                conn.execute(
                    "INSERT INTO accounts (id, display_name, avatar_url, created_at, updated_at) VALUES (?,?,?,?,?)",
                    (account_id, provider_login, avatar_url, now, now),
                )
            elif conn.execute("SELECT 1 FROM accounts WHERE id=?", (account_id,)).fetchone() is None:
                raise ValueError("找不到要綁定的 myNSN 帳號")
            conn.execute(
                "INSERT INTO oauth_identities "
                "(id, account_id, provider, provider_user_id, provider_login, avatar_url, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (identity_id, account_id, provider, provider_user_id, provider_login, avatar_url, now, now),
            )
        else:
            account_id = identity["account_id"]
            identity_id = identity["id"]
            if target_account_id is not None and account_id != target_account_id:
                raise ValueError("此平台帳號已綁定其他 myNSN 帳號")
            conn.execute(
                "UPDATE oauth_identities SET provider_login=?, avatar_url=?, updated_at=? WHERE id=?",
                (provider_login, avatar_url, now, identity_id),
            )
        account = conn.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
        return dict(account), identity_id


def save_oauth_credential(
    identity_id: str,
    access_token_encrypted: str,
    refresh_token_encrypted: str | None = None,
    access_token_expires_at: int | None = None,
    refresh_token_expires_at: int | None = None,
) -> None:
    with _session() as conn:
        conn.execute(
            """INSERT INTO oauth_credentials
               (identity_id, access_token_encrypted, refresh_token_encrypted,
                access_token_expires_at, refresh_token_expires_at, updated_at)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(identity_id) DO UPDATE SET
                 access_token_encrypted=excluded.access_token_encrypted,
                 refresh_token_encrypted=excluded.refresh_token_encrypted,
                 access_token_expires_at=excluded.access_token_expires_at,
                 refresh_token_expires_at=excluded.refresh_token_expires_at,
                 updated_at=excluded.updated_at""",
            (
                identity_id, access_token_encrypted, refresh_token_encrypted,
                access_token_expires_at, refresh_token_expires_at, _now(),
            ),
        )


def get_oauth_credential(
    account_id: str, provider: str, identity_id: str | None = None
) -> dict[str, Any] | None:
    with _session() as conn:
        row = conn.execute(
            """SELECT c.*, i.provider_user_id, i.provider_login
               FROM oauth_credentials c
               JOIN oauth_identities i ON i.id=c.identity_id
               WHERE i.account_id=? AND i.provider=?
                 AND (? IS NULL OR i.id=?)
               ORDER BY i.created_at
               LIMIT 1""",
            (account_id, provider, identity_id, identity_id),
        ).fetchone()
        return dict(row) if row else None


def create_auth_session(
    account_id: str,
    token_hash: str,
    csrf_token_hash: str,
    expires_at: int,
) -> str:
    session_id = _new_id()
    now = _now()
    with _session() as conn:
        conn.execute(
            "INSERT INTO auth_sessions "
            "(id, account_id, token_hash, csrf_token_hash, created_at, expires_at, last_seen_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (session_id, account_id, token_hash, csrf_token_hash, now, expires_at, now),
        )
    return session_id


def get_auth_session(token_hash: str, now_epoch: int) -> dict[str, Any] | None:
    with _session() as conn:
        row = conn.execute(
            """SELECT s.*, a.display_name, a.avatar_url
               FROM auth_sessions s
               JOIN accounts a ON a.id=s.account_id
               WHERE s.token_hash=? AND s.expires_at>?""",
            (token_hash, now_epoch),
        ).fetchone()
        if row is None:
            return None
        conn.execute(
            "UPDATE auth_sessions SET last_seen_at=? WHERE id=?",
            (_now(), row["id"]),
        )
        result = dict(row)
        identities = conn.execute(
            "SELECT id, provider, provider_user_id, provider_login, avatar_url "
            "FROM oauth_identities WHERE account_id=? ORDER BY created_at",
            (row["account_id"],),
        ).fetchall()
        result["providers"] = [dict(item) for item in identities]
        return result


def update_session_csrf(session_id: str, csrf_token_hash: str) -> None:
    with _session() as conn:
        conn.execute(
            "UPDATE auth_sessions SET csrf_token_hash=? WHERE id=?",
            (csrf_token_hash, session_id),
        )


def delete_auth_session(token_hash: str) -> None:
    with _session() as conn:
        conn.execute("DELETE FROM auth_sessions WHERE token_hash=?", (token_hash,))


def delete_oauth_identity(account_id: str, identity_id: str) -> None:
    with _session() as conn:
        identities = conn.execute(
            "SELECT id FROM oauth_identities WHERE account_id=?",
            (account_id,),
        ).fetchall()
        if not any(row["id"] == identity_id for row in identities):
            raise ValueError("找不到要解除的連結帳號")
        if len(identities) <= 1:
            raise ValueError("至少需要保留一個登入帳號")
        conn.execute(
            "DELETE FROM oauth_identities WHERE id=? AND account_id=?",
            (identity_id, account_id),
        )


# ── environments ─────────────────────────────────────────────────────────────


def create_environment(
    owner_account_id: str,
    name: str,
    language: str,
    func_name: str,
    func_signature: str,
    domain_context: str,
    domain_types: dict[str, str],
    domain_bounds: dict[str, list[int]],
    parsed_requirements: list[dict[str, Any]],
    source_code: str,
    test_type: str = "mcdc",
) -> str:
    """建立新環境＋初始版本＋初始需求快照，回傳 env_id。"""
    env_id = _new_id()
    version_id = _new_id()
    requirement_version_id = _new_id()
    now = _now()
    with _session() as conn:
        # 先建 environments（current_version_id／current_requirement_version_id 暫時留
        # NULL）再建 versions／requirement_versions，順序不能反過來——兩張表的
        # env_id 都有外鍵約束，指向的 environments 列必須先存在，不然會踩
        # FOREIGN KEY constraint failed。
        conn.execute(
            """INSERT INTO environments
               (id, name, language, test_type, func_name, func_signature, domain_context,
                domain_types, domain_bounds, parsed_requirements, current_version_id,
                current_requirement_version_id, owner_account_id, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                env_id, name, language, test_type, func_name, func_signature, domain_context,
                json.dumps(domain_types), json.dumps(domain_bounds), json.dumps(parsed_requirements),
                None, None, owner_account_id, now, now,
            ),
        )
        conn.execute(
            "INSERT INTO versions (id, env_id, source_code, source_hash, created_at) VALUES (?,?,?,?,?)",
            (version_id, env_id, source_code, _hash_source(source_code), now),
        )
        conn.execute(
            "INSERT INTO requirement_versions (id, env_id, requirements_json, requirements_hash, domain_context, domain_types, domain_bounds, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (requirement_version_id, env_id, json.dumps(parsed_requirements),
             _hash_requirements(parsed_requirements, domain_context, domain_types, domain_bounds),
             domain_context, json.dumps(domain_types), json.dumps(domain_bounds), now),
        )
        conn.execute(
            "UPDATE environments SET current_version_id=?, current_requirement_version_id=? WHERE id=?",
            (version_id, requirement_version_id, env_id),
        )
    return env_id


def _row_to_environment(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["name"],
        "language": row["language"],
        "test_type": row["test_type"],
        "func_name": row["func_name"],
        "func_signature": row["func_signature"],
        "domain_context": row["domain_context"],
        "domain_types": json.loads(row["domain_types"]),
        "domain_bounds": json.loads(row["domain_bounds"]),
        "parsed_requirements": json.loads(row["parsed_requirements"]),
        "owner_account_id": row["owner_account_id"],
        "current_version_id": row["current_version_id"],
        "current_requirement_version_id": row["current_requirement_version_id"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def get_environment(env_id: str, owner_account_id: str | None = None) -> dict[str, Any] | None:
    """回傳環境詳情，含目前版本的原始碼（source_code 欄位）。"""
    with _session() as conn:
        if owner_account_id is None:
            row = conn.execute("SELECT * FROM environments WHERE id=?", (env_id,)).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM environments WHERE id=? AND owner_account_id=?",
                (env_id, owner_account_id),
            ).fetchone()
        if row is None:
            return None
        env = _row_to_environment(row)
        ver = conn.execute(
            "SELECT source_code FROM versions WHERE id=?", (row["current_version_id"],)
        ).fetchone()
        env["source_code"] = ver["source_code"] if ver else ""
        return env


def list_environments(owner_account_id: str) -> list[dict[str, Any]]:
    """程式庫列表：每個環境附上最新一次執行的狀態／覆蓋率。"""
    with _session() as conn:
        rows = conn.execute(
            "SELECT * FROM environments WHERE owner_account_id=? ORDER BY updated_at DESC",
            (owner_account_id,),
        ).fetchall()
        envs = []
        for row in rows:
            env = _row_to_environment(row)
            latest = conn.execute(
                "SELECT id, status, result_json, created_at, finished_at FROM runs "
                "WHERE env_id=? ORDER BY created_at DESC LIMIT 1",
                (row["id"],),
            ).fetchone()
            env["latest_run"] = _run_summary(latest) if latest else None
            envs.append(env)
        return envs


def update_environment_meta(
    env_id: str,
    func_name: str,
    func_signature: str,
    domain_context: str,
    domain_types: dict[str, str],
    domain_bounds: dict[str, list[int]],
    parsed_requirements: list[dict[str, Any]],
) -> None:
    """更新環境的測試設定（不含原始碼——原始碼變更走 get_or_create_version）。
    需求內容變更走 get_or_create_requirement_version，同樣是「內容沒變就沿用舊快照，
    變了才新增一筆歷史紀錄」，不是每次都覆蓋。"""
    get_or_create_requirement_version(
        env_id, parsed_requirements, domain_context, domain_types, domain_bounds
    )
    with _session() as conn:
        conn.execute(
            """UPDATE environments
               SET func_name=?, func_signature=?, domain_context=?, domain_types=?,
                   domain_bounds=?, parsed_requirements=?, updated_at=?
               WHERE id=?""",
            (
                func_name, func_signature, domain_context,
                json.dumps(domain_types), json.dumps(domain_bounds),
                json.dumps(parsed_requirements), _now(), env_id,
            ),
        )


def delete_environment(env_id: str) -> None:
    with _session() as conn:
        conn.execute("DELETE FROM environments WHERE id=?", (env_id,))


# ── versions ─────────────────────────────────────────────────────────────────


def get_or_create_version(env_id: str, source_code: str) -> tuple[str, bool]:
    """比對這次的原始碼跟目前版本的 sha256：相同就沿用既有版本（回傳 is_new=False），
    不同才新增一列版本紀錄並把它設為目前版本（is_new=True）。這是追蹤程式碼變更的機制。
    """
    new_hash = _hash_source(source_code)
    with _session() as conn:
        row = conn.execute(
            """SELECT v.id AS version_id, v.source_hash FROM environments e
               JOIN versions v ON v.id = e.current_version_id
               WHERE e.id = ?""",
            (env_id,),
        ).fetchone()
        if row is not None and row["source_hash"] == new_hash:
            return row["version_id"], False

        version_id = _new_id()
        now = _now()
        conn.execute(
            "INSERT INTO versions (id, env_id, source_code, source_hash, created_at) VALUES (?,?,?,?,?)",
            (version_id, env_id, source_code, new_hash, now),
        )
        conn.execute(
            "UPDATE environments SET current_version_id=?, updated_at=? WHERE id=?",
            (version_id, now, env_id),
        )
        return version_id, True


def list_versions(env_id: str) -> list[dict[str, Any]]:
    with _session() as conn:
        rows = conn.execute(
            "SELECT id, source_hash, created_at FROM versions WHERE env_id=? ORDER BY created_at ASC",
            (env_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_version_source(version_id: str) -> str | None:
    with _session() as conn:
        row = conn.execute("SELECT source_code FROM versions WHERE id=?", (version_id,)).fetchone()
        return row["source_code"] if row else None


def diff_versions(env_id: str, version_id_a: str, version_id_b: str) -> str:
    """兩個版本原始碼的 unified diff 文字（標準庫 difflib，不引入新依賴）。

    n（context 行數）刻意設成兩份原始碼加起來的總行數，逼 difflib 把整份檔案
    當成單一 hunk 輸出、context 行一行都不省略——前端「版本」分頁要顯示完整
    程式碼（搭配語法上色），不是只看變更周圍幾行的傳統 patch 片段。
    """
    with _session() as conn:
        rows = conn.execute(
            "SELECT id, source_code FROM versions WHERE env_id=? AND id IN (?,?)",
            (env_id, version_id_a, version_id_b),
        ).fetchall()
    sources = {row["id"]: row["source_code"] for row in rows}
    if version_id_a not in sources or version_id_b not in sources:
        return ""
    src_a_lines = sources[version_id_a].splitlines(keepends=True)
    src_b_lines = sources[version_id_b].splitlines(keepends=True)
    full_context = len(src_a_lines) + len(src_b_lines)
    lines = difflib.unified_diff(
        src_a_lines,
        src_b_lines,
        fromfile="version_a",
        tofile="version_b",
        n=full_context,
    )
    return "".join(lines)


def get_env_version_source(env_id: str, version_id: str) -> str | None:
    """某個版本的原始碼；版本不屬於這個環境時回傳 None。"""
    with _session() as conn:
        row = conn.execute(
            "SELECT source_code FROM versions WHERE env_id=? AND id=?", (env_id, version_id),
        ).fetchone()
    return row["source_code"] if row else None


def diff_version_against_source(env_id: str, version_id: str, source_code: str) -> str | None:
    """某個已存版本 → 任意原始碼（例如編輯區目前、尚未儲存的內容）的完整檔案 diff。
    格式與 diff_versions 相同（單一 hunk、不省略 context），前端可共用同一個繪製邏輯。
    版本不屬於這個環境時回傳 None。"""
    with _session() as conn:
        row = conn.execute(
            "SELECT source_code FROM versions WHERE env_id=? AND id=?", (env_id, version_id),
        ).fetchone()
    if row is None:
        return None

    def _lines(text: str) -> list[str]:
        # 最後一行補上換行，否則 difflib 會把它和下一行黏在一起輸出
        return [line if line.endswith("\n") else line + "\n" for line in text.splitlines(keepends=True)]

    old_lines, new_lines = _lines(row["source_code"]), _lines(source_code)
    return "".join(difflib.unified_diff(
        old_lines, new_lines, fromfile="version", tofile="current",
        n=len(old_lines) + len(new_lines),
    ))


# ── requirement_versions ────────────────────────────────────────────────────
# 跟 versions（程式碼歷程）同一套邏輯，只是比對對象換成需求快照的內容 hash：
# 內容沒變就沿用既有快照，變了才新增一筆歷史紀錄並把它設為目前快照。


def get_or_create_requirement_version(
    env_id: str, requirements: list[dict[str, Any]], domain_context: str = "",
    domain_types: dict[str, str] | None = None,
    domain_bounds: dict[str, list[int | float]] | None = None,
) -> tuple[str, bool]:
    new_hash = _hash_requirements(requirements, domain_context, domain_types, domain_bounds)
    with _session() as conn:
        row = conn.execute(
            """SELECT rv.id AS requirement_version_id, rv.requirements_hash FROM environments e
               JOIN requirement_versions rv ON rv.id = e.current_requirement_version_id
               WHERE e.id = ?""",
            (env_id,),
        ).fetchone()
        if row is not None and row["requirements_hash"] == new_hash:
            return row["requirement_version_id"], False

        requirement_version_id = _new_id()
        now = _now()
        conn.execute(
            "INSERT INTO requirement_versions (id, env_id, requirements_json, requirements_hash, domain_context, domain_types, domain_bounds, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (requirement_version_id, env_id, json.dumps(requirements), new_hash,
             domain_context, json.dumps(domain_types or {}), json.dumps(domain_bounds or {}), now),
        )
        conn.execute(
            "UPDATE environments SET current_requirement_version_id=? WHERE id=?",
            (requirement_version_id, env_id),
        )
        return requirement_version_id, True


def list_requirement_versions(env_id: str) -> list[dict[str, Any]]:
    with _session() as conn:
        rows = conn.execute(
            "SELECT id, requirements_hash, created_at FROM requirement_versions "
            "WHERE env_id=? ORDER BY created_at ASC",
            (env_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_requirement_version(
    requirement_version_id: str, env_id: str | None = None
) -> dict[str, Any] | None:
    with _session() as conn:
        if env_id is None:
            row = conn.execute(
                "SELECT requirements_json, domain_context, domain_types, domain_bounds "
                "FROM requirement_versions WHERE id=?",
                (requirement_version_id,),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT requirements_json, domain_context, domain_types, domain_bounds "
                "FROM requirement_versions WHERE id=? AND env_id=?",
                (requirement_version_id, env_id),
            ).fetchone()
        return ({"requirements": json.loads(row["requirements_json"]),
                 "domain_context": row["domain_context"],
                 "domain_types": json.loads(row["domain_types"]),
                 "domain_bounds": json.loads(row["domain_bounds"])} if row else None)


def list_source_versions_for_requirement_version(requirement_version_id: str) -> list[dict[str, Any]]:
    """這個需求快照實際被哪些程式碼版本的執行紀錄使用過——透過 runs 表關聯，
    不是單純比對時間先後，是「真的有一次執行同時用了這個需求快照＋這個程式碼版本」。"""
    with _session() as conn:
        rows = conn.execute(
            """SELECT DISTINCT v.id, v.source_hash, v.created_at
               FROM runs r JOIN versions v ON v.id = r.version_id
               WHERE r.requirement_version_id = ?
               ORDER BY v.created_at ASC""",
            (requirement_version_id,),
        ).fetchall()
        return [dict(r) for r in rows]


# ── runs ─────────────────────────────────────────────────────────────────────


def create_run(
    env_id: str,
    version_id: str,
    requirement_version_id: str | None,
    ifl_job_id: str | None,
    llm_provider: str,
    llm_model: str,
) -> str:
    run_id = _new_id()
    with _session() as conn:
        conn.execute(
            """INSERT INTO runs
               (id, env_id, version_id, requirement_version_id, ifl_job_id, status,
                llm_provider, llm_model, created_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                run_id, env_id, version_id, requirement_version_id, ifl_job_id,
                "running", llm_provider, llm_model, _now(),
            ),
        )
    return run_id


def update_run_status(run_id: str, status: str, result: dict[str, Any] | None = None) -> None:
    with _session() as conn:
        if result is not None:
            conn.execute(
                "UPDATE runs SET status=?, finished_at=?, result_json=? WHERE id=?",
                (status, _now(), json.dumps(result), run_id),
            )
        else:
            conn.execute(
                "UPDATE runs SET status=?, finished_at=? WHERE id=?",
                (status, _now(), run_id),
            )


def save_partial_progress(run_id: str, progress: dict[str, Any]) -> None:
    """測試被中斷（取消）時沒有完整結果可存，但 ifl_api 取消當下會回傳它記到的
    最後進度（iteration／test_case_count／latest_case）——存這個，讓報告頁至少
    能說「中斷時跑到哪」，不用直接顯示「沒有可用的最終結果」。"""
    with _session() as conn:
        conn.execute(
            "UPDATE runs SET partial_progress_json=? WHERE id=?",
            (json.dumps(progress), run_id),
        )


def snapshot_run_result_by_ifl_job_id(ifl_job_id: str, status: str, result: dict[str, Any]) -> bool:
    """結果快照的掛勾點：ifl_api job 完成、前端照舊呼叫 GET .../result 時，
    後端順便查一次這個 job_id 是不是某個 run 的 ifl_job_id、而且還沒存過結果——
    有的話就整包存下來。回傳是否真的存了（給呼叫端記 log／debug 用，非必要）。
    """
    with _session() as conn:
        row = conn.execute(
            "SELECT r.id, v.source_code, e.func_name, rv.requirements_json FROM runs r "
            "JOIN versions v ON v.id = r.version_id "
            "JOIN environments e ON e.id = r.env_id "
            "LEFT JOIN requirement_versions rv ON rv.id = r.requirement_version_id "
            "WHERE r.ifl_job_id=? AND r.result_json IS NULL",
            (ifl_job_id,),
        ).fetchone()
        if row is None:
            return False
        run_id = row["id"]
        source_code, func_name = row["source_code"], row["func_name"]
        requirements = json.loads(row["requirements_json"]) if row["requirements_json"] else []

    # 規格判斷要實際執行受測程式，放在交易外面做；結果跟著快照一起存，
    # 之後報告與覆蓋率趨勢都直接讀，不必每次重跑
    if requirements and func_name and isinstance(result, dict):
        try:
            from . import spec_oracle
            oracle = spec_oracle.evaluate_run(source_code, func_name, requirements, result)
            if oracle is not None:
                result = {**result, "spec_oracle": oracle}
        except Exception:  # noqa: BLE001 — 規格判斷失敗不能擋住結果存檔
            pass

    with _session() as conn:
        cursor = conn.execute(
            "UPDATE runs SET status=?, finished_at=?, result_json=? WHERE id=? AND result_json IS NULL",
            (status, _now(), json.dumps(result), run_id),
        )
        return cursor.rowcount > 0


def update_run_status_by_ifl_job_id(ifl_job_id: str, status: str) -> None:
    """給失敗／取消的終結狀態用（成功的走 snapshot_run_result_by_ifl_job_id，
    因為那個情況需要把結果整包存下來，不只是改狀態）。已經有 result_json 的
    run 不會被這裡覆蓋，避免競態把已經存好的成功結果蓋成別的狀態。"""
    with _session() as conn:
        conn.execute(
            "UPDATE runs SET status=?, finished_at=? WHERE ifl_job_id=? AND result_json IS NULL",
            (status, _now(), ifl_job_id),
        )


def delete_run(run_id: str) -> bool:
    """Delete one persisted test run without touching its environment or versions."""
    with _session() as conn:
        cursor = conn.execute("DELETE FROM runs WHERE id=?", (run_id,))
        return cursor.rowcount > 0


# 需求追溯覆蓋率的比對邏輯是前端 buildRequirementTrace／conditionRequirementMatches
# （見 mynsn/frontend/index.html）的 Python 對照版，兩邊算法必須保持一致——這裡
# 算的是「歷史執行紀錄」這條線用的，前端那份算的是「目前選中的單次執行」那份
# 詳細報告，各自獨立維護，改一邊要記得看看另一邊要不要跟著改。
_IDENTIFIER_RE = re.compile(r"[A-Za-z_]\w*")
_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")
_RESERVED_WORDS = {"and", "or", "not", "true", "false", "True", "False"}


def _condition_requirement_matches(
    expression: str, requirements: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    variables = sorted({
        tok for tok in _IDENTIFIER_RE.findall(expression) if tok not in _RESERVED_WORDS
    })
    expression_numbers = _NUMBER_RE.findall(expression)
    matches = []
    for req in requirements:
        if req.get("category") != "behavior":
            continue
        req_params = req.get("parameters") or []
        if not variables or not all(name in req_params for name in variables):
            continue
        if not expression_numbers:
            matches.append(req)
            continue
        req_text = f"{req.get('statement', '')} {req.get('source_quote', '')}"
        req_numbers = _NUMBER_RE.findall(req_text)
        if all(n in req_numbers for n in expression_numbers):
            matches.append(req)
    return matches


def _requirement_trace_pct(
    result: dict[str, Any], requirements: list[dict[str, Any]]
) -> float | None:
    gap_map = result.get("gap_coverage_map") or {}
    if not gap_map:
        return None
    by_condition: dict[str, list[dict[str, Any]]] = {}
    for key, info in gap_map.items():
        gap = {"key": key, **info}
        cid = gap.get("condition_id") or key
        by_condition.setdefault(cid, []).append(gap)
    if not by_condition:
        return None
    # 規格判斷（spec_oracle.py）：佐證這個條件被覆蓋的案例，只要有一個的實際輸出
    # 跟需求預期不符，這個條件就不算「符合需求的覆蓋」
    oracle_gaps = ((result.get("spec_oracle") or {}).get("gaps")) or {}
    covered = 0
    for gaps in by_condition.values():
        expression = gaps[0].get("condition_expr") or gaps[0].get("condition_id") or ""
        matches = _condition_requirement_matches(expression, requirements)
        structurally_covered = all(g.get("status") == "covered" for g in gaps)
        violates = any(
            (oracle_gaps.get(g["key"]) or {}).get("verdict") == "fail" for g in gaps
        )
        if structurally_covered and matches and not violates:
            covered += 1
    return round((covered / len(by_condition)) * 1000) / 10


def _run_summary(
    row: sqlite3.Row, requirements: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    coverage_pct = None
    raw_coverage_pct = None
    feasible_coverage_pct = None
    requirement_trace_pct = None
    if row["result_json"]:
        try:
            result = json.loads(row["result_json"])
            raw_coverage_pct = round(
                result.get("raw_coverage", result.get("final_coverage", 0.0)) * 100, 1
            )
            feasible_coverage_pct = round(
                result.get("feasible_coverage", result.get("final_coverage", 0.0)) * 100, 1
            )
            coverage_pct = raw_coverage_pct
            if requirements is not None:
                requirement_trace_pct = _requirement_trace_pct(result, requirements)
        except (ValueError, TypeError, AttributeError):
            pass
    return {
        "id": row["id"],
        "status": row["status"],
        "coverage_pct": coverage_pct,
        "raw_coverage_pct": raw_coverage_pct,
        "feasible_coverage_pct": feasible_coverage_pct,
        "requirement_trace_pct": requirement_trace_pct,
        "created_at": row["created_at"],
        "finished_at": row["finished_at"],
    }


def list_runs(env_id: str) -> list[dict[str, Any]]:
    """執行歷程列表——JOIN versions 一併帶出這次執行當時測的是哪個版本
    （version_hash），讓執行紀錄的顯示名稱可以標出對應版本，不用另外查一次。
    再 LEFT JOIN requirement_versions 帶出當時生效的需求快照，讓覆蓋率趨勢圖
    的「需求追溯」這條線可以算出每一次歷史執行當下真正對得上的需求版本，
    不會被之後才改過的需求文字污染（LEFT JOIN 是因為 requirement_version_id
    在還沒補齊需求功能之前建立的舊 run 上可能是 NULL）。"""
    with _session() as conn:
        rows = conn.execute(
            "SELECT r.id, r.status, r.ifl_job_id, r.llm_provider, r.llm_model, r.created_at, r.finished_at, "
            "r.result_json, r.version_id, r.requirement_version_id, v.source_hash AS version_hash, "
            "rv.requirements_json "
            "FROM runs r JOIN versions v ON v.id = r.version_id "
            "LEFT JOIN requirement_versions rv ON rv.id = r.requirement_version_id "
            "WHERE r.env_id=? ORDER BY r.created_at DESC",
            (env_id,),
        ).fetchall()
        out = []
        for row in rows:
            requirements = json.loads(row["requirements_json"]) if row["requirements_json"] else []
            summary = _run_summary(row, requirements)
            out.append({
                **summary,
                "llm_provider": row["llm_provider"],
                "llm_model": row["llm_model"],
                "created_at": row["created_at"],
                "ifl_job_id": row["ifl_job_id"],
                "version_id": row["version_id"],
                "version_hash": row["version_hash"],
                "requirement_version_id": row["requirement_version_id"],
            })
        return out


def get_run(run_id: str) -> dict[str, Any] | None:
    with _session() as conn:
        row = conn.execute(
            "SELECT r.*, v.source_hash AS version_hash FROM runs r "
            "JOIN versions v ON v.id = r.version_id WHERE r.id=?",
            (run_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            "id": row["id"],
            "env_id": row["env_id"],
            "version_id": row["version_id"],
            "version_hash": row["version_hash"],
            "requirement_version_id": row["requirement_version_id"],
            "ifl_job_id": row["ifl_job_id"],
            "status": row["status"],
            "llm_provider": row["llm_provider"],
            "llm_model": row["llm_model"],
            "created_at": row["created_at"],
            "finished_at": row["finished_at"],
            "result": json.loads(row["result_json"]) if row["result_json"] else None,
            "partial_progress": (
                json.loads(row["partial_progress_json"]) if row["partial_progress_json"] else None
            ),
        }


def get_owned_run(run_id: str, owner_account_id: str) -> dict[str, Any] | None:
    with _session() as conn:
        row = conn.execute(
            """SELECT r.id FROM runs r
               JOIN environments e ON e.id=r.env_id
               WHERE r.id=? AND e.owner_account_id=?""",
            (run_id, owner_account_id),
        ).fetchone()
    return get_run(run_id) if row else None


def owns_ifl_job(ifl_job_id: str, owner_account_id: str) -> bool:
    with _session() as conn:
        row = conn.execute(
            """SELECT 1 FROM runs r
               JOIN environments e ON e.id=r.env_id
               WHERE r.ifl_job_id=? AND e.owner_account_id=?""",
            (ifl_job_id, owner_account_id),
        ).fetchone()
        return row is not None


def list_owned_ifl_job_ids(owner_account_id: str) -> set[str]:
    with _session() as conn:
        rows = conn.execute(
            """SELECT r.ifl_job_id FROM runs r
               JOIN environments e ON e.id=r.env_id
               WHERE e.owner_account_id=? AND r.ifl_job_id IS NOT NULL""",
            (owner_account_id,),
        ).fetchall()
        return {row["ifl_job_id"] for row in rows}
