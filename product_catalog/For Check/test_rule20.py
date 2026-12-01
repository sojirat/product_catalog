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
from validation_domain import DEFAULT_RULE_NUMBERS


class Rule20Tests(unittest.TestCase):
    def validator(self):
        return Validator({'exclude_po_ids':['excluded'], 'exclude_pop_ids':[]})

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

    def test_csv_cli_needs_only_product_offer_and_never_connects(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            source=root/'round'/'csv'/'Product Offer'
            source.mkdir(parents=True)
            with (source/'ProductOffer_01122026120000.csv').open('w',encoding='utf-8',newline='') as stream:
                writer=csv.writer(stream)
                writer.writerows([['Product Id','isSellable'],['a','TRUE'],['b','FALSE']])
            with patch('database_source.connect_database') as connect, patch('logging.basicConfig'), \
                 patch('logging.FileHandler',return_value=logging.NullHandler()), redirect_stdout(io.StringIO()):
                code=main(['--input-dir',str(root/'round'),'--csv','--rules','20','--out',str(root/'results')])
            self.assertEqual(code,1)
            connect.assert_not_called()
            summary=json.loads(next((root/'results').glob('check_*/summary.json')).read_text(encoding='utf-8'))
            self.assertEqual(summary['selected_rules'],[20])
            self.assertEqual(summary['rules'][0]['error_cases'],1)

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
