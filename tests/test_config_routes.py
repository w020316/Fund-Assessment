"""系统配置路由单元测试

验证 web/routes/config.py 的端点:
- GET /api/config/settings         读取配置(敏感字段脱敏)
- PUT /api/config/settings         更新配置(需鉴权)
- GET /api/config/strategies       读取策略
- PUT /api/config/strategies       更新策略(需鉴权)
- POST /api/config/test_notify     测试通知发送
- GET /api/config/user_positions   读取用户持仓
- POST /api/config/user_positions  保存用户持仓(需鉴权)

通过 mock 文件 IO(_load_yaml/_save_yaml)与通知模块,避免真实文件副作用与网络请求。
"""
from __future__ import annotations

import os
from unittest.mock import MagicMock, mock_open, patch

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client():
    """测试客户端"""
    from web.api import app
    return TestClient(app)


@pytest.fixture(autouse=True)
def no_admin_token():
    """确保 ADMIN_TOKEN 未配置(开发模式放行),避免鉴权干扰"""
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("ADMIN_TOKEN", None)
        yield


# 模拟配置数据(含敏感字段)
_MOCK_SETTINGS = {
    "app": {"name": "QuantFlow", "version": "1.0.0"},
    "tushare": {"token": "abcdefgh12345678"},
    "broker": {"api_key": "sk-1234567890abcdef", "api_secret": "secret12345"},
}

_MOCK_STRATEGIES = {
    "ma_cross": {"fast": 5, "slow": 20, "enabled": True},
    "breakout": {"period": 20, "enabled": False},
}


class TestGetSettings:
    """GET /api/config/settings"""

    def test_get_settings_masks_sensitive(self, client):
        """敏感字段(api_key/token)被脱敏"""
        with patch("web.routes.config._load_yaml", return_value=_MOCK_SETTINGS):
            resp = client.get("/api/config/settings")
        assert resp.status_code == 200
        settings = resp.json()["settings"]
        # 非敏感字段保持原值
        assert settings["app"]["name"] == "QuantFlow"
        # 敏感字段被脱敏(包含 ****)
        assert "****" in settings["tushare"]["token"]
        assert "****" in settings["broker"]["api_key"]
        assert "****" in settings["broker"]["api_secret"]
        # 脱敏后不应包含完整原始值
        assert "abcdefgh12345678" not in settings["tushare"]["token"]

    def test_get_settings_exposes_deploy_version(self, client, monkeypatch):
        """app.version 是语义版本，部署 commit 由 deploy_version 单独暴露，口径与 /api/health 一致。"""
        monkeypatch.setenv("RENDER_GIT_COMMIT", "a38b3c4abcdef1234")
        with patch("web.routes.config._load_yaml", return_value=_MOCK_SETTINGS):
            resp = client.get("/api/config/settings")
        assert resp.status_code == 200
        assert resp.json()["deploy_version"] == "a38b3c4"

    def test_get_settings_empty_returns_empty(self, client):
        """配置文件为空时返回空字典"""
        with patch("web.routes.config._load_yaml", return_value={}):
            resp = client.get("/api/config/settings")
        assert resp.status_code == 200
        assert resp.json()["settings"] == {}


class TestUpdateSettings:
    """PUT /api/config/settings"""

    def test_update_settings_merges_and_masks(self, client):
        """更新配置: 合并后返回脱敏结果"""
        existing = {"app": {"name": "QuantFlow"}, "broker": {"api_key": "sk-1234567890abcdef"}}
        with patch("web.routes.config._load_yaml", return_value=existing) as _mock_load, \
             patch("web.routes.config._save_yaml") as mock_save:
            resp = client.put("/api/config/settings", json={
                "settings": {"app": {"name": "NewApp"}}
            })
        assert resp.status_code == 200
        settings = resp.json()["settings"]
        # 合并: app.name 更新为新值
        assert settings["app"]["name"] == "NewApp"
        # 合并: broker.api_key 保留(来自 existing)
        assert "****" in settings["broker"]["api_key"]
        # _save_yaml 被调用
        mock_save.assert_called_once()
        # 保存的是合并后的 existing(已 deep_merge)
        saved = mock_save.call_args[0][1]
        assert saved["app"]["name"] == "NewApp"


class TestStripMasked:
    """_strip_masked:只有"整体等于掩码"的值才丢弃(R2-23)"""

    def test_drops_exact_mask_values(self):
        from web.routes import config as config_route
        assert config_route._strip_masked({"token": "****", "api_key": "********"}) == {}

    def test_keeps_normal_values_containing_mask_chars(self):
        """备注/URL 中正常出现 **** 不应被当成"未修改"静默删除。"""
        from web.routes import config as config_route
        data = {
            "note": "口令提示:见 **** 文档",
            "webhook": "https://x.test/hook?sig=****",
            "name": "a****b",
        }
        assert config_route._strip_masked(data) == data

    def test_nested_structure(self):
        from web.routes import config as config_route
        out = config_route._strip_masked({
            "list": [{"token": "********", "keep": "****abc"}, {"other": 1}],
            "empty": {},
        })
        assert out == {"list": [{"keep": "****abc"}, {"other": 1}], "empty": {}}


