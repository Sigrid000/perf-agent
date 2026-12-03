"""GNU Build ID extraction from ELF (arm64 IL2CPP / APK .so)."""

from __future__ import annotations

import struct
import zipfile
from pathlib import Path

from perf_agent.ingest.symbols import (
    build_id_from_apk,
    build_id_from_zip,
    find_matching_symbols_zip,
    read_elf_build_id_bytes,
)


def _elf64_with_build_id(build_id: bytes) -> bytes:
    """Minimal little-endian ELF64 with a single PT_NOTE (NT_GNU_BUILD_ID)."""
    assert build_id
    # Note: namesz=4 ("GNU\\0"), descsz=len(build_id), ntype=3
    name = b"GNU\x00"
    namesz = len(name)
    descsz = len(build_id)
    ntype = 3
    note = struct.pack("<III", namesz, descsz, ntype) + name
    note += b"\x00" * ((4 - (len(note) % 4)) % 4)
    note += build_id
    note += b"\x00" * ((4 - (len(note) % 4)) % 4)

    e_ident = b"\x7fELF" + bytes([2, 1, 1]) + b"\x00" * 9  # ELF64 LE
    ehdr_rest = struct.pack(
        "<HHIQQQIHHHHHH",
        3,  # e_type ET_DYN
        183,  # e_machine EM_AARCH64
        1,  # e_version
        0,  # e_entry (must NOT be read as e_phoff)
        64,  # e_phoff — program headers right after ELF header
        0,  # e_shoff
        0,  # e_flags
        64,  # e_ehsize
        56,  # e_phentsize
        1,  # e_phnum
        64,  # e_shentsize
        0,  # e_shnum
        0,  # e_shstrndx
    )
    assert len(e_ident) + len(ehdr_rest) == 64
    note_off = 64 + 56
    phdr = struct.pack(
        "<IIQQQQQQ",
        4,  # PT_NOTE
        4,  # PF_R
        note_off,
        0,
        0,
        len(note),
        len(note),
        4,
    )
    return e_ident + ehdr_rest + phdr + note


def test_read_elf_build_id_bytes_skips_e_entry():
    bid = bytes.fromhex("8ea7cd66c77438533442d98fc47476da6a34647f")
    blob = _elf64_with_build_id(bid)
    assert read_elf_build_id_bytes(blob) == bid.hex()


def test_find_matching_symbols_zip_prefers_build_id(tmp_path: Path):
    want = bytes.fromhex("aabbccddeeff00112233445566778899")
    other = bytes.fromhex("00112233445566778899aabbccddeeff")
    good = tmp_path / "BossRoom-Android-3.0.0-v1-IL2CPP.symbols.zip"
    stale = tmp_path / "BossRoom-Android-il2cpp-symbols.zip"
    with zipfile.ZipFile(good, "w") as zf:
        zf.writestr("arm64-v8a/libil2cpp.sym.so", _elf64_with_build_id(want))
    with zipfile.ZipFile(stale, "w") as zf:
        zf.writestr("arm64-v8a/libil2cpp.sym.so", _elf64_with_build_id(other))

    path, bid, notes = find_matching_symbols_zip(
        want.hex(),
        preferred=stale,
        build_dir=tmp_path,
    )
    assert path == good
    assert bid == want.hex()
    assert build_id_from_zip(stale) == other.hex()
    assert not any("无法读 Build ID" in n for n in notes)


def test_real_bossroom_artifacts_when_present():
    """Optional integration check against local BossRoom Builds (skipped if absent)."""
    bd = Path(r"D:/BossRoom/Builds/Android")
    apk = bd / "BossRoom-Android.apk"
    z_match = bd / "BossRoom-Android-3.0.0-v1-IL2CPP.symbols.zip"
    z_stale = bd / "BossRoom-Android-il2cpp-symbols.zip"
    if not (apk.is_file() and z_match.is_file() and z_stale.is_file()):
        return
    base_id = build_id_from_apk(apk)
    assert base_id
    assert build_id_from_zip(z_match) == base_id
    assert build_id_from_zip(z_stale) != base_id
    path, bid, _ = find_matching_symbols_zip(base_id, build_dir=bd)
    assert path == z_match
    assert bid == base_id
