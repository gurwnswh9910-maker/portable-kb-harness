"""Portable project-local KB intake, isolated review and result delivery. stdlib only."""
from __future__ import annotations
import argparse
import contextlib
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

VERSION = '2.0.0-rc.5'
HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0,str(HERE))  # hooks.json uses runpy, which does not add the script directory.
from scope_guard import allowed, project_allowed, local_spelling, check as check_scope
from project_boundary import check_member, is_member

KB_NAMES = ('knowledge_base', 'kb', 'KB')


def now():
    return time.time()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    # Keep temporary names short even in deeply nested Windows job directories.
    temp = tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                       prefix='.kb-', suffix='.tmp', delete=False)
    try:
        with temp:
            json.dump(value, temp, ensure_ascii=False, indent=2)
        os.replace(temp.name, path)
    except BaseException:
        Path(temp.name).unlink(missing_ok=True)
        raise


def safe_path(root, rel):
    p = Path(rel)
    if any(v.casefold() in {'.history'} for v in p.parts):
        raise ValueError('Archived and snapshot paths are excluded')
    if p.is_absolute() or '..' in p.parts or ':' in str(rel) or '\\' in str(rel):
        raise ValueError('Expected a project-relative POSIX path')
    target = root / p
    check_scope(target)
    check_member(root, target)
    cursor = target
    while cursor != root:
        if cursor.is_symlink() or (hasattr(cursor, 'is_junction') and cursor.is_junction()):
            raise ValueError('Symlink path is not writable by KB review')
        cursor = cursor.parent
    resolved = Path(local_spelling(target.resolve()))
    resolved_root = Path(local_spelling(root.resolve()))
    if not resolved.is_relative_to(resolved_root) or resolved == resolved_root:
        raise ValueError(f'Path escapes project root: {resolved!s} (root: {resolved_root!s})')
    return resolved


def project(cwd):
    # The hook-provided cwd is authoritative. Never discover a parent project's KB.
    cwd = local_spelling(cwd)
    if not project_allowed(str(cwd)):
        raise ValueError('Project excluded by machine-local scope')
    check_scope(cwd)
    root = Path(cwd).resolve()
    if not Path(cwd).is_absolute() or not root.is_dir():
        raise ValueError('Hook cwd must be an existing absolute directory')
    cfg_override = os.environ.get('KB_REVIEW_CONFIG_PATH')
    cfg_path = Path(cfg_override).resolve() if cfg_override else (root / '.kb-review.json')
    check_scope(cfg_path)
    cfg = json.loads(cfg_path.read_text(encoding='utf-8-sig')) if cfg_path.is_file() else {}
    if not isinstance(cfg, dict):
        raise ValueError('Invalid .kb-review.json')
    names = ('개인KB', *KB_NAMES)
    kb = cfg.get('kb')
    if kb is None:
        kb = 'knowledge_base'
        for name in names:
            candidate = safe_path(root, name)
            if candidate.is_dir():
                kb = name
                break
    if not isinstance(kb, str) or not kb:
        raise ValueError('KB must be a nonempty project-relative path')
    safe_path(root, kb)
    return root, {**cfg, 'kb': kb}


def database(root):
    check_scope(root)
    state_override = os.environ.get('KB_REVIEW_STATE_DIR')
    if state_override:
        state = Path(state_override).resolve()
        check_scope(state)
    else:
        state = root / '.codex/kb-review'
        # Refuse an externally redirected state directory.
        safe_path(root, '.codex/kb-review/state.sqlite')
    state.mkdir(parents=True, exist_ok=True)
    (state/'.gitignore').write_text('*\n', encoding='utf-8')
    con = sqlite3.connect(state/'state.sqlite', timeout=5)
    con.row_factory = sqlite3.Row
    try:
        if con.execute('PRAGMA user_version').fetchone()[0]<1:
            # Only the first opener migrates. WAL mode switching can fail
            # immediately under concurrent cold opens despite busy_timeout.
            with lock(state/'schema.lock',blocking=True):
                if con.execute('PRAGMA user_version').fetchone()[0]<1:
                    initialize_database(con)
                    con.execute('PRAGMA user_version=1');con.commit()
    except BaseException:
        con.close()
        raise
    return con, state


