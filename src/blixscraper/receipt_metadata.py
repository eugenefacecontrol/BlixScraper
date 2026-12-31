"""Receipt list and explicit purchaser labels, independent of retailer profiles."""
import json
from .model import fold
from .purchases import day


class ReceiptMetadata:
    def __init__(self,db):self.db=db

    def list(self,since=None,until=None,store=None,account=None,purchased_by=None,limit=20,offset=0):
        if not 1<=limit<=100 or not 0<=offset<=100000:raise ValueError('Invalid pagination')
        since=day(since) if since else '0001-01-01';until=day(until) if until else '9999-12-31'
        if since>until:raise ValueError('Invalid date range')
        with self.db.connect() as conn:
            buyers={r['receipt_id']:r['buyer'] for r in conn.execute('SELECT * FROM receipt_buyers')}
            rows=conn.execute('SELECT payload FROM receipts WHERE purchased_on BETWEEN ? AND ? AND NOT EXISTS (SELECT 1 FROM receipt_duplicates WHERE duplicate_id=receipts.id) ORDER BY purchased_on DESC,id',(since,until)).fetchall()
        receipts=[]
        for row in rows:
            r=json.loads(row['payload']);ref=str(r.get('receipt_reference') or '');profile=ref.split(':')[2] if ref.startswith('retailer:') else None
            buyer=buyers.get(r['receipt_id'])
            if store is not None and fold(store)!=fold(r['store']):continue
            if account is not None and profile!=account:continue
            if purchased_by is not None and fold(buyer or '')!=fold(purchased_by):continue
            receipts.append({k:r.get(k) for k in ('receipt_id','store','purchased_on','purchased_at','total_paid_pln','discount_total_pln')}|{'account':profile,'purchased_by':buyer,'item_count':len(r['items'])})
        receipts.sort(key=lambda r:(r['purchased_on'],r['purchased_at'] or '',r['receipt_id']),reverse=True)
        return {'receipts':receipts[offset:offset+limit],'total_matches':len(receipts),'next_offset':offset+limit if len(receipts)>offset+limit else None,'note':'account is a source profile, not purchaser. Unassigned purchased_by stays null. List excludes marked duplicates.'}

    def assign(self,receipt_ids,purchased_by):
        if not 1<=len(receipt_ids)<=100 or len(set(receipt_ids))!=len(receipt_ids):raise ValueError('Select 1..100 unique receipt IDs')
        if purchased_by is not None:
            if not isinstance(purchased_by,str) or not purchased_by.strip() or len(purchased_by)>100:raise ValueError('Nonempty purchaser label <=100 characters, or null to clear')
            purchased_by=purchased_by.strip()
        with self.db.connect() as conn:
            targets=set()
            for id in receipt_ids:
                if not conn.execute('SELECT 1 FROM receipts WHERE id=?',(id,)).fetchone():raise ValueError('Unknown receipt ID; nothing changed')
                duplicate=conn.execute('SELECT canonical_id FROM receipt_duplicates WHERE duplicate_id=?',(id,)).fetchone()
                targets.add(duplicate['canonical_id'] if duplicate else id)
            for id in targets:
                if purchased_by is None:conn.execute('DELETE FROM receipt_buyers WHERE receipt_id=?',(id,))
                else:conn.execute('INSERT OR REPLACE INTO receipt_buyers VALUES(?,?)',(id,purchased_by))
        return {'status':'updated','receipt_ids':sorted(targets),'purchased_by':purchased_by}
