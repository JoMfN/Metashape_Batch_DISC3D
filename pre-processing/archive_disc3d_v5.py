#!/usr/bin/env python3
# Filename: archive_disc3d_v5.py
"""
DISC3D archiver, v5.

Copies each scan's outputs into one uniformly named, self-describing folder and
can be stopped and re-run at any point without creating duplicates.

Layout written under ARCHIVE_BASE:

  <dt>__<uid>__<species>__DISC3D/
      <dt>__<uid>__<species>__manifest.json        per-sample record: metadata, files, md5s
      <dt>__<uid>__<species>__ScanInformation__scaninfo.pdf
      <dt>__<uid>__<species>__CamPos__campos.txt
      <dt>__<uid>__<species>__<stem>__cameras.xml
      <dt>__<uid>__<species>__<stem>__label.jpg
      <uid>__edof/...                                original names
      <uid>__model/...                               .obj .mtl textures .ply .stl .psx (+ .files/),
                                                     original names so internal links still resolve
  _archive_index/
      ledger.jsonl             append-only event log, fsync'd after every event
      metadata_extracted.csv   one row per source scan, rebuilt from the manifests
      scan_status.csv          every discovered scan: archived or not, and why
      runs/<run_id>_inventory.json

Re-running: a file whose md5 equals the one already at its archive path is not
copied again. A file whose name matches but whose content differs is kept next to
it as <name>__<md5[:8]><ext>, so both versions survive.

The scans and the source-folder naming are the DISC3D scan operators' work; this
script only reorganises byte-identical copies. The manifest-plus-checksums idea is
BagIt's (Library of Congress & California Digital Library, RFC 8493); checking
size + mtime before hashing is rsync's quick check (Tridgell & Mackerras).

Usage (Windows, from any folder):
  python archive_disc3d_v5.py --dry-run --limit 5     # read-only rehearsal on 5 scans
  python archive_disc3d_v5.py --limit 5               # archive 5 scans
  python archive_disc3d_v5.py                         # everything; safe to re-run after a crash
  python archive_disc3d_v5.py --rebuild-index         # only regenerate the CSVs from the manifests
  python archive_disc3d_v5.py --rehash                # fixity audit: re-hash instead of trusting size+mtime
"""
import argparse
import csv
import hashlib
import json
import logging
import os
import re
import sys
import traceback
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

try:
    from pypdf import PdfReader          # maintained successor of PyPDF2
except ImportError:                      # older installs
    from PyPDF2 import PdfReader

logging.getLogger("pypdf").setLevel(logging.ERROR)
logging.getLogger("PyPDF2").setLevel(logging.ERROR)

# --- CONFIGURATION (each one can also be set on the command line) -------------
SCAN_ROOT = Path("Z:\\")                 # v4 had Path("Z:"), which is the current directory on Z:, not its root
ARCHIVE_BASE = Path(r"Z:\DISC3D_Archived_NewStructure")
INDEX_DIRNAME = "_archive_index"

# "subfolder": .obj/.mtl/.ply/.stl/.psx and the textures they reference keep their
#              original names in <uid>__model/, so obj -> mtl -> texture links resolve.
# "prefixed":  v4 naming (<prefix><stem>__model.<ext>); links inside the files break.
MODEL_LAYOUT = "subfolder"
# A Metashape .psx keeps its data in a sibling <name>.files/ folder and cannot be
# opened without it. It can be large: the dry run reports the bytes per role first.
INCLUDE_METASHAPE_FILES = True

MODEL_EXTS = {".obj", ".mtl", ".ply", ".stl", ".psx"}
LABEL_EXTS = {".jpg", ".jpeg", ".png", ".tif", ".tiff"}
MAX_PARENT_LEVELS = 6
PRUNE_DIRS = {"edof", "$recycle.bin", "system volume information"}   # never hold a ScanInformation.pdf
CHUNK = 4 * 1024 * 1024
CHECKPOINT_EVERY = 200                   # write the manifest every N files inside a scan
WINDOWS_PATH_WARN = 250
MANIFEST_SCHEMA = "disc3d-archive-manifest/1"
PARTIAL = ".partial"


# --- small helpers -------------------------------------------------------------
def utcnow():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def norm(p):
    """Comparable form of a path (case-insensitive on Windows), without resolving drives to UNC."""
    return os.path.normcase(os.path.abspath(str(p)))


