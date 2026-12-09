from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from live_db import LiveDatabaseTestCase

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
_REFERENCE_DATE = "2025-12-31"
_EXCLUDED_RUN_COLUMNS = {"created_at", "hemonc_snapshot"}


def _table_hashes(database_path: Path) -> dict[str, str]:
    connection = sqlite3.connect(database_path)
    try:
        table_names = [
            row[0]
            for row in connection.execute(
                "select name from sqlite_master where type='table' order by name"
            )
        ]
        hashes: dict[str, str] = {}
        for table_name in table_names:
            quoted_table = '"' + table_name.replace('"', '""') + '"'
            info = connection.execute(f"pragma table_info({quoted_table})").fetchall()
            columns = [row[1] for row in info]
            if table_name == "scoop_generation_run":
                columns = [
                    column for column in columns if column not in _EXCLUDED_RUN_COLUMNS
                ]
            primary_key = [row[1] for row in sorted(info, key=lambda row: row[5]) if row[5]]
            order_by = primary_key or columns
            quoted_columns = [
                '"' + column.replace('"', '""') + '"' for column in columns
            ]
            quoted_order = [
                '"' + column.replace('"', '""') + '"' for column in order_by
            ]
            rows = connection.execute(
                f"select {', '.join(quoted_columns)} from {quoted_table} "
                f"order by {', '.join(quoted_order)}"
            ).fetchall()
            payload = json.dumps(
                {"columns": columns, "rows": rows},
                default=str,
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            hashes[table_name] = hashlib.sha256(payload).hexdigest()
        return hashes
    finally:
        connection.close()


def _run_export(
    snapshot: Path,
    output: Path,
    *,
    seed: int,
    python_hash_seed: str,
) -> None:
    environment = os.environ.copy()
    environment["PYTHONHASHSEED"] = python_hash_seed
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "scoop.cli",
            "export-synthetic-cohort",
            "--profile",
            "nsclc",
            "--count",
            "50",
            "--seed",
            str(seed),
            "--reference-date",
            _REFERENCE_DATE,
            "--output",
            str(output),
            "--hemonc-snapshot",
            str(snapshot),
            "--quiet",
        ],
        cwd=REPOSITORY_ROOT,
        env=environment,
        capture_output=True,
        text=True,
    )
    if result.returncode:
        raise RuntimeError(
            f"Synthetic cohort export failed ({result.returncode}):\n{result.stderr}"
        )


def _query_rows(database_path: Path, query: str) -> list[tuple]:
    connection = sqlite3.connect(database_path)
    try:
        return connection.execute(query).fetchall()
    finally:
        connection.close()


class RegenerationTests(LiveDatabaseTestCase):
    @classmethod
    def setUpClass(cls):
        if os.environ.get("SCOOP_RUN_REGENERATION") != "1":
            raise unittest.SkipTest(
                "Opt in with: `SCOOP_RUN_REGENERATION=1 "
                "OA_CONFIG_PATH=$PWD/data/scoop.duckdb.toml "
                "HEMONC_SNAPSHOT=$PWD/data/hemonc-snapshot.sqlite "
                "uv run pytest -q tests/test_regeneration.py`."
            )
        cls.snapshot = Path(os.environ.get("HEMONC_SNAPSHOT", "")).expanduser()
        config_path = Path(os.environ.get("OA_CONFIG_PATH", "")).expanduser()
        if not config_path.is_file() or not cls.snapshot.is_file():
            raise unittest.SkipTest(
                "Set OA_CONFIG_PATH and HEMONC_SNAPSHOT, then run: "
                "`SCOOP_RUN_REGENERATION=1 "
                "OA_CONFIG_PATH=$PWD/data/scoop.duckdb.toml "
                "HEMONC_SNAPSHOT=$PWD/data/hemonc-snapshot.sqlite "
                "uv run pytest -q tests/test_regeneration.py`."
            )
        super().setUpClass()
        cls.session.close()
        cls.engine.dispose()
        cls.omop_engine.dispose()

    def test_hash_seed_independence_and_seed_sensitivity(self):
        with tempfile.TemporaryDirectory(prefix="scoop-regeneration-") as folder:
            output_dir = Path(folder)
            hash_seed_0 = output_dir / "hash-seed-0.sqlite"
            hash_seed_12345 = output_dir / "hash-seed-12345.sqlite"
            different_seed = output_dir / "different-cohort-seed.sqlite"

            _run_export(
                self.snapshot,
                hash_seed_0,
                seed=0,
                python_hash_seed="0",
            )
            _run_export(
                self.snapshot,
                hash_seed_12345,
                seed=0,
                python_hash_seed="12345",
            )
            _run_export(
                self.snapshot,
                different_seed,
                seed=1,
                python_hash_seed="0",
            )

            first_hashes = _table_hashes(hash_seed_0)
            second_hashes = _table_hashes(hash_seed_12345)
            self.assertTrue({"episode", "episode_event", "measurement"}.issubset(first_hashes))
            self.assertEqual(first_hashes, second_hashes)
            diagnoses_query = (
                "select person_id, condition_start_date from condition_occurrence "
                "order by person_id"
            )
            regimens_query = (
                "select person_id, regimen_type from scoop_case_metadata "
                "order by person_id"
            )
            self.assertNotEqual(
                _query_rows(hash_seed_0, diagnoses_query),
                _query_rows(different_seed, diagnoses_query),
            )
            self.assertNotEqual(
                _query_rows(hash_seed_0, regimens_query),
                _query_rows(different_seed, regimens_query),
            )

            manifest = {
                "platform": sys.platform,
                "reference_date": _REFERENCE_DATE,
                "python_hash_seed": "0",
                "cohort_seed": 0,
                "excluded_columns": {
                    "scoop_generation_run": sorted(_EXCLUDED_RUN_COLUMNS)
                },
                "tables": first_hashes,
            }
            manifest_dir = Path(
                os.environ.get(
                    "SCOOP_REGENERATION_MANIFEST_DIR",
                    REPOSITORY_ROOT / "work",
                )
            )
            manifest_dir.mkdir(parents=True, exist_ok=True)
            (manifest_dir / f"regeneration-hashes-{sys.platform}.json").write_text(
                json.dumps(manifest, indent=2, sort_keys=True) + "\n"
            )
