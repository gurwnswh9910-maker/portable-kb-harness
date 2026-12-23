"""Explicit, read-only KB lookup. Return to its caller; never steer another turn."""
import argparse
from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
import sys
import time
import uuid

from context_selection import RANGE_SCHEMA, expand, filter_instructions
from kb_hooks import child_config, database, project, safe_path, write_json, lock
from navigation_context import NavigationReader
from rpc import RPC
from lookup_input import complete_input


@contextmanager
def lookup_lock(path, deadline):
    """Wait briefly for an in-flight snapshot/commit, retaining its consistency checks."""
    with ExitStack() as stack:
        while True:
            try:
                stack.enter_context(lock(path, blocking=False))
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(.2, remaining))
        yield


def validate_request(request):
    if not isinstance(request,dict) or set(request)-{'prompt','context'}:
        raise ValueError('Request accepts prompt and optional context only')
    if not isinstance(request.get('prompt'),str) or not request['prompt'].strip():
        raise ValueError('A concrete lookup prompt is required')
    messages = request.get('context',[])
    if not isinstance(messages,list) or any(not isinstance(x,dict) or set(x)!={'role','text'} or
            x['role'] not in ('user','assistant') or not isinstance(x['text'],str) for x in messages):
        raise ValueError('Context must be chronological role/text messages')
    if len(json.dumps(request,ensure_ascii=False))>100_000:
        raise ValueError('Caller context exceeds 100000 characters; supply the relevant task context')
    return {'prompt':request['prompt'],'context':messages}


def render(result, root):
    parts = ['KB 탐색 결과 — 현재 작업을 위한 참고 근거. 현재 사용자 지시가 우선하며 운영 상태를 검증한 결과가 아닙니다.']
    if not result:
        parts.append('관련 근거를 선택하지 못했습니다. 관련 결정이 없다는 뜻은 아닙니다. 질문 범위와 누락된 맥락을 확인하세요.')
    for row in result:
        source = row['source']
        path = (root/source['path']).as_posix()
        parts.append(f"[{source['path']}:{source['start']}-{source['end']}]({path}:{source['start']})"
            f" | {source.get('heading') or ''}\n{row['text']}")
    return '\n\n'.join(parts)


