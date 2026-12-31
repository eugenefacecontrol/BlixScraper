"""Fresh Biedronka receipt summaries without importing or awaiting background sync."""
from datetime import datetime
import fcntl
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import time
from uuid import uuid4
from .model import WARSAW,today
from .purchases import day
from .receipt_sync import amount


class LiveReceipts:
    def __init__(self,config,db):
        self.db=db
        self.sources={s.get('account','default'):s for s in config.receipt_sources if s['provider']=='biedronka'}

    def check(self,since=None,until=None,accounts=None,limit=50,offset=0):
        since=day(since) if since else today();until=day(until) if until else today()
        accounts=list(self.sources) if accounts is None else accounts
        if since>until or not 1<=limit<=100 or not 0<=offset<=100000:raise ValueError('Valid date range and pagination required')
        if not accounts or len(accounts)!=len(set(accounts)) or any(a not in self.sources for a in accounts):raise ValueError('Select unique configured Biedronka accounts')
        with open(self.db.path+'.receipts.lock','a+') as lock:
            try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:return {'state':'busy','note':'Another receipt export or Shakeomat operation is running. No fresh request sent.'}
            rows=[];reports=[];deadline=time.monotonic()+16
            with self.db.connect() as conn:
                imported={r['ref']:r['id'] for r in conn.execute("SELECT id,json_extract(payload,'$.receipt_reference') AS ref FROM receipts WHERE store='biedronka'")}
            for index,account in enumerate(accounts):
                report={'account':account,'state':'failed','matching_receipts':None};reports.append(report)
                folder=Path(self.db.path).parent/'live-receipts'/uuid4().hex;folder.mkdir(parents=True,mode=0o700)
                budget=min(8,max(.1,(deadline-time.monotonic())/(len(accounts)-index)))
                try:
                    p=subprocess.run([sys.executable,self.sources[account]['client'],'export','--account',account,'--out',str(folder)],
                                     stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,timeout=budget)
                    if p.returncode:
                        err=p.stderr.decode(errors='replace').lower()
                        code='keychain_unavailable' if 'keychain' in err else 'authentication_required' if '401' in err or 'invalid_grant' in err else 'rate_limited' if '429' in err else 'export_failed'
                        report['error_code']=code;continue
                    data=json.loads((folder/'transactions.json').read_text(encoding='utf-8-sig'))
                    if not isinstance(data,list):raise ValueError('Unexpected listing schema')
                    found=[];seen=set()
                    for row in data:
                        id=str(row['id'])
                        if id in seen:continue
                        seen.add(id)
                        dt=datetime.fromisoformat(row['date'].replace('Z','+00:00'))
                        if dt.tzinfo is None:raise ValueError('Missing source timezone')
                        date=dt.astimezone(WARSAW).date().isoformat()
                        if not since<=date<=until:continue
                        ref='retailer:biedronka:'+account+':'+sha256(id.encode()).hexdigest()
                        found.append({'account':account,'transaction_id':id,'purchased_on':date,'purchased_at':dt.astimezone(WARSAW).isoformat(),
                                      'store':'biedronka','store_name':row.get('store_name'),'total_paid_pln':amount(row['total_price']),
                                      'imported':ref in imported,'receipt_id':imported.get(ref)})
                    rows+=found;report.update(state='ok',matching_receipts=len(found),checked_at=datetime.now(WARSAW).isoformat())
                except subprocess.TimeoutExpired:report['error_code']='timeout'
                except (OSError,ValueError,KeyError,TypeError):report['error_code']='export_or_schema_failed'
            rows.sort(key=lambda r:r['purchased_at'],reverse=True)
            return {'state':'completed' if all(r['state']=='ok' for r in reports) else 'completed_with_errors',
                    'source':'live_biedronka_client','since':since,'until':until,'accounts':reports,
                    'receipts':rows[offset:offset+limit],'total_matches':len(rows),'next_offset':offset+limit if len(rows)>offset+limit else None,
                    'note':'Fresh current-transactions API export, not local cache; no archive or receipt item details requested. No receipts imported. Failed accounts are unknown, not empty. Use refresh_purchases to import; get_receipt only for non-null local receipt_id.'}