def _md5():
    try:
        return hashlib.md5(usedforsecurity=False)
    except TypeError:                    # Python < 3.9
        return hashlib.md5()


def md5_file(path):
    h = _md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def copy_with_md5(src, dst, verify=False):
    """Read src once: hash it while writing dst.partial, fsync, keep timestamps, then rename.

    The rename is atomic on the same volume, so a file under its final name is
    always complete; a crash leaves only a *.partial, removed on the next run.
    """
    tmp = dst.with_name(dst.name + PARTIAL)
    h = _md5()
    with open(src, "rb") as fi, open(tmp, "wb") as fo:
        for chunk in iter(lambda: fi.read(CHUNK), b""):
            h.update(chunk)
            fo.write(chunk)
        fo.flush()
        os.fsync(fo.fileno())
    try:
        os.utime(tmp, ns=(os.stat(src).st_atime_ns, os.stat(src).st_mtime_ns))
    except OSError:
        pass
    digest = h.hexdigest()
    if verify and md5_file(tmp) != digest:
        tmp.unlink()
        raise OSError(f"read-back md5 mismatch for {dst.name}")
    os.replace(tmp, dst)
    return digest


def write_json_atomic(path, obj):
    tmp = path.with_name(path.name + PARTIAL)
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def safe_token(s):
    """Make a string safe as part of a Windows file name."""
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", (s or "").strip())
    return s.replace(" ", "_").strip("._")


def normalize_species(s):
    s = safe_token(s)
    return s or "Unknown_Species"


class Ledger:
    """Append-only JSON-lines log. Each line is flushed to disk before the next step,
    so after a crash it still tells which scans finished."""

    def __init__(self, path, run_id, enabled):
        self.path, self.run_id, self.enabled = path, run_id, enabled

    def log(self, event, **fields):
        if not self.enabled:
            return
        rec = {"ts": utcnow(), "run": self.run_id, "event": event, **fields}
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())


# --- reading ScanInformation.pdf -------------------------------------------------
# Patterns without (?s) stay on one line. v4 applied re.DOTALL to every pattern,
# so "Lens: (.+)" captured the whole rest of the PDF text.
FIELD_PATTERNS = {
    "camera_name": r"Name:\s*(\S+)",
    "pixel_pitch_um": r"Pixel Pitch \[um\]:\s*([\d.]+)",
    "size_px_height": r"Height \[px\]:\s*(\d+)",
    "size_px_width": r"Width \[px\]:\s*(\d+)",
    "lens": r"Lens:[ \t]*([^\r\n]+)",
    "f_number": r"F-Number:\s*([\d.]+)",
    "depth_of_field_mm": r"Depth of Field \[mm\]:\s*([\d.]+)",
    "magnification": r"Magnification:\s*([\d.]+)",
    "working_distance_mm": r"Working Distance \[mm\]:\s*([\d.]+)",
    "camera_constant_mm": r"Camera Constant \[mm\]:\s*([\d.]+)",
    "camera_constant_per_f_px": r"Camera Constant/f \[px\]:\s*([\d.]+)",
    "object_pixel_pitch_um": r"Object Pixel Pitch \[um\]:\s*([\d.]+)",
    "field_size_height_mm": r"(?s)Field Size.*?Height \[mm\]:\s*([\d.]+)",
    "field_size_width_mm": r"(?s)Field Size.*?Width \[mm\]:\s*([\d.]+)",
    "num_stack_images": r"Num Stack Images:\s*(\d+)",
    "range_mm": r"Range \[mm\]:\s*([\d.]+)",
    "step_size": r"Step Size:\s*(\w+)",
    "velocity_mm_s": r"Velocity \[mm/s\]:\s*([\d.]+)",
    "backlight_percent": r"Backlight \[%\]:\s*(\d+)",
    "exposure_time_ms": r"Exposure Time \[ms\]:\s*([\d.]+)",
    "frontlight_percent": r"Frontlight \[%\]:\s*(\d+)",
    "gain_db": r"Gain \[dB\]:\s*(\d+)",
    "image_enhancement": r"Image Enhancement:\s*(\w+)",
    "pose_programs": r"(?s)Pose Programms:\s*(.+?)\s*Δ =",
    "azimuth_release_time_s": r"Azimuth Release Time \[s\]:\s*([\d.]+)",
    "elevation_release_time_s": r"Elevation Release Time \[s\]:\s*([\d.]+)",
    "estimated_scan_time_min": r"Estimated Scan Time \[min\]:\s*([\d.]+)",
    "num_images": r"Num Images:\s*(\d+)",
    "required_memory_gb": r"Required Memory \[GB\]:\s*([\d.]+)",
    "end_time": r"End Time:\s*(\d{2}:\d{2}:\d{2})",
    "duration_min": r"Duration \[min\]:\s*([\d.]+)",
}
NUMERIC_FIELDS = {k for k, p in FIELD_PATTERNS.items() if p.endswith((r"([\d.]+)", r"(\d+)"))}

