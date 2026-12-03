"""A10 固定口径 `fs_*` 表层：把 Perfetto 原始表聚合成稳定的视图。

设计原则（对齐参考文档 A10 卡点六）：
- Agent 只许查这些 `fs_*` 表 + 标准库，禁止直接 JOIN `slice`/`thread`/`counter`
  这类易漂移的原始表；原始 schema 变化（v54 删 slice 列、v55 加 thread 列）时
  只需改这里的视图定义，不动 Agent / 分析逻辑。
- 每份归档只加载一次这些视图，之后 `query()` 多次复用（见 fssession.py）。
- 视图定义直接沿用 reduce.py 已验证过的查询口径，保证口径一致。

这些是 `CREATE VIEW` 的 DDL 字符串；由 `apply_views()` 在一个 warm session 里
依次执行一次。某个视图依赖的原始表不存在时（如没有 simpleperf 数据）会创建失败，
`apply_views()` 会跳过并回报，不影响其余视图。
"""

from __future__ import annotations

from typing import Callable

# fs.* 计数器轨 → 引擎渲染统计（A7 FsProbe）；顺序与文档「每帧报什么」一致。
_ENGINE_COUNTERS = (
    "fs.dc",
    "fs.setpass",
    "fs.particles",
    "fs.batches",
    "fs.tris",
    "fs.verts",
    "fs.skinned",
    "fs.chars",
)
_ENGINE_IN = ", ".join(f"'{n}'" for n in _ENGINE_COUNTERS)


