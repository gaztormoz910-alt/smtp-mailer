# -*- coding: utf-8 -*-
"""Deep zero-trust privacy and metadata scanner for Pinion binaries, PYZ bytecode, ZIPs, and Inno installers."""
import argparse
import datetime
import getpass
import io
import lzma
import marshal
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import types
import zipfile
import zlib
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

try:
    import pefile
except ImportError:
    pefile = None

EPOCH_1980 = 315532800
ZIP_DT = (1980, 1, 1, 0, 0, 0)
_EPOCHS = {0, EPOCH_1980}
_FILETIME_EPOCH_DIFF = 11644473600

_CI_SAFE_USERS = {
    "runneradmin",
    "runner",
    "actions",
    "vscode",
    "root",
    "system",
    "administrator",
    "defaultuser0",
    "pinion",
    "pinion@users.noreply.github.com",
}

_SAFE_UPSTREAM_PATH_USERS = {
    "runneradmin",
    "runner",
    "vssadministrator",
    "containeradministrator",
    "actions",
    "user",
}

_VENDOR_PATH_SKIP_EXT = {".dll", ".pyd", ".so"}
_VENDOR_INTERNAL_PREFIXES = (
    "webview/",
    "clr_loader/",
    "cryptography/",
    "bcrypt/",
    "pythonnet/",
    "certifi/",
    "setuptools/",
)

_WIN_USER_RX = re.compile(rb"(?<![A-Za-z0-9_])[A-Za-z]:[\\/]{1,2}" + b"Users" + rb"[\\/]{1,2}([^\\\s/\"'<>|\x00]{1,80})", re.I)
_POSIX_HOME_RX = re.compile(rb"(?<![A-Za-z0-9_/])/(?:home|" + b"Users)/([A-Za-z0-9_.-]+)")
_TOKEN_RX = re.compile(rb"(?:gh[pousr]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{20,})")
_ABS_CODE_PATH_RX = re.compile(r"^(?:[A-Za-z]:[\\/]|/)")

SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", "logs", "results", ".venv", "node_modules", "build"}
_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_PNG_META_CHUNKS = {"tEXt", "iTXt", "zTXt", "tIME", "eXIf", "caNv", "pCAL"}

_INNO_SIG = b"Inno Setup Setup Data ("
_PYI_COOKIE = b"MEI\x0c\x0b\x0a\x0b\x0e"
_PYI_COOKIE_LEN = 88
_CHUNK = 8 << 20
_PREFIX_CAP = 96 << 20
_FILTER_BLOCK = 0x10000


def _collect_markers(extra_markers=None):
    markers = set()
    candidates = [
        os.environ.get("USERNAME", ""),
        os.environ.get("USER", ""),
        Path.home().name,
    ]
    try:
        import socket
        candidates.append(os.environ.get("COMPUTERNAME", ""))
        candidates.append(socket.gethostname())
    except Exception:
        pass
    try:
        candidates.append(getpass.getuser())
    except Exception:
        pass
    try:
        for key in ("user.name", "user.email"):
            val = subprocess.check_output(
                ["git", "config", "--get", key],
                stderr=subprocess.DEVNULL,
                text=True,
            ).strip()
            if val:
                candidates.append(val)
                if "@" in val:
                    candidates.append(val.split("@", 1)[0])
    except Exception:
        pass
    for env_key in ("PRIVATE_MARKERS", "SCRUB_MARKERS"):
        raw = os.environ.get(env_key, "")
        for part in raw.split(","):
            part = part.strip()
            if part:
                candidates.append(part)
    if extra_markers:
        candidates.extend(extra_markers)
    for item in candidates:
        s = item.strip()
        low = s.lower()
        if len(low) < 3 or low in _CI_SAFE_USERS:
            continue
        if "_" in s or "-" in s or any(ch.isdigit() for ch in s) or "@" in s:
            markers.add(s)
        else:
            markers.add(f"Users\\{s}")
            markers.add(f"Users/{s}")
            markers.add(f"\\\\{s}\\")
    rxs = []
    for m in sorted(markers, key=len, reverse=True):
        rxs.append(re.compile(rb"(?<![A-Za-z0-9_])" + re.escape(m.encode("utf-8")) + rb"(?![A-Za-z0-9_])", re.I))
        rxs.append(re.compile(re.escape(m.encode("utf-16-le")), re.I))
    return rxs


def _is_vendor_internal(path_str: str) -> bool:
    norm = path_str.replace("\\", "/").lower()
    if "/_internal/" in norm:
        sub = norm.split("/_internal/", 1)[1]
    elif norm.startswith("_internal/"):
        sub = norm.split("_internal/", 1)[1]
    else:
        return False
    if os.path.splitext(norm)[1] in _VENDOR_PATH_SKIP_EXT:
        return True
    return sub.startswith(_VENDOR_INTERNAL_PREFIXES)


