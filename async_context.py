"""Select in the native async hook, steer only its originating active app turn.

Abstention is silent. Selection and actual delivery have different audit states.
Unconfirmed/stale deliveries never consume change receipts or force a new turn.
"""
from __future__ import annotations
import hashlib,json,os,time,uuid,urllib.request,urllib.error
from pathlib import Path

def callback(payload, timeout=28):
    url=os.environ.get('KB_STEERING_URL','')
    if not url.startswith('http://127.0.0.1:') or not url.endswith('/hook') or not os.environ.get('KB_STEERING_TOKEN'):
        raise RuntimeError('Desktop steering bridge is not attached')
    request=urllib.request.Request(url,json.dumps(payload).encode(),
        {'Content-Type':'application/json','Authorization':'Bearer '+os.environ['KB_STEERING_TOKEN']},method='POST')
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request,timeout=timeout) as response:return json.load(response)
    except urllib.error.HTTPError as exc:
        try:return json.load(exc)
        except (ValueError,OSError):raise RuntimeError('Bridge rejected the delivery') from exc

def acknowledge(con,root,state,session,items):
    """Only the hunks actually rendered in the recorded input are acknowledged."""
    from change_selection import _tables
    from change_delivery import _inventory
    _tables(con)
    con.execute('CREATE TABLE IF NOT EXISTS delivery_documents (session TEXT,job TEXT,path TEXT,delivered REAL,PRIMARY KEY(session,job,path))')
    with con:
        for item in items:
            for hunk in item['hunks']:
                con.execute('INSERT OR IGNORE INTO change_hunk_receipts VALUES(?,?,?,?,?)',
                    (session,item['job'],item['path'],hunk['id'],time.time()))
            seen={r[0] for r in con.execute('SELECT hunk FROM change_hunk_receipts WHERE session=? AND job=? AND path=?',(session,item['job'],item['path']))}
            if set(item['all_hunk_ids'])<=seen:
                con.execute('INSERT OR IGNORE INTO delivery_documents VALUES(?,?,?,?)',(session,item['job'],item['path'],time.time()))
            row=con.execute('SELECT * FROM jobs WHERE id=?',(item['job'],)).fetchone()
            _,records=_inventory(root,state,row)
            done={r[0] for r in con.execute('SELECT path FROM delivery_documents WHERE session=? AND job=?',(session,item['job']))}
            if records and all(r['relative_path'] in done for r in records):
                con.execute('INSERT OR IGNORE INTO deliveries VALUES(?,?,?)',(session,item['job'],time.time()))

def run(root,cfg,con,state,session,data):
    from kb_hooks import lock,write_json,safe_path
    from ai_context import build,context_state,selected_changes,selected_passages
    from change_delivery import deliver
    from context_cancel import Cancellation
    from rpc import SelectionCancelled
    request={'session':session,'turn':data['turn_id'],'cwd':str(root),
             'prompt_sha256':hashlib.sha256(data.get('prompt','').replace('\r\n','\n').encode()).hexdigest()}
    delivery_id=uuid.uuid4().hex
    audit=state/'async-deliveries'/(delivery_id+'.json')
    record={**request,'delivery_id':delivery_id,'status':'started','started':time.time()}
    def finish(status,**extra):
        record.update(status=status,finished=time.time(),**extra);write_json(audit,record)
    write_json(audit,record)
    cancellation=Cancellation(state,session,data['turn_id'],data.get('_kb_context_started',record['started']),data.get('transcript_path'))
    try:
        # Per-chat serialization prevents two selectors overwriting session-scoped state.
        name=hashlib.sha256(session.encode()).hexdigest()[:24]
        with cancellation.acquire(state/('context-'+name+'.lock')):
            scope=callback({'action':'inspect',**request})
            # A fast native async hook can start just before turn/started reaches the relay.
            for attempt in range(10):
                if scope.get('error')!='Originating turn is no longer active':break
                time.sleep(.1)
                scope=callback({'action':'inspect',**request})
            if scope.get('status')!='active':
                if scope.get('error') in ('Originating turn is no longer active','Originating prompt no longer matches'):
                    finish('superseded',bridge=scope);return {}
                raise RuntimeError('Bridge scope check failed: '+str(scope))
            request['generation']=scope['generation']
            cancellation.probe=lambda:callback({'action':'inspect',**request},timeout=2)
            memory=build(root,cfg,con,session,'UserPromptSubmit',data.get('prompt',''),
                         turn=data['turn_id'],transcript=data.get('transcript_path'),cancel=cancellation.check)
            cancellation.check()
            selection=context_state(con,session)
            record['selection']=selection
            if selection['status']=='failed':raise RuntimeError(selection.get('error') or 'AI context selection failed')
            plan=[]
            changes,_=deliver(root,cfg,state,con,session,selected_changes=selected_changes(con,session),receipt_sink=plan)
            passages=selected_passages(con,session)
            if not passages and not changes:
                finish('abstain');return {}
            # Excerpts must still refer to the current files immediately before transmission.
            for path,spans in passages.items():
                current=hashlib.sha256(safe_path(root,path).read_bytes()).hexdigest()
                if any(p['sha256']!=current for p in spans):raise RuntimeError('Selected source changed before delivery')
            text='\n\n'.join(x for x in (changes,memory if passages else '') if x)
            if len(text)>64000:raise RuntimeError('Selected context exceeds delivery limit')
            record['context']=text;record['receipt_plan']=plan;write_json(audit,record)
            cancellation.check()
            result=callback({'action':'deliver',**request,'delivery_id':delivery_id,'context':text})
            if result.get('status')=='recorded':
                acknowledge(con,root,state,session,plan)
                finish('recorded',bridge=result)
                return {}
            if result.get('status')=='not_delivered':
                if result.get('error') in ('Originating turn is no longer active','User input has changed','Originating prompt no longer matches'):
                    finish('superseded',bridge=result);return {}
                raise RuntimeError('Bridge rejected context: '+str(result))
            raise RuntimeError('Delivery accepted but not confirmed; change receipts retained')
    except SelectionCancelled as exc:
        finish('cancelled',reason=str(exc))
        return {}
    except Exception as exc:
        finish('failed',error=type(exc).__name__+': '+str(exc)[:1000])
        return {'_hook_failed':True,'systemMessage':'Async KB context delivery failed; not counted as delivered. Inspect '+str(audit)}