class TestStrategies:
    """GET/PUT /api/config/strategies"""

    def test_get_strategies_returns_data(self, client):
        """读取策略配置"""
        with patch("web.routes.config._load_yaml", return_value=_MOCK_STRATEGIES):
            resp = client.get("/api/config/strategies")
        assert resp.status_code == 200
        strategies = resp.json()["strategies"]
        assert "ma_cross" in strategies
        assert strategies["ma_cross"]["fast"] == 5
        assert strategies["breakout"]["enabled"] is False

    def test_update_strategies_saves(self, client):
        """更新策略配置并保存"""
        existing = {"ma_cross": {"fast": 5, "slow": 20, "enabled": True}}
        with patch("web.routes.config._load_yaml", return_value=existing), \
             patch("web.routes.config._save_yaml") as mock_save:
            resp = client.put("/api/config/strategies", json={
                "strategies": {"ma_cross": {"fast": 10}}
            })
        assert resp.status_code == 200
        strategies = resp.json()["strategies"]
        # deep_merge: fast 更新为 10,slow 与 enabled 保留
        assert strategies["ma_cross"]["fast"] == 10
        assert strategies["ma_cross"]["slow"] == 20
        mock_save.assert_called_once()


class TestTestNotify:
    """POST /api/config/test_notify"""

    def test_notify_no_channels_returns_failure(self, client):
        """未启用任何通知渠道时返回 success=False"""
        mock_cfg = MagicMock()
        mock_cfg.get = MagicMock(return_value=False)
        with patch("src.utils.config.get_config", return_value=mock_cfg):
            resp = client.post("/api/config/test_notify")
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is False
        assert "未启用" in data["message"]

    def test_notify_dingtalk_enabled_returns_success(self, client):
        """启用钉钉通知时返回 success=True"""
        mock_cfg = MagicMock()

        def cfg_get(key, default=None):
            values = {
                "notify.dingtalk.enabled": True,
                "notify.dingtalk.webhook": "https://oapi.dingtalk.com/robot/send?access_token=xxx",
                "notify.dingtalk.secret": "SECxxx",
            }
            return values.get(key, default)

        mock_cfg.get = cfg_get
        mock_notifier = MagicMock()
        with patch("src.utils.config.get_config", return_value=mock_cfg), \
             patch("src.utils.notify.DingTalkNotifier", return_value=mock_notifier):
            resp = client.post("/api/config/test_notify")
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True
        assert "钉钉" in data["message"]
        # notifier.send 应被调用
        mock_notifier.send.assert_called_once()


class TestUserPositions:
    """GET/POST /api/config/user_positions"""

    def test_get_user_positions_returns_default(self, client):
        """持仓文件不存在时返回默认结构"""
        with patch("os.path.exists", return_value=False):
            resp = client.get("/api/config/user_positions")
        assert resp.status_code == 200
        data = resp.json()
        assert data["positions"] == []
        assert data["available_cash"] == 800000.0

    def test_save_user_positions_returns_success(self, client):
        """保存持仓返回成功(拦截文件写入)

        P0 修复(2026-07-30):后端改用 atomic_write_json 原子写入,
        内部会调用 open/os.path.exists/os.replace,需全部 patch 才能完整拦截文件 IO。
        """
        with patch("builtins.open", mock_open()), \
             patch("os.path.exists", return_value=False), \
             patch("os.replace"), \
             patch("os.fsync"):
            resp = client.post("/api/config/user_positions", json={
                "positions": [{"symbol": "600519", "name": "贵州茅台", "quantity": 100}],
                "available_cash": 500000.0,
            })
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True
        assert "持仓已保存" in data["message"]