def _scan_payload(raw: bytes, label: str, marker_rxs: list, hits: list, check_paths: bool = True) -> None:
    if not raw:
        return
    if check_paths:
        for m in _WIN_USER_RX.finditer(raw):
            user = m.group(1).decode("utf-8", errors="ignore").lower()
            if user not in _SAFE_UPSTREAM_PATH_USERS:
                hits.append(f"{label}: Windows user profile path ({user})")
        for m in _POSIX_HOME_RX.finditer(raw):
            user = m.group(1).decode("utf-8", errors="ignore").lower()
            if user not in _SAFE_UPSTREAM_PATH_USERS:
                hits.append(f"{label}: POSIX home path ({user})")
    if _TOKEN_RX.search(raw):
        hits.append(f"{label}: GitHub token pattern")
    for rx in marker_rxs:
        if rx.search(raw):
            hits.append(f"{label}: local identity marker")


def _scan_png_chunks(raw: bytes, label: str, hits: list) -> None:
    pos = raw.find(_PNG_SIG)
    while pos >= 0:
        p = pos + 8
        valid = True
        meta = []
        while p + 8 <= len(raw):
            ln = struct.unpack_from(">I", raw, p)[0]
            ct = raw[p + 4 : p + 8]
            if not all(65 <= b <= 122 for b in ct) or p + 12 + ln > len(raw):
                valid = False
                break
            ts = ct.decode("ascii", "replace")
            if ts in _PNG_META_CHUNKS:
                meta.append(ts)
            p += 12 + ln
            if ts == "IEND":
                break
        if valid and meta:
            hits.append(f"{label}: PNG metadata chunks {meta}")
        pos = raw.find(_PNG_SIG, pos + 1)


def _scan_ico_bytes(raw: bytes, label: str, hits: list) -> None:
    if len(raw) < 6:
        return
    _r, itype, cnt = struct.unpack_from("<HHH", raw, 0)
    if itype != 1 or 6 + cnt * 16 > len(raw):
        return
    for idx in range(cnt):
        _w, _h, _c, _res, _pl, _bpp, sz, off = struct.unpack_from("<BBBBHHII", raw, 6 + idx * 16)
        if off + sz <= len(raw):
            sub = raw[off : off + sz]
            if sub.startswith(_PNG_SIG):
                _scan_png_chunks(sub, f"{label}#ico[{idx}]", hits)


def _scan_webp_bytes(raw: bytes, label: str, hits: list) -> None:
    if len(raw) < 12 or raw[:4] != b"RIFF" or raw[8:12] != b"WEBP":
        return
    p = 12
    meta = []
    while p + 8 <= len(raw):
        cid = raw[p : p + 4].decode("ascii", "replace")
        ln = struct.unpack_from("<I", raw, p + 4)[0]
        if cid in ("EXIF", "XMP ", "ICCP"):
            meta.append(cid.strip())
        p += 8 + ln + (ln & 1)
    if meta:
        hits.append(f"{label}: WebP metadata chunks {meta}")


def _iter_rsrc(rsrc_dir, seen=None):
    if seen is None:
        seen = set()
    if rsrc_dir is None:
        return
    st = getattr(rsrc_dir, "struct", None)
    if st is not None:
        off = st.get_file_offset()
        if off in seen:
            return
        seen.add(off)
        yield st
    for e in getattr(rsrc_dir, "entries", []) or []:
        sub = getattr(e, "directory", None)
        if sub is not None:
            yield from _iter_rsrc(sub, seen)


