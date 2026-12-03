"""IL2CPP / native symbols resolution + GNU Build ID checks.

错配符号包时覆盖率会掉到 <50%（函数退化成地址），所以入库前尽量：
1. 从 APK / meta.build_id 拿到期望 Build ID；
2. 在 PERF_AGENT_SYMBOLS_ZIP / BUILD_DIR 里找到匹配的 zip；
3. 解压到会话 `.symbols_cache`，并用 marker 文件避免沿用旧错缓存。
"""

from __future__ import annotations

import re
import shutil
import struct
import zipfile
from pathlib import Path
from typing import Any, Iterable

from perf_agent.ingest.paths import (
    APK_BASELINE,
    APK_CURRENT,
    BUILD_DIR,
    SYMBOLS_ZIP,
)

_BUILD_ID_RE = re.compile(r"^[0-9a-fA-F]{16,}$")
_CACHE_MARKER = ".build_id"
_LIB_NAMES = (
    "libil2cpp.sym.so",
    "libil2cpp.so",
    "libil2cpp.dbg.so",
)


def normalize_build_id(value: object) -> str | None:
    text = str(value or "").strip().lower().replace(" ", "")
    if text.startswith("buildid:"):
        text = text.split(":", 1)[1].strip()
    if not text or not _BUILD_ID_RE.fullmatch(text):
        return None
    return text


def read_elf_build_id(path: Path | None) -> str | None:
    """从 ELF 的 PT_NOTE / SHT_NOTE 读取 NT_GNU_BUILD_ID，无外部依赖。"""
    if path is None or not Path(path).is_file():
        return None
    try:
        data = Path(path).read_bytes()
    except OSError:
        return None
    return read_elf_build_id_bytes(data)


def read_elf_build_id_bytes(data: bytes) -> str | None:
    if len(data) < 64 or data[:4] != b"\x7fELF":
        return None
    ei_class = data[4]  # 1=32-bit, 2=64-bit
    ei_data = data[5]  # 1=little, 2=big
    if ei_class not in (1, 2) or ei_data not in (1, 2):
        return None
    endian = "<" if ei_data == 1 else ">"
    try:
        # ELF e_ident is 16 bytes; then e_type..e_shstrndx. Critically skip e_entry
        # before e_phoff — older code bound e_entry into e_phoff and always missed
        # PT_NOTE / GNU Build ID on arm64 IL2CPP binaries.
        if ei_class == 1:
            (
                _e_type,
                _e_machine,
                _e_version,
                _e_entry,
                e_phoff,
                e_shoff,
                _e_flags,
                _e_ehsize,
                e_phentsize,
                e_phnum,
                e_shentsize,
                e_shnum,
                _e_shstrndx,
            ) = struct.unpack_from(endian + "HHIIIIIHHHHHH", data, 16)
            ph_fmt, ph_size = endian + "IIIIIIII", 32
            sh_fmt, sh_size = endian + "IIIIIIIIII", 40
            p_type_note, s_type_note = 4, 7
        else:
            (
                _e_type,
                _e_machine,
                _e_version,
                _e_entry,
                e_phoff,
                e_shoff,
                _e_flags,
                _e_ehsize,
                e_phentsize,
                e_phnum,
                e_shentsize,
                e_shnum,
                _e_shstrndx,
            ) = struct.unpack_from(endian + "HHIQQQIHHHHHH", data, 16)
            ph_fmt, ph_size = endian + "IIQQQQQQ", 56
            sh_fmt, sh_size = endian + "IIQQQQIIQQ", 64
            p_type_note, s_type_note = 4, 7
    except (struct.error, ValueError):
        return None

    def _scan_notes(blob: bytes) -> str | None:
        off = 0
        n = len(blob)
        while off + 12 <= n:
            try:
                namesz, descsz, ntype = struct.unpack_from(endian + "III", blob, off)
            except struct.error:
                return None
            off += 12
            if namesz > n or descsz > n or off + namesz > n:
                break
            name = blob[off : off + namesz]
            off = (off + namesz + 3) & ~3
            if off + descsz > n:
                break
            desc = blob[off : off + descsz]
            off = (off + descsz + 3) & ~3
            # NT_GNU_BUILD_ID = 3；name 通常为 b'GNU\x00'
            if ntype == 3 and descsz > 0 and (name.startswith(b"GNU\x00") or name.rstrip(b"\x00") == b"GNU"):
                return desc.hex()
        return None

    # Prefer PT_NOTE
    if e_phoff and e_phnum and e_phentsize >= ph_size:
        for i in range(e_phnum):
            base = e_phoff + i * e_phentsize
            if base + ph_size > len(data):
                break
            fields = struct.unpack_from(ph_fmt, data, base)
            p_type = fields[0]
            if ei_class == 1:
                p_offset, p_filesz = fields[1], fields[4]
            else:
                p_offset, p_filesz = fields[2], fields[5]
            if p_type != p_type_note or p_filesz <= 0:
                continue
            end = min(len(data), p_offset + p_filesz)
            if 0 <= p_offset < end:
                hit = _scan_notes(data[p_offset:end])
                if hit:
                    return hit

    # Fallback SHT_NOTE
    if e_shoff and e_shnum and e_shentsize >= sh_size:
        for i in range(e_shnum):
            base = e_shoff + i * e_shentsize
            if base + sh_size > len(data):
                break
            fields = struct.unpack_from(sh_fmt, data, base)
            sh_type = fields[1]
            if ei_class == 1:
                sh_offset, sh_size_v = fields[4], fields[5]
            else:
                sh_offset, sh_size_v = fields[4], fields[5]
            if sh_type != s_type_note or sh_size_v <= 0:
                continue
            end = min(len(data), sh_offset + sh_size_v)
            if 0 <= sh_offset < end:
                hit = _scan_notes(data[sh_offset:end])
                if hit:
                    return hit
    return None


