import os
import re
import csv
import sys
import time
from contextlib import contextmanager
from copy import copy
from collections import defaultdict
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PACKAGE_DIR = Path(__file__).resolve().parent
for path in (str(PROJECT_ROOT), str(PACKAGE_DIR)):
    if path not in sys.path:
        sys.path.insert(0, path)

from translation import connect_database, load_database_config, load_env

from openpyxl import Workbook, load_workbook
from openpyxl.utils import get_column_letter


BASE_DIR = Path(__file__).resolve().parent
INVALID_SHEET_CHARS = re.compile(r"[\[\]:*?/\\]")
SAFE_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z0-9_]+$")
# Excel worksheets cannot contain more than 1,048,576 rows.  One row is
# reserved for the column header in a non-template worksheet.
MAX_XLSX_ROWS = 1_048_576


def main() -> None:
    env_path = BASE_DIR / ".env"

    load_env(env_path)

    config = load_database_config(env_path)

    mapping_table = get_mapping_table_name()
    excel_file_filter = get_excel_file_filter()
    export_to = get_export_to()

    timestamp = datetime.now().strftime("%d%m%Y%H%M%S")

    folder_suffix = f"_{export_to.lower()}" if export_to else ""
    output_dir = get_output_dir() / f"{timestamp}{folder_suffix}"
    csv_dir = output_dir / "csv"
    xlsx_dir = output_dir / "xlsx"

    csv_dir.mkdir(parents=True, exist_ok=True)
    xlsx_dir.mkdir(parents=True, exist_ok=True)

    LOG.start()
    LOG.banner("MAKE EXPORT")
    LOG.info(f"Mapping table : {config.schema}.{mapping_table}")
    LOG.info(f"export_to     : {export_to or '(NULL / blank)'}")
    LOG.info(
        "Excel filter  : "
        + (", ".join(sorted(excel_file_filter)) if excel_file_filter else "(all files)")
    )
    LOG.info(f"Output folder : {output_dir}")

    total_steps = 6
    connection = connect_database(config)

    try:
        with connection.cursor() as cursor:
            with LOG.step("Load template_mapping", 1, total_steps):
                mapping_rows = fetch_mapping_rows(cursor, mapping_table, config.schema)
                LOG.info(f"Active rows: {len(mapping_rows)}")

            with LOG.step("Filter mapping rows", 2, total_steps):
                mapping_rows = filter_mapping_rows_by_export_to(mapping_rows, export_to)
                LOG.info(f"After export_to filter : {len(mapping_rows)} rows")

                mapping_rows = filter_mapping_rows_by_excel_file(mapping_rows, excel_file_filter)
                LOG.info(f"After Excel file filter: {len(mapping_rows)} rows")

                if not mapping_rows:
                    LOG.warn("No mapping rows matched export filter -> stop")
                    return

                mapping_rows = inject_missing_union_target_rows(mapping_rows)

                rows_by_raw_file = group_mapping_rows_by_raw_file(mapping_rows, timestamp)
                file_group_map = build_output_file_group_map(mapping_rows, timestamp)
                rows_by_excel_file = group_mapping_rows_by_excel_file(mapping_rows)

                union_rows = sum(1 for r in mapping_rows if text_value(r.get("UNOIN", "")))
                LOG.info(f"UNION source rows      : {union_rows}")
                LOG.info(f"Raw output files       : {len(rows_by_raw_file)}")
                LOG.info(f"Combined Excel files   : {len(rows_by_excel_file)}")

            with LOG.step("Load datasets from database", 3, total_steps):
                raw_datasets = load_datasets(cursor, mapping_rows, config.schema)

            header_template_path = get_excel_header_template_path()
            header_template_workbook = (
                load_workbook(header_template_path)
                if header_template_path
                else None
            )

            #
            # EXPORT XLSX (per raw file — each gets its own merged datasets)
            #
            with LOG.step("Export raw XLSX files", 4, total_steps):
                export_raw_xlsx_table(
                    xlsx_dir,
                    rows_by_raw_file,
                    raw_datasets,
                    mapping_rows,
                    file_group_map,
                    header_template_workbook,
                )

            #
            # RAW CSV (per raw file — same effective datasets)
            #
            with LOG.step("Export raw CSV files", 5, total_steps):
                export_raw_csv_table(
                    csv_dir,
                    xlsx_dir,
                    rows_by_raw_file,
                    raw_datasets,
                    mapping_rows,
                    file_group_map,
                )

            #
            # EXPORT COMBINED WORKBOOKS (per excel file — each gets its own merged datasets)
            #
            with LOG.step("Export combined workbooks", 6, total_steps):
                export_combined_workbooks(
                    output_dir,
                    rows_by_excel_file,
                    raw_datasets,
                    mapping_rows,
                    get_excel_template_dir(),
                )

    finally:
        connection.close()
        LOG.summary(output_dir)


#
# CONFIG
#
def get_mapping_table_name() -> str:
    import os

    table_name = os.getenv(
        "TEMPLATE_MAPPING_TABLE",
        "template_mapping",
    ).strip()

    validate_identifier(table_name)

    return table_name

def get_output_dir() -> Path:
    import os

    path = Path(
        os.getenv("EXPORT_OUTPUT_DIR", "export")
    ).expanduser()

    return path if path.is_absolute() else BASE_DIR.parent / path


def get_excel_template_dir() -> Path | None:
    import os

    value = os.getenv(
        "EXCEL_TEMPLATE_DIR",
        "",
    ).strip()

    if not value:
        return None

    path = Path(value).expanduser()

    return path if path.is_absolute() else BASE_DIR.parent / path


def get_excel_header_template_path() -> Path | None:
    value = os.getenv(
        "EXCEL_HEADER_TEMPLATE_PATH",
        "",
    ).strip()

    if value:
        path = Path(value).expanduser()
        if not path.is_absolute():
            path = BASE_DIR.parent / path

        return path if path.exists() else None

    candidate = BASE_DIR.parent / "template" / "excel_header_template.xlsx"
    return candidate if candidate.exists() else None


def get_excel_file_filter() -> set[str]:
    import os

    value = os.getenv(
        "EXPORT_EXCEL_FILES",
        "",
    ).strip()

    if not value:
        return set()

    return {
        build_excel_output_file_name(file_name.strip())
        for file_name in value.split("|")
        if file_name.strip()
    }


def get_export_to() -> str:
    """template_mapping.export_to value to export. Empty = rows where export_to is NULL/blank."""
    import os

    return os.getenv("EXPORT_TO", "").strip()


#
# DATABASE
#
def fetch_mapping_rows(
    cursor,
    mapping_table: str,
    schema: str,
) -> list[dict]:
    cursor.execute(f"SELECT * FROM {qualified_identifier(schema, mapping_table)}")

    mapping_rows = []

    for row in cursor.fetchall():
        is_active = row.get("isActive", 1)
        if not is_active:
            continue

        database_name = text_value(
            row.get("DATABASE NAME")
        )

        if not database_name:
            continue

        validate_identifier(database_name)

        union_name = text_value(row.get("UNOIN", ""))
        if union_name:
            validate_identifier(union_name)

        mapping_rows.append(row)

    return mapping_rows