def _scan_pe(path: Path, raw: bytes, label: str, marker_rxs: list, hits: list) -> None:
    if not pefile:
        hits.append(f"{label}: pefile required for PE inspection")
        return
    try:
        pe = pefile.PE(data=raw, fast_load=False)
    except Exception as e:
        hits.append(f"{label}: PE parse error: {e}")
        return
    try:
        if pe.FILE_HEADER.TimeDateStamp not in _EPOCHS:
            hits.append(f"{label}: COFF TimeDateStamp {hex(pe.FILE_HEADER.TimeDateStamp)}")
        if pe.OPTIONAL_HEADER.CheckSum != pe.generate_checksum():
            hits.append(f"{label}: PE CheckSum mismatch")
        sec = pe.OPTIONAL_HEADER.DATA_DIRECTORY[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_SECURITY"]]
        if sec.VirtualAddress != 0 or sec.Size != 0:
            hits.append(f"{label}: unexpected SECURITY directory")
        for dbg in getattr(pe, "DIRECTORY_ENTRY_DEBUG", []) or []:
            if dbg.struct.TimeDateStamp not in _EPOCHS:
                hits.append(f"{label}: DEBUG TimeDateStamp {hex(dbg.struct.TimeDateStamp)}")
            pdb = getattr(getattr(dbg, "entry", None), "PdbFileName", b"")
            if pdb:
                ps = pdb.rstrip(b"\x00").decode("utf-8", errors="replace")
                if "\\" in ps or "/" in ps:
                    hits.append(f"{label}: PDB path leaked ({ps})")
        for attr in (
            "DIRECTORY_ENTRY_EXPORT",
            "DIRECTORY_ENTRY_LOAD_CONFIG",
            "DIRECTORY_ENTRY_BOUND_IMPORT",
            "DIRECTORY_ENTRY_DELAY_IMPORT",
        ):
            obj = getattr(pe, attr, None)
            if obj is not None:
                for item in (obj if isinstance(obj, list) else [obj]):
                    st = getattr(item, "struct", None)
                    if st is not None and hasattr(st, "TimeDateStamp"):
                        if st.TimeDateStamp not in _EPOCHS and st.TimeDateStamp != 0xFFFFFFFF:
                            hits.append(f"{label}: {attr} TimeDateStamp {hex(st.TimeDateStamp)}")
        for imp in getattr(pe, "DIRECTORY_ENTRY_IMPORT", []) or []:
            st = getattr(imp, "struct", None)
            if st is not None and st.TimeDateStamp not in _EPOCHS and st.TimeDateStamp != 0xFFFFFFFF:
                hits.append(f"{label}: IMPORT TimeDateStamp {hex(st.TimeDateStamp)}")
        for st in _iter_rsrc(getattr(pe, "DIRECTORY_ENTRY_RESOURCE", None)):
            if st.TimeDateStamp not in _EPOCHS:
                hits.append(f"{label}: .rsrc node TimeDateStamp {hex(st.TimeDateStamp)}")
        if hasattr(pe, "DIRECTORY_ENTRY_RESOURCE"):
            for rt in pe.DIRECTORY_ENTRY_RESOURCE.entries:
                if rt.id == 3:
                    for ne in getattr(rt.directory, "entries", []) or []:
                        for le in getattr(ne.directory, "entries", []) or []:
                            ds = le.data.struct
                            _scan_png_chunks(pe.get_data(ds.OffsetToData, ds.Size), f"{label}#RT_ICON", hits)
        if path.name.lower() in ("pinion.exe", "pinion-standalone.exe"):
            if hasattr(pe, "VS_FIXEDFILEINFO") and pe.VS_FIXEDFILEINFO:
                hits.append(f"{label}: unexpected VS_FIXEDFILEINFO resource present")
            if hasattr(pe, "FileInfo"):
                for fl in pe.FileInfo:
                    for fi in fl:
                        for st in getattr(fi, "StringTable", []) or []:
                            vmap = {k.decode("latin-1", "replace"): v.decode("utf-8", "replace").strip() for k, v in st.entries.items()}
                            non_empty = {k: v for k, v in vmap.items() if v}
                            if non_empty:
                                hits.append(f"{label}: unexpected VersionInfo strings {non_empty}")
        elif path.name.lower() == "pinion-setup.exe" and hasattr(pe, "FileInfo"):
            for fl in pe.FileInfo:
                for fi in fl:
                    for st in getattr(fi, "StringTable", []) or []:
                        vmap = {k.decode("latin-1", "replace"): v.decode("utf-8", "replace").strip() for k, v in st.entries.items()}
                        for bad_key in ("CompanyName", "LegalCopyright", "LegalTrademarks"):
                            if vmap.get(bad_key, ""):
                                hits.append(f"{label}: unexpected installer VersionInfo {bad_key}={vmap[bad_key]!r}")
                        cmt = vmap.get("Comments", "")
                        if cmt and cmt != "This installation was built with Inno Setup.":
                            hits.append(f"{label}: unexpected installer VersionInfo Comments={cmt!r}")
    finally:
        pe.close()


def _walk_code_object(co: types.CodeType, label: str, mod_name: str, marker_rxs: list, hits: list, is_own: bool) -> None:
    stack = [co]
    while stack:
        cur = stack.pop()
        if not isinstance(cur, types.CodeType):
            continue
        for field_val in (cur.co_filename, cur.co_name):
            if isinstance(field_val, str) and field_val:
                _scan_payload(field_val.encode("utf-8", errors="replace"), label, marker_rxs, hits, check_paths=True)
                if is_own and field_val == cur.co_filename and _ABS_CODE_PATH_RX.match(field_val):
                    hits.append(f"{label}: own module has absolute co_filename ({field_val})")
        for const in cur.co_consts:
            if isinstance(const, types.CodeType):
                stack.append(const)
            elif isinstance(const, str) and const:
                _scan_payload(const.encode("utf-8", errors="replace"), label, marker_rxs, hits, check_paths=is_own)
            elif isinstance(const, bytes) and const:
                _scan_payload(const, label, marker_rxs, hits, check_paths=is_own)


def _scan_pyz_object(pyz, prefix: str, marker_rxs: list, hits: list) -> int:
    mods_scanned = 0
    for mod in list(pyz.toc):
        try:
            raw = pyz.extract(mod, raw=True)
        except Exception as e:
            hits.append(f"{prefix}/{mod}: PYZ extract failed: {e}")
            continue
        if raw is None:
            continue
        mods_scanned += 1
        try:
            data = zlib.decompress(raw)
        except zlib.error:
            data = raw
        is_own = mod == "main" or mod == "run_web" or mod.startswith(("core.", "gui.", "webui.", "core", "gui", "webui"))
        target = f"{prefix}/{mod}"
        _scan_payload(data, target, marker_rxs, hits, check_paths=is_own)
        if is_own and re.search(rb"(?i)\b(?:cp125[0-9]|windows-125[0-9])\b", data):
            hits.append(f"{target}: own module references legacy Windows codepage cp125x")
        parsed = None
        for sl in (data, data[16:] if len(data) > 16 else b""):
            if not sl:
                continue
            try:
                cand = marshal.loads(sl)
                if isinstance(cand, types.CodeType):
                    parsed = cand
                    break
            except Exception:
                continue
        if parsed is None:
            hits.append(f"{target}: PYZ bytecode marshal parse failed")
        else:
            _walk_code_object(parsed, target, str(mod), marker_rxs, hits, is_own=is_own)
    return mods_scanned


def _scan_pyinstaller_exe(exe_path: Path, label: str, marker_rxs: list, hits: list) -> int:
    try:
        from PyInstaller.archive.readers import CArchiveReader
    except ImportError as e:
        hits.append(f"{label}: PyInstaller CArchiveReader unavailable ({e})")
        return 0
    try:
        arch = CArchiveReader(str(exe_path))
    except Exception as e:
        hits.append(f"{label}: failed to open PyInstaller CArchive: {e}")
        return 0

    pyz_mods = 0
    for entry in list(arch.toc):
        entry_label = f"{label}#{entry}"
        if isinstance(entry, str) and entry.upper().endswith(".PYZ"):
            try:
                pyz = arch.open_embedded_archive(entry)
                pyz_mods += _scan_pyz_object(pyz, entry_label, marker_rxs, hits)
            except Exception as e:
                hits.append(f"{entry_label}: failed to open PYZ: {e}")
        else:
            try:
                data = arch.extract(entry)
            except Exception as e:
                hits.append(f"{entry_label}: failed to extract CArchive entry: {e}")
                continue
            is_vendor = _is_vendor_internal(f"_internal/{entry}")
            if isinstance(entry, str) and entry.lower().endswith(".zip") and data[:4] == b"PK\x03\x04":
                try:
                    with zipfile.ZipFile(io.BytesIO(data), "r") as nz:
                        if nz.comment:
                            hits.append(f"{entry_label}: embedded zip archive comment present")
                        for zi in nz.infolist():
                            if zi.date_time != ZIP_DT:
                                hits.append(f"{entry_label}!{zi.filename}: embedded zip date={zi.date_time}")
                            if zi.extra:
                                hits.append(f"{entry_label}!{zi.filename}: embedded zip extra bytes={len(zi.extra)}")
                            if zi.comment:
                                hits.append(f"{entry_label}!{zi.filename}: embedded zip comment present")
                            if zi.create_system != 0:
                                hits.append(f"{entry_label}!{zi.filename}: embedded zip create_system={zi.create_system}")
                except Exception as e:
                    hits.append(f"{entry_label}: failed to parse embedded zip: {e}")
            _scan_payload(data, entry_label, marker_rxs, hits, check_paths=not is_vendor)
    if pyz_mods == 0:
        hits.append(f"{label}: PyInstaller archive contained 0 PYZ modules")
    return pyz_mods


def _inno_lzma1(raw: bytes) -> bytes:
    if len(raw) < 5:
        raise ValueError("LZMA1 header too short")
    d = raw[0]
    lc, d = d % 9, d // 9
    lp, pb = d % 5, d // 5
    dict_sz = struct.unpack_from("<I", raw, 1)[0]
    decomp = lzma.LZMADecompressor(
        lzma.FORMAT_RAW,
        filters=[{"id": lzma.FILTER_LZMA1, "lc": lc, "lp": lp, "pb": pb, "dict_size": dict_sz}],
    )
    return decomp.decompress(bytes(raw[5:]))


def _inno_block(data: bytes, pos: int):
    for fmt in ("<IB", "<QB"):
        width = struct.calcsize(fmt)
        if pos + 4 + width > len(data):
            continue
        crc = struct.unpack_from("<I", data, pos)[0]
        if (zlib.crc32(data[pos + 4 : pos + 4 + width]) & 0xFFFFFFFF) != crc:
            continue
        sz, compressed = struct.unpack_from(fmt, data, pos + 4)
        p = pos + 4 + width
        end = p + sz
        if end > len(data):
            continue
        buf = bytearray()
        ok = True
        while p < end:
            c_crc = struct.unpack_from("<I", data, p)[0]
            p += 4
            n = min(4096, end - p)
            chunk = data[p : p + n]
            if (zlib.crc32(chunk) & 0xFFFFFFFF) != c_crc:
                ok = False
                break
            buf += chunk
            p += n
        if not ok:
            continue
        return (_inno_lzma1(buf) if compressed else bytes(buf)), end
    return None


def _inno_crc_record_len(data: bytes, pos: int, limit: int = 256):
    if pos + 4 > len(data):
        return None
    crc = struct.unpack_from("<I", data, pos)[0]
    for ln in range(1, limit + 1):
        if pos + 4 + ln > len(data):
            break
        if (zlib.crc32(data[pos + 4 : pos + 4 + ln]) & 0xFFFFFFFF) == crc:
            return ln
    return None


def _inno_setup0_blocks(data: bytes, pos: int):
    blk = _inno_block(data, pos)
    if blk is None:
        rec_len = _inno_crc_record_len(data, pos)
        if rec_len is None:
            return []
        pos += 4 + rec_len
        blk = _inno_block(data, pos)
    blocks = []
    while blk is not None:
        unpacked, pos = blk
        blocks.append(unpacked)
        blk = _inno_block(data, pos)
    return blocks


def _lzma2_dict_size(p: int) -> int:
    if p > 40:
        raise ValueError(f"Invalid LZMA2 prop: {p}")
    if p == 40:
        return 0xFFFFFFFF
    return (2 | (p & 1)) << (p // 2 + 11)


def _find_inno_stream(data: bytes):
    i = data.find(b"zlb\x1a")
    while i >= 0:
        try:
            probe = lzma.LZMADecompressor(
                lzma.FORMAT_RAW,
                filters=[{"id": lzma.FILTER_LZMA2, "dict_size": _lzma2_dict_size(data[i + 4])}],
            )
            probe.decompress(data[i + 5 : i + 5 + 65536], max_length=4096)
            return i
        except (lzma.LZMAError, ValueError, IndexError):
            i = data.find(b"zlb\x1a", i + 1)
    return None


def _unfilter_inno_calls(data: bytes) -> bytes:
    b = bytearray(data)
    n = len(b)
    for c in range(0, n, _FILTER_BLOCK):
        limit = c + min(_FILTER_BLOCK, n - c) - 4
        i = c
        while i < limit:
            e8 = b.find(b"\xe8", i, limit)
            e9 = b.find(b"\xe9", i, limit)
            cands = [x for x in (e8, e9) if x >= 0]
            if not cands:
                break
            i = min(cands) + 1
            if b[i + 3] in (0x00, 0xFF):
                addr = (i + 4) & 0xFFFFFF
                enc = b[i] | (b[i + 1] << 8) | (b[i + 2] << 16)
                rel = (enc - addr) & 0xFFFFFF
                b[i] = rel & 0xFF
                b[i + 1] = (rel >> 8) & 0xFF
                b[i + 2] = rel >> 16
                if rel & 0x800000:
                    b[i + 3] ^= 0xFF
            i += 4
    return bytes(b)


def _check_inno_setup0_times(blob: bytes, label: str, hits: list) -> None:
    lo = (int(datetime.datetime(1979, 1, 1, tzinfo=datetime.timezone.utc).timestamp()) + _FILETIME_EPOCH_DIFF) * 10**7
    hi = (int(datetime.datetime(2030, 1, 1, tzinfo=datetime.timezone.utc).timestamp()) + _FILETIME_EPOCH_DIFF) * 10**7
    bad = {}
    seen_1980 = 0
    for off in range(0, len(blob) - 7):
        v = struct.unpack_from("<Q", blob, off)[0]
        if lo <= v <= hi and v % 10_000_000 == 0:
            ts = v // 10**7 - _FILETIME_EPOCH_DIFF
            if ts == EPOCH_1980:
                seen_1980 += 1
            else:
                iso = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).isoformat()
                bad[iso] = bad.get(iso, 0) + 1
    if bad:
        hits.append(f"{label} (setup-0): non-1980 FILETIMEs (check TimeStampsInUTC=yes / TZ=UTC): {bad}")
    elif seen_1980 == 0:
        hits.append(f"{label} (setup-0): no 1980 FILETIMEs found in header")


def _scan_inno_exe(raw: bytes, label: str, marker_rxs: list, hits: list, check_embedded_exe: bool = True) -> None:
    pos = raw.find(_INNO_SIG)
    blocks = []
    while pos >= 0:
        blocks = _inno_setup0_blocks(raw, pos + 64)
        if blocks:
            break
        pos = raw.find(_INNO_SIG, pos + 1)
    if not blocks:
        hits.append(f"{label}: Inno Setup header not found or CRC invalid")
        return

    blob0 = b"".join(blocks)
    _scan_payload(blob0, f"{label}#setup-0", marker_rxs, hits, check_paths=True)
    _check_inno_setup0_times(blob0, label, hits)

    if not check_embedded_exe:
        return

    stream_pos = _find_inno_stream(raw)
    if stream_pos is None:
        hits.append(f"{label}: Inno LZMA2 file stream missing")
        return
    p = stream_pos + 4
    decomp = lzma.LZMADecompressor(
        lzma.FORMAT_RAW,
        filters=[{"id": lzma.FILTER_LZMA2, "dict_size": _lzma2_dict_size(raw[p])}],
    )
    p += 1
    tail = b""
    prefix = bytearray()
    try:
        while p < len(raw) and not decomp.eof:
            chunk = decomp.decompress(raw[p : p + _CHUNK])
            p += _CHUNK
            if len(prefix) < _PREFIX_CAP:
                prefix += chunk[: _PREFIX_CAP - len(prefix)]
            win = tail + chunk
            _scan_payload(win, f"{label}#setup-1", marker_rxs, hits, check_paths=False)
            tail = win[-256:]
    except lzma.LZMAError as e:
        hits.append(f"{label}: Inno LZMA2 stream error: {e}")
        return
    if not decomp.eof:
        hits.append(f"{label}: Inno LZMA2 stream truncated")
        return

    # Extract embedded Pinion.exe inside setup-1 prefix
    k = prefix.find(_PYI_COOKIE)
    if k < 0:
        hits.append(f"{label}: PyInstaller archive not found inside Inno setup-1 stream")
        return
    end = k + _PYI_COOKIE_LEN
    arch_len = struct.unpack_from("!I", prefix, k + 8)[0]
    arch_start = end - arch_len
    j = prefix.rfind(b"MZ", 0, max(0, arch_start) + 1)
    recovered = False
    while j >= 0 and (arch_start - j) <= (32 << 20):
        # Verify real PE header signature (MZ ... PE\0\0) before unpacking
        if j + 0x40 <= arch_start:
            e_lfanew = struct.unpack_from("<I", prefix, j + 0x3C)[0]
            if not (0 < e_lfanew < 4096 and j + e_lfanew + 4 <= arch_start and prefix[j + e_lfanew : j + e_lfanew + 4] == b"PE\x00\x00"):
                j = prefix.rfind(b"MZ", 0, j)
                continue
        else:
            j = prefix.rfind(b"MZ", 0, j)
            continue
        candidate = _unfilter_inno_calls(bytes(prefix[j:end]))
        tmp_fd, tmp_exe = tempfile.mkstemp(suffix=".exe")
        try:
            with os.fdopen(tmp_fd, "wb") as f:
                f.write(candidate)
            from PyInstaller.archive.readers import CArchiveReader
            try:
                arch = CArchiveReader(tmp_exe)
                pyz_names = [e for e in arch.toc if isinstance(e, str) and e.upper().endswith(".PYZ")]
                if pyz_names:
                    pyz = arch.open_embedded_archive(pyz_names[0])
                    sample_mods = [m for m in list(pyz.toc)[:20]]
                    for m in sample_mods:
                        pyz.extract(m, raw=True)
                    _scan_pyinstaller_exe(Path(tmp_exe), f"{label}->embedded.exe", marker_rxs, hits)
                    recovered = True
                    break
            except Exception:
                pass
        finally:
            try:
                os.remove(tmp_exe)
            except OSError:
                pass
        j = prefix.rfind(b"MZ", 0, j)
    if not recovered:
        hits.append(f"{label}: failed to reconstruct PyInstaller executable from Inno stream")


def _scan_zip_bytes(raw_zip: bytes, label: str, marker_rxs: list, hits: list) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(raw_zip), "r") as z:
            if z.comment:
                hits.append(f"{label}: non-empty ZIP archive comment")
            for info in z.infolist():
                if info.date_time != ZIP_DT:
                    hits.append(f"{label}::{info.filename}: ZIP date {info.date_time} != {ZIP_DT}")
                if info.extra:
                    hits.append(f"{label}::{info.filename}: ZIP extra bytes={len(info.extra)}")
                if info.comment:
                    hits.append(f"{label}::{info.filename}: ZIP entry comment present")
                if info.is_dir():
                    continue
                try:
                    data = z.read(info.filename)
                except Exception as e:
                    hits.append(f"{label}::{info.filename}: ZIP read error: {e}")
                    continue
                mlabel = f"{label}::{info.filename}"
                mext = os.path.splitext(info.filename)[1].lower()
                if mext == ".png":
                    _scan_png_chunks(data, mlabel, hits)
                elif mext == ".ico":
                    _scan_ico_bytes(data, mlabel, hits)
                elif mext == ".webp":
                    _scan_webp_bytes(data, mlabel, hits)
                if mext == ".zip" or (not _is_vendor_internal(info.filename) and data[:4] == b"PK\x03\x04"):
                    _scan_zip_bytes(data, mlabel, marker_rxs, hits)
                elif mext == ".exe":
                    tmp_fd, tmp_exe = tempfile.mkstemp(suffix=".exe")
                    try:
                        with os.fdopen(tmp_fd, "wb") as f:
                            f.write(data)
                        ep = Path(tmp_exe)
                        _scan_pe(ep, data, mlabel, marker_rxs, hits)
                        if _PYI_COOKIE in data:
                            _scan_pyinstaller_exe(ep, mlabel, marker_rxs, hits)
                    finally:
                        try:
                            os.remove(tmp_exe)
                        except OSError:
                            pass
                elif mext not in (".ico", ".webp", ".jpg", ".gif", ".ttf", ".otf", ".woff", ".woff2"):
                    _scan_payload(data, mlabel, marker_rxs, hits, check_paths=not _is_vendor_internal(info.filename))
    except Exception as e:
        hits.append(f"{label}: zip error {e}")


