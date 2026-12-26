#!/usr/bin/env python3
"""
Load ServiceNow extract CSVs into local Delta Lake tables and publish flat Parquet
snapshots for Power BI Desktop.

Modes
-----
initial             : Build/replace Delta tables from CSV files already in Data/
                      (incident.csv, sc_req_item.csv), then write Parquet snapshots.
full                : Rebuild a Delta table from a Full extract CSV, publish its
                      Parquet snapshot, then archive the staging CSV under Data/archive/.
daily               : Upsert rows from a staging CSV (plus optional active-ticket
                      reconciliation CSVs) into Delta by `number`, refresh the
                      Parquet snapshot, then archive staging CSVs under Data/archive/.
list-missing-active : Print currently-active ticket numbers in Delta/Parquet that
                      were not present in the freshly downloaded staging CSV.

Published Parquet snapshots keep only rows matching the assignment group,
tracked staff (or blank assigned_to), Guest/BSP New Hire exception, and company
exclusion rules. Reconciled/updated rows that moved outside those rules are
still updated in Delta so stale snapshots are dropped on publish.
"""

from __future__ import annotations

import argparse
import shutil
import sys
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
from deltalake import DeltaTable, write_deltalake

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATA_DIR = ROOT / "Data"

TABLES = {
    "incident": {
        "csv_name": "incident.csv",
        "delta_dir": "delta/incident",
        "parquet_name": "incident.parquet",
    },
    "sc_req_item": {
        "csv_name": "sc_req_item.csv",
        "delta_dir": "delta/sc_req_item",
        "parquet_name": "sc_req_item.parquet",
    },
}

# Columns that should round-trip as datetime / bool / int for Power BI.
DATETIME_COLS = {
    "opened_at",
    "reopened_time",
    "closed_at",
    "sys_created_on",
    "resolved_at",
    "sys_updated_on",
}
BOOL_COLS = {"active", "u_time_reported"}
DEFAULT_ASSIGNMENT_GROUP = "AAES - North America - User IT Workplace"
DEFAULT_WORKPLACE_STAFF = (
    "Stephanie Lawler",
    "Marcus Menasce",
    "Horacio Rodriguez",
    "Jor-el Taylor",
    "Jose Gallegos Sanchez",
    "Billy Staton",
    "Rodney Woodson",
)
BSP_NEW_HIRE_SHORT_DESCRIPTION = "bsp new hire equipment request"
EXCLUDE_COMPANY_STARTSWITH = "bsi"
EXCLUDE_COMPANY_CONTAINS = (
    "m.c.f. equipment",
    "lenworth building services",
    "nex industries supplies",
    "dock & door holding",
    "mar-lin distributing",
    "sda sales us",
    "j. h. enterprises",
)
INT_COLS = {
    "calendar_duration",
    "business_duration",
    "child_incidents",
    "reassignment_count",
    "u_offering_reassignment_count",
    "u_rpt_open_duration_test",
    "reopen_count",
    "sys_mod_count",
}


def _log(msg: str) -> None:
    print(msg, flush=True)


def _cell_text(value: object) -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    text = str(value).strip()
    if text.lower() in {"", "nan", "<na>", "none"}:
        return ""
    return text


def _normalize_staff_set(allowed_staff: Iterable[str] | None) -> set[str]:
    source = DEFAULT_WORKPLACE_STAFF if allowed_staff is None else allowed_staff
    return {name.strip().lower() for name in source if name and name.strip()}


def company_allowed(company: object) -> bool:
    name = _cell_text(company)
    if not name:
        return True
    lowered = name.lower()
    if lowered.startswith(EXCLUDE_COMPANY_STARTSWITH):
        return False
    return not any(fragment in lowered for fragment in EXCLUDE_COMPANY_CONTAINS)


def opened_by_allowed(opened_by: object, short_description: object) -> bool:
    if _cell_text(opened_by) != "Guest Guest":
        return True
    return BSP_NEW_HIRE_SHORT_DESCRIPTION in _cell_text(short_description).lower()


def assignment_group_allowed(
    assignment_group: object,
    allowed_group: str | None = DEFAULT_ASSIGNMENT_GROUP,
) -> bool:
    if not allowed_group or not allowed_group.strip():
        return True
    return _cell_text(assignment_group).lower() == allowed_group.strip().lower()


