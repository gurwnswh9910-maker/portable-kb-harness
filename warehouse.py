"""Durable project registry and bounded periodic maintenance. No per-turn model."""
import json
import os
from pathlib import Path
import sqlite3
import time
import uuid

INTERVAL_SECONDS = 300
MAX_ATTEMPTS = 3
MAX_BATCH_CHARS = 180_000
MAX_BATCH_TURNS = 128
# A conversation is reviewed once it has been quiet for SETTLE_SECONDS, so later turns
# that reverse earlier ones are read together; SETTLE_MAX_WAIT bounds the delay.
SETTLE_SECONDS = 0          # opt-in per project with "settle_seconds" (recommended 1800)
SETTLE_MAX_WAIT = 4 * 3600


def home_path():
    from scope_guard import check
    home=Path(os.environ.get('CODEX_HOME',Path.home()/'.codex')).absolute()
    check(home)
    return home


def registry():
    from scope_guard import check
    path=home_path()/'kb-warehouse/registry.sqlite';check(path)
    path.parent.mkdir(parents=True,exist_ok=True)
    con=sqlite3.connect(path,timeout=5);con.row_factory=sqlite3.Row
    try:
        con.execute('CREATE TABLE IF NOT EXISTS projects (root TEXT PRIMARY KEY,last_run REAL NOT NULL DEFAULT 0,last_seen REAL NOT NULL,detail TEXT)')
    except BaseException:
        con.close()
        raise
    return con


def register_project(root):
    con=registry()
    try:
        with con:con.execute('INSERT INTO projects(root,last_seen) VALUES(?,?) ON CONFLICT(root) DO UPDATE SET last_seen=excluded.last_seen',
                            (str(root),time.time()))
    finally:con.close()


def registered_projects():
    con=registry()
    try:return [r['root'] for r in con.execute('SELECT root FROM projects ORDER BY last_run,root')]
    finally:con.close()


def migrate(con):
    for table,columns in {
        'turns':{
            'job_id':'TEXT',
            'intake_error':'TEXT',
            'intake_card':'TEXT',
            'intake_action':'TEXT',
            'explode_count':'INTEGER NOT NULL DEFAULT 0',
            'explode_kind':'TEXT',
            'next_retry_at':'REAL NOT NULL DEFAULT 0',
            'source_agent':"TEXT NOT NULL DEFAULT 'codex'",
        },
        'jobs':{'attempts':'INTEGER NOT NULL DEFAULT 0','next_attempt':'REAL NOT NULL DEFAULT 0',
                'retryable':'INTEGER NOT NULL DEFAULT 0','batch':'TEXT','parent_job':'TEXT'},
    }.items():
        known={r[1] for r in con.execute('PRAGMA table_info('+table+')')}
        for column,definition in columns.items():
            if column not in known:
                try:con.execute('ALTER TABLE '+table+' ADD COLUMN '+column+' '+definition)
                except sqlite3.OperationalError:
                    if column not in {r[1] for r in con.execute('PRAGMA table_info('+table+')')}:raise
    con.execute('''
        CREATE TABLE IF NOT EXISTS failure_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            seq INTEGER,
            session TEXT,
            turn TEXT,
            job_id TEXT,
            failure_kind TEXT NOT NULL,
            reason TEXT NOT NULL,
            input_chars INTEGER NOT NULL DEFAULT 0,
            attempt INTEGER NOT NULL DEFAULT 1,
            strategy TEXT NOT NULL,
            created REAL NOT NULL
        )
    ''')
    con.execute('''
        CREATE TABLE IF NOT EXISTS agent_cursors (
            source_key TEXT PRIMARY KEY,
            signature TEXT NOT NULL,
            meta TEXT,
            updated REAL NOT NULL
        )
    ''')
    from kb_hooks import COMPOSER_SUGGESTION_PREFIX
    con.execute("UPDATE turns SET status='ignored',intake_error='App-generated composer suggestion; not human input' "
                "WHERE job_id IS NULL AND status IN ('open','pending','interrupted') AND substr(prompt,1,?)=?",
                (len(COMPOSER_SUGGESTION_PREFIX),COMPOSER_SUGGESTION_PREFIX))
    con.commit()


