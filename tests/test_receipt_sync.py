import base64
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import pytest
from blixscraper.receipt_sync import ReceiptSync,parse
from blixscraper.purchases import Purchases


def fixture(provider,root,id='tx'):
    row={'id':id,'createdAt':'2026-12-26T23:30:00Z','paymentAmount':{'amount':398,'fractionDigits':2,'currencyCode':'PLN'}}
    if provider=='biedronka':
        data={'id':id,'date':'2026-12-26T23:30:00Z','total_price':'3.98','total_discount':'1.02','items':[
            {'name':'Test product','quantity':2,'measure_unit':'SZT','total_price':'3.98','total_price_without_discount':'5.00','total_discount':'1.02'}]}
        listing=[row];folder='details'
    else:
        doc={'dokument':{'paragon':{'pozycja':[{'towar':{'nazwa':'Test product','ilosc':'2','jm':'szt.','brutto':500,'oper':False}},
                        {'rabat':{'nazwa':'Test product','wart':-102,'oper':False}}], 'podsum':{'sumaBrutto':398,'sumaOpust':-102}}}}
        data={'data':'e30.'+base64.urlsafe_b64encode(json.dumps(doc).encode()).decode().rstrip('=')+'.placeholder'}
        listing={'complete':True,'transactions':[row]};folder='json'
    root.mkdir(parents=True,exist_ok=True);(root/folder).mkdir(exist_ok=True)
    (root/'transactions.json').write_text(json.dumps(listing))
    (root/folder/(sha256(id.encode()).hexdigest()+'.json')).write_text(json.dumps(data))
    return row,data


def source(provider,root,account='default'):
    return {'provider':provider,'account':account,'client':str(root/'client.py'),'export_dir':str(root)}


def test_two_retailers_accounts_and_idempotent_import(setup,tmp_path):
    cfg,db=setup;providers=['biedronka','zabka']
    sources=[]
    for provider in providers:
        root=tmp_path/provider;fixture(provider,root);sources.append(source(provider,root))
    sources.append({**sources[0],'account':'second'})
    cfg=replace(cfg,receipt_sources=tuple(sources));sync=ReceiptSync(cfg,db)
    first=sync.run(export=False)
    assert first['state']=='completed' and sum(s['saved'] for s in first['sources'])==3
    assert sum(s['duplicates'] for s in sync.run(export=False)['sources'])==3
    rows=Purchases(db).search()['purchases']
    assert len(rows)==3 and all(r['paid_pln']=='3.98' and r['purchased_on']=='2026-12-27' for r in rows)
    assert sync.status()['last_run']['state']=='completed'


def test_bad_receipt_isolated_total_validation_and_no_overwrite(setup,tmp_path):
    cfg,db=setup;root=tmp_path/'b';fixture('biedronka',root)
    target=root/'details'/(sha256(b'tx').hexdigest()+'.json')
    data=json.loads(target.read_text());data['total_price']='9.00';target.write_text(json.dumps(data))
    cfg=replace(cfg,receipt_sources=(source('biedronka',root),))
    result=ReceiptSync(cfg,db).run(export=False)
    assert result['state']=='completed_with_errors' and result['sources'][0]['saved']==0
    assert not Purchases(db).search()['purchases']


def test_export_process_sequential_safe_arguments_and_failure_isolation(setup,tmp_path,monkeypatch):
    cfg,db=setup;sources=[]
    for provider in ['biedronka','zabka']:
        root=tmp_path/provider;fixture(provider,root);sources.append(source(provider,root))
    cfg=replace(cfg,receipt_sources=tuple(sources));calls=[]
    def run(args,**kwargs):
        calls.append(args)
        assert kwargs['stdin']==subprocess.DEVNULL and kwargs['timeout']==600
        if len(calls)==1:raise subprocess.TimeoutExpired(args,600)
    monkeypatch.setattr('blixscraper.receipt_sync.subprocess.run',run)
    result=ReceiptSync(cfg,db).run()
    assert result['sources'][0]['errors'] and result['sources'][1]['saved']==1
    assert '--archived' in calls[0] and '--archived' not in calls[1]


