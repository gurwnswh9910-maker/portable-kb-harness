"""Bounded verified pending changes, independent of ordinary memory recall."""
import difflib
import hashlib
import json
from pathlib import Path
import time
from change_delivery import _inventory, _read


def _hash(raw):
    return hashlib.sha256(raw).hexdigest()


def choices_schema():
    return {'type':'array','maxItems':32,'items':{'type':'object','properties':{
        'id':{'type':'string'},'hunks':{'type':'array','minItems':1,'items':{'type':'string'}},
        'reason':{'type':'string','minLength':1,'maxLength':1000}},
        'required':['id','hunks','reason'],'additionalProperties':False}}


def _tables(con):
    con.execute('CREATE TABLE IF NOT EXISTS change_hunk_receipts (session TEXT,job TEXT,path TEXT,hunk TEXT,delivered REAL,PRIMARY KEY(session,job,path,hunk))')


def _hunks(old,new):
    result=[]
    old_lines,new_lines=old.splitlines(),new.splitlines()
    groups=[]
    for tag,a,b,x,y in difflib.SequenceMatcher(None,old_lines,new_lines,autojunk=False).get_opcodes():
        if tag=='equal':continue
        if tag=='replace' and b-a==y-x:
            groups.extend([[(tag,a+i,a+i+1,x+i,x+i+1)] for i in range(b-a)])
        elif tag=='insert':
            groups.extend([[(tag,a,b,i,i+1)] for i in range(x,y)])
        elif tag=='delete':
            groups.extend([[(tag,i,i+1,x,y)] for i in range(a,b)])
        else:
            groups.append([(tag,a,b,x,y)])
    for group in groups:
        group=list(group)
        a,b,x,y=group[0][1],group[-1][2],group[0][3],group[-1][4]
        lines=[f'@@ -{a+1},{b-a} +{x+1},{y-x} @@']
        for tag,i,j,k,l in group:
            if tag!='equal':
                lines.extend('-'+line for line in old_lines[i:j])
                lines.extend('+'+line for line in new_lines[k:l])
        text='\n'.join(lines)
        result.append({'id':_hash(text.encode()),'text':text,
            'selection_rule':'Choose this entire hunk only when every changed line helps the current task; otherwise defer it.'})
    return result