class TestSettingsAuthAndMask:
    """GET /api/config/settings 鉴权与整体掩码（2026-10-26 安全修复回归）

    缺陷：该端点此前无鉴权，匿名可枚举全部配置键名，并拿到 11 个密钥字段的
    首尾各 4 个字符（对 32 位 Key 相当于泄露 25% 空间）。
    """

    @pytest.mark.parametrize("token_header", [None, "Bearer wrong-token"])
    def test_settings_requires_valid_token_in_production(self, client, token_header):
        """生产环境：无令牌/错误令牌 → 401"""
        headers = {"Authorization": token_header} if token_header else {}
        with patch.dict(os.environ, {"APP_ENV": "production", "ADMIN_TOKEN": "unit-test-token"}, clear=False), \
             patch("web.routes.config._load_yaml", return_value=_MOCK_SETTINGS):
            resp = client.get("/api/config/settings", headers=headers)
        assert resp.status_code == 401

    def test_settings_masks_whole_secret_without_prefix_leak(self, client):
        """掩码必须是整体定长，不得泄露任何原文片段"""
        with patch.dict(os.environ, {"APP_ENV": "production", "ADMIN_TOKEN": "unit-test-token"}, clear=False), \
             patch("web.routes.config._load_yaml", return_value=_MOCK_SETTINGS):
            resp = client.get("/api/config/settings",
                              headers={"Authorization": "Bearer unit-test-token"})
        assert resp.status_code == 200
        settings = resp.json()["settings"]
        token = settings["tushare"]["token"]
        assert token == "********", f"期望整体掩码，实际 {token!r}"
        # 原实现会泄露前 4 位 "abcd" 与后 4 位 "5678"
        assert "abcd" not in token
        assert "5678" not in token
        # 非敏感字段保持可读（前端要显示）
        assert settings["app"]["name"] == "QuantFlow"

    def test_settings_still_accessible_in_dev_mode(self, client):
        """回归保护：开发模式仍放行，本地开发不被阻断"""
        with patch.dict(os.environ, {"APP_ENV": "dev"}, clear=False):
            os.environ.pop("ADMIN_TOKEN", None)
            with patch("web.routes.config._load_yaml", return_value=_MOCK_SETTINGS):
                resp = client.get("/api/config/settings")
        assert resp.status_code == 200


class TestStrategiesAuthAndBounds:
    """策略配置鉴权 + 持仓列表边界（2026-10-26 收口）

    - /strategies 读 strategies.yaml（用户自己的策略参数），与 /settings 同属私有配置；
    - /user_positions 原为裸 list[dict]，无条数上限。
    """

    def test_strategies_requires_token_in_production(self, client):
        with patch.dict(os.environ, {"APP_ENV": "production", "ADMIN_TOKEN": "unit-test-token"}, clear=False), \
             patch("web.routes.config._load_yaml", return_value=_MOCK_STRATEGIES):
            resp = client.get("/api/config/strategies")
        assert resp.status_code == 401

    def test_strategies_allows_valid_token(self, client):
        with patch.dict(os.environ, {"APP_ENV": "production", "ADMIN_TOKEN": "unit-test-token"}, clear=False), \
             patch("web.routes.config._load_yaml", return_value=_MOCK_STRATEGIES):
            resp = client.get("/api/config/strategies",
                              headers={"Authorization": "Bearer unit-test-token"})
        assert resp.status_code == 200
        assert resp.json()["strategies"]["ma_cross"]["fast"] == 5

    def test_strategies_still_open_in_dev(self, client):
        """回归保护：开发模式仍放行"""
        with patch.dict(os.environ, {"APP_ENV": "dev"}, clear=False):
            os.environ.pop("ADMIN_TOKEN", None)
            with patch("web.routes.config._load_yaml", return_value=_MOCK_STRATEGIES):
                resp = client.get("/api/config/strategies")
        assert resp.status_code == 200

    def test_positions_rejects_oversized_list(self, client):
        """超过 500 条持仓应被 422 拒绝，而不是写进文件"""
        payload = {"positions": [{"code": "600519"} for _ in range(501)]}
        with patch("web.routes.config.atomic_write_json") as mock_write:
            resp = client.post("/api/config/user_positions", json=payload)
        assert resp.status_code == 422
        mock_write.assert_not_called()


# ===== r9-S2 覆盖率补强: yaml 回退链与端点异常兜底分支 =====

class TestLoadYamlFallbacks:
    """_load_yaml: 主文件缺失/损坏时回退 .bak，全部缺失返回空 dict"""

    def test_missing_file_uses_bak(self, tmp_path, monkeypatch):
        monkeypatch.setattr("web.routes.config._CONFIG_DIR", tmp_path)
        (tmp_path / "settings.yaml.bak").write_text("app:\n  name: FromBak\n", encoding="utf-8")
        from web.routes import config as config_route
        assert config_route._load_yaml("settings.yaml") == {"app": {"name": "FromBak"}}

    def test_corrupt_file_falls_back_to_bak(self, tmp_path, monkeypatch):
        monkeypatch.setattr("web.routes.config._CONFIG_DIR", tmp_path)
        (tmp_path / "settings.yaml").write_text("{ 损坏的 yaml: [", encoding="utf-8")
        (tmp_path / "settings.yaml.bak").write_text("app:\n  name: FromBak\n", encoding="utf-8")
        from web.routes import config as config_route
        assert config_route._load_yaml("settings.yaml") == {"app": {"name": "FromBak"}}

    def test_no_file_no_bak_returns_empty(self, tmp_path, monkeypatch):
        monkeypatch.setattr("web.routes.config._CONFIG_DIR", tmp_path)
        from web.routes import config as config_route
        assert config_route._load_yaml("settings.yaml") == {}

    def test_save_yaml_failure_raises(self, tmp_path, monkeypatch):
        """写临时文件失败时 warning + raise，调用方据此走异常兜底分支"""
        monkeypatch.setattr("web.routes.config._CONFIG_DIR", tmp_path)
        with patch("yaml.dump", side_effect=OSError("disk full")):
            from web.routes import config as config_route
            with pytest.raises(OSError):
                config_route._save_yaml("settings.yaml", {"a": 1})


