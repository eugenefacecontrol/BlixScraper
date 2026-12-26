"""Conservative receipt reconciliation, reversible exclusions, and monthly analytics."""
from collections import defaultdict
from decimal import Decimal
from difflib import SequenceMatcher
import json
import re
from .model import fold


def label(s):
    return re.sub(r'[^a-z0-9]','',fold(s))


def same_contents(a,b):
    def groups(receipt):
        result=defaultdict(Decimal)
        for item in receipt['items']:
            result[label(item.get('receipt_name') or item['name'])]+=Decimal(item['paid_pln'])
        return sorted(result.items())
    left,right=groups(a),groups(b)
    if len(left)!=len(right):return False
    candidates=[[j for j,(name,paid) in enumerate(right) if amount==paid and
                 (key==name or SequenceMatcher(None,key,name).ratio()>=.72)] for key,amount in left]
    if any(not c for c in candidates):return False
    # Bipartite matching: all name groups and exact grouped payments must reconcile.
    owners={}
    def match(i,seen):
        for j in candidates[i]:
            if j in seen:continue
            seen.add(j)
            if j not in owners or match(owners[j],seen):owners[j]=i;return True
        return False
    return all(match(i,set()) for i in sorted(range(len(left)),key=lambda i:len(candidates[i])))


def audit(db,apply=False):
    with db.connect() as conn:receipts=[json.loads(r['payload']) for r in conn.execute('SELECT payload FROM receipts ORDER BY id')]
    manual=[];imports=defaultdict(list)
    def key(r):return fold(r['store']),r['purchased_on'],Decimal(r['total_paid_pln'])
    for r in receipts:
        if str(r.get('receipt_reference') or '').startswith('retailer:'):imports[key(r)].append(r)
        else:manual.append(r)
    confirmed=[];unresolved=[]
    with db.connect() as conn:already_excluded={r[0] for r in conn.execute('SELECT duplicate_id FROM receipt_duplicates')}
    for r in manual:
        if r['receipt_id'] in already_excluded:continue
        candidates=imports[key(r)]
        if not candidates:continue
        matches=[c for c in candidates if same_contents(r,c)]
        pair={'receipt_id':r['receipt_id'],'date':r['purchased_on'],'total_pln':r['total_paid_pln'],
              'candidates':[c['receipt_id'] for c in candidates]}
        if len(candidates)==1 and len(matches)==1:
            confirmed.append({**pair,'canonical_id':matches[0]['receipt_id'],'reason':'same_shop_date_total_and_reconciled_name_group_payments'})
        else:unresolved.append(pair)
    if apply:
        with db.connect() as conn:
            for pair in confirmed:
                conn.execute('INSERT OR IGNORE INTO receipt_duplicates VALUES(?,?,?)',(pair['receipt_id'],pair['canonical_id'],json.dumps(pair)))
    with db.connect() as conn:excluded={r[0] for r in conn.execute('SELECT duplicate_id FROM receipt_duplicates')}
    kept=[r for r in receipts if r['receipt_id'] not in excluded]
    monthly={};products={}
    for r in kept:
        ref=str(r.get('receipt_reference') or '');profile=ref.split(':')[2] if ref.startswith('retailer:') else 'manual_unassigned'
        k=(profile,r['purchased_on'][:7])
        m=monthly.setdefault(k,{'profile':profile,'month':k[1],'receipts':0,'paid':Decimal(0),'discount_known':Decimal(0),'discount_receipts':0,'last_date':r['purchased_on']})
        m['receipts']+=1;m['paid']+=Decimal(r['total_paid_pln']);m['last_date']=max(m['last_date'],r['purchased_on'])
        if r.get('discount_total_pln') is not None:m['discount_known']+=Decimal(r['discount_total_pln']);m['discount_receipts']+=1
        seen=set()
        for i in r['items']:
            name=i.get('receipt_name') or i['name'];productkey=(profile,k[1],label(name))
            p=products.setdefault(productkey,{'profile':profile,'month':k[1],'name':name,'receipt_count':0,'paid':Decimal(0)})
            p['paid']+=Decimal(i['paid_pln'])
            if productkey not in seen:p['receipt_count']+=1;seen.add(productkey)
    for m in monthly.values():
        m['average_paid_pln']=str((m['paid']/m['receipts']).quantize(Decimal('.01')))
        m['paid_pln']=str(m.pop('paid'));m['known_discounts_pln']=str(m.pop('discount_known'))
    for p in products.values():p['paid_pln']=str(p.pop('paid'))
    return {'applied':apply,'confirmed':confirmed,'unresolved':unresolved,'excluded_receipts':len(excluded),
            'excluded_total_pln':str(sum((Decimal(r['total_paid_pln']) for r in receipts if r['receipt_id'] in excluded),Decimal(0))),
            'before_count':len(receipts),'after_count':len(kept),'monthly':sorted(monthly.values(),key=lambda m:(m['profile'],m['month'])),
            'monthly_products':sorted(products.values(),key=lambda p:(p['profile'],p['month'],-p['receipt_count'],p['name'])),
            'limitations':['Profile labels do not identify purchaser or consumer.','Missing months are missing observations, not zero spending.',
                          'Unresolved candidate duplicates remain included; totals are provisional.','Current month is incomplete.',
                          'Name similarity is used only for whole-receipt reconciliation, never product-catalogue merging.']}


def confirm_pair(db,duplicate_id,canonical_id,reason):
    """Record an explicitly reviewed candidate; never silently resolve uncertain matches."""
    if not reason.strip():raise ValueError('Review reason required')
    with db.connect() as conn:
        rows={r['id']:json.loads(r['payload']) for r in conn.execute('SELECT id,payload FROM receipts WHERE id IN (?,?)',(duplicate_id,canonical_id))}
        if duplicate_id==canonical_id or len(rows)!=2:raise ValueError('Two existing receipts required')
        a,b=rows[duplicate_id],rows[canonical_id]
        if (fold(a['store']),a['purchased_on'],Decimal(a['total_paid_pln']))!=(fold(b['store']),b['purchased_on'],Decimal(b['total_paid_pln'])):
            raise ValueError('Shop/date/total differ; cannot confirm this candidate')
        if str(a.get('receipt_reference') or '').startswith('retailer:') or not str(b.get('receipt_reference') or '').startswith('retailer:'):
            raise ValueError('Expected manual duplicate and imported canonical receipt')
        payload={'receipt_id':duplicate_id,'canonical_id':canonical_id,'reason':reason,'review':'explicit_whole_receipt_review'}
        conn.execute('INSERT OR REPLACE INTO receipt_duplicates VALUES(?,?,?)',(duplicate_id,canonical_id,json.dumps(payload)))
