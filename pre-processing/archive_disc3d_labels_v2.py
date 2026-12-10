# Filename: archive_disc3d_labels_v2.py

import os
import re
import json
import shutil
from pathlib import Path
from PyPDF2 import PdfReader
from datetime import datetime
import csv

# Configuration
# Adjust these paths to your environment
SCAN_ROOT = Path(r"/mnt/data/notfertig")  # Root to scan for PDFs
ARCHIVE_BASE = Path(r"/mnt/data/DISC3D_Backup_New")  # Where to copy to
METADATA_CSV = "metadata_extracted_v2.csv"

# Regex to extract uid and species from folder names
# Handles patterns like:
# 0331f1__Euglossa_variabilis__02.11.2026__L
# 0e6723__Hymenoptera__26.11.26__DISC3D
# 122f48__Tetralonia_bifasciata__02.11.26_L
# 2714ca__Sphecodes_subovalis__11.11.2026__DISC3D
# 4ee85a__Epiclopus_gayi__02.11.26__L
#
# Logic: uid is usually the first segment before __ or _
# species is usually the second segment
FOLDER_NAME_PATTERN = re.compile(r"^([a-z0-9]+)__(.+?)__(\d{2}\.\d{2}\.\d{2,4})__(.+)|^([a-z0-9]+)__(.+?)_(\d{2}\.\d{2}\.\d{2,4})(_.+)?")

def normalize_species(s):
    """Standardize species name for filenames"""
    if not s:
        return "Unknown"
    # Remove trailing date/suffix parts if they got stuck to species
    # This is a heuristic, robust parsing relies on the regex above
    return s.strip().replace(" ", "_")

def parse_folder_name_for_uid_species(folder_name):
    """
    Attempt to extract UID and Species from a folder name.
    Returns (uid, species) or (None, None)
    """
    name = folder_name.lower().strip()

    # Try strict pattern: uid__species__date__suffix
    match = FOLDER_NAME_PATTERN.match(name)
    if match:
        # The regex has two alternatives, check which one matched
        if match.group(1): # First alternative
            uid = match.group(1)
            species = match.group(2)
        else: # Second alternative
            uid = match.group(5)
            species = match.group(6)

        return uid, normalize_species(species)

    # Fallback: Simple split by __ or _
    # If no match, try to guess: first part is uid, second is species
    parts = re.split(r'[_.]+', name)
    if len(parts) >= 2:
        uid = parts[0]
        # Heuristic: If the next part looks like a date, species is missing or uid was just one word?
        # For now, assume part[1] is species if it doesn't look like a date
        potential_species = parts[1]
        if re.match(r'^\d{2}\.\d{2}\.\d{2,4}$', potential_species):
            # Date found immediately, species might be missing or in parent folder
            return uid, "Unknown_Species"
        return uid, normalize_species(potential_species)

    return None, None