def build_id_from_dir(symbol_dir: Path | None) -> str | None:
    if symbol_dir is None or not Path(symbol_dir).is_dir():
        return None
    root = Path(symbol_dir)
    candidates: list[Path] = []
    for name in _LIB_NAMES:
        candidates.extend(root.rglob(name))
    for path in candidates:
        hit = read_elf_build_id(path)
        if hit:
            return hit
    return None


def build_id_from_zip(zip_path: Path | None) -> str | None:
    if zip_path is None or not Path(zip_path).is_file():
        return None
    try:
        with zipfile.ZipFile(zip_path) as zf:
            names = list(zf.namelist())
            preferred = [
                n
                for n in names
                if n.replace("\\", "/").endswith(_LIB_NAMES)
                or any(n.replace("\\", "/").endswith("/" + lib) for lib in _LIB_NAMES)
            ]
            # Prefer .sym.so then .so then .dbg.so
            order = {lib: i for i, lib in enumerate(_LIB_NAMES)}
            preferred.sort(
                key=lambda n: min(
                    (order[lib] for lib in _LIB_NAMES if n.replace("\\", "/").endswith(lib)),
                    default=99,
                )
            )
            for name in preferred or names:
                low = name.replace("\\", "/").lower()
                if "libil2cpp" not in low or not low.endswith((".so",)):
                    continue
                with zf.open(name) as fh:
                    # Build ID 在 ELF header/notes 靠前，不必读完整数百 MB dbg.so
                    data = fh.read(min(8_000_000, zf.getinfo(name).file_size))
                hit = read_elf_build_id_bytes(data)
                if hit:
                    return hit
    except (OSError, zipfile.BadZipFile, KeyError):
        return None
    return None


def build_id_from_apk(apk_path: Path | None) -> str | None:
    """从 APK 内 lib/arm64-v8a/libil2cpp.so 读 Build ID。"""
    if apk_path is None or not Path(apk_path).is_file():
        return None
    try:
        with zipfile.ZipFile(apk_path) as zf:
            candidates = [
                n
                for n in zf.namelist()
                if n.replace("\\", "/").endswith("libil2cpp.so")
            ]
            # Prefer arm64-v8a
            candidates.sort(key=lambda n: (0 if "arm64" in n.replace("\\", "/") else 1, n))
            for name in candidates:
                with zf.open(name) as fh:
                    data = fh.read(min(4_000_000, zf.getinfo(name).file_size))
                hit = read_elf_build_id_bytes(data)
                if hit:
                    return hit
    except (OSError, zipfile.BadZipFile, KeyError):
        return None
    return None


def expected_build_id(meta: dict[str, Any], *, build_dir: Path | None = None) -> tuple[str | None, str]:
    """返回 (build_id, source_note)。优先 meta.build_id，其次按 apk_label 对 APK。"""
    explicit = normalize_build_id(meta.get("build_id"))
    if explicit:
        return explicit, "meta.build_id"

    build_dir = Path(build_dir or BUILD_DIR)
    apk_raw = str(meta.get("apk") or meta.get("apk_path") or "").strip()
    apk_path: Path | None = None
    if apk_raw:
        cand = Path(apk_raw)
        apk_path = cand if cand.is_file() else (build_dir / apk_raw)
    else:
        label = str(meta.get("apk_label") or meta.get("version") or "").strip().lower()
        if label in ("baseline", "base"):
            apk_path = Path(APK_BASELINE)
        elif label in ("current", "new"):
            apk_path = Path(APK_CURRENT)

    if apk_path and apk_path.is_file():
        hit = build_id_from_apk(apk_path)
        if hit:
            return hit, f"apk:{apk_path.name}"
    return None, "unspecified"