def initialize_database(con):
    con.executescript('''
      PRAGMA journal_mode=WAL;
      CREATE TABLE IF NOT EXISTS turns (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT NOT NULL, turn TEXT NOT NULL,
        prompt TEXT NOT NULL, answer TEXT, transcript TEXT, status TEXT NOT NULL,
        created REAL NOT NULL, updated REAL NOT NULL, UNIQUE(session,turn));
      CREATE TABLE IF NOT EXISTS jobs (
        id TEXT PRIMARY KEY, session TEXT NOT NULL, status TEXT NOT NULL,
        started REAL NOT NULL, finished REAL, detail TEXT, report TEXT);
      CREATE TABLE IF NOT EXISTS deliveries (
        session TEXT NOT NULL, job TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY(session,job));
      CREATE TABLE IF NOT EXISTS workers (session TEXT PRIMARY KEY);
      CREATE TABLE IF NOT EXISTS recovery_cursor (id INTEGER PRIMARY KEY, seq INTEGER NOT NULL);
      CREATE TABLE IF NOT EXISTS recall_deliveries (
        session TEXT NOT NULL, key TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY(session,key));
    ''')
    if 'workspace_snapshot' not in {r[1] for r in con.execute('PRAGMA table_info(turns)')}:
        try:
            con.execute('ALTER TABLE turns ADD COLUMN workspace_snapshot TEXT')
            con.commit()
        except sqlite3.OperationalError:
            if 'workspace_snapshot' not in {r[1] for r in con.execute('PRAGMA table_info(turns)')}:
                raise
    # blocked is a failure outcome, never a completed maintenance operation.
    if con.execute("SELECT 1 FROM jobs WHERE status='blocked' LIMIT 1").fetchone():
        con.execute("UPDATE jobs SET status='failed', detail=COALESCE(detail,'Reviewer returned blocked; see report.json') WHERE status='blocked'")
    if con.execute("SELECT 1 FROM turns WHERE status='blocked' LIMIT 1").fetchone():
        con.execute("UPDATE turns SET status='failed' WHERE status='blocked'")
    con.commit()
    for column in ('artifact_before', 'artifact_after'):
        if column not in {r[1] for r in con.execute('PRAGMA table_info(turns)')}:
            try:
                con.execute('ALTER TABLE turns ADD COLUMN '+column+' TEXT')
            except sqlite3.OperationalError:
                if column not in {r[1] for r in con.execute('PRAGMA table_info(turns)')}:
                    raise
    con.commit()


def ensure_kb(root, cfg):
    """Create a minimal entrypoint for a new local project, never replace an existing KB."""
    folder = safe_path(root, cfg['kb'])
    if folder.exists():
        return
    folder.mkdir(parents=True, exist_ok=True)
    readme = folder/'README.md'
    try:
        with readme.open('x', encoding='utf-8') as out:
            out.write('---\nid: project-overview\ntitle: 프로젝트 KB\nsummary: 이 프로젝트의 결정과 재사용 기록을 찾는 진입점\n'
                      'tags: []\nroles: ["navigation"]\nparents: []\nrelated: []\naliases: []\nstatus: active\n'
                      'revision: 1\nupdated_on: '+time.strftime('%Y-%m-%d')+'\n---\n\n'
                      '# 프로젝트 KB\n\n이 프로젝트의 결정·정정·작업 기준을 보관합니다. '
                      '현재 사용자 지시와 원문 근거가 과거 요약보다 우선합니다.\n\n'
                      '기존 문서와 관련된 기억부터 확인하고, 의미 있는 변화만 근거·날짜·범위와 함께 기록합니다. '
                      '컴퓨터별 적용 범위와 프로젝트 경계를 지키며 외부 업로드를 수행하지 않습니다.\n')
    except FileExistsError:
        pass


def workspace_snapshot(root):
    if not (root/'.git').exists():
        return {'git':False,'note':'No versioned artifact snapshot available'}
    try:
        env={k:v for k,v in os.environ.items() if not k.startswith('GIT_')}
        env['GIT_OPTIONAL_LOCKS']='0'
        result=subprocess.run(['git','-C',str(root),'status','--porcelain=v2','--branch','--untracked-files=normal'],
            capture_output=True,text=True,encoding='utf-8',timeout=1,env=env)
        if result.returncode:
            return {'git':True,'verified':False,'note':'Git status unavailable'}
        lines=result.stdout.splitlines()
        return {'git':True,'verified':True,'observed_at':now(),
                'head':next((s[13:] for s in lines if s.startswith('# branch.oid ')),None),
                'branch':next((s[14:] for s in lines if s.startswith('# branch.head ')),None),
                'changes':[s for s in lines if not s.startswith('# ')][:100],
                'truncated':sum(not s.startswith('# ') for s in lines)>100,
                'note':'HEAD versions tracked committed files only; dirty/untracked contents were not copied'}
    except (OSError,subprocess.TimeoutExpired):
        return {'git':True,'verified':False,'note':'Git snapshot unavailable within time budget'}


