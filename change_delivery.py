"""Bounded, session-specific maintenance notices; independent of context recall."""
from __future__ import annotations
import difflib
import hashlib
import json
import re
import time
import uuid
from pathlib import Path


def _path(root, relative):
    from kb_hooks import safe_path
    return safe_path(root, relative)


def _read(path, limit=2_000_000):
    if path.stat().st_size > limit:
        raise ValueError('Evidence exceeds notice read limit')
    return path.read_bytes()


def _json(path):
    return json.loads(_read(path).decode('utf-8-sig'))


def _clip(value, limit):
    value = str(value)
    return value if len(value) <= limit else value[:limit] + ' [truncated; inspect details]'


def _inventory(root, state, row):
    job = row['id']
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', job):
        raise ValueError('Unsafe job identity')
    folder = _path(root, (state / 'jobs' / job).relative_to(root).as_posix())
    journal_path = _path(root, (folder / 'journal.json').relative_to(root).as_posix())
    journal = _json(journal_path) if journal_path.is_file() else {}
    records = []
    for change in journal.get('changes', []):
        target = _path(root, change['path'])
        index = change.get('index')
        record = {'path': str(target), 'relative_path': change['path'], 'before_hash': change.get('before'),
                  'after_hash': change.get('after'), 'journal': str(journal_path),
                  'provenance': str(folder / 'provenance.json'), 'read_evidence': str(folder / 'read-evidence.json')}
        if isinstance(index, int) and index >= 0:
            record['before_path'] = str(_path(root, (folder / f'{index}.before').relative_to(root).as_posix()))
            record['after_path'] = str(_path(root, (folder / f'{index}.after').relative_to(root).as_posix()))
        records.append(record)
    return folder, records


def _task_change(record, query):
    """Gate mixed documents by changed task passages, excluding metadata-only hits."""
    from context_injection import select_passages, metadata
    selected, originals = [], []
    for key in ('before_path', 'after_path'):
        path = Path(record[key])
        raw = _read(path) if path.is_file() else b''
        text = raw.decode('utf-8-sig').replace('\r\n', '\n')
        originals.append(text.splitlines())
        doc = {'path': path, 'relative': record['relative_path'], 'raw': raw, 'text': text, 'meta': metadata(text)}
        selected.append('\n\n'.join(item['text'] for item in select_passages(doc, query, 24000)))
    if selected[0] == selected[1]:
        return False
    actual_relevant_change = False
    for tag, a, b, x, y in difflib.SequenceMatcher(None, originals[0], originals[1], autojunk=False).get_opcodes():
        if tag != 'equal':
            actual_relevant_change |= any(bool(line.strip()) and line.strip() in selected[0] for line in originals[0][a:b])
            actual_relevant_change |= any(bool(line.strip()) and line.strip() in selected[1] for line in originals[1][x:y])
    if not actual_relevant_change:
        return False
    hunks, current = [], []
    for line in difflib.unified_diff(originals[0], originals[1], fromfile='before', tofile='after', n=0):
        if line.startswith('@@'):
            if current:
                hunks.append(current)
            current = [line]
        elif current:
            current.append(line)
    if current:
        hunks.append(current)
    relevant_hunks = [hunk for hunk in hunks if any(
        line.startswith(('+','-')) and bool(line[1:].strip())
        and line[1:].strip() in selected[1 if line.startswith('+') else 0]
        for line in hunk)]
    excerpt = []
    for hunk in relevant_hunks:
        kept = [line for line in hunk[1:] if line.startswith(('+','-')) and line[1:].strip() and line[1:].strip() in selected[1 if line.startswith('+') else 0]]
        excerpt.extend([hunk[0], *kept])
        if len(kept) != len(hunk)-1:
            excerpt.append('[Unrelated changed lines omitted; this excerpt is not an applicable patch.]')
    record['_task_delta'] = ['--- before', '+++ after'] + excerpt
    return bool(relevant_hunks)