def inject_missing_union_target_rows(
    mapping_rows: list[dict],
) -> list[dict]:
    """Auto-create target rows for UNOIN values that have no matching DATABASE NAME row.

    When a row has UNOIN = X but no row exists with DATABASE NAME = X,
    synthesize a target row by copying the source row's sheet/file metadata
    and replacing DATABASE NAME with X and clearing UNOIN.
    The target Excel file is inferred from the UNOIN target name by finding
    rows in the non-UNION group that share the same AIS Template Excel File prefix,
    or falls back to copying the source row's Excel file metadata.
    """
    existing_db_names = {
        text_value(row.get("DATABASE NAME"))
        for row in mapping_rows
    }

    # Find rows that are union targets but have no own row yet
    injected = list(mapping_rows)
    seen_injected = set()

    for row in mapping_rows:
        union_name = text_value(row.get("UNOIN", ""))
        if not union_name:
            continue
        if union_name in existing_db_names:
            continue
        if union_name in seen_injected:
            continue

        seen_injected.add(union_name)

        # Find the target Excel file by looking for non-UNION rows whose
        # DATABASE NAME is referenced as UNOIN target elsewhere
        # Fall back: find a non-UNION row with the same EXCEL SHEET NAME
        target_excel_row = next(
            (
                r for r in mapping_rows
                if not text_value(r.get("UNOIN", ""))
                and text_value(r.get("EXCEL SHEET NAME")) == text_value(row.get("EXCEL SHEET NAME"))
            ),
            None,
        )

        synthetic = dict(row)
        synthetic["DATABASE NAME"] = union_name
        synthetic["UNOIN"] = ""

        if target_excel_row:
            synthetic["EXCEL File"] = target_excel_row["EXCEL File"]
            synthetic["AIS Template Excel File"] = target_excel_row["AIS Template Excel File"]
            synthetic["SHEET NO"] = target_excel_row.get("SHEET NO", row.get("SHEET NO"))
        else:
            # No matching row found — keep source Excel file as fallback
            pass

        injected.append(synthetic)
        LOG.info(
            f"Injected UNION target row: "
            f"{union_name} -> {text_value(synthetic['EXCEL File'])}"
        )

    return injected


def filter_mapping_rows_by_export_to(
    mapping_rows: list[dict],
    export_to: str,
) -> list[dict]:
    """Keep rows whose export_to matches (case-insensitive); empty export_to keeps NULL/blank rows."""
    wanted = export_to.casefold()

    def row_export_to(row: dict) -> str:
        for key, value in row.items():
            if str(key).strip().casefold() == "export_to":
                return text_value(value).casefold()
        return ""

    return [row for row in mapping_rows if row_export_to(row) == wanted]


def filter_mapping_rows_by_excel_file(
    mapping_rows: list[dict],
    excel_file_filter: set[str],
) -> list[dict]:
    if not excel_file_filter:
        return mapping_rows

    # Find UNION target view names from the filtered rows
    filtered = [
        row
        for row in mapping_rows
        if build_excel_output_file_name(
            text_value(row.get("EXCEL File"))
        ) in excel_file_filter
    ]

    union_targets = {
        text_value(row.get("UNOIN", ""))
        for row in filtered
        if text_value(row.get("UNOIN", ""))
    }

    if not union_targets:
        return filtered

    # Find which Excel files contain the UNION target views and add those rows too
    target_excel_files = {
        build_excel_output_file_name(text_value(row.get("EXCEL File")))
        for row in mapping_rows
        if text_value(row.get("DATABASE NAME")) in union_targets
    }

    expanded_filter = excel_file_filter | target_excel_files

    return [
        row
        for row in mapping_rows
        if build_excel_output_file_name(
            text_value(row.get("EXCEL File"))
        ) in expanded_filter
    ]


def database_object_exists(
    cursor,
    database_name: str,
    schema: str,
) -> bool:
    cursor.execute(
        """
        SELECT COUNT(*) AS cnt
        FROM INFORMATION_SCHEMA.TABLES
        WHERE TABLE_CATALOG = DB_NAME()
          AND TABLE_SCHEMA = %s
          AND TABLE_NAME = %s
        """,
        (schema, database_name),
    )

    result = cursor.fetchone()

    return result["cnt"] > 0


def load_datasets(
    cursor,
    mapping_rows: list[dict],
    schema: str,
) -> dict[str, tuple[list[str], list[dict]]]:
    """Load raw datasets for all views referenced in mapping_rows (no merging).

    UNION target views that don't exist in the DB are created as empty views
    (using the source view's structure) and tracked for cleanup afterwards.
    """
    datasets = {}

    # Build map: union_target -> source_view (for auto-creating missing targets)
    union_source_for: dict[str, str] = {}
    for row in mapping_rows:
        source = text_value(row.get("DATABASE NAME"))
        union_name = text_value(row.get("UNOIN", ""))
        if source and union_name:
            union_source_for[union_name] = source

    all_database_names = sorted({
        text_value(row.get("DATABASE NAME"))
        for row in mapping_rows
    } | set(union_source_for.keys()))

    temp_views: list[str] = []
    all_database_names = [name for name in all_database_names if name]
    total = len(all_database_names)
    total_rows = 0
    LOG.info(f"Views to load: {total}")

    for index, database_name in enumerate(all_database_names, start=1):
        progress = f"({index}/{total})"

        if not database_object_exists(cursor, database_name, schema):
            source = union_source_for.get(database_name)
            if source and database_object_exists(cursor, source, schema):
                cursor.execute(
                    f"CREATE VIEW {qualified_identifier(schema, database_name)} AS "
                    f"SELECT * FROM {qualified_identifier(schema, source)} WHERE 1=0"
                )
                temp_views.append(database_name)
                LOG.info(f"{progress} {database_name}: created temporary empty view (UNION target)")
            else:
                LOG.warn(f"{progress} {database_name}: database object not found -> skip")
                continue

        started_at = time.perf_counter()

        cursor.execute(f"SELECT * FROM {qualified_identifier(schema, database_name)}")

        columns = [column[0] for column in cursor.description]
        rows = cursor.fetchall()

        datasets[database_name] = (columns, rows)

        total_rows += len(rows)
        LOG.info(
            f"{progress} {database_name}: "
            f"{len(rows):,} rows, {len(columns)} cols "
            f"({format_duration(time.perf_counter() - started_at)})"
        )

    for view_name in temp_views:
        cursor.execute(f"DROP VIEW IF EXISTS {qualified_identifier(schema, view_name)}")
        LOG.info(f"Dropped temporary view: {view_name}")

    LOG.info(f"Loaded {len(datasets)}/{total} views, {total_rows:,} rows total")

    return datasets


