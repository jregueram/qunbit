"""Independently join native proposals to physical receipts at the original cutoff."""
import json
from contextlib import closing
from backend.qwen_peer import proposal_hash
from backend.native_quantum import ibm_readout
from engines.quantum import paper_limits
from engines.quantum.physical import digest
from paper_trading.native_cutover_preflight import fingerprint


def replay(root,request,d,proof,proposal):
    from backend.station import read
    if proposal.get('action')!='pending' or d['side']!='buy' or d['action']!='wait':
        return None
    pending=dict(proposal,action='pass')
    required=pending.pop('pretrade_required')
    actual=proposal_hash(request,pending)
    if required['digest']!=actual or proof['proposal_hash']!=actual or proof['request_id']!=request:
        return None
    if any(pending[k]!=d[k] for k in ('at','physical','market','quantity','evidence','native_authorization','side')):
        return None
    original=dict(pending,physical=[],evidence=dict(pending['evidence']))
    original['evidence'].pop('quantum_review',None)
    control=proof['without_physical']
    if (proposal_hash(request,original)!=control['proposal_hash'] or control['state']!='ready' or
        control['opinion']!='PASS' or proof['hp_opinion']!='PASS' or
        not d['at']<=proof['started']<=proof['finished']<=proof['physical_comparison']['at']<proof['expires']):
        return None
    review=d['evidence']['quantum_review']
    market,side=d['market'],d['side']
    key=review['input_hash']
    with closing(read(root,'belenos-live.sqlite3')) as opp:
        spec=opp.execute("""SELECT spec FROM opportunities WHERE input_hash=?
            AND instrument=? AND side=? AND expires=? AND created<=?""",
            (key,market,side,review['expires'],d['at'])).fetchone()
    if not spec:return None
    circuit=json.loads(spec[0])
    if digest([market,side,circuit])!=key:return None
    op=(key,review['expires'],circuit)
    rows=paper_limits.readings(root,op,market,side,d['at'])
    rows.extend(ibm_readout(root,market,side,op,d['at']))
    fields=('provider','job_id','backend','instrument','side','input_hash','received','expires','target_pct')
    if not d['physical'] or not all(any(all(r[k]==v[k] for k in fields) for r in rows) for v in d['physical']):
        return None
    fill=d['native_authorization']['intent']['fill']
    if (fill['market'],fill['side'],str(fill['quantity']))!=(market,side,d['quantity']):return None
    return dict(proposal_sha256=actual,control_input_sha256=control['proposal_hash'],
                input_sha256=key,quantity=fill['quantity'],price=fill['price'],currency=fill['currency'],
                gross=fill['gross'],fee=fill['fee'],at=d['at'],physical_replay=True)


def certificate(root,since):
    from backend.station import first_effect,read
    found=first_effect(root,since)
    if not found:return None
    request=found['request']
    with closing(read(root,'qwen-final.sqlite3')) as q:
        d=json.loads(q.execute("SELECT body FROM decisions WHERE id=?",(request,)).fetchone()[0])
        if fingerprint(d)!=found['decision_sha256']:return None
        proof=d['pretrade_consensus']
        pending=q.execute('SELECT body FROM decision_history WHERE id=? AND rowid=?',(request,proof['seq'])).fetchone()
        if not pending:return None
        evidence=replay(root,request,d,proof,json.loads(pending[0]))
        if evidence:return dict(found,verification=evidence)
