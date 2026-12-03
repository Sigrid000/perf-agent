"""参考文档 A6/A9/A11：把 simpleperf 样本按帧窗口归属，并还原到 C# 方法。

文档口径（不是自造指标）：

- A9 帧窗口：应用帧 = 第 N 次 PlayerLoop → 第 N+1 次 PlayerLoop，左闭右开 ``[start, end)``；
  样本按时间戳落进哪一帧就属于哪一帧，帧间空隙不计入任何帧。
- A9 采样稀疏：单帧样本 < 20 时只报「出现过」，不报毫秒（相对误差约 1/√n）。
- A6 符号还原三步：地址 → C++/IL2CPP 函数名（llvm-symbolizer，走 symbols 目录）
  → C# 方法（``MethodMap.tsv``） → C# 行号（``LineNumberMappings.json``）。
- A6 跨库调用：引擎函数只记「最近业务调用方」——从栈顶往下找项目 Assembly 里
  第一个 C# 方法，样本就归到这个业务方法上。
"""

from __future__ import annotations

import json
import re
import subprocess
from bisect import bisect_left
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

from perf_agent.ingest.identity import function_key
from perf_agent.ingest.paths import SIMPLEPERF_WIN
from perf_agent.ingest.trace_processor import TraceProcessorError, query_csv

# A9：单帧样本 < 20 → 只报「出现过」，不报具体毫秒。
MIN_SAMPLES_PER_FRAME = 20
# A6：行号映射精确对不上时取最近的前一行；差距超过 50 行放弃（Sentry 口径）。
LINE_MAP_MAX_GAP = 50
# A6：GC 相关函数（Boehm / Mono / IL2CPP 三套命名）。
GC_TOKENS = ("gc_", "::gc", "gc::", "garbage", "boehm", "mono_gc", "il2cpp_gc", "gcalloc")

# A6/A8：Unity 引擎与 .NET 基库的 Assembly 不算「业务代码」，其余视为项目业务方法。
_NON_BUSINESS_ASSEMBLIES = (
    "mscorlib",
    "netstandard",
    "system",
    "unityengine",
    "unity.",
    "system.",
    "mono.",
    "microsoft.",
)


@dataclass(frozen=True)
class Frame:
    """一帧的窗口，参考文档 A9 `[ts, ts + dur)`。"""

    seq: int
    ts_ns: int
    dur_ns: int

    @property
    def end_ns(self) -> int:
        return self.ts_ns + self.dur_ns

    @property
    def dur_ms(self) -> float:
        return self.dur_ns / 1_000_000


@dataclass
class PerfSample:
    """一条 CPU 采样：时间戳 + 线程 + 调用栈（栈顶→栈底）。"""

    ts_ns: int
    thread: str = ""
    stack: list[tuple[str, str]] = field(default_factory=list)


# ---------------------------------------------------------------- C# 映射（A6）


def normalize_symbol(symbol: str) -> str:
    """把 `libil2cpp.so!Foo_m123+0x1c` 这类名字归一成可查表的 key。"""
    text = (symbol or "").strip()
    if "!" in text:
        text = text.split("!", 1)[1]
    text = text.split("+")[0]
    text = re.sub(r"(_m\d+)+$", "", text)
    text = re.sub(r"(\.cold|\.part\.\d+|\.llvm\.\d+|\.constprop\.\d+)+$", "", text)
    return text.lstrip("_").lower()


@dataclass
class MethodMap:
    """`MethodMap.tsv`：C++/IL2CPP 符号 → C# 签名 + Assembly（A6 第二步）。"""

    by_symbol: dict[str, tuple[str, str]] = field(default_factory=dict)

    def lookup(self, symbol: str) -> tuple[str, str] | None:
        if not self.by_symbol or not symbol:
            return None
        base = normalize_symbol(symbol)
        if not base:
            return None
        for key in (base, base.split("(")[0], base.split("::")[-1], base.split("/")[-1]):
            hit = self.by_symbol.get(key)
            if hit:
                return hit
        # IL2CPP 名字可能带参数/模板后缀：退化成「足够长的前缀或后缀」匹配。
        if len(base) >= 8:
            for key, val in self.by_symbol.items():
                if len(key) >= 8 and (base.endswith(key) or base.startswith(key)):
                    return val
        return None