def review_item(item):
    """Same conversation projection for budgeting and model input."""
    excluded = {'artifact_before','artifact_after','explode_count','explode_kind','next_retry_at'}
    base = {key:value for key,value in dict(item).items() if key not in excluded}
    if item.get('intake_card'):
        try:
            base['intake_card'] = json.loads(item['intake_card']) if isinstance(item['intake_card'], str) else item['intake_card']
        except ValueError:
            pass
        from intake_compactor import strip_noise
        # Keep short clean excerpts (with appshot/noise stripped) when compacted card exists.
        base['prompt'] = strip_noise(item.get('prompt') or '', 2500)
        base['answer'] = strip_noise(item.get('answer') or '', 2500)
    return base


def settled_sessions(con, now_ts, settle_seconds=SETTLE_SECONDS, max_wait=SETTLE_MAX_WAIT):
    """Sessions whose pending turns may be reviewed now."""
    if settle_seconds <= 0:
        return None  # no waiting
    ready = set()
    # An 'open' turn is a prompt still being answered; one left open for hours was abandoned.
    for row in con.execute("SELECT session, MAX(updated) AS last, "
                           "SUM(status='open' AND updated>?) AS active, "
                           "MIN(CASE WHEN status IN ('pending','interrupted') THEN created END) AS oldest "
                           "FROM turns GROUP BY session HAVING oldest IS NOT NULL", (now_ts - 7200,)):
        quiet = not row['active'] and now_ts - (row['last'] or 0) >= settle_seconds
        if quiet or now_ts - row['oldest'] >= max_wait:
            ready.add(row['session'])
    return ready


def choose_batch(con,max_turns=MAX_BATCH_TURNS, now_ts=None, settle_seconds=SETTLE_SECONDS, retry_priority_after=None):
    if type(max_turns) is not int or not 1<=max_turns<=MAX_BATCH_TURNS:
        raise ValueError(f'review_batch_turns must be an integer from 1 to {MAX_BATCH_TURNS}')
    now_ts = time.time() if now_ts is None else now_ts
    # An overdue retry owns one bounded pass, without mixing it into new work.
    if retry_priority_after is not None:
        retry = retry_batch(con, now_ts - max(0, int(retry_priority_after)))
        if retry[0]:
            return retry[0][:min(2,max_turns)], retry[1]
    batch=[];size=2
    ready=settled_sessions(con, now_ts, settle_seconds)
    agentic=None
    for row in con.execute("SELECT * FROM turns WHERE status IN ('pending','interrupted') AND job_id IS NULL ORDER BY seq LIMIT ?",(MAX_BATCH_TURNS*4,)):
        if ready is not None and row['session'] not in ready:
            continue
        # Turns handed back by the focused reviewer go to the agentic reviewer on their own.
        if agentic is None:
            agentic = row['intake_action'] == 'record_agentic'
        elif agentic != (row['intake_action'] == 'record_agentic'):
            continue
        item=dict(row);cost=len(json.dumps(review_item(item),ensure_ascii=False))
        if cost+2>MAX_BATCH_CHARS:
            with con:con.execute("UPDATE turns SET status='exploded',explode_kind='oversize_explosive',explode_count=explode_count+1,next_retry_at=?,intake_error=? WHERE seq=? AND job_id IS NULL",
                (now_ts,'Conversation exceeds review input budget; queued for single explosive-mode compaction',item['seq']))
            continue
        additional=cost+(2 if batch else 0)
        if size+additional>MAX_BATCH_CHARS or len(batch)>=max_turns:
            break
        batch.append(item);size+=additional
    if batch:
        return batch, 'normal'

    return retry_batch(con, now_ts)


def retry_batch(con, now_ts):
    exp_rows = con.execute(
        "SELECT * FROM turns WHERE status='exploded' AND job_id IS NULL AND next_retry_at<=? ORDER BY seq LIMIT 16",
        (now_ts,)
    ).fetchall()
    if not exp_rows:
        return [], 'normal'
    first = dict(exp_rows[0])
    kind = first.get('explode_kind') or 'transient_or_validation'
    if kind == 'oversize_explosive':
        return [first], 'explosive_single'
    if kind == 'blocked_partial':
        same_kind = [dict(r) for r in exp_rows if (r['explode_kind'] or 'transient_or_validation') == 'blocked_partial'][:2]
        return same_kind, 'blocked_partial'
    same_kind = [dict(r) for r in exp_rows if (r['explode_kind'] or 'transient_or_validation') == kind][:8]
    return same_kind, 'transient_retry'


USAGE_LIMIT_TOKENS = ('usage limit', 'usage_limit', 'quota', "you've hit your", 'you have hit your',
                      'insufficient_quota', 'limit reached', 'rate_limit_exceeded', 'try again in')