# English and German abbreviations: v4 mapped anything unknown (Mär, Mai, Okt, Dez) to January.
MONTHS = {"jan": 1, "feb": 2, "mar": 3, "mär": 3, "mae": 3, "mrz": 3, "apr": 4, "may": 5, "mai": 5,
          "jun": 6, "jul": 7, "aug": 8, "sep": 9, "oct": 10, "okt": 10, "nov": 11, "dec": 12, "dez": 12}


def parse_datetime(text):
    t = re.search(r"Start Time:\s*(\d{1,2}):(\d{2}):(\d{2})", text)
    if not t:
        return None
    hh, mi, ss = int(t.group(1)), t.group(2), t.group(3)
    m = re.search(r"Date:\s*\w+\.?,?\s+([^\W\d_]{3,})\.?\s+(\d{1,2})\.?,?\s+(\d{4})", text)  # Mon Nov 2 2026
    if m:
        month = MONTHS.get(m.group(1)[:3].lower())
        if not month:
            return None
        y, mo, d = int(m.group(3)), month, int(m.group(2))
    else:
        m = re.search(r"Date:\s*(\d{1,2})\.(\d{1,2})\.(\d{4})", text)                       # 02.11.2026
        if m:
            d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        else:
            m = re.search(r"Date:\s*(\d{4})-(\d{2})-(\d{2})", text)                          # 2026-11-02
            if not m:
                return None
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if not (1 <= mo <= 12 and 1 <= d <= 31):
        return None
    return f"{y:04d}{mo:02d}{d:02d}T{hh:02d}{mi}{ss}"


def to_number(v):
    try:
        return int(v)
    except ValueError:
        try:
            return float(v)
        except ValueError:
            return v


def parse_scan_pdf(pdf_path):
    """Returns (fields, error). Fields hold numbers where the value is numeric."""
    try:
        reader = PdfReader(str(pdf_path))
        text = "\n".join(t for t in (p.extract_text() or "" for p in reader.pages) if t)
    except Exception as e:
        return {}, f"pdf unreadable: {type(e).__name__}: {e}"
    if not text.strip():
        return {}, "pdf has no extractable text"
    fields = {}
    for key, pat in FIELD_PATTERNS.items():
        m = re.search(pat, text)
        if m:
            val = " ".join(m.group(1).split())
            fields[key] = to_number(val) if key in NUMERIC_FIELDS else val
    dt = parse_datetime(text)
    if dt:
        fields["datetime"] = dt
    return fields, None


# --- UID and species from the operator's folder names ---------------------------
def parse_uid_species_from_folder_name(folder_name):
    """Returns (uid, species, rule) or (None, None, None)."""
    name = (folder_name or "").strip()
    if not name:
        return None, None, None
    parts = name.split("__")                                  # 0331f1__Euglossa_variabilis__02.11.2026
    if len(parts) >= 2 and re.fullmatch(r"[A-Za-z0-9]+", parts[0].strip()) and parts[1].strip():
        return parts[0].strip(), normalize_species(parts[1]), "double_underscore"
    parts = name.split("_")                                   # ab12cd_Apis_mellifera_05.12.2026
    if (len(parts) >= 3 and re.fullmatch(r"[A-Za-z0-9]+", parts[0].strip())
            and parts[1].strip() and not re.fullmatch(r"\d{2}\.\d{2}\.\d{2,4}", parts[1])):
        species = parts[1]
        # binomial name: capitalised genus + lower-case epithet (v4 kept only the genus)
        if re.fullmatch(r"[a-z][a-z\-]*\.?", parts[2]):
            species = f"{parts[1]}_{parts[2]}"
        return parts[0].strip(), normalize_species(species), "single_underscore"
    return None, None, None