def assigned_to_allowed(
    assigned_to: object,
    allowed_staff: Iterable[str] | None = None,
) -> bool:
    name = _cell_text(assigned_to)
    if not name:
        return True
    return name.lower() in _normalize_staff_set(allowed_staff)


def extract_filter_mask(
    df: pd.DataFrame,
    *,
    allowed_group: str | None = DEFAULT_ASSIGNMENT_GROUP,
    allowed_staff: Iterable[str] | None = None,
) -> pd.Series:
    mask = pd.Series(True, index=df.index, dtype=bool)
    if "opened_by" in df.columns:
        short_desc = df["short_description"] if "short_description" in df.columns else ""
        if isinstance(short_desc, str):
            keep_opened = df["opened_by"].map(lambda value: opened_by_allowed(value, short_desc))
        else:
            keep_opened = pd.Series(
                [
                    opened_by_allowed(opened_by, desc)
                    for opened_by, desc in zip(df["opened_by"], short_desc, strict=False)
                ],
                index=df.index,
                dtype=bool,
            )
        mask &= keep_opened
    if "company" in df.columns:
        mask &= df["company"].map(company_allowed)
    if "assignment_group" in df.columns and allowed_group:
        mask &= df["assignment_group"].map(
            lambda value: assignment_group_allowed(value, allowed_group)
        )
    if "assigned_to" in df.columns:
        staff_set = _normalize_staff_set(allowed_staff)
        mask &= df["assigned_to"].map(
            lambda value: (not _cell_text(value)) or (_cell_text(value).lower() in staff_set)
        )
    return mask


def apply_extract_filters(
    df: pd.DataFrame,
    source_name: str,
    *,
    allowed_group: str | None = DEFAULT_ASSIGNMENT_GROUP,
    allowed_staff: Iterable[str] | None = None,
    quiet: bool = False,
) -> pd.DataFrame:
    before = len(df)
    mask = extract_filter_mask(
        df,
        allowed_group=allowed_group,
        allowed_staff=allowed_staff,
    )
    filtered = df[mask].copy()
    dropped = before - len(filtered)
    if dropped and not quiet:
        _log(
            f"  Filtered {dropped} row(s) by extract rules "
            f"(group/staff/opened_by/company) from {source_name}"
        )
    return filtered


def read_csv(
    path: Path,
    *,
    apply_filters: bool = True,
    allowed_group: str | None = DEFAULT_ASSIGNMENT_GROUP,
    allowed_staff: Iterable[str] | None = None,
    quiet: bool = False,
) -> pd.DataFrame:
    if not path.is_file():
        raise FileNotFoundError(f"CSV not found: {path}")

    # ServiceNow list exports are usually UTF-8; some rows contain Windows-1252 bytes.
    last_error: Exception | None = None
    df = None
    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            df = pd.read_csv(path, dtype=str, keep_default_na=False, encoding=encoding)
            if not quiet:
                _log(f"  Read {path.name} with encoding={encoding}")
            break
        except UnicodeDecodeError as exc:
            last_error = exc
    if df is None:
        raise last_error or RuntimeError(f"Unable to decode CSV: {path}")
    if "number" not in df.columns:
        raise ValueError(f"CSV is missing required 'number' column: {path}")

    if apply_filters:
        df = apply_extract_filters(
            df,
            path.name,
            allowed_group=allowed_group,
            allowed_staff=allowed_staff,
            quiet=quiet,
        )

    # Normalize blank cells to pandas NA for typed columns.
    for col in df.columns:
        df[col] = df[col].replace({"": pd.NA})

    for col in DATETIME_COLS:
        if col in df.columns:
            df[col] = pd.to_datetime(df[col], errors="coerce")

    for col in BOOL_COLS:
        if col in df.columns:
            df[col] = (
                df[col]
                .astype(str)
                .str.strip()
                .str.lower()
                .map({"true": True, "false": False, "1": True, "0": False})
            )

    for col in INT_COLS:
        if col in df.columns:
            numeric = pd.to_numeric(df[col], errors="coerce")
            non_null = numeric.dropna()
            if len(non_null) == 0 or (non_null % 1 == 0).all():
                df[col] = numeric.round().astype("Int64")
            else:
                # Duration-like fields sometimes arrive with fractional values.
                df[col] = numeric.astype("Float64")

    # Keep number as non-null string key.
    df["number"] = df["number"].astype(str).str.strip()
    df = df[df["number"].ne("") & df["number"].ne("nan")].copy()

    # Drop duplicate numbers within the batch (keep last).
    dupes = df.duplicated(subset=["number"], keep="last").sum()
    if dupes:
        if not quiet:
            _log(f"  Dropped {dupes} duplicate number(s) within batch (kept last)")
        df = df.drop_duplicates(subset=["number"], keep="last")

    return df.reset_index(drop=True)