def build_effective_datasets(
    mapping_rows: list[dict],
    raw_datasets: dict[str, tuple[list[str], list[dict]]],
    all_mapping_rows: list[dict] | None = None,
    notes: dict[str, list[str]] | None = None,
) -> dict[str, tuple[list[str], list[dict]]]:
    """Return datasets keyed by effective name for a specific set of mapping rows.

    When `notes` is given, UNION / check_duplicate results are collected there
    (keyed by target view) instead of being logged line by line.

    UNION rows (rows where UNOIN is set) are looked up from all_mapping_rows so
    that union merging works even when mapping_rows has already filtered them out.
    """
    # Start with copies of the raw datasets referenced by these rows
    effective: dict[str, tuple[list[str], list[dict]]] = {}
    for row in mapping_rows:
        key = text_value(row.get("DATABASE NAME"))
        if key and key in raw_datasets and key not in effective:
            cols, rows = raw_datasets[key]
            effective[key] = (cols, list(rows))

    # Find union rows that target any of the databases in this export set
    target_names = set(effective.keys())
    union_source_rows = [
        row for row in (all_mapping_rows or [])
        if text_value(row.get("UNOIN", "")) in target_names
    ]

    for row in union_source_rows:
        source_name = text_value(row.get("DATABASE NAME"))
        union_name = text_value(row.get("UNOIN", ""))
        if source_name not in raw_datasets or union_name not in effective:
            continue

        src_columns, src_rows = raw_datasets[source_name]
        tgt_columns, tgt_rows = effective[union_name]

        aligned_rows = align_union_rows(
            source_name, src_columns, src_rows, union_name, tgt_columns
        )
        if aligned_rows is None:
            continue

        merged = list(tgt_rows) + aligned_rows
        effective[union_name] = (tgt_columns, merged)

        if notes is not None:
            notes.setdefault(union_name, []).append(f"UNION +{len(src_rows):,} {source_name}")
        else:
            LOG.info(
                f"UNION {source_name} (+{len(src_rows):,} rows) "
                f"-> {union_name} (total {len(merged):,} rows)"
            )

    # Remove fully-duplicated rows from UNION targets when check_duplicate = 1
    # (set on the target's own row or on any UNION source row pointing to it).
    merged_targets = {text_value(row.get("UNOIN", "")) for row in union_source_rows}
    dedupe_targets = {
        name for name in merged_targets
        if name in effective and any(
            is_check_duplicate(row)
            and name in (text_value(row.get("DATABASE NAME")), text_value(row.get("UNOIN", "")))
            for row in [*mapping_rows, *union_source_rows]
        )
    }
    for name in sorted(dedupe_targets):
        columns, rows = effective[name]
        deduped = remove_duplicate_rows(columns, rows)
        effective[name] = (columns, deduped)
        if notes is not None:
            notes.setdefault(name, []).append(f"dup -{len(rows) - len(deduped):,}")
        else:
            LOG.info(
                f"check_duplicate: {name} removed {len(rows) - len(deduped)} duplicate rows "
                f"(total {len(deduped)} rows)"
            )

    return effective


def is_check_duplicate(row: dict) -> bool:
    """True when template_mapping.check_duplicate is 1 (column name matched case-insensitively)."""
    for key, value in row.items():
        if str(key).strip().lower() == "check_duplicate":
            return text_value(value) in {"1", "1.0", "True", "true"}
    return False


def remove_duplicate_rows(columns: list[str], rows: list[dict]) -> list[dict]:
    """Drop rows whose values match an earlier row in every column, keeping the first."""
    seen: set[tuple] = set()
    result = []
    for row in rows:
        key = tuple(text_value(row.get(col)) for col in columns)
        if key in seen:
            continue
        seen.add(key)
        result.append(row)
    return result


def align_union_rows(
    source_name: str,
    src_columns: list[str],
    src_rows: list[dict],
    union_name: str,
    tgt_columns: list[str],
) -> list[dict] | None:
    """Re-key UNION source rows to the target's columns (matched by name, case-insensitive).

    Target columns missing from the source are left blank. Returns None (skip the merge)
    when the two views share no column names, since the rows could not be placed.
    """
    src_by_key = {str(c).strip().lower(): c for c in src_columns}
    column_map = {
        tgt: src_by_key.get(str(tgt).strip().lower())
        for tgt in tgt_columns
    }
    matched_sources = {src for src in column_map.values() if src is not None}

    if not matched_sources:
        LOG.warn(
            f"skip UNION {source_name} -> {union_name}: no matching column names "
            f"(source: {list(src_columns)}; target: {list(tgt_columns)})"
        )
        return None

    missing = [tgt for tgt, src in column_map.items() if src is None]
    dropped = [c for c in src_columns if c not in matched_sources]
    if missing or dropped:
        LOG.warn(
            f"UNION {source_name} -> {union_name} column mismatch"
            f"{f'; blank in target: {missing}' if missing else ''}"
            f"{f'; dropped from source: {dropped}' if dropped else ''}"
        )

    return [
        {tgt: (row.get(src) if src is not None else None) for tgt, src in column_map.items()}
        for row in src_rows
    ]


#
# GROUPING
#
def group_mapping_rows_by_raw_file(
    mapping_rows: list[dict],
    timestamp: str,
) -> dict[str, list[dict]]:
    rows_by_file = defaultdict(list)

    for row in mapping_rows:
        # Rows with UNOIN contribute data to the union target — skip their own file
        if text_value(row.get("UNOIN", "")):
            continue

        output_file = build_output_file_name(
            text_value(row["Raw data Output File"]),
            timestamp,
        )

        rows_by_file[output_file].append(row)

    return dict(rows_by_file)


def build_output_file_group_map(
    mapping_rows: list[dict],
    timestamp: str,
) -> dict[str, str]:
    result = {}
    for row in mapping_rows:
        if text_value(row.get("UNOIN", "")):
            continue

        output_file = build_output_file_name(
            text_value(row["Raw data Output File"]),
            timestamp,
        )
        group = sanitize_file_name(text_value(row.get("AIS Template Excel File", "")))
        if output_file and group:
            result[output_file] = group
    return result


def group_mapping_rows_by_excel_file(
    mapping_rows: list[dict],
) -> dict[str, list[dict]]:
    rows_by_file = defaultdict(list)

    for row in mapping_rows:
        # Rows with UNOIN contribute data to the union target — skip their own Excel file
        if text_value(row.get("UNOIN", "")):
            continue

        excel_file = build_excel_output_file_name(
            text_value(row["EXCEL File"])
        )

        if not excel_file:
            continue

        rows_by_file[excel_file].append(row)

    return {
        file_name: sorted(
            rows,
            key=sheet_sort_key,
        )
        for file_name, rows in rows_by_file.items()
    }


def sheet_sort_key(row: dict) -> tuple[int, str]:
    try:
        sheet_no = int(
            str(row.get("SHEET NO", "")).strip()
        )
    except ValueError:
        sheet_no = 999999

    return (
        sheet_no,
        text_value(row.get("EXCEL SHEET NAME")),
    )


#
# FILE NAME
#
def build_output_file_name(
    raw_output_file: str,
    timestamp: str,
) -> str:
    return (
        build_base_output_name(
            raw_output_file,
            timestamp,
        )
        + ".xlsx"
    )


def build_csv_output_file_name(
    raw_output_file: str,
    timestamp: str,
) -> str:
    return (
        build_base_output_name(
            raw_output_file,
            timestamp,
        )
        + ".csv"
    )


def build_excel_output_file_name(
    excel_file: str,
) -> str:
    file_name = sanitize_file_name(excel_file)

    if not file_name:
        return ""

    if not file_name.lower().endswith(".xlsx"):
        file_name += ".xlsx"

    return file_name


def build_base_output_name(
    raw_output_file: str,
    timestamp: str,
) -> str:
    file_name = raw_output_file.strip()

    file_name = file_name.replace(
        "<ddmmyyyyhhmiss>",
        timestamp,
    )

    if file_name.lower().endswith(".csv"):
        file_name = file_name[:-4]

    return sanitize_file_name(file_name)


def sanitize_file_name(file_name: str) -> str:
    return re.sub(
        r'[<>:"/\\|?*]+',
        "_",
        file_name,
    ).strip()