def candidates(root,cfg,con,session):
    from kb_hooks import safe_path
    from context_injection import metadata
    root=Path(root); state=safe_path(root,'.codex/kb-review');kb=safe_path(root,cfg.get('kb','knowledge_base'))
    _tables(con)
    con.execute('CREATE TABLE IF NOT EXISTS delivery_documents (session TEXT, job TEXT, path TEXT, delivered REAL, PRIMARY KEY(session,job,path))')
    rows=con.execute("SELECT * FROM jobs WHERE status='completed' AND id NOT IN (SELECT job FROM deliveries WHERE session=?) ORDER BY started DESC,id DESC LIMIT 201",(session,)).fetchall()
    coverage={'truncated':len(rows)>200,'skipped_stale':0,'skipped_unverified':0,'oversized_hunks':0,'scanned_jobs':0}
    items=[];used=0;deadline=time.monotonic()+3
    for row in rows[:200]:
        if time.monotonic()>deadline or len(items)>=32:
            coverage['truncated']=True;break
        coverage['scanned_jobs']+=1
        try:
            report=json.loads(row['report'] or '{}')
            if report.get('status')=='blocked':continue
            folder,records=_inventory(root,state,row)
        except (OSError,ValueError,KeyError,TypeError):
            coverage['skipped_unverified']+=1;continue
        for record in records:
            if len(items)>=32 or time.monotonic()>deadline:
                coverage['truncated']=True;break
            try:
                path=record['relative_path'];target=safe_path(root,path)
                if con.execute('SELECT 1 FROM delivery_documents WHERE session=? AND job=? AND path=?',(session,row['id'],path)).fetchone():
                    continue
                if not target.is_relative_to(kb) or target.suffix.casefold()!='.md' or target.name.casefold()=='agents.md':
                    raise ValueError('Pending change outside KB document scope')
                current=_read(target)
                if _hash(current)!=record['after_hash']:
                    coverage['skipped_stale']+=1;continue
                before=Path(record['before_path']);old=_read(before) if before.is_file() else b''
                new=_read(Path(record['after_path']))
                if _hash(new)!=record['after_hash'] or (record['before_hash'] is not None and _hash(old)!=record['before_hash']):
                    raise ValueError('Saved hash mismatch')
                if len(old)+len(new)>200_000 or len(old.splitlines())+len(new.splitlines())>5000:
                    raise ValueError('Diff budget exceeded')
                all_hunks=_hunks(old.decode('utf-8-sig'),new.decode('utf-8-sig'))
                seen={r[0] for r in con.execute('SELECT hunk FROM change_hunk_receipts WHERE session=? AND job=? AND path=?',(session,row['id'],path))}
                pending=[]
                for hunk in all_hunks:
                    if hunk['id'] in seen:continue
                    if used+len(hunk['text'])>24000:
                        coverage['truncated']=True;coverage['oversized_hunks']+=1;continue
                    pending.append(hunk);used+=len(hunk['text'])
                if not pending:continue
                identity=_hash(json.dumps([row['id'],path,record['before_hash'],record['after_hash']],ensure_ascii=False).encode())
                meta=metadata(new.decode('utf-8-sig').replace('\r\n','\n'))
                source_turns=[]
                try:
                    job_input=json.loads(_read(folder/'input.json',4_000_000).decode('utf-8-sig'))
                    source_turns=[{'session':turn.get('session'),'turn':turn.get('turn'),'seq':turn.get('seq')}
                        for turn in job_input.get('batch',[]) if isinstance(turn,dict)][:100]
                except (OSError,ValueError,TypeError):
                    pass
                items.append({'id':identity,'job':row['id'],'path':path,'before_hash':record['before_hash'],
                    'after_hash':record['after_hash'],'origin_session':row['session'],
                    'started':row['started'],'finished':row['finished'],'source_turns':source_turns,
                    'report_path':str(folder/'report.json'),
                    'summary':str(report.get('summary',''))[:1400],
                    'metadata':{k:meta[k] for k in ('id','title','summary','tags','roles','parents','related','aliases') if k in meta},
                    'hunks':pending,'all_hunk_ids':[h['id'] for h in all_hunks],
                    'journal':record['journal'],'provenance':record['provenance']})
            except (OSError,ValueError,UnicodeError,KeyError,TypeError):
                coverage['skipped_unverified']+=1
    return {'items':items,'coverage':coverage,'diff_chars':used}


def validate(root,cfg,con,session,candidate_payload,choices):
    if not isinstance(choices,list) or len(choices)>32:
        raise ValueError('Invalid pending change choices')
    known={item['id']:item for item in candidate_payload['items']}
    # Rebuild from live files and receipts; payload hashes and saved excerpts are
    # navigation, never authority for a stale or edited queue entry.
    live={item['id']:item for item in candidates(root,cfg,con,session)['items']}
    selected=[];seen=set()
    for choice in choices:
        if not isinstance(choice,dict) or set(choice)!={'id','hunks','reason'}:
            raise ValueError('Invalid pending change choice fields')
        identity=choice['id']
        if not isinstance(identity,str) or identity in seen or identity not in known or identity not in live:
            raise ValueError('Unknown, duplicate or stale pending change')
        seen.add(identity)
        item=live[identity]; hunks=choice['hunks'];reason=choice['reason']
        if not isinstance(reason,str) or not reason.strip() or len(reason)>1000 or not isinstance(hunks,list) or not hunks or not all(isinstance(h,str) for h in hunks) or len(set(hunks))!=len(hunks):
            raise ValueError('Pending change reason and distinct hunks required')
        original={h['id']:h for h in known[identity]['hunks']}
        current={h['id']:h for h in item['hunks']}
        if any(h not in original or h not in current or original[h]!=current[h] for h in hunks):
            raise ValueError('Unknown or modified pending change hunk')
        selected.append({**item,'hunks':[current[h] for h in hunks],'reason':reason})
    return selected