def find_uid_species(source_dir, scan_root):
    """Walk up from the scan folder (never above scan_root) to the first folder name that parses."""
    root = norm(scan_root)
    cur = source_dir
    for level in range(MAX_PARENT_LEVELS):
        uid, species, rule = parse_uid_species_from_folder_name(cur.name)
        if uid:
            return {"uid": uid, "species": species, "uid_rule": rule,
                    "uid_folder": str(cur), "uid_levels_up": level}
        if norm(cur) == root or cur.parent == cur:
            break
        cur = cur.parent
    return {"uid": None, "species": None, "uid_rule": None, "uid_folder": None, "uid_levels_up": None}


# --- which source files go into the archive, and under which name ---------------
def texture_refs(path):
    """File names a .mtl (map_*, bump, norm, disp, decal) or .ply header (TextureFile) points to."""
    refs = []
    try:
        if path.suffix.lower() == ".mtl":
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                tok = line.strip().split()
                if len(tok) >= 2 and (tok[0].lower().startswith("map_")
                                      or tok[0].lower() in {"bump", "norm", "disp", "decal", "refl"}):
                    refs.append(tok[-1])
        elif path.suffix.lower() == ".ply":
            with open(path, "rb") as f:
                for _ in range(200):                 # the header is ASCII, the body may be binary
                    raw = f.readline()
                    if not raw:
                        break
                    line = raw.decode("ascii", errors="replace").strip()
                    if line.startswith("comment TextureFile"):
                        refs.append(line.split(None, 2)[2])
                    if line == "end_header":
                        break
    except OSError:
        pass
    return refs


def collect_items(source_dir, pdf_path, uid, prefix, opts):
    """Returns (items, warnings, not_archived). Each item: dict(src, rel, role)."""
    items, warnings, taken = [], [], set()

    def add(src, rel, role):
        if norm(src) not in taken:
            taken.add(norm(src))
            items.append({"src": src, "rel": rel, "role": role})

    def prefixed(src, role):
        safe_stem = re.sub(r"[^\w\-]", "_", src.stem)
        return f"{prefix}{safe_stem}__{role}{src.suffix.lower()}"

    def add_tree(top, rel_top, role):
        for p in sorted(top.rglob("*")):
            if p.is_file():
                add(p, f"{rel_top}/{p.relative_to(top).as_posix()}", role)

    model_dir = f"{uid}__model"
    add(pdf_path, prefixed(pdf_path, "scaninfo"), "scaninfo")

    entries = sorted(source_dir.iterdir(), key=lambda p: p.name.lower())
    files = [p for p in entries if p.is_file()]
    refs = []
    for f in files:
        ext, low = f.suffix.lower(), f.name.lower()
        if low == "campos.txt":
            add(f, prefixed(f, "campos"), "campos")
        elif ext == ".xml":
            add(f, prefixed(f, "cameras" if ("calibrated" in low or "camera" in low) else "model"),
                "cameras" if ("calibrated" in low or "camera" in low) else "model")
        elif ext in MODEL_EXTS:
            rel = f"{model_dir}/{f.name}" if opts.model_layout == "subfolder" else prefixed(f, "model")
            add(f, rel, "model")
            refs += texture_refs(f)
            if ext == ".psx":
                companion = f.with_suffix(".files")
                if companion.is_dir():
                    if opts.metashape_files:
                        add_tree(companion, f"{model_dir}/{companion.name}", "metashape_project")
                    else:
                        warnings.append(f"{f.name} archived without {companion.name}/ (project not openable)")
        elif ext in LABEL_EXTS and "label" in low:
            add(f, prefixed(f, "label"), "label")

    for ref in dict.fromkeys(refs):
        t = source_dir / ref
        if t.is_file():
            if opts.model_layout == "subfolder":
                add(t, f"{model_dir}/{Path(ref).as_posix()}", "texture")
            else:
                add(t, prefixed(t, "texture"), "texture")
                warnings.append(f"texture {t.name} renamed; references inside .mtl/.ply no longer match")
        else:
            warnings.append(f"referenced texture not found: {ref}")

    edof = source_dir / "edof"
    if edof.is_dir():
        add_tree(edof, f"{uid}__edof", "edof")

    # what stays behind is knowledge too
    not_archived = []
    for e in entries:
        if e.is_file() and norm(e) not in taken:
            not_archived.append({"name": e.name, "size": e.stat().st_size})
        elif e.is_dir() and e.name.lower() != "edof" and not any(
                norm(i["src"]).startswith(norm(e) + os.sep) for i in items):
            not_archived.append({"name": e.name + "/", "size": None})
    return items, warnings, not_archived