def extract_metadata_from_pdf(pdf_path):
    """
    Extracts metadata from the PDF.
    Uses the logic provided by the user.
    """
    metadata = {}
    try:
        reader = PdfReader(pdf_path)
        text = "\n".join([p.extract_text() for p in reader.pages if p.extract_text()])

        # --- Date/Time Parsing ---
        date_match = re.search(r"Date:\s+\w+\s+(\w+)\s+(\d+)\s+(\d+)", text)
        time_match = re.search(r"Start Time:\s+(\d{2}):(\d{2}):(\d{2})", text)

        if date_match and time_match:
            month_str, day, year = date_match.groups()
            hour, minute, second = time_match.groups()
            month_map = {'Jan': '01', 'Feb': '02', 'Mar': '03', 'Apr': '04',
                         'May': '05', 'Jun': '06', 'Jul': '07', 'Aug': '08',
                         'Sep': '09', 'Oct': '10', 'Nov': '11', 'Dec': '12'}
            month = month_map.get(month_str[:3].title(), '01')
            metadata["datetime"] = f"{year}{month}{day.zfill(2)}T{hour}{minute}{second}"
        else:
            metadata["datetime"] = "Unknown_Date"

        # --- Detailed Metadata Parsing ---
        patterns = {
            "camera_name": r"Name:\s*(\S+)",
            "pixel_pitch_um": r"Pixel Pitch \[um\]:\s*([\d.]+)",
            "size_px_height": r"Height \[px\]:\s*(\d+)",
            "size_px_width": r"Width \[px\]:\s*(\d+)",
            "lens": r"Lens:\s*(.+)",
            "f_number": r"F-Number:\s*([\d.]+)",
            "depth_of_field_mm": r"Depth of Field \[mm\]:\s*([\d.]+)",
            "magnification": r"Magnification:\s*([\d.]+)",
            "working_distance_mm": r"Working Distance \[mm\]:\s*([\d.]+)",
            "camera_constant_mm": r"Camera Constant \[mm\]:\s*([\d.]+)",
            "camera_constant_per_f_px": r"Camera Constant/f \[px\]:\s*([\d.]+)",
            "object_pixel_pitch_um": r"Object Pixel Pitch \[um\]:\s*([\d.]+)",
            "field_size_height_mm": r"Field Size.*?Height \[mm\]:\s*([\d.]+)",
            "field_size_width_mm": r"Field Size.*?Width \[mm\]:\s*([\d.]+)",
            "num_stack_images": r"Num Stack Images:\s*(\d+)",
            "range_mm": r"Range \[mm\]:\s*([\d.]+)",
            "step_size": r"Step Size:\s*(\w+)",
            "velocity_mm_s": r"Velocity \[mm/s\]:\s*([\d.]+)",
            "backlight_percent": r"Backlight \[%\]:\s*(\d+)",
            "exposure_time_ms": r"Exposure Time \[ms\]:\s*([\d.]+)",
            "frontlight_percent": r"Frontlight \[%\]:\s*(\d+)",
            "gain_db": r"Gain \[dB\]:\s*(\d+)",
            "image_enhancement": r"Image Enhancement:\s*(\w+)",
            "pose_programs": r"Pose Programms:\s*(.+?)\s*Δ =",
            "azimuth_release_time_s": r"Azimuth Release Time \[s\]:\s*([\d.]+)",
            "elevation_release_time_s": r"Elevation Release Time \[s\]:\s*([\d.]+)",
            "estimated_scan_time_min": r"Estimated Scan Time \[min\]:\s*([\d.]+)",
            "num_images": r"Num Images:\s*(\d+)",
            "required_memory_gb": r"Required Memory \[GB\]:\s*([\d.]+)",
            "end_time": r"End Time:\s*(\d{2}:\d{2}:\d{2})",
            "duration_min": r"Duration \[min\]:\s*([\d.]+)"
        }

        for key, pattern in patterns.items():
            match = re.search(pattern, text, re.DOTALL)
            if match:
                val = match.group(1).strip()
                metadata[key] = val

    except Exception as e:
        print(f"Warning: Failed reading {pdf_path}: {e}")
        metadata["error"] = str(e)

    return metadata

def archive_scan(pdf_path, archive_base, uid, species):
    """
    Copies the scan files associated with a specific ScanInformation.pdf
    to the archive structure.
    """
    try:
        parent_dir = pdf_path.parent

        # Get metadata from PDF
        metadata = extract_metadata_from_pdf(pdf_path)
        dt = metadata.get("datetime", "Unknown_Date")

        # If PDF didn't have datetime, try to parse from folder name as fallback
        if dt == "Unknown_Date":
            # Look for date in the current or parent folder name
            for path_part in [parent_dir.name, parent_dir.parent.name]:
                date_match = re.search(r'(\d{2}\.\d{2}\.\d{2,4})', path_part)
                if date_match:
                    raw_date = date_match.group(1)
                    # Convert DD.MM.YYYY or DD.MM.YY to YYYYMMDD
                    parts = raw_date.split('.')
                    if len(parts) == 3:
                        d, m = parts[0], parts[1]
                        y = parts[2]
                        if len(y) == 2:
                            y = "20" + y
                        dt = f"{y}{m}{d}T000000" # Assume midnight if no time
                    break

        # Ensure we have uid and species. If not, try to get from parent dir names
        if not uid or not species:
            # Try current folder
            tmp_uid, tmp_species = parse_folder_name_for_uid_species(parent_dir.name)
            if tmp_uid and tmp_species:
                uid = tmp_uid
                species = tmp_species
            else:
                # Try parent folder
                tmp_uid, tmp_species = parse_folder_name_for_uid_species(parent_dir.parent.name)
                if tmp_uid and tmp_species:
                    uid = tmp_uid
                    species = tmp_species

        if not uid:
            uid = "Unknown_UID"
        if not species:
            species = "Unknown_Species"

        # Construct Archive Path
        # Format: {dt}__{uid}__{species}__DISC3D
        archive_dir = archive_base / f"{dt}__{uid}__{species}__DISC3D"
        archive_dir.mkdir(parents=True, exist_ok=True)

        print(f"Processing: {parent_dir.name}")
        print(f"  UID: {uid}, Species: {species}, Date: {dt}")

        # 1. Copy ScanInformation.pdf
        shutil.copy(pdf_path, archive_dir / f"ScanInformation__{dt}__{uid}__{species}.pdf")

        # 2. Copy CamPos.txt (if in same dir)
        campos_src = parent_dir / "CamPos.txt"
        if campos_src.exists():
            shutil.copy(campos_src, archive_dir / f"CamPos__{dt}__{uid}__{species}.txt")

        # 3. Copy 3D Model Files (mtl, obj, png, psx, xml)
        model_exts = ['.mtl', '.obj', '.png', '.psx', '.xml', '.psz', '.glb']
        for file in parent_dir.iterdir():
            if file.is_file() and file.suffix.lower() in model_exts:
                # Skip the label jpg for now as per request to not depend on labels,
                # but copying the file itself is usually safe.
                # If you want to strictly exclude labels, check for 'label' in name
                if 'label' not in file.stem.lower():
                    new_name = f"{file.stem}__{dt}__{uid}__{species}{file.suffix}"
                    # Avoid name collisions if multiple files have same stem
                    dest = archive_dir / new_name
                    if dest.exists():
                        # Append index
                        counter = 1
                        while dest.exists():
                            dest = archive_dir / f"{file.stem}_{counter}__{dt}__{uid}__{species}{file.suffix}"
                            counter += 1
                    shutil.copy(file, dest)

        # 4. Copy Label JPGs (Optional, kept for completeness but not required)
        for label_file in parent_dir.glob("*label*.jpg"):
            if label_file.is_file():
                new_name = f"Label__{dt}__{uid}__{species}__{label_file.stem.split('label')[-1].strip('_') or 'main'}.jpg"
                shutil.copy(label_file, archive_dir / new_name)

        # 5. Copy EDOF folder
        edof_src = parent_dir / "edof"
        if edof_src.exists() and edof_src.is_dir():
            edof_dest = archive_dir / f"edof__{uid}"
            shutil.copytree(edof_src, edof_dest, dirs_exist_ok=True)

        # 6. NOTE: Agisoft .files folders are NOT copied to save space.
        # If you need them, add this block:
        # for files_dir in parent_dir.glob("*.files"):
        #     shutil.copytree(files_dir, archive_dir / files_dir.name, dirs_exist_ok=True)

        return {
            "source_folder": parent_dir.name,
            "uid": uid,
            "species": species,
            "datetime": dt,
            **metadata,
            "archive_path": str(archive_dir)
        }

    except Exception as e:
        print(f"Error archiving {pdf_path}: {e}")
        return None

