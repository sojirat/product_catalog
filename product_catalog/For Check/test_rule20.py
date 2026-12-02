import csv
import io
import json
import logging
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook, load_workbook
from validate_po_pop import Validator, main, export_report
from validation_domain import DEFAULT_RULE_NUMBERS, PRODUCT_CHAR_COLUMNS, SCHEMAS


class Rule20Tests(unittest.TestCase):
    def validator(self):
        validator = Validator({'exclude_po_ids':['excluded'], 'exclude_pop_ids':[]})
        validator.ready.update(('v', 'l', 'pv', 'c'))
        return validator

    def test_excel_boolean_and_text_true_pass_other_values_fail_every_row(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'Product Offer.xlsx'
            workbook=Workbook()
            sheet=workbook.active
            sheet.title='ProductOffer'
            sheet.append(['Product Id','isSellable'])
            for po,value in [('a','TRUE'),('b',True),('excluded',False),('d',''),('e','true'),('f',' TRUE ')]:
                sheet.append([po,value])
            workbook.save(path)
            v=self.validator()
            v.read_xlsx(path,'sell')
            v.run([20])
            self.assertIn(20,DEFAULT_RULE_NUMBERS)
            self.assertEqual([(i['po'],i['rn']) for i in v.issues],[('excluded',4),('d',5),('e',6),('f',7)])
            report=Path(directory)/'report.xlsx'
            export_report(v,report,'ERROR')
            book=load_workbook(report,read_only=True)
            self.assertEqual(book.sheetnames,['Rule 20 (Errors 4)'])
            book.close()

    def test_csv_cli_uses_rule14_exception_without_enabling_rule14_report(self):
        with tempfile.TemporaryDirectory() as directory:
            from export_source import EXPORT_FILES
            root=Path(directory)
            rows = {
                'sell': [('premium', 'FALSE'), ('other', 'FALSE'), ('normal', 'TRUE')],
                'v': [('premium', 'variant', 'price_group,product_type', 'EUP,PREMIUM', '001')],
                'l': [('variant', 'pop')],
                'pv': [('pop', 'Onetime', '0.00')],
                'c': [],
            }
            for table, values in rows.items():
                folder, prefix, _ = EXPORT_FILES[table]
                source = root/'round'/'csv'/folder
                source.mkdir(parents=True, exist_ok=True)
                with (source/(prefix+'01122026120000.csv')).open('w', encoding='utf-8', newline='') as stream:
                    csv.writer(stream).writerows([SCHEMAS[table][1], *values])
            product = dict.fromkeys(PRODUCT_CHAR_COLUMNS)
            product.update(PRODUCT_ID=1, PRODUCT_TYPE='PREMIUM')
            with patch('database_source.connect_database') as connect, patch('logging.basicConfig'), \
                 patch('database_source.find_variant_masters', return_value={'001': {'products': [product], 'prices': []}}) as lookup, \
                 patch('logging.FileHandler',return_value=logging.NullHandler()), redirect_stdout(io.StringIO()):
                code=main(['--input-dir',str(root/'round'),'--csv','--rules','20','--out',str(root/'results')])
            self.assertEqual(code,1)
            connect.assert_not_called()
            lookup.assert_called_once()
            summary=json.loads(next((root/'results').glob('check_*/summary.json')).read_text(encoding='utf-8'))
            self.assertEqual(summary['selected_rules'],[20])
            self.assertEqual(summary['rules'][0]['error_cases'],1)

    def test_combined_run_reuses_lookup_and_requires_false_for_exception(self):
        v = self.validator()
        v.ready.add('sell')
        for table, values in {
            'v': ('premium', 'variant', 'price_group,product_type', 'EUP,PREMIUM', '001'),
            'l': ('variant', 'pop'), 'pv': ('pop', 'Onetime', '0'), 'sell': ('premium', 'TRUE'),
        }.items():
            v._insert(table, [('fixture', table, 2, *values)])
        product = dict.fromkeys(PRODUCT_CHAR_COLUMNS)
        product.update(PRODUCT_ID=1, PRODUCT_TYPE='PREMIUM')
        with patch.object(v, 'variant_master_lookup', return_value={'001': {'products': [product], 'prices': []}}) as lookup:
            v.run([14, 20])
        lookup.assert_called_once_with(['001'])
        self.assertEqual([(issue['po'], issue['expected']) for issue in v.issues if issue['rule'] == '20'],
                         [('premium', 'FALSE')])

    def test_missing_column_does_not_pass(self):
        v=self.validator()
        with self.assertRaises(ValueError):
            v._csv(io.StringIO('Product Id\na\n'),'bad.csv',table='sell')
        v.run([20])
        self.assertEqual(v.issues[0]['severity'],'REVIEW')

    def test_database_boolean_is_read_through_product_offer_mapping(self):
        from database_source import read_database
        from test_database_source import Cursor, Connection
        class BooleanCursor(Cursor):
            def execute(self, sql):
                super().execute(sql)
                if sql.endswith('[po]'):
                    self.rows[0]['isSellable'] = True
                if sql.endswith('[po_extra]'):
                    self.rows[0]['isSellable'] = False
        v=self.validator()
        with patch('database_source.open_database',return_value=(Connection(BooleanCursor()),'dbo')):
            read_database(v,Path('unused.env'),tables={'sell'})
        v.run([20])
        self.assertEqual(len(v.rows['sell']),2)
        self.assertEqual([(i['code'],i['val']) for i in v.issues],[('PO_NOT_SELLABLE','FALSE')])