#
# EXPORT XLSX
#
def export_workbook(
    output_path: Path,
    rows: list[dict],
    datasets: dict[str, tuple[list[str], list[dict]]],
    sheet_name_column: str,
    header_template_workbook=None,
) -> list[dict]:
    """Write one raw workbook. Returns one result dict per mapping row:
    {sheet, view, rows, seconds, status}."""
    workbook = Workbook()

    default_sheet = workbook.active
    workbook.remove(default_sheet)

    used_sheet_names = set()
    results: list[dict] = []

    for row in rows:
        sheet_started_at = time.perf_counter()
        database_name = text_value(
            row["DATABASE NAME"]
        )
        union_name = text_value(row.get("UNOIN", ""))
        # When UNION is set, data was merged into the union target; look it up there
        effective_name = union_name if union_name else database_name
        requested_sheet = clean_sheet_name(text_value(row[sheet_name_column]))

        if effective_name not in datasets:
            LOG.warn(f"{output_path.name}: missing dataset {effective_name} -> skip sheet")
            results.append({"sheet": requested_sheet, "view": effective_name,
                            "rows": None, "seconds": 0.0, "status": "SKIP missing view"})
            continue

        if dataset_exceeds_xlsx_row_limit(datasets[effective_name]):
            LOG.warn(
                f"{output_path.name}: skip XLSX sheet for {database_name}: "
                f"{dataset_row_count(datasets[effective_name]):,} data rows exceed "
                f"the Excel limit of {MAX_XLSX_ROWS - 1:,}. CSV export continues."
            )
            results.append({"sheet": requested_sheet, "view": effective_name,
                            "rows": dataset_row_count(datasets[effective_name]),
                            "seconds": 0.0, "status": "SKIP > Excel limit (CSV only)"})
            continue

        sheet_name = unique_sheet_name(requested_sheet, used_sheet_names)

        worksheet = workbook.create_sheet(
            title=sheet_name
        )

        header_template_sheet_name = text_value(
            row.get("EXCEL HEADER TEMPLATE")
        )

        if header_template_workbook and header_template_sheet_name:
            row_count = write_dataset_to_template_worksheet(
                worksheet,
                datasets[effective_name],
                header_template_workbook,
                header_template_sheet_name,
            )
        else:
            row_count = write_dataset_to_worksheet(
                worksheet,
                datasets[effective_name],
            )

        results.append({"sheet": sheet_name, "view": effective_name, "rows": row_count,
                        "seconds": time.perf_counter() - sheet_started_at, "status": ""})

    if not workbook.sheetnames:
        return results

    workbook.save(output_path)

    return results


def export_raw_xlsx_table(
    xlsx_dir: Path,
    rows_by_raw_file: dict[str, list[dict]],
    raw_datasets: dict[str, tuple[list[str], list[dict]]],
    all_mapping_rows: list[dict],
    file_group_map: dict[str, str],
    header_template_workbook,
) -> None:
    """STEP 4: export every raw XLSX file and log one table row per sheet."""
    total_files = len(rows_by_raw_file)
    sheet_column = "Template File(Sheet Name)"

    def effective_view(row: dict) -> str:
        return text_value(row.get("UNOIN", "")) or text_value(row.get("DATABASE NAME"))

    table = LiveTable([
        ("#", [f"{total_files}/{total_files}"], ">", 9),
        ("File", list(rows_by_raw_file), "<", 45),
        ("Sheet", [clean_sheet_name(text_value(r.get(sheet_column)))
                   for rows in rows_by_raw_file.values() for r in rows], "<", 31),
        ("View", [effective_view(r) for rows in rows_by_raw_file.values() for r in rows], "<", 40),
        ("Rows", ["9,999,999"], ">", 11),
        ("Sheet time", ["59m 59.999s"], ">", 12),
        ("File time", ["59m 59.999s"], ">", 12),
        ("Note", [], "<", 0),
    ])

    total_rows = 0
    total_sheets = 0
    with LOG.quiet():
        table.header()
        for index, (output_file, rows) in enumerate(rows_by_raw_file.items(), start=1):
            group = file_group_map.get(output_file, "")
            output_path = (xlsx_dir / group / output_file) if group else (xlsx_dir / output_file)
            output_path.parent.mkdir(parents=True, exist_ok=True)

            started_at = time.perf_counter()
            notes: dict[str, list[str]] = {}
            datasets = build_effective_datasets(rows, raw_datasets, all_mapping_rows, notes)
            results = export_workbook(output_path, rows, datasets, sheet_column, header_template_workbook)
            file_seconds = time.perf_counter() - started_at
            LOG.record(output_file, file_seconds)

            if not results:
                table.row([f"{index}/{total_files}", output_file, "", "", "", "",
                           format_duration(file_seconds), "no sheets"])
                continue

            for position, result in enumerate(results):
                first = position == 0
                note = ", ".join(filter(None, [result["status"], *notes.get(result["view"], [])]))
                if result["rows"] is not None and not result["status"]:
                    total_rows += result["rows"]
                    total_sheets += 1
                table.row([
                    f"{index}/{total_files}" if first else "",
                    output_file if first else "",
                    result["sheet"],
                    result["view"],
                    "-" if result["rows"] is None else f"{result['rows']:,}",
                    format_duration(result["seconds"]) if not result["status"] else "-",
                    format_duration(file_seconds) if first else "",
                    note,
                ])
        table.footer(["", f"{total_files} files", f"{total_sheets} sheets", "",
                      f"{total_rows:,}", "", "", ""])


def write_dataset_to_worksheet(
    worksheet,
    dataset: tuple[list[str], list[dict]],
) -> int:
    from openpyxl.styles import Alignment
    from openpyxl.utils import get_column_letter
    from wcwidth import wcswidth

    columns, rows = dataset

    wrap_alignment = Alignment(
        wrap_text=True,
        vertical="top",
    )

    column_widths = []

    #
    # HEADER
    #
    for column_index, column in enumerate(
        columns,
        start=1,
    ):
        cell = worksheet.cell(
            row=1,
            column=column_index,
        )

        cell.value = (
            "" if column is None
            else str(column)
        )

        cell.data_type = "s"
        cell.number_format = "@"
        cell.alignment = wrap_alignment

        width = max(
            wcswidth(str(column)),
            10,
        )

        column_widths.append(width)

    #
    # DATA
    #
    row_count = 0

    for row_index, row in enumerate(
        rows,
        start=2,
    ):
        max_lines = 1

        for column_index, column in enumerate(
            columns,
            start=1,
        ):
            value = excel_text_value(
                row[column]
            )

            cell = worksheet.cell(
                row=row_index,
                column=column_index,
            )

            text = (
                "" if value is None
                else str(value)
            )

            cell.value = text
            cell.data_type = "s"
            cell.number_format = "@"
            cell.alignment = wrap_alignment

            lines = text.splitlines() or [""]

            line_width = max(
                wcswidth(line)
                for line in lines
            )

            column_widths[column_index - 1] = max(
                column_widths[column_index - 1],
                min(line_width, 80),
            )

            max_lines = max(
                max_lines,
                len(lines),
            )

        worksheet.row_dimensions[row_index].height = (
            max_lines * 20
        )

        row_count += 1

    #
    # COLUMN WIDTH
    #
    for index, width in enumerate(
        column_widths,
        start=1,
    ):
        worksheet.column_dimensions[
            get_column_letter(index)
        ].width = min(width + 4, 100)

    # Finalize formatting: ensure all columns are text and auto-size
    force_text_and_autosize(worksheet, max_width=150)

    return row_count