TRANSIENT_TOKENS = ('429', 'temporarily unavailable', 'connection reset', 'app-server exited unexpectedly',
                    'timed out', 'service unavailable', '502', '503', '504', 'overloaded')
OVERSIZE_TOKENS = ('160k', 'exceeds bounded', 'input exceeds', 'oversized', 'too large', 'context length',
                   'context window', 'maximum context')
USAGE_LIMIT_COOLDOWN = 1800
BACKOFF = (60, 300, 900)


def classify_explosion(exc, input_chars=0):
    """Pre-apply failure kind. usage_limit never counts toward quarantine."""
    msg = str(exc).lower()
    if any(tok in msg for tok in USAGE_LIMIT_TOKENS):
        return 'usage_limit'
    if 'blocked:' in msg:
        return 'blocked_partial'
    if any(tok in msg for tok in OVERSIZE_TOKENS):
        return 'oversize_explosive'
    if isinstance(exc, TimeoutError):
        return 'oversize_explosive' if input_chars > 100_000 else 'transient'
    if (isinstance(exc, ConnectionError) or (isinstance(exc, OSError) and not isinstance(exc, PermissionError))
            or any(tok in msg for tok in TRANSIENT_TOKENS)):
        return 'transient'
    if input_chars > 100_000:
        return 'oversize_explosive'
    return 'transient_or_validation'


def usage_pause_until(state):
    """Project-wide pause written after a subscription usage-limit failure."""
    try:
        data = json.loads((Path(state)/'usage-pause.json').read_text(encoding='utf-8'))
        return float(data.get('until', 0))
    except (OSError, ValueError, TypeError):
        return 0.0


def record_explosion_and_requeue(con, state, job, batch, exc, input_chars=0, cooldown=60):
    """Tag exploded turns with failure_ledger reason and return them to queue (quarantine after 3 attempts)."""
    kind = classify_explosion(exc, input_chars=input_chars)
    reason = f'{type(exc).__name__}: {str(exc)[:1100]}'
    now_ts = time.time()
    ledger_entries = []
    with con:
        con.execute("UPDATE jobs SET status='failed',finished=?,detail=?,retryable=0 WHERE id=?",
                    (now_ts, reason, job))
        for item in batch:
            seq = item['seq']
            cur_row = con.execute('SELECT explode_count FROM turns WHERE seq=?', (seq,)).fetchone()
            prior = cur_row['explode_count'] if cur_row else 0
            if kind == 'usage_limit':
                # Subscription limit: not the turn's fault. Keep the attempt count and wait.
                strategy = 'wait_for_usage_reset'
                con.execute(
                    "UPDATE turns SET status='exploded', explode_kind=COALESCE(explode_kind,'transient'), next_retry_at=?, job_id=NULL, intake_error=? WHERE seq=?",
                    (now_ts + USAGE_LIMIT_COOLDOWN, f'usage limit; waiting: {reason[:300]}', seq)
                )
                attempt = prior
            elif prior + 1 >= MAX_ATTEMPTS:
                attempt = prior + 1
                strategy = 'quarantine_after_3_attempts'
                con.execute(
                    "UPDATE turns SET status='quarantined', explode_count=?, explode_kind=?, job_id=NULL, intake_error=? WHERE seq=?",
                    (attempt, kind, f'quarantined after {attempt} explosions ({kind}): {reason[:300]}', seq)
                )
            else:
                attempt = prior + 1
                strategy = {
                    'oversize_explosive': 'isolate_single_explosive_digest',
                    'blocked_partial': 'retry_with_allow_partial',
                    'transient': 'retry_with_backoff',
                    'transient_or_validation': 'retry_with_fresh_kb_hashes',
                }.get(kind, 'retry_with_fresh_kb_hashes')
                delay = BACKOFF[min(attempt - 1, len(BACKOFF) - 1)] if kind in ('transient', 'transient_or_validation') else cooldown
                con.execute(
                    "UPDATE turns SET status='exploded', explode_count=?, explode_kind=?, next_retry_at=?, job_id=NULL, intake_error=? WHERE seq=?",
                    (attempt, kind, now_ts + delay, f'exploded ({kind}, attempt {attempt}): {reason[:300]}', seq)
                )
            con.execute(
                "INSERT INTO failure_ledger(seq,session,turn,job_id,failure_kind,reason,input_chars,attempt,strategy,created) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (seq, item.get('session'), item.get('turn'), job, kind, reason, int(input_chars), attempt, strategy, now_ts)
            )
            ledger_entries.append({
                'seq': seq, 'session': item.get('session'), 'turn': item.get('turn'), 'job_id': job,
                'failure_kind': kind, 'reason': reason, 'input_chars': int(input_chars),
                'attempt': attempt, 'strategy': strategy, 'created': now_ts
            })
    if state is not None and kind == 'usage_limit':
        (Path(state)/'usage-pause.json').write_text(json.dumps({'until': now_ts + USAGE_LIMIT_COOLDOWN,
            'reason': reason[:400], 'job': job}, ensure_ascii=False), encoding='utf-8')
    if state is not None and ledger_entries:
        ledger_path = Path(state) / 'failure_ledger.jsonl'
        with ledger_path.open('a', encoding='utf-8') as fh:
            for entry in ledger_entries:
                fh.write(json.dumps(entry, ensure_ascii=False) + '\n')
    return kind, ledger_entries


