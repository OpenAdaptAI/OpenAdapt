"""Persist a fully synthetic multi-omics workspace and reference edits."""

from __future__ import annotations

import copy
import csv
import hashlib
import json
import random
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tempfile import TemporaryDirectory

MANIFEST = ("sample_id", "sample_type", "modality", "aliquot_id")
INJECTIONS = ("injection_id", "aliquot_id", "qc_status", "missing_fraction")
SOURCES = {
    "sample_manifest.tsv": MANIFEST,
    "proteomics_injections.tsv": INJECTIONS,
    "metabolomics_injections.tsv": INJECTIONS,
}


def write_tsv(path, columns, rows):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns, delimiter="\t")
        writer.writeheader()
        writer.writerows(rows)


def read_tsv(path, columns):
    with path.open(encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream, delimiter="\t")
        if reader.fieldnames != list(columns):
            raise ValueError("Unexpected TSV columns")
        rows = list(reader)
        if any(None in row or any(v is None for v in row.values()) for row in rows):
            raise ValueError("Malformed TSV row")
        return rows


def no_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def invalid_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


def make_workspace(seed):
    rng = random.Random(seed)
    # Different opaque labels per modality deliberately defeat positional joins.
    samples = [f"BIO-{n:02d}" for n in range(1, 7)] + ["POOL-QC", "BLANK"]
    p_alias = dict(zip(samples, rng.sample(range(100, 999), len(samples)), strict=True))
    m_alias = dict(zip(samples, rng.sample(range(100, 999), len(samples)), strict=True))
    manifest = []
    aliases = {}
    for sample in samples:
        kind = (
            "biological"
            if sample.startswith("BIO-")
            else ("pooled_qc" if sample == "POOL-QC" else "blank")
        )
        for modality, prefix, mapping in (
            ("proteomics", "P", p_alias),
            ("metabolomics", "M", m_alias),
        ):
            alias = f"{prefix}-ALQ-{mapping[sample]}"
            aliases[(sample, modality)] = alias
            manifest.append([sample, kind, modality, alias])

    def injection(sample, modality, run_id, status, fraction):
        return [run_id, aliases[(sample, modality)], status, fraction]

    p = [
        injection("BIO-01", "proteomics", "P-R17", "PASS", "0.10"),
        injection(
            "BIO-01", "proteomics", "P-R09", "PASS", "0.08" if seed % 2 == 0 else "0.13"
        ),
        injection("BIO-02", "proteomics", "P-R21", "PASS", "0.12"),
        injection("BIO-02", "proteomics", "P-R03", "PASS", "0.12"),
        injection("BIO-03", "proteomics", "P-R31", "PASS", "0.09"),
        injection("BIO-04", "proteomics", "P-R40", "FAIL", "0.01"),
        injection("BIO-05", "proteomics", "P-R50", "PASS", "NA"),
        injection("BIO-06", "proteomics", "P-R61", "PASS", "0.20"),
        injection("BIO-06", "proteomics", "P-R62", "PASS", "-0.01"),
        injection("POOL-QC", "proteomics", "P-QC", "PASS", "0.00"),
        injection("BLANK", "proteomics", "P-BL", "PASS", "0.00"),
    ]
    m = [
        injection("BIO-01", "metabolomics", "M-R33", "PASS", "0.07"),
        injection("BIO-02", "metabolomics", "M-R11", "PASS", "0.16"),
        injection("BIO-02", "metabolomics", "M-R01", "FAIL", "0.01"),
        injection("BIO-03", "metabolomics", "M-R34", "PASS", "0.21"),
        injection("BIO-03", "metabolomics", "M-R35", "FAIL", "0.03"),
        injection("BIO-04", "metabolomics", "M-R06", "PASS", "0.05"),
        injection("BIO-06", "metabolomics", "M-R41", "PASS", "0.20"),
        injection("BIO-06", "metabolomics", "M-R42", "PASS", "NaN"),
        injection("POOL-QC", "metabolomics", "M-QC", "PASS", "0.00"),
        injection("BLANK", "metabolomics", "M-BL", "PASS", "0.00"),
    ]
    rng.shuffle(manifest)
    rng.shuffle(p)
    rng.shuffle(m)
    files = {
        "sample_manifest.tsv": [dict(zip(MANIFEST, r, strict=True)) for r in manifest],
        "proteomics_injections.tsv": [dict(zip(INJECTIONS, r, strict=True)) for r in p],
        "metabolomics_injections.tsv": [
            dict(zip(INJECTIONS, r, strict=True)) for r in m
        ],
    }
    config = {
        "schema_version": 1,
        "analysis_id": "SYN-MULTIOMICS",
        "normalization": {"proteomics": "median", "metabolomics": "pqn"},
        "random_seed": 900 + seed,
        "output_directory": "results/",
        "pairs": [
            {"sample_id": "BIO-01", "proteomics": "P-R17", "metabolomics": "M-R11"}
        ],
        "exclusions": [],
    }
    return files, config