def scan_path(target_dir: str, extra_markers=None) -> int:
    target = Path(target_dir)
    if not target.exists():
        print(f"Missing target: {target_dir}")
        return 1

    marker_rxs = _collect_markers(extra_markers=extra_markers)
    hits = []

    skip_dirs = set(SKIP_DIRS)
    if (target / ".git").exists():
        skip_dirs.add("data")

    files = [target] if target.is_file() else []
    if target.is_dir():
        for root, dirs, fnames in os.walk(target):
            dirs[:] = [d for d in dirs if d.lower() not in skip_dirs]
            for fn in fnames:
                files.append(Path(root) / fn)

    for p in files:
        ext = p.suffix.lower()
        if ext in (".jpg", ".gif"):
            continue
        try:
            raw = p.read_bytes()
        except Exception as e:
            hits.append(f"{p}: read error {e}")
            continue

        if ext == ".png":
            _scan_png_chunks(raw, str(p), hits)
            continue
        if ext == ".ico":
            _scan_ico_bytes(raw, str(p), hits)
            continue
        if ext == ".webp":
            _scan_webp_bytes(raw, str(p), hits)
            continue

        is_vendor = _is_vendor_internal(str(p))
        _scan_payload(raw, str(p), marker_rxs, hits, check_paths=not is_vendor)

        if ext == ".zip":
            _scan_zip_bytes(raw, str(p), marker_rxs, hits)
        elif ext == ".exe":
            is_inno = _INNO_SIG in raw
            if not is_vendor:
                _scan_pe(p, raw, str(p), marker_rxs, hits)
            if is_inno:
                _scan_inno_exe(raw, str(p), marker_rxs, hits, check_embedded_exe=True)
            elif _PYI_COOKIE in raw:
                _scan_pyinstaller_exe(p, str(p), marker_rxs, hits)

    if hits:
        print("DEEP SCAN FOUND LEAKS:")
        for h in hits[:40]:
            print("  -", h)
        return 1
    print(f"DEEP_SCAN_OK target={target_dir} files={len(files)}")
    return 0