#
# XLSX -> CSV
#
def export_raw_csv_table(
    csv_dir: Path,
    xlsx_dir: Path,
    rows_by_file: dict[str, list[dict]],
    raw_datasets: dict[str, tuple[list[str], list[dict]]],
    all_mapping_rows: list[dict],
    file_group_map: dict[str, str] | None = None,
) -> None:
    """STEP 5: write one CSV per raw output file and log one table row per file."""
    total_files = len(rows_by_file)
    csv_names = [Path(name).stem + ".csv" for name in rows_by_file]
    source_names = [
        text_value(rows[0].get("UNOIN", "")) or text_value(rows[0].get("DATABASE NAME"))
        for rows in rows_by_file.values()
    ]

    table = LiveTable([
        ("#", [f"{total_files}/{total_files}"], ">", 9),
        ("CSV file", csv_names, "<", 45),
        ("Source", source_names + ["xlsx (first sheet)"], "<", 40),
        ("Rows", ["9,999,999"], ">", 11),
        ("Time", ["59m 59.999s"], ">", 12),
        ("Note", [], "<", 0),
    ])

    total_rows = 0
    with LOG.quiet():
        table.header()
        for index, (xlsx_file_name, mapping_rows) in enumerate(rows_by_file.items(), start=1):
            started_at = time.perf_counter()
            group = (file_group_map or {}).get(xlsx_file_name, "")
            xlsx_path = (xlsx_dir / group / xlsx_file_name) if group else (xlsx_dir / xlsx_file_name)

            csv_file_name = Path(xlsx_file_name).stem + ".csv"
            csv_subdir = (csv_dir / group) if group else csv_dir
            csv_subdir.mkdir(parents=True, exist_ok=True)
            csv_path = csv_subdir / csv_file_name

            row_count = None
            source = ""
            note_parts: list[str] = []

            if len(mapping_rows) == 1:
                database_name = text_value(mapping_rows[0]["DATABASE NAME"])
                union_name = text_value(mapping_rows[0].get("UNOIN", ""))
                effective_name = union_name if union_name else database_name
                notes: dict[str, list[str]] = {}
                datasets = build_effective_datasets(mapping_rows, raw_datasets, all_mapping_rows, notes)
                dataset = datasets.get(effective_name)
                note_parts += notes.get(effective_name, [])

                if dataset is not None:
                    row_count = write_csv_from_dataset(csv_path, dataset)
                    source = effective_name
                elif xlsx_path.exists():
                    row_count = convert_xlsx_to_csv(xlsx_path, csv_path)
                    source = "xlsx"
                else:
                    LOG.warn(f"Skip missing workbook and dataset: {xlsx_file_name}")
                    note_parts.insert(0, "SKIP missing workbook and dataset")
            # Fall back to workbook-based conversion for multi-sheet raw workbooks.
            elif xlsx_path.exists():
                row_count = convert_xlsx_to_csv(xlsx_path, csv_path)
                source = "xlsx (first sheet)"
            else:
                LOG.warn(f"Skip missing workbook: {xlsx_file_name}")
                note_parts.insert(0, "SKIP missing workbook")

            seconds = time.perf_counter() - started_at
            LOG.record(csv_file_name, seconds)
            total_rows += row_count or 0

            table.row([
                f"{index}/{total_files}",
                csv_file_name,
                source or "-",
                "-" if row_count is None else f"{row_count:,}",
                format_duration(seconds),
                ", ".join(note_parts),
            ])
        table.footer(["", f"{total_files} files", "", f"{total_rows:,}", "", ""])


def write_csv_from_dataset(
    csv_path: Path,
    dataset: tuple[list[str], list[dict]],
) -> int:
    columns, rows = dataset
    row_count = 0

    with csv_path.open(
        "w",
        newline="",
        encoding="utf-8-sig",
    ) as csv_file:
        writer = csv.writer(csv_file)

        writer.writerow([
            "" if column is None else str(column)
            for column in columns
        ])

        row_count += 1

        for row in rows:
            writer.writerow([
                "" if row.get(column) is None else str(row.get(column))
                for column in columns
            ])
            row_count += 1

    return row_count - 1  # data rows (exclude header)


def force_text_and_autosize(worksheet, max_width: int = 150) -> None:
    """Convert writable cells to text and auto-size columns (safe for merged cells).

    This intentionally does NOT delete any rows or modify merged ranges; it
    only sets `data_type` and `number_format` on non-merged placeholder cells
    and computes column widths based on visible text.
    """
    from openpyxl.utils import get_column_letter
    try:
        from wcwidth import wcswidth
    except Exception:
        def wcswidth(s):
            return len(s or "")

    # Compute widths and set text format where possible
    column_widths: dict[int, int] = {}

    try:
        from openpyxl.cell.cell import MergedCell
    except Exception:
        MergedCell = None

    for cell in list(worksheet._cells.values()):
        if MergedCell is not None and isinstance(cell, MergedCell):
            continue

        text = "" if cell.value is None else str(cell.value)
        col_index = cell.column
        width = max(1, wcswidth(text))
        prev = column_widths.get(col_index, 0)
        column_widths[col_index] = max(prev, min(width, max_width))

        try:
            cell.data_type = "s"
            cell.number_format = "@"
        except Exception:
            pass

    for col_index, width in column_widths.items():
        letter = get_column_letter(col_index)
        worksheet.column_dimensions[letter].width = min(width + 4, max_width)

    # if column_widths:
    #     print(f"Auto-sized {len(column_widths)} columns (max {max_width})")


def remove_first_row_for_template(worksheet) -> None:
    """Remove the first row by shifting rows 2..N up one row.

    This preserves merged ranges, styles and values by:
    - collecting merged ranges that include or are below row 2,
    - unmerging all ranges, copying cells from row r -> r-1 for r>=2,
    - deleting the final row, and re-applying adjusted merged ranges.
    """
    from openpyxl.utils import get_column_letter

    max_row = worksheet.max_row
    max_col = worksheet.max_column

    if max_row < 2:
        return

    # Collect merged ranges that should be shifted up
    shifted = []
    for mr in list(worksheet.merged_cells.ranges):
        # Only consider merges that touch row 2 or below (header template area)
        if mr.max_row >= 2:
            new_min_row = max(1, mr.min_row - 1)
            new_max_row = mr.max_row - 1
            shifted.append((mr.min_col, mr.max_col, new_min_row, new_max_row))

    # Unmerge all to make copying safe
    for mr in list(worksheet.merged_cells.ranges):
        try:
            worksheet.unmerge_cells(str(mr))
        except Exception:
            pass

    # Copy cells from row 2..max_row to row 1..max_row-1
    for r in range(2, max_row + 1):
        for c in range(1, max_col + 1):
            src = worksheet.cell(row=r, column=c)
            dst = worksheet.cell(row=r - 1, column=c)
            copy_cell(src, dst)

    # Delete the now-unused last row
    try:
        worksheet.delete_rows(max_row, 1)
    except Exception:
        pass

    # Re-apply shifted merges
    for min_col, max_col, min_row, max_row in shifted:
        # validate range
        if min_row <= max_row:
            try:
                worksheet.merge_cells(
                    f"{get_column_letter(min_col)}{min_row}:{get_column_letter(max_col)}{max_row}"
                )
            except Exception:
                pass

    LOG.info("Removed first row for template sheet (shifted content up)")


def finalize_worksheet_formatting(worksheet, start_row: int = 1, max_width: int = 150) -> None:
    """Apply final formatting to worksheet:
    - If row 1 is empty across all columns, delete it.
    - Set all cells to text format.
    - Auto-size columns based on visible values (max width cap).
    """
    from openpyxl.utils import get_column_letter
    try:
        from wcwidth import wcswidth
    except Exception:
        def wcswidth(s):
            return len(s or "")

    # If first row (row 1) is entirely empty, remove it.
    first_row_cells = next(worksheet.iter_rows(min_row=1, max_row=1), None)
    first_row_values = []
    if first_row_cells:
        for cell in first_row_cells:
            val = cell.value
            first_row_values.append(val)

    if first_row_values and all((v is None or str(v).strip() == "") for v in first_row_values):
        # delete first row (safe for merged cells/row dimensions)
        worksheet.delete_rows(1, 1)
        LOG.info("Removed empty first row")

    # Ensure all cells are text and compute column widths
    column_widths: dict[int, int] = {}
    for row in worksheet.iter_rows(min_row=1, max_row=worksheet.max_row):
        for cell in row:
            # Compute width from value first
            text = "" if cell.value is None else str(cell.value)
            col_index = cell.column
            width = max(1, wcswidth(text))
            prev = column_widths.get(col_index, 0)
            column_widths[col_index] = max(prev, min(width, max_width))

            # Skip applying writable properties to merged placeholder cells
            try:
                from openpyxl.cell.cell import MergedCell
            except Exception:
                MergedCell = None

            if MergedCell is not None and isinstance(cell, MergedCell):
                continue

            # Set as text (skip merged cell placeholders)
            try:
                cell.data_type = "s"
                cell.number_format = "@"
            except Exception:
                # some cell objects are read-only in certain cases
                pass

    # Apply column widths
    for col_index, width in column_widths.items():
        letter = get_column_letter(col_index)
        worksheet.column_dimensions[letter].width = min(width + 4, max_width)
    # if column_widths:
    #     print(f"Auto-sized {len(column_widths)} columns (max {max_width})")


