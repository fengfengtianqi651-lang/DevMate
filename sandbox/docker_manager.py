"""sandbox/docker_manager.py —— 加固容器的创建/seed/销毁

runtime 参数是隔离级别开关：runc(加固容器) / runsc(gVisor) / kata(microVM)。
换 runtime 就换隔离级别，DockerSandbox 代码不变（见第 4 节）。
这里用 asyncio.create_subprocess_exec 管容器生命周期(应用自己的异步逻辑)。
"""
from __future__ import annotations

import asyncio
import io
import tarfile
import time
import uuid
from pathlib import Path

from infra.settings import get_settings
from infra.logging import get_logger
from sandbox.docker_sandbox import DockerSandbox
from obs.metrics import SANDBOX_CREATE_DURATION


logger = get_logger()


async def _run(cmd: list[str]) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    out, _ = await proc.communicate()
    return (proc.returncode if proc.returncode is not None else -1,
            out.decode("utf-8", errors="replace"))


async def _run_with_stdin(cmd: list[str], data: bytes) -> tuple[int, str]:
    """运行命令并把 data 喂给 stdin，返回 (exit_code, 合并后的输出文本)。"""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await proc.communicate(data)
    return (
        proc.returncode if proc.returncode is not None else -1,
        out.decode("utf-8", errors="replace"),
    )


async def _run_bytes(cmd: list[str]) -> tuple[int, bytes]:
    """运行命令并取回原始 stdout 字节（用于 tar 流）。"""
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
    )
    out, _ = await proc.communicate()
    return (proc.returncode if proc.returncode is not None else -1, out or b"")


def _iter_seed_files(
    root: Path,
    subdirs: tuple[str, ...],
    extra_files: tuple[str, ...],
) -> list[tuple[str, Path]]:
    """列出要 seed 进容器的文件：[(相对 root 的 posix 路径, 宿主文件路径), ...]。

    跳过 __pycache__、隐藏文件/目录、macOS 的 ._ 资源叉与 .DS_Store。
    """
    files: list[tuple[str, Path]] = []
    for sub in subdirs:
        base = root / sub
        if not base.exists():
            continue
        for p in sorted(base.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(root)
            if "__pycache__" in rel.parts or any(part.startswith(".") for part in rel.parts):
                continue
            if p.name.startswith("._"):
                continue
            files.append((rel.as_posix(), p))
    for fname in extra_files:
        fp = root / fname
        if fp.is_file():
            files.append((fname, fp))
    return files


def _build_seed_tar(
    root: Path,
    subdirs: tuple[str, ...] = ("app", "tests", "skills"),
    extra_files: tuple[str, ...] = ("AGENTS.md",),
) -> tuple[bytes, int]:
    """把要 seed 的文件打成 tar 字节流，返回 (tar 字节, 文件数)。

    为什么不用 docker cp：容器根文件系统是 --read-only、workdir 是 tmpfs，
    docker cp 往容器里写会直接报 "container rootfs is marked read-only"。
    """
    files = _iter_seed_files(root, subdirs, extra_files)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for arcname, path in files:
            data = path.read_bytes()
            info = tarfile.TarInfo(name=arcname)
            info.size = len(data)
            info.mode = 0o644
            info.uid = 1000
            info.gid = 1000
            info.mtime = int(path.stat().st_mtime)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue(), len(files)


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


async def seed_project(
    sandbox: DockerSandbox,
    root: Path | None = None,
    subdirs: tuple[str, ...] = ("app", "tests", "skills"),
    extra_files: tuple[str, ...] = ("AGENTS.md",),
) -> None:
    """把宿主项目 seed 进容器工作目录（docker exec -i tar 流，写入 tmpfs）。

    与第 6 章一致：不 seed 的话沙箱是空的，coder 写不进文件、skills 报 path_not_found。
    容器根文件系统是 --read-only、workdir 是 tmpfs：docker cp 写不进去，
    所以用 `docker exec -i ... tar -xf -` 以容器内用户(1000)身份解包。
    """
    root = root or Path(__file__).resolve().parent.parent
    cid = sandbox.container_id
    workdir = sandbox.workdir
    tar_bytes, count = _build_seed_tar(root, subdirs, extra_files)
    if count == 0:
        logger.warning("没有可 seed 的项目文件（app/ tests/ skills/ 都为空？）")
        return
    code, out = await _run_with_stdin(
        ["docker", "exec", "-i", cid, "tar", "-xf", "-", "-C", workdir], tar_bytes
    )
    if code != 0:
        raise RuntimeError(f"seed 失败（{cid}）：{out.strip()[:300]}")
    logger.info("已 seed {} 个文件进容器 {} 的 {}", count, cid, workdir)


async def destroy_sandbox(sandbox: DockerSandbox) -> None:
    """销毁容器（用完即弃）。tmpfs 工作目录随容器一起消失，不残留。"""
    await _run(["docker", "rm", "-f", sandbox.container_id])
    logger.info("容器已销毁：{}", sandbox.container_id)

# sandbox/docker_manager.py（追加：只读 reviewer 用的沙箱）
async def create_readonly_sandbox(source_sandbox: DockerSandbox) -> DockerSandbox:
    """给 reviewer 起一个只读容器：把 source_sandbox 的工作目录内容复制进来后设为只读。

    实现：① 起一个新容器；② 用 exec tar 流把源容器 workdir(tmpfs) 的内容搬进新容器；
         ③ 在新容器内 chmod -R a-w 工作目录,使 execute 跑 echo>file 也写不进。
    这样 reviewer 即使用 execute 也改不了代码——靠文件系统权限,不靠 prompt。
    """
    s = get_settings()
    name = f"syc-ro-{uuid.uuid4().hex[:12]}"
    workdir = s.sandbox_workdir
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
    # 源容器 workdir 是 tmpfs，docker cp 看不到；用 exec tar 流经宿主中转搬过去
    src_code, src_bytes = await _run_bytes(
        ["docker", "exec", source_sandbox.container_id, "tar", "-cf", "-", "-C", workdir, "."]
    )
    if src_code == 0 and src_bytes:
        await _run_with_stdin(["docker", "exec", "-i", name, "tar", "-xf", "-", "-C", workdir], src_bytes)
    # chmod 去掉写位(用 root 改,因为非 root 改不动自己没权限的位)
    await _run(["docker", "exec", "-u", "0", name, "chmod", "-R", "a-w", workdir])
    logger.info("只读 reviewer 沙箱已起：{}", name)
    return ro