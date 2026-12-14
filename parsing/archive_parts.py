"""
壓縮檔解開：.zip .7z .rar .tar（.gz/.bz2/.xz）與單檔 .gz/.bz2/.xz

安全：
  - 解開前先看清單：檔案數、解開後總大小、壓縮比超過上限就整份不解（壓縮炸彈）
  - 只解到指定資料夾內：檔名去掉 ..、絕對路徑；略過符號連結、裝置檔
  - 加密的壓縮檔不解（不嘗試密碼），標示「加密壓縮檔，未解析」
  - 7z 一律帶假密碼與逾時執行，加密檔不會卡在詢問密碼
相容：
  - zip 檔名沒標 UTF-8 時（台灣 Windows 壓縮常見 Big5），以 cp950（含造字區）重新解碼
  - 略過 __MACOSX/、.DS_Store、Thumbs.db、desktop.ini、Office 暫存檔 ~$*
"""
import bz2
import gzip
import lzma
import re
import shutil
import subprocess
import tarfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath


MAX_FILES = 200                    # 壓縮檔內最多處理的檔案數
MAX_TOTAL = 500 * 1024 * 1024      # 解開後總大小上限
MAX_RATIO = 200                    # 單檔壓縮比上限（> 1MB 的檔案才檢查）
SEVEN_Z = shutil.which("7z") or shutil.which("7za")
SEVEN_Z_TIMEOUT = 600