def load_method_map(path: Path | None) -> MethodMap:
    """读 `MethodMap.tsv`（三列：C++ 符号 / C# 签名 / Assembly）。"""
    mapping = MethodMap()
    if path is None or not Path(path).exists():
        return mapping
    text = Path(path).read_text(encoding="utf-8-sig", errors="replace")
    for line in text.splitlines():
        raw = line.strip()
        if not raw or raw.startswith("#"):
            continue
        cols = [c.strip() for c in raw.split("\t")]
        if len(cols) < 2:
            cols = [c.strip() for c in re.split(r"\s{2,}", raw)]
        if len(cols) < 2:
            continue
        cpp, csharp = cols[0], cols[1]
        assembly = cols[2] if len(cols) > 2 else ""
        if cpp.lower() in {"c++ symbol", "cpp symbol", "symbol", "cxx symbol"}:
            continue
        for key in {cpp, normalize_symbol(cpp)}:
            if key:
                mapping.by_symbol.setdefault(key, (csharp, assembly))
    return mapping


@dataclass
class LineMap:
    """`LineNumberMappings.json`：C++ 文件/行（或 C++ 符号）→ C# 文件/行（A6 第三步）。"""

    by_file: dict[str, list[tuple[int, str, int]]] = field(default_factory=dict)
    by_symbol: dict[str, tuple[str, int]] = field(default_factory=dict)

    def lookup(self, cpp_file: str, cpp_line: int) -> tuple[str, int] | None:
        if not self.by_file or cpp_line <= 0 or not cpp_file:
            return None
        entries = self.by_file.get(_basename(cpp_file))
        if not entries:
            return None
        best: tuple[int, str, int] | None = None
        for entry in entries:
            if entry[0] <= cpp_line:
                best = entry
            else:
                break
        if best is None or cpp_line - best[0] > LINE_MAP_MAX_GAP:
            return None
        return best[1], best[2]

    def lookup_symbol(self, symbol: str) -> tuple[str, int] | None:
        if not self.by_symbol or not symbol:
            return None
        return self.by_symbol.get(normalize_symbol(symbol))


def _basename(path: str) -> str:
    return str(path).replace("\\", "/").rstrip("/").split("/")[-1].lower()