def dataframe_to_arrow(
    df: pd.DataFrame,
    target_schema: pa.Schema | None = None,
) -> pa.Table:
    table = pa.Table.from_pandas(df, preserve_index=False)
    if target_schema is None:
        return table

    arrays: list[pa.Array | pa.ChunkedArray] = []
    num_rows = table.num_rows
    for field in target_schema:
        if field.name in table.column_names:
            col = table[field.name]
            if col.type != field.type:
                if pa.types.is_null(col.type):
                    col = pa.nulls(num_rows, type=field.type)
                elif pa.types.is_timestamp(field.type) and pa.types.is_timestamp(col.type):
                    col = pc.cast(col, field.type, safe=False)
                else:
                    col = pc.cast(col, field.type, safe=False)
            arrays.append(col)
        else:
            arrays.append(pa.nulls(num_rows, type=field.type))
    return pa.Table.from_arrays(arrays, schema=target_schema)


def write_parquet_snapshot(df: pd.DataFrame, parquet_path: Path) -> None:
    parquet_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = parquet_path.with_suffix(".parquet.tmp")
    df.to_parquet(tmp, engine="pyarrow", index=False)
    tmp.replace(parquet_path)


def publish_snapshot_from_delta(
    delta_path: Path,
    parquet_path: Path,
    *,
    allowed_group: str | None = DEFAULT_ASSIGNMENT_GROUP,
    allowed_staff: Iterable[str] | None = None,
) -> int:
    dt = DeltaTable(str(delta_path))
    df = dt.to_pandas(engine="datafusion")
    df = apply_extract_filters(
        df,
        parquet_path.name,
        allowed_group=allowed_group,
        allowed_staff=allowed_staff,
    )
    write_parquet_snapshot(df, parquet_path)
    return len(df)


def _merge_update_matched(dt: DeltaTable, df: pd.DataFrame) -> None:
    if len(df) == 0:
        return
    target_schema = pa.schema(dt.schema().to_arrow())
    source = dataframe_to_arrow(df, target_schema=target_schema)
    (
        dt.merge(
            source=source,
            predicate="target.number = source.number",
            source_alias="source",
            target_alias="target",
        )
        .when_matched_update_all()
        .execute()
    )


def _merge_upsert(dt: DeltaTable, df: pd.DataFrame) -> None:
    if len(df) == 0:
        return
    target_schema = pa.schema(dt.schema().to_arrow())
    source = dataframe_to_arrow(df, target_schema=target_schema)
    (
        dt.merge(
            source=source,
            predicate="target.number = source.number",
            source_alias="source",
            target_alias="target",
        )
        .when_matched_update_all()
        .when_not_matched_insert_all()
        .execute()
    )


def list_missing_active_numbers(
    table_key: str,
    data_dir: Path,
    csv_path: Path | None = None,
    *,
    allowed_group: str | None = DEFAULT_ASSIGNMENT_GROUP,
    allowed_staff: Iterable[str] | None = None,
) -> list[str]:
    meta = TABLES[table_key]
    delta_path = data_dir / meta["delta_dir"]
    parquet_path = data_dir / meta["parquet_name"]

    if DeltaTable.is_deltatable(str(delta_path)):
        df = DeltaTable(str(delta_path)).to_pandas(engine="datafusion")
    elif parquet_path.is_file():
        df = pd.read_parquet(parquet_path)
    else:
        return []

    df = apply_extract_filters(
        df,
        table_key,
        allowed_group=allowed_group,
        allowed_staff=allowed_staff,
        quiet=True,
    )
    if "active" not in df.columns or "number" not in df.columns:
        return []

    active_df = df[df["active"].fillna(False).astype(bool)]
    active_numbers = {
        _cell_text(num) for num in active_df["number"] if _cell_text(num)
    }
    if not active_numbers:
        return []

    present_numbers: set[str] = set()
    if csv_path is not None and csv_path.is_file():
        incoming = read_csv(csv_path, apply_filters=False, quiet=True)
        present_numbers = set(incoming["number"].tolist())

    return sorted(active_numbers - present_numbers)


