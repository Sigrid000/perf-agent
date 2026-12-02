"""跨采集认同键（参考文档 A8）。

同一份 trace 内部用 `utid` / `frame_seq` / `token` 做 JOIN，出了这份 trace 就作废；
跨采集对比只能用「名字类」稳定键。本模块集中定义这些键，避免各处各写一套。
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

# 线程角色归一：`Job.Worker 0..N` → `job_worker`，序号只在本份 trace 内有意义。
_THREAD_ROLES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^(UnityMain|Main Thread)$"), "main"),
    (re.compile(r"^(UnityGfx|RenderThread|GfxDevice|UnityGfxDeviceWorker)"), "render"),
    (re.compile(r"^Job\.Worker"), "job_worker"),
    (re.compile(r"^(Loading|AsyncLoad|UnityLoad|BackgroundWorker)"), "loading"),
    (re.compile(r"^(Audio|FMOD|UnityAudio|AudioTrack)"), "audio"),
    (re.compile(r"^(UnityWorker|Worker)"), "job_worker"),
    (re.compile(r"^(swappy|SurfaceFlinger|Binder)"), "system"),
)


def thread_role(name: str) -> str:
    """线程名 → 跨采集可比的角色。认不出就归 other，不要拿名字当键。"""
    text = (name or "").strip()
    if not text:
        return "other"
    for pattern, role in _THREAD_ROLES:
        if pattern.match(text):
            return role
    return "other"


_OFFSET_SUFFIX = re.compile(r"\+0x[0-9a-fA-F]+$")
_GSHARED_SUFFIX = re.compile(r"_gshared$")


def function_key(symbol: str, module: str = "", method_map=None) -> str:
    """函数身份：业务用 `Assembly::C# 签名`，引擎用 `模块!符号`。

    地址（0x…）、符号表序号、`+0x1c` 偏移每构建都会变，永远不进键。
    """
    sym = (symbol or "").strip()
    mod = Path(module).name if module else ""
    if not sym or sym.startswith("0x"):
        return f"{mod}!?" if mod else "?"
    hit = method_map.lookup(sym) if method_map is not None else None
    if hit:
        csharp, assembly = hit[0], hit[1]
        return f"{assembly}::{_GSHARED_SUFFIX.sub('', csharp)}"
    # 引擎符号：先去掉 +0x.. 偏移，再剥掉符号里可能已带的 `模块!` 前缀（防止重复前缀），
    # 去 _gshared 后缀并统一小写，最后只加一次模块前缀。
    bare = _OFFSET_SUFFIX.sub("", sym)
    if mod and bare.startswith(f"{mod}!"):
        bare = bare[len(mod) + 1 :]
    bare = _GSHARED_SUFFIX.sub("", bare).lower()
    return f"{mod}!{bare}" if mod else bare


def segment_key(name: str, occurrence: int) -> str:
    """段身份：段名 + 出现次序（同一局里第二次 boss_ult 不能和第一次合并）。"""
    label = (name or "unknown").strip() or "unknown"
    return f"{label}#{max(1, int(occurrence))}"


def trace_content_hash(path: Path, *, chunk: int = 1 << 20) -> str:
    """trace 文件内容哈希：证据可追溯要认「这份文件」，不是认标签。"""
    digest = hashlib.sha1()
    with Path(path).open("rb") as fh:
        for block in iter(lambda: fh.read(chunk), b""):
            digest.update(block)
    return digest.hexdigest()[:16]


def capture_key(device: str, session_id: str, scene_segment: str) -> str:
    """采集标签：人能读的定位信息，只做展示/归档，不充当内容身份。"""
    return f"{device}/{session_id}/{scene_segment}"
