"""App tested Track 1A fixture: real OpenDocument Spreadsheet (.ods) LibreOffice Calc task.

Writes a valid ODF 1.2 .ods ZIP/XML workbook on disk, applies edits, recalculates with
headless LibreOffice (`soffice --headless`) when installed, and reopens the saved .ods
in a second independent process to read back persisted sheet values and formulas.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from xml.sax.saxutils import escape, quoteattr

OFFICE_NS = "urn:oasis:names:tc:opendocument:xmlns:office:1.0"
TABLE_NS = "urn:oasis:names:tc:opendocument:xmlns:table:1.0"
TEXT_NS = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"
OF_NS = "urn:oasis:names:tc:opendocument:xmlns:of:1.2"

SHEET_NAME = "Budget"
HEADER = ("Item", "Category", "Amount")

ODS_MIMETYPE = "application/vnd.oasis.opendocument.spreadsheet"

MANIFEST_XML = """<?xml version="1.0" encoding="UTF-8"?>
<manifest:manifest xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0" manifest:version="1.2">
  <manifest:file-entry manifest:full-path="/" manifest:version="1.2" manifest:media-type="application/vnd.oasis.opendocument.spreadsheet"/>
  <manifest:file-entry manifest:full-path="content.xml" manifest:media-type="text/xml"/>
</manifest:manifest>
"""

REOPEN_SUBPROCESS_SCRIPT = r"""
import json, sys, zipfile
import xml.etree.ElementTree as ET

OFFICE_NS = "urn:oasis:names:tc:opendocument:xmlns:office:1.0"
TABLE_NS = "urn:oasis:names:tc:opendocument:xmlns:table:1.0"
TEXT_NS = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"

ods_path = sys.argv[1]
with zipfile.ZipFile(ods_path, "r") as zf:
    content = zf.read("content.xml")

root = ET.fromstring(content)
sheets = root.findall(
    f"{{{OFFICE_NS}}}body/{{{OFFICE_NS}}}spreadsheet/{{{TABLE_NS}}}table"
)
if not sheets:
    raise SystemExit(2)

CELL_TAGS = {f"{{{TABLE_NS}}}table-cell", f"{{{TABLE_NS}}}covered-table-cell"}


def parse_cell(item_el):
    num_val = item_el.attrib.get(f"{{{OFFICE_NS}}}value")
    text_val = "\n".join(
        "".join(p_el.itertext()) for p_el in item_el.findall(f"{{{TEXT_NS}}}p")
    )
    return {
        "value": num_val if num_val is not None else text_val,
        "text": text_val,
        "formula": item_el.attrib.get(f"{{{TABLE_NS}}}formula"),
        # Padding cells carry only style and repeat attributes.
        "filled": len(item_el) > 0
        or f"{{{TABLE_NS}}}formula" in item_el.attrib
        or any(key.startswith(f"{{{OFFICE_NS}}}") for key in item_el.attrib),
    }


# Calc stores runs of identical cells and rows once with a repeat count, and pads saved
# sheets with very long empty runs. Track positions by count instead of expanding them.
result = {}
row_numbers = {}
duplicate_keys = []
extra_columns = []
malformed_rows = []
header = []
label_formulas = []
next_row = 1
for row_el in sheets[0].iter(f"{{{TABLE_NS}}}table-row"):
    row_number = next_row
    row_repeat = int(row_el.attrib.get(f"{{{TABLE_NS}}}number-rows-repeated", "1"))
    next_row += row_repeat

    row = []
    column = 0
    has_extra = False
    for item_el in row_el:
        if item_el.tag not in CELL_TAGS:
            continue
        repeat = int(item_el.attrib.get(f"{{{TABLE_NS}}}number-columns-repeated", "1"))
        entry = parse_cell(item_el)
        row.extend([entry] * min(repeat, max(0, 3 - column)))
        column += repeat
        if column > 3 and entry["filled"]:
            has_extra = True
    if has_extra:
        extra_columns.append(row_number)
    if row_number == 1:
        header = [[entry["value"], entry["formula"]] for entry in row]
        header += [["", None]] * (3 - len(header))
    # A formula in column A or B can show the right text and still be an unrequested edit.
    label_formulas.extend(
        [row_number, index, entry["formula"]]
        for index, entry in enumerate(row[:2])
        if row_number > 1 and entry["formula"]
    )
    if row_number == 1 or not any(entry["filled"] for entry in row):
        # Repeated header text is data below the header.
        if row_number == 1 and row_repeat > 1 and any(entry["filled"] for entry in row):
            malformed_rows.append(2)
        continue

    name = str(row[0]["text"])
    try:
        amount = round(float(row[2]["value"]), 2)
    except (IndexError, ValueError):
        malformed_rows.append(row_number)
        continue
    if name in result or name == "__meta__" or row_repeat > 1:
        duplicate_keys.append(name)
        continue
    result[name] = {
        "category": str(row[1]["text"]),
        "amount": amount,
        "formula": row[2]["formula"],
    }
    row_numbers[name] = row_number