def find_and_archive(root_path, archive_base, csv_output):
    records = []

    # Walk through the root path to find ALL ScanInformation.pdf files
    print(f"Scanning {root_path} for ScanInformation.pdf files...")
    pdf_files = list(Path(root_path).rglob("ScanInformation.pdf"))
    print(f"Found {len(pdf_files)} PDF files.")

    for pdf_path in pdf_files:
        print(f"\n--- Found: {pdf_path}")

        # Determine UID and Species from the folder containing the PDF
        # In your structure, the PDF is often in a subfolder or the main folder.
        # We try to parse the folder name where the PDF resides first.
        parent_folder_name = pdf_path.parent.name

        # It's possible the PDF is in a folder like "0e6723__Hymenoptera__26.11.26__DISC3D"
        # Or in "0331f1__Euglossa_variabilis__02.11.2026__L"

        uid, species = parse_folder_name_for_uid_species(parent_folder_name)

        # If parsing failed or returned Unknown, check parent folder
        if not uid or uid == "Unknown_UID" or not species or species == "Unknown_Species":
            parent_parent_name = pdf_path.parent.parent.name
            p_uid, p_species = parse_folder_name_for_uid_species(parent_parent_name)
            if p_uid and p_species:
                uid = p_uid
                species = p_species

        # If still unknown, we will let the archive_scan function handle the fallback via PDF metadata or timestamp
        record = archive_scan(pdf_path, Path(archive_base), uid, species)
        if record:
            records.append(record)

    # Write CSV
    if records:
        fieldnames = sorted({k for r in records for k in r if k != 'archive_path'})
        # We usually don't want the full archive path in the CSV, or maybe just the name
        csv_fieldnames = [f for f in fieldnames if f not in ['source_folder', 'archive_path']]
        # Add source_folder for reference
        csv_fieldnames.insert(0, 'source_folder')

        # Ensure consistent ordering
        if 'uid' in csv_fieldnames:
            csv_fieldnames.remove('uid')
        if 'species' in csv_fieldnames:
            csv_fieldnames.remove('species')
        if 'datetime' in csv_fieldnames:
            csv_fieldnames.remove('datetime')

        csv_fieldnames = ['source_folder', 'uid', 'species', 'datetime'] + [f for f in csv_fieldnames if f not in ['source_folder', 'uid', 'species', 'datetime']]

        with open(csv_output, "w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=csv_fieldnames, extrasaction='ignore')
            writer.writeheader()
            writer.writerows(records)
        print(f"\nMetadata saved to {csv_output}")
    else:
        print("\nNo records processed.")

if __name__ == "__main__":
    # Ensure archive base exists
    if not ARCHIVE_BASE.exists():
        ARCHIVE_BASE.mkdir(parents=True, exist_ok=True)

    find_and_archive(SCAN_ROOT, ARCHIVE_BASE, METADATA_CSV)
