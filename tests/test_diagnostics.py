import logging
import pytest
from blixscraper.diagnostics import configure,observed


def test_database_path_survives_working_directory_change(tmp_path,monkeypatch):
    from blixscraper.db import Database
    monkeypatch.chdir(tmp_path)
    db=Database('nested/data.sqlite3')
    monkeypatch.chdir(tmp_path.parent)
    db.save_refresh_state({'state':'example'})
    assert db.refresh_state()=={'state':'example'}
    assert db.path==str(tmp_path/'nested/data.sqlite3')


def test_tool_logs_correlation_without_receipt_arguments(tmp_path):
    path=configure(str(tmp_path/'data.sqlite3'))
    @observed
    def save(secret):return {'ok':True}
    @observed
    def fail(secret):raise RuntimeError(secret)
    assert save('PRIVATE_RECEIPT_VALUE')['ok']
    with pytest.raises(RuntimeError,match='request_id='):fail('PRIVATE_RECEIPT_VALUE')
    for handler in logging.getLogger('blixscraper').handlers:handler.flush()
    content=__import__('pathlib').Path(path).read_text()
    assert 'tool_completed tool=save' in content and 'tool_failed tool=fail' in content
    assert 'request_id=' in content and 'PRIVATE_RECEIPT_VALUE' not in content