# --- the hash-checked copy of one file -------------------------------------------
def dest_of(archive_dir, rel):
    return archive_dir.joinpath(*rel.split("/"))


def conflict_rels(rel, md5):
    """rel, then <stem>__<md5[:8]><ext>, then ..._2, _3: deterministic, so a re-run finds them again."""
    yield rel
    head, _, name = rel.rpartition("/")
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    base = f"{stem}__{md5[:8]}"
    for n in range(1, 100):
        cand = f"{base}{'' if n == 1 else f'_{n}'}{'.' + ext if ext else ''}"
        yield f"{head}/{cand}" if head else cand


def register(man, rel, src, st, md5, dest, role):
    now = utcnow()
    files = man["files"]
    ds = dest.stat()
    f = files.get(rel)
    if f is None:
        f = files[rel] = {"role": role, "first_archived_utc": now, "source_paths": []}
    f.update(md5=md5, md5_8=md5[:8], size=ds.st_size, dest_mtime_ns=ds.st_mtime_ns, last_checked_utc=now)
    if str(src) not in f["source_paths"]:
        f["source_paths"].append(str(src))
    man["source_cache"][str(src)] = {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "md5": md5, "rel": rel}


def archived_md5(dest, rel, man, opts):
    f = man["files"].get(rel)
    if f and not opts.rehash:
        ds = dest.stat()
        if f.get("size") == ds.st_size and f.get("dest_mtime_ns") == ds.st_mtime_ns:
            return f["md5"]
    return md5_file(dest)


def archive_item(item, archive_dir, man, opts):
    """Returns (action, rel_used, bytes_copied)."""
    src, rel, role = item["src"], item["rel"], item["role"]
    st = src.stat()
    cache = man["source_cache"].get(str(src))
    unchanged = bool(cache and cache["size"] == st.st_size and cache["mtime_ns"] == st.st_mtime_ns)

    # 1. quick check: source unchanged since last run and its archived copy still has the recorded size
    if unchanged and not opts.rehash:
        f = man["files"].get(cache["rel"])
        d = dest_of(archive_dir, cache["rel"])
        if f and f.get("md5") == cache["md5"] and d.is_file() and d.stat().st_size == f["size"]:
            return "skipped_unchanged", cache["rel"], 0

    # 2. nothing under that name yet: copy (hashing on the way)
    dest = dest_of(archive_dir, rel)
    if opts.dry_run and not dest.exists():
        # remember planned copies, so a second identical source is reported as a skip
        planned = opts.planned.get((str(archive_dir), rel))
        if planned is None:
            opts.planned[(str(archive_dir), rel)] = src
            return "would_copy", rel, st.st_size
        if planned != src and md5_file(planned) == md5_file(src):
            return "skipped_identical", rel, 0
        return "would_copy_conflict", rel, st.st_size
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        register(man, rel, src, st, copy_with_md5(src, dest, opts.verify), dest, role)
        return "copied", rel, st.st_size

    # 3. something is there: same md5 -> skip; different -> keep both, new one as <name>__<md5_8>
    src_md5 = cache["md5"] if (unchanged and not opts.rehash) else md5_file(src)
    for cand in conflict_rels(rel, src_md5):
        d = dest_of(archive_dir, cand)
        if not d.exists():
            if opts.dry_run:
                return "would_copy_conflict", cand, st.st_size
            register(man, cand, src, st, copy_with_md5(src, d, opts.verify), d, role)
            return "copied_conflict", cand, st.st_size
        current = archived_md5(d, cand, man, opts)
        if current == src_md5:
            if not opts.dry_run:
                register(man, cand, src, st, src_md5, d, role)
            return "skipped_identical", cand, 0
        recorded = man["files"].get(cand, {}).get("md5")
        if recorded == src_md5 and current != recorded:
            # the archived copy no longer matches what was written (bit rot, tampering): restore it
            if opts.dry_run:
                return "would_repair", cand, st.st_size
            register(man, cand, src, st, copy_with_md5(src, d, opts.verify), d, role)
            return "repaired", cand, st.st_size
    raise OSError(f"too many differing versions of {rel}")