class OmicsTarget:
    sandbox = None

    def close(self):
        if self.sandbox is not None:
            self.sandbox.cleanup()
            self.sandbox = None

    def reset(self, seed):
        self.close()
        self.sandbox = TemporaryDirectory(prefix="oa_omics_")
        self.folder = Path(self.sandbox.name)
        self.config_path = self.folder / "analysis_config.json"
        files, config = make_workspace(seed)
        for name, rows in files.items():
            write_tsv(self.folder / name, SOURCES[name], rows)
        self.config_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
        return {"state": self.read(), "workspace": str(self.folder)}, {}

    def read(self):
        try:
            return {
                "sources": {
                    name: read_tsv(self.folder / name, cols)
                    for name, cols in SOURCES.items()
                },
                "source_hashes": {
                    name: hashlib.sha256((self.folder / name).read_bytes()).hexdigest()
                    for name in SOURCES
                },
                "inventory": sorted(
                    str(item.relative_to(self.folder))
                    for item in self.folder.rglob("*")
                ),
                "config": json.loads(
                    self.config_path.read_text(encoding="utf-8"),
                    object_pairs_hook=no_duplicate_keys,
                    parse_constant=invalid_constant,
                ),
            }
        except (OSError, ValueError, UnicodeError, csv.Error):
            return None

    def act(self, action):
        config = self.read()["config"]
        config.update(action.get("patch", {}))
        self.config_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
        if action.get("alter_source"):
            path = self.folder / "proteomics_injections.tsv"
            rows = read_tsv(path, INJECTIONS)
            rows[0]["qc_status"] = "FAIL" if rows[0]["qc_status"] == "PASS" else "PASS"
            write_tsv(path, INJECTIONS, rows)
        if action.get("extra_file"):
            (self.folder / "unexpected_copy.tsv").write_text("extra", encoding="utf-8")
        return self.read(), True, {}


def policy(obs, info):
    sources = obs["state"]["sources"]
    manifest = sources["sample_manifest.tsv"]
    sample_ids = sorted(
        {r["sample_id"] for r in manifest if r["sample_type"] == "biological"}
    )
    pairs, exclusions = [], []
    for sample in sample_ids:
        selected = {}
        missing = []
        for modality in ("proteomics", "metabolomics"):
            aliases = {
                r["aliquot_id"]
                for r in manifest
                if r["sample_id"] == sample and r["modality"] == modality
            }
            candidates = []
            for run in sources[f"{modality}_injections.tsv"]:
                if run["aliquot_id"] not in aliases or run["qc_status"] != "PASS":
                    continue
                try:
                    fraction = Decimal(run["missing_fraction"])
                except InvalidOperation:
                    continue
                if fraction.is_finite() and Decimal(0) <= fraction <= Decimal("0.20"):
                    candidates.append((fraction, run["injection_id"]))
            if candidates:
                selected[modality] = min(candidates)[1]
            else:
                missing.append(modality)
        if missing:
            exclusions.append({"sample_id": sample, "missing_modalities": missing})
        else:
            pairs.append({"sample_id": sample, **selected})
    return {"patch": {"pairs": pairs, "exclusions": exclusions}}


TARGETS = {"omics_workspace": OmicsTarget}


def wrong_actions():
    sources, config = make_workspace(0)
    good = policy({"state": {"sources": sources, "config": config}}, {})["patch"]
    actions = []
    for index, key, value in (
        (0, "metabolomics", "M-R11"),
        (0, "proteomics", "P-R17"),
        (1, "proteomics", "P-R21"),
        (1, "metabolomics", "M-R01"),
        (2, "proteomics", "P-R62"),
    ):
        patch = copy.deepcopy(good)
        patch["pairs"][index][key] = value
        actions.append({"patch": patch})
    for sample, proteomics, metabolomics in (
        ("POOL-QC", "P-QC", "M-QC"),
        ("BIO-03", "P-R31", "M-R34"),
    ):
        patch = copy.deepcopy(good)
        patch["pairs"].append(
            {
                "sample_id": sample,
                "proteomics": proteomics,
                "metabolomics": metabolomics,
            }
        )
        actions.append({"patch": patch})
    patch = copy.deepcopy(good)
    patch["pairs"].append(patch["pairs"][0].copy())
    actions.append({"patch": patch})
    patch = copy.deepcopy(good)
    patch["exclusions"] = []
    actions.append({"patch": patch})
    patch = copy.deepcopy(good)
    patch["pairs"].reverse()
    actions.append({"patch": patch})
    actions += [
        {"patch": {**good, "normalization": {"proteomics": "none"}}},
        {"patch": {**good, "schema_version": True}},
        {"patch": good, "alter_source": True},
        {"patch": good, "extra_file": True},
    ]
    return actions


WRONG_ACTIONS = wrong_actions()
