# -*- coding: utf-8 -*-
import argparse
import ctypes
import getpass
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile
from ctypes import wintypes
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

_WIN_USER_RX = re.compile(rb"(?<![A-Za-z0-9_])[A-Za-z]:\\" + b"Users" + rb"\\([^\\\s\"'<>|\x00]{1,80})", re.I)
_POSIX_HOME_RX = re.compile(rb"(?<![A-Za-z0-9_/])/(?:home|" + b"Users)/([A-Za-z0-9_.-]+)")

_ALWAYS_BYTES_PATTERNS = [
    re.compile(rb"(?:gh[pousr]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{20,})"),
    re.compile(rb"\b" + b"CL" + b"AUDE" + rb"\.md\b", re.I),
    re.compile(rb"\b" + b"GA" + b"TES" + rb"\.md\b", re.I),
    re.compile(rb"(?<![A-Za-z0-9_])\." + b"un" + b"lazy" + rb"(?![A-Za-z0-9_])", re.I),
]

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

IGNORED_DIRS = {".git", "__pycache__", ".pytest_cache", "logs", "results", ".venv", "node_modules", "build"}
SCAN_SKIP_EXT = {".png", ".ico", ".webp", ".jpg", ".gif", ".ttf", ".otf", ".woff", ".woff2"}
_PNG_META_CHUNKS = {"tEXt", "iTXt", "zTXt", "tIME", "eXIf", "caNv", "pCAL"}
_PNG_SIG = b"\x89PNG\r\n\x1a\n"

_DYNAMIC_MARKERS_CACHE = None


def _collect_dynamic_markers(extra_markers=None):
    global _DYNAMIC_MARKERS_CACHE
    if _DYNAMIC_MARKERS_CACHE is None:
        base = set()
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
        for item in candidates:
            s = item.strip()
            low = s.lower()
            if len(low) < 3 or low in _CI_SAFE_USERS:
                continue
            if "_" in s or "-" in s or any(ch.isdigit() for ch in s) or "@" in s:
                base.add(s)
            else:
                base.add(f"Users\\{s}")
                base.add(f"Users/{s}")
                base.add(f"\\\\{s}\\")
        _DYNAMIC_MARKERS_CACHE = tuple(sorted(base, key=len, reverse=True))
    markers = set(_DYNAMIC_MARKERS_CACHE)
    if extra_markers:
        for item in extra_markers:
            low = item.strip().lower()
            if len(low) >= 3 and low not in _CI_SAFE_USERS:
                markers.add(item.strip())
    return sorted(markers, key=len, reverse=True)


def set_win_file_times(path: str, epoch_sec: int = EPOCH_1980) -> bool:
    try:
        os.utime(path, (epoch_sec, epoch_sec))
    except OSError:
        return False

    if sys.platform != "win32":
        return True

    try:
        wintime = int((epoch_sec + 11644473600) * 10000000)
        low = wintime & 0xFFFFFFFF
        high = wintime >> 32
        ft = wintypes.FILETIME(low, high)

        FILE_WRITE_ATTRIBUTES = 0x0100
        FILE_SHARE_READ = 0x00000001
        FILE_SHARE_WRITE = 0x00000002
        OPEN_EXISTING = 3
        FILE_FLAG_BACKUP_SEMANTICS = 0x02000000

        handle = ctypes.windll.kernel32.CreateFileW(
            str(path),
            FILE_WRITE_ATTRIBUTES,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            None,
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS,
            None,
        )
        if handle == -1 or handle == ctypes.c_void_p(-1).value:
            return False
        try:
            ctypes.windll.kernel32.SetFileTime(
                handle, ctypes.byref(ft), ctypes.byref(ft), ctypes.byref(ft)
            )
            return True
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    except Exception:
        return False


def remove_ads_zone_identifier(path: str) -> None:
    if sys.platform != "win32":
        return
    zone_path = f"{path}:Zone.Identifier"
    if os.path.exists(zone_path):
        try:
            ctypes.windll.kernel32.DeleteFileW(zone_path)
        except Exception:
            pass


def _iter_rsrc_structs(rsrc_dir, seen=None):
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
        yield rsrc_dir, st
    for entry in getattr(rsrc_dir, "entries", []) or []:
        sub = getattr(entry, "directory", None)
        if sub is not None:
            yield from _iter_rsrc_structs(sub, seen)