# --- one scan ---------------------------------------------------------------------
def new_manifest(folder, uid, species, dt):
    return {"schema": MANIFEST_SCHEMA, "archive_folder": folder, "uid": uid, "species": species,
            "datetime": dt, "status": "in_progress", "created_utc": utcnow(), "updated_utc": utcnow(),
            "sources": {}, "files": {}, "source_cache": {}}


def load_manifest(path, warnings, dry_run):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        if dry_run:
            warnings.append(f"previous manifest unreadable ({e}); a real run would set it aside")
            return None
        keep = path.with_name(path.name + f".unreadable-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}")
        os.replace(path, keep)
        warnings.append(f"previous manifest unreadable ({e}); kept as {keep.name}, rebuilt by hashing")
        return None


def overall_status(man):
    states = {s.get("status") for s in man["sources"].values()}
    for s in ("in_progress", "complete_with_errors"):
        if s in states:
            return s
    return "complete" if states else "in_progress"


def process_scan(pdf_path, opts, ledger, run_id, totals, plan_rows):
    source_dir = pdf_path.parent
    src_key = str(source_dir)
    ledger.log("scan_start", source_dir=src_key)

    meta, pdf_error = parse_scan_pdf(pdf_path)
    pdf_md5 = md5_file(pdf_path)
    ident = find_uid_species(source_dir, opts.scan_root)
    uid = ident["uid"] or "Unknown_UID"
    species = ident["species"] or "Unknown_Species"
    # unknown date: the PDF's own md5 keeps different scans apart (v4 merged them into one folder)
    dt = meta.get("datetime") or f"Unknown_Date-{pdf_md5[:8]}"
    folder = f"{dt}__{uid}__{species}__DISC3D"
    prefix = f"{dt}__{uid}__{species}__"
    archive_dir = opts.archive_base / folder
    manifest_path = archive_dir / f"{prefix}manifest.json"

    items, warnings, not_archived = collect_items(source_dir, pdf_path, uid, prefix, opts)
    if ident["uid_levels_up"] and ident["uid_levels_up"] >= 2:
        warnings.append(f"uid/species taken from a folder {ident['uid_levels_up']} levels up: {ident['uid_folder']}")
    if not ident["uid"]:
        warnings.append("no uid/species found in the folder names")
    for it in items:
        if len(str(dest_of(archive_dir, it["rel"]))) > WINDOWS_PATH_WARN:
            warnings.append(f"path over {WINDOWS_PATH_WARN} chars (Windows limit risk): {it['rel']}")
            break

    man = (load_manifest(manifest_path, warnings, opts.dry_run) if manifest_path.exists() else None) \
        or new_manifest(folder, uid, species, dt)
    entry = man["sources"].setdefault(src_key, {})
    entry.update(status="in_progress", run_id=run_id, started_utc=utcnow(), pdf_md5=pdf_md5)
    man["status"] = overall_status(man)

    if not opts.dry_run:
        archive_dir.mkdir(parents=True, exist_ok=True)
        for p in archive_dir.rglob("*" + PARTIAL):        # leftovers of an interrupted copy
            p.unlink()
        write_json_atomic(manifest_path, man)

    counts, errors, n_bytes, n_ok = Counter(), [], 0, 0
    if pdf_error:
        errors.append(pdf_error)
    for i, it in enumerate(items, 1):
        try:
            action, rel_used, copied = archive_item(it, archive_dir, man, opts)
        except OSError as e:
            errors.append(f"{it['rel']}: {type(e).__name__}: {e}")
            counts["error"] += 1
            continue
        counts[action] += 1
        n_ok += 1
        size = it["src"].stat().st_size
        n_bytes += size
        totals[(action, it["role"])][0] += 1
        totals[(action, it["role"])][1] += size
        if opts.dry_run:
            plan_rows.append({"source": str(it["src"]), "archive": f"{folder}/{rel_used}",
                              "role": it["role"], "action": action, "bytes": size})
        if not opts.dry_run and i % CHECKPOINT_EVERY == 0:
            write_json_atomic(manifest_path, man)

    status = "complete" if not errors else "complete_with_errors"
    record = {
        "source_folder": source_dir.name, "uid": uid, "species": species, "datetime": dt,
        "status": status, "error": " | ".join(errors),
        **{k: v for k, v in meta.items() if k != "datetime"},
        "source_dir": src_key, "uid_rule": ident["uid_rule"], "uid_folder": ident["uid_folder"],
        "pdf_md5": pdf_md5, "n_files": n_ok, "bytes": n_bytes,
        "warnings": " | ".join(warnings), "target_path": str(archive_dir),
    }
    entry.update(status=status, finished_utc=utcnow(), counts=dict(counts), record=record,
                 warnings=warnings, errors=errors, not_archived=not_archived)
    man["status"] = overall_status(man)
    man["updated_utc"] = utcnow()
    if not opts.dry_run:
        write_json_atomic(manifest_path, man)
    ledger.log("scan_done", source_dir=src_key, archive_folder=folder, status=status,
               counts=dict(counts), errors=errors)
    return folder, status, counts


