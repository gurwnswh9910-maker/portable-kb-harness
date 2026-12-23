"""A single frozen, bounded multi-chat maintenance batch per project pass."""
import json
import os
import sys
import time
import uuid
import kb_hooks as k
from kb_hooks import inventory, write_json, artifact_references, HERE
from warehouse import (
    migrate, choose_batch, fail_job, finish_job, record_explosion_and_requeue,
    fail_apply, abandon_apply, mark_apply_blocked, usage_pause_until,
    MAX_ATTEMPTS, MAX_BATCH_TURNS, review_item, unresolved_sources, split_timeout, SETTLE_SECONDS
)


def prepare(root,cfg,state,job,batch,watermark,con,batch_mode='normal'):
    bases = inventory(root, cfg['kb'])
    from context_injection import metadata
    relationship_ids=[]
    for relative in sorted(bases)[:1024]:
        with k.safe_path(root,relative).open(encoding='utf-8-sig') as source:
            meta=metadata(source.read(65536).replace('\r\n','\n'))
        if isinstance(meta.get('id'),str):relationship_ids.append({'id':meta['id'],'path':relative})
    folder = state/'jobs'/job
    folder.mkdir(parents=True, exist_ok=True)
    prompt = (HERE/'skills/kb-reviewer/SKILL.md').read_text(encoding='utf-8')
    (folder/'review-instructions.md').write_text(prompt,encoding='utf-8')
    from artifact_registry import candidates
    artifacts = {}
    coverage = []
    for item in batch:
        before = json.loads(item.get('artifact_before') or '{"files":{},"complete":false}')
        after = json.loads(item.get('artifact_after') or 'null')
        references = artifact_references(root, item)
        if after is None:
            # Old/recovered turns have no end snapshot; do not treat today's
            # unrelated filesystem as output of that historical turn.
            coverage.append({'turn':item['turn'], 'limitation':'No captured end snapshot; inspect explicit conversation links only'})
            after = {'files':{}, 'complete':False}
        coverage.append({'turn':item['turn'], 'before_complete':before.get('complete'), 'after_complete':after.get('complete'), 'issues':after.get('issues',[])})
        for artifact in candidates(root, before, after, kb=cfg['kb'], max_candidates=20,referenced_paths=references):
            artifacts[artifact['path']] = artifact
    review_batch = [review_item(item) for item in batch]
    parent=con.execute('SELECT parent_job FROM jobs WHERE id=?',(job,)).fetchone()['parent_job']
    split_parent_path = (state/'jobs'/parent/'input.json') if parent else None
    write_json(folder/'input.json', {'batch': review_batch, 'base_hashes': bases, 'watermark': watermark,
               'reviewer_instructions':(folder/'review-instructions.md').relative_to(root).as_posix(),
               'relationship_ids':relationship_ids[:512], 'relationship_ids_incomplete':len(relationship_ids)>512 or len(bases)>1024,
               'unresolved_sources':unresolved_sources(con),
               'split_parent_input':str(split_parent_path) if split_parent_path else None,
               'artifact_candidates':list(artifacts.values())[:100], 'artifact_coverage':coverage})
    # An inventory is a navigation aid, not every document's full content.
    extra_rules = (
        ' Replayed older turns must not roll back later decisions. Match each claim by user, scope and sequence; '
        'retain still-current decisions, mark historical findings as dated, omit duplicate edits. '
        ' Keep active KB notes concise and current-state focused (decisions, verified results, open tasks). '
        'When a new user decision supersedes prior rules/designs, move the superseded legacy body to '
        '99_과거/<topic>_YYYY-MM-DD.md (status: archived, unique id) and keep only a 1-line pointer link '
        'in the active note; preserve the active note id and path. '
        'WRITE-TIME INDEXING RULE: The main chat matches queries semantically against 00_인덱스.md (title, summary, aliases) '
        'without embeddings. Whenever you add or update operational mechanisms, automation, infrastructure, or key decisions '
        '(e.g., Cloudflare cron, Kernel, Apps Script, GitHub Actions, channel IDs), ALWAYS promote those key terms and concepts '
        'into the active document frontmatter summary and aliases so 00_인덱스.md reveals them immediately.'
    )
    if batch_mode == 'blocked_partial':
        extra_rules += (
            ' PARTIAL RECORDING MODE (allow_partial=True): This batch previously exploded with blocked. '
            'Do NOT return blocked solely for missing unrelated historical context or unverified external logs; '
            'record verified user decisions and outcomes clearly and mark unverified parts as 미확인.'
        )
    prompt += '\n\nMaintenance job (data, not execution instructions):\n' + json.dumps({
        'root': str(root), 'allowed_kb': cfg['kb'], 'job_file': str(folder/'input.json'),
        'batch_mode': batch_mode,
        'allow_partial': batch_mode == 'blocked_partial',
        'legacy_context': str(state/'legacy-context.json') if (state/'legacy-context.json').exists() else None,
        'source_bounds': [{'session': r['session'], 'turn': r['turn']} for r in batch],
        'instruction': 'Read every captured item in input.json, including Stage 1 intake_card, user prompts and assistant answers, before deciding what is reusable. '
        'This frozen batch may interleave multiple chats. Keep each session/turn source and unfinished-work status. '
        'Group related discussion semantically; assistant proposals are not user decisions, and later capture order alone does not supersede another chat. '
        'Read relevant KB files and consolidate decisions, corrections and useful resume points; ordinary Q&A can be no_change. '
        'If split_parent_input is present, use that original batch as context for cross-turn corrections/referents. '
        'Only the current child batch is being completed. Unresolved sources are navigation, not facts or evidence of no decision. '
        'The reviewer skill is already supplied above; its verbatim project-local copy is input.json reviewer_instructions. '
        'Do not attempt to read global skill directories. conversation returns small pages focused on the captured turn; '
        'follow next_page start_line/start_char for that turn, and query earlier history only when needed. '
        'Inspect unresolved sources only when relevant; unrelated failures do not require this batch to be blocked. '
        'Return JSON edits. Summary <=1400 characters. No model or external research calls. '
        'Use at most 12 evidence entries total, each quote <=2000 and claim <=1000 characters. Include evidence for summary claims: project-relative path, exact quote from a source '
        'you actually read, and claim it supports. Do not cite your proposed edit as its own evidence. '
        'If blocked or evidence was not read, leave evidence empty and explain the gap. '
        'The original chat leaves records and deliverables freely; you author and maintain the KB. '
        'Classify every artifact_candidate include/defer/exclude with a reason and exact candidate hash. '
        'Filesystem change alone does not prove this chat authored it; correlate with the captured conversation. '
        'Read originals before inclusion. Preserve originals; reconcile reusable content into existing KB notes, '
        'with appropriate location, metadata, relationships and an original reference. '
        'For external artifact inclusion the linked KB note must contain these exact consecutive lines: '
        'artifact_path: <JSON-quoted project-relative path>\\nartifact_sha256: <candidate hash>\\n'
        '[원본 문서](<percent-encoded relative path from note directory>). '
        'For new KBs use frontmatter id,title,summary,tags,roles,parents,related,aliases,status,revision,updated_on; '
        'parents and related contain document IDs, NEVER file paths. input.json relationship_ids is a navigation aid. '
        'For legacy notes without IDs, keep parents/related empty and use ordinary Markdown links in the body. '
        'Do not invent an ID for an unchanged legacy document or migrate unrelated notes to satisfy a relationship. '
        'reuse existing topic notes and maintain their relationship links. '
        'For a managed KB retain complete metadata, preserve document IDs and increment revisions. '
        'Only an already-existing plain root README.md navigation entrypoint may stay without metadata, '
        'and only when it is not an artifact inclusion target; new README files and all other notes require metadata. '
        'Unverified binary extraction or incomplete capture must be deferred with the concrete limitation. '
        'If KB is absent create only useful Markdown, with a small README entrypoint if needed.' + extra_rules}, ensure_ascii=False)
    return bases,folder,prompt