def _selected_change(record, passages):
    """Match live, hash-verified selected source spans to saved changed hunks."""
    raw = _read(Path(record['path']))
    version = hashlib.sha256(raw).hexdigest()
    if version != record['after_hash']:
        return False  # A queued historical delta cannot describe the selected live text.
    lines = raw.decode('utf-8-sig').splitlines()
    spans = []
    for passage in passages:
        start, end = passage.get('start_line'), passage.get('end_line')
        if (passage.get('sha256') != version or type(start) is not int or type(end) is not int
                or start < 1 or end < start or end > len(lines)):
            continue
        quote = passage.get('quote')
        if isinstance(quote,str) and quote and quote in '\n'.join(lines[start-1:end]):
            spans.append((start-1,end))
    if not spans:
        return False
    before = Path(record['before_path'])
    old = _read(before) if before.is_file() else b''
    new = _read(Path(record['after_path']))
    if hashlib.sha256(new).hexdigest() != version or (record['before_hash'] is not None and hashlib.sha256(old).hexdigest()!=record['before_hash']):
        return False
    old_lines, new_lines = old.decode('utf-8-sig').splitlines(), new.decode('utf-8-sig').splitlines()
    if len(old_lines)+len(new_lines)>5000 or len(old)+len(new)>200_000:
        return False
    changes = [op for op in difflib.SequenceMatcher(None,old_lines,new_lines,autojunk=False).get_opcodes() if op[0]!='equal']
    chosen = [op for op in changes if any((op[3]<end and start<op[4]) if op[3]!=op[4] else start<=op[3]<end for start,end in spans)]
    if not chosen:
        return False
    delta = ['--- before','+++ after']
    fully_shown = 0
    for tag,a,b,x,y in chosen:
        selected_new = [i for i in range(x,y) if any(start<=i<end for start,end in spans)]
        selected_old = []
        if b-a==y-x:
            selected_old = [a+i-x for i in selected_new]
        # A pure deletion has no surviving selected source line proving which
        # removed passage was selected; leave it pending rather than infer it.
        if not selected_new:
            continue
        delta.append(f'@@ -{a+1},{b-a} +{x+1},{y-x} @@')
        delta.extend('-'+old_lines[i] for i in selected_old)
        delta.extend('+'+new_lines[i] for i in selected_new)
        if len(selected_old)==b-a and len(selected_new)==y-x:
            fully_shown += 1
        else:
            delta.append('[Unselected or unmappable old changed lines omitted; excerpt is not an applicable patch.]')
    if len(delta)==2:
        return False
    record['_task_delta'] = delta
    record['_selection_complete'] = fully_shown==len(changes)
    record['_span_key'] = hashlib.sha256('\n'.join(delta).encode()).hexdigest()
    return True