def initial_load(
    table_key: str,
    data_dir: Path,
    csv_path: Path | None = None,
    *,
    archive_staging: bool = False,
    allowed_group: str | None = DEFAULT_ASSIGNMENT_GROUP,
    allowed_staff: Iterable[str] | None = None,
) -> None:
    meta = TABLES[table_key]
    staging = Path(csv_path) if csv_path else data_dir / meta["csv_name"]
    delta_path = data_dir / meta["delta_dir"]
    parquet_path = data_dir / meta["parquet_name"]

    label = "Full rebuild" if archive_staging else "Initial load"
    _log(f"[{table_key}] {label} from {staging}")
    df = read_csv(
        staging,
        apply_filters=True,
        allowed_group=allowed_group,
        allowed_staff=allowed_staff,
    )
    _log(f"  Rows after filters: {len(df)}")

    if delta_path.exists():
        shutil.rmtree(delta_path)
    delta_path.mkdir(parents=True, exist_ok=True)

    table = dataframe_to_arrow(df)
    write_deltalake(str(delta_path), table, mode="overwrite")
    write_parquet_snapshot(df, parquet_path)
    _log(f"  Wrote Delta -> {delta_path}")
    _log(f"  Wrote Parquet snapshot -> {parquet_path}")

    if archive_staging:
        archive_dir = data_dir / "archive"
        archive_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        archive_path = archive_dir / f"{table_key}_full_{stamp}.csv"
        shutil.move(str(staging), str(archive_path))
        _log(f"  Archived staging CSV -> {archive_path}")