def _first(value: dict[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        if key in value and value[key] not in (None, ""):
            return value[key]
    return None


def _as_int(value: Any) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def load_line_map(path: Path | None) -> LineMap:
    """读 `LineNumberMappings.json`，容忍常见的几种结构。"""
    mapping = LineMap()
    if path is None or not Path(path).exists():
        return mapping
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return mapping
    entries: list[dict[str, Any]] = []
    _collect_line_entries(data, entries, depth=0)
    for entry in entries:
        symbol = str(entry.get("symbol") or "")
        if symbol:
            mapping.by_symbol[normalize_symbol(symbol)] = (
                str(entry.get("cs") or ""),
                _as_int(entry.get("cs_line")),
            )
            continue
        cpp = str(entry.get("cpp") or "")
        cpp_line = _as_int(entry.get("cpp_line"))
        csharp = str(entry.get("cs") or "")
        if not cpp or cpp_line <= 0 or not csharp:
            continue
        mapping.by_file.setdefault(_basename(cpp), []).append(
            (cpp_line, csharp, _as_int(entry.get("cs_line")))
        )
    for rows in mapping.by_file.values():
        rows.sort()
    return mapping


def _collect_line_entries(data: Any, out: list[dict[str, Any]], *, depth: int) -> None:
    if depth > 8:
        return
    if isinstance(data, list):
        for item in data:
            _collect_line_entries(item, out, depth=depth + 1)
        return
    if not isinstance(data, dict):
        return
    symbol = _first(data, ("symbol", "cpp_symbol", "method", "name"))
    cs_method = _first(data, ("csharp_method", "cs_method", "managed_method", "csharp", "signature"))
    cs_line = _first(data, ("csharp_line", "cs_line", "managed_line", "target_line", "line"))
    if symbol and cs_method and cs_line is not None:
        out.append({"symbol": symbol, "cs": cs_method, "cs_line": cs_line})
        return
    cpp = _first(data, ("cpp_file", "cppfile", "cpp", "cxx_file", "source", "il2cpp_file"))
    line = _first(data, ("cpp_line", "cxx_line", "source_line", "il2cpp_line", "line"))
    csharp = _first(data, ("csharp_file", "cs_file", "managed_file", "target", "csharp"))
    cs_line = _first(data, ("csharp_line", "cs_line", "managed_line", "target_line"))
    if cpp and line is not None and csharp:
        out.append({"cpp": cpp, "cpp_line": line, "cs": csharp, "cs_line": cs_line})
        return
    for key, value in data.items():
        if isinstance(key, str) and isinstance(value, dict) and (
            "/" in key or "\\" in key or key.endswith((".cpp", ".cc", ".cxx", ".h"))
        ):
            for line_key, target in value.items():
                if not str(line_key).isdigit():
                    continue
                if isinstance(target, dict):
                    out.append(
                        {
                            "cpp": key,
                            "cpp_line": line_key,
                            "cs": _first(target, ("file", "csharp_file", "cs_file", "target")) or key,
                            "cs_line": _first(target, ("line", "csharp_line", "cs_line", "target_line")),
                        }
                    )
                else:
                    out.append({"cpp": key, "cpp_line": line_key, "cs": key, "cs_line": target})
            continue
        _collect_line_entries(value, out, depth=depth + 1)


def is_business_assembly(assembly: str) -> bool:
    name = (assembly or "").strip().lower()
    if not name:
        return False
    return not any(name == token or name.startswith(token) for token in _NON_BUSINESS_ASSEMBLIES)


# ------------------------------------------------------------------- 样本来源


def _is_symbolized(name: str) -> bool:
    text = (name or "").strip()
    return bool(text) and not text.startswith("0x") and text.lower() not in {"unknown", "[unknown]"}


_SAMPLE_SQLS: tuple[tuple[str, str], ...] = (
    (
        "cpu_profile_stack_sample",
        """
        SELECT p.ts AS ts, IFNULL(t.name,'') AS thread, p.callstack_id AS cs,
               IFNULL(f.name,'') AS fn, IFNULL(m.name,'') AS map
        FROM cpu_profile_stack_sample p
        LEFT JOIN thread t USING (utid)
        LEFT JOIN stack_profile_callsite c ON p.callstack_id = c.id
        LEFT JOIN stack_profile_frame f ON c.frame_id = f.id
        LEFT JOIN stack_profile_mapping m ON f.mapping = m.id
        """,
    ),
    (
        "perf_sample",
        """
        SELECT p.ts AS ts, IFNULL(t.name,'') AS thread, p.callsite_id AS cs,
               IFNULL(COALESCE(s.name, f.name),'') AS fn, IFNULL(m.name,'') AS map
        FROM perf_sample p
        LEFT JOIN thread t USING (utid)
        LEFT JOIN stack_profile_callsite c ON p.callsite_id = c.id
        LEFT JOIN stack_profile_frame f ON c.frame_id = f.id
        LEFT JOIN stack_profile_mapping m ON f.mapping = m.id
        LEFT JOIN stack_profile_symbol s ON f.symbol_set_id = s.symbol_set_id
             AND s.id = (SELECT MIN(s2.id) FROM stack_profile_symbol s2
                         WHERE s2.symbol_set_id = f.symbol_set_id)
        """,
    ),
)


def _callsite_stacks(trace: Path, tp: Path) -> dict[int, list[tuple[str, str]]]:
    """调用栈链：`stack_profile_callsite` 逐级 parent，合成栈顶→栈底。"""
    for parent_col in ("parent_id", "parent_frame_id"):
        # Prefer stack_profile_symbol.name: TraceProcessor's llvm-symbolizer path
        # often fills symbol rows while leaving frame.name empty. Using only
        # f.name under-reports coverage (~17% vs ~90%+ on a matched IL2CPP pack).
        sql = f"""
        SELECT c.id AS id, c.{parent_col} AS parent_id,
               IFNULL(COALESCE(s.name, f.name),'') AS fn, IFNULL(m.name,'') AS map
        FROM stack_profile_callsite c
        LEFT JOIN stack_profile_frame f ON c.frame_id = f.id
        LEFT JOIN stack_profile_mapping m ON f.mapping = m.id
        LEFT JOIN stack_profile_symbol s ON f.symbol_set_id = s.symbol_set_id
             AND s.id = (SELECT MIN(s2.id) FROM stack_profile_symbol s2
                         WHERE s2.symbol_set_id = f.symbol_set_id)
        """
        try:
            rows = query_csv(trace, sql, tp=tp)
        except TraceProcessorError:
            continue
        nodes: dict[int, tuple[int | None, tuple[str, str]]] = {}
        for row in rows:
            try:
                cid = int(float(row.get("id", "")))
            except (TypeError, ValueError):
                continue
            parent_raw = row.get("parent_id")
            parent: int | None = None
            if parent_raw not in (None, "", "NULL", "[NULL]"):
                try:
                    parent = int(float(parent_raw))
                except (TypeError, ValueError):
                    parent = None
            nodes[cid] = (parent, (row.get("fn") or "", row.get("map") or ""))
        stacks: dict[int, list[tuple[str, str]]] = {}
        for cid in nodes:
            stack: list[tuple[str, str]] = []
            seen: set[int] = set()
            cur: int | None = cid
            while cur is not None and cur in nodes and cur not in seen and len(stack) < 256:
                seen.add(cur)
                parent, frame = nodes[cur]
                if frame[0] or frame[1]:
                    stack.append(frame)
                cur = parent
            stacks[cid] = stack
        return stacks
    return {}


def samples_from_trace(
    trace: Path, *, tp: Path, thread_pattern: str | None = None
) -> tuple[list[PerfSample], str]:
    """从 trace_processor（proto 或直接读 perf.data）取样本及调用栈。"""
    for table, sql in _SAMPLE_SQLS:
        where = f"WHERE t.name LIKE '{thread_pattern}'" if thread_pattern else ""
        try:
            rows = query_csv(trace, f"{sql}\n{where}", tp=tp)
        except TraceProcessorError:
            continue
        if not rows:
            continue
        stacks = _callsite_stacks(trace, tp)
        samples: list[PerfSample] = []
        for row in rows:
            try:
                ts = int(float(row.get("ts", "")))
            except (TypeError, ValueError):
                continue
            stack: list[tuple[str, str]] = []
            try:
                cs = int(float(row.get("cs", "")))
            except (TypeError, ValueError):
                cs = -1
            if cs >= 0 and cs in stacks:
                stack = list(stacks[cs])
            if not stack:
                frame = (row.get("fn") or "", row.get("map") or "")
                if frame[0] or frame[1]:
                    stack = [frame]
            samples.append(PerfSample(ts_ns=ts, thread=row.get("thread") or "", stack=stack))
        if samples:
            return samples, f"trace_processor:{table}"
    return [], "trace_processor:no samples"


_SCRIPT_HEADER = re.compile(r"^\s*(\S+)\s+(\d+)(?:/\d+)?\s+([\d.]+):\s*(.*)$")
_FRAME_PAREN = re.compile(r"(?P<sym>[^\s()]+)(?:\+0x[0-9a-fA-F]+)?\s*\((?P<mod>[^()]+)\)")


def _parse_frame_text(text: str) -> tuple[str, str] | None:
    body = (text or "").strip()
    if not body:
        return None
    match = _FRAME_PAREN.search(body)
    if match:
        symbol = match.group("sym")
        if symbol.startswith("0x"):
            symbol = ""
        return symbol, Path(match.group("mod").strip()).name
    for token in body.split():
        if "!" in token:
            module, symbol = token.split("!", 1)
            return symbol.split("+")[0], Path(module).name
    for token in body.split():
        if token.startswith("0x") or re.fullmatch(r"[0-9a-fA-F]{6,}", token):
            continue
        if token.endswith((".so", ".apk")):
            return "", Path(token).name
        if re.search(r"[A-Za-z_]", token):
            return token.split("+")[0], ""
    return None


def samples_from_script(
    perf_data: Path, *, exe: Path | None = None, symdir: Path | None = None
) -> tuple[list[PerfSample], str]:
    """降级路径：解析 `simpleperf script` 文本（带调用栈时逐帧解析）。"""
    sp = Path(exe or SIMPLEPERF_WIN)
    cmd = [str(sp), "script", "-i", str(perf_data)]
    if symdir and Path(symdir).exists():
        cmd.extend(["--symdir", str(symdir)])
    proc = subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False
    )
    if proc.returncode != 0:
        return [], f"simpleperf script failed ({proc.returncode})"
    samples: list[PerfSample] = []
    current: PerfSample | None = None
    for line in (proc.stdout or "").splitlines():
        header = _SCRIPT_HEADER.match(line)
        if header:
            if current is not None:
                samples.append(current)
            try:
                ts = int(float(header.group(3)) * 1_000_000_000)
            except ValueError:
                ts = 0
            current = PerfSample(ts_ns=ts, thread=header.group(1), stack=[])
            head_frame = _parse_frame_text(header.group(4) or "")
            if head_frame:
                current.stack.append(head_frame)
            continue
        if current is None:
            continue
        frame = _parse_frame_text(line)
        if frame:
            current.stack.append(frame)
    if current is not None:
        samples.append(current)
    return samples, "simpleperf script"


# --------------------------------------------------------------- 按帧归属统计


def attribute_samples(
    frames: Iterable[Frame],
    samples: Sequence[PerfSample],
    *,
    budget_ms: float,
    to_boottime: Any = None,
    method_map: MethodMap | None = None,
    line_map: LineMap | None = None,
    top_n: int = 8,
    source: str = "",
) -> dict[str, Any]:
    """把样本落到帧窗口，输出逐帧归因 + 超预算帧/正常帧热点差分（A9/A11）。

    返回结构是给外壳/模型直接吃的 `fs_samples` / `fs_frame_stats` 摘要：
    每帧的采样数、是否够 20 个样本、Top 函数（C# 方法优先），以及超预算帧
    相对正常帧的函数占比差分。
    """
    ordered = sorted(frames, key=lambda f: f.ts_ns)
    method_map = method_map or MethodMap()
    line_map = line_map or LineMap()
    result: dict[str, Any] = {
        "measured": False,
        "source": source,
        "sample_total": len(samples),
        "sample_assigned": 0,
        "frame_total": len(ordered),
        "over_budget_frames": sum(1 for f in ordered if f.dur_ms > budget_ms),
        "frames_with_samples": 0,
        "over_budget_samples": 0,
        "script_share": 0.0,
        "gc_share": 0.0,
        "symbol_coverage": 0.0,
        "script_ms": 0.0,
        "frames": [],
        "top_over_budget": [],
        "top_normal": [],
        "diff": [],
        "sample_ts": [],
    }
    if not ordered or not samples:
        return result

    starts = [f.ts_ns for f in ordered]
    per_frame: dict[int, list[dict[str, Any]]] = {f.seq: [] for f in ordered}
    converted_ts: list[int] = []
    for sample in samples:
        ts = sample.ts_ns
        if to_boottime is not None:
            try:
                ts = int(to_boottime(ts))
            except Exception:  # noqa: BLE001 - 换算失败就丢弃该样本
                continue
        idx = bisect_left(starts, ts)
        converted_ts.append(ts)
        for j in (idx - 1, idx):
            if 0 <= j < len(ordered) and ordered[j].ts_ns <= ts < ordered[j].end_ns:
                per_frame[ordered[j].seq].append(_classify(sample, method_map, line_map))
                break

    over_counts: dict[str, int] = {}
    normal_counts: dict[str, int] = {}
    display: dict[str, str] = {}
    over_samples = normal_samples = 0
    over_ms = 0.0
    gc_over = business_over = symbolized_over = 0
    frames_out: list[dict[str, Any]] = []

    for frame in ordered:
        items = per_frame[frame.seq]
        count = len(items)
        is_over = frame.dur_ms > budget_ms
        share_den = count or 1
        # A8：聚合按「函数身份键」而不是展示名——展示名里带 @文件:行号（每构建都会变）。
        counts: dict[str, int] = {}
        for item in items:
            counts[item["key"]] = counts.get(item["key"], 0) + 1
            display.setdefault(item["key"], item["label"])
        enough = count >= MIN_SAMPLES_PER_FRAME
        top = [
            {
                "name": display.get(key, key),
                "key": key,
                "samples": hits,
                "share": hits / share_den,
                # A9：单帧样本 < 20 只报「出现过」，不报毫秒
                "ms": (hits / share_den) * frame.dur_ms if enough else None,
            }
            for key, hits in sorted(counts.items(), key=lambda kv: -kv[1])[:top_n]
        ]
        frames_out.append(
            {
                "frame_seq": frame.seq,
                "ts_ns": frame.ts_ns,
                "dur_ms": round(frame.dur_ms, 3),
                "over_budget": is_over,
                "samples": count,
                "ms_reported": enough,
                "top": top,
            }
        )
        if count:
            result["frames_with_samples"] += 1
        if is_over:
            over_samples += count
            over_ms += frame.dur_ms
            gc_over += sum(1 for item in items if item["gc"])
            business_over += sum(1 for item in items if item["business"])
            symbolized_over += sum(1 for item in items if item["symbolized"])
            for name, hits in counts.items():
                over_counts[name] = over_counts.get(name, 0) + hits
        else:
            normal_samples += count
            for name, hits in counts.items():
                normal_counts[name] = normal_counts.get(name, 0) + hits

    result["sample_assigned"] = over_samples + normal_samples
    result["over_budget_samples"] = over_samples
    result["frames"] = frames_out
    result["sample_ts"] = converted_ts
    result["measured"] = over_samples > 0
    if over_samples:
        result["script_share"] = business_over / over_samples
        result["gc_share"] = gc_over / over_samples
        result["symbol_coverage"] = symbolized_over / over_samples
        if over_samples >= MIN_SAMPLES_PER_FRAME:
            result["script_ms"] = round(result["script_share"] * over_ms, 3)
    result["top_over_budget"] = _top_list(over_counts, over_samples, top_n, display)
    result["top_normal"] = _top_list(normal_counts, normal_samples, top_n, display)
    result["diff"] = _diff_list(
        over_counts, over_samples, normal_counts, normal_samples, top_n, display
    )
    return result


def _classify(
    sample: PerfSample, method_map: MethodMap, line_map: LineMap
) -> dict[str, Any]:
    top_symbol, top_module = sample.stack[0] if sample.stack else ("", "")
    csharp: tuple[str, str] | None = None
    business = False
    for symbol, module in sample.stack:
        hit = method_map.lookup(symbol) or method_map.lookup(module)
        if hit and not csharp:
            csharp = hit
        if hit and is_business_assembly(hit[1]):
            csharp = hit
            business = True
            break
    located = line_map.lookup_symbol(top_symbol) or (
        line_map.lookup_symbol(csharp[0]) if csharp else None
    )
    if csharp:
        label = f"{csharp[0]} [{csharp[1]}]" if csharp[1] else csharp[0]
        if located and located[0]:
            label = f"{label} @{located[0]}:{located[1]}"
    elif top_module and top_symbol:
        label = f"{top_module}!{top_symbol}"
    else:
        label = top_symbol or top_module or "[unknown]"
    probe = f"{top_symbol} {label}".lower()
    # A8：函数身份键。业务 = Assembly::C# 签名；引擎 = 模块!符号。
    # 展示名（label）里的 @文件:行号 与 +0x1c 偏移每构建都会变，不能当键。
    if csharp:
        csharp_sig, assembly = csharp[0], csharp[1]
        key = f"{assembly}::{csharp_sig}" if assembly else csharp_sig
    else:
        key = function_key(top_symbol, top_module)
    return {
        "label": label,
        "key": key,
        "business": business,
        "gc": any(token in probe for token in GC_TOKENS),
        "symbolized": _is_symbolized(top_symbol) or bool(csharp),
    }


def _top_list(
    counts: dict[str, int], total: int, top_n: int, display: dict[str, str] | None = None
) -> list[dict[str, Any]]:
    if not total:
        return []
    labels = display or {}
    return [
        {"name": labels.get(key, key), "key": key, "samples": hits, "share": hits / total}
        for key, hits in sorted(counts.items(), key=lambda kv: -kv[1])[:top_n]
    ]


def _diff_list(
    over: dict[str, int],
    over_total: int,
    normal: dict[str, int],
    normal_total: int,
    top_n: int,
    display: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    if not over_total and not normal_total:
        return []
    labels = display or {}
    rows: list[dict[str, Any]] = []
    for key in set(over) | set(normal):
        share_over = over.get(key, 0) / over_total if over_total else 0.0
        share_normal = normal.get(key, 0) / normal_total if normal_total else 0.0
        rows.append(
            {
                "name": labels.get(key, key),
                "key": key,
                "share_over_budget": share_over,
                "share_normal": share_normal,
                "delta": share_over - share_normal,
                "samples_over_budget": over.get(key, 0),
                "samples_normal": normal.get(key, 0),
            }
        )
    rows.sort(key=lambda r: -r["delta"])
    return rows[:top_n]