def _notice(root, state, row, report, delta_chars, inventory=None, scoped=False, task_query='', scope_passages=None):
    job = row['id']
    folder, records = inventory or _inventory(root, state, row)
    failure = row['status'] != 'completed' or report.get('status') == 'blocked'
    summary = 'Changes to the current task sources' if scoped else (report.get('summary') or row['detail'] or 'Review finished')
    lines = [('KB review FAILED ' if failure else 'KB update ') + job + ': ' + _clip(summary, 500),
             'Origin chat: ' + str(row['session']) + '; report: ' + str(folder / 'report.json')]
    if records:
        # All document identities/hashes/evidence links precede any lengthy delta.
        for record in records:
            target = Path(record['path'])
            lines.append('Document: ' + str(target))
            lines.append('SHA-256 before: ' + str(record['before_hash']) + '; after: ' + str(record['after_hash']))
            lines.append('Evidence journal: ' + record['journal'] + '; provenance: ' + record['provenance'])
        deltas = []
        for record in records:
            target = Path(record['path'])
            try:
                current = hashlib.sha256(_read(target)).hexdigest() if target.is_file() else None
                version = 'current matches reviewed update' if current == record['after_hash'] else 'STALE queued update; current file differs; open Document path for current version'
            except (OSError, ValueError):
                version = 'Current version unavailable; inspect Document path'
            deltas.append('Version ' + record['path'] + ': ' + version)
            if 'before_path' not in record:
                deltas.append('Delta unavailable: invalid evidence index')
                continue
            before, after = Path(record['before_path']), Path(record['after_path'])
            deltas.append('Saved versions: ' + str(before) + ' → ' + str(after))
            try:
                old = _read(before) if before.is_file() else b''
                new = _read(after)
                if hashlib.sha256(new).hexdigest() != record['after_hash'] or (record['before_hash'] is not None and hashlib.sha256(old).hexdigest() != record['before_hash']):
                    raise ValueError('Saved version hashes do not match journal')
                # Actual changed lines only; never present an entire rewritten file as a short delta.
                old_lines, new_lines = old.decode('utf-8-sig').splitlines(), new.decode('utf-8-sig').splitlines()

                if len(old_lines) + len(new_lines) > 5000 or len(old) + len(new) > 200_000:
                    raise ValueError('Large change; inspect linked saved versions for exact delta')
                delta = record.get('_task_delta') if scoped and '_task_delta' in record else list(difflib.unified_diff(old_lines, new_lines, fromfile='before', tofile='after', n=1))
                deltas.append('Genuine delta (bounded):\n' + _clip('\n'.join(delta), delta_chars))
            except (OSError, ValueError, UnicodeError) as exc:
                deltas.append('Delta unavailable: ' + str(exc))
        lines.append('--- DELTAS ---\n' + '\n'.join(deltas))
    elif not failure:
        lines.append('No journaled document changes; report is not proof that files were updated.')
    try:
        from provenance import delivery
        if not scoped:
            lines.append(delivery(root, folder, report))
        else:
            from provenance import label
            sidecar = folder/'provenance.json'
            selected_paths = {record['relative_path'] for record in records}
            if sidecar.is_file():
                from context_injection import query_terms
                for source in _json(sidecar).get('sources', []):
                    if scope_passages is not None:
                        relevant = any(source.get('sha256')==p.get('sha256') and source.get('quote') and
                            source['quote'] in p.get('quote','') and
                            type(source.get('start')) is int and type(source.get('end')) is int and
                            source['start']>=p.get('start_line',0) and source['end']<=p.get('end_line',0)
                            for p in scope_passages.get(source.get('path'),[]))
                    else:
                        relevant = (source.get('path') in selected_paths or
                                    bool(query_terms(task_query) & query_terms(str(source.get('quote','')) + ' ' + str(source.get('claim','')))))
                    if not relevant:
                        continue
                    current = dict(source)
                    try:
                        evidence_path = _path(root, source['path'])
                    except (OSError, ValueError, KeyError, TypeError):
                        continue
                    current['absolute_path'] = str(evidence_path)
                    try:
                        if source.get('status') == 'verified':
                            if hashlib.sha256(_read(evidence_path, 4_000_000)).hexdigest() != source.get('sha256'):
                                current.update(status='stale', reason='Source changed after review; saved lines refer to the reviewed version')
                    except (OSError, ValueError, KeyError, TypeError):
                        current.update(status='unavailable', reason='Reviewed source is no longer readable')
                    lines.append('Evidence: ' + label(current) + ' | sha256=' + str(current.get('sha256')) +
                                 (' | supports: ' + current['claim'] if current.get('claim') else ''))
                lines.append('Evidence details (reviewed hashes and excerpts): ' + str(sidecar))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        lines.append('Provenance unavailable: ' + str(exc)[:160])
    return '\n'.join(lines), failure