def fail_job(con,job,exc):
    row=con.execute('SELECT attempts FROM jobs WHERE id=?',(job,)).fetchone()
    attempts=row['attempts'] if row else MAX_ATTEMPTS
    message=str(exc)
    transient=(isinstance(exc,(TimeoutError,ConnectionError)) or
               isinstance(exc,OSError) and not isinstance(exc,PermissionError) or
               any(token in message.lower() for token in ('429','temporarily unavailable','connection reset','app-server exited unexpectedly')))
    retryable=transient and attempts<MAX_ATTEMPTS
    delay=(60,300,900)[min(max(attempts-1,0),2)]
    with con:
        con.execute("UPDATE jobs SET status='failed',finished=?,detail=?,retryable=?,next_attempt=? WHERE id=?",
                    (time.time(),type(exc).__name__+': '+message[:1100],int(retryable),time.time()+delay if retryable else 0,job))
        con.execute("UPDATE turns SET status='failed' WHERE job_id=?",(job,))


def fail_apply(con,job,exc):
    """Failure after the edit plan was saved (journal exists). Any error type stays resumable:
    on Windows a locked file raises PermissionError, which must not strand the journal."""
    row=con.execute('SELECT attempts FROM jobs WHERE id=?',(job,)).fetchone()
    attempts=row['attempts'] if row else 1
    delay=BACKOFF[min(max(attempts-1,0),len(BACKOFF)-1)]
    with con:
        con.execute("UPDATE jobs SET status='failed',finished=?,detail=?,retryable=1,next_attempt=? WHERE id=?",
                    (time.time(),'apply: '+type(exc).__name__+': '+str(exc)[:1000],time.time()+delay,job))


def abandon_apply(con,state,job,exc):
    """Saved plan could not finish after MAX_ATTEMPTS and was rolled back: return its turns to the queue."""
    reason='apply abandoned after rollback: '+type(exc).__name__+': '+str(exc)[:900]
    now_ts=time.time()
    with con:
        con.execute("UPDATE jobs SET status='failed',finished=?,detail=?,retryable=0 WHERE id=?",(now_ts,reason,job))
        rows=con.execute('SELECT seq,session,turn FROM turns WHERE job_id=?',(job,)).fetchall()
        for r in rows:
            con.execute("UPDATE turns SET status='exploded',explode_kind='transient_or_validation',explode_count=explode_count+1,"
                        "next_retry_at=?,job_id=NULL,intake_error=? WHERE seq=?",(now_ts+BACKOFF[0],reason[:400],r['seq']))
            con.execute("INSERT INTO failure_ledger(seq,session,turn,job_id,failure_kind,reason,input_chars,attempt,strategy,created) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?)",(r['seq'],r['session'],r['turn'],job,'apply_failed',reason,0,MAX_ATTEMPTS,
                        'rollback_and_requeue',now_ts))
    return len(rows)


def mark_apply_blocked(con,job,exc):
    """Rollback impossible (a file changed concurrently): keep blocking lookups, but say why."""
    with con:
        con.execute("UPDATE jobs SET status='apply_blocked',finished=?,detail=?,retryable=0 WHERE id=?",
                    (time.time(),'apply blocked; manual inspection required: '+type(exc).__name__+': '+str(exc)[:900],job))


