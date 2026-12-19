"""DevMate 项目标识和兼容配置。"""
import pytest

from infra.settings import Settings
from src.devmate import main


def test_devmate_greeting(capsys: pytest.CaptureFixture[str]) -> None:
    """验证新模块路径和欢迎语。"""
    main()
    assert capsys.readouterr().out.strip() == "Hello from DevMate!"


def test_tracing_project(monkeypatch: pytest.MonkeyPatch) -> None:
    """默认使用 DevMate，保留部署指定的追踪项目。"""
    monkeypatch.setenv("SYC_API_KEY", "test")
    monkeypatch.delenv("SYC_LANGSMITH_PROJECT", raising=False)
    assert Settings(_env_file=None).langsmith_project == "DevMate"
    monkeypatch.setenv("SYC_LANGSMITH_PROJECT", "custom")
    assert Settings(_env_file=None).langsmith_project == "custom"