@contextlib.contextmanager
def lock(path, blocking=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open('a+b')
    try:
        handle.seek(0)
        if os.name == 'nt':
            import msvcrt
            if path.stat().st_size == 0:
                handle.write(b'0'); handle.flush(); handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
            except PermissionError as exc:
                # A busy byte-range lock is not a filesystem permission failure.
                raise BlockingIOError('KB state lock is held by another worker') from exc
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        yield
    finally:
        handle.close()


def inventory(root, kb):
    check_scope(root)
    folder = safe_path(root, kb)
    result = {}
    if folder.exists():
        for parent, dirs, names in os.walk(folder, followlinks=False):
            dirs[:] = [d for d in dirs if not d.startswith('.') and is_member(root, Path(parent)/d)
                       and not (Path(parent)/d).is_symlink()
                       and not (hasattr(Path(parent)/d, 'is_junction') and (Path(parent)/d).is_junction())]
            for name in names:
                p = Path(parent)/name
                if p.suffix.lower() != '.md' or name.upper() == 'AGENTS.MD' or p.is_symlink():
                    continue
                rel = p.relative_to(root).as_posix()
                if not is_member(root, p):
                    continue
                safe_path(root, rel)
                if p.stat().st_size <= 2_000_000:
                    result[rel] = digest(p.read_bytes())
    return result


def schema():
    from artifact_registry import decision_schema
    edit = {'type': 'object', 'properties': {'path': {'type': 'string'},
            'base_hash': {'type': ['string', 'null']}, 'content': {'type': 'string'}},
            'required': ['path', 'base_hash', 'content'], 'additionalProperties': False}
    evidence = {'type': 'object', 'properties': {
        'path': {'type': 'string'}, 'quote': {'type': 'string'}, 'claim': {'type': 'string'}},
        'required': ['path', 'quote', 'claim'], 'additionalProperties': False}
    return {'type': 'object', 'properties': {
        'evidence': {'type': 'array', 'items': evidence, 'maxItems': 12},
        'artifact_decisions': decision_schema(),
        'status': {'type': 'string', 'enum': ['updated', 'no_change', 'blocked']},
        'summary': {'type': 'string'}, 'important': {'type': 'boolean'},
        'conflicts': {'type': 'array', 'items': {'type': 'string'}},
        'sources': {'type': 'array', 'items': {'type': 'string'}},
        'edits': {'type': 'array', 'items': edit}},
        'required': ['status', 'summary', 'important', 'conflicts', 'sources', 'edits', 'evidence', 'artifact_decisions'],
        'additionalProperties': False}


def validate_report(report, root, kb, bases):
    required = set(schema()['required']) - {'evidence', 'artifact_decisions'}
    if not isinstance(report, dict) or not required <= set(report) or set(report) - set(schema()['required']):
        raise ValueError('Invalid report envelope')
    if report['status'] not in ('updated', 'no_change', 'blocked'):
        raise ValueError('Invalid report status')
    if type(report['important']) is not bool or not isinstance(report['summary'], str):
        raise ValueError('Invalid report summary')
    if len(report['summary']) > 1400:
        raise ValueError('Summary exceeds 1400 characters')
    for key in ('conflicts', 'sources'):
        if not isinstance(report[key], list) or not all(isinstance(x, str) for x in report[key]):
            raise ValueError('Invalid report list')
    evidence = report.get('evidence', [])
    if not isinstance(evidence, list) or len(evidence) > 12:
        raise ValueError('Invalid evidence list: provide an array of at most 12 entries total')
    for item in evidence:
        if (not isinstance(item, dict) or set(item) != {'path','quote','claim'} or
                not all(isinstance(v,str) for v in item.values()) or
                not 1 <= len(item['quote']) <= 2000 or len(item['claim']) > 1000):
            raise ValueError('Invalid evidence entry')
        safe_path(root, item['path'])
    edits = report['edits']
    if not isinstance(edits, list) or len(edits) > 20:
        raise ValueError('Review edits exceed batch limit')
    if report['status'] != 'updated' and edits:
        raise ValueError('Only updated reports may edit documents')
    if report['status'] == 'updated' and (not edits or not report['sources']):
        raise ValueError('Updates require edits and source references')
    seen, planned = set(), []
    kb_root = safe_path(root, kb)
    for edit in edits:
        if not isinstance(edit, dict) or set(edit) != {'path', 'base_hash', 'content'}:
            raise ValueError('Invalid edit')
        rel = edit['path']
        p = safe_path(root, rel)
        if p in seen or not p.is_relative_to(kb_root) or p.suffix.lower() != '.md' or p.name.upper() == 'AGENTS.MD':
            raise ValueError('Edit outside KB Markdown scope or duplicate')
        if p.name in {'00_인덱스.md', 'RECALL_INDEX.md'} or '자료정리' in p.parts:
            raise ValueError('Generated catalog is not a review edit target')
        seen.add(p)
        if edit['base_hash'] != bases.get(rel):
            raise ValueError('Reviewer base hash does not match snapshot')
        if not isinstance(edit['content'], str) or len(edit['content'].encode('utf-8')) > 2_000_000:
            raise ValueError('Invalid or oversized Markdown')
        actual = digest(p.read_bytes()) if p.exists() else None
        if actual != edit['base_hash']:
            raise RuntimeError('Concurrent document change: ' + rel)
        planned.append((p, edit))
    manager = kb_root/'90_관리/kb.py'
    if manager.is_file() and planned:
        import runpy
        api = runpy.run_path(str(manager))
        docs, vocab, _ = api['scan'](kb_root)
        replacements = {}
        included_paths = {d.get('kb_path') for d in report.get('artifact_decisions', [])
                          if d.get('disposition') == 'include'}
        for p, edit in planned:
            relative = p.relative_to(kb_root).as_posix()
            try:
                meta = api['parse'](edit['content'])
            except (ValueError, TypeError, KeyError) as exc:
                raise ValueError('Invalid managed KB metadata: '+edit['path']+': '+str(exc)) from exc
            old = next((d for d in docs if d['path'] == relative), None)
            if meta is None:
                # Match the manager's existing plain root navigation entrypoint.
                # A new note, artifact inclusion target, or formerly managed README
                # must still carry complete metadata, ID and revision history.
                plain_navigation = (p == kb_root/'README.md' and p.is_file()
                    and old is None and edit['path'] not in included_paths
                    and not edit['content'].lstrip('\ufeff').startswith('---')
                    and not p.read_text(encoding='utf-8-sig').startswith('---'))
                if plain_navigation:
                    continue
                raise ValueError('Managed KB edits require complete metadata: '+edit['path'])
            if old and (meta['id'] != old['id'] or meta['revision'] != old['revision'] + 1):
                raise ValueError('Preserve document ID and increment revision: '+edit['path'])
            replacements[relative] = {**meta, 'path':relative}
        api['validate']([replacements.get(d['path'],d) for d in docs] +
            [d for path,d in replacements.items() if path not in {x['path'] for x in docs}],vocab)
    elif planned and 'artifact_decisions' in report:
        # Legacy reports can still be inspected/replayed. All new runtime reports
        # contain artifact_decisions and must supply portable metadata.
        validate_portable_metadata(root,kb,planned,require_metadata_paths={d.get('kb_path') for d in report['artifact_decisions'] if d.get('disposition')=='include'})
    return planned


def validate_portable_metadata(root,kb,planned,require_metadata_paths=()):
    from context_injection import metadata
    base = safe_path(root,kb)
    final, modified = {}, set()
    for relative in inventory(root,kb):
        path = safe_path(root,relative)
        final[path] = metadata(path.read_text(encoding='utf-8-sig').replace('\r\n','\n'))
    for path,edit in planned:
        content = edit['content'].replace('\r\n','\n')
        meta = metadata(content,strict=True)
        if path.name=='README.md' and not meta and path.relative_to(root).as_posix() not in require_metadata_paths and not final.get(path,{}).get('id'):
            continue  # Small navigation entrypoint, not a topic document.
        for field in ('id','title','summary','status','updated_on'):
            if not isinstance(meta.get(field),str) or not meta[field].strip():
                raise ValueError('Portable KB metadata missing '+field)
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{2,80}',meta['id']):
            raise ValueError('Invalid portable KB document ID')
        for field in ('tags','roles','parents','related','aliases'):
            if not isinstance(meta.get(field),list) or not all(isinstance(x,str) for x in meta[field]):
                raise ValueError('Portable KB metadata requires '+field+' array')
        if type(meta.get('revision')) is not int or meta['revision']<1:
            raise ValueError('Portable KB requires positive revision')
        old = final.get(path,{})
        if old.get('id') and (meta['id'] != old['id'] or meta['revision'] != old.get('revision',0)+1):
            raise ValueError('Preserve portable KB ID and increment revision')
        final[path] = meta
        modified.add(path)
    identities = [m['id'] for m in final.values() if m.get('id')]
    if len(identities)!=len(set(identities)):
        raise ValueError('Duplicate portable KB document ID')
    for path in modified:
        for target in final[path]['parents']+final[path]['related']:
            if target not in identities or target == final[path]['id']:
                raise ValueError('Unresolved portable KB relationship: '+target+
                    '. parents/related require document IDs, never file paths. For legacy notes without IDs, '
                    'use empty arrays and Markdown links in the body; do not invent IDs or migrate unrelated notes. '
                    'Available IDs (bounded): '+json.dumps(identities[:40]))


def apply_report(root, cfg, state, job, report, bases, con, watermark):
    with lock(state/'apply.lock'):
        # This report covers its captured batch. Later input remains queued;
        # only actual document changes invalidate its file snapshot.
        planned = validate_report(report, root, cfg['kb'], bases)
        from provenance import capture
        folder = state/'jobs'/job
        folder.mkdir(parents=True, exist_ok=True)
        from kb_structure import inspect_changes
        write_json(folder/'structure.json', inspect_changes(root,planned))
        read_log = folder/'read-evidence.json'
        reads = json.loads(read_log.read_text(encoding='utf-8')) if read_log.is_file() else None
        input_path = folder/'input.json'
        job_input = json.loads(input_path.read_text(encoding='utf-8')) if input_path.is_file() else {}
        artifact_candidates = job_input.get('artifact_candidates', [])
        if artifact_candidates or 'artifact_decisions' in report:
            from artifact_registry import validate_decisions
            decisions = validate_decisions(root, artifact_candidates, report.get('artifact_decisions', []), reads or [],
                kb=cfg['kb'], kb_edits={e['path']:e['content'] for e in report['edits']})
            write_json(folder/'artifact-decisions.json', decisions)
        provenance = capture(root, report, bases, reads)
        write_json(folder/'provenance.json', provenance)
        changes = []
        for i, (p, edit) in enumerate(planned):
            old = p.read_bytes() if p.exists() else None
            if old is not None:
                (folder/f'{i}.before').write_bytes(old)
            (folder/f'{i}.after').write_bytes(edit['content'].encode('utf-8'))
            changes.append({'path': edit['path'], 'before': digest(old) if old is not None else None,
                            'after': digest(edit['content'].encode('utf-8')), 'index': i})
        write_json(folder/'accepted-report.json',report)
        manager=safe_path(root,cfg['kb']+'/90_관리/kb.py')
        journal = {'version':2,'kb':cfg['kb'],'phase':'prepared','changes':changes,'applied':[],
                   'report_hash':digest((folder/'accepted-report.json').read_bytes()),
                   'manager_hash':digest(manager.read_bytes()) if manager.is_file() else None}
        write_json(folder/'journal.json',journal)
        from warehouse_apply import resume
        return resume(root,cfg,folder)


def refresh_catalog(root, cfg):
    """Portable metadata routing for projects without their own KB manager."""
    from context_injection import metadata
    kb_root = safe_path(root, cfg['kb'])
    documents = []
    for relative, version in inventory(root, cfg['kb']).items():
        path = safe_path(root, relative)
        text = path.read_text(encoding='utf-8-sig').replace('\r\n','\n')
        meta = metadata(text)
        if not meta:
            continue
        documents.append({**meta, 'path':path.relative_to(kb_root).as_posix(), 'sha256':version})
    write_json(safe_path(root, cfg['kb']+'/kb-index.json'), {'documents':documents})


def artifact_references(root, row):
    """Only explicit local Markdown links in the captured turn, never global search."""
    from urllib.parse import unquote, urlsplit
    result = []
    for target in re.findall(r'\[[^\]]*\]\(([^)]+)\)', (row.get('prompt') or '')+'\n'+(row.get('answer') or '')):
        raw = unquote(target.strip('<>'))
        if not re.match(r'^[A-Za-z]:[/\\]', raw) and urlsplit(raw).scheme:
            continue
        raw = re.sub(r':\d+(?:-\d+)?$', '', raw)
        path = Path(raw)
        path = path if path.is_absolute() else root/path
        if is_member(root,path):
            result.append(path.relative_to(root).as_posix())
    return result[:80]


def child_config():
    import tomllib
    home = Path(os.environ.get('CODEX_HOME', Path.home()/'.codex'))
    path = home/'config.toml'
    cfg = tomllib.loads(path.read_text(encoding='utf-8-sig')) if path.exists() else {}
    # Disable connectors in this child process; KB maintenance is local and read-only.
    return {**{f'mcp_servers.{name}.enabled': False for name in cfg.get('mcp_servers', {})},
            'apps._default.enabled': False, 'features.multi_agent': False}


def recover_open(con, max_rows=64, max_bytes=8_000_000, max_seconds=1.0):
    """Recover only captured turns whose durable transcript proves completion/interruption."""
    cursor = con.execute('SELECT seq FROM recovery_cursor WHERE id=1').fetchone()
    after = cursor[0] if cursor else 0
    rows = con.execute("SELECT seq,turn,transcript FROM turns WHERE status='open' AND transcript IS NOT NULL AND seq>? ORDER BY seq LIMIT ?",(after,max_rows)).fetchall()
    deadline = time.monotonic()+max_seconds
    cache, used, scanned, recovered = {}, 0, 0, 0
    for row in rows:
        if scanned and (time.monotonic()>=deadline or used>=max_bytes):
            break
        after=row['seq'];scanned+=1
        p = Path(row['transcript'])
        if not allowed(str(p)):
            continue
        # Bounded reverse-tail read. If absent, leave open; never infer success from age.
        if p not in cache:
            events={}
            try:
                with p.open('rb') as f:
                    f.seek(0,2);size=f.tell()
                    f.seek(max(0,size-min(2_000_000,max_bytes-used)))
                    raw=f.read(min(2_000_000,max_bytes-used));used+=len(raw)
                for line in reversed(raw.splitlines()):
                    try:obj=json.loads(line)
                    except (ValueError,UnicodeDecodeError):continue
                    if not isinstance(obj,dict):continue
                    event=obj.get('payload',{})
                    if not isinstance(event,dict):continue
                    if obj.get('type')=='event_msg' and isinstance(event.get('turn_id'),str) and event.get('type') in ('task_complete','turn_aborted'):
                        events.setdefault(event.get('turn_id'),event)
            except OSError:
                pass  # Missing/unreadable evidence never proves completion.
            cache[p]=events
        event=cache[p].get(row['turn'])
        if event:
            status='pending' if event['type']=='task_complete' else 'interrupted'
            changed=con.execute("UPDATE turns SET status=?,answer=?,updated=? WHERE seq=? AND status='open'",
                        (status,event.get('last_agent_message',''),now(),row['seq']))
            recovered+=changed.rowcount
    more=bool(con.execute("SELECT 1 FROM turns WHERE status='open' AND transcript IS NOT NULL AND seq>? LIMIT 1",(after,)).fetchone())
    con.execute('INSERT OR REPLACE INTO recovery_cursor VALUES(1,?)',(after if more else 0,))
    con.commit()
    return {'scanned':scanned,'recovered':recovered,'bytes':used,'more':more}


def run_worker(root, stop_at=None):
    from warehouse_worker import run
    return run(root, stop_at=stop_at)


def spawn(root, state):
    with (state/'worker.log').open('a', encoding='utf-8') as log:
        env = os.environ.copy(); env['KB_REVIEW_WORKER'] = '1'
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), 'worker', '--root', str(root)],
            stdin=subprocess.DEVNULL, stdout=log, stderr=log, env=env,
            creationflags=(subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == 'nt' else 0,
            start_new_session=os.name != 'nt', close_fds=True)


