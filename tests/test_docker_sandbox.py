"""tests/test_docker_sandbox.py —— Docker 沙箱文件传输（seed / upload / download）

容器是 --read-only + tmpfs workdir，docker cp 写不进也读不出，
所以统一走 docker exec 流（tar / cat）。这里不启动容器，用 mock 验证命令与返回。
"""
from __future__ import annotations

import asyncio
import io
import tarfile
from pathlib import Path

import sandbox.docker_manager as dm
from sandbox.docker_manager import _build_seed_tar, seed_project
from sandbox.docker_sandbox import DockerSandbox


def _make_project(root: Path) -> None:
    (root / "app").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "skills" / "unit-test").mkdir(parents=True)
    (root / "app" / "pricing.py").write_text("x = 1\n", encoding="utf-8")
    (root / "tests" / "test_pricing.py").write_text("def test_x(): pass\n", encoding="utf-8")
    (root / "skills" / "unit-test" / "SKILL.md").write_text("# skill\n", encoding="utf-8")
    (root / "AGENTS.md").write_text("# agents\n", encoding="utf-8")
    # 应被跳过的噪声
    (root / "app" / "__pycache__").mkdir()
    (root / "app" / "__pycache__" / "pricing.cpython-312.pyc").write_bytes(b"pyc")
    (root / "app" / "._pricing.py").write_bytes(b"appledouble")
    (root / "app" / ".DS_Store").write_bytes(b"ds")
    (root / "app" / ".hidden.py").write_text("hidden", encoding="utf-8")


def test_build_seed_tar_filters_noise_and_keeps_layout(tmp_path):
    _make_project(tmp_path)
    tar_bytes, count = _build_seed_tar(tmp_path)
    assert count == 4
    with tarfile.open(fileobj=io.BytesIO(tar_bytes)) as tf:
        names = sorted(tf.getnames())
    assert names == [
        "AGENTS.md",
        "app/pricing.py",
        "skills/unit-test/SKILL.md",
        "tests/test_pricing.py",
    ]


def test_seed_project_streams_tar_via_docker_exec(monkeypatch, tmp_path):
    _make_project(tmp_path)
    calls: list[tuple[list[str], bytes]] = []

    async def fake_run_with_stdin(cmd, data):
        calls.append((cmd, data))
        return 0, ""

    monkeypatch.setattr(dm, "_run_with_stdin", fake_run_with_stdin)
    sb = DockerSandbox(container_id="cid-1", workdir="/home/agent")
    asyncio.run(seed_project(sb, root=tmp_path))

    assert len(calls) == 1
    cmd, data = calls[0]
    assert cmd[:4] == ["docker", "exec", "-i", "cid-1"]
    assert "tar" in cmd and "-xf" in cmd and "/home/agent" in cmd
    assert len(data) > 0


def test_seed_project_raises_when_tar_fails(monkeypatch, tmp_path):
    _make_project(tmp_path)

    async def fake_run_with_stdin(cmd, data):
        return 1, "tar: permission denied"

    monkeypatch.setattr(dm, "_run_with_stdin", fake_run_with_stdin)
    sb = DockerSandbox(container_id="cid-1", workdir="/home/agent")
    try:
        asyncio.run(seed_project(sb, root=tmp_path))
    except RuntimeError as e:
        assert "seed 失败" in str(e)
    else:  # pragma: no cover
        raise AssertionError("seed 失败时应抛 RuntimeError")


class _Proc:
    def __init__(self, rc: int, out: bytes = b"") -> None:
        self.returncode = rc
        self.stdout = out


def test_upload_files_uses_docker_exec_cat(monkeypatch):
    captured: list[dict] = []

    def fake_run(cmd, **kwargs):
        captured.append({"cmd": cmd, **kwargs})
        return _Proc(0)

    monkeypatch.setattr("sandbox.docker_sandbox.subprocess.run", fake_run)
    sb = DockerSandbox(container_id="cid-1", workdir="/home/agent")
    res = sb.upload_files([("/home/agent/app/pricing.py", b"x = 1\n")])

    assert res[0].error is None
    assert res[0].path == "/home/agent/app/pricing.py"
    assert captured[0]["cmd"][:4] == ["docker", "exec", "-i", "cid-1"]
    assert captured[0]["input"] == b"x = 1\n"


def test_upload_files_reports_error(monkeypatch):
    monkeypatch.setattr(
        "sandbox.docker_sandbox.subprocess.run",
        lambda cmd, **kw: _Proc(1, b"read-only file system"),
    )
    sb = DockerSandbox(container_id="cid-1", workdir="/home/agent")
    res = sb.upload_files([("/home/agent/x.py", b"1")])
    assert res[0].error and "read-only" in res[0].error


def test_download_files_uses_docker_exec_cat(monkeypatch):
    monkeypatch.setattr(
        "sandbox.docker_sandbox.subprocess.run",
        lambda cmd, **kw: _Proc(0, b"hello") if cmd[-2:] == ["cat", "/home/agent/a.py"] else _Proc(1),
    )
    sb = DockerSandbox(container_id="cid-1", workdir="/home/agent")
    res = sb.download_files(["/home/agent/a.py", "/home/agent/missing.py"])
    assert res[0].content == b"hello" and res[0].error is None
    assert res[1].content is None and res[1].error == "file_not_found"
