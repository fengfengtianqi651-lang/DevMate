"""tests/test_pool.py —— 沙箱池：并发上限、用完即弃、失败归还名额"""
from __future__ import annotations

import asyncio

import sandbox.pool as pool_mod
from sandbox.pool import SandboxPool


class FakeSandbox:
    def __init__(self, n: int) -> None:
        self.n = n
        self.workdir = "/home/agent"


def _patch(monkeypatch, *, fail_create=False, fail_seed=False, created=None, destroyed=None):
    async def fake_create():
        await asyncio.sleep(0.01)
        if fail_create:
            raise RuntimeError("docker down")
        sb = FakeSandbox(len(created) if created is not None else 0)
        if created is not None:
            created.append(sb)
        return sb

    async def fake_seed(sb, root=None):
        if fail_seed:
            raise RuntimeError("seed failed")

    async def fake_destroy(sb):
        if destroyed is not None:
            destroyed.append(sb.n)

    monkeypatch.setattr(pool_mod, "create_one_sandbox", fake_create)
    monkeypatch.setattr(pool_mod, "seed_project", fake_seed)
    monkeypatch.setattr(pool_mod, "destroy_sandbox", fake_destroy)


def test_pool_limits_concurrency_and_destroys_everything(monkeypatch):
    created: list = []
    destroyed: list = []
    _patch(monkeypatch, created=created, destroyed=destroyed)
    pool = SandboxPool(max_size=2)

    active = 0
    peak = 0

    async def task():
        nonlocal active, peak
        bundle = await pool.acquire()
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.03)
        active -= 1
        await pool.release(bundle)

    async def main():
        await asyncio.gather(*[task() for _ in range(6)])

    asyncio.run(main())
    assert peak == 2
    assert len(created) == 6
    assert len(destroyed) == 6
    assert pool.available == 2


def test_pool_seed_failure_destroys_and_releases_slot(monkeypatch):
    created: list = []
    destroyed: list = []
    _patch(monkeypatch, fail_seed=True, created=created, destroyed=destroyed)
    pool = SandboxPool(max_size=1)

    async def main():
        try:
            await pool.acquire()
        except RuntimeError:
            pass
        return pool.available

    assert asyncio.run(main()) == 1
    assert len(destroyed) == 1


def test_pool_create_failure_releases_slot(monkeypatch):
    _patch(monkeypatch, fail_create=True)
    pool = SandboxPool(max_size=1)

    async def main():
        try:
            await pool.acquire()
        except RuntimeError:
            pass
        return pool.available

    assert asyncio.run(main()) == 1


def test_acquire_sandbox_docker_uses_pool(monkeypatch):
    """sandbox.manager.acquire_sandbox / release_sandbox 在 docker 模式下走池。"""
    from infra.settings import get_settings

    monkeypatch.setattr(get_settings(), "sandbox_provider", "docker")
    created: list = []
    destroyed: list = []
    _patch(monkeypatch, created=created, destroyed=destroyed)
    pool_mod.reset_sandbox_pool()

    import sandbox.manager as manager_mod

    async def main():
        bundle = await manager_mod.acquire_sandbox("t-1")
        assert bundle.backend is bundle.sandbox
        await manager_mod.release_sandbox(bundle)

    asyncio.run(main())
    assert len(created) == 1 and len(destroyed) == 1
    pool_mod.reset_sandbox_pool()
