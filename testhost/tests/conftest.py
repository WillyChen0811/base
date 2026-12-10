import pytest


@pytest.fixture(autouse=True)
def _no_awake_hold(monkeypatch):
    """测试里调 client.main 不去登记真网关的不睡眠管理（test_awake 自己再设）。"""
    monkeypatch.setenv("TESTHOST_AWAKE_URL", "off")