def clean_zip_file(path: str) -> bool:
    with zipfile.ZipFile(path, "r") as z:
        clean_already = (
            z.comment == b""
            and all(
                i.date_time == ZIP_DT and not i.extra and not i.comment
                for i in z.infolist()
            )
        )
        if clean_already:
            return False
        items = [(i, z.read(i.filename)) for i in z.infolist()]
    tmp = f"{path}.clean.tmp"
    with zipfile.ZipFile(tmp, "w") as z:
        z.comment = b""
        for info, data in items:
            ni = zipfile.ZipInfo(info.filename, ZIP_DT)
            ni.compress_type = info.compress_type
            ni.external_attr = info.external_attr
            ni.internal_attr = info.internal_attr
            ni.create_system = 0
            ni.extra = b""
            ni.comment = b""
            z.writestr(ni, data)
    os.replace(tmp, path)
    return True


def clean_pe_file(path: str, epoch_sec: int = EPOCH_1980) -> bool:
    """Patch PE timestamps and PDB paths in-place at fixed offsets without altering file size."""
    if not pefile:
        raise RuntimeError("pefile module is required to clean PE files")
    try:
        with open(path, "rb") as f:
            raw = f.read()
        initial_len = len(raw)
        data = bytearray(raw)
        pe = pefile.PE(data=raw, fast_load=False)

        # 1. COFF FILE_HEADER.TimeDateStamp
        fh_off = pe.FILE_HEADER.get_file_offset()
        struct.pack_into("<I", data, fh_off + 4, epoch_sec)

        # 2. Debug directory entries and PDB path sanitization
        for dbg in getattr(pe, "DIRECTORY_ENTRY_DEBUG", []) or []:
            d_off = dbg.struct.get_file_offset()
            struct.pack_into("<I", data, d_off + 4, epoch_sec)
            entry = getattr(dbg, "entry", None)
            if entry is not None and hasattr(entry, "PdbFileName"):
                pdb_bytes = entry.PdbFileName
                if b"\\" in pdb_bytes or b"/" in pdb_bytes:
                    clean_name = Path(pdb_bytes.decode("utf-8", errors="ignore").rstrip("\x00")).name
                    new_pdb = clean_name.encode("utf-8") + b"\x00"
                    raw_off = dbg.struct.PointerToRawData
                    if raw_off > 0 and raw_off + 24 + len(pdb_bytes) <= len(data):
                        old_slice = data[raw_off + 24 : raw_off + 24 + len(pdb_bytes)]
                        if pdb_bytes.rstrip(b"\x00") in old_slice:
                            padded = new_pdb.ljust(len(pdb_bytes), b"\x00")[: len(pdb_bytes)]
                            data[raw_off + 24 : raw_off + 24 + len(pdb_bytes)] = padded

        # 3. Export, LoadConfig, BoundImport, DelayImport, Import timestamps
        for attr in (
            "DIRECTORY_ENTRY_EXPORT",
            "DIRECTORY_ENTRY_LOAD_CONFIG",
            "DIRECTORY_ENTRY_BOUND_IMPORT",
            "DIRECTORY_ENTRY_DELAY_IMPORT",
        ):
            obj = getattr(pe, attr, None)
            if obj is None:
                continue
            items = obj if isinstance(obj, list) else [obj]
            for item in items:
                st = getattr(item, "struct", None)
                if st is not None and hasattr(st, "TimeDateStamp"):
                    if attr == "DIRECTORY_ENTRY_EXPORT" or st.TimeDateStamp not in (0, 0xFFFFFFFF):
                        struct.pack_into("<I", data, st.get_file_offset() + 4, epoch_sec)

        for imp in getattr(pe, "DIRECTORY_ENTRY_IMPORT", []) or []:
            st = getattr(imp, "struct", None)
            if st is not None and st.TimeDateStamp not in (0, 0xFFFFFFFF):
                struct.pack_into("<I", data, st.get_file_offset() + 4, epoch_sec)

        # 4. Recursive resource directory timestamps across all nesting depths
        for _node, st in _iter_rsrc_structs(getattr(pe, "DIRECTORY_ENTRY_RESOURCE", None)):
            struct.pack_into("<I", data, st.get_file_offset() + 4, epoch_sec)

        # 5. Recompute PE CheckSum at fixed offset without section re-serialization
        opt_off = pe.OPTIONAL_HEADER.get_file_offset()
        cs_off = opt_off + 64
        pe.close()

        struct.pack_into("<I", data, cs_off, 0)
        pe_recalc = pefile.PE(data=bytes(data), fast_load=True)
        new_cs = pe_recalc.generate_checksum()
        pe_recalc.close()
        struct.pack_into("<I", data, cs_off, new_cs)

        if len(data) != initial_len:
            raise RuntimeError(f"PE byte length changed ({initial_len} != {len(data)})")

        tmp = f"{path}.clean.tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
        return True
    except Exception as e:
        print(f"[WARN] PE cleanup error for {path}: {e}", file=sys.stderr)
        return False