def test_ambiguous_discount_currency_and_returns_rejected(tmp_path):
    row,data=fixture('zabka',tmp_path/'z')
    row['paymentAmount']['currencyCode']='EUR'
    with pytest.raises(ValueError):parse('zabka',row,data)
    row['paymentAmount']['currencyCode']='PLN'
    v=data['data'].split('.')[1];doc=json.loads(base64.urlsafe_b64decode(v+'='*(-len(v)%4)))
    doc['dokument']['paragon']['pozycja'][1]['rabat']['nazwa']='Another product'
    data['data']='e30.'+base64.urlsafe_b64encode(json.dumps(doc).encode()).decode()+'.placeholder'
    with pytest.raises(ValueError):parse('zabka',row,data)


def test_sync_config_rejects_duplicate_accounts_and_relative_scripts(setup,tmp_path):
    cfg,_=setup;s=source('zabka',tmp_path)
    with pytest.raises(ValueError):replace(cfg,receipt_sources=(s,s))
    with pytest.raises(ValueError):replace(cfg,receipt_sources=({**s,'client':'relative.py'},))


def test_manual_background_refresh_selected_accounts_and_dedup(setup,tmp_path,monkeypatch):
    from threading import Event
    cfg,db=setup;root=tmp_path/'b';fixture('biedronka',root)
    cfg=replace(cfg,receipt_sources=(source('biedronka',root),source('biedronka',root,'katya')))
    monkeypatch.setattr('blixscraper.receipt_sync.subprocess.run',lambda *a,**k:None)
    sync=ReceiptSync(cfg,db);done=Event();original=sync.save_job
    def save(job):
        original(job)
        if job['state']!='running':done.set()
    monkeypatch.setattr(sync,'save_job',save)
    started=sync.request_refresh(['biedronka'],['katya'])
    assert started['accepted'] and done.wait(2)
    result=sync.job_status(started['job_id'])
    assert result['state']=='completed' and len(result['result']['sources'])==1
    assert result['result']['sources'][0]['account']=='katya'
    assert result['result']['sources'][0]['saved']==1
    done.clear();again=sync.request_refresh(['biedronka'],['katya']);assert done.wait(2)
    assert sync.job_status(again['job_id'])['result']['sources'][0]['duplicates']==1


def test_manual_refresh_busy_invalid_and_interrupted(setup,tmp_path):
    import fcntl
    cfg,db=setup;cfg=replace(cfg,receipt_sources=(source('biedronka',tmp_path),));sync=ReceiptSync(cfg,db)
    with open(db.path+'.receipts.lock','a+') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        assert sync.request_refresh()['reason']=='busy'
    for providers,accounts in [(['evil'],None),(None,[]),(None,['default','default']),(None,['missing'])]:
        with pytest.raises(ValueError):sync.request_refresh(providers,accounts)
    sync.save_job({'job_id':'old','state':'running'})
    assert sync.job_status('old')['state']=='interrupted'


def test_manual_refresh_worker_failure_persists_and_releases_lock(setup,tmp_path,monkeypatch):
    from threading import Event
    cfg,db=setup;cfg=replace(cfg,receipt_sources=(source('biedronka',tmp_path),));sync=ReceiptSync(cfg,db)
    done=Event();save=sync.save_job
    def record(job):
        save(job)
        if job['state']!='running':done.set()
    monkeypatch.setattr(sync,'save_job',record)
    def fail(*a,**kw):raise OSError('database temporarily unavailable')
    monkeypatch.setattr(ReceiptSync,'run',fail)
    started=sync.request_refresh();assert done.wait(2)
    assert sync.job_status(started['job_id'])['state']=='failed'
