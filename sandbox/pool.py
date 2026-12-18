"""sandbox/pool.py —— 隔离优先的沙箱池（docker 沙箱的并发闸 + 生命周期）

- 并发上限：信号量保证同时存在的沙箱不超过 max_size（settings.sandbox_pool_size）；
- 隔离优先：每任务拿干净沙箱，release 时销毁（用完即弃），不串数据；
- 返回 SandboxBundle（backend/sandbox/client/workdir），与 sandbox.manager 的接口一致；
- acquire/release 成对使用，异常路径也会归还名额并销毁容器，不泄漏。
"""
from __future__ import annotations

import asyncio
from pathlib import Path

from infra.logging import get_logger
from infra.settings import get_settings
from obs.metrics import SANDBOX_ACTIVE
from sandbox.docker_manager import create_one_sandbox, destroy_sandbox, seed_project

logger = get_logger()


class SandboxPool:
    """docker 沙箱池：并发上限 + 用完即弃。"""

    def __init__(self, max_size: int) -> None:
        self._sem = asyncio.Semaphore(max_size)   # 并发上限闸
        self._max = max_size

    @property
    def max_size(self) -> int:
        """池的并发上限。"""
        return self._max

    @property
    def available(self) -> int:
        """当前剩余名额（近似值，用于观测/测试）。"""
        return self._sem._value  # noqa: SLF001

    async def acquire(self, project_root: Path | None = None):
        """借一个全新、已 seed 的加固容器，返回 SandboxBundle。

        到上限时在这里排队等待；创建或 seed 失败会销毁半成品并归还名额。
        """
        from sandbox.manager import SandboxBundle   # 延迟导入，避免与 manager 循环依赖

        await self._sem.acquire()
        sandbox = None
        try:
            sandbox = await create_one_sandbox()
            try:
                await seed_project(sandbox, root=project_root)
            except Exception:
                await destroy_sandbox(sandbox)
                raise
            SANDBOX_ACTIVE.inc()
            return SandboxBundle(
                backend=sandbox, sandbox=sandbox, client=None, workdir=sandbox.workdir,
            )
        except Exception:
            self._sem.release()   # 失败要归还名额
            raise

    async def release(self, bundle) -> None:
        """销毁沙箱并归还名额（用完即弃，不复用、不串数据）。"""
        try:
            await destroy_sandbox(bundle.sandbox)
        finally:
            SANDBOX_ACTIVE.dec()
            self._sem.release()


_pool: SandboxPool | None = None


def get_sandbox_pool() -> SandboxPool:
    """全进程单例：并发上限取 settings.sandbox_pool_size。"""
    global _pool
    if _pool is None:
        _pool = SandboxPool(max_size=get_settings().sandbox_pool_size)
    return _pool


def reset_sandbox_pool() -> None:
    """重置单例（测试或改配置后使用）。"""
    global _pool
    _pool = None