result["__meta__"] = {
    "duplicate_keys": duplicate_keys,
    "extra_sheets": [
        sheet.attrib.get(f"{{{TABLE_NS}}}name", "") for sheet in sheets[1:]
    ],
    "extra_columns": extra_columns,
    "malformed_rows": malformed_rows,
    "row_numbers": row_numbers,
    "sheet_name": sheets[0].attrib.get(f"{{{TABLE_NS}}}name", ""),
    "header": header,
    "label_formulas": label_formulas,
}

print(json.dumps(result))
"""


def find_soffice() -> str | None:
    """Locate LibreOffice CLI binary when installed on PATH."""
    if os.environ.get("COMMONS_DISABLE_SOFFICE") == "1":
        return None
    for binary in ("soffice", "libreoffice"):
        found = shutil.which(binary)
        if found:
            return found
    return None


def _seed_rows(seed: int) -> list[dict[str, Any]]:
    office_amt = round(150.0 + (seed % 5) * 10.0, 2)
    bandwidth_amt = round(220.0 + (seed % 3) * 5.0, 2)
    storage_amt = 300.0
    total_amt = round(office_amt + bandwidth_amt + storage_amt, 2)
    return [
        {"item": "Office Supplies", "category": "Operations", "amount": office_amt, "formula": None},
        {"item": "Bandwidth", "category": "Infrastructure", "amount": bandwidth_amt, "formula": None},
        {"item": "Cloud Storage", "category": "Unassigned", "amount": storage_amt, "formula": None},
        {
            "item": "Total",
            "category": "Summary",
            "amount": total_amt,
            "formula": "of:=SUM([.C2:.C4])",
        },
    ]


def _render_content_xml(
    rows: list[dict[str, Any]],
    *,
    sheet_name: str = SHEET_NAME,
    header: tuple[str, ...] = HEADER,
) -> str:
    header_cells = "".join(
        f'<table:table-cell office:value-type="string"><text:p>{escape(text)}</text:p>'
        "</table:table-cell>"
        for text in header
    )
    row_xml_parts = [f"<table:table-row>{header_cells}</table:table-row>"]
    for row in rows:
        item_txt = escape(str(row["item"]))
        cat_txt = escape(str(row["category"]))
        amt = round(float(row["amount"]), 2)
        formula = row.get("formula")
        formula_attr = f' table:formula="{escape(str(formula))}"' if formula else ""
        row_xml_parts.append(
            "<table:table-row>"
            f'<table:table-cell office:value-type="string"><text:p>{item_txt}</text:p></table:table-cell>'
            f'<table:table-cell office:value-type="string"><text:p>{cat_txt}</text:p></table:table-cell>'
            f'<table:table-cell{formula_attr} office:value-type="float" office:value="{amt:.2f}">'
            f"<text:p>{amt:.2f}</text:p></table:table-cell>"
            "</table:table-row>"
        )
    rows_joined = "\n        ".join(row_xml_parts)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<office:document-content xmlns:office="{OFFICE_NS}" '
        f'xmlns:table="{TABLE_NS}" xmlns:text="{TEXT_NS}" xmlns:of="{OF_NS}" '
        'office:version="1.2">\n'
        "  <office:body>\n"
        "    <office:spreadsheet>\n"
        f'      <table:table table:name={quoteattr(sheet_name)}>\n'
        f"        {rows_joined}\n"
        "      </table:table>\n"
        "    </office:spreadsheet>\n"
        "  </office:body>\n"
        "</office:document-content>\n"
    )


def write_ods_workbook(
    path: Path,
    rows: list[dict[str, Any]],
    *,
    sheet_name: str = SHEET_NAME,
    header: tuple[str, ...] = HEADER,
) -> None:
    """Write a spec-compliant ODF 1.2 .ods ZIP archive."""
    content_xml = _render_content_xml(rows, sheet_name=sheet_name, header=header)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", ODS_MIMETYPE, compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/manifest.xml", MANIFEST_XML, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("content.xml", content_xml, compress_type=zipfile.ZIP_DEFLATED)


def _soffice_reconvert(soffice_bin: str, src_ods: Path, out_dir: Path, profile_dir: Path) -> Path:
    """Run an isolated headless LibreOffice process to recalculate/reopen an .ods file."""
    cmd = [
        soffice_bin,
        "--headless",
        "--nologo",
        "--nodefault",
        "--nofirststartwizard",
        f"-env:UserInstallation=file://{profile_dir.resolve()}",
        "--convert-to",
        "ods",
        "--outdir",
        str(out_dir),
        str(src_ods),
    ]
    subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=60)
    out_file = out_dir / src_ods.name
    if not out_file.is_file():
        raise RuntimeError(f"LibreOffice did not emit reopened workbook: {out_file}")
    return out_file


def reopen_ods_in_second_process(ods_path: Path) -> dict[str, dict[str, Any]] | None:
    """Reopen a saved .ods workbook in a second independent process and read its rows.

    Rows are keyed by item name. The extra `__meta__` entry reports anything that mapping
    cannot show: duplicate row keys, extra sheets, rows with content beyond column C,
    malformed rows, the sheet row number of each item, the sheet name, the header cells
    A1:C1, and any formula in columns A or B.
    """
    if not ods_path.is_file():
        return None
    target_path = ods_path
    soffice_bin = find_soffice()
    with TemporaryDirectory(prefix="oa_ods_reopen_") as reopen_tmp:
        tmp_dir = Path(reopen_tmp)
        if soffice_bin is not None:
            reopened_dir = tmp_dir / "reopened"
            profile_dir = tmp_dir / "lo_profile_reopen"
            reopened_dir.mkdir()
            profile_dir.mkdir()
            try:
                target_path = _soffice_reconvert(soffice_bin, ods_path, reopened_dir, profile_dir)
            except (OSError, subprocess.SubprocessError):
                return None

        proc = subprocess.run(
            [sys.executable, "-c", REOPEN_SUBPROCESS_SCRIPT, str(target_path)],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        if proc.returncode != 0:
            return None
        try:
            parsed = json.loads(proc.stdout)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) else None


class CalcOdsWorkbookTarget:
    """Resettable LibreOffice Calc .ods workbook target with second-process reopen reads."""

    sandbox: TemporaryDirectory[str] | None = None

    def close(self) -> None:
        if self.sandbox is not None:
            self.sandbox.cleanup()
            self.sandbox = None

    def reset(self, seed: int) -> tuple[dict[str, Any], dict[str, Any]]:
        self.close()
        self.sandbox = TemporaryDirectory(prefix="oa_calc_ods_")
        self.root = Path(self.sandbox.name)
        self.ods_path = self.root / "budget.ods"
        self.seed = seed
        rows = _seed_rows(seed)
        write_ods_workbook(self.ods_path, rows)
        backend = "soffice-headless" if find_soffice() else "ods-subprocess"
        return {
            "workbook_path": str(self.ods_path),
            "rows": rows,
            "seed": seed,
            "backend": backend,
        }, {"backend": backend}

    def read(self) -> dict[str, dict[str, Any]] | None:
        """Independently reopen budget.ods in a second process to read persisted values."""
        return reopen_ods_in_second_process(self.ods_path)

    def act(self, action: dict[str, Any]) -> tuple[dict[str, dict[str, Any]] | None, bool, dict[str, Any]]:
        state = self.read()
        if state is None:
            return None, True, {}
        state.pop("__meta__", None)  # Reader metadata, not a sheet row.

        item = str(action["item"])
        if item in state:
            state[item]["category"] = str(action["category"])
            state[item]["amount"] = round(float(action["amount"]), 2)

        if action.get("recompute_total", False):
            line_sum = round(
                sum(float(v["amount"]) for k, v in state.items() if k != "Total"), 2
            )
            state["Total"]["amount"] = line_sum
            state["Total"]["formula"] = action.get("total_formula", "of:=SUM([.C2:.C4])")
        else:
            if "total_override" in action:
                state["Total"]["amount"] = round(float(action["total_override"]), 2)
            if "total_formula" in action:
                state["Total"]["formula"] = action["total_formula"]

        ordered = [
            {
                "item": name,
                "category": str(vals["category"]),
                "amount": round(float(vals["amount"]), 2),
                "formula": vals.get("formula"),
            }
            for name, vals in state.items()
        ]
        # Unrequested edits, used only by the planted wrong states in WRONG_ACTIONS.
        for row in ordered:
            if row["item"] == item and "target_formula" in action:
                row["formula"] = action["target_formula"]
            if row["item"] == "Total" and "total_category" in action:
                row["category"] = str(action["total_category"])
        if "swap_rows" in action:
            first, second = (
                next(i for i, row in enumerate(ordered) if row["item"] == name)
                for name in action["swap_rows"]
            )
            ordered[first], ordered[second] = ordered[second], ordered[first]
        write_ods_workbook(
            self.ods_path,
            ordered,
            sheet_name=str(action.get("sheet_name", SHEET_NAME)),
            header=tuple(action.get("header", HEADER)),
        )

        # When headless LibreOffice is installed, save/recalculate via Process 1 before Process 2 reopen.
        soffice_bin = find_soffice()
        backend = "ods-subprocess"
        if soffice_bin is not None:
            with TemporaryDirectory(prefix="oa_ods_save_") as save_tmp:
                out_dir = Path(save_tmp) / "saved"
                profile_dir = Path(save_tmp) / "lo_profile_save"
                out_dir.mkdir()
                profile_dir.mkdir()
                saved = _soffice_reconvert(soffice_bin, self.ods_path, out_dir, profile_dir)
                shutil.copy2(saved, self.ods_path)
            backend = "soffice-headless"

        return self.read(), True, {"backend": backend}


TARGETS = {"calc_ods_workbook": CalcOdsWorkbookTarget}

SOLVED_ACTION = {
    "item": "Cloud Storage",
    "category": "Operations",
    "amount": 450.0,
    "recompute_total": True,
    "total_formula": "of:=SUM([.C2:.C4])",
}

# Planted partial/wrong edit: updates Cloud Storage to 450.00 in Operations but drops the
# SUM formula and leaves the stale pre-edit Total value cached in the workbook.
WRONG_ACTION = {
    "item": "Cloud Storage",
    "category": "Operations",
    "amount": 450.0,
    "recompute_total": False,
    "total_formula": None,
}

# The gate runs every entry. Entries after the first solve the task correctly and also
# change one thing nobody asked for (see commons/CALC_VERIFIER_AUDIT.md, round 2).
WRONG_ACTIONS = [
    WRONG_ACTION,
    {**SOLVED_ACTION, "total_category": "Tampered"},
    {**SOLVED_ACTION, "header": ["Item", "Category", "Cost"]},
    {**SOLVED_ACTION, "header": ["", "", ""]},
    {**SOLVED_ACTION, "sheet_name": "Renamed"},
    {**SOLVED_ACTION, "swap_rows": ["Office Supplies", "Bandwidth"]},
    {**SOLVED_ACTION, "target_formula": "of:=450"},
]


def policy(observation: dict[str, Any], info: dict[str, Any]) -> dict[str, Any]:
    """Reference baseline policy: updates target row and preserves SUM formula + recalculated total."""
    return dict(SOLVED_ACTION)
