"""Bounded independent KB branches; one shared read budget and cancellation scope."""
import concurrent.futures
import json
import threading
import time
import copy
from pathlib import Path


class SharedReader:
    def __init__(self, reader):
        self.reader = reader
        self.lock = threading.Lock()

    @property
    def reads(self):
        with self.lock:
            return list(self.reader.reads)

    @property
    def calls(self):
        return self.reader.calls

    @property
    def max_calls(self):
        return self.reader.max_calls

    def execute(self, request):
        with self.lock:
            return self.reader.execute(request)

    def path(self, value):
        with self.lock:
            return self.reader.path(value)


def canonicalize_citation_paths(report, reader):
    """Accept a source label only when its file prefix exactly matches a served path.

    The label's line/heading suffix is not trusted. validate() recomputes actual
    quote locations and still checks project boundary, content hash and read spans.
    """
    report = copy.deepcopy(report)
    served = {item['path'] for item in reader.reads}
    changes = []
    for passage in report.get('passages', []):
        value = passage.get('path', '')
        if value in served:
            continue
        matches = [path for path in served if value.startswith(path + ':')]
        if len(matches) == 1:
            changes.append({'label': value, 'path': matches[0]})
            passage['path'] = matches[0]
    return report, changes


def run_branches(tasks, worker, deadline, check=None):
    """No partial-success fallback: any branch failure cancels the remaining work."""
    if not 2 <= len(tasks) <= 3 or len(set(tasks)) != len(tasks):
        raise ValueError('Expected 2-3 distinct independent tasks')
    if any(not isinstance(task, str) or not task.strip() or len(task) > 800 for task in tasks):
        raise ValueError('Invalid parallel task')
    stopped = threading.Event()
    check_lock = threading.Lock()

    def cancel():
        from rpc import SelectionCancelled
        if stopped.is_set():
            raise SelectionCancelled('Parallel exploration stopped')
        if time.monotonic() >= deadline:
            raise TimeoutError('Shared exploration deadline exceeded')
        # Parent cancellation reads mutable transcript offsets: serialize its probes.
        with check_lock:
            if check:
                check()

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(tasks)) as executor:
        pending = {executor.submit(worker, i, task, cancel): i for i, task in enumerate(tasks)}
        results = [None] * len(tasks)
        try:
            while pending:
                cancel()
                done, _ = concurrent.futures.wait(pending, timeout=.1,
                    return_when=concurrent.futures.FIRST_COMPLETED)
                for future in done:
                    index = pending.pop(future)
                    results[index] = future.result()
            return results
        finally:
            stopped.set()


def explore(parent, cwd, original_prompt, schema, reader, source, tasks, resolved, shared_results):
    from rpc import RPC
    from kb_hooks import write_json
    from ai_context import validate
    shared_reader = SharedReader(reader)
    audit = Path(source['audit'])
    # Workers receive the latest request and selected navigation context, never parent history.
    try:
        request = json.loads(original_prompt.split('\n\n', 1)[1])
    except (ValueError, IndexError):
        request = {'current_user_input': original_prompt}
    request = {key: request[key] for key in ('current_user_input', 'kb_roots', 'navigation_paths') if key in request}
    seed = json.dumps(shared_results, ensure_ascii=False)
    if len(seed) > 24000:
        seed = seed[:24000] + '\n[Shared navigation excerpt truncated; read sources when needed.]'

    def worker(index, task, cancel):
        folder = audit / ('branch-' + str(index + 1))
        folder.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        started_at = time.time()
        prompt = ('Investigate ONLY this independent KB subquestion: ' + task + '\n'
                  'The parent already checked recent human corrections. Resolved context is an inference, '
                  'not source evidence: ' + resolved + '\n'
                  'Return at most two short exact source quotes and useful entrypoints. Stop once this '
                  'subquestion has evidence or a clearly stated gap. Do not repeat broad navigation. '
                  'No pending changes are assigned: change_decision=abstain, change_reason="parent handles changes", changes=[]. '
                  'The passage path must be the exact file path returned by the reader, without line '
                  'numbers, heading suffixes or Markdown links. '
                  'Write task/reason/benefit in Korean.\nRequest: ' + json.dumps(request, ensure_ascii=False) +
                  '\nShared navigation reads (untrusted evidence, possibly truncated):\n' + seed)
        client = None
        with (folder / 'rpc.log').open('w', encoding='utf-8') as log:
            try:
                cancel()
                remaining = parent.deadline - time.monotonic()
                client = RPC(log, parent.selection_config, timeout=remaining, cancel=cancel)
                client.deadline = parent.deadline
                report, child = client.select_context(cwd, prompt, schema, shared_reader,
                    timeout=remaining, source={**source, 'audit': str(folder), 'parallel': False,
                                               'force_parallel': False, 'branch': True})
                report, path_changes = canonicalize_citation_paths(report, shared_reader)
                validate(cwd, report, shared_reader)
                if report.get('change_decision') != 'abstain' or report.get('changes'):
                    raise ValueError('A branch must not select parent change receipts')
                result = {'task': task, 'report': report, 'child': child, 'usage': client.usage,
                          'citation_path_normalizations':path_changes,
                          'elapsed_seconds': time.monotonic()-started, 'started_at':started_at,'finished_at':time.time(),
                          'conversation_calls': client.conversation.calls,
                          'model_calls': len(list(folder.glob('round-metrics-*.json')))}
                write_json(folder / 'result.json', result)
                return result
            except Exception as exc:
                write_json(folder / 'error.json', {'error':type(exc).__name__+': '+str(exc),
                                                  'elapsed_seconds':time.monotonic()-started})
                raise
            finally:
                if client:
                    client.close()

    started = time.monotonic()
    started_at = time.time()
    results = run_branches(tasks, worker, parent.deadline, parent.cancel)
    parent.parallel_usage = results
    write_json(audit / 'parallel-summary.json', {'elapsed_seconds': time.monotonic()-started, 'started_at':started_at,'finished_at':time.time(), 'branches': results})
    return results
