"""A10 持久 Trace Processor 会话：每份归档加载一次，查询多次。

对齐文档 A10 卡点六「单采集层」：

> 每份归档开一次 Trace Processor session，加载一次、查询多次。

机制：用 `trace_processor server unix --path <sock> <trace>` 在后台启动一个
保持 trace 热载的会话，之后每条 `query()` 用 `trace_processor query --remote <sock>`
发出，trace 只解析一次（解析是慢部分，秒到分钟级），后续查询都是毫秒级。

fs_* 固定口径视图在会话启动后一次性建立，全生命周期复用。
"""

from __future__ import annotations

import atexit
import hashlib
import subprocess
import time
from pathlib import Path
from typing import Any, Optional

from perf_agent.ingest.fs_tables import FS_TABLE_NAMES, apply_views
from perf_agent.ingest.paths import TRACE_PROCESSOR
from perf_agent.ingest.trace_processor import TraceProcessorError

_SOCKET_WAIT_TIMEOUT = 120.0   # 等待 trace 加载完成（最长两分钟）
_POLL_INTERVAL = 0.5


class _Process:
    """包装一个后台 trace_processor server 进程 + 其 socket 路径。"""

    __slots__ = ("proc", "sock_path", "trace", "views_applied")

    def __init__(self, proc: subprocess.Popen, sock_path: Path, trace: Path):
        self.proc = proc
        self.sock_path = sock_path
        self.trace = trace
        self.views_applied = False


# 进程级会话缓存：同一份 trace 复用同一个 server 进程，跨工具/轮次不重复建立。
_sessions: dict[str, _Process] = {}


def _session_key(trace: Path) -> str:
    return str(trace.resolve())


def _socket_path(trace: Path) -> Path:
    import tempfile

    digest = hashlib.sha1(str(trace.resolve()).encode("utf-8")).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / f"tpfs_{digest}.sock"


def _start_server(
    tp: Path, trace: Path, sock_path: Path, *, idle_timeout: str = "30m"
) -> subprocess.Popen:
    """启动 `trace_processor server unix --path <sock> <trace>`，阻塞到 socket 出现。"""
    tp = Path(tp)
    if not tp.exists():
        raise TraceProcessorError(f"trace_processor missing: {tp}")
    if not Path(trace).exists():
        raise TraceProcessorError(f"trace missing: {trace}")
    sock_path = Path(sock_path)
    if sock_path.exists():
        sock_path.unlink()

    proc = subprocess.Popen(
        [
            str(tp),
            "server",
            "unix",
            "--path",
            str(sock_path),
            "--idle-timeout",
            idle_timeout,
            str(trace),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    # 等待服务器把 socket 绑定好（trace 已加载并可服务）。
    deadline = time.time() + _SOCKET_WAIT_TIMEOUT
    while time.time() < deadline:
        if proc.poll() is not None:
            raise TraceProcessorError(
                f"trace_processor server 退出（退出码={proc.returncode}），trace={trace}"
            )
        if sock_path.exists():
            return proc
        time.sleep(_POLL_INTERVAL)
    proc.terminate()
    raise TraceProcessorError(
        f"trace_processor server 在 {_SOCKET_WAIT_TIMEOUT}s 内未绑定 socket，trace={trace}"
    )


def _run(
    tp: Path, sock_path: Path, sql: str
) -> tuple[int, str, str]:
    """一次 `trace_processor query --remote <sock> <sql>`，返回 (rc, stdout, stderr)。"""
    p = subprocess.run(
        [str(tp), "query", "--remote", str(sock_path), "--no-agent", "--format", "csv", sql],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return p.returncode, p.stdout, p.stderr


class FsSession:
    """对单份 trace 的持久会话：加载一次，建 fs_* 视图一次，查询多次。"""

    def __init__(self, tp: Path, trace: Path, *, idle_timeout: str = "5m"):
        self.tp = Path(tp)
        self.trace = Path(trace)
        self.sock_path = _socket_path(trace)
        self.idle_timeout = idle_timeout
        self._proc: Optional[_Process] = None

    @classmethod
    def get(cls, tp: Path | str, trace: Path | str) -> "FsSession":
        """取得/复用该 trace 的会话（首次会启动 server + 建 fs_* 视图）。"""
        key = _session_key(Path(trace))
        sess = cls(Path(tp), Path(trace))
        existing = _sessions.get(key)
        if existing is None:
            proc = _start_server(sess.tp, sess.trace, sess.sock_path, idle_timeout=sess.idle_timeout)
            existing = _Process(proc, sess.sock_path, sess.trace)
            _sessions[key] = existing
            atexit.register(close_all)
        sess._proc = existing
        if not existing.views_applied:
            _apply_views_to(existing, sess.tp)
            existing.views_applied = True
        return sess

    def query(self, sql: str) -> list[dict[str, str]]:
        """执行只读 SELECT，返回行字典列表（CSV 解析）。"""
        if self._proc is None:
            raise TraceProcessorError("FsSession 未初始化")
        rc, out, err = _run(self.tp, self._proc.sock_path, sql)
        if rc != 0:
            raise TraceProcessorError(
                f"query 失败（rc={rc}）：{(err or out)[:800]} sql={sql[:200]}"
            )
        out = out.strip()
        if not out:
            return []
        tables = [t for t in out.split("\n\n") if t.strip()]
        blob = tables[-1] if tables else out
        import csv, io

        reader = csv.DictReader(io.StringIO(blob))
        return list(reader)

    def exec(self, sql: str) -> None:
        """执行不返回结果集的语句（如 CREATE VIEW）。"""
        if self._proc is None:
            raise TraceProcessorError("FsSession 未初始化")
        rc, _out, err = _run(self.tp, self._proc.sock_path, sql)
        if rc != 0:
            raise TraceProcessorError(
                f"exec 失败（rc={rc}）：{(err or _out)[:800]} sql={sql[:200]}"
            )

    def close(self) -> None:
        if self._proc is not None:
            try:
                self._proc.proc.terminate()
            except Exception:  # noqa: BLE001
                pass
            self._proc = None


def _apply_views_to(proc: _Process, tp: Path) -> None:
    """把所有 fs_* 视图加载到已启动的会话里；失败的视图单独记录，不抛异常。"""

    def query_fn(sql: str) -> None:
        rc, _out, err = _run(tp, proc.sock_path, sql)
        if rc != 0:
            raise TraceProcessorError(str(err))

    ok, failed = apply_views(query_fn)
    proc.views_applied = True  # 标记已尝试，避免重复
    if failed:
        # 记录到 stderr / 日志，但不阻塞：缺哪张表就查哪张会报“no such table”
        import sys

        print(
            "[fs_tables] 部分 fs_* 视图创建失败（缺原始表，查询时会报 no such table）: "
            + "; ".join(f"{k}={v}" for k, v in failed.items()),
            file=sys.stderr,
        )


def close_all() -> None:
    """关闭全部会话（atexit 注册）。"""
    for proc in list(_sessions.values()):
        try:
            proc.proc.terminate()
        except Exception:  # noqa: BLE001
            pass
    _sessions.clear()

