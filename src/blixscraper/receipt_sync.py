"""Import retailer exports. Credentials and authentication stay in retailer clients."""
import base64
from contextlib import nullcontext
from dataclasses import replace
from uuid import uuid4
from datetime import datetime
from decimal import Decimal
import fcntl
from hashlib import sha256
import json
import logging
from pathlib import Path
import subprocess
import sys
import threading
from .model import WARSAW
from .purchases import Purchases

log=logging.getLogger('blixscraper')


def amount(v):
    n=Decimal(str(v))
    if not n.is_finite() or n<0 or n!=n.quantize(Decimal('.01')):raise ValueError('Invalid receipt money')
    return format(n,'.2f')


def units(q,u):
    unit={'kg':'kg','l':'l','szt.':'piece','szt':'piece','pcs':'piece'}.get(str(u).strip().lower())
    return {'quantity':str(q),'unit':unit} if unit else {}


def parse(provider,row,detail):
    if provider=='biedronka':
        if str(detail['id'])!=str(row['id']):raise ValueError('Transaction ID mismatch')
        lines=[{'name':i['name'],'receipt_name':i['name'],'paid_pln':amount(i['total_price']),
                'ean':str(i['ean']) if i.get('ean') else None,'original_paid_pln':amount(i['total_price_without_discount']),
                'discount_pln':amount(i['total_discount']),**units(i['quantity'],i.get('measure_unit'))} for i in detail['items']]
        date=detail['date'];total=amount(detail['total_price']);discount=amount(detail['total_discount'])
        store=detail.get('store') or {};address=', '.join(str(store[k]) for k in ('street','zip_code','city') if store.get(k))
    else:
        if provider!='zabka':raise ValueError('Unsupported provider')
        # Decode an authenticated export's JWS payload as data, not signature verification.
        encoded=detail['data'].split('.')[1]
        d=json.loads(base64.urlsafe_b64decode(encoded+'='*(-len(encoded)%4)))['dokument']['paragon']
        lines=[]
        for entry in d['pozycja']:
            if 'towar' in entry:
                i=entry['towar']
                if i.get('oper') is not False:raise ValueError('Returns/cancellations require manual review')
                lines.append({'name':i['nazwa'],'receipt_name':i['nazwa'],'paid_pln':amount(Decimal(str(i['brutto']))/100),
                              'original_paid_pln':amount(Decimal(str(i['brutto']))/100),'discount_pln':'0.00',**units(i['ilosc'],i.get('jm'))})
            elif 'rabat' in entry:
                r=entry['rabat']
                if not lines or r.get('oper') is not False or r['nazwa']!=lines[-1]['receipt_name'] or Decimal(str(r['wart']))>0:
                    raise ValueError('Ambiguous receipt discount; manual review required')
                line=lines[-1];delta=Decimal(str(r['wart']))/100
                line['paid_pln']=amount(Decimal(line['paid_pln'])+delta)
                line['discount_pln']=amount(Decimal(line['discount_pln'])-delta)
            else:raise ValueError('Unsupported fiscal line')
        date=row['createdAt'];total=amount(Decimal(str(d['podsum']['sumaBrutto']))/100)
        money=row['paymentAmount']
        if money['currencyCode']!='PLN' or Decimal(total)!=Decimal(str(money['amount'])).scaleb(-int(money['fractionDigits'])):
            raise ValueError('Receipt/list total or currency mismatch')
        discount=amount(-Decimal(str(d['podsum'].get('sumaOpust',0)))/100)
        address=', '.join(str(v) for v in (row.get('address') or {}).values() if v)
    dt=datetime.fromisoformat(date.replace('Z','+00:00'))
    if dt.tzinfo is None:raise ValueError('Receipt timezone missing')
    return {'store':provider,'purchased_on':dt.astimezone(WARSAW).date().isoformat(),'purchased_at':dt.isoformat(),
            'items':lines,'total_paid_pln':total,'discount_total_pln':discount,'store_address':address}