class TestEndpointExceptionFallbacks:
    """端点 try/except 兜底: 配置损坏时返回空结构, 不抛 500"""

    def test_get_settings_exception_returns_empty(self, client):
        with patch("web.routes.config._load_yaml", side_effect=RuntimeError("io")):
            resp = client.get("/api/config/settings")
        assert resp.status_code == 200
        assert resp.json()["settings"] == {}

    def test_update_settings_exception_returns_empty(self, client):
        with patch("web.routes.config._load_yaml", return_value={}), \
             patch("web.routes.config._save_yaml", side_effect=OSError("disk full")):
            resp = client.put("/api/config/settings", json={"settings": {"a": 1}})
        assert resp.status_code == 200
        assert resp.json()["settings"] == {}

    def test_get_strategies_exception_returns_empty(self, client):
        with patch("web.routes.config._load_yaml", side_effect=RuntimeError("io")):
            resp = client.get("/api/config/strategies")
        assert resp.status_code == 200
        assert resp.json()["strategies"] == {}

    def test_update_strategies_exception_returns_empty(self, client):
        with patch("web.routes.config.load_strategies_yaml", side_effect=RuntimeError("io")):
            resp = client.put("/api/config/strategies", json={"strategies": {"a": 1}})
        assert resp.status_code == 200
        assert resp.json()["strategies"] == {}

    def test_sector_map_exception_returns_empty_sectors(self, client):
        with patch("web.routes.config._load_yaml", side_effect=RuntimeError("io")):
            resp = client.get("/api/config/sector-map")
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True
        assert data["sectors"] == {}
        assert data["unmapped_label"] == "其他"


class TestTestNotifyWechatAndFailure:
    """test_notify: 企业微信分支与未预期异常兜底"""

    def test_notify_wechat_enabled_returns_success(self, client):
        mock_cfg = MagicMock()

        def cfg_get(key, default=None):
            values = {
                "notify.dingtalk.enabled": False,
                "notify.wechat.enabled": True,
                "notify.wechat.webhook": "https://qyapi.weixin.qq.com/cgi-bin/webhook?key=xxx",
            }
            return values.get(key, default)

        mock_cfg.get = cfg_get
        mock_notifier = MagicMock()
        with patch("src.utils.config.get_config", return_value=mock_cfg), \
             patch("src.utils.notify.WeComNotifier", return_value=mock_notifier):
            resp = client.post("/api/config/test_notify")
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True
        assert "企业微信" in data["message"]
        mock_notifier.send.assert_called_once()

    def test_notify_unexpected_exception_returns_generic_message(self, client):
        """异常详情(可能含 webhook URL)不返回客户端，只给通用提示"""
        with patch("src.utils.config.get_config", side_effect=RuntimeError("https://oapi.dingtalk.com/robot/send?access_token=SECRET")):
            resp = client.post("/api/config/test_notify")
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is False
        assert "SECRET" not in data["message"]
        assert "通知测试失败" in data["message"]


class TestUserPositionsFallbacks:
    """user_positions: safe_read_json 返回 None 与写入异常兜底"""

    def test_get_user_positions_none_returns_default(self, client):
        with patch("web.routes.config.safe_read_json", return_value=None):
            resp = client.get("/api/config/user_positions")
        assert resp.status_code == 200
        data = resp.json()
        assert data["positions"] == []
        assert data["available_cash"] == 800000.0

    def test_save_user_positions_exception_returns_failure(self, client):
        """写入异常(可能含路径信息)不返回客户端，只给通用提示"""
        with patch("web.routes.config.atomic_write_json", side_effect=OSError("D:/secret/path permission denied")):
            resp = client.post("/api/config/user_positions", json={
                "positions": [{"code": "600519"}], "available_cash": 100.0,
            })
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is False
        assert "secret/path" not in data["message"]
        assert "保存失败" in data["message"]
