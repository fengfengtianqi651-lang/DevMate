# 自托管 DockerSandbox 与资源生命周期：代码证据包

> 2026-11-22 源码快照。仅选取必要片段，未复制配置凭据。下列代码为原文连续行段，不是修复后的示例；注释中的成果声明也须服从审计边界。

## 对应简历描述

实现 BaseSandbox 执行与文件传输接口、Docker 加固参数和每任务独立实例的并发池；mock 验证正常路径，真实隔离及服务接入待完成。

## 业务职责

把不可信代码放入受限执行环境；backend 适配让框架文件工具和 execute 访问同一实例。池限制同时创建的实例而非复用脏实例。位置为 Agent backend 与容器运行时之间。

## 上下游调用

Docker 演示 → build_sandbox_backend → create_one_sandbox → seed_project → create_deep_agent(backend)。独立 SandboxPool.acquire → semaphore.acquire → create/seed → yield → destroy → release。服务与 Daytona 团队未使用该池。readonly 函数是旁路实验，无团队调用方。

## 主要输入输出

create_one_sandbox() → DockerSandbox(container_id,workdir)；execute(command,timeout) → ExecuteResponse(output,exit_code,truncated)；upload_files(list[(path,bytes)]) → FileUploadResponse 列表；download_files(paths) → FileDownloadResponse 列表；acquire() yield (backend,workdir)。

## 依赖

DeepAgents BaseSandbox 协议、Docker CLI/daemon、subprocess、asyncio、tmpfs、Linux 容器权限；sandbox/Dockerfile 预装 pytest；宿主 Docker 权限本身是高权限边界。

## 测试与运行入口

scripts/ch11_test_pool.py L37–75：同聊天上一轮 mock 10 实例、峰值3、销毁10；scripts/ch11_runtime_switch.py L13–70：mock 6/6 参数检查。真实检查入口 scripts/ch11_check_docker_sandbox.py；Docker Agent 入口 scripts/ch11_devmate_docker.py；都未运行。mock 脚本固定输出不证明真实 runc/gVisor/Kata。

## 尚未验证的行为与技术风险

A 限 mock 正常路径和命令生成，B 真实容器，C 服务集成。destroy 抛异常可跳过信号量释放；seed 失败 Gauge 可能错减。seed/destroy 忽略命令失败；脚本无 finally 回收。execute 超时未保证容器进程终止；先全量收集再截尾。readonly 用 chmod 非只读挂载，chmod 和 Docker cp 写入通道未封闭。runsc/kata 需宿主安装配置，不推断 Kata=Firecracker。

## 关键源码片段

### `sandbox/docker_sandbox.py` L35–L62

绝对路径：`/Users/tianqifeng/Projects/shangyangclaw/shanyang-claw/sandbox/docker_sandbox.py`；[打开源码](/Users/tianqifeng/Projects/shangyangclaw/shanyang-claw/sandbox/docker_sandbox.py:35)。

```python
class DockerSandbox(BaseSandbox):
    """在一个加固 Docker 容器里执行命令、传输文件。容器生命周期由 docker_manager.py 管。"""

    def __init__(self, container_id: str, workdir: str = "/home/agent"):
        self.container_id = container_id
        self.workdir = workdir

    # ---------- 必须实现 1：唯一标识 ----------
    @property
    def id(self) -> str:
        return self.container_id

    # ---------- 必须实现 2：执行命令（同步）----------
    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        """在容器里跑一条 shell 命令，返回 ExecuteResponse（output + exit_code + truncated）。"""
        proc = subprocess.run(
            ["docker", "exec", "-w", self.workdir, self.container_id, "sh", "-lc", command],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,   # 合并 stderr 到 stdout
            timeout=timeout,
        )
        text = proc.stdout.decode("utf-8", errors="replace")
        truncated = len(text) > 8000
        return ExecuteResponse(
            output=text[-8000:],        # 截断尾部，避免巨量输出灌爆上下文
            exit_code=proc.returncode,
            truncated=truncated,
        )
```

### `sandbox/docker_sandbox.py` L65–L91

