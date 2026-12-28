"""Resettable quarterly budget memo in a real OpenDocument Text (.odt) file."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.sax.saxutils import escape

OFFICE_NS = "urn:oasis:names:tc:opendocument:xmlns:office:1.0"
TABLE_NS = "urn:oasis:names:tc:opendocument:xmlns:table:1.0"
TEXT_NS = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"
ODT_MIMETYPE = "application/vnd.oasis.opendocument.text"

MANIFEST_XML = """<?xml version="1.0" encoding="UTF-8"?>
<manifest:manifest xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0" manifest:version="1.2">
  <manifest:file-entry manifest:full-path="/" manifest:version="1.2" manifest:media-type="application/vnd.oasis.opendocument.text"/>
  <manifest:file-entry manifest:full-path="content.xml" manifest:media-type="text/xml"/>
</manifest:manifest>
"""


def _seed_memo(seed: int) -> dict:
    """Return a dictionary with three keys: title, paragraphs and rows."""
    engineering = 1200.0 + (seed % 5) * 10.0
    operations = 300.0  # Outdated on purpose: the task changes it to 450.0.
    support = 650.0 + (seed % 3) * 25.0
    wrong_total = engineering + operations + support - 50.0
    memo = {
        "title": "DRAFT: Quarterly Budget Memo",
        "paragraphs": [
            "This memo summarizes the planned department budgets for the quarter.",
            "All figures are synthetic and were created for this task.",
            "Department leads should review the table below.",
        ],
        "rows": [
            ["Engineering", engineering],
            ["Operations", operations],
            ["Support", support],
            ["Total", wrong_total],
        ],
    }
    return memo


def _render_content_xml(memo: dict) -> str:
    """Return the document's content.xml for a memo."""
    title = f'<text:h text:outline-level="1">{escape(memo["title"])}</text:h>'
    paragraphs = "".join(
        f"<text:p>{escape(line)}</text:p>" for line in memo["paragraphs"]
    )
    table_rows = "".join(
        "<table:table-row>"
        f"<table:table-cell><text:p>{escape(name)}</text:p></table:table-cell>"
        f"<table:table-cell><text:p>{amount:.2f}</text:p></table:table-cell>"
        "</table:table-row>"
        for name, amount in memo["rows"]
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<office:document-content xmlns:office="{OFFICE_NS}" xmlns:table="{TABLE_NS}" '
        f'xmlns:text="{TEXT_NS}" office:version="1.2">'
        "<office:body><office:text>"
        f"{title}{paragraphs}"
        '<table:table table:name="Budget">'
        '<table:table-column table:number-columns-repeated="2"/>'
        f"{table_rows}</table:table>"
        "</office:text></office:body></office:document-content>\n"
    )


def write_odt_memo(path: Path, memo: dict) -> None:
    """Write the memo as an OpenDocument Text file."""
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("mimetype", ODT_MIMETYPE, compress_type=zipfile.ZIP_STORED)
        archive.writestr(
            "META-INF/manifest.xml", MANIFEST_XML, compress_type=zipfile.ZIP_DEFLATED
        )
        archive.writestr(
            "content.xml", _render_content_xml(memo), compress_type=zipfile.ZIP_DEFLATED
        )


def _text(element) -> str:
    return "".join(element.itertext())


def read_odt_memo(path: Path) -> dict | None:
    """Read the saved memo, or return None if the file cannot be read."""
    try:
        with zipfile.ZipFile(path) as archive:
            root = ET.fromstring(archive.read("content.xml"))
    except (OSError, KeyError, zipfile.BadZipFile, ET.ParseError):
        return None
    body = root.find(f"{{{OFFICE_NS}}}body/{{{OFFICE_NS}}}text")
    if body is None:
        return None
    headings = [_text(h) for h in body.iter(f"{{{TEXT_NS}}}h")]
    in_tables = {
        p
        for table in body.iter(f"{{{TABLE_NS}}}table")
        for p in table.iter(f"{{{TEXT_NS}}}p")
    }
    paragraphs = [
        _text(p)
        for p in body.iter(f"{{{TEXT_NS}}}p")
        if p not in in_tables and _text(p).strip()
    ]
    rows = [
        [_text(cell) for cell in row.findall(f"{{{TABLE_NS}}}table-cell")]
        for row in body.iter(f"{{{TABLE_NS}}}table-row")
    ]
    return {"headings": headings, "paragraphs": paragraphs, "rows": rows}