def run_selftest() -> int:
    marker_rxs = _collect_markers(["selftest_user"])
    tmp_dir = Path(tempfile.mkdtemp(prefix="pinion_deep_selftest_"))
    try:
        # 1. Raw leak negative control
        bad_txt = tmp_dir / "leak.txt"
        drv_b = b"C:" + b"\\"
        bad_txt.write_bytes(drv_b + b"Users" + b"\\selftest_user\\Desktop ghp_" + b"B" * 36)
        if scan_path(str(bad_txt), ["selftest_user"]) == 0:
            print("SELFTEST FAILED: missed raw user profile/token leak", file=sys.stderr)
            return 1

        # 2. Fake PYZ bytecode co_filename leak negative control
        class _DummyPyz:
            def __init__(self, payload: bytes):
                self.toc = {"core.leak_mod": 1}
                self._payload = payload

            def extract(self, mod, raw=True):
                return self._payload

        drv = "C:" + "\\"
        dirty_path = drv + "Users" + "\\selftest_builder\\repo\\core\\leak_mod.py"
        code_obj = compile("x = 1", dirty_path, "exec")
        compressed = zlib.compress(marshal.dumps(code_obj))
        pyz_hits = []
        _scan_pyz_object(_DummyPyz(compressed), "selftest.exe#PYZ", marker_rxs, pyz_hits)
        if not pyz_hits:
            print("SELFTEST FAILED: PYZ zlib+marshal scanner missed dirty co_filename", file=sys.stderr)
            return 1

        # 3. Synthetic Inno setup-0 non-1980 FILETIME negative control
        bad_ft = (int(datetime.datetime(2025, 6, 1, 12, 0, tzinfo=datetime.timezone.utc).timestamp()) + _FILETIME_EPOCH_DIFF) * 10**7
        blob = b"Header\x00" + struct.pack("<Q", bad_ft) + b"\x00" * 16
        inno_hits = []
        _check_inno_setup0_times(blob, "selftest-setup.exe", inno_hits)
        if not inno_hits:
            print("SELFTEST FAILED: Inno FILETIME checker missed non-1980 timestamp", file=sys.stderr)
            return 1

        # 4. Real PE dirty .rsrc negative control
        base_pe = None
        for cand in (getattr(sys, "_base_executable", ""), str(Path(sys.base_prefix) / "python.exe"), sys.executable):
            if cand and Path(cand).is_file() and Path(cand).stat().st_size > 4096:
                try:
                    raw_cand = Path(cand).read_bytes()
                    if raw_cand[:2] == b"MZ" and pefile:
                        pefile.PE(data=raw_cand, fast_load=True).close()
                        base_pe = Path(cand)
                        break
                except Exception:
                    pass
        if base_pe and pefile:
            dirty_exe = tmp_dir / "dirty_pe.exe"
            buf = bytearray(base_pe.read_bytes())
            pe = pefile.PE(data=bytes(buf), fast_load=False)
            for st in _iter_rsrc(getattr(pe, "DIRECTORY_ENTRY_RESOURCE", None)):
                struct.pack_into("<I", buf, st.get_file_offset() + 4, 0x67777777)
            pe.close()
            dirty_exe.write_bytes(bytes(buf))
            pe_hits = []
            _scan_pe(dirty_exe, bytes(buf), "dirty_pe.exe", marker_rxs, pe_hits)
            if not pe_hits:
                print("SELFTEST FAILED: PE scanner missed dirty .rsrc timestamp", file=sys.stderr)
                return 1

        # 5. Dirty WebP EXIF negative control & clean text fixture positive control
        bad_webp = tmp_dir / "dirty.webp"
        bad_webp.write_bytes(b"RIFF" + struct.pack("<I", 20) + b"WEBP" + b"EXIF" + struct.pack("<I", 4) + b"leak")
        if scan_path(str(bad_webp)) == 0:
            print("SELFTEST FAILED: deep scanner missed WebP EXIF chunk", file=sys.stderr)
            return 1
        clean_txt = tmp_dir / "clean.txt"
        clean_txt.write_text("neutral payload 1980-01-01", encoding="utf-8")
        if scan_path(str(clean_txt)) != 0:
            print("SELFTEST FAILED: clean fixture triggered false positive", file=sys.stderr)
            return 1
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    print("DEEP_SCAN_SELFTEST_OK")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--selftest", action="store_true", help="Run positive & negative-control self-tests")
    parser.add_argument("targets", nargs="*", help="Files or directories to scan")
    args = parser.parse_args()

    if args.selftest:
        return run_selftest()

    targets = args.targets or ["dist/Pinion"]
    for t in targets:
        if scan_path(t) != 0:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