绝对路径：`/Users/tianqifeng/Projects/shangyangclaw/shanyang-claw/sandbox/docker_sandbox.py`；[打开源码](/Users/tianqifeng/Projects/shangyangclaw/shanyang-claw/sandbox/docker_sandbox.py:65)。

```python
    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        """把 [(沙箱内绝对路径, 字节内容), ...] 写进容器。逐个处理，支持部分成功（不抛异常）。"""
        results: list[FileUploadResponse] = []
        for path, content in files:
            try:
                parent = os.path.dirname(path)
                if parent:
                    subprocess.run(
                        ["docker", "exec", self.container_id, "mkdir", "-p", parent],
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False,
                    )
                with tempfile.NamedTemporaryFile(delete=False) as tmp:
                    tmp.write(content)
                    tmp_path = tmp.name
                cp = subprocess.run(
                    ["docker", "cp", tmp_path, f"{self.container_id}:{path}"],
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                )
                os.unlink(tmp_path)
                if cp.returncode == 0:
                    results.append(FileUploadResponse(path=path))
                else:
                    err = cp.stdout.decode("utf-8", errors="replace") or "upload_failed"
                    results.append(FileUploadResponse(path=path, error=err))
            except Exception as e:  # noqa: BLE001 协议要求部分成功,不抛异常
                results.append(FileUploadResponse(path=path, error=str(e)))
        return results
```

### `sandbox/docker_sandbox.py` L94–L119

绝对路径：`/Users/tianqifeng/Projects/shangyangclaw/shanyang-claw/sandbox/docker_sandbox.py`；[打开源码](/Users/tianqifeng/Projects/shangyangclaw/shanyang-claw/sandbox/docker_sandbox.py:94)。

```python
    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        """从容器读出 paths 指定的文件字节。逐个处理，支持部分成功（不抛异常）。"""
        results: list[FileDownloadResponse] = []
        for path in paths:
            tmp_path = None
            try:
                with tempfile.NamedTemporaryFile(delete=False) as tmp:
                    tmp_path = tmp.name
                cp = subprocess.run(
                    ["docker", "cp", f"{self.container_id}:{path}", tmp_path],
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                )
                if cp.returncode == 0:
                    with open(tmp_path, "rb") as f:
                        data = f.read()
                    results.append(FileDownloadResponse(path=path, content=data))
                else:
                    results.append(
                        FileDownloadResponse(path=path, content=None, error="file_not_found")
                    )
            except Exception as e:  # noqa: BLE001
                results.append(FileDownloadResponse(path=path, content=None, error=str(e)))
            finally:
                if tmp_path and os.path.exists(tmp_path):
                    os.unlink(tmp_path)
        return results
```

### `sandbox/docker_manager.py` L32–L63

绝对路径：`/Users/tianqifeng/Projects/shangyangclaw/shanyang-claw/sandbox/docker_manager.py`；[打开源码](/Users/tianqifeng/Projects/shangyangclaw/shanyang-claw/sandbox/docker_manager.py:32)。

```python
async def create_one_sandbox() -> DockerSandbox:
    """以加固参数起一个常驻容器，返回 DockerSandbox。"""
    start = time.perf_counter()
    s = get_settings()
    name = f"syc-sbx-{uuid.uuid4().hex[:12]}"
    workdir = s.sandbox_workdir

    # tmpfs 工作目录：可写 + 可执行 + 限大小 + 属主对齐非 root 用户(uid=1000)
    tmpfs_opt = f"{workdir}:rw,exec,size=512m,uid=1000"

    code, out = await _run([
        "docker", "run", "-d", "--name", name,
        "--runtime", s.sandbox_runtime,             # ← 换它即换隔离级别
        "--network", "none",                        # 断网
        "--cap-drop", "ALL",                        # 丢能力
        "--security-opt", "no-new-privileges",      # 禁提权
        "--read-only",                              # 只读根
        "--tmpfs", tmpfs_opt,                       # 唯一可写区
        "--tmpfs", "/tmp:rw,exec,size=128m,uid=1000",  # 额外给 /tmp 可写(部分工具需要)
        "--memory", s.sandbox_mem_limit,
        "--memory-swap", s.sandbox_mem_limit,
        "--pids-limit", str(s.sandbox_pids_limit),
        "--cpus", s.sandbox_cpus,
        "--user", "1000:1000",                      # 非 root
        "-w", workdir,
        s.sandbox_image, "sleep", "infinity",       # 常驻，等 docker exec
    ])
    if code != 0:
        raise RuntimeError(f"起沙箱容器失败：{out}")
    logger.info("加固容器已起：{}（runtime={}）", name, s.sandbox_runtime)
    SANDBOX_CREATE_DURATION.observe(time.perf_counter() - start)
    return DockerSandbox(container_id=name, workdir=workdir)
```

