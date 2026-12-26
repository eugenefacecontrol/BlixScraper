from blixscraper.purchases import Purchases
from blixscraper.purchase_audit import audit,same_contents


def test_grouped_lines_match_typo_but_not_unrelated_goods():
    a={'items':[{'name':'Twarog Chudy 250g','paid_pln':'7.18'}]}
    b={'items':[{'name':'TwarogChudy250g','paid_pln':'3.59'},{'name':'TwarogChudy250g','paid_pln':'3.59'}]}
    assert same_contents(a,b)
    b['items'][0]['name']='Chocolate'
    assert not same_contents(a,b)


def test_exclusion_is_idempotent_preserves_receipt_and_reverts_on_canonical_deletion(setup):
    _,db=setup;p=Purchases(db)
    args={'store':'biedronka','purchased_on':'2026-10-10','items':[{'name':'Milk','paid_pln':'4'}],'total_paid_pln':'4'}
    manual=p.add(**args)['receipt'];canonical=p.add(**args,receipt_reference='retailer:biedronka:katya:id')['receipt']
    assert len(audit(db)['confirmed'])==1 and p.search()['total_matches']==2
    report=audit(db,True);assert report['after_count']==1 and report['excluded_total_pln']=='4.00'
    assert p.search()['total_matches']==1 and p.receipt(manual['receipt_id'])
    assert audit(db,True)['excluded_receipts']==1
    p.delete(canonical['receipt_id'])
    assert p.search()['total_matches']==1


def test_ambiguous_accounts_not_auto_excluded(setup):
    _,db=setup;p=Purchases(db)
    args={'store':'biedronka','purchased_on':'2026-10-10','items':[{'name':'Milk','paid_pln':'4'}]}
    p.add(**args)
    for account in ['one','two']:p.add(**args,receipt_reference='retailer:biedronka:'+account+':id')
    report=audit(db,True)
    assert not report['confirmed'] and len(report['unresolved'])==1 and report['after_count']==3


def test_explicit_review_preserves_differing_transcription(setup):
    from blixscraper.purchase_audit import confirm_pair
    import pytest
    _,db=setup;p=Purchases(db)
    a=p.add('biedronka','2026-10-10',[{'name':'Poorly transcribed','paid_pln':'10'}])['receipt']
    b=p.add('biedronka','2026-10-10',[{'name':'Original item','paid_pln':'10'}],receipt_reference='retailer:biedronka:one:id')['receipt']
    assert audit(db)['unresolved']
    confirm_pair(db,a['receipt_id'],b['receipt_id'],'Reviewed whole receipt source and arithmetic')
    assert p.receipt(a['receipt_id'])['duplicate_of']==b['receipt_id']
    assert not audit(db)['unresolved'] and p.search()['total_matches']==1
    with pytest.raises(ValueError):confirm_pair(db,a['receipt_id'],b['receipt_id'],'')
