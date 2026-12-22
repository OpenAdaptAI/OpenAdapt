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
from xml.sax.saxutils import escape

OFFICE_NS = "urn:oasis:names:tc:opendocument:xmlns:office:1.0"
TABLE_NS = "urn:oasis:names:tc:opendocument:xmlns:table:1.0"
TEXT_NS = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"
OF_NS = "urn:oasis:names:tc:opendocument:xmlns:of:1.2"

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
table = root.find(f".//{{{TABLE_NS}}}table")
if table is None:
    raise SystemExit(2)

rows = []
for row_el in table.findall(f"{{{TABLE_NS}}}table-row"):
    entries = []
    for item_el in row_el.findall(f"{{{TABLE_NS}}}table-cell"):
        val_type = item_el.attrib.get(f"{{{OFFICE_NS}}}value-type", "string")
        num_val = item_el.attrib.get(f"{{{OFFICE_NS}}}value")
        formula = item_el.attrib.get(f"{{{TABLE_NS}}}formula")
        p_el = item_el.find(f"{{{TEXT_NS}}}p")
        text_val = p_el.text if p_el is not None and p_el.text is not None else ""
        entries.append(
            {
                "value_type": val_type,
                "value": float(num_val) if num_val is not None else text_val,
                "text": text_val,
                "formula": formula,
            }
        )
    if entries:
        rows.append(entries)

result = {}
for row in rows[1:]:
    if len(row) < 3:
        continue
    name = str(row[0]["text"])
    category = str(row[1]["text"])
    amount = round(float(row[2]["value"]), 2)
    result[name] = {
        "category": category,
        "amount": amount,
        "formula": row[2]["formula"],
    }

print(json.dumps(result, sort_keys=True))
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


def _render_content_xml(rows: list[dict[str, Any]]) -> str:
    row_xml_parts = [
        (
            "<table:table-row>"
            '<table:table-cell office:value-type="string"><text:p>Item</text:p></table:table-cell>'
            '<table:table-cell office:value-type="string"><text:p>Category</text:p></table:table-cell>'
            '<table:table-cell office:value-type="string"><text:p>Amount</text:p></table:table-cell>'
            "</table:table-row>"
        )
    ]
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
        '      <table:table table:name="Budget">\n'
        f"        {rows_joined}\n"
        "      </table:table>\n"
        "    </office:spreadsheet>\n"
        "  </office:body>\n"
        "</office:document-content>\n"
    )


def write_ods_workbook(path: Path, rows: list[dict[str, Any]]) -> None:
    """Write a spec-compliant ODF 1.2 .ods ZIP archive."""
    content_xml = _render_content_xml(rows)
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
    """Reopen a saved .ods workbook in a second independent process and read its rows."""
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
        write_ods_workbook(self.ods_path, ordered)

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

# Planted partial/wrong edit: updates Cloud Storage to 450.00 in Operations but drops the
# SUM formula and leaves the stale pre-edit Total value cached in the workbook.
WRONG_ACTION = {
    "item": "Cloud Storage",
    "category": "Operations",
    "amount": 450.0,
    "recompute_total": False,
    "total_formula": None,
}


def policy(observation: dict[str, Any], info: dict[str, Any]) -> dict[str, Any]:
    """Reference baseline policy: updates target row and preserves SUM formula + recalculated total."""
    return {
        "item": "Cloud Storage",
        "category": "Operations",
        "amount": 450.0,
        "recompute_total": True,
        "total_formula": "of:=SUM([.C2:.C4])",
    }