def _is_vendor_internal(path_str: str) -> bool:
    norm = path_str.replace("\\", "/").lower()
    if "/_internal/" in norm:
        sub = norm.split("/_internal/", 1)[1]
    elif norm.startswith("_internal/"):
        sub = norm.split("_internal/", 1)[1]
    else:
        return False
    ext = os.path.splitext(norm)[1]
    if ext in _VENDOR_PATH_SKIP_EXT:
        return True
    return sub.startswith(_VENDOR_INTERNAL_PREFIXES)


def _scan_png_chunks(raw_bytes: bytes, label: str) -> list[str]:
    errors = []
    pos = raw_bytes.find(_PNG_SIG)
    while pos >= 0:
        p = pos + 8
        valid = True
        meta = []
        while p + 8 <= len(raw_bytes):
            ln = struct.unpack_from(">I", raw_bytes, p)[0]
            ct = raw_bytes[p + 4 : p + 8]
            if not all(65 <= b <= 122 for b in ct) or p + 12 + ln > len(raw_bytes):
                valid = False
                break
            tstr = ct.decode("ascii", "replace")
            if tstr in _PNG_META_CHUNKS:
                meta.append(tstr)
            p += 12 + ln
            if tstr == "IEND":
                break
        if valid and meta:
            errors.append(f"{label}: PNG metadata chunks present: {meta}")
        pos = raw_bytes.find(_PNG_SIG, pos + 1)
    return errors


def _scan_ico_bytes(raw_bytes: bytes, label: str) -> list[str]:
    errors = []
    if len(raw_bytes) < 6:
        return errors
    _r, itype, cnt = struct.unpack_from("<HHH", raw_bytes, 0)
    if itype != 1 or 6 + cnt * 16 > len(raw_bytes):
        return errors
    for idx in range(cnt):
        _w, _h, _c, _res, _pl, _bpp, sz, off = struct.unpack_from("<BBBBHHII", raw_bytes, 6 + idx * 16)
        if off + sz <= len(raw_bytes):
            sub = raw_bytes[off : off + sz]
            if sub.startswith(_PNG_SIG):
                errors.extend(_scan_png_chunks(sub, f"{label}#ico[{idx}]"))
    return errors


def _scan_webp_bytes(raw_bytes: bytes, label: str) -> list[str]:
    errors = []
    if len(raw_bytes) < 12 or raw_bytes[:4] != b"RIFF" or raw_bytes[8:12] != b"WEBP":
        return errors
    p = 12
    meta = []
    while p + 8 <= len(raw_bytes):
        cid = raw_bytes[p : p + 4].decode("ascii", "replace")
        ln = struct.unpack_from("<I", raw_bytes, p + 4)[0]
        if cid in ("EXIF", "XMP ", "ICCP"):
            meta.append(cid.strip())
        p += 8 + ln + (ln & 1)
    if meta:
        errors.append(f"{label}: WebP metadata chunks present: {meta}")
    return errors


