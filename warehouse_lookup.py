"""Expose bounded, immutable pending source snapshots, never arbitrary runtime state."""
import hashlib
import json
import re
from pathlib import Path
from navigation_context import NavigationReader, outline
from kb_hooks import safe_path, COMPOSER_SUGGESTION_PREFIX
from context_injection import query_terms


def matched_failed_prompts(con,root,question):
    """Return at most four matching human submissions with frozen, project-local corroboration."""
    terms=query_terms(question)
    if not terms:return []
    if not {'job_id','intake_error'}<={r[1] for r in con.execute('PRAGMA table_info(turns)')}:
        return []
    if 'retryable' not in {r[1] for r in con.execute('PRAGMA table_info(jobs)')}:
        return []
    matches=[]
    rows=con.execute("""SELECT t.seq,t.session,t.turn,t.prompt,t.job_id
        FROM turns t JOIN jobs j ON t.job_id=j.id
        WHERE t.status='failed' AND t.intake_error IS NULL AND j.status='failed'
          AND j.retryable=0 AND j.detail='TimeoutError: Codex app-server response timeout'
          AND length(t.prompt) BETWEEN 2 AND 12000""")
    for row in rows:
        prompt=row['prompt']
        if prompt.lstrip().startswith((COMPOSER_SUGGESTION_PREFIX,'[KB_ASYNC_DELIVERY_','# AGENTS.md','<environment_context>')):
            continue
        shared=terms.intersection(query_terms(prompt))
        if shared:
            matches.append((sum(len(token) for token in shared),row['seq'],row))
    selected=[]
    for _,_,row in sorted(matches,key=lambda item:(item[0],item[1]),reverse=True)[:12]:
        job=row['job_id']
        if not re.fullmatch(r'[0-9a-f]{32}',job):continue
        try:
            path=safe_path(root,'.codex/kb-review/jobs/'+job+'/input.json')
            if path.stat().st_size>4_000_000:continue
            batch=json.loads(path.read_text(encoding='utf-8'))['batch']
            if not any(isinstance(r,dict) and all(r.get(k)==row[k] for k in ('seq','session','turn','prompt')) for r in batch):
                continue
        except (OSError,ValueError,TypeError,KeyError):continue
        selected.append(row)
        if len(selected)==4:break
    return selected


class WarehouseReader(NavigationReader):
    def __init__(self,root,roots):
        self.pending={}
        self.pending_coverage={}
        super().__init__(root,roots)

    def capture(self,con,folder,max_chars=180000,max_turns=128,question=''):
        active="('open','pending','interrupted','reviewing','queued')"
        count=con.execute('SELECT count(*) FROM turns WHERE status IN '+active).fetchone()[0]
        size=0
        seen=set()
        for row in con.execute('SELECT seq,session,turn,prompt,answer,status,updated FROM turns WHERE status IN '+active+' ORDER BY seq DESC'):
            # Capture as JSON strings so conversation text cannot forge source/role boundaries.
            identity=json.dumps({key:row[key] for key in ('session','turn','status')},ensure_ascii=False)
            text='# Unprocessed conversation evidence — not yet reconciled into KB — '+identity+'\n'+ '\n'.join(
                key+': '+json.dumps(row[key],ensure_ascii=False) for key in row.keys())+'\n'
            if len(text)>max_chars:continue  # A large source must not hide all smaller sources.
            if size+len(text)>max_chars or len(self.pending)>=max_turns:break
            path=safe_path(self.root,(folder/self.filename(row['seq'])).relative_to(self.root).as_posix())
            path.write_text(text,encoding='utf-8');size+=len(text)
            self.pending[str(path)]=path
            seen.add(row['seq'])
        related=matched_failed_prompts(con,self.root,question)
        for row in related:
            path=safe_path(self.root,(folder/('prior-user-'+str(row['seq'])+'.md')).relative_to(self.root).as_posix())
            identity={k:row[k] for k in ('seq','session','turn','job_id')}
            text=('# Matched previous user submission — timed-out review, not a reconciled KB decision\n'
                  +json.dumps(identity,ensure_ascii=False)+'\nuser_prompt: '+json.dumps(row['prompt'],ensure_ascii=False)+'\n')
            path.write_text(text,encoding='utf-8')
            self.pending[str(path)]=path
        total=con.execute("SELECT count(*) FROM turns WHERE status NOT IN ('completed','ignored')").fetchone()[0]
        self.pending_coverage={'total_unprocessed':total,'captured':len(self.pending),
            'eligible_recent':count,'captured_recent':len(seen),'matched_timeout_prompts':len(related),
            'order':'newest capture sequence first; sequence does not establish semantic supersession',
            'incomplete':len(self.pending)<total,
            'meaning':'Original user/assistant messages, including open/interrupted work. Pending describes maintenance, not whether the user adopted a decision. Follow source corrections and adoption conditions.'}

    @staticmethod
    def filename(seq):return 'pending-'+str(seq)+'.md'

    def path(self,value):
        p=Path(value)
        if not p.is_absolute():p=self.root/p
        if str(p) in self.pending:
            return safe_path(self.root,p.relative_to(self.root).as_posix())
        return super().path(value)

    def prepare(self,*args,**kwargs):
        payload=super().prepare(*args,**kwargs)
        cards=[]
        for p in self.pending.values():
            raw=p.read_bytes();text=raw.decode('utf-8')
            doc={'path':p.relative_to(self.root).as_posix(),'sha256':hashlib.sha256(raw).hexdigest(),
                 'start_line':1,'end_line':len(text.splitlines()),'text':text}
            self.documents.append(doc);card=outline(doc);self.outlines.append(card);cards.append(card)
        # Pending sources remain navigable even if the KB navigation itself is paginated.
        payload['pending_sources']=cards
        payload['pending_coverage']=self.pending_coverage
        self.preparation['pending_coverage']=self.pending_coverage
        return payload