def save_in_writer(path: Path) -> str:
    """Open and save the memo in LibreOffice Writer, if it is installed."""
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if soffice is None:
        return "odt-only"
    with TemporaryDirectory(prefix="oa_writer_save_") as folder:
        profile = Path(folder) / "profile"
        saved = Path(folder) / "saved"
        command = [
            soffice,
            "--headless",
            f"-env:UserInstallation={profile.as_uri()}",
            "--convert-to",
            "odt",
            "--outdir",
            str(saved),
            str(path),
        ]
        subprocess.run(command, check=True, capture_output=True, timeout=120)
        shutil.copy2(saved / path.name, path)
    return "libreoffice"


def read_in_second_process(path: Path) -> dict | None:
    """Read the saved memo in a separate Python process."""
    command = [sys.executable, __file__, str(path)]
    result = subprocess.run(command, capture_output=True, text=True, timeout=30)
    if result.returncode != 0:
        return None
    return json.loads(result.stdout)


class WriterMemoTarget:
    """A memo in its own temporary folder."""

    sandbox: TemporaryDirectory[str] | None = None

    def close(self) -> None:
        if self.sandbox is not None:
            self.sandbox.cleanup()
            self.sandbox = None

    def reset(self, seed: int) -> tuple[dict, dict]:
        self.close()
        self.sandbox = TemporaryDirectory(prefix="oa_writer_memo_")
        self.path = Path(self.sandbox.name) / "memo.odt"
        write_odt_memo(self.path, _seed_memo(seed))
        return {"memo_path": str(self.path), "memo": self.read(), "seed": seed}, {}

    def read(self) -> dict | None:
        return read_in_second_process(self.path)

    def act(self, action: dict) -> tuple[dict | None, bool, dict]:
        memo = self.read()
        if memo is None:
            return None, True, {}
        amounts = action.get("amounts", {})
        edited = {
            "title": action.get("title", memo["headings"][0]),
            "paragraphs": action.get("paragraphs", memo["paragraphs"]),
            "rows": [
                [name, amounts.get(name, float(amount))]
                for name, amount in memo["rows"]
            ],
        }
        write_odt_memo(self.path, edited)
        try:
            backend = save_in_writer(self.path)
        except (OSError, subprocess.SubprocessError):
            return None, True, {"backend": "libreoffice-failed"}
        return self.read(), True, {"backend": backend}


TARGETS = {"writer_memo": WriterMemoTarget}

FINAL_TITLE = "FINAL: Quarterly Budget Memo"

# Plausible mistakes for seed 0, where the correct total is 2300.00.
WRONG_ACTIONS = [
    # The total is not updated.
    {"title": FINAL_TITLE, "amounts": {"Operations": 450.0}},
    # The increase is added to the old total, which was already wrong.
    {"title": FINAL_TITLE, "amounts": {"Operations": 450.0, "Total": 2250.0}},
    # The title still says DRAFT.
    {"amounts": {"Operations": 450.0, "Total": 2300.0}},
    # The wrong department is changed.
    {"title": FINAL_TITLE, "amounts": {"Support": 450.0, "Total": 1950.0}},
    # Other departments are changed, although the total still adds up.
    {
        "title": FINAL_TITLE,
        "amounts": {
            "Engineering": 1250.0,
            "Operations": 450.0,
            "Support": 600.0,
            "Total": 2300.0,
        },
    },
    # The paragraphs are rewritten.
    {
        "title": FINAL_TITLE,
        "paragraphs": ["This memo is final."],
        "amounts": {"Operations": 450.0, "Total": 2300.0},
    },
]


def policy(observation: dict, info: dict) -> dict:
    """Return the correct edit for the memo."""
    amounts = {name: float(amount) for name, amount in observation["memo"]["rows"]}
    total = amounts["Engineering"] + 450.0 + amounts["Support"]
    return {"title": FINAL_TITLE, "amounts": {"Operations": 450, "Total": total}}


if __name__ == "__main__":
    print(json.dumps(read_odt_memo(Path(sys.argv[1]))))