def scan_bytes_for_leaks(raw_bytes: bytes, label_prefix: str, extra_markers=None, check_generic_paths: bool = True) -> list[str]:
    errors = []
    if check_generic_paths:
        for rx in (_WIN_USER_RX, _POSIX_HOME_RX):
            for m in rx.finditer(raw_bytes):
                user_part = m.group(1).decode("utf-8", errors="ignore").lower()
                if user_part not in _SAFE_UPSTREAM_PATH_USERS:
                    errors.append(f"{label_prefix}: matched user path ({user_part})")
    for pattern in _ALWAYS_BYTES_PATTERNS:
        if pattern.search(raw_bytes):
            errors.append(f"{label_prefix}: matched static leak pattern")
    for m in _collect_dynamic_markers(extra_markers=extra_markers):
        tok_rx = re.compile(rb"(?<![A-Za-z0-9_])" + re.escape(m.encode("utf-8")) + rb"(?![A-Za-z0-9_])", re.I)
        u16_rx = re.compile(re.escape(m.encode("utf-16-le")), re.I)
        if tok_rx.search(raw_bytes) or u16_rx.search(raw_bytes):
            errors.append(f"{label_prefix}: matched local identity marker")
    return errors


def _check_times(p: Path, epoch_sec: int, rel_label: str) -> list[str]:
    errs = []
    try:
        st = p.stat()
    except OSError as e:
        return [f"{rel_label}: stat error {e}"]
    if int(st.st_mtime) != epoch_sec:
        errs.append(f"{rel_label}: st_mtime={int(st.st_mtime)} != {epoch_sec}")
    bt = getattr(st, "st_birthtime", None)
    if bt is not None and int(bt) != epoch_sec:
        errs.append(f"{rel_label}: CreationTime(st_birthtime)={int(bt)} != {epoch_sec}")
    return errs