# 每个视图的 DDL。键就是 Agent 可查询的表名。
FS_VIEW_DDL: dict[str, str] = {
    # 所有 fs.* 计数器采样点的原始长表（帧/段/渲染统计的共同底座）。
    "fs_counter": """
        CREATE VIEW IF NOT EXISTS fs_counter AS
        SELECT c.ts AS ts_ns, ct.name AS name, c.value AS value
        FROM counter c
        JOIN counter_track ct ON c.track_id = ct.id
        WHERE ct.name LIKE 'fs.%'
    """,
    # 逻辑帧窗口：第 N 次 fs.frame → 下一次 fs.frame，左闭右开（A9）。
    # frame_token：FsProbe 上报的显示侧 token（fs.frame_token ↔ fs.frame_token_for），
    # 用于「第 N 帧」精确关联；时间窗重叠指标另走 `*_during`，不能靠 token 冒充同帧。
    "fs_frame_window": """
        CREATE VIEW IF NOT EXISTS fs_frame_window AS
        WITH f AS (
          SELECT c.ts AS ts, c.value AS reported_frame
          FROM counter c
          JOIN counter_track ct ON c.track_id = ct.id
          WHERE ct.name = 'fs.frame'
        ),
        token_events AS (
          SELECT c.ts AS ts,
                 ct.name AS name,
                 CAST(c.value AS INT) AS value,
                 LAG(ct.name) OVER (ORDER BY c.ts) AS prev_name,
                 LAG(CAST(c.value AS INT)) OVER (ORDER BY c.ts) AS prev_value
          FROM counter c
          JOIN counter_track ct ON c.track_id = ct.id
          WHERE ct.name IN ('fs.frame_token', 'fs.frame_token_for')
        ),
        token_by_reported AS (
          SELECT value AS reported_frame, prev_value AS frame_token
          FROM token_events
          WHERE name = 'fs.frame_token_for'
            AND prev_name = 'fs.frame_token'
            AND value > 0
            AND prev_value IS NOT NULL
        )
        SELECT ROW_NUMBER() OVER (ORDER BY f.ts) AS frame_seq,
               f.ts AS ts_ns,
               LEAD(f.ts) OVER (ORDER BY f.ts) - f.ts AS dur_ns,
               f.reported_frame,
               t.frame_token AS frame_token
        FROM f
        LEFT JOIN token_by_reported t ON t.reported_frame = f.reported_frame
    """,
    # 每帧时长（ms），已剔除末尾无后继帧的行；Agent 在此基础上算 P95 / 超预算占比。
    "fs_frame_stats": """
        CREATE VIEW IF NOT EXISTS fs_frame_stats AS
        SELECT frame_seq, ts_ns, dur_ns / 1000000.0 AS dur_ms
        FROM fs_frame_window
        WHERE dur_ns IS NOT NULL AND dur_ns > 0
    """,
    # 段区间：把 fs.seg 阶跃计数器展开成 [start, next_start) 段，并给「段名#出现次序」身份键（A8）。
    "fs_segment": """
        CREATE VIEW IF NOT EXISTS fs_segment AS
        WITH steps AS (
          SELECT c.ts AS ts, c.value AS seg_id,
                 LAG(c.value) OVER (ORDER BY c.ts) AS prev_seg
          FROM counter c
          JOIN counter_track ct ON c.track_id = ct.id
          WHERE ct.name = 'fs.seg'
        ),
        seg_starts AS (
          SELECT ts, seg_id FROM steps WHERE seg_id IS DISTINCT FROM prev_seg
        ),
        seg_ranges AS (
          SELECT ts AS start_ns,
                 LEAD(ts) OVER (ORDER BY ts) AS end_ns,
                 seg_id,
                 ROW_NUMBER() OVER (PARTITION BY seg_id ORDER BY ts) AS occurrence
          FROM seg_starts
        )
        SELECT start_ns, end_ns, seg_id, occurrence,
               CASE seg_id
                 WHEN 0 THEN 'menu'
                 WHEN 1 THEN 'explore'
                 WHEN 2 THEN 'boss_phase2'
                 WHEN 3 THEN 'boss_ult'
                 ELSE 'seg' || seg_id
               END AS name,
               ('seg' || seg_id || '#' || occurrence) AS key
        FROM seg_ranges
    """,
    # 引擎每帧渲染统计（FsProbe 原始采样长表）：dc / setpass / particles / batches ...
    # 注意：这是原始采样点，不做帧对齐（对齐 offset 属 A7 校准，Agent 可自行按 ts 对齐）。
    "fs_engine": f"""
        CREATE VIEW IF NOT EXISTS fs_engine AS
        SELECT ts_ns, name, value
        FROM fs_counter
        WHERE name IN ({_ENGINE_IN})
    """,
    # GPU 侧计数器（频率 / 显存 / 帧完成等）：原始采样长表。
    # 读带宽（摘要层 gpu_read_bw_during）来自 Snapdragon 外部分析，不在 trace counter 内；
    # 只能做时间窗同期聚合，不能当「这一帧」的 token 归因值。
    "fs_gpu": """
        CREATE VIEW IF NOT EXISTS fs_gpu AS
        SELECT c.ts AS ts_ns, ct.name AS name, c.value AS value
        FROM counter c
        JOIN counter_track ct ON c.track_id = ct.id
        WHERE ct.name LIKE 'gpu%' OR ct.name LIKE 'GPU%' OR ct.name = 'gpufreq'
    """,
    # simpleperf 调用栈采样（逐帧归因底座）。没有 perf 数据时此视图会创建失败并被跳过。
    "fs_samples": """
        CREATE VIEW IF NOT EXISTS fs_samples AS
        SELECT ts AS ts_ns, dur AS dur_ns, callsite_id, utid
        FROM cpu_profile_stack_sample
    """,
    # 设备/构建元数据（来自 Perfetto metadata 表；device/version/thermal 等在摘要 JSON 里）。
    "fs_device": """
        CREATE VIEW IF NOT EXISTS fs_device AS
        SELECT name, key_type, int_value, str_value, real_value
        FROM metadata
    """,
}

# Agent 可查询的固定口径表名集合（供 query() 白名单使用）。
FS_TABLE_NAMES: frozenset[str] = frozenset(FS_VIEW_DDL.keys())


def apply_views(
    query_fn: Callable[[str], None],
) -> tuple[list[str], dict[str, str]]:
    """在已加载 trace 的 warm session 上依次创建所有 fs_* 视图。

    `query_fn(sql)` 负责真正执行一条 DDL（不返回结果集）。
    返回 (成功的表名列表, {失败表名: 错误摘要})。
    """
    ok: list[str] = []
    failed: dict[str, str] = {}
    for name, ddl in FS_VIEW_DDL.items():
        try:
            query_fn(ddl)
            ok.append(name)
        except Exception as exc:  # noqa: BLE001 - 某个视图基表缺失不应拖垮整批
            failed[name] = str(exc)[:300]
    return ok, failed