def _deliver_selected(root,cfg,state,con,session,selected_changes,receipt_sink=None):
    from change_selection import validate, _tables
    if not selected_changes:
        return '',False
    _tables(con)
    con.execute('CREATE TABLE IF NOT EXISTS delivery_documents (session TEXT, job TEXT, path TEXT, delivered REAL, PRIMARY KEY(session,job,path))')
    budget=max(2000,min(int(cfg.get('change_delivery',{}).get('max_chars',16000)),60000))
    notices=[];used=0
    for selected in selected_changes:
        try:
            fresh=validate(root,cfg,con,session,{'items':[selected]},[{'id':selected['id'],
                'hunks':[h['id'] for h in selected['hunks']],'reason':selected['reason']}])
            if not fresh:continue
            item=fresh[0]
            target=_path(Path(root),item['path'])
            text=('KB update '+item['job']+'; origin chat: '+str(item['origin_session'])+
                '\nReview timestamps (Unix seconds): started='+str(item['started'])+'; finished='+str(item['finished'])+
                '\nCaptured source turn identities: '+json.dumps(item['source_turns'],ensure_ascii=False)+
                '\nSaved review report: '+item['report_path']+
                '\nHistorical maintenance result; the current user input remains authoritative.'+
                '\nDocument: '+str(target)+'\nSHA-256 before: '+str(item['before_hash'])+'; after: '+str(item['after_hash'])+
                '\nVersion: current matches verified pending update'+
                '\nEvidence journal: '+item['journal']+'; provenance: '+item['provenance']+
                '\nApplicability (model inference): '+item['reason']+
                '\nSelected actual delta hunks:\n'+'\n'.join(h['text'] for h in item['hunks']))
            if used+len(text)>budget:continue
            # Recheck immediately before rendering and receipt creation.
            if hashlib.sha256(_read(target)).hexdigest()!=item['after_hash']:continue
            notices.append(text);used+=len(text)
            if receipt_sink is not None:
                receipt_sink.append(item)
                continue
            for hunk in item['hunks']:
                con.execute('INSERT OR IGNORE INTO change_hunk_receipts VALUES(?,?,?,?,?)',
                    (session,item['job'],item['path'],hunk['id'],time.time()))
            seen={r[0] for r in con.execute('SELECT hunk FROM change_hunk_receipts WHERE session=? AND job=? AND path=?',(session,item['job'],item['path']))}
            if set(item['all_hunk_ids'])<=seen:
                con.execute('INSERT OR IGNORE INTO delivery_documents VALUES(?,?,?,?)',(session,item['job'],item['path'],time.time()))
            row=con.execute('SELECT * FROM jobs WHERE id=?',(item['job'],)).fetchone()
            _,records=_inventory(Path(root),Path(state),row)
            delivered={r[0] for r in con.execute('SELECT path FROM delivery_documents WHERE session=? AND job=?',(session,item['job']))}
            if records and all(r['relative_path'] in delivered for r in records):
                con.execute('INSERT OR IGNORE INTO deliveries VALUES(?,?,?)',(session,item['job'],time.time()))
            con.commit()
        except (OSError,ValueError,UnicodeError,KeyError,TypeError):
            continue  # Unknown/stale/unselected entries receive no acknowledgement.
    return '\n\n'.join(notices),False