### `sandbox/docker_manager.py` L79–L95

绝对路径：`/Users/tianqifeng/Projects/shangyangclaw/shanyang-claw/sandbox/docker_manager.py`；[打开源码](/Users/tianqifeng/Projects/shangyangclaw/shanyang-claw/sandbox/docker_manager.py:79)。

```python
    for sub in subdirs:
        p = root / sub
        if p.exists():
            await _run(["docker", "cp", str(p), f"{cid}:{workdir}/{sub}"])
    for f in extra_files:
        fp = root / f
        if fp.is_file():
            await _run(["docker", "cp", str(fp), f"{cid}:{workdir}/{f}"])
    # seed 进来的文件属主可能是 root，统一改成 agent(1000)，否则非 root 进程改不动
    await _run(["docker", "exec", "-u", "0", cid, "chown", "-R", "1000:1000", workdir])
    logger.info("项目已 seed 进容器 {}", cid)


async def destroy_sandbox(sandbox: DockerSandbox) -> None:
    """销毁容器（用完即弃）。tmpfs 工作目录随容器一起消失，不残留。"""
    await _run(["docker", "rm", "-f", sandbox.container_id])
    logger.info("容器已销毁：{}", sandbox.container_id)
```

### `sandbox/pool.py` L19–L50

绝对路径：`/Users/tianqifeng/Projects/shangyangclaw/shanyang-claw/sandbox/pool.py`；[打开源码](/Users/tianqifeng/Projects/shangyangclaw/shanyang-claw/sandbox/pool.py:19)。

```python
class SandboxPool:
    def __init__(self, max_size: int):
        self._sem = asyncio.Semaphore(max_size)   # 并发上限闸
        self._max = max_size

    @asynccontextmanager
    async def acquire(self):
        """借一个干净沙箱；用完销毁（隔离优先）。yield (backend, workdir)。"""
        await self._sem.acquire()                  # 占名额（到上限就在这里等）
        sandbox = None
        try:
            sandbox = await create_one_sandbox()   # 全新、加固、隔离
            await seed_project(sandbox)            # 池内部 seed 好
            SANDBOX_ACTIVE.inc()
            yield sandbox, sandbox.workdir         # ← 交回可用上下文
        finally:
            if sandbox is not None:
                try:
                    await destroy_sandbox(sandbox)     # 用完即弃：销毁,不复用、不串数据
                finally:
                    SANDBOX_ACTIVE.dec()
            self._sem.release()


_pool: SandboxPool | None = None


def get_sandbox_pool() -> SandboxPool:
    global _pool
    if _pool is None:
        _pool = SandboxPool(max_size=get_settings().sandbox_pool_size)
    return _pool
```

### `agent/main.py` L186–L202

绝对路径：`/Users/tianqifeng/Projects/shangyangclaw/shanyang-claw/agent/main.py`；[打开源码](/Users/tianqifeng/Projects/shangyangclaw/shanyang-claw/agent/main.py:186)。

