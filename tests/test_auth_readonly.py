"""M-05/M-06(2026-12-27)：只读/体验令牌（READONLY_TOKENS）角色隔离。

- 只读令牌：GET/HEAD 放行需要 ADMIN_TOKEN 的只读端点；POST/PUT/DELETE 一律 403；
- 导出全库字节流的 GET（/api/prediction/export）对只读令牌同样拒绝；
- 管理员令牌不受影响；未配置 READONLY_TOKENS 时行为与之前完全一致；
- 未知令牌仍是 401「令牌无效」。
"""
from __future__ import annotations

import os
from unittest.mock import patch

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from src.utils.auth import _get_readonly_tokens, require_admin


def _build_app() -> FastAPI:
    app = FastAPI()

    @app.get("/protected", dependencies=[Depends(require_admin)])
    def protected():
        return {"ok": True}

    @app.post("/protected", dependencies=[Depends(require_admin)])
    def protected_post():
        return {"ok": True}

    @app.get("/api/prediction/export", dependencies=[Depends(require_admin)])
    def export():
        return {"blob": True}

    return app


ENV = {
    "APP_ENV": "production",
    "ADMIN_TOKEN": "admin-secret",
    "READONLY_TOKENS": "ro-1, ro-2",
}


def test_readonly_tokens_parsed_and_deduped():
    with patch.dict(os.environ, {"READONLY_TOKENS": " a , b ,a "}, clear=False):
        assert _get_readonly_tokens() == ["a", "b"]


def test_readonly_token_allows_get():
    with patch.dict(os.environ, ENV, clear=False):
        client = TestClient(_build_app())
        for tok in ("ro-1", "ro-2"):
            resp = client.get("/protected", headers={"Authorization": f"Bearer {tok}"})
            assert resp.status_code == 200, tok


def test_readonly_token_rejects_write():
    with patch.dict(os.environ, ENV, clear=False):
        client = TestClient(_build_app())
        resp = client.post("/protected", headers={"Authorization": "Bearer ro-1"})
        assert resp.status_code == 403
        assert "只读令牌" in resp.json()["detail"]


def test_readonly_token_cannot_export_full_db():
    with patch.dict(os.environ, ENV, clear=False):
        client = TestClient(_build_app())
        resp = client.get("/api/prediction/export", headers={"Authorization": "Bearer ro-1"})
        assert resp.status_code == 403


def test_admin_token_still_has_full_access():
    with patch.dict(os.environ, ENV, clear=False):
        client = TestClient(_build_app())
        h = {"Authorization": "Bearer admin-secret"}
        assert client.get("/protected", headers=h).status_code == 200
        assert client.post("/protected", headers=h).status_code == 200
        assert client.get("/api/prediction/export", headers=h).status_code == 200


def test_unknown_token_still_401():
    with patch.dict(os.environ, ENV, clear=False):
        client = TestClient(_build_app())
        resp = client.get("/protected", headers={"Authorization": "Bearer nope"})
        assert resp.status_code == 401
        assert resp.json()["detail"] == "令牌无效"


def test_readonly_disabled_by_default():
    with patch.dict(os.environ, {"APP_ENV": "production", "ADMIN_TOKEN": "admin-secret"}, clear=False):
        os.environ.pop("READONLY_TOKENS", None)
        os.environ.pop("READONLY_TOKEN", None)
        client = TestClient(_build_app())
        resp = client.get("/protected", headers={"Authorization": "Bearer ro-1"})
        assert resp.status_code == 401
