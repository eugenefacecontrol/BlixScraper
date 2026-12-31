from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace
import fcntl
import pytest
from blixscraper.live_receipts import LiveReceipts
from blixscraper.purchases import Purchases
from hashlib import sha256


def live(setup):
    cfg,db=setup
    cfg=replace(cfg,receipt_sources=tuple({'provider':'biedronka','account':a,'client':'/local/client.py','export_dir':'/local/export'} for a in ['default','katya']))
    return LiveReceipts(cfg,db),db


def test_fresh_results_dedup_timezone_import_flag_no_database_write(setup,monkeypatch):
    m,db=live(setup)
    Purchases(db).add('biedronka','2026-12-31',[{'name':'Bread','paid_pln':'4'}],receipt_reference='retailer:biedronka:katya:'+sha256(b'tx').hexdigest())
    calls=[]
    def run(args,**kw):
        calls.append(args);out=Path(args[-1])
        assert '--details' not in args and '--archived' not in args and kw['timeout']<=8
        row={'id':'tx','date':'2026-12-30T23:30:00Z','total_price':4}
        (out/'transactions.json').write_text(json.dumps([row,row]))
        return SimpleNamespace(returncode=0,stderr=b'')
    monkeypatch.setattr('blixscraper.live_receipts.subprocess.run',run)
    r=m.check('2026-12-31','2026-12-31')
    assert r['state']=='completed' and r['total_matches']==2 and len(calls)==2
    assert next(x for x in r['receipts'] if x['account']=='katya')['imported']
    assert not next(x for x in r['receipts'] if x['account']=='default')['imported']
    assert Purchases(db).search()['total_matches']==1


def test_failed_profile_not_empty_and_second_continues(setup,monkeypatch):
    m,_=live(setup)
    def run(args,**kw):
        if 'default' in args:return SimpleNamespace(returncode=1,stderr=b'Keychain failure PRIVATE_TOKEN')
        (Path(args[-1])/'transactions.json').write_text('[]')
        return SimpleNamespace(returncode=0,stderr=b'')
    monkeypatch.setattr('blixscraper.live_receipts.subprocess.run',run)
    r=m.check('2026-12-31','2026-12-31')
    assert r['state']=='completed_with_errors' and r['accounts'][0]['matching_receipts'] is None
    assert r['accounts'][1]['matching_receipts']==0 and 'PRIVATE_TOKEN' not in str(r)


def test_busy_and_invalid_filters_do_not_export(setup,monkeypatch):
    m,db=live(setup)
    with open(db.path+'.receipts.lock','a+') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        assert m.check()['state']=='busy'
    with pytest.raises(ValueError):m.check(accounts=['unknown'])
    with pytest.raises(ValueError):m.check('2026-12-31','2026-12-01')
