"""Bounded local operational logs; never log tool arguments or receipt contents."""
from functools import wraps
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sys
import time
import traceback
from uuid import uuid4

log = logging.getLogger('blixscraper')


def configure(database):
    path=Path(database).resolve().parent/'logs'/'blixscraper.log'
    path.parent.mkdir(parents=True,exist_ok=True)
    if not any(isinstance(h,RotatingFileHandler) and h.baseFilename==str(path) for h in log.handlers):
        handler=RotatingFileHandler(path,maxBytes=2_000_000,backupCount=3,encoding='utf-8')
        handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(threadName)s %(message)s'))
        log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.propagate=False
    log.info('application_started database=%s log=%s',Path(database).resolve(),path)
    return str(path)


def observed(fn):
    @wraps(fn)
    def call(*args,**kwargs):
        request=uuid4().hex[:12]; started=time.monotonic()
        log.info('tool_started tool=%s request_id=%s',fn.__name__,request)
        try:
            result=fn(*args,**kwargs)
        except Exception as e:
            # Full frames without exception values: validation exceptions can contain receipt text.
            log.error('tool_failed tool=%s request_id=%s error_type=%s frames=%s',fn.__name__,request,type(e).__name__,''.join(traceback.format_tb(e.__traceback__)))
            if isinstance(e,ValueError):raise
            raise RuntimeError(f'{fn.__name__} failed ({type(e).__name__}); diagnostic request_id={request}. Check data/logs/blixscraper.log.') from None
        log.info('tool_completed tool=%s request_id=%s duration_seconds=%.3f',fn.__name__,request,time.monotonic()-started)
        return result
    return call