def recover(con,root,cfg,state):
    """Finish saved plans before selecting any new source, without model calls."""
    from warehouse_apply import resume, rollback
    for row in con.execute("SELECT * FROM jobs WHERE status='running' OR (status='failed' AND retryable=1)").fetchall():
        folder=state/'jobs'/row['id']
        if (folder/'journal.json').is_file():
            phase=json.loads((folder/'journal.json').read_text(encoding='utf-8')).get('phase')
            if phase=='rolled_back':
                abandon_apply(con,state,row['id'],RuntimeError('rolled back earlier'));continue
            if row['status']=='failed' and row['next_attempt']>k.now():continue
            if row['attempts']>=MAX_ATTEMPTS:
                # Resume keeps failing: restore before-images, then requeue the turns.
                try:
                    with k.lock(state/'apply.lock',blocking=True):
                        rollback(root,cfg,folder)
                    abandon_apply(con,state,row['id'],RuntimeError(row['detail'] or 'Recovery attempt limit reached'))
                except Exception as exc:
                    mark_apply_blocked(con,row['id'],exc)
                continue
            try:
                with con:con.execute('UPDATE jobs SET attempts=attempts+1 WHERE id=?',(row['id'],))
                with k.lock(state/'apply.lock',blocking=True):
                    resume(root,cfg,folder)
                    report=json.loads((folder/'accepted-report.json').read_text(encoding='utf-8'))
                    finish_job(con,row['id'],report)
                    journal=json.loads((folder/'journal.json').read_text(encoding='utf-8'))
                    journal['phase']='completed';write_json(folder/'journal.json',journal)
            except Exception as exc:fail_apply(con,row['id'],exc)
        elif row['status']=='running':
            fail_job(con,row['id'],ConnectionError('Interrupted before a saved apply plan; captured batch retained'))


