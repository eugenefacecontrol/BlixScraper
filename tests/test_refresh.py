from dataclasses import replace
from datetime import datetime,timezone,timedelta
from threading import Event
from blixscraper.refresh import RefreshManager
from blixscraper.model import today


def test_daily_only_once_per_warsaw_day(setup,monkeypatch):
    cfg,db=setup
    calls=[]
    class FakeCollector:
        def __init__(self,c,d): calls.append(c)
        def refresh(self): return {}
    monkeypatch.setattr('blixscraper.refresh.Collector',FakeCollector)
    manager=RefreshManager(cfg,db)
    assert manager.daily_due()
    assert manager.start(daily=True)['accepted']
    manager.worker.join(timeout=2)
    assert not manager.daily_due()
    assert manager.status()['state']=='completed'
    assert len(calls)==1


def test_current_listing_requires_no_daily_collection(setup):
    cfg,db=setup
    for s in cfg.stores:
        db.save_coverage(s,{'listing_fetched_at':datetime.now(timezone.utc).isoformat()})
    assert not RefreshManager(cfg,db).daily_due()


def test_force_bypasses_cache_not_rate_limit_and_deduplicates(setup,monkeypatch):
    cfg,db=setup
    entered,release=Event(),Event()
    configs=[]
    class FakeCollector:
        def __init__(self,c,d): configs.append(c)
        def refresh(self):
            entered.set(); release.wait(2)
            return {}
    monkeypatch.setattr('blixscraper.refresh.Collector',FakeCollector)
    manager=RefreshManager(cfg,db)
    try:
        assert manager.start(force=True)['accepted']
        assert entered.wait(2)
        assert RefreshManager(cfg,db).start()['reason']=='already_running'
        assert manager.status()['running']
    finally:
        release.set(); manager.worker.join(timeout=2)
    assert configs[0].cache_hours<cfg.cache_hours
    assert configs[0].request_interval_seconds==cfg.request_interval_seconds
    assert manager.start(force=True)['reason']=='cooldown_5_minutes'


def test_failure_keeps_previous_data_and_attempt_day(setup,monkeypatch):
    cfg,db=setup
    db.save_coverage('aldi',{'listing_fetched_at':'2026-01-01T00:00:00+00:00'})
    class BrokenCollector:
        def __init__(self,c,d): pass
        def refresh(self): raise RuntimeError('network failure')
    monkeypatch.setattr('blixscraper.refresh.Collector',BrokenCollector)
    manager=RefreshManager(cfg,db)
    manager.start(daily=True); manager.worker.join(timeout=2)
    assert manager.status()['state']=='failed'
    assert db.coverage()['aldi']['listing_fetched_at'].startswith('2026-01-01')
    assert not manager.daily_due()


def test_interrupted_refresh_and_next_day_retry(setup):
    cfg,db=setup
    db.save_refresh_state({'state':'running','attempt_day':'2000-01-01','started_at':'2000-01-01T00:00:00+00:00'})
    manager=RefreshManager(cfg,db)
    assert manager.status()['state']=='interrupted'
    assert manager.daily_due()
    assert not RefreshManager(replace(cfg,auto_refresh=False),db).daily_due()


def test_failed_daily_retries_after_backoff_but_stops_after_three(setup):
    cfg,db=setup
    old=(datetime.now(timezone.utc)-timedelta(minutes=16)).isoformat()
    manager=RefreshManager(cfg,db)
    db.save_refresh_state({'state':'completed_with_errors','attempt_day':today(),'started_at':old,'finished_at':old,'attempt_count':1})
    assert manager.daily_due()
    db.save_refresh_state({'state':'failed','attempt_day':today(),'started_at':old,'finished_at':old,'attempt_count':3})
    assert not manager.daily_due()


def test_scheduler_survives_temporary_database_failure(setup,monkeypatch,caplog):
    cfg,db=setup;manager=RefreshManager(cfg,db)
    calls=[]
    def due():
        calls.append(1)
        if len(calls)==1:raise OSError('temporary DB access')
        return False
    class Stop:
        def is_set(self):return len(calls)>=2
        def wait(self,seconds):assert seconds==60
    manager.stop_event=Stop()
    monkeypatch.setattr(manager,'daily_due',due)
    manager.start_daily_scheduler();manager.scheduler.join(timeout=2)
    assert len(calls)==2 and manager.last_scheduler_error is None
    assert 'daily_scheduler_check_failed' in caplog.text


def test_state_save_failure_releases_refresh_lock(setup,monkeypatch):
    import pytest
    cfg,db=setup;manager=RefreshManager(cfg,db)
    def fail(state):raise OSError('cannot save')
    monkeypatch.setattr(db,'save_refresh_state',fail)
    with pytest.raises(OSError):manager.start()
    assert not manager.status()['running']


def test_final_state_save_failure_releases_lock(setup,monkeypatch):
    cfg,db=setup;manager=RefreshManager(cfg,db)
    class FakeCollector:
        def __init__(self,c,d):pass
        def refresh(self):return {}
    monkeypatch.setattr('blixscraper.refresh.Collector',FakeCollector)
    original=db.save_refresh_state
    def save(state):
        if state['state']=='completed':raise OSError('cannot persist result')
        original(state)
    monkeypatch.setattr(db,'save_refresh_state',save)
    manager.start();manager.worker.join(timeout=2)
    assert not manager.status()['running']


def test_retry_failed_pages_even_when_listings_fresh_and_interrupted_same_day(setup):
    cfg,db=setup;manager=RefreshManager(cfg,db)
    old=(datetime.now(timezone.utc)-timedelta(minutes=16)).isoformat()
    for s in cfg.stores:db.save_coverage(s,{'listing_fetched_at':datetime.now(timezone.utc).isoformat()})
    for state in ('completed_with_errors','running'):
        db.save_refresh_state({'state':state,'attempt_day':today(),'started_at':old,'attempt_count':1})
        assert manager.daily_due()
