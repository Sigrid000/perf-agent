from __future__ import annotations

from pathlib import Path

from perf_agent.ingest.identity import function_key, segment_key, thread_role, trace_content_hash
from perf_agent.ingest.perf_frames import load_method_map


def _method_map(tmp_path: Path) -> object:
    path = tmp_path / "MethodMap.tsv"
    path.write_text(
        "C++ Symbol\tC# Signature\tAssembly\n"
        "BossRoom::BossAI::Update_m42\tBossAI.Update()\tAssembly-CSharp\n"
        "BossRoom::BossAI::Update_m42\tBossAI.Update()\tOtherAssembly\n",
        encoding="utf-8",
    )
    return load_method_map(path)


def test_thread_role_归一跨局可比():
    assert thread_role("Job.Worker 3") == "job_worker"
    assert thread_role("Job.Worker 17") == thread_role("Job.Worker 3")
    assert thread_role("UnityMain") == "main"
    assert thread_role("UnityGfxDeviceWorker") == "render"
    assert thread_role("UnityWorker 0") == "job_worker"
    assert thread_role("some random thread") == "other"


def test_segment_key_段名加出现次序():
    assert segment_key("boss_ult", 1) == "boss_ult#1"
    assert segment_key("boss_ult", 2) == "boss_ult#2"
    assert segment_key("boss_ult", 1) != segment_key("boss_ult", 2)
    assert segment_key("menu", 3) == "menu#3"


def test_function_key_业务走程序集签名(tmp_path):
    mp = _method_map(tmp_path)
    same_sym = "libil2cpp.so!BossRoom::BossAI::Update_m42+0x1c"
    assert function_key(same_sym, "libil2cpp.so", mp) == "Assembly-CSharp::BossAI.Update()"
    key_a = function_key(same_sym, "libil2cpp.so", mp)
    assert "+0x1c" not in key_a and "_m42" not in key_a


def test_function_key_不同程序集同签名必须分开():
    class _MM:
        def __init__(self, hit: tuple[str, str]) -> None:
            self.hit = hit

        def lookup(self, symbol: str) -> tuple[str, str] | None:
            return self.hit

    key_a = function_key("Foo", "libil2cpp.so", _MM(("BossAI.Update()", "Assembly-CSharp")))
    key_b = function_key("Foo", "libil2cpp.so", _MM(("BossAI.Update()", "OtherAssembly")))
    assert key_a == "Assembly-CSharp::BossAI.Update()"
    assert key_b == "OtherAssembly::BossAI.Update()"
    assert key_a != key_b


def test_function_key_引擎符号不带偏移_地址丢弃():
    assert function_key("libil2cpp.so!Gfx.WaitForPresent+0x1c", "libil2cpp.so") == "libil2cpp.so!gfx.waitforpresent"
    assert function_key("UnityGfxDeviceWorker", "libunity.so") == "libunity.so!unitygfxdeviceworker"
    assert function_key("0x12345678", "libil2cpp.so") == "libil2cpp.so!?"
    assert function_key("0x12345678", "") == "?"


def test_trace_content_hash_认文件不认标签(tmp_path):
    p1 = tmp_path / "a.trace"; p2 = tmp_path / "b.trace"; p3 = tmp_path / "c.trace"
    p1.write_bytes(b"trace-one"); p2.write_bytes(b"trace-one"); p3.write_bytes(b"trace-two")
    h1 = trace_content_hash(p1)
    assert h1 == trace_content_hash(p2)
    assert h1 != trace_content_hash(p3)
    assert len(h1) == 16