def daily_upsert(
    table_key: str,
    data_dir: Path,
    csv_path: Path | None = None,
    reconcile_csvs: list[Path] | None = None,
    *,
    allowed_group: str | None = DEFAULT_ASSIGNMENT_GROUP,
    allowed_staff: Iterable[str] | None = None,
) -> None:
    meta = TABLES[table_key]
    staging = Path(csv_path) if csv_path else data_dir / meta["csv_name"]
    delta_path = data_dir / meta["delta_dir"]
    parquet_path = data_dir / meta["parquet_name"]
    archive_dir = data_dir / "archive"

    _log(f"[{table_key}] Daily upsert from {staging}")
    raw_incoming = read_csv(staging, apply_filters=False)
    allowed_mask = extract_filter_mask(
        raw_incoming,
        allowed_group=allowed_group,
        allowed_staff=allowed_staff,
    )
    incoming_allowed = raw_incoming[allowed_mask].copy()
    incoming_disallowed = raw_incoming[~allowed_mask].copy()
    _log(
        f"  Incoming rows: {len(incoming_allowed)} allowed, "
        f"{len(incoming_disallowed)} outside extract rules"
    )

    if not DeltaTable.is_deltatable(str(delta_path)):
        _log("  Delta table missing; running initial load semantics for this table")
        if delta_path.exists():
            shutil.rmtree(delta_path)
        delta_path.mkdir(parents=True, exist_ok=True)
        write_deltalake(
            str(delta_path),
            dataframe_to_arrow(incoming_allowed),
            mode="overwrite",
        )
    else:
        dt = DeltaTable(str(delta_path))
        if len(incoming_allowed):
            _merge_upsert(dt, incoming_allowed)
            _log("  Merge complete (matched update / not-matched insert)")
        if len(incoming_disallowed):
            _merge_update_matched(dt, incoming_disallowed)
            _log(
                f"  Updated matched Delta rows that moved outside extract rules "
                f"({len(incoming_disallowed)} candidate(s))"
            )

        for idx, rec_path in enumerate(reconcile_csvs or [], start=1):
            rec_file = Path(rec_path)
            _log(f"[{table_key}] Reconciling active tickets from {rec_file}")
            rec_df = read_csv(rec_file, apply_filters=False)
            if len(rec_df):
                _merge_update_matched(dt, rec_df)
                _log(f"  Reconciled {len(rec_df)} active ticket(s) in Delta")
            else:
                _log("  Reconciliation CSV contained 0 rows")

    total = publish_snapshot_from_delta(
        delta_path,
        parquet_path,
        allowed_group=allowed_group,
        allowed_staff=allowed_staff,
    )
    _log(f"  Parquet snapshot refreshed ({total} rows) -> {parquet_path}")

    archive_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    archive_path = archive_dir / f"{table_key}_{stamp}.csv"
    shutil.move(str(staging), str(archive_path))
    _log(f"  Archived staging CSV -> {archive_path}")

    for idx, rec_path in enumerate(reconcile_csvs or [], start=1):
        rec_file = Path(rec_path)
        if rec_file.is_file():
            rec_archive = archive_dir / f"{table_key}_reconcile_{stamp}_{idx}.csv"
            shutil.move(str(rec_file), str(rec_archive))
            _log(f"  Archived reconciliation CSV -> {rec_archive}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--mode",
        choices=("initial", "full", "daily", "list-missing-active"),
        required=True,
        help=(
            "initial: build from Data CSVs; full: rebuild Delta from Full extract and archive; "
            "daily: upsert staging CSV (+ optional reconcile CSVs) then archive; "
            "list-missing-active: print active ticket numbers missing from --csv"
        ),
    )
    parser.add_argument(
        "--table",
        choices=("incident", "sc_req_item", "all"),
        default="all",
        help="Which table(s) to process (default: all)",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=DEFAULT_DATA_DIR,
        help=f"Data directory (default: {DEFAULT_DATA_DIR})",
    )
    parser.add_argument(
        "--csv",
        type=Path,
        default=None,
        help="Optional explicit staging CSV path (single --table only)",
    )
    parser.add_argument(
        "--reconcile-csv",
        action="append",
        type=Path,
        default=[],
        help="Optional active-ticket reconciliation CSV path(s) (daily mode, single --table only)",
    )
    parser.add_argument(
        "--assignment-group",
        default=DEFAULT_ASSIGNMENT_GROUP,
        help=f"Allowed assignment_group name (default: {DEFAULT_ASSIGNMENT_GROUP})",
    )
    parser.add_argument(
        "--assigned-to",
        action="append",
        default=None,
        help="Allowed assigned_to staff name (repeatable; defaults to Workplace staff list)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    data_dir = args.data_dir.resolve()
    data_dir.mkdir(parents=True, exist_ok=True)

    if args.mode == "list-missing-active":
        if args.table == "all":
            raise SystemExit("--mode list-missing-active requires a single --table")
        missing = list_missing_active_numbers(
            args.table,
            data_dir,
            csv_path=args.csv,
            allowed_group=args.assignment_group,
            allowed_staff=args.assigned_to,
        )
        for number in missing:
            print(number)
        return 0

    if args.csv and args.table == "all":
        raise SystemExit("--csv requires a single --table (incident or sc_req_item)")
    if args.reconcile_csv and args.table == "all":
        raise SystemExit("--reconcile-csv requires a single --table (incident or sc_req_item)")

    tables = list(TABLES) if args.table == "all" else [args.table]
    _log(f"Mode={args.mode} tables={tables} data_dir={data_dir}")

    for key in tables:
        if args.mode == "initial":
            initial_load(
                key,
                data_dir,
                csv_path=args.csv,
                archive_staging=False,
                allowed_group=args.assignment_group,
                allowed_staff=args.assigned_to,
            )
        elif args.mode == "full":
            initial_load(
                key,
                data_dir,
                csv_path=args.csv,
                archive_staging=True,
                allowed_group=args.assignment_group,
                allowed_staff=args.assigned_to,
            )
        else:
            daily_upsert(
                key,
                data_dir,
                csv_path=args.csv,
                reconcile_csvs=args.reconcile_csv,
                allowed_group=args.assignment_group,
                allowed_staff=args.assigned_to,
            )

    _log("Done.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # noqa: BLE001 - surface clean CLI errors
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