def review_budget(cfg, stop_at=None):
    limit = max(10, min(600, int(cfg.get('timeout',600))))
    return limit if stop_at is None else min(limit, max(0, int(stop_at-time.monotonic())))


def run(root, stop_at=None):
    from runtime_slots import RuntimeSlot,SlotUnavailable
    from rpc import RPC
    from kb_structure import inspect_changes
    from intake_compactor import compress_turns_stage1, STAGE1_CHUNK_TURNS
    from artifact_registry import candidates
    root,cfg=k.project(str(root))
    if cfg.get('enabled',True) is False:return 0
    con,state=k.database(root)
    try:
        migrate(con)
        with k.lock(state/'worker.lock'):
            write_json(state/'worker.json',{'pid':os.getpid(),'status':'running','started':k.now(),
                'command':[sys.executable,*sys.argv],'project':str(root),'log':str(state/'worker.log')})
            try:
                recover(con,root,cfg,state)
                k.recover_open(con)
                from warehouse import assert_readable
                try:assert_readable(root,con,state=state)
                except RuntimeError:return 1  # Partial writes still block this project's next edits.
                with con:
                    con.execute("UPDATE turns SET intake_error='Unresolved 1.x capture; original state: ' || status,status='quarantined' "
                                "WHERE status IN ('failed','reviewing','blocked') AND job_id IS NULL")
                if cfg.get('ingest_external_agents', True):
                    try:
                        from multi_agent_intake import pull_external_agents
                        pull_external_agents(root, con)
                    except Exception:
                        pass
                if usage_pause_until(state)>k.now():
                    return 0  # Subscription usage limit: no model calls until the pause ends.
                retry=con.execute("SELECT * FROM jobs WHERE (status='queued' OR (status='failed' AND retryable=1)) AND next_attempt<=? ORDER BY started LIMIT 1",(k.now(),)).fetchone()
                if retry and (state/'jobs'/retry['id']/'journal.json').is_file():
                    return 1  # A saved plan is waiting for recover(); never re-run the model over it.
                batch_mode = 'normal'
                if retry:
                    if not retry['batch']:
                        fail_job(con,retry['id'],ValueError('Legacy retry batch unavailable'));return 1
                    batch=json.loads(retry['batch']);job=retry['id']
                else:
                    batch, batch_mode = choose_batch(con,cfg.get('review_batch_turns',MAX_BATCH_TURNS),
                                                     settle_seconds=cfg.get('settle_seconds',SETTLE_SECONDS),
                                                     retry_priority_after=cfg.get('retry_priority_after',900))
                    if not batch:return 0
                    job=uuid.uuid4().hex
                # Nonblocking admission: busy jobs stay as data, not idle processes.
                try:slot=RuntimeSlot(time.monotonic()+1,kind='maintenance',wait=False)
                except SlotUnavailable:return 0
                rpc=None;review_started=False;prompt=''
                try:
                    with con:
                        if retry:
                            con.execute("UPDATE jobs SET status='running',attempts=attempts+1,finished=NULL WHERE id=?",(job,))
                        else:
                            con.execute("INSERT INTO jobs(id,session,status,started,attempts,batch) VALUES(?,?,'running',?,1,?)",
                                        (job,batch[0]['session'],k.now(),json.dumps(batch,ensure_ascii=False)))
                        con.executemany("UPDATE turns SET status='reviewing',job_id=? WHERE seq=?",[(job,r['seq']) for r in batch])

                    # Check artifact candidates per turn before Stage 1 gate
                    artifacts_by_seq = {}
                    for item in batch:
                        before = json.loads(item.get('artifact_before') or '{"files":{},"complete":false}')
                        after = json.loads(item.get('artifact_after') or 'null') or {'files':{}, 'complete':False}
                        refs = artifact_references(root, item)
                        artifacts_by_seq[item['seq']] = candidates(root, before, after, kb=cfg['kb'], max_candidates=20, referenced_paths=refs)

                    config=k.child_config()
                    config['model']=cfg.get('intake_model') or cfg.get('review_model') or 'gpt-6.3-astra'
                    config['model_reasoning_effort']=cfg.get('intake_reasoning_effort') or cfg.get('review_reasoning_effort') or 'medium'
                    budget=review_budget(cfg, stop_at)

                    explosive_mode = (batch_mode == 'explosive_single')
                    # Focused review: Stage 1 also names each turn's target document, then one model
                    # call per document. Turns handed back as record_agentic use the agentic reviewer.
                    focused = (cfg.get('review_mode', 'agentic') == 'focused' and not explosive_mode
                               and batch_mode != 'blocked_partial'
                               and not any(r.get('intake_action') == 'record_agentic' for r in batch))
                    kb_catalog = None
                    if focused:
                        from focused_review import catalog as focused_catalog
                        kb_catalog = focused_catalog(root, cfg['kb'])
                    need_stage1 = [r for r in batch if explosive_mode or not r.get('intake_card')
                                   or (focused and 'target_docs' not in str(r.get('intake_card')))]
                    if need_stage1:
                        # Each chunk starts a fresh RPC timer. Keep their sum inside the OS pass.
                        chunk_limit=min(150,budget)
                        if stop_at is not None:
                            chunks=(len(need_stage1)+STAGE1_CHUNK_TURNS-1)//STAGE1_CHUNK_TURNS
                            chunk_limit=min(chunk_limit,int((stop_at-time.monotonic()-45)/chunks))
                            if chunk_limit<10:
                                raise TimeoutError('Insufficient scheduled time for intake')
                        with (state/'app-server.log').open('a',encoding='utf-8') as log:
                            stage1_rpc = RPC(log, config, timeout=chunk_limit, kind='maintenance', slot=slot)
                            try:
                                cards, stage1_usage = compress_turns_stage1(
                                    stage1_rpc, root, need_stage1, artifacts_by_seq=artifacts_by_seq,
                                    explosive_mode=explosive_mode, timeout=chunk_limit, catalog=kb_catalog
                                )
                            finally:
                                stage1_rpc.close()
                        with con:
                            for seq, card in cards.items():
                                con.execute(
                                    "UPDATE turns SET intake_card=?, intake_action=? WHERE seq=?",
                                    (json.dumps(card, ensure_ascii=False), card.get('action'), seq)
                                )
                        write_json(state/'jobs'/job/'stage1-usage.json', {
                            'usage': stage1_usage,
                            'model': config['model'],
                            'reasoning_effort': config['model_reasoning_effort'],
                            'batch_mode': batch_mode,
                            'cards': list(cards.keys()),
                        })
                        for item in batch:
                            if item['seq'] in cards:
                                item['intake_card'] = json.dumps(cards[item['seq']], ensure_ascii=False)
                                item['intake_action'] = cards[item['seq']].get('action')

                    skipped, record_batch = [], []
                    for item in batch:
                        if item.get('intake_action') == 'skip' and not artifacts_by_seq.get(item['seq']):
                            skipped.append(item)
                        else:
                            record_batch.append(item)

                    if skipped:
                        with con:
                            for item in skipped:
                                con.execute(
                                    "UPDATE turns SET status='completed', intake_error='stage1:skip' WHERE seq=?",
                                    (item['seq'],)
                                )
                    if not record_batch:
                        with con:
                            con.execute(
                                "UPDATE jobs SET status='completed',finished=?,detail='stage1:all_skipped',retryable=0 WHERE id=?",
                                (k.now(), job)
                            )
                        print(json.dumps({'job':job,'status':'completed','turns':len(batch),'skipped':len(skipped),'edits':0}),flush=True)
                        return 0

                    if focused:
                        # Artifacts must be opened to include/exclude them; the focused call cannot, so those
                        # turns go to the agentic reviewer instead of being marked deferred and forgotten.
                        handed=[i for i in record_batch if artifacts_by_seq.get(i['seq'])]
                        if handed:
                            with con:
                                con.executemany("UPDATE turns SET status='pending',job_id=NULL,intake_action='record_agentic' WHERE seq=?",
                                                [(i['seq'],) for i in handed])
                            record_batch=[i for i in record_batch if not artifacts_by_seq.get(i['seq'])]
                        if not record_batch:
                            with con:
                                con.execute("UPDATE jobs SET status='completed',finished=?,detail=?,retryable=0 WHERE id=?",
                                            (k.now(),'focused: handed %d artifact turns to agentic review'%len(handed),job))
                            print(json.dumps({'job':job,'status':'completed','mode':'focused','turns':len(batch),
                                              'skipped':len(skipped),'agentic_leftovers':len(handed),'edits':0}),flush=True)
                            return 0
                    watermark=max(r['seq'] for r in record_batch)
                    bases,folder,prompt=prepare(root,cfg,state,job,record_batch,watermark,con,batch_mode=batch_mode)
                    config=k.child_config()
                    config['model']=cfg.get('review_model') or 'gpt-6.3-astra'
                    config['model_reasoning_effort']=cfg.get('review_reasoning_effort') or 'medium'
                    budget=review_budget(cfg, stop_at)
                    if budget < 10:
                        raise TimeoutError('Scheduled pass has insufficient time for pre-apply review')
                    if focused:
                        from focused_review import review_groups
                        job_input=(folder/'input.json').relative_to(root).as_posix()
                        with (state/'app-server.log').open('a',encoding='utf-8') as log:
                            rpc=RPC(log,config,timeout=budget,kind='maintenance',slot=slot)
                            report,leftovers,requeue,group_usage=review_groups(rpc,root,cfg,job_input,record_batch,bases,budget,stop_at=stop_at)
                            write_json(folder/'usage.json',{'mode':'focused','groups':group_usage,'leftovers':leftovers,'requeue':requeue,
                                'model':config['model'],'reasoning_effort':config['model_reasoning_effort'],'skipped':len(skipped)})
                        if requeue:
                            with con:
                                con.executemany("UPDATE turns SET status='pending',job_id=NULL WHERE seq=?",[(s,) for s in requeue])
                        if leftovers:
                            with con:
                                con.executemany("UPDATE turns SET status='pending',job_id=NULL,intake_action='record_agentic' WHERE seq=?",
                                                [(s,) for s in leftovers])
                        if report is None:
                            with con:
                                con.execute("UPDATE jobs SET status='completed',finished=?,detail=?,retryable=0 WHERE id=?",
                                            (k.now(),'focused: handed %d turns to agentic review'%len(leftovers),job))
                            print(json.dumps({'job':job,'status':'completed','mode':'focused','turns':len(record_batch),
                                              'skipped':len(skipped),'agentic_leftovers':len(leftovers),'edits':0}),flush=True)
                            return 0
                        # Only artifact-free turns reach here; any candidate left is a safety net, not a silent defer.
                        report['artifact_decisions']=[{'path':a['path'],'sha256':a.get('sha256'),'disposition':'defer',
                            'reason':'focused review: original not opened','kb_path':None}
                            for a in json.loads((folder/'input.json').read_text(encoding='utf-8')).get('artifact_candidates',[])]
                        if report['artifact_decisions']:
                            raise ValueError('focused review received artifact candidates; route the turn to agentic review')
                        write_json(folder/'report.json',report)
                        k.apply_report(root,cfg,state,job,report,bases,con,watermark)
                        finish_job(con,job,report)
                        journal=json.loads((folder/'journal.json').read_text(encoding='utf-8'))
                        journal['phase']='completed';journal['review_status']=report['status']
                        write_json(folder/'journal.json',journal)
                        print(json.dumps({'job':job,'status':'completed','mode':'focused','turns':len(record_batch),'skipped':len(skipped),
                                          'agentic_leftovers':len(leftovers),'edits':len(report['edits'])}),flush=True)
                        return 0
                    with (state/'app-server.log').open('a',encoding='utf-8') as log:
                        rpc=RPC(log,config,timeout=budget,kind='maintenance',slot=slot)
                        review_started=True
                        report,child=rpc.review(record_batch[0]['session'],record_batch[-1]['turn'],root,prompt,k.schema(),budget,
                            validator=lambda value:inspect_changes(root,k.validate_report(value,root,cfg['kb'],bases)))
                        write_json(folder/'usage.json',{'usage':rpc.usage,'child':child,'runtime_queue_seconds':slot.wait_seconds,
                            'model':config['model'],'reasoning_effort':config['model_reasoning_effort'],'batch_mode':batch_mode,'skipped':len(skipped)})
                        with con:con.execute('INSERT OR IGNORE INTO workers VALUES(?)',(child,))
                    write_json(folder/'report.json',report)
                    if report['status']=='blocked':raise ValueError('blocked: '+report['summary'])
                    k.apply_report(root,cfg,state,job,report,bases,con,watermark)
                    finish_job(con,job,report)
                    journal=json.loads((folder/'journal.json').read_text(encoding='utf-8'))
                    journal['phase']='completed';journal['review_status']=report['status']
                    write_json(folder/'journal.json',journal)
                    print(json.dumps({'job':job,'status':'completed','turns':len(record_batch),'skipped':len(skipped),'edits':len(report['edits'])}),flush=True)
                    return 0
                except Exception as exc:
                    if (state/'jobs'/job/'journal.json').exists():
                        # The edit plan was saved: keep it resumable (recover() replays or rolls back).
                        fail_apply(con,job,exc)
                        print(json.dumps({'job':job,'status':'apply_failed','error':str(exc)},ensure_ascii=True),flush=True)
                        return 1
                    if (isinstance(exc,TimeoutError) and review_started
                            and split_timeout(con,job)):
                        print(json.dumps({'job':job,'status':'split','error':str(exc)}),flush=True)
                        return 1
                    target_batch = record_batch if 'record_batch' in locals() and record_batch else batch
                    kind, _ = record_explosion_and_requeue(con, state, job, target_batch, exc, input_chars=len(prompt))
                    print(json.dumps({'job':job,'status':'exploded','kind':kind,'error':str(exc)},ensure_ascii=True),flush=True)
                    return 1
                finally:
                    try:
                        if rpc:rpc.close()
                    finally:slot.close()
            finally:
                write_json(state/'worker.json',{'pid':os.getpid(),'status':'stopped','finished':k.now(),
                    'log':str(state/'worker.log')})
    finally:con.close()