class ReceiptSync:
    def __init__(self,config,db):
        self.config,self.db=config,db
        self.stop_event=threading.Event();self.worker=None

    def status(self):
        with self.db.connect() as conn:
            row=conn.execute('SELECT payload FROM receipt_sync_state WHERE id=1').fetchone()
        return {'configured_sources':len(self.config.receipt_sources),'scheduler_alive':bool(self.worker and self.worker.is_alive()),
                'last_run':json.loads(row['payload']) if row else None}

    def run(self,export=True,_lock=None):
        with (nullcontext(_lock) if _lock is not None else open(self.db.path+'.receipts.lock','a+')) as lock:
            try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:return {'state':'already_running'}
            result={'started_at':datetime.now(WARSAW).isoformat(),'sources':[]}
            purchases=Purchases(self.db)
            for source in self.config.receipt_sources:
                report={'provider':source['provider'],'account':source.get('account','default'),'saved':0,'duplicates':0,'errors':[]}
                result['sources'].append(report)
                root=Path(source['export_dir']);provider=source['provider'];account=report['account']
                try:
                    if export:
                        # One process at a time; no automatic login/SMS and no secrets in argv/logs.
                        args=[sys.executable,source['client'],'export','--account',account,'--details','--out',str(root)]
                        if provider=='biedronka':args.append('--archived')
                        subprocess.run(args,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=600,check=True)
                    data=json.loads((root/'transactions.json').read_text(encoding='utf-8-sig'))
                    if provider=='zabka' and data.get('complete') is not True:raise ValueError('Incomplete export')
                    rows=data if isinstance(data,list) else data['transactions']
                    seen=set()
                    for row in rows:
                        identifier=str(row['id'])
                        if identifier in seen:continue
                        seen.add(identifier)
                        reference='retailer:'+provider+':'+account+':'+sha256(identifier.encode()).hexdigest()
                        try:
                            # Check before parsing: previously imported receipts remain stable.
                            with self.db.connect() as conn:
                                duplicate=conn.execute("SELECT 1 FROM receipts WHERE json_extract(payload,'$.receipt_reference')=? AND store=?",(reference,provider)).fetchone()
                            if duplicate:report['duplicates']+=1;continue
                            folder='details' if provider=='biedronka' else 'json'
                            detail=json.loads((root/folder/(sha256(identifier.encode()).hexdigest()+'.json')).read_text())
                            receipt=parse(provider,row,detail)
                            receipt['receipt_reference']=reference
                            receipt['source_text']=json.dumps({'provider':provider,'account':account,'transaction_id':identifier,'parsed_receipt':receipt},ensure_ascii=False)
                            saved=purchases.add(**receipt,source='retailer_export')
                            report['saved' if saved['status']=='saved' else 'duplicates']+=1
                        except Exception as e:
                            report['errors'].append({'transaction_hash':sha256(identifier.encode()).hexdigest()[:16],'error_type':type(e).__name__,'reason':str(e)[:180] if type(e) is ValueError else None})
                            log.warning('receipt_import_failed provider=%s account=%s transaction_hash=%s error_type=%s',provider,account,sha256(identifier.encode()).hexdigest()[:16],type(e).__name__)
                except Exception as e:
                    report['errors'].append({'stage':'export_or_listing','error_type':type(e).__name__})
                    log.warning('receipt_sync_source_failed provider=%s account=%s error_type=%s',provider,account,type(e).__name__)
            result['finished_at']=datetime.now(WARSAW).isoformat()
            result['state']='completed_with_errors' if any(r['errors'] for r in result['sources']) else 'completed'
            with self.db.connect() as conn:conn.execute('INSERT OR REPLACE INTO receipt_sync_state VALUES(1,?)',(json.dumps(result),))
            log.info('receipt_sync_finished state=%s saved=%s errors=%s',result['state'],sum(r['saved'] for r in result['sources']),sum(len(r['errors']) for r in result['sources']))
            return result

    def start(self):
        if not self.config.receipt_sources or self.worker and self.worker.is_alive():return
        def loop():
            while not self.stop_event.is_set():
                try:self.run()
                except Exception:log.exception('receipt_sync_failed; next attempt in one hour')
                self.stop_event.wait(3600)
        self.worker=threading.Thread(target=loop,daemon=True,name='receipt-sync');self.worker.start()

    def save_job(self,job):
        with self.db.connect() as conn:
            conn.execute('INSERT OR REPLACE INTO receipt_sync_jobs VALUES(?,?)',(job['job_id'],json.dumps(job)))

    def job_status(self,job_id):
        with self.db.connect() as conn:
            row=conn.execute('SELECT payload FROM receipt_sync_jobs WHERE id=?',(job_id,)).fetchone()
        if not row:raise ValueError('Unknown purchase refresh job_id')
        job=json.loads(row['payload'])
        if job['state']=='running':
            with open(self.db.path+'.receipts.lock','a+') as lock:
                try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:return job
                with self.db.connect() as conn:
                    job=json.loads(conn.execute('SELECT payload FROM receipt_sync_jobs WHERE id=?',(job_id,)).fetchone()['payload'])
                if job['state']=='running':job['state']='interrupted'
        return job

    def request_refresh(self,providers=None,accounts=None):
        sources=self.config.receipt_sources
        for values,available in [(providers,{s['provider'] for s in sources}),(accounts,{s.get('account','default') for s in sources})]:
            if values is not None and (not values or len(values)!=len(set(values)) or not set(values)<=available):
                raise ValueError('Select unique configured providers/accounts')
        selected=tuple(s for s in sources if (providers is None or s['provider'] in providers) and (accounts is None or s.get('account','default') in accounts))
        if not selected:raise ValueError('No matching configured purchase sources')
        lock=open(self.db.path+'.receipts.lock','a+')
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            lock.close()
            return {'accepted':False,'reason':'busy','note':'Receipt sync or Shakeomat is already running. Check data_status and retry later; no second export started.'}
        job={'job_id':uuid4().hex,'state':'running','started_at':datetime.now(WARSAW).isoformat(),
             'selected_sources':[{'provider':s['provider'],'account':s.get('account','default')} for s in selected]}
        def work():
            try:
                result=ReceiptSync(replace(self.config,receipt_sources=selected),self.db).run(_lock=lock)
                job.update(state=result['state'],result=result)
            except Exception as e:
                log.error('purchase_refresh_job_failed job_id=%s error_type=%s',job['job_id'],type(e).__name__)
                job.update(state='failed',error_type=type(e).__name__)
            finally:
                try:
                    job['finished_at']=datetime.now(WARSAW).isoformat();self.save_job(job)
                finally:lock.close()
        try:
            self.save_job(job)
            threading.Thread(target=work,daemon=True,name='purchase-refresh').start()
        except Exception:lock.close();raise
        return {'accepted':True,'job_id':job['job_id'],'state':'running','next_step':'Poll purchase_refresh_status(job_id). Only after completion use search_purchases; never repeat refresh to poll.'}