def iter_symbols_zip_candidates(
    *,
    preferred: Path | None = None,
    build_dir: Path | None = None,
) -> list[Path]:
    """候选符号包：显式 zip → BUILD_DIR 下 *.symbols.zip（新的优先）。"""
    out: list[Path] = []
    seen: set[str] = set()

    def _add(path: Path | None) -> None:
        if path is None:
            return
        p = Path(path)
        key = str(p.resolve()) if p.exists() else str(p)
        if key in seen:
            return
        seen.add(key)
        if p.is_file():
            out.append(p)

    _add(preferred)
    _add(SYMBOLS_ZIP if preferred is None else None)
    root = Path(build_dir or BUILD_DIR)
    if preferred is not None:
        _add(preferred)
        if preferred.parent.is_dir():
            root = preferred.parent
    if root.is_dir():
        zips = [
            p
            for p in root.glob("*.symbols.zip")
            if p.is_file()
        ] + [
            p
            for p in root.glob("*symbols*.zip")
            if p.is_file() and p.suffix.lower() == ".zip"
        ]
        # Prefer names that look like Unity IL2CPP symbols packs, newest first
        def _rank(p: Path) -> tuple[int, float]:
            name = p.name.lower()
            score = 0
            if "il2cpp" in name:
                score -= 2
            if "3.0.0" in name or re.search(r"\d+\.\d+\.\d+", name):
                score -= 1
            if name == "bossroom-android-il2cpp-symbols.zip":
                score += 3  # legacy default; demote when newer packs exist
            try:
                mtime = p.stat().st_mtime
            except OSError:
                mtime = 0.0
            return (score, -mtime)

        for p in sorted(set(zips), key=_rank):
            _add(p)
    return out


def find_matching_symbols_zip(
    expected: str | None,
    *,
    preferred: Path | None = None,
    build_dir: Path | None = None,
) -> tuple[Path | None, str | None, list[str]]:
    """找 Build ID 匹配的 symbols zip。返回 (path, build_id, notes)。"""
    notes: list[str] = []
    expected_n = normalize_build_id(expected)
    candidates = iter_symbols_zip_candidates(preferred=preferred, build_dir=build_dir)
    if not candidates:
        notes.append("未找到可用的 symbols.zip（检查 PERF_AGENT_SYMBOLS_ZIP / PERF_AGENT_BUILD_DIR）")
        return None, None, notes

    matched: list[tuple[Path, str]] = []
    for path in candidates:
        bid = build_id_from_zip(path)
        if not bid:
            notes.append(f"符号包无法读 Build ID：{path.name}")
            continue
        if expected_n is None or bid == expected_n:
            matched.append((path, bid))
            if expected_n is not None:
                break

    if expected_n is not None:
        for path, bid in matched:
            if bid == expected_n:
                return path, bid, notes
        # Fall through: report mismatch on preferred/first
        first = candidates[0]
        first_id = build_id_from_zip(first)
        notes.append(
            f"符号包 Build ID 与期望不一致：期望 {expected_n[:12]}…，"
            f"{first.name}={((first_id or 'unknown')[:12])}…；已在 {first.parent} 搜索匹配包"
        )
        return None, first_id, notes

    # No expected id: pick best-ranked candidate (already sorted)
    path, bid = matched[0] if matched else (candidates[0], build_id_from_zip(candidates[0]))
    return path, bid, notes


def _write_marker(cache_dir: Path, build_id: str | None) -> None:
    marker = cache_dir / _CACHE_MARKER
    try:
        marker.write_text((build_id or "") + "\n", encoding="utf-8")
    except OSError:
        pass


def _read_marker(cache_dir: Path) -> str | None:
    marker = cache_dir / _CACHE_MARKER
    if not marker.is_file():
        return None
    try:
        return normalize_build_id(marker.read_text(encoding="utf-8").splitlines()[0])
    except OSError:
        return None