# --- discovery and index ------------------------------------------------------------
def discover(scan_root, archive_base):
    skip = norm(archive_base)
    found, problems = [], []
    for dirpath, dirnames, filenames in os.walk(scan_root, onerror=lambda e: problems.append(str(e))):
        dirnames[:] = sorted(
            (d for d in dirnames
             if d.lower() not in PRUNE_DIRS and not d.lower().endswith(".files")
             and norm(os.path.join(dirpath, d)) != skip),
            key=str.lower)
        for f in filenames:
            if f.lower() == "scaninformation.pdf":
                found.append(Path(dirpath) / f)
    return sorted(found, key=lambda p: str(p).lower()), problems


def write_csv(path, rows, preferred):
    keys = set().union(*(r.keys() for r in rows)) if rows else set(preferred)
    head = [k for k in preferred if k in keys]
    fieldnames = head + sorted(k for k in keys if k not in head)
    tmp = path.with_name(path.name + PARTIAL)
    with open(tmp, "w", encoding="utf-8-sig", newline="") as f:   # BOM so Excel reads UTF-8
        w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp, path)


def rebuild_index(archive_base, inventory_path=None):
    """metadata_extracted.csv from the manifests; scan_status.csv = inventory vs manifests vs ledger."""
    index_dir = archive_base / INDEX_DIRNAME
    index_dir.mkdir(parents=True, exist_ok=True)
    rows, by_source = [], {}
    for mpath in sorted(archive_base.glob("*/*__manifest.json")):
        try:
            man = json.loads(mpath.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            print(f"  ! unreadable manifest {mpath}: {e}")
            continue
        for src, s in man.get("sources", {}).items():
            row = dict(s.get("record") or {"source_folder": Path(src).name, "source_dir": src})
            row["status"] = s.get("status")
            rows.append(row)
            by_source[norm(src)] = (s.get("status"), man["archive_folder"])
    write_csv(index_dir / "metadata_extracted.csv", rows,
              ["source_folder", "uid", "species", "datetime", "status", "error"])

    if inventory_path is None:
        runs = sorted((index_dir / "runs").glob("*_inventory.json"))
        inventory_path = runs[-1] if runs else None
    if inventory_path and inventory_path.exists():
        inv = json.loads(inventory_path.read_text(encoding="utf-8"))
        last_error = {}
        ledger_path = index_dir / "ledger.jsonl"
        if ledger_path.exists():
            for line in ledger_path.read_text(encoding="utf-8").splitlines():
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue                               # a torn last line after a hard crash
                if ev.get("event") == "scan_failed":
                    last_error[norm(ev["source_dir"])] = ev.get("error", "")
                elif ev.get("event") == "scan_done":
                    last_error.pop(norm(ev["source_dir"]), None)
        status_rows = []
        for src in inv["source_dirs"]:
            status, folder = by_source.get(norm(src), (None, ""))
            if status is None:
                status = "failed" if norm(src) in last_error else "not_archived"
            status_rows.append({"source_dir": src, "status": status, "archive_folder": folder,
                                "last_error": last_error.get(norm(src), "")})
        write_csv(index_dir / "scan_status.csv", status_rows,
                  ["source_dir", "status", "archive_folder", "last_error"])
        return rows, status_rows
    return rows, []


# --- main -------------------------------------------------------------------------
def human(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def main(argv=None):
    ap = argparse.ArgumentParser(description="Archive DISC3D scans into a uniform, self-describing structure.")
    ap.add_argument("--scan-root", type=Path, default=SCAN_ROOT)
    ap.add_argument("--archive-base", type=Path, default=ARCHIVE_BASE)
    ap.add_argument("--dry-run", action="store_true",
                    help="read only: write nothing to the archive, save a plan CSV in the current folder")
    ap.add_argument("--limit", type=int, help="process only the first N discovered scans")
    ap.add_argument("--rehash", action="store_true",
                    help="ignore the size+mtime cache and re-hash source and archive copies (fixity audit)")
    ap.add_argument("--verify", action="store_true", help="re-read every new copy and compare its md5")
    ap.add_argument("--rebuild-index", action="store_true", help="only regenerate the CSVs from the manifests")
    ap.add_argument("--model-layout", choices=["subfolder", "prefixed"], default=MODEL_LAYOUT)
    ap.add_argument("--no-metashape-files", dest="metashape_files", action="store_false",
                    default=INCLUDE_METASHAPE_FILES, help="do not copy the <project>.files/ folder of a .psx")
    opts = ap.parse_args(argv)
    opts.planned = {}                    # dry run only: copies it would make in this run

    index_dir = opts.archive_base / INDEX_DIRNAME
    if opts.rebuild_index:
        rows, status_rows = rebuild_index(opts.archive_base)
        print(f"Index rebuilt: {len(rows)} source scans in manifests, {len(status_rows)} in the latest inventory.")
        return 0

    run_id = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:4]}"
    print(f"Run {run_id}{'  (DRY RUN: nothing is written to the archive)' if opts.dry_run else ''}")
    print(f"Scanning {opts.scan_root} for ScanInformation.pdf ...")
    pdfs, walk_problems = discover(opts.scan_root, opts.archive_base)
    for p in walk_problems:
        print(f"  ! could not read: {p}")
    if opts.limit:
        pdfs = pdfs[:opts.limit]
    print(f"Found {len(pdfs)} scans{' (limited)' if opts.limit else ''}.")

    ledger = Ledger(index_dir / "ledger.jsonl", run_id, enabled=not opts.dry_run)
    inventory_path = index_dir / "runs" / f"{run_id}_inventory.json"
    if not opts.dry_run:
        inventory_path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(inventory_path, {"run_id": run_id, "scan_root": str(opts.scan_root),
                                           "created_utc": utcnow(),
                                           "source_dirs": [str(p.parent) for p in pdfs]})
        ledger.log("run_start", scan_root=str(opts.scan_root), n_scans=len(pdfs),
                   options={k: str(v) for k, v in vars(opts).items()})

    totals = defaultdict(lambda: [0, 0])
    plan_rows, outcome = [], Counter()
    interrupted = False
    try:
        for n, pdf in enumerate(pdfs, 1):
            try:
                folder, status, counts = process_scan(pdf, opts, ledger, run_id, totals, plan_rows)
                outcome[status] += 1
                c = ", ".join(f"{k} {v}" for k, v in sorted(counts.items()))
                print(f"[{n}/{len(pdfs)}] {status:<20} {folder}  ({c})")
            except Exception as e:                      # one bad scan must not stop the run
                outcome["failed"] += 1
                ledger.log("scan_failed", source_dir=str(pdf.parent), error=f"{type(e).__name__}: {e}")
                print(f"[{n}/{len(pdfs)}] FAILED {pdf.parent}: {e}")
                traceback.print_exc()
    except KeyboardInterrupt:
        interrupted = True
        ledger.log("run_interrupted")
        print("\nInterrupted. Finished scans are recorded; re-run to continue.")
    finally:
        if not opts.dry_run:
            ledger.log("run_end", outcome=dict(outcome), interrupted=interrupted)
            rebuild_index(opts.archive_base, inventory_path)

    print("\nSummary by action and role (files, bytes):")
    for (action, role), (k, b) in sorted(totals.items()):
        print(f"  {action:<20} {role:<18} {k:>7}  {human(b):>10}")
    print(f"Scans: {dict(outcome)}")
    if opts.dry_run:
        plan = Path.cwd() / f"disc3d_dryrun_plan_{run_id}.csv"
        write_csv(plan, plan_rows, ["action", "role", "bytes", "source", "archive"])
        print(f"Plan written to {plan}")
    else:
        print(f"Index: {index_dir}")
    return 130 if interrupted else (1 if outcome["failed"] or outcome["complete_with_errors"] else 0)


if __name__ == "__main__":
    sys.exit(main())