def is_child(data):
    if os.environ.get('KB_REVIEW_WORKER') == '1' or data.get('agent_id'):
        return True
    p = data.get('transcript_path')
    if p and Path(p).is_file():
        try:
            with Path(p).open(encoding='utf-8') as f:
                meta = json.loads(f.readline()).get('payload', {})
            source = meta.get('source')
            return isinstance(source, dict) and ('subagent' in source or 'sub_agent' in source)
        except (OSError, ValueError):
            pass
    return False


def failure_status(con, session):
    """Report asynchronous review failures independently from context delivery.

    Stop's exit status records failures; prompt/startup context always remains usable.
    This ledger does not consume change notifications and sees only this chat's jobs.
    """
    con.execute('CREATE TABLE IF NOT EXISTS failure_receipts (session TEXT, job TEXT, at REAL, PRIMARY KEY(session,job))')
    columns={r[1] for r in con.execute('PRAGMA table_info(turns)')}
    membership='j.session=?';params=[session]
    if 'job_id' in columns:
        membership+=' OR EXISTS(SELECT 1 FROM turns t WHERE t.job_id=j.id AND t.session=?)';params.append(session)
    rows=list(con.execute("SELECT j.id,j.detail,j.report FROM jobs j WHERE ("+membership+
        ") AND j.status IN ('failed','blocked') AND j.id NOT IN (SELECT job FROM failure_receipts WHERE session=?) ORDER BY j.started DESC",
        (*params,session)))
    if 'intake_error' in columns:
        rows.extend({'id':'turn:'+str(r['seq']),'detail':r['status']+': '+str(r['intake_error']),'report':None}
            for r in con.execute("SELECT seq,status,intake_error FROM turns WHERE session=? AND status IN ('oversized','quarantined') "
                "AND 'turn:' || seq NOT IN (SELECT job FROM failure_receipts WHERE session=?) ORDER BY seq DESC",(session,session)))
    if not rows:
        return ''
    messages = []
    for row in rows:
        report = json.loads(row['report'] or '{}')
        messages.append(row['id'] + ': ' + str(report.get('summary') or row['detail'] or 'Review failed')[:400])
        con.execute('INSERT OR IGNORE INTO failure_receipts VALUES(?,?,?)', (session,row['id'],now()))
    con.commit()
    return 'KB review FAILED (not completed): ' + '; '.join(messages[:4]) + ('; more failures=' + str(len(rows)-4) if len(rows)>4 else '')