TAR_SUFFIXES = (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tbz", ".tar.xz", ".txz")
SINGLE_SUFFIXES = {".gz": gzip.open, ".bz2": bz2.open, ".xz": lzma.open}
_JUNK = re.compile(r"(^|/)(__MACOSX/|\.DS_Store$|Thumbs\.db$|desktop\.ini$|~\$[^/]*$|\._[^/]*$)", re.I)


@dataclass
class Entry:
    path: str                      # 壓縮檔內的相對路徑（已清理）
    size: int = 0
    file: Path | None = None       # 解出的檔案；None 表示沒解出（見 note）
    note: str = ""


@dataclass
class Archive:
    kind: str                      # zip / 7z / rar / tar / gz …
    entries: list[Entry] = field(default_factory=list)
    error: str = ""                # 整份無法處理的原因（加密、超過上限、損毀…）
    encrypted: bool = False        # 加密（不嘗試密碼）；pipeline 會回「檔案已加密，無法解析」
    skipped: int = 0               # 略過的系統檔數


class ArchiveError(Exception):
    pass


class EncryptedArchive(ArchiveError):
    def __init__(self):
        super().__init__("加密壓縮檔，未解析")


def archive_kind(name: str) -> str:
    n = name.lower()
    if n.endswith(TAR_SUFFIXES):
        return "tar"
    suf = Path(n).suffix
    if suf in SINGLE_SUFFIXES:
        return suf[1:]
    return suf[1:]


def safe_rel(name: str) -> str:
    """壓縮檔內路徑 → 安全的相對路徑（去掉 ..、開頭斜線、磁碟代號、控制字元）"""
    parts = []
    for p in PurePosixPath(name.replace("\\", "/")).parts:
        p = re.sub(r'[\x00-\x1f<>:"|?*]', "_", p).strip()
        if p in ("", ".", "..", "/") or re.fullmatch(r"[A-Za-z]:", p):
            continue
        parts.append(p)
    return "/".join(parts)


def _zip_name(info: zipfile.ZipInfo) -> str:
    """沒標 UTF-8（flag bit 11）的檔名，Python 以 cp437 解；還原位元組後試 UTF-8，再試 cp950"""
    if info.flag_bits & 0x800:
        return info.filename
    raw = info.filename.encode("cp437", "replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        from parsing.rtf_html import decode_cp950
        return decode_cp950(raw)


def _check_limits(items: list[tuple[str, int, int]]) -> None:
    """items：(路徑, 解開大小, 壓縮大小)"""
    if len(items) > MAX_FILES:
        raise ArchiveError(f"檔案數 {len(items)} 超過上限 {MAX_FILES}，未解壓")
    total = sum(s for _, s, _ in items)
    if total > MAX_TOTAL:
        raise ArchiveError(f"解開後約 {total / 2**20:,.0f}MB，超過上限 {MAX_TOTAL / 2**20:,.0f}MB，未解壓（疑似壓縮炸彈）")
    for name, size, packed in items:
        if size > 2**20 and packed and size / packed > MAX_RATIO:
            raise ArchiveError(f"「{name}」壓縮比 {size / packed:,.0f} 倍過高，未解壓（疑似壓縮炸彈）")


def _copy_limited(src, dst: Path, limit: int) -> int:
    """串流寫出並限制大小（清單上的大小可能造假）"""
    n = 0
    with open(dst, "wb") as out:
        while chunk := src.read(1 << 20):
            n += len(chunk)
            if n > limit:
                raise ArchiveError(f"實際解開大小超過上限 {limit / 2**20:,.0f}MB，已中止（疑似壓縮炸彈）")
            out.write(chunk)
    return n


def _add(arc: Archive, dest: Path, rel: str, size: int) -> Path | None:
    if _JUNK.search(rel):
        arc.skipped += 1
        return None
    target = (dest / rel).resolve()
    root = dest.resolve()
    if target == root or not target.is_relative_to(root):   # 不能寫死 "/"：Windows 路徑分隔是 "\"（2026-11-27）
        arc.entries.append(Entry(rel, size, None, "路徑不安全，略過"))
        return None
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


# ---------------------------------------------------------------- 各格式

def _extract_zip(path: Path, dest: Path, arc: Archive) -> None:
    with zipfile.ZipFile(path) as z:
        infos = [i for i in z.infolist() if not i.is_dir()]
        if any(i.flag_bits & 0x1 for i in infos):
            raise EncryptedArchive()
        _check_limits([(_zip_name(i), i.file_size, i.compress_size) for i in infos])
        budget = MAX_TOTAL
        for i in infos:
            rel = safe_rel(_zip_name(i))
            if (i.external_attr >> 16) & 0o170000 == 0o120000:  # 符號連結
                arc.entries.append(Entry(rel, i.file_size, None, "符號連結，略過"))
                continue
            target = _add(arc, dest, rel, i.file_size)
            if target is None:
                continue
            with z.open(i) as src:
                budget -= _copy_limited(src, target, budget)
            arc.entries.append(Entry(rel, i.file_size, target))


def _extract_tar(path: Path, dest: Path, arc: Archive) -> None:
    with tarfile.open(path) as t:
        members = t.getmembers()
        files = [m for m in members if m.isfile()]
        _check_limits([(m.name, m.size, 0) for m in files])
        for m in members:
            if m.isdir():
                continue
            rel = safe_rel(m.name)
            if not m.isfile():
                arc.entries.append(Entry(rel, 0, None, "連結或特殊檔，略過"))
                continue
            target = _add(arc, dest, rel, m.size)
            if target is None:
                continue
            with t.extractfile(m) as src:
                _copy_limited(src, target, MAX_TOTAL)
            arc.entries.append(Entry(rel, m.size, target))


def _extract_single(path: Path, dest: Path, arc: Archive) -> None:
    """單檔壓縮：報表.csv.gz → 報表.csv"""
    opener = SINGLE_SUFFIXES[path.suffix.lower()]
    rel = safe_rel(path.stem) or "unnamed"
    target = _add(arc, dest, rel, 0)
    if target is None:
        return
    with opener(path, "rb") as src:
        n = _copy_limited(src, target, MAX_TOTAL)
    arc.entries.append(Entry(rel, n, target))


def _seven_z(args: list[str]) -> subprocess.CompletedProcess:
    if not SEVEN_Z:
        raise ArchiveError("找不到 7z，無法解 .7z / .rar")
    # -p 帶假密碼：遇到加密不會停下來等輸入；stdin 關閉以防萬一
    from conversion.proc_util import ExternalTimeout, run_killable
    try:
        return run_killable([SEVEN_Z, *args, "-pNOPASSWORD", "-y", "-bd"], timeout=SEVEN_Z_TIMEOUT, name="7z", text=True)
    except ExternalTimeout as e:
        raise ArchiveError(str(e))


def _extract_7z(path: Path, dest: Path, arc: Archive) -> None:
    r = _seven_z(["l", "-slt", str(path)])
    out = r.stdout + r.stderr
    if r.returncode != 0:
        if re.search(r"Wrong password|encrypted|Can not open encrypted", out, re.I):
            raise EncryptedArchive()
        raise ArchiveError(f"無法開啟壓縮檔（7z：{out.strip().splitlines()[-1][:120] if out.strip() else r.returncode}）")
    items, cur = [], {}
    for line in out.split("\n----------\n", 1)[-1].splitlines() + [""]:
        if not line.strip():
            if cur.get("Path") and cur.get("Folder") != "+":
                items.append(cur)
            cur = {}
            continue
        k, _, v = line.partition(" = ")
        cur[k.strip()] = v.strip()
    if any(i.get("Encrypted") == "+" for i in items):
        raise EncryptedArchive()
    _check_limits([(i["Path"], int(i.get("Size") or 0), int(i.get("Packed Size") or 0)) for i in items])
    raw = dest.parent / (dest.name + "_7z")
    raw.mkdir(parents=True, exist_ok=True)
    r = _seven_z(["x", str(path), f"-o{raw}"])
    if r.returncode not in (0, 1):  # 1 = 警告（部分檔案有問題）
        raise ArchiveError(f"解壓失敗（7z 回傳 {r.returncode}）")
    for f in sorted(raw.rglob("*")):
        if f.is_symlink():
            arc.entries.append(Entry(safe_rel(str(f.relative_to(raw))), 0, None, "符號連結，略過"))
            continue
        if not f.is_file():
            continue
        rel = safe_rel(str(f.relative_to(raw)))
        target = _add(arc, dest, rel, f.stat().st_size)
        if target is None:
            continue
        shutil.move(str(f), target)
        arc.entries.append(Entry(rel, target.stat().st_size, target))
    shutil.rmtree(raw, ignore_errors=True)


def extract(path: Path, dest: Path) -> Archive:
    """解到 dest；整份無法處理時 Archive.error 有原因（不拋例外）"""
    kind = archive_kind(path.name)
    arc = Archive(kind=kind)
    dest.mkdir(parents=True, exist_ok=True)
    try:
        if kind == "zip":
            _extract_zip(path, dest, arc)
        elif kind == "tar":
            _extract_tar(path, dest, arc)
        elif kind in ("gz", "bz2", "xz"):
            _extract_single(path, dest, arc)
        elif kind in ("7z", "rar"):
            _extract_7z(path, dest, arc)
        else:
            raise ArchiveError(f"不支援的壓縮格式：{path.suffix}")
    except ArchiveError as e:
        arc.error = str(e)
        arc.encrypted = isinstance(e, EncryptedArchive)
    except (zipfile.BadZipFile, tarfile.TarError, OSError, EOFError, lzma.LZMAError) as e:
        arc.error = f"壓縮檔損毀或格式不符（{type(e).__name__}）"
    except NotImplementedError:  # zipfile 不支援的壓縮方式（如 deflate64）→ 改用 7z
        shutil.rmtree(dest, ignore_errors=True)
        dest.mkdir(parents=True, exist_ok=True)
        arc = Archive(kind=kind)
        try:
            _extract_7z(path, dest, arc)
        except ArchiveError as e:
            arc.error = str(e)
            arc.encrypted = isinstance(e, EncryptedArchive)
    arc.entries.sort(key=lambda e: e.path)
    return arc
