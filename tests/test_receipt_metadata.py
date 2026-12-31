import pytest
from blixscraper.purchases import Purchases
from blixscraper.receipt_metadata import ReceiptMetadata


def test_latest_receipts_buyer_edit_clear_and_atomic_validation(setup):
    _,db=setup;p=Purchases(db);m=ReceiptMetadata(db)
    a=p.add('biedronka','2026-12-29',[{'name':'Milk','paid_pln':'5'}],receipt_reference='retailer:biedronka:katya:id')['receipt']
    b=p.add('biedronka','2026-12-30',[{'name':'Bread','paid_pln':'4'}])['receipt']
    assert m.list(limit=1)['receipts'][0]['receipt_id']==b['receipt_id']
    assert m.list(account='katya')['receipts'][0]['purchased_by'] is None
    m.assign([a['receipt_id']],'Евгений')
    assert p.receipt(a['receipt_id'])['purchased_by']=='Евгений'
    assert next(x for x in p.search()['purchases'] if x['receipt_id']==a['receipt_id'])['purchased_by']=='Евгений'
    assert m.list(purchased_by='Евгений')['total_matches']==1
    with pytest.raises(ValueError):m.assign([a['receipt_id'],'missing'],'Катя')
    assert p.receipt(a['receipt_id'])['purchased_by']=='Евгений'
    m.assign([a['receipt_id']],None)
    assert p.receipt(a['receipt_id'])['purchased_by'] is None