```python
async def build_sandbox_backend():
    """按 SYC_SANDBOX_PROVIDER 选用沙箱后端，返回 (backend, workdir)。

    docker  → 自托管加固容器（本章，本地可跑）
    daytona → 外部托管沙箱（第 6 章）
    两者都是 BaseSandbox，create_deep_agent(backend=...) 一视同仁。
    """
    s = get_settings()
    if s.sandbox_provider == "docker":
        from sandbox.docker_manager import create_one_sandbox, seed_project
        sb = await create_one_sandbox()
        await seed_project(sb)
        return sb, s.sandbox_workdir
    else:  # daytona —— 第 6 章那套
        from sandbox.manager import get_or_create_sandbox_backend
        backend, sandbox, client, workdir = get_or_create_sandbox_backend("default")
        return backend, workdir
```

### `sandbox/docker_manager.py` L109–L130

绝对路径：`/Users/tianqifeng/Projects/shangyangclaw/shanyang-claw/sandbox/docker_manager.py`；[打开源码](/Users/tianqifeng/Projects/shangyangclaw/shanyang-claw/sandbox/docker_manager.py:109)。

```python
    code, out = await _run([
        "docker", "run", "-d", "--name", name,
        "--runtime", s.sandbox_runtime,
        "--network", "none", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges", "--read-only",
        "--tmpfs", f"{workdir}:rw,exec,size=512m,uid=1000",
        "--memory", s.sandbox_mem_limit, "--memory-swap", s.sandbox_mem_limit,
        "--pids-limit", str(s.sandbox_pids_limit), "--cpus", s.sandbox_cpus,
        "--user", "1000:1000", "-w", workdir,
        s.sandbox_image, "sleep", "infinity",
    ])
    if code != 0:
        raise RuntimeError(f"起只读沙箱失败：{out}")
    ro = DockerSandbox(container_id=name, workdir=workdir)
    # 把源容器代码搬进来(经宿主中转),然后把工作目录设为不可写
    with tempfile.TemporaryDirectory() as tmpd:
        await _run(["docker", "cp", f"{source_sandbox.container_id}:{workdir}/.", tmpd])
        await _run(["docker", "cp", f"{tmpd}/.", f"{name}:{workdir}"])
    # chmod 去掉写位(用 root 改,因为非 root 改不动自己没权限的位)
    await _run(["docker", "exec", "-u", "0", name, "chmod", "-R", "a-w", workdir])
    logger.info("只读 reviewer 沙箱已起：{}", name)
    return ro
```

### `scripts/ch11_test_pool.py` L37–L70

绝对路径：`/Users/tianqifeng/Projects/shangyangclaw/shanyang-claw/scripts/ch11_test_pool.py`；[打开源码](/Users/tianqifeng/Projects/shangyangclaw/shanyang-claw/scripts/ch11_test_pool.py:37)。

```python
async def main():
    # 用 mock.patch 替换池里的创建/seed/销毁,聚焦池逻辑(标准做法,比手动改模块属性稳)
    with patch("sandbox.pool.create_one_sandbox", side_effect=_fake_create), \
         patch("sandbox.pool.seed_project", side_effect=_fake_seed), \
         patch("sandbox.pool.destroy_sandbox", side_effect=_fake_destroy):
        from sandbox.pool import SandboxPool

        pool = SandboxPool(max_size=3)
        seen_ids, max_concurrent, active = set(), 0, 0
        lock = asyncio.Lock()

        async def task(n):
            nonlocal max_concurrent, active
            async with pool.acquire() as (sb, workdir):
                async with lock:
                    active += 1
                    max_concurrent = max(max_concurrent, active)
                    seen_ids.add(sb.id_num)
                await asyncio.sleep(0.1)
                async with lock:
                    active -= 1

        await asyncio.gather(*[task(i) for i in range(10)])

    print(f"  并发峰值：{max_concurrent}（上限 3）",
          "✅" if max_concurrent <= 3 else "❌ 超过上限")
    print(f"  每任务全新实例：创建 {len(seen_ids)} 个 == 任务数 10？",
          "✅ 隔离优先(无复用串数据)" if len(seen_ids) == 10 else "⚠️ 有复用")
    print(f"  用完即弃：销毁 {len(_destroyed)} 个 == 创建数？",
          "✅" if len(_destroyed) == len(seen_ids) else "❌ 有泄漏")


if __name__ == "__main__":
    asyncio.run(main())
```

