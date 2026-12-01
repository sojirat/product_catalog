"""Scan every string cell in the selected XLSX/CSV files without changing data."""
import csv
import logging
from pathlib import Path

from openpyxl import load_workbook
from validation_progress import batch_progress

LOG = logging.getLogger('po_pop')
BAD_CHARACTERS = ('\ufffd', '\u00e0')


def scan_files(validator, roots, on_source=None, excluded=None):
    v = validator
    excluded = Path(excluded).resolve() if excluded else None
    files = set()
    for root in roots:
        root = Path(root)
        candidates = root.rglob('*') if root.is_dir() else [root]
        for path in candidates:
            path = path.resolve()
            if path.suffix.lower() not in ('.xlsx', '.csv') or not path.is_file():
                continue
            if excluded is not None and (path == excluded or excluded in path.parents):
                continue
            files.add(path)
    v.coverage.update({'21_files_total':len(files), '21_files_completed':0, '21_string_cells_checked':0})
    if not files:
        v.add(21, 'REVIEW', 'TEXT_SCAN_NO_FILES', 'ไม่พบ XLSX/CSV ในขอบเขตที่เลือก จึงยังตรวจข้อ 21 ไม่ได้')
        return

    def check(value, path, sheet, row, column, location):
        if not isinstance(value, str):
            return
        v.coverage['21_string_cells_checked'] += 1
        if not any(character in value for character in BAD_CHARACTERS):
            return
        found = [character for character in BAD_CHARACTERS if character in value]
        if found:
            v.add(21, 'ERROR', 'TEXT_CORRUPTED',
                  'พบอักขระที่ห้ามใช้ตามข้อ 21: '+', '.join(repr(character) for character in found),
                  src=str(path), sheet=sheet, rn=row, name=column, val=value,
                  expected='ต้องไม่มี U+FFFD หรือ U+00E0', related=location)

    for number, path in enumerate(sorted(files), 1):
        LOG.info('Rule 21 scanning all text: %s', path)
        try:
            if on_source:
                on_source(path)
            if path.suffix.lower() == '.csv':
                with path.open(encoding='utf-8-sig', newline='') as stream:
                    for row_number, row in enumerate(csv.reader(stream, strict=True), 1):
                        for column, value in enumerate(row, 1):
                            check(value, path, 'CSV', row_number, str(column), f'CSV column {column}; logical record {row_number}')
            else:
                workbook = load_workbook(path, read_only=True, data_only=False)
                try:
                    for sheet in workbook:
                        sheet.reset_dimensions()
                        for row in sheet.iter_rows():
                            for cell in row:
                                if isinstance(cell.value, str):
                                    check(cell.value, path, sheet.title, cell.row, cell.column_letter, 'Cell '+cell.coordinate)
                finally:
                    workbook.close()
            v.coverage['21_files_completed'] += 1
        except UnicodeDecodeError as error:
            v.add(21, 'ERROR', 'TEXT_ENCODING_INVALID', 'ไฟล์ CSV อ่านเป็น UTF-8 ไม่ได้',
                  src=str(path), related=str(error))
            v.add(21, 'REVIEW', 'TEXT_SCAN_INCOMPLETE', 'อ่านไฟล์ไม่ครบ จึงตรวจข้อความทั้งหมดในไฟล์นี้ไม่ได้', src=str(path))
        except Exception as error:
            v.add(21, 'REVIEW', 'TEXT_SCAN_INCOMPLETE', 'อ่าน XLSX/CSV ไม่สำเร็จ จึงตรวจข้อความทั้งหมดในไฟล์นี้ไม่ได้',
                  src=str(path), related=f'{type(error).__name__}: {error}')
        batch_progress('Rule 21 files', number, len(files), interval=1)
