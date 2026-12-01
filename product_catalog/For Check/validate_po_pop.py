#!/usr/bin/env python3
"""PO/POP rules 1–16. Python 3.10+. Export or SQL Server input, exact comparisons, full scans.

Defaults to the latest project export. --database reads SQL Server using
product_catalog/.env. Validation runs in Python memory.
Exit codes: 0=all rules pass, 1=errors found, 2=incomplete or execution failure.
The current approved rule definitions are in RULES_TH.md.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import logging
import re
import sys
import zipfile
from datetime import datetime, timezone, timedelta
from pathlib import Path

from openpyxl import Workbook, load_workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Font, PatternFill, Alignment
from openpyxl.utils import get_column_letter

from validation_domain import VERSION, UNIT, MODEL, MAIN, TYPE, BLANK, SCHEMAS, parse_pairs
from validation_rules import RuleValidator
from validation_domain import CV_DETAIL_FIELDS, CV_DETAIL_HEADERS
from validation_domain import RULE_INPUTS, RULE_NUMBERS, DEFAULT_RULE_NUMBERS
from validation_progress import stage

LOG = logging.getLogger("po_pop")


def digest(path):
 h = hashlib.sha256()
 with open(path, 'rb') as f:
  for b in iter(lambda: f.read(8 * 1024 * 1024), b''):
   h.update(b)
 return h.hexdigest()


class Validator(RuleValidator):
 def read_xlsx(self, path, table, sheet_name=None):
  LOG.info('Reading XLSX: %s / %s [%s]',path,sheet_name or SCHEMAS[table][0],table)
  base, required, fields = SCHEMAS[table]
  base = sheet_name or base
  wb = load_workbook(path, read_only=True, data_only=False)
  try:
   # A numbered split sheet is part of the same source, never a different entity.
   sheets = [s for s in wb if s.title == base or re.fullmatch(re.escape(base)+r' \(\d+\)',s.title)]
   if not sheets:
    self.input_error(table,'ไม่พบ Sheet '+base,src=str(path))
    return
   ok = True
   for sh in sheets:
    count = skipped = 0
    batch = []
    try:
     # Ignore unreliable Excel dimension metadata; iterate all actual XML cells.
     sh.reset_dimensions()
     it = sh.iter_rows()
     if table == 't':
      prefix = [next(it, ()) for _ in range(5)]
      locations = {}
      for ri, row in enumerate(prefix):
       for ci, cell in enumerate(row):
        if cell.value in required:
         locations.setdefault(cell.value, set()).add(ci)
      if any(len(locations.get(h,set())) != 1 for h in required):
       raise ValueError('Header Meta ต้องมีคอลัมน์ที่ใช้ตรวจครบและไม่กำกวมใน 5 แถวแรก: '+', '.join(required))
      ix = [next(iter(locations[h])) for h in required]
      # Exact supported BM template: type row 4, cardinality row 5.
      card = prefix[4][ix[1]].value if len(prefix[4])>ix[1] else None
      if not isinstance(card,str) or not card.startswith('Cardinality'):
       raise ValueError('รูปแบบ Header Meta ไม่ใช่ template 5 แถวที่รองรับ ห้ามเดาแถวเริ่มข้อมูล')
      start = 6
     else:
      header = [c.value for c in next(it, ())]
      if any(header.count(h)!=1 for h in required):
       raise ValueError('Column ขาดหรือซ้ำ: '+', '.join(h for h in required if header.count(h)!=1))
      ix = [header.index(h) for h in required]; start=2
     for rn,row in enumerate(it,start):
      if all(c.value in BLANK for c in row):
       skipped+=1; continue
      count+=1
      values=[]; valid=True
      for col in ix:
       cell=row[col] if col<len(row) else None
       value=cell.value if cell is not None else None
       if value is None: value=''
       if table == 'pv' and col == ix[2] and isinstance(value, (int, float)):
        value=str(value)
       if table == 'sell' and col == ix[1] and isinstance(value, bool):
        value='TRUE' if value else 'FALSE'
       if (cell is not None and cell.data_type in ('f','e')) or not isinstance(value,str):
        self.input_error(table,'ค่าที่ใช้เปรียบเทียบเป็นสูตร/error/ไม่ใช่ Text จึงไม่แปลงค่าเอง',src=str(path),sheet=sh.title,rn=rn,related=f'Column {col+1}; value={value!r}')
        valid=False;ok=False
       values.append(value)
      if valid: batch.append((str(path),sh.title,rn,*values))
      if len(batch)>=10000:
       self._insert(table,batch);batch=[]
       LOG.info('Reading XLSX %s / %s: %s records',path.name,sh.title,count)
     self._insert(table,batch)
    except (ValueError,KeyError,TypeError) as e:
     ok=False; self.input_error(table,str(e),src=str(path),sheet=sh.title)
    self.inputs.append({'source':str(path),'sheet':sh.title,'table':table,'records':count,'fully_blank_rows':skipped,'all_hidden_filtered_rows_included':True})
   if ok:self.ready.add(table)
   LOG.info('%s: %s rows',table,len(self.rows[table]))
 
  finally:
   wb.close()

 def read_cv_files(self, paths):
  ok=True;total=0
  for path in paths:
   LOG.info('Reading Char_Value source: %s',path)
   try:
    if path.suffix.lower()=='.zip':
     with zipfile.ZipFile(path) as z:
      members=[i for i in z.infolist() if not i.is_dir()]
      if len(members)!=1 or not members[0].filename.lower().endswith('.csv'):
       raise ValueError('ZIP ต้องมี CSV หนึ่งไฟล์เท่านั้น กรุณาแยกไฟล์แล้วส่งหลาย --char-value paths')
      with z.open(members[0]) as raw:
       total+=self._csv(io.TextIOWrapper(raw,encoding='utf-8-sig',newline=''),str(path)+'::'+members[0].filename)
    elif path.suffix.lower()=='.csv':
     with path.open(encoding='utf-8-sig',newline='') as f:total+=self._csv(f,str(path))
    else:raise ValueError('--char-value รองรับ CSV หรือ ZIP เท่านั้น')
   except (ValueError,UnicodeError,csv.Error,zipfile.BadZipFile) as e:
    ok=False;self.input_error('cv',str(e),src=str(path))
  if ok:self.ready.add('cv')
  LOG.info('Char_Value: %s records',total)

 def _csv(self, f, source, table='cv'):
  reader=csv.reader(f,strict=True);header=next(reader,[])
  required=SCHEMAS[table][1]
  if any(header.count(h)!=1 for h in required):raise ValueError('Char_Value header ขาดหรือซ้ำ')
  ix=[header.index(h) for h in required];batch=[];count=skipped=0
  for rn,row in enumerate(reader,2):
   if len(row)!=len(header):raise ValueError(f'Record {rn}: {len(row)} columns, expected {len(header)}')
   if not any(v!='' for v in row):skipped+=1;continue
   count+=1;batch.append((source,SCHEMAS[table][0]+' CSV',rn,*[row[i] for i in ix]))
   if len(batch)>=10000:
    self._insert(table,batch);batch=[]
   if count%250000==0:LOG.info('Char_Value streamed %s records',count)
  self._insert(table,batch)
  self.inputs.append({'source':source,'sheet':SCHEMAS[table][0]+' CSV','table':table,'records':count,'fully_blank_rows':skipped,'row_numbering':'logical CSV record; header=1'})
  return count



REPORT_FIELDS=['id','rule','severity','code','reason','src','sheet','rn','po','pid','vid','sku','cid','name','val','expected','related','occurrences']
REPORT_HEADERS=['Case ID','Rule No','Severity','Error Code','Reason','Source File','Source Sheet','Source Row / Record','PO ID','POP ID','Variant ID','SKU / matCode','Characteristics ID','Char Name','value','Expected Condition','Related Evidence','Source Occurrence Count']
DEFAULT_REPORT_ROWS_PER_SHEET = 1000000
EXCEL_MAX_DATA_ROWS = 1048575  # Excel's row limit minus the repeated header.


def export_report(v, path, severity, verify=True, rows_per_sheet=DEFAULT_REPORT_ROWS_PER_SHEET):
 """Write-only export supports Excel 2016; no formulas, no silent truncation.

 The user's request explicitly requires Python, hence openpyxl for portable
 standalone reporting. Split sheets before Excel's 1,048,576-row limit.
 """
 if isinstance(rows_per_sheet, bool) or not isinstance(rows_per_sheet, int) or not 1 <= rows_per_sheet <= EXCEL_MAX_DATA_ROWS:
  raise ValueError(f'rows_per_sheet must be between 1 and {EXCEL_MAX_DATA_ROWS}')
 if severity == 'MAT_CODE':
  selected = []
 else:
  selected = (v.main_model_passes if severity == 'PASS' else sorted((i for i in v.issues if (i['severity']=='ERROR') == (severity=='ERROR')), key=lambda i: (float(i['rule']) if i['rule']!='INPUT' else 0, i['id'])))
 if not selected and severity != 'MAT_CODE':
  LOG.info('Report %s: skipped because there are no matching issues',path.name)
  return {}
 wb=Workbook(write_only=True)
 expected_hash=hashlib.sha256(); rowcounts={}
 body_alignment=Alignment(vertical='top',wrap_text=True)
 ws=None;sheetno=0;sheetrows=0
 def new_sheet(name,header):
  s=wb.create_sheet(name);s.freeze_panes='A2'
  s.sheet_properties.tabColor='FFFF0000'
  for i in range(1,len(header)+1):s.column_dimensions[get_column_letter(i)].width=22
  for i in (5,6,9,11,16,17):
   if i<=len(header):s.column_dimensions[get_column_letter(i)].width=48
  cells=[]
  for x in header:
   c=WriteOnlyCell(s,x);c.data_type='s';c.font=Font(name='Calibri',bold=True,color='FFFFFF');c.fill=PatternFill('solid',fgColor='283E57');c.alignment=Alignment(wrap_text=True);cells.append(c)
  s.append(cells);rowcounts[name]=1
  LOG.info('Report %s: created sheet %s',path.name,name)
  expected_hash.update(json.dumps([name,header],ensure_ascii=False,separators=(',',':')).encode())
  return s
 def append(s,row):
  if rowcounts[s.title] >= rows_per_sheet + 1:
   raise AssertionError('Report sheet capacity exceeded: '+s.title)
  cells=[];values=[]
  for value in row:
   value='' if value is None else value
   if isinstance(value,str) and len(value)>32767:raise ValueError('Report cell exceeds Excel limit; data was not truncated')
   c=WriteOnlyCell(s,value)
   if isinstance(value,str):c.data_type='s'  # literal '=' is never a formula
   c.alignment=body_alignment;cells.append(c);values.append(value)
  s.append(cells);rowcounts[s.title]+=1
  if (rowcounts[s.title]-1)%10000==0:
   LOG.info('Report %s: %s written %s rows',path.name,s.title,rowcounts[s.title]-1)
  expected_hash.update(json.dumps([s.title,values],ensure_ascii=False,separators=(',',':')).encode())
 def write_split(base, header, rows):
  sheet=None;part=0
  for row in rows:
   if sheet is None or rowcounts[sheet.title] >= rows_per_sheet + 1:
    if sheet is not None:
     sheet.auto_filter.ref=f'A1:{get_column_letter(len(header))}{rowcounts[sheet.title]}'
    part+=1
    sheet=new_sheet(base+(' '+str(part) if part>1 else ''),list(header))
   append(sheet,row)
  if sheet is not None:
   sheet.auto_filter.ref=f'A1:{get_column_letter(len(header))}{rowcounts[sheet.title]}'
 if severity == 'MAT_CODE':
  from rule18 import MAPPING_HEADERS
  if v.mat_code_mapping:
   write_split('Rule 18 Mapping', MAPPING_HEADERS, v.mat_code_mapping)
  else:
   new_sheet('Rule 18 Mapping', list(MAPPING_HEADERS))
 LOG.info('Report %s: writing %s cases',path.name,len(selected))
 buckets={str(number):[] for number in RULE_NUMBERS}
 if any(r['rule']=='INPUT' for r in selected):buckets={'INPUT':[],**buckets}
 for r in selected:
  buckets[r['rule'].split('.')[0]].append(r)
 for rule,issues in buckets.items():
  if not issues:continue
  base='Input Issues' if rule=='INPUT' else 'Rule '+rule
  def detail_parts(issue):
   return max([1]+[(len(issue[f])+29999)//30000 for f in REPORT_FIELDS if isinstance(issue[f],str)])
  total_rows=sum(detail_parts(issue) for issue in issues)
  def detail_sheet(number):
   name=base+(' '+str(number) if number>1 else '')
   if issues and severity=='ERROR':
    count=min(rows_per_sheet,total_rows-(number-1)*rows_per_sheet)
    name+=f' (Errors {count})'
   return new_sheet(name,REPORT_HEADERS+['Detail Part'])
  ws=detail_sheet(1);sheetno=1;sheetrows=1
  for r in issues:
   row=[r[f] for f in REPORT_FIELDS]
   # Oversized evidence is continued, never silently truncated or discarded.
   parts=detail_parts(r)
   for part in range(parts):
    if sheetrows>=rows_per_sheet+1:
     ws.auto_filter.ref=f'A1:S{sheetrows}';sheetno+=1;ws=detail_sheet(sheetno);sheetrows=1
    vals=[x[part*30000:(part+1)*30000] if isinstance(x,str) and len(x)>30000 else x for x in row]
    append(ws,vals+[f'{part+1}/{parts}']);sheetrows+=1
  ws.auto_filter.ref=f'A1:S{sheetrows}'
 if severity == 'ERROR':
  from rule17 import DIAGNOSTIC_HEADERS
  write_split('Rule 17 Detail', DIAGNOSTIC_HEADERS, getattr(v, 'pilot_diagnostics', []))
  duplicates = getattr(v, 'duplicate_cv_rows', [])
  write_split('All', [CV_DETAIL_HEADERS[0]],
              ([po] for po in sorted({row['po'] for row in duplicates})))
  write_split('Char duplicate detail', CV_DETAIL_HEADERS,
              ([row[field] for field in CV_DETAIL_FIELDS] for row in duplicates))
 # Every repeated Char_Value row behind a 9.4 case is available, not a sample.
 if selected and 'cv' in v.ready:
  eh=['Case ID','Source File','Source Sheet','Source Record','PO ID','Characteristics ID','Char Name','value']
  from validation_rules import group
  LOG.info('Report %s: indexing %s Char_Value records for source evidence',path.name,len(v.rows['cv']))
  occurrences = group(v.rows['cv'], 'po', 'cid', 'val')
  LOG.info('Report %s: writing source evidence',path.name)
  def evidence_rows():
   for issue in sorted(selected, key=lambda i: i['id']):
    if issue['rule'] != '9.4':continue
    for cv in occurrences[issue['po'],issue['cid'],issue['val']]:
     yield [issue['id'], *[cv[f] for f in ('src','sheet','rn','po','cid','name','val')]]
  write_split('Rule 9 Sources',eh,evidence_rows())
 LOG.info('Report %s: saving XLSX (%s rows including headers)',path.name,sum(rowcounts.values()))
 wb.save(path)
 LOG.info('Report %s: saved (%s bytes)',path.name,path.stat().st_size)
 if verify:
  LOG.info('Report %s: verifying every cell',path.name)
  actual=hashlib.sha256();rb=load_workbook(path,read_only=True,data_only=False)
  for s in rb:
   count=0
   for row in s.iter_rows():
    values=['' if c.value is None else c.value for c in row]
    if any(c.data_type=='f' for c in row):raise AssertionError('Unexpected formula in report')
    actual.update(json.dumps([s.title,values],ensure_ascii=False,separators=(',',':')).encode());count+=1
    if count%10000==0:LOG.info('Report %s: %s verification %.1f%% (%s/%s rows)',path.name,s.title,count*100/rowcounts[s.title],count,rowcounts[s.title])
   if count!=rowcounts[s.title]:raise AssertionError('Report row count mismatch')
   LOG.info('Report %s: %s verification complete (%s rows)',path.name,s.title,count)
  rb.close()
  if actual.digest()!=expected_hash.digest():raise AssertionError('Report cell-by-cell verification failed')
 LOG.info('Report %s: complete',path.name)
 return rowcounts


def config_read(path):
 conf=json.loads(path.read_text(encoding='utf-8-sig'))
 for key in ('exclude_po_ids','exclude_pop_ids'):
  ids=conf[key]
  if not isinstance(ids,list) or any(not isinstance(x,str) or not x or x!=x.strip() for x in ids) or len(ids)!=len(set(ids)):
   raise ValueError(key+': ต้องเป็นรายการ Text ไม่ซ้ำ ไม่มี whitespace รอบ ID')
 for key in ('missing_model','blank_model','duplicate_same_po_mapping','cross_level_different_value','same_or_blank_sku'):
  if conf.get(key) not in ('REVIEW','ERROR'):raise ValueError(key+': ใช้ REVIEW หรือ ERROR เท่านั้น')
 return conf


def main(argv=None):
 from database_csv import source_mode
 with source_mode():
  return _main(argv)


def _main(argv=None):
 ap=argparse.ArgumentParser(description=__doc__,formatter_class=argparse.RawDescriptionHelpFormatter)
 ap.add_argument('folder',nargs='?',type=Path,help='Export round name or path; omitted: latest round in the project export directory')
 ap.add_argument('--po',type=Path);ap.add_argument('--pop',type=Path);ap.add_argument('--meta',type=Path)
 ap.add_argument('--database',action='store_true',help='Read SQL Server using the project .env and template_mapping')
 ap.add_argument('--csv',action='store_true',help='Use table-named CSV files instead of connecting to SQL Server')
 from database_csv import DEFAULT_DIRECTORY, current_source
 ap.add_argument('--database-dir',type=Path,default=DEFAULT_DIRECTORY,help='CSV database snapshot directory (default: project Database)')
 ap.add_argument('--input-dir',type=Path,help='Export round name, round path or XLSX directory; use sibling csv for large Char_Value')
 ap.add_argument('--latest-export',type=Path,help='Use the latest DDMMYYYYHHMMSS export folder under this directory')
 ap.add_argument('--export-suffix',default='',help='With --latest-export: only folders named DDMMYYYYHHMMSS<suffix>, e.g. _selected')
 ap.add_argument('--list-inputs',action='store_true',help='List resolved --input-dir files without running validation')
 ap.add_argument('--env',type=Path,default=Path(__file__).resolve().parent.parent/'.env')
 ap.add_argument('--check-connection',action='store_true',help='Test database connection without running validation')
 ap.add_argument('--char-value',type=Path,nargs='+',help='CSV/ZIP หนึ่งหรือหลายไฟล์; ไม่ระบุจะใช้ Sheet Char_Value ใน PO')
 ap.add_argument('--config',type=Path,default=Path(__file__).with_name('config.json'))
 ap.add_argument('--out',type=Path,default=Path(__file__).resolve().parents[2]/'results')
 ap.add_argument('--pilot-dir',type=Path,default=Path(__file__).resolve().parents[2]/'Pilot',help='Pilot CSV directory for opt-in Rule 17')
 ap.add_argument('--old-id-dir',type=Path,default=Path(__file__).resolve().parents[2]/'Old ID',help='Baseline CSV directory for Rule 16')
 ap.add_argument('--rules',type=int,nargs='+',choices=RULE_NUMBERS,help='Rules to check, e.g. --rules 21; omitted: rules 1-16 and 19-21; special Rules 17 and 18 require explicit selection')
 ap.add_argument('--report-rows-per-sheet',type=int,default=DEFAULT_REPORT_ROWS_PER_SHEET,
                 help='Maximum data rows per report sheet, excluding header (default: %(default)s)')
 args=ap.parse_args(argv)
 source=current_source()
 source.directory=args.database_dir.resolve()
 source.force_csv=args.csv
 if args.csv and args.check_connection:ap.error('--csv cannot be combined with --check-connection')
 if args.csv and not any((args.folder,args.input_dir,args.latest_export,args.po,args.pop,args.meta)):
  args.database=True
 selected_rules=sorted(set(args.rules)) if args.rules else list(DEFAULT_RULE_NUMBERS)
 required_tables=set().union(*(RULE_INPUTS[number] for number in selected_rules))
 if not 1 <= args.report_rows_per_sheet <= EXCEL_MAX_DATA_ROWS:
  ap.error(f'--report-rows-per-sheet must be between 1 and {EXCEL_MAX_DATA_ROWS}')
 sources=None;cv_paths=None
 if args.folder:
  if any((args.input_dir,args.latest_export,args.database,args.po,args.pop,args.meta,args.check_connection)):
   ap.error('folder cannot be combined with another input mode')
  args.input_dir=args.folder
 if args.export_suffix and not args.latest_export:ap.error('--export-suffix requires --latest-export')
 if args.latest_export:
  if any((args.input_dir,args.database,args.po,args.pop,args.meta,args.check_connection)):
   ap.error('--latest-export cannot be combined with other input modes or --check-connection')
  from export_source import latest_export_input
  try:args.input_dir=latest_export_input(args.latest_export,args.export_suffix)
  except (OSError,ValueError) as error:ap.error(str(error))
  print(f'Using latest export: {args.input_dir}')
 elif args.input_dir or not any((args.database,args.po,args.pop,args.meta,args.check_connection)):
  from export_source import resolve_export_input
  try:args.input_dir=resolve_export_input(args.input_dir)
  except (OSError,ValueError) as error:ap.error(str(error))
  print(f'Using export: {args.input_dir}')
 if args.list_inputs and not args.input_dir:ap.error('--list-inputs requires --input-dir')
 if args.input_dir:
  if any((args.database,args.po,args.pop,args.meta,args.check_connection)):
   ap.error('--input-dir cannot be combined with --database, --check-connection, --po, --pop or --meta')
  from export_source import discover_export_inputs
  try:sources,cv_paths=discover_export_inputs(args.input_dir,args.char_value,tables=required_tables)
  except (OSError,ValueError) as error:ap.error(str(error))
  if args.list_inputs:
   for table,path in sources.items():print(f'{table}: {path}')
   for path in cv_paths:print(f'cv: {path}')
   return 0
 if args.check_connection:
  from database_source import check_connection
  try:check_connection(args.env);return 0
  except Exception as error:
   print(f'Database connection failed ({type(error).__name__}). Check the ODBC driver, network and .env settings.',file=sys.stderr);return 2
 if args.database and any((args.po,args.pop,args.meta,args.char_value)):
  ap.error('--database cannot be combined with file inputs')
 if not args.input_dir and not args.database and any((args.po,args.pop,args.meta,args.char_value)) and not all((args.po,args.pop,args.meta)):
  ap.error('File mode requires all of --po, --pop and --meta')
 now=datetime.now(timezone(timedelta(hours=7)));stamp=now.strftime('%d%m%Y%H%M%S')
 if args.input_dir:
  source_dir=args.input_dir.parent if args.input_dir.name.lower()=='xlsx' else args.input_dir
  out=args.out/('check_'+source_dir.name)
  stamp+='_'+now.strftime('%f')
 else:
  out=args.out/('run_'+stamp)
 # Export reports share the source folder; timestamped Excel files keep each run.
 out.mkdir(parents=True,exist_ok=bool(args.input_dir))
 logging.basicConfig(level=logging.INFO,format='%(asctime)s %(message)s',handlers=[logging.StreamHandler(),logging.FileHandler(out/'run.log',mode='w',encoding='utf-8')])
 try:
  stage(0, 'Starting validation; percentages show stage completion, not estimated runtime')
  conf=config_read(args.config)
  paths=list(dict.fromkeys(sources.values()))+cv_paths if args.input_dir else ([] if args.database else [args.po,args.pop,args.meta]+(args.char_value or []))
  if len({str(p.resolve()) for p in paths})!=len(paths):raise ValueError('ระบุ input path ซ้ำ')
  for p in paths:
   if not p.is_file():raise FileNotFoundError(p)
  stage(5, 'Hashing input files')
  manifest={}
  source.on_source=lambda p:manifest.setdefault(str(p.resolve()),digest(p))
  for number,p in enumerate(paths,1):
   LOG.info('Hashing input %s/%s: %s',number,len(paths),p)
   manifest[str(p.resolve())]=digest(p)
  (out/'config_used.json').write_text(json.dumps(conf,ensure_ascii=False,indent=2),encoding='utf-8')
  v=Validator(conf)
  from rule21 import scan_files
  text_roots=([source_dir] if args.input_dir else paths)+[source.directory]
  v.text_scan_check=lambda validator:scan_files(validator,text_roots+[Path(p) for p in manifest],on_source=source.on_source,excluded=out)
  v.run_date=now.date()
  from rule18 import read_mat_codes
  v.mat_code_pilot_lookup=lambda:read_mat_codes(args.pilot_dir,on_source=source.on_source)
  from rule17 import read_pilot
  v.pilot_lookup=lambda:read_pilot(args.pilot_dir,on_source=source.on_source)
  from rule16 import check_unique_ids
  id_current=args.input_dir.parent/'csv' if args.input_dir else None
  v.id_snapshot_check=lambda validator:check_unique_ids(validator,id_current,args.old_id_dir,on_source=source.on_source)
  stage(10, 'Reading input data')
  LOG.info('Selected rules: %s', ', '.join(map(str,selected_rules)))
  if args.input_dir:
   from export_source import read_export_inputs
   read_export_inputs(v,sources,cv_paths,args.env,on_source=lambda p:manifest.__setitem__(str(p),digest(p)))
  elif args.database and required_tables:
   from database_source import read_database
   read_database(v,args.env,tables=required_tables)
  else:
   from csv_fallback import read_with_fallback
   register=lambda p:manifest.__setitem__(str(p),digest(p))
   for t in ('po','sell','cat','o','v','l'):
    if t in required_tables:read_with_fallback(v,args.po.resolve(),t,SCHEMAS[t][0],args.env,on_source=register)
   for t in ('m','c','ch','pt','pv'):
    if t in required_tables:read_with_fallback(v,args.pop.resolve(),t,SCHEMAS[t][0],args.env,on_source=register)
   if 't' in required_tables:read_with_fallback(v,args.meta.resolve(),'t',SCHEMAS['t'][0],args.env,on_source=register)
   if 'cv' in required_tables:
    if args.char_value:v.read_cv_files([p.resolve() for p in args.char_value])
    else:read_with_fallback(v,args.po.resolve(),'cv',SCHEMAS['cv'][0],args.env,on_source=register)
  from database_source import find_resource_spec_pairs, find_product_master, find_variant_masters, find_main_models
  v.main_model_lookup=lambda codes:find_main_models(args.env,codes)
  v.resource_spec_lookup=lambda pairs:find_resource_spec_pairs(args.env,pairs)
  v.product_master_lookup=lambda codes:find_product_master(args.env,codes)
  v.variant_master_lookup=lambda codes:find_variant_masters(args.env,codes)
  from database_source import read_mat_code_catalog
  v.mat_code_catalog_lookup=lambda:read_mat_code_catalog(args.env)
  stage(25, 'Input data loaded; starting rules')
  v.run(selected_rules)
  summary=v.summary();summary['input_sha256']=manifest;summary['run_time_bangkok']=now.isoformat()
  # Ensure the sources did not change while being read.
  stage(75, 'All rules finished; verifying source file hashes')
  if any(digest(Path(p))!=sha for p,sha in manifest.items()):raise RuntimeError('Input changed during validation')
  LOG.info('Exporting Error-only Excel report')
  stage(80, 'Writing and verifying Error report')
  summary['report_rows_per_sheet']=args.report_rows_per_sheet
  report_last=max(16, max(selected_rules))
  summary['error_report_rows']=export_report(v,out/f'Result_check_PO_POP_01-{report_last}_ErrorOnly_{stamp}.xlsx','ERROR',rows_per_sheet=args.report_rows_per_sheet)
  if 17 in selected_rules:
   from rule17 import export_pilot
   summary['pilot_report_rows']=export_pilot(v,out/f'Result_Rule17_Pilot_{stamp}.xlsx',args.report_rows_per_sheet)
  if '18_mat_code_rows' in v.coverage:
   summary['mat_code_mapping_report_rows']=export_report(
       v,out/f'Result_Rule18_MatCode_Mapping_{stamp}.xlsx','MAT_CODE',
       rows_per_sheet=args.report_rows_per_sheet)
  if v.main_model_passes:
   summary['main_model_null_report_rows']=export_report(v,out/f'Result_Rule7_NoMainModel_{stamp}.xlsx','PASS',rows_per_sheet=args.report_rows_per_sheet)
  if any(i['severity']!='ERROR' for i in v.issues):
   stage(90, 'Writing and verifying Review/Warning report')
   summary['review_report_rows']=export_report(v,out/f'Result_Review_Warning_{stamp}.xlsx','REVIEW',rows_per_sheet=args.report_rows_per_sheet)
  # Independent report serialization audit is mandatory (all cells, all sheets).
  stage(98, 'Writing validation summaries')
  summary['report_verification']='All written cells reopened and matched; no sampling'
  (out/'summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
  lines=['PO/POP validation '+stamp, 'Selected rules: '+', '.join(map(str,selected_rules))]
  for r in summary['rules']:lines.append(f"Rule {r['rule']}: {r['status']} | Errors={r['error_cases']} | Review={r['review_cases']} | Warning={r['warning_cases']}")
  lines+=['Input issues: '+str(summary['input_issues']),'Report: '+str(out.resolve()),'CSV source row = logical record, header = 1.']
  (out/'summary.txt').write_text('\n'.join(lines),encoding='utf-8');print('\n'.join(lines))
  stage(100, 'Validation and report generation finished; see summary for rule results')
  if summary['input_issues'] or any(r['review_cases'] for r in summary['rules']):return 2
  return 1 if any(r['error_cases'] for r in summary['rules']) else 0
 except Exception as e:
  LOG.exception('Validation did not complete')
  (out/'FAILED.json').write_text(json.dumps({'complete':False,'error':str(e),'type':type(e).__name__},ensure_ascii=False,indent=2),encoding='utf-8')
  return 2


if __name__=='__main__':
 sys.exit(main())