def ensure_session_symbols(
    session_dir: Path,
    meta: dict[str, Any],
    *,
    preferred_zip: Path | None = None,
    build_dir: Path | None = None,
) -> tuple[Path | None, list[str]]:
    """解析本局符号目录：symbols/ → 匹配 zip 解压到 .symbols_cache。

    错配或旧缓存会删掉重解压。返回 (symbol_dir_or_None, notes)。
    """
    notes: list[str] = []
    root = Path(session_dir)
    expected, expected_src = expected_build_id(meta, build_dir=build_dir)
    if expected:
        notes.append(f"期望符号 Build ID={expected[:12]}…（来源={expected_src}）")
    else:
        notes.append(
            "meta 未提供 build_id 且无法从 APK 读取：将选用可用 symbols.zip，"
            "但无法证明与本局 APK 一致（建议在 meta.yaml 写 build_id）"
        )

    # 1) Explicit session symbols/ or meta.symbols_dir
    symbol_dir = root / "symbols"
    if not symbol_dir.is_dir():
        meta_symdir = str(meta.get("symbols_dir", "")).strip()
        if meta_symdir:
            symbol_dir = Path(meta_symdir)

    if symbol_dir.is_dir():
        have = build_id_from_dir(symbol_dir)
        if expected and have and have != expected:
            notes.append(
                f"会话 symbols/ Build ID 错配：有 {have[:12]}…，期望 {expected[:12]}…；忽略该目录"
            )
        elif have:
            if expected and have == expected:
                notes.append(f"会话 symbols/ Build ID 匹配 {have[:12]}…")
            else:
                notes.append(f"会话 symbols/ Build ID={have[:12]}…（未校验 APK）")
            return symbol_dir, notes
        else:
            notes.append(f"使用会话符号目录 {symbol_dir}（未读到 libil2cpp Build ID）")
            return symbol_dir, notes

    # 2) Cache / zip
    cache = root / ".symbols_cache"
    cache_id = _read_marker(cache) or build_id_from_dir(cache)
    if cache.is_dir() and expected and cache_id and cache_id == expected:
        notes.append(f"复用 .symbols_cache（Build ID={cache_id[:12]}…）")
        return cache, notes
    if cache.is_dir() and expected and cache_id and cache_id != expected:
        notes.append(
            f"清除错配 .symbols_cache（有 {cache_id[:12]}…，期望 {expected[:12]}…）"
        )
        shutil.rmtree(cache, ignore_errors=True)
    elif cache.is_dir() and expected and not cache_id:
        # Old cache without marker: verify or wipe
        have = build_id_from_dir(cache)
        if have and have != expected:
            notes.append(
                f"清除错配 .symbols_cache（有 {have[:12]}…，期望 {expected[:12]}…）"
            )
            shutil.rmtree(cache, ignore_errors=True)
        elif have and have == expected:
            _write_marker(cache, have)
            notes.append(f"复用 .symbols_cache（Build ID={have[:12]}…）")
            return cache, notes

    zip_path, zip_id, zip_notes = find_matching_symbols_zip(
        expected,
        preferred=preferred_zip or (Path(SYMBOLS_ZIP) if SYMBOLS_ZIP else None),
        build_dir=build_dir,
    )
    notes.extend(zip_notes)
    if zip_path is None:
        if cache.is_dir() and (cache_id or build_id_from_dir(cache)):
            notes.append("无匹配符号包，回退已有 .symbols_cache（可能错配，覆盖率会偏低）")
            return cache, notes
        return None, notes

    if not zip_id:
        notes.append(
            f"符号包无法读 Build ID：{zip_path.name}；拒绝解压以免把错配符号当可用"
        )
        return None, notes

    if expected and zip_id != expected:
        notes.append(
            f"未找到 Build ID={expected[:12]}… 的符号包；拒绝使用 {zip_path.name}"
            f"（该包 Build ID={zip_id[:12]}…）"
        )
        return None, notes

    try:
        if cache.exists():
            shutil.rmtree(cache, ignore_errors=True)
        cache.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_path) as zf:
            zf.extractall(cache)
        _write_marker(cache, zip_id or build_id_from_dir(cache))
        # Stale TraceProcessor bundles were built against a previous (often wrong)
        # symbol tree; drop them so reduce rebuilds with this Build ID.
        for stale in (
            root / "simpleperf" / "perf.bundle.tar",
            root / "perf.bundle.tar",
        ):
            if stale.is_file():
                try:
                    stale.unlink()
                    notes.append(f"已删除过期符号化产物 {stale.name}（符号包已更换）")
                except OSError:
                    pass
        notes.append(
            f"已解压符号包 {zip_path.name} → .symbols_cache"
            + (f"（Build ID={(zip_id or 'unknown')[:12]}…）" if zip_id else "")
        )
        return cache, notes
    except (OSError, zipfile.BadZipFile) as exc:
        notes.append(f"解压符号包失败 {zip_path.name}: {exc}")
        return None, notes