def convert_xlsx_to_csv(
    xlsx_path: Path,
    csv_path: Path,
    sheet_name: str | None = None,
) -> int:
    workbook = load_workbook(
        xlsx_path,
        data_only=True,
    )

    worksheet = (
        workbook[sheet_name]
        if sheet_name
        else workbook.active
    )

    row_count = 0

    with csv_path.open(
        "w",
        newline="",
        encoding="utf-8-sig",
    ) as csv_file:
        writer = csv.writer(csv_file)

        for row in worksheet.iter_rows(values_only=True):
            writer.writerow([
                ""
                if value is None
                else str(value)
                for value in row
            ])

            row_count += 1

    return max(row_count - 1, 0)  # data rows (exclude header)


#
# COMBINED WORKBOOK
#
def export_combined_workbooks(
    output_dir: Path,
    rows_by_excel_file: dict[str, list[dict]],
    raw_datasets: dict[str, tuple[list[str], list[dict]]],
    all_mapping_rows: list[dict],
    template_dir: Path | None,
) -> None:
    header_template_path = get_excel_header_template_path()
    header_template_workbook = (
        load_workbook(header_template_path)
        if header_template_path
        else None
    )

    total_files = len(rows_by_excel_file)
    for index, (excel_file, rows) in enumerate(rows_by_excel_file.items(), start=1):
        with LOG.step(excel_file, index, total_files):
            export_combined_workbook(
                output_dir / excel_file,
                excel_file,
                rows,
                build_effective_datasets(rows, raw_datasets, all_mapping_rows),
                template_dir,
                header_template_workbook,
            )


def export_combined_workbook(
    output_path: Path,
    excel_file: str,
    rows: list[dict],
    datasets: dict[str, tuple[list[str], list[dict]]],
    template_dir: Path | None,
    header_template_workbook,
) -> None:

    template_path = find_template_path(
        template_dir,
        excel_file,
    )

    if template_path:
        LOG.info(f"Template: {template_path}")
        workbook = load_workbook(template_path)
    else:
        workbook = Workbook()

        if workbook.active:
            workbook.remove(workbook.active)

    used_sheet_names = set(workbook.sheetnames)
    sheet_total = len(rows)

    for sheet_index, row in enumerate(rows, start=1):
        sheet_progress = f"({sheet_index}/{sheet_total})"
        database_name = text_value(
            row["DATABASE NAME"]
        )
        union_name = text_value(row.get("UNOIN", ""))
        effective_name = union_name if union_name else database_name

        if effective_name not in datasets:
            LOG.warn(f"{excel_file} {sheet_progress}: missing dataset {effective_name} -> skip sheet")
            continue

        sheet_name = clean_sheet_name(
            text_value(
                row["EXCEL SHEET NAME"]
            )
        )
        sheet_started_at = time.perf_counter()

        if dataset_exceeds_xlsx_row_limit(datasets[effective_name]):
            csv_sheet_name = unique_sheet_name(
                csv_placeholder_sheet_name(sheet_name),
                used_sheet_names,
            )
            workbook.create_sheet(title=csv_sheet_name)
            LOG.warn(
                f"{excel_file}: skip sheet {sheet_name}: "
                f"{dataset_row_count(datasets[effective_name]):,} data rows exceed "
                f"the Excel limit. Created blank sheet {csv_sheet_name!r}; use CSV."
            )
            continue

        worksheet = get_or_create_worksheet(
            workbook,
            sheet_name,
            used_sheet_names,
        )

        header_template_sheet_name = text_value(
            row.get("EXCEL HEADER TEMPLATE")
        )

        if header_template_workbook and header_template_sheet_name:
            row_count = write_dataset_to_template_worksheet(
                worksheet,
                datasets[effective_name],
                header_template_workbook,
                header_template_sheet_name,
            )
        elif template_path:
            row_count = write_dataset_to_template_worksheet(
                worksheet,
                datasets[effective_name],
                None,
                "",
            )
        else:
            row_count = write_dataset_to_worksheet(
                worksheet,
                datasets[effective_name],
            )

        LOG.info(
            f"{sheet_progress} {effective_name} -> sheet '{worksheet.title}': "
            f"{row_count:,} rows ({format_duration(time.perf_counter() - sheet_started_at)})"
        )

    if not workbook.sheetnames:
        LOG.info("No sheets -> skip file")
        return

    workbook.save(output_path)

    LOG.info(f"Saved: {output_path}")


def find_template_path(
    template_dir: Path | None,
    excel_file: str,
) -> Path | None:
    if not template_dir:
        return None

    path = template_dir / excel_file

    return path if path.exists() else None


def get_or_create_worksheet(
    workbook,
    sheet_name: str,
    used_sheet_names: set[str],
):
    if sheet_name in workbook.sheetnames:
        used_sheet_names.add(sheet_name)
        return workbook[sheet_name]

    unique_name = unique_sheet_name(
        sheet_name,
        used_sheet_names,
    )

    return workbook.create_sheet(
        title=unique_name
    )


def dataset_row_count(dataset: tuple[list[str], list[dict]]) -> int:
    return len(dataset[1])


def dataset_exceeds_xlsx_row_limit(dataset: tuple[list[str], list[dict]]) -> bool:
    """Return whether a plain XLSX sheet would exceed Excel's row limit."""
    return dataset_row_count(dataset) + 1 > MAX_XLSX_ROWS


def csv_placeholder_sheet_name(sheet_name: str) -> str:
    """Keep the ` use csv` suffix even when the source name is 31 characters."""
    suffix = " use csv"
    return clean_sheet_name(sheet_name)[: 31 - len(suffix)] + suffix


#
# TEMPLATE
#
def write_dataset_to_template_worksheet(
    worksheet,
    dataset: tuple[list[str], list[dict]],
    header_template_workbook,
    header_template_sheet_name: str,
) -> int:
    data_start_row = infer_template_data_start_row(
        worksheet
    )

    if (
        header_template_workbook
        and header_template_sheet_name
    ):
        data_start_row = copy_header_rows_from_excel_header_template(
            worksheet,
            header_template_workbook,
            header_template_sheet_name,
            dataset[0],
        )

    clear_rows_from(
        worksheet,
        data_start_row,
    )

    row_count = write_dataset_rows(
        worksheet,
        dataset,
        data_start_row,
        include_header=False,
    )

    format_merged_range_borders(worksheet)

    # Ensure existing cells are text and autosized (safe operation)
    force_text_and_autosize(worksheet, max_width=150)

    return row_count


