from dataclasses import replace
from threading import Event
from types import SimpleNamespace
import json
from pathlib import Path
import subprocess
import pytest
from blixscraper.shakeomat import Shakeomat,ClientFailure


def manager(setup):
    cfg,db=setup
    cfg=replace(cfg,receipt_sources=tuple({'provider':'biedronka','account':account,'client':'/local/biedronka.py','export_dir':'/local/export/'+account} for account in ['default','katya']))
    return Shakeomat(cfg,db)


def wait_job(m,monkeypatch):
    done=Event();original=m.save
    def save(job):
        original(job)
        if job['state']!='running':done.set()
    monkeypatch.setattr(m,'save',save)
    return done


def test_read_only_projects_prices_and_preserves_unknowns(setup,monkeypatch):
    m=manager(setup);calls=[]
    def invoke(account,command,extra=()):
        calls.append(command)
        return {'fetched_at':'2026-12-29T08:00:00Z','shakeomat':{'items':[
            {'item':{'type':'SHAKEOMAT','offer_id':'card'}},
            {'item':{'type':'SINGLE_PRODUCT_PROMOTION','price':None,'name':'Drink','price_tag_info':'DRUGI ZA 1 ZŁ','secret':'not forwarded'}}]}}
    monkeypatch.setattr(m,'invoke',invoke)
    r=m.view(['default']);assert calls==['shakeomat']
    assert r['accounts'][0]['cards'][0]['offer_id']=='card'
    assert r['accounts'][0]['revealed_offers'][0]['price'] is None
    assert 'secret' not in r['accounts'][0]['revealed_offers'][0]


def test_async_selected_card_once_and_no_cross_account_mutation(setup,monkeypatch):
    m=manager(setup);done=wait_job(m,monkeypatch);calls=[]
    def invoke(account,command,extra=()):
        calls.append((account,list(extra)))
        if '--dry-run' in extra:return {'available_cards':[{'offer_id':'one'}]}
        return {'status':'revealed','result':{'name':'Milk','price':'1.99','limit_message':'Limit 4'},'verification':{'errors':[]}}
    monkeypatch.setattr(m,'invoke',invoke)
    started=m.start(['katya'],'one');assert started['accepted'] and done.wait(2)
    result=m.status(started['job_id'])
    assert result['state']=='completed' and len(calls)==2
    assert result['accounts'][0]['revealed'][0]['price']=='1.99'
    assert all(c[0]=='katya' for c in calls)


def test_unknown_result_stops_profile_without_retry_and_other_profile_continues(setup,monkeypatch):
    m=manager(setup);done=wait_job(m,monkeypatch);mutations=[]
    def invoke(account,command,extra=()):
        if '--dry-run' in extra:
            return {'available_cards':[{'offer_id':'one'}]} if account=='default' else {'available_cards':[]}
        mutations.append(account);raise ClientFailure('timeout_no_retry')
    monkeypatch.setattr(m,'invoke',invoke)
    started=m.start();assert done.wait(2)
    r=m.status(started['job_id']);assert mutations==['default']
    assert r['accounts'][0]['error_code']=='timeout_no_retry'
    assert r['accounts'][1]['state']=='no_available_cards'
    assert r['state']=='completed_with_errors'
    lock=m.lock();assert lock is not None;lock.close()


def test_busy_validation_and_interrupted_job(setup):
    m=manager(setup);lock=m.lock()
    try:
        assert not m.start()['accepted'] and m.view()['state']=='busy'
    finally:lock.close()
    for accounts in [['unknown'],[],['default','default']]:
        with pytest.raises(ValueError):m.start(accounts)
    with pytest.raises(ValueError):m.start(offer_id='one')
    m.save({'job_id':'old','state':'running','accounts':[]})
    assert m.status('old')['state']=='interrupted_check_journals_before_retry'


def test_command_keychain_error_sanitized_and_no_mutation_retry(setup,monkeypatch):
    m=manager(setup);calls=[]
    def run(args,**kwargs):
        calls.append(args)
        assert kwargs['stdin']==subprocess.DEVNULL
        return SimpleNamespace(returncode=1,stderr=b'Keychain unavailable PRIVATE_SECRET')
    monkeypatch.setattr('blixscraper.shakeomat.subprocess.run',run)
    r=m.view(['default']);assert r['accounts'][0]['error_code']=='keychain_locked'
    assert 'PRIVATE_SECRET' not in str(r) and len(calls)==1


def test_repeated_card_stops_after_single_success(setup,monkeypatch):
    m=manager(setup);done=wait_job(m,monkeypatch);mutations=[]
    def invoke(account,command,extra=()):
        if '--dry-run' in extra:return {'available_cards':[{'offer_id':'same'}]}
        mutations.append(1);return {'status':'revealed','result':{'name':'Milk'}}
    monkeypatch.setattr(m,'invoke',invoke)
    started=m.start(['default']);assert done.wait(2)
    assert len(mutations)==1
    assert m.status(started['job_id'])['accounts'][0]['state']=='same_card_returned_stopped'