def verify_file(
    path: str,
    epoch_sec: int = EPOCH_1980,
    extra_markers=None,
    verify_times: bool = False,
) -> list[str]:
    errors = []
    p = Path(path)
    if not p.is_file():
        return errors

    for part in p.parts:
        if part.lower() in IGNORED_DIRS:
            return []

    if verify_times:
        errors.extend(_check_times(p, epoch_sec, str(path)))

    check_paths = not _is_vendor_internal(str(path))
    ext = p.suffix.lower()
    if ext == ".png":
        try:
            errors.extend(_scan_png_chunks(p.read_bytes(), str(path)))
        except Exception as e:
            errors.append(f"{path}: png read error: {e}")
    elif ext == ".ico":
        try:
            errors.extend(_scan_ico_bytes(p.read_bytes(), str(path)))
        except Exception as e:
            errors.append(f"{path}: ico read error: {e}")
    elif ext == ".webp":
        try:
            errors.extend(_scan_webp_bytes(p.read_bytes(), str(path)))
        except Exception as e:
            errors.append(f"{path}: webp read error: {e}")

    if ext not in SCAN_SKIP_EXT:
        try:
            raw_bytes = p.read_bytes()
            errors.extend(scan_bytes_for_leaks(raw_bytes, str(path), extra_markers=extra_markers, check_generic_paths=check_paths))
        except Exception:
            pass

    if ext == ".zip":
        try:
            with zipfile.ZipFile(path, "r") as z:
                if z.comment:
                    errors.append(f"{path}: non-empty archive comment")
                for info in z.infolist():
                    if info.date_time != ZIP_DT:
                        errors.append(f"{path}::{info.filename}: zip date={info.date_time} != {ZIP_DT}")
                    if info.extra:
                        errors.append(f"{path}::{info.filename}: non-empty zip extra bytes={len(info.extra)}")
                    if info.comment:
                        errors.append(f"{path}::{info.filename}: non-empty zip entry comment")
                    if not info.filename.endswith("/"):
                        try:
                            member_raw = z.read(info.filename)
                            mext = os.path.splitext(info.filename)[1].lower()
                            if mext == ".png":
                                errors.extend(_scan_png_chunks(member_raw, f"{path}::{info.filename}"))
                            elif mext == ".ico":
                                errors.extend(_scan_ico_bytes(member_raw, f"{path}::{info.filename}"))
                            elif mext == ".webp":
                                errors.extend(_scan_webp_bytes(member_raw, f"{path}::{info.filename}"))
                            if mext in SCAN_SKIP_EXT:
                                continue
                            member_check_paths = not _is_vendor_internal(info.filename)
                            errors.extend(
                                scan_bytes_for_leaks(
                                    member_raw,
                                    f"{path}::{info.filename}",
                                    extra_markers=extra_markers,
                                    check_generic_paths=member_check_paths,
                                )
                            )
                            if mext == ".zip" and member_raw[:4] == b"PK\x03\x04":
                                import io
                                with zipfile.ZipFile(io.BytesIO(member_raw), "r") as nz:
                                    for ni in nz.infolist():
                                        if ni.date_time != ZIP_DT:
                                            errors.append(f"{path}::{info.filename}::{ni.filename}: nested zip date={ni.date_time}")
                                        if ni.extra or ni.comment:
                                            errors.append(f"{path}::{info.filename}::{ni.filename}: nested zip extra/comment present")
                        except Exception as e:
                            errors.append(f"{path}::{info.filename}: member read error: {e}")
        except Exception as e:
            errors.append(f"{path}: zip read error: {e}")

    if ext == ".exe":
        if not pefile:
            errors.append(f"{path}: pefile not installed")
        else:
            try:
                raw = p.read_bytes()
                pe = pefile.PE(data=raw, fast_load=False)
                ts = pe.FILE_HEADER.TimeDateStamp
                if ts not in (0, epoch_sec):
                    errors.append(f"{path}: PE FILE_HEADER.TimeDateStamp {hex(ts)} != {hex(epoch_sec)}")
                sec = pe.OPTIONAL_HEADER.DATA_DIRECTORY[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_SECURITY"]]
                if check_paths and (sec.VirtualAddress != 0 or sec.Size != 0):
                    errors.append(f"{path}: unexpected SECURITY directory present")
                for dbg in getattr(pe, "DIRECTORY_ENTRY_DEBUG", []) or []:
                    if dbg.struct.TimeDateStamp not in (0, epoch_sec):
                        errors.append(f"{path}: PE DEBUG.TimeDateStamp {hex(dbg.struct.TimeDateStamp)} != {hex(epoch_sec)}")
                    pdb = getattr(getattr(dbg, "entry", None), "PdbFileName", b"")
                    if pdb and (b"\\" in pdb.rstrip(b"\x00") or b"/" in pdb.rstrip(b"\x00")):
                        errors.append(f"{path}: non-clean PDB path in debug dir")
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
                                if st.TimeDateStamp not in (0, epoch_sec, 0xFFFFFFFF):
                                    errors.append(f"{path}: {attr}.TimeDateStamp {hex(st.TimeDateStamp)}")
                for imp in getattr(pe, "DIRECTORY_ENTRY_IMPORT", []) or []:
                    st = getattr(imp, "struct", None)
                    if st is not None and st.TimeDateStamp not in (0, epoch_sec, 0xFFFFFFFF):
                        errors.append(f"{path}: IMPORT.TimeDateStamp {hex(st.TimeDateStamp)}")
                for node, st in _iter_rsrc_structs(getattr(pe, "DIRECTORY_ENTRY_RESOURCE", None)):
                    if st.TimeDateStamp not in (0, epoch_sec):
                        errors.append(f"{path}: .rsrc node TimeDateStamp {hex(st.TimeDateStamp)}")
                if hasattr(pe, "DIRECTORY_ENTRY_RESOURCE"):
                    for rt in pe.DIRECTORY_ENTRY_RESOURCE.entries:
                        if rt.id == 3:
                            for ne in getattr(rt.directory, "entries", []) or []:
                                for le in getattr(ne.directory, "entries", []) or []:
                                    ds = le.data.struct
                                    errors.extend(_scan_png_chunks(pe.get_data(ds.OffsetToData, ds.Size), f"{path}#RT_ICON"))
                if pe.OPTIONAL_HEADER.CheckSum != pe.generate_checksum():
                    errors.append(f"{path}: PE CheckSum mismatch")
                pe.close()
            except Exception as e:
                errors.append(f"{path}: PE parse error: {e}")

    return errors


def clean_target(target_path: str, epoch_sec: int = EPOCH_1980) -> int:
    target = Path(target_path)
    if not target.exists():
        print(f"Path not found: {target_path}", file=sys.stderr)
        return 0

    if target.is_file():
        sp = str(target)
        remove_ads_zone_identifier(sp)
        if target.suffix.lower() == ".exe":
            clean_pe_file(sp, epoch_sec)
        elif target.suffix.lower() == ".zip":
            clean_zip_file(sp)
        set_win_file_times(sp, epoch_sec)
        return 1

    all_files = []
    all_dirs = []
    for root, dirs, files in os.walk(target):
        dirs[:] = [d for d in dirs if d.lower() not in IGNORED_DIRS]
        all_dirs.append(Path(root))
        for fn in files:
            all_files.append(Path(root) / fn)

    cleaned_files = 0
    for f in all_files:
        sp = str(f)
        remove_ads_zone_identifier(sp)
        if f.suffix.lower() == ".exe":
            clean_pe_file(sp, epoch_sec)
        elif f.suffix.lower() == ".zip":
            clean_zip_file(sp)
        set_win_file_times(sp, epoch_sec)
        cleaned_files += 1

    for d in reversed(all_dirs):
        set_win_file_times(str(d), epoch_sec)

    return cleaned_files


def verify_target(target_path: str, epoch_sec: int = EPOCH_1980, verify_times: bool = False) -> list[str]:
    target = Path(target_path)
    if not target.exists():
        return [f"Path does not exist: {target_path}"]

    ignore = set(IGNORED_DIRS)
    if (target / ".git").exists():
        ignore.add("data")

    all_errors = []
    if target.is_file():
        return verify_file(str(target), epoch_sec, verify_times=verify_times)

    if verify_times:
        all_errors.extend(_check_times(target, epoch_sec, str(target)))

    for root, dirs, files in os.walk(target):
        dirs[:] = [d for d in dirs if d.lower() not in ignore]
        if verify_times:
            for d in dirs:
                all_errors.extend(_check_times(Path(root) / d, epoch_sec, str(Path(root) / d)))
        for fn in files:
            all_errors.extend(verify_file(str(Path(root) / fn), epoch_sec, verify_times=verify_times))
    return all_errors


def _find_real_python_exe() -> Path | None:
    candidates = [
        getattr(sys, "_base_executable", ""),
        str(Path(sys.base_prefix) / "python.exe"),
        sys.executable,
    ]
    for c in candidates:
        if not c:
            continue
        p = Path(c)
        try:
            if p.is_file() and p.stat().st_size > 4096:
                raw = p.read_bytes()
                if raw[:2] == b"MZ" and pefile:
                    pefile.PE(data=raw, fast_load=True).close()
                    return p
        except Exception:
            continue
    return None


def run_selftest() -> int:
    # 1. Byte leak negative control
    drv = "C:" + "\\"
    sample_dirty = (drv + "Users" + "\\sample_user\\Desktop ghp_" + ("A" * 36)).encode("utf-8")
    hits = scan_bytes_for_leaks(sample_dirty, "<selftest>", extra_markers=["sample_user"])
    if len(hits) < 3:
        print("SELFTEST FAILED: leak scanner did not catch synthetic sample", file=sys.stderr)
        return 1

    tmp_dir = tempfile.mkdtemp(prefix="pinion_clean_selftest_")
    try:
        # 2. Zip cleanup + extra/comment negative control
        zpath = os.path.join(tmp_dir, "sample.zip")
        with zipfile.ZipFile(zpath, "w") as z:
            z.comment = b"dirty archive comment"
            zi = zipfile.ZipInfo("ok.txt", (2025, 6, 1, 12, 0, 0))
            zi.extra = struct.pack("<HHBI", 0x5455, 5, 1, 1700000000)
            zi.comment = b"dirty entry comment"
            z.writestr(zi, b"clean payload")
        if not verify_file(zpath):
            print("SELFTEST FAILED: dirty zip passed verification", file=sys.stderr)
            return 1
        clean_zip_file(zpath)
        set_win_file_times(zpath, EPOCH_1980)
        errs = verify_file(zpath, verify_times=True)
        if errs:
            print(f"SELFTEST FAILED: zip cleanup check failed: {errs}", file=sys.stderr)
            return 1

        # 3. PNG/ICO/WebP metadata chunk negative controls
        dirty_webp = b"RIFF" + struct.pack("<I", 12 + 8) + b"WEBP" + b"EXIF" + struct.pack("<I", 4) + b"leak"
        webp_path = os.path.join(tmp_dir, "dirty.webp")
        Path(webp_path).write_bytes(dirty_webp)
        if not verify_file(webp_path):
            print("SELFTEST FAILED: dirty WebP passed verification", file=sys.stderr)
            return 1
        try:
            from PIL import Image, PngImagePlugin
            png_path = os.path.join(tmp_dir, "dirty.png")
            img = Image.new("RGBA", (8, 8), (1, 2, 3, 255))
            pi = PngImagePlugin.PngInfo()
            pi.add_text("Author", "leak")
            img.save(png_path, "PNG", pnginfo=pi)
            if not verify_file(png_path):
                print("SELFTEST FAILED: dirty PNG passed verification", file=sys.stderr)
                return 1
            png_raw = Path(png_path).read_bytes()
            ico_hdr = struct.pack("<HHH", 0, 1, 1) + struct.pack("<BBBBHHII", 8, 8, 0, 0, 1, 32, len(png_raw), 22)
            ico_path = os.path.join(tmp_dir, "dirty.ico")
            Path(ico_path).write_bytes(ico_hdr + png_raw)
            if not verify_file(ico_path):
                print("SELFTEST FAILED: dirty ICO passed verification", file=sys.stderr)
                return 1
        except ImportError:
            pass

        # 4. In-place overlay-preserving PE timestamp & recursive .rsrc negative/positive test
        base_pe = _find_real_python_exe()
        if base_pe and pefile:
            pe_path = os.path.join(tmp_dir, "overlay_test.exe")
            overlay = b"PYI_OVERLAY_SENTINEL_" + b"X" * 128
            raw = bytearray(base_pe.read_bytes()) + overlay
            pe = pefile.PE(data=bytes(raw), fast_load=False)
            fh_off = pe.FILE_HEADER.get_file_offset()
            sec_entry = pe.OPTIONAL_HEADER.DATA_DIRECTORY[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_SECURITY"]]
            sec_off = sec_entry.get_file_offset()
            rsrc_offs = [st.get_file_offset() for _n, st in _iter_rsrc_structs(getattr(pe, "DIRECTORY_ENTRY_RESOURCE", None))]
            pe.close()
            struct.pack_into("<II", raw, sec_off, 0, 0)
            struct.pack_into("<I", raw, fh_off + 4, 0x67777777)
            for ro in rsrc_offs:
                struct.pack_into("<I", raw, ro + 4, 0x67777777)
            with open(pe_path, "wb") as f:
                f.write(raw)
            if not verify_file(pe_path):
                print("SELFTEST FAILED: dirty PE passed verification", file=sys.stderr)
                return 1
            if not clean_pe_file(pe_path, EPOCH_1980):
                print("SELFTEST FAILED: clean_pe_file returned False", file=sys.stderr)
                return 1
            set_win_file_times(pe_path, EPOCH_1980)
            after = Path(pe_path).read_bytes()
            if len(after) != len(raw) or not after.endswith(overlay):
                print("SELFTEST FAILED: PE overlay corrupted!", file=sys.stderr)
                return 1
            pe_errs = verify_file(pe_path, EPOCH_1980, verify_times=True)
            if pe_errs:
                print(f"SELFTEST FAILED: cleaned PE verify errors: {pe_errs}", file=sys.stderr)
                return 1
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    print("METADATA_SELFTEST_OK")
    return 0


def main():
    parser = argparse.ArgumentParser(description="Pinion metadata cleaner & verifier")
    parser.add_argument("--verify", action="store_true", help="Verify paths for leaks and timestamps")
    parser.add_argument("--verify-times", action="store_true", help="Also verify filesystem mtime and Windows CreationTime == 1980-01-01")
    parser.add_argument("--selftest", action="store_true", help="Run negative-control self-test")
    parser.add_argument("action_or_target", nargs="*", help="[clean] <path>")
    args = parser.parse_args()

    if args.selftest:
        sys.exit(run_selftest())

    targets = [t for t in args.action_or_target if t != "clean"]
    if not targets:
        targets = ["."]

    if args.verify:
        all_errors = []
        for t in targets:
            all_errors.extend(verify_target(t, verify_times=args.verify_times))
        if all_errors:
            print("METADATA VERIFICATION FAILED:", file=sys.stderr)
            for err in all_errors[:40]:
                print(f"  - {err}", file=sys.stderr)
            sys.exit(1)
        print("METADATA_VERIFY_OK")
        sys.exit(0)
    else:
        for t in targets:
            count = clean_target(t)
            print(f"Cleaned {count} items in {t}")
            set_win_file_times(t, EPOCH_1980)
        print("METADATA_CLEAN_OK")
        sys.exit(0)


if __name__ == "__main__":
    main()