def copy_header_rows_from_excel_header_template(
    worksheet,
    header_template_workbook,
    header_template_sheet_name: str,
    target_columns: list[str],
) -> int:
    if header_template_sheet_name not in header_template_workbook.sheetnames:
        LOG.warn(
            f"Skip missing header template sheet: "
            f"{header_template_sheet_name}"
        )
        return infer_template_data_start_row(worksheet)

    source_ws = header_template_workbook[
        header_template_sheet_name
    ]

    source_header_end = 1
    for row_index in range(2, source_ws.max_row + 1):
        row_has_value = any(
            cell.value is not None
            for cell in source_ws[row_index]
        )

        if row_has_value:
            source_header_end = row_index
            continue

        if source_header_end > 1:
            break

    if source_header_end <= 1:
        return 2

    column_map = build_header_column_map(
        source_ws,
        target_columns,
    )

    if not column_map:
        return 2

    clear_rows_from(
        worksheet,
        1,
    )
    clear_merged_cells_in_range(
        worksheet,
        1,
        source_header_end - 1,
    )

    for source_row in range(2, source_header_end + 1):
        target_row = source_row - 1
        row_dim = source_ws.row_dimensions.get(source_row)
        if row_dim is not None and row_dim.height is not None:
            worksheet.row_dimensions[target_row].height = (
                row_dim.height
            )

        for source_col, target_col in column_map.items():
            source_cell = source_ws.cell(
                row=source_row,
                column=source_col,
            )
            target_cell = worksheet.cell(
                row=target_row,
                column=target_col,
            )

            copy_cell(source_cell, target_cell)

    copy_header_merge_ranges(
        source_ws,
        worksheet,
        source_header_end,
        column_map,
    )
    copy_column_dimensions(
        source_ws,
        worksheet,
        column_map,
    )

    return source_header_end


def build_header_column_map(
    header_ws,
    target_columns: list[str],
) -> dict[int, int]:
    normalized_targets: dict[str, list[int]] = {}

    for index, column in enumerate(target_columns, start=1):
        normalized = normalize_header_key(column)
        if not normalized:
            continue

        normalized_targets.setdefault(
            normalized,
            [],
        ).append(index)

    column_map: dict[int, int] = {}
    used_targets: set[int] = set()

    for source_col in range(1, header_ws.max_column + 1):
        normalized = normalize_header_key(
            header_ws.cell(
                row=1,
                column=source_col,
            ).value
        )

        if not normalized:
            continue

        candidates = normalized_targets.get(normalized)
        if not candidates:
            continue

        target_index = next(
            (
                candidate
                for candidate in candidates
                if candidate not in used_targets
            ),
            None,
        )

        if target_index is None:
            target_index = candidates[0]

        column_map[source_col] = target_index
        used_targets.add(target_index)

    return column_map


def normalize_header_key(value) -> str:
    return (
        ""
        if value is None
        else str(value).strip().lower()
    )


def copy_cell(source_cell, target_cell) -> None:
    target_cell.value = source_cell.value
    target_cell.data_type = source_cell.data_type
    target_cell.number_format = source_cell.number_format
    target_cell.font = copy(source_cell.font)
    target_cell.border = copy(source_cell.border)
    target_cell.fill = copy(source_cell.fill)
    target_cell.alignment = copy(source_cell.alignment)
    target_cell.protection = copy(source_cell.protection)

    if source_cell.comment:
        target_cell.comment = copy(source_cell.comment)

    if source_cell.hyperlink:
        target_cell.hyperlink = source_cell.hyperlink


def clear_merged_cells_in_range(
    worksheet,
    start_row: int,
    end_row: int,
) -> None:
    # Drop the merge definition only. openpyxl's unmerge_cells() deletes the
    # covered cells and raises KeyError when delete_rows() already removed them
    # (delete_rows does not update merged ranges).
    for merged_range in list(worksheet.merged_cells.ranges):
        if (
            merged_range.min_row <= end_row
            and merged_range.max_row >= start_row
        ):
            worksheet.merged_cells.remove(merged_range)


def copy_header_merge_ranges(
    source_ws,
    target_ws,
    source_header_end: int,
    column_map: dict[int, int],
) -> None:
    for merged_range in source_ws.merged_cells.ranges:
        if (
            merged_range.min_row < 2
            or merged_range.max_row > source_header_end
        ):
            continue

        source_columns = list(
            range(
                merged_range.min_col,
                merged_range.max_col + 1,
            )
        )
        mapped_columns = [
            column_map.get(col)
            for col in source_columns
        ]

        if any(col is None for col in mapped_columns):
            continue

        mapped_columns = sorted(set(mapped_columns))
        if (
            mapped_columns
            != list(range(
                min(mapped_columns),
                max(mapped_columns) + 1,
            ))
        ):
            continue

        target_min_row = merged_range.min_row - 1
        target_max_row = merged_range.max_row - 1

        if target_min_row < 1:
            continue

        target_range = (
            f"{get_column_letter(min(mapped_columns))}"
            f"{target_min_row}:"
            f"{get_column_letter(max(mapped_columns))}"
            f"{target_max_row}"
        )

        target_ws.merge_cells(target_range)


def format_merged_range_borders(worksheet) -> None:
    for merged_range in worksheet.merged_cells.ranges:
        merged_range.format()


def copy_column_dimensions(
    source_ws,
    target_ws,
    column_map: dict[int, int],
) -> None:
    for source_col, target_col in column_map.items():
        source_letter = get_column_letter(source_col)
        target_letter = get_column_letter(target_col)
        source_dim = source_ws.column_dimensions.get(
            source_letter
        )

        if (
            source_dim is None
            or source_dim.width is None
        ):
            continue

        target_ws.column_dimensions[
            target_letter
        ].width = source_dim.width


def infer_template_data_start_row(
    worksheet,
) -> int:
    if not worksheet.merged_cells.ranges:
        return 2

    return (
        max(
            cell_range.max_row
            for cell_range
            in worksheet.merged_cells.ranges
        )
        + 1
    )


def clear_rows_from(
    worksheet,
    start_row: int,
) -> None:
    if worksheet.max_row >= start_row:
        clear_merged_cells_in_range(
            worksheet,
            start_row,
            worksheet.max_row,
        )
        worksheet.delete_rows(
            start_row,
            worksheet.max_row - start_row + 1,
        )


def write_dataset_rows(
    worksheet,
    dataset: tuple[list[str], list[dict]],
    start_row: int,
    include_header: bool,
) -> int:
    columns, rows = dataset

    row_index = start_row

    if include_header:
        for column_index, column in enumerate(
            columns,
            start=1,
        ):
            cell = worksheet.cell(
                row_index,
                column_index,
                column,
            )
            cell.data_type = "s"
            cell.number_format = "@"

        row_index += 1

    row_count = 0

    for row in rows:
        for column_index, column in enumerate(
            columns,
            start=1,
        ):
            text = excel_text_value(row[column])

            if text == "":
                continue

            cell = worksheet.cell(
                row_index,
                column_index,
                text,
            )
            cell.data_type = "s"
            cell.number_format = "@"

        row_index += 1
        row_count += 1

    return row_count


#
# UTILS
#
def clean_sheet_name(sheet_name: str) -> str:
    cleaned = INVALID_SHEET_CHARS.sub(
        "_",
        sheet_name.strip(),
    )

    return (cleaned or "Sheet1")[:31]


def unique_sheet_name(
    sheet_name: str,
    used_sheet_names: set[str],
) -> str:
    base_name = sheet_name[:31]

    candidate = base_name
    index = 2

    while candidate in used_sheet_names:
        suffix = f"_{index}"

        candidate = (
            base_name[: 31 - len(suffix)]
            + suffix
        )

        index += 1

    used_sheet_names.add(candidate)

    return candidate


def validate_identifier(
    identifier: str,
) -> None:
    if not SAFE_IDENTIFIER_PATTERN.fullmatch(
        identifier
    ):
        raise ValueError(
            f"Unsafe database object name: {identifier}"
        )


