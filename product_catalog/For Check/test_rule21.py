import csv
import io
import json
import logging
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook
from validate_po_pop import Validator, main


class Rule21Tests(unittest.TestCase):
    def test_all_sheets_columns_and_csv_header_are_scanned(self):
        from rule21 import scan_files
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            workbook=Workbook()
            workbook.active['A1']='ภาษาไทยปกติ'
            extra=workbook.create_sheet('Extra')
            extra['D3']='ผิด�'
            extra['E4']='àtest'
            workbook.save(root/'data.xlsx')
            (root/'data.csv').write_text('หัวà,ชื่อ\nปกติ,ทดสอบ\nเสีย,�\n',encoding='utf-8')
            v=Validator({'exclude_po_ids':[], 'exclude_pop_ids':[]})
            scan_files(v,[root])
            self.assertEqual(len(v.issues),4)
            self.assertTrue(all(i['severity']=='ERROR' for i in v.issues))
            self.assertEqual({i['related'] for i in v.issues if i['sheet']=='Extra'},{'Cell D3','Cell E4'})
            self.assertEqual(v.coverage['21_files_completed'],2)

    def test_invalid_encoding_and_unreadable_workbook_do_not_pass(self):
        from rule21 import scan_files
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            (root/'invalid.csv').write_bytes(b'header\n\xff\n')
            (root/'invalid.xlsx').write_text('broken',encoding='utf-8')
            v=Validator({'exclude_po_ids':[], 'exclude_pop_ids':[]})
            scan_files(v,[root])
            self.assertTrue(any(i['code']=='TEXT_ENCODING_INVALID' and i['severity']=='ERROR' for i in v.issues))
            self.assertTrue(any(i['severity']=='REVIEW' for i in v.issues))
            self.assertEqual(v.coverage['21_files_completed'],0)

    def test_cli_scans_unrelated_files_without_po_pop_and_hashes_every_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            folder=root/'round'/'csv'/'Other'
            folder.mkdir(parents=True)
            (folder/'unrelated.csv').write_text('any\nข้อความà\n',encoding='utf-8')
            data=root/'Database'
            data.mkdir()
            (data/'unused.csv').write_text('text\nปกติ\n',encoding='utf-8')
            with patch('database_source.open_database') as connect, patch('logging.basicConfig'), \
                 patch('logging.FileHandler',return_value=logging.NullHandler()), redirect_stdout(io.StringIO()):
                code=main(['--input-dir',str(root/'round'),'--csv','--database-dir',str(data),'--rules','21','--out',str(root/'results')])
            self.assertEqual(code,1)
            connect.assert_not_called()
            summary=json.loads(next((root/'results').glob('check_*/summary.json')).read_text(encoding='utf-8'))
            self.assertEqual(summary['selected_rules'],[21])
            self.assertEqual(len(summary['input_sha256']),2)
            self.assertEqual(summary['rules'][0]['error_cases'],1)

    def test_overlapping_roots_scan_each_file_once_and_exclude_reports(self):
        from rule21 import scan_files
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            (root/'data.csv').write_text('h\nà\n',encoding='utf-8')
            reports=root/'results'
            reports.mkdir()
            (reports/'report.csv').write_text('h\nà\n',encoding='utf-8')
            v=Validator({'exclude_po_ids':[], 'exclude_pop_ids':[]})
            scan_files(v,[root,root/'data.csv'],excluded=reports)
            self.assertEqual(len(v.issues),1)