def split_timeout(con,job):
    """Bisect only pre-apply review timeouts; attempts remain cumulative per source."""
    row=con.execute('SELECT * FROM jobs WHERE id=?',(job,)).fetchone()
    batch=json.loads(row['batch'] or '[]')
    if len(batch)<2 or row['attempts']>=MAX_ATTEMPTS:return False
    middle=len(batch)//2
    with con:
        for subset in (batch[:middle],batch[middle:]):
            child=uuid.uuid4().hex
            con.execute("INSERT INTO jobs(id,session,status,started,attempts,next_attempt,batch,parent_job) VALUES(?,?,'queued',?,?,?,?,?)",
                (child,subset[0]['session'],time.time(),row['attempts'],time.time()+(60 if row['attempts']==1 else 300),
                 json.dumps(subset,ensure_ascii=False),job))
            for item in subset:
                result=con.execute("UPDATE turns SET job_id=?,status='queued' WHERE seq=? AND job_id=?",(child,item['seq'],job))
                if result.rowcount!=1:raise RuntimeError('Split source ownership changed; transaction rolled back')
        con.execute("UPDATE jobs SET status='split',retryable=0,finished=?,detail=? WHERE id=?",
            (time.time(),'Review timed out before apply; frozen child batches retain source and attempt history',job))
    return True


def finish_job(con,job,report):
    if report['status']=='blocked':
        fail_job(con,job,ValueError('blocked: '+report['summary']))
        return
    with con:
        con.execute("UPDATE jobs SET status='completed',finished=?,report=?,detail=NULL,retryable=0 WHERE id=?",
                    (time.time(),json.dumps(report,ensure_ascii=False),job))
        con.execute("UPDATE turns SET status='completed' WHERE job_id=?",(job,))


def unresolved_sources(con):
    """Navigation for isolated failures, not adopted facts or completed sources."""
    where="t.status IN ('failed','blocked','oversized','quarantined','exploded')"
    total=con.execute('SELECT count(*) FROM turns t WHERE '+where).fetchone()[0]
    items=[]
    for row in con.execute('SELECT t.seq,t.session,t.turn,t.status,t.job_id,t.intake_error,j.detail '
                           'FROM turns t LEFT JOIN jobs j ON j.id=t.job_id WHERE '+where+' ORDER BY t.seq DESC LIMIT 32'):
        item={key:row[key] for key in ('seq','session','turn','status')}
        item['reason']=str(row['intake_error'] or row['detail'] or 'Needs inspection')[:400]
        item['job_input']='.codex/kb-review/jobs/'+row['job_id']+'/input.json' if row['job_id'] else None
        items.append(item)
    return {'total':total,'items':items,'incomplete':total>len(items),
        'meaning':'Unresolved original sources. Inspect relevant job input or use pending-source lookup; do not assume their decisions absent or mark them completed with this batch.'}


def assert_readable(root,con,state=None):
    """A lookup never exposes a partially applied multi-file edit as a clean KB."""
    from kb_hooks import safe_path
    for row in con.execute("SELECT id,status FROM jobs WHERE status!='completed'"):
        path=(Path(state)/'jobs'/row['id']/'journal.json') if state else safe_path(root,'.codex/kb-review/jobs/'+row['id']+'/journal.json')
        if path.is_file():
            phase=json.loads(path.read_text(encoding='utf-8')).get('phase')
            if phase in ('prepared','index_started'):
                raise RuntimeError('KB apply recovery pending; source retained, lookup deferred')


def tick():
    """One OS invocation; no sleeping queue and no unregistered project scan."""
    import kb_hooks as k
    from warehouse_scheduler import authorized
    home=home_path()
    if not authorized(home):return {'status':'disabled','projects':[]}
    results=[]
    try:
        with k.lock(home/'kb-warehouse/dispatcher.lock'):
            con=registry()
            try:
                rows=list(con.execute('SELECT * FROM projects ORDER BY last_run,root'))
                started=time.monotonic()
                for row in rows:
                    if len(results)>=8 or time.monotonic()-started>240:break
                    # The OS owns cadence. A second cooldown measured from
                    # completion would skip the next five-minute wake.
                    detail=None
                    try:
                        root,cfg=k.project(row['root'])
                        if cfg.get('enabled',True) is False:detail='project disabled'
                        else:
                            # Leave time for journal writes before the 12-minute OS stop.
                            result=k.run_worker(root, stop_at=started+665)
                            detail='completed pass' if result==0 else 'attention required'
                    except Exception as exc:detail=type(exc).__name__+': '+str(exc)[:700]
                    with con:con.execute('UPDATE projects SET last_run=?,detail=? WHERE root=?',(time.time(),detail,row['root']))
                    results.append({'root':row['root'],'detail':detail})
                    # Recheck user disablement between projects, without changing active captures.
                    if not authorized(home):break
            finally:con.close()
    except BlockingIOError:return {'status':'already_running','projects':[]}
    return {'status':'completed','projects':results}