COMPOSER_SUGGESTION_PREFIX = 'This is an app-generated request for a suggested next user message. The user did not write this message.'


def handle(data, launch=True):
    data={**data,'_kb_context_started':now()}
    if data.get('hook_event_name')=='UserPromptSubmit' and str(data.get('prompt','')).startswith(('[KB_ASYNC_DELIVERY_',COMPOSER_SUGGESTION_PREFIX)):
        return {}  # Bridge context is evidence, not another human request or recall trigger.
    if not project_allowed(data.get('cwd')) or is_child(data):
        return {}
    root, cfg = project(data['cwd'])
    if cfg.get('enabled') is False:
        return {}
    ensure_kb(root, cfg)
    con, state = database(root)
    event = data.get('hook_event_name')
    session = data.get('session_id')
    if not session:
        con.close()
        return {'systemMessage': 'KB review skipped: missing session identity'}
    if event=='Stop' and data.get('turn_id'):
        from context_cancel import mark_answer_ended
        mark_answer_ended(state,session,data['turn_id'])
    if con.execute('SELECT 1 FROM workers WHERE session=?',(session,)).fetchone():
        con.close()
        return {}
    try:
        if launch:
            from warehouse import register_project
            register_project(root)
        if event == 'SessionStart':
            # No model call or historical excerpt is injected at startup.
            from warehouse_scheduler import notice
            from freshness_check import check_freshness
            fresh = check_freshness(root, cfg, con)
            return {'hookSpecificOutput':{'hookEventName':event,'additionalContext':
                f'KB review {VERSION}: project KB={cfg["kb"]}. 3단 조회 순서: '
                f'(1) {cfg["kb"]}/RECALL_INDEX.md + {cfg["kb"]}/00_인덱스.md를 직접 읽어 의미 매칭 후 현재 문서만 열람(99_과거/ 제외), '
                '(2) 고유명사/미반영 생대화는 kb.py search 또는 search_chats.py, '
                '(3) 10개+ 문서나 99_과거/ 광역 탐색만 $kb-lookup·서브에이전트 폴백. '
                'Stop captures work; the periodic warehouse reviews it separately.'+notice(con)+('\n'+fresh if fresh else '')}}
        if event == 'UserPromptSubmit':
            turn = data.get('turn_id')
            if not turn:
                return {'systemMessage':'KB review intake unavailable: runtime omitted turn_id'}
            # Intake must not wait for a model or a KB index refresh.
            # These observations are hints, never an atomic KB revision proof.
            from artifact_registry import snapshot
            observed_workspace=json.dumps(workspace_snapshot(root))
            observed_artifacts=json.dumps(snapshot(root,cfg['kb'],max_seconds=0.6),ensure_ascii=False)
            with con:
                con.execute('INSERT OR IGNORE INTO turns(session,turn,prompt,transcript,status,created,updated) VALUES(?,?,?,?,?,?,?)',
                            (session,turn,data.get('prompt',''),data.get('transcript_path'),'open',now(),now()))
                con.execute('UPDATE turns SET workspace_snapshot=? WHERE session=? AND turn=? AND workspace_snapshot IS NULL',
                            (observed_workspace,session,turn))
                con.execute('UPDATE turns SET artifact_before=? WHERE session=? AND turn=? AND artifact_before IS NULL',
                    (observed_artifacts,session,turn))
                con.commit()
            from freshness_check import check_freshness
            fresh = check_freshness(root, cfg, con)
            skill = Path(os.environ.get('CODEX_HOME', Path.home()/'.codex'))/'skills/kb-lookup/SKILL.md'
            return {'hookSpecificOutput':{'hookEventName':event,'additionalContext':
                f'KB review {VERSION}: KB={cfg["kb"]}. 기억 조회 3단계: '
                f'① 기본(2초): {cfg["kb"]}/RECALL_INDEX.md와 {cfg["kb"]}/00_인덱스.md를 직접 읽어 의미 매칭 후 필요한 현재 문서 1~3개 열람(99_과거/ 제외), '
                '② 보완(0.2초): 키워드·미반영 원문은 kb.py search 또는 search_chats.py, '
                f'③ 심층 폴백: 광범위 탐색이 필요할 때만 $kb-lookup({skill}) 또는 서브에이전트 사용. '
                '현재 사용자 지시와 정정을 우선한다. 완료된 대화는 종료 훅이 수집하고 프로젝트 설정에 따라 주기적으로 검토·반영한다.' + ('\n' + fresh if fresh else '')}}
        if event in ('Stop','Interrupt'):
            turn = data.get('turn_id')
            if not turn:
                return {'systemMessage':'KB review pending: Stop omitted turn_id'}
            from artifact_registry import snapshot
            observed_artifacts=json.dumps(snapshot(root,cfg['kb'],max_seconds=0.6),ensure_ascii=False)
            with con:
                con.execute('INSERT OR IGNORE INTO turns(session,turn,prompt,status,created,updated) VALUES(?,?,?,?,?,?)',
                            (session,turn,'','open',now(),now()))
                con.execute("UPDATE turns SET answer=?,transcript=?,status=?,updated=? WHERE session=? AND turn=? AND status='open'",
                            (data.get('last_assistant_message',''),data.get('transcript_path'),
                             'interrupted' if event == 'Interrupt' else 'pending', now(),session,turn))
                con.execute('UPDATE turns SET artifact_after=? WHERE session=? AND turn=? AND artifact_after IS NULL',
                    (observed_artifacts,session,turn))
            if event == 'Stop':
                from warehouse_scheduler import notice
                failure = failure_status(con,session)
                return {'_hook_failed':bool(failure), 'continue':True, 'systemMessage':
                        (failure+'\n' if failure else '') + 'KB review intake accepted; new review pending (not completed); ' + str(state/'worker.log')+notice(con)}
            return {}
        return {}
    finally:
        con.close()


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['hook','worker','status','retry'], default='hook', nargs='?')
    parser.add_argument('--root', default=os.getcwd())
    args = parser.parse_args()
    try:
        if args.action == 'hook':
            output = handle(json.load(sys.stdin))
            failed = output.pop('_hook_failed', False)
            print(json.dumps(output,ensure_ascii=True))
            if failed:
                # Non-blocking failure exit: never use exit 2 / Stop blocking decisions.
                print(output.get('systemMessage') or 'KB review failed', file=sys.stderr)
                return 1
        elif args.action == 'worker':
            try:
                return run_worker(Path(args.root))
            except BlockingIOError:
                pass  # A live worker already owns this project.
        else:
            root,cfg = project(args.root); con,state = database(root)
            if args.action == 'retry':
                # Explicit retry preserves the frozen batch and saved plan. No immediate spawn.
                from warehouse import migrate,register_project
                migrate(con)
                con.execute("UPDATE jobs SET retryable=1,next_attempt=0,attempts=0 WHERE status='failed' AND batch IS NOT NULL")
                con.commit();register_project(root)
            print(json.dumps({'root':str(root),'kb':cfg['kb'],'state':str(state),
                              'turns':[dict(r) for r in con.execute('SELECT seq,session,turn,status FROM turns')],
                              'jobs':[dict(r) for r in con.execute('SELECT id,status,detail FROM jobs')]},ensure_ascii=True))
            con.close()
    except Exception as exc:
        if args.action == 'hook':
            print(json.dumps({'systemMessage':'KB review error; not recorded as complete: '+str(exc)[:400]},ensure_ascii=True))
            print('KB review failed: '+str(exc)[:400],file=sys.stderr)
            return 1
        else:
            raise


if __name__ == '__main__':
    raise SystemExit(main())