def deliver(root, cfg, state, con, session, *, scope_paths=None, scope_passages=None, selected_changes=None, receipt_sink=None):
    """Return (notice text, failure flag). Overflow remains unseen in deliveries.

    Successful updates and failures have independent quotas. A compact local manifest
    lists every pending job, including overflowing notices; no job is acknowledged
    merely because it appeared in that manifest. Callers must append returned text
    independently of recall. With scope_paths, only selected document changes are
    shown, and receipts are per document until all changes in a job were delivered.
    Unrelated jobs and unseen portions remain unacknowledged. None preserves the
    legacy unscoped API for explicit callers.
    """
    if selected_changes is not None:
        return _deliver_selected(root,cfg,state,con,session,selected_changes,receipt_sink=receipt_sink)
    # Validate lexical paths before resolving: resolving a junction first could
    # probe a network destination before the local boundary had a chance to reject it.
    root, state = Path(root), Path(state)
    _path(root, (state / 'pending.json').relative_to(root).as_posix())
    ai_scoped = scope_passages is not None
    if ai_scoped:
        scope_paths = scope_passages.keys()
    scoped = scope_paths is not None
    scope = set()
    if scoped:
        for relative in scope_paths:
            try:
                scope.add(_path(root, relative).relative_to(root).as_posix())
            except (ValueError, OSError, TypeError):
                continue
        if not scope:
            return '', False
        con.execute('CREATE TABLE IF NOT EXISTS delivery_documents (session TEXT, job TEXT, path TEXT, delivered REAL, PRIMARY KEY(session,job,path))')
        if ai_scoped:
            con.execute('CREATE TABLE IF NOT EXISTS delivery_spans (session TEXT, job TEXT, path TEXT, span TEXT, PRIMARY KEY(session,job,path,span))')
    opts = cfg.get('change_delivery', {})
    budget = max(2000, min(int(opts.get('max_chars', 16000)), 60000))
    max_jobs = max(1, min(int(opts.get('max_jobs', 12)), 100))
    failure_jobs = max(1, min(int(opts.get('failure_jobs', 2)), 10))
    delta_chars = max(100, min(int(opts.get('delta_chars', 1000)), 4000))
    rows = con.execute("SELECT * FROM jobs WHERE status IN ('completed','failed','blocked') AND id NOT IN (SELECT job FROM deliveries WHERE session=?) ORDER BY started,id", (session,)).fetchall()
    # The originating chat needs its latest correction immediately. Shared older
    # notices still drain in chronological order and retain their pending receipts.
    rows = sorted(rows, key=lambda row: (row['session'] != session,
                  -row['started'] if row['session'] == session else row['started'],row['id']))
    successes, failures, acknowledged, pending, quiet = [], [], [], [], []
    document_receipts, complete_jobs = {}, set()
    task_query = ''
    if scoped:
        try:
            current = con.execute('SELECT active_query FROM context_sessions WHERE session=?', (session,)).fetchone()
            if current:
                task_query = re.split(r'[.!?。\n]', current['active_query'] or '', maxsplit=1)[0]
        except __import__('sqlite3').OperationalError:
            pass
    deadline = time.monotonic() + 3
    for row in rows:
        try:
            report = json.loads(row['report']) if row['report'] else {}
            if not isinstance(report, dict):
                raise ValueError('Invalid report')
        except (ValueError, TypeError):
            report = {'status': 'blocked', 'summary': 'Unreadable report; inspect job details'}
        failure = row['status'] != 'completed' or report.get('status') == 'blocked'
        try:
            inventory = _inventory(root, state, row)
            inventory_error = None
        except (OSError, ValueError, KeyError, TypeError) as exc:
            inventory = None
            inventory_error = str(exc)[:200]
        if scoped:
            # Unknown or document-less jobs cannot establish current-task relevance.
            if inventory is None or not inventory[1]:
                continue
            folder, all_records = inventory
            seen = {r['path'] for r in con.execute('SELECT path FROM delivery_documents WHERE session=? AND job=?', (session,row['id'])).fetchall()}
            records = [r for r in all_records if r['relative_path'] in scope and r['relative_path'] not in seen]
            if ai_scoped:
                relevant = []
                for record in records:
                    try:
                        if _selected_change(record,scope_passages.get(record['relative_path'],[])) and len('\n'.join(record['_task_delta']))<=delta_chars and not con.execute(
                            'SELECT 1 FROM delivery_spans WHERE session=? AND job=? AND path=? AND span=?',
                            (session,row['id'],record['relative_path'],record['_span_key'])).fetchone():
                            relevant.append(record)
                    except (OSError,ValueError,UnicodeError,KeyError,TypeError):
                        continue
                records = relevant
            elif task_query:
                relevant = []
                for record in records:
                    try:
                        if _task_change(record, task_query):
                            relevant.append(record)
                    except (OSError, ValueError, UnicodeError, KeyError):
                        continue
                records = relevant
            if not records:
                continue
            document_receipts[row['id']] = [r['relative_path'] for r in records if not ai_scoped or r.get('_selection_complete')]
            if all(r['relative_path'] in seen or r['relative_path'] in document_receipts[row['id']] for r in all_records):
                complete_jobs.add(row['id'])
            inventory = (folder, records)
        if (not failure and not report.get('important') and report.get('status') == 'no_change'
                and inventory is not None and not inventory[1]):
            quiet.append(row['id'])
            continue
        entry = {'job': row['id'], 'origin_session': row['session'], 'status': row['status'],
                 'summary': 'Changes to the current task sources' if scoped else _clip(report.get('summary', row['detail'] or ''), 500),
                 'documents': ([{key:value for key,value in record.items() if key not in {'_task_delta'}} for record in inventory[1]] if scoped else inventory[1]) if inventory else [], 'inventory_error': inventory_error}
        pending.append(entry)
        bucket = failures if failure else successes
        if len(bucket) >= (failure_jobs if failure else max_jobs) or time.monotonic() > deadline:
            continue
        try:
            if inventory_error:
                raise ValueError(inventory_error)
            notice, failure = _notice(root, state, row, report, delta_chars, inventory, scoped=scoped, task_query=task_query,scope_passages=scope_passages)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            notice = 'KB review evidence unavailable ' + row['id'] + ': ' + str(exc)[:200]
            failure = True
            bucket = failures
            if len(bucket) >= failure_jobs:
                continue
        # Reserve independent space for failures, so a backlog cannot starve updates.
        cap = budget // 4 if failure else budget * 3 // 4
        used = sum(len(item[1]) for item in bucket)
        if len(notice) > cap - used:
            if ai_scoped:
                continue  # No receipt for a selected delta that was not displayed.
            if bucket:
                continue
            # Keep identity inventory separate from expendable deltas. If even the
            # inventory cannot fit, explicitly require the durable full manifest.
            identity, separator, delta = notice.partition('--- DELTAS ---')
            notice = _clip(identity, max(100, cap - used - 200))
            notice += '\nFull per-document paths, hashes and evidence links: see batch manifest below.'
        bucket.append((row['id'], notice))
        acknowledged.append(row['id'])
    remaining = [item for item in pending if item['job'] not in acknowledged]
    if not pending:
        for job in quiet:
            con.execute('INSERT OR IGNORE INTO deliveries VALUES(?,?,?)', (session, job, time.time()))
        con.commit()
        return '', False
    manifest = _path(root, (state / ('pending-' + hashlib.sha256(str(session).encode()).hexdigest()[:20] + '-' + uuid.uuid4().hex + '.json')).relative_to(root).as_posix())
    # Atomic local replace; no NAS, snapshot, symlink, or redirected paths allowed.
    temp = _path(root, (manifest.with_suffix('.tmp')).relative_to(root).as_posix())
    temp.write_text(json.dumps({'session': session, 'pending_count': len(remaining), 'pending': remaining,
                               'batch': pending, 'delivered_batch': [item for item in pending if item['job'] in acknowledged],
                               'details_root': str(state / 'jobs')}, ensure_ascii=False, indent=2), encoding='utf-8')
    temp.replace(manifest)
    for job in acknowledged + quiet:
        if scoped:
            if ai_scoped:
                for entry in pending:
                    if entry['job']==job:
                        for record in entry['documents']:
                            con.execute('INSERT OR IGNORE INTO delivery_spans VALUES(?,?,?,?)',(session,job,record['relative_path'],record['_span_key']))
            for relative in document_receipts.get(job, []):
                con.execute('INSERT OR IGNORE INTO delivery_documents VALUES(?,?,?,?)', (session, job, relative, time.time()))
        if not scoped or job in complete_jobs:
            con.execute('INSERT OR IGNORE INTO deliveries VALUES(?,?,?)', (session, job, time.time()))
    con.commit()
    texts = [item[1] for item in successes + failures]
    if pending:
        texts.append(f'KB notices: delivered {len(acknowledged)}, pending {len(remaining)}. Pending manifest: {manifest}. Pending jobs remain eligible on the next prompt.')
    return '\n\n'.join(texts), bool(failures)