def lookup(root, request, timeout=None, *, preload_chars=None):
    started = time.monotonic()
    phases = {}
    @contextmanager
    def measure(name):
        before = time.monotonic()
        try:
            yield
        finally:
            phases[name] = time.monotonic()-before

    request = validate_request(request)
    root,cfg = project(str(root))
    if preload_chars is None:
        preload_chars = cfg.get('context_preload_chars',12000)
    roots = list(dict.fromkeys([cfg['kb'],*cfg.get('context_kb_roots',[])]))
    from warehouse_lookup import WarehouseReader
    from warehouse import assert_readable
    reader = WarehouseReader(root,roots)
    con,state = database(root); con.close()
    folder = safe_path(root,'.codex/kb-review/lookups/'+uuid.uuid4().hex)
    folder.mkdir(parents=True,exist_ok=False)
    client = None
    budget = max(10,min(300,int(timeout if timeout is not None else cfg.get('context_timeout',120))))
    config = child_config()
    config.update(model=cfg.get('context_model','gpt-6.3-astra'),
                  model_reasoning_effort=cfg.get('context_reasoning_effort','medium'))
    run = {'status':'running','pid':os.getpid(),'started_at':time.time(),
           'request_sha256':hashlib.sha256(json.dumps(request,ensure_ascii=False,sort_keys=True).encode()).hexdigest(),
           'model':config['model'],'reasoning_effort':config['model_reasoning_effort'],
           'root':str(root),'output':str(folder),'timeout_seconds':budget}
    write_json(folder/'result.json',run)
    write_json(folder/'request.json',request)
    print(json.dumps({'status':'running','pid':os.getpid(),'output':str(folder)},ensure_ascii=False),file=sys.stderr,flush=True)
    phases['setup'] = time.monotonic()-started
    try:
        with measure('preparation'), lookup_lock(state/'apply.lock', min(started+budget, time.monotonic()+8)):
            con,_ = database(root)
            try:
                assert_readable(root,con)
                reader.capture(con,folder,question=request['prompt'])
            finally:con.close()
            entries = [base+'/README.md' for base in roots if reader.path(base+'/README.md').is_file()]
            recall_index = cfg['kb']+'/RECALL_INDEX.md'
            if reader.path(recall_index).is_file():
                entries.append(recall_index)
            navigation = reader.prepare(entries)
            payload = {'current_user_input':request['prompt'],'kb_roots':roots,'navigation':navigation,
                       'context_coverage':'Only caller-supplied context; no inherited conversation or tool trace.'}
            policy = filter_instructions()
            preloaded = complete_input(reader,request,navigation,preload_chars)
            run['input_mode'] = 'complete_small_kb' if preloaded is not None else 'navigation'
            if preloaded is not None:
                (folder/'complete-input.json').write_text(preloaded,encoding='utf-8')
                write_json(folder/'fork-read-evidence.json',reader.reads)
        with (folder/'rpc.log').open('w',encoding='utf-8') as log:
            remaining = budget-(time.monotonic()-started)
            if remaining<=0:
                raise TimeoutError('KB preparation exhausted lookup budget')
            with measure('runtime_startup'):
                client = RPC(log,config,timeout=remaining)
            with measure('selection_and_reads'):
                if preloaded is not None:
                    report,_ = client.select_context(root,preloaded,RANGE_SCHEMA,reader,timeout=remaining,
                        preloaded=True,preloaded_instructions=policy)
                    run['model_calls'] = 1
                else:
                    report,_ = client.select_context(root,json.dumps(payload,ensure_ascii=False,separators=(',',':')),
                        RANGE_SCHEMA,reader,timeout=remaining,source={'provided_context':request['context'],
                        'audit':str(folder),'parallel':False,'navigation':True,'selection_instructions':policy})
            with measure('verification_and_output'), lookup_lock(state/'apply.lock', min(started+budget, time.monotonic()+8)):
                con,_=database(root)
                try:assert_readable(root,con)
                finally:con.close()
                write_json(folder/'response.json',report)
                selected = expand(root,report,reader)
                packet = render(selected,root)
                write_json(folder/'selected.json',selected)
                (folder/'packet.md').write_text(packet,encoding='utf-8')
            run.update(status='completed',decision=report['decision'],packet_ready_seconds=time.monotonic()-started,
                packet_chars=len(packet),model_calls=run.get('model_calls',len(list(folder.glob('round-metrics-*.json')))),
                read_calls=reader.calls,preparation=reader.preparation,usage=client.usage)
    except BaseException as exc:
        run.update(status='cancelled' if isinstance(exc,KeyboardInterrupt) else 'failed',
                   error=type(exc).__name__+': '+str(exc),elapsed_seconds=time.monotonic()-started)
        raise
    finally:
        if client:
            if getattr(client, 'slot', None):
                run['runtime_queue_seconds'] = client.slot.wait_seconds
            run.update(usage=client.usage,model_calls=run.get('model_calls',
                None if run.get('input_mode')=='complete_small_kb' else len(list(folder.glob('round-metrics-*.json')))))
            with measure('runtime_shutdown'):
                client.close()
        run['read_calls']=reader.calls
        if hasattr(reader,'preparation'):
            run['preparation']=reader.preparation
        run.update(elapsed_seconds=time.monotonic()-started,phase_seconds=phases,
                   timing_scope='lookup function entry through runtime shutdown; excludes interpreter startup and final receipt write')
        write_json(folder/'result.json',run)
    return {**run,'packet':packet}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',required=True)
    parser.add_argument('--request',required=True,help='UTF-8 JSON with prompt and optional role/text context')
    parser.add_argument('--timeout',type=int)
    args = parser.parse_args()
    try:
        request = json.loads(Path(args.request).read_text(encoding='utf-8-sig'))
        result = lookup(args.root,request,args.timeout)
        print(result['packet'])
        print('\nEvidence and timing: '+result['output'])
        return 0
    except Exception as exc:
        print('KB lookup failed (no result delivered): '+str(exc),file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