def qualified_identifier(schema: str, identifier: str) -> str:
    """Return a validated SQL Server two-part identifier."""
    validate_identifier(schema)
    validate_identifier(identifier)
    return f"[{schema}].[{identifier}]"


def text_value(value) -> str:
    return (
        ""
        if value is None
        else str(value).strip()
    )


_ILLEGAL_CHARS_RE = re.compile(r"[\x00-\x08\x0b-\x0c\x0e-\x1f]")


def excel_text_value(value) -> str:
    if value is None:
        return ""
    return _ILLEGAL_CHARS_RE.sub("", str(value))


class ExportLogger:
    """Structured progress log: numbered steps, nested sub-steps, timings and a summary.

    Every line starts with the elapsed time since start, e.g.
        [00:12.345]   (3/12) VIEW_X -> Sheet A ... 1,234 rows
    """

    RULE = "=" * 78

    def __init__(self) -> None:
        self.started_at = time.perf_counter()
        self.depth = 0
        self.muted = False
        self.records: list[tuple[int, str, float]] = []  # (depth, label, seconds)
        self.warnings: list[str] = []

    def start(self) -> None:
        self.started_at = time.perf_counter()
        self.depth = 0
        self.records.clear()
        self.warnings.clear()

    def _stamp(self) -> str:
        elapsed = time.perf_counter() - self.started_at
        minutes, secs = divmod(elapsed, 60)
        return f"[{int(minutes):02d}:{secs:06.3f}]"

    def _emit(self, text: str) -> None:
        print(f"{self._stamp()} {'   ' * self.depth}{text}", flush=True)

    def banner(self, title: str) -> None:
        print(f"\n{self.RULE}\n  {title}   ({datetime.now():%Y-%m-%d %H:%M:%S})\n{self.RULE}", flush=True)

    def info(self, message: str) -> None:
        if not self.muted:
            self._emit(message)

    def warn(self, message: str) -> None:
        self.warnings.append(message)
        if not self.muted:
            self._emit(f"WARNING: {message}")

    def record(self, label: str, seconds: float) -> None:
        """Record a file-level timing (used by the summary's slowest-files list)."""
        self.records.append((self.depth, label, seconds))

    @contextmanager
    def quiet(self):
        """Suppress info lines (a table is printed instead); list new warnings after the block."""
        previous = self.muted
        first_warning = len(self.warnings)
        self.muted = True
        try:
            yield
        finally:
            self.muted = previous
            counts: dict[str, int] = {}
            for message in self.warnings[first_warning:]:
                counts[message] = counts.get(message, 0) + 1
            if counts:
                self._emit(f"Warnings ({len(counts)}):")
                for message, count in counts.items():
                    self._emit(f"  - {message}" + (f"  (x{count})" if count > 1 else ""))

    @contextmanager
    def step(self, label: str, index: int | None = None, total: int | None = None):
        is_major = self.depth == 0
        tag = f"{index}/{total}" if index is not None and total is not None else ""
        title = (f"STEP {tag}  {label}" if tag else label) if is_major else (f"({tag}) {label}" if tag else label)

        if is_major:
            print(f"\n{'-' * 78}", flush=True)
            self._emit(f">> {title}")
            print("-" * 78, flush=True)
        else:
            self._emit(f"> {title}")

        record_depth = self.depth
        started_at = time.perf_counter()
        self.depth += 1
        try:
            yield
        except BaseException:
            self.depth = record_depth
            elapsed = time.perf_counter() - started_at
            self.records.append((record_depth, label, elapsed))
            self._emit(f"FAILED {title} after {format_duration(elapsed)}")
            raise
        self.depth = record_depth
        elapsed = time.perf_counter() - started_at
        self.records.append((record_depth, label, elapsed))
        self._emit(f"OK {title} ({format_duration(elapsed)})")

    def summary(self, output_dir: Path | None = None, top_n: int = 10) -> None:
        total = time.perf_counter() - self.started_at
        print(f"\n{self.RULE}\n  EXPORT SUMMARY\n{self.RULE}", flush=True)

        major = [(label, secs) for depth, label, secs in self.records if depth == 0]
        width = max([len(label) for label, _ in major] + [10])
        for index, (label, secs) in enumerate(major, start=1):
            share = (secs / total * 100) if total else 0
            print(f"  {index}. {label:<{width}}  {format_duration(secs):>12}  {share:5.1f}%")
        print(f"  {'-' * (width + 25)}")
        print(f"     {'TOTAL':<{width}}  {format_duration(total):>12}")

        files = sorted(
            ((label, secs) for depth, label, secs in self.records if depth == 1),
            key=lambda item: item[1],
            reverse=True,
        )[:top_n]
        if files:
            print(f"\n  Slowest files (top {len(files)}):")
            for label, secs in files:
                print(f"    {format_duration(secs):>12}  {label}")

        if self.warnings:
            counts: dict[str, int] = {}
            for message in self.warnings:
                counts[message] = counts.get(message, 0) + 1
            print(f"\n  Warnings: {len(counts)} unique ({len(self.warnings)} total)")
            for message, count in counts.items():
                print(f"    - {message}" + (f"  (x{count})" if count > 1 else ""))

        if output_dir is not None:
            print(f"\n  Export folder: {output_dir}")
        print(self.RULE, flush=True)


LOG = ExportLogger()


def _display_width(text: str) -> int:
    from wcwidth import wcswidth

    width = wcswidth(text)
    return width if width >= 0 else len(text)


def _fit(text: str, width: int, align: str) -> str:
    """Pad/truncate to a display width (Thai combining marks count as zero width)."""
    text = text.replace("\n", " ")
    if width <= 0:
        return text
    if _display_width(text) > width:
        while text and _display_width(text) > width - 1:
            text = text[:-1]
        text += "…"
    padding = " " * (width - _display_width(text))
    return padding + text if align == ">" else text + padding


class LiveTable:
    """Fixed-width text table printed row by row through LOG (so progress stays visible).

    columns: (title, sample values used to size the column, align '<' or '>', max width).
    A max width of 0 means "no padding" (use for the last column).
    """

    def __init__(self, columns: list[tuple[str, list[str], str, int]]) -> None:
        self.columns = []
        for title, samples, align, max_width in columns:
            if max_width:
                natural = max([_display_width(title)] + [_display_width(str(v)) for v in samples])
                width = min(natural, max_width)
            else:
                width = 0
            self.columns.append((title, width, align))

    def _line(self, values: list[str]) -> str:
        cells = [_fit(str(value), width, align) for value, (_, width, align) in zip(values, self.columns)]
        return " | ".join(cells).rstrip()

    def _rule(self) -> str:
        return "-+-".join("-" * (width or 20) for _, width, _ in self.columns)

    def header(self) -> None:
        LOG._emit(self._rule())
        LOG._emit(self._line([title for title, _, _ in self.columns]))
        LOG._emit(self._rule())

    def row(self, values: list[str]) -> None:
        LOG._emit(self._line(values))

    def footer(self, totals: list[str] | None = None) -> None:
        LOG._emit(self._rule())
        if totals:
            LOG._emit(self._line(totals))
            LOG._emit(self._rule())


def format_duration(seconds: float) -> str:
    minutes, secs = divmod(seconds, 60)

    hours, minutes = divmod(
        int(minutes),
        60,
    )

    if hours:
        return f"{hours}h {minutes}m {secs:.3f}s"

    if minutes:
        return f"{minutes}m {secs:.3f}s"

    return f"{secs:.3f}s"


if __name__ == "__main__":
    main()
