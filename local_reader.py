"""Bounded, non-executing local reads for the maintenance reviewer."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
from scope_guard import check
from project_boundary import check_member

MAX_TOTAL_BYTES = 64_000_000  # Includes raw transcript scans and local text reads.
LINE_SLICE_CHARS = 120_000  # Character page for one over-long line.


TOOL = {'type': 'function', 'name': 'kb_local_read',
        'description': 'Read local project text; list or search. read accepts start_char to continue a single line longer than 120k characters (follow next_start_char). conversation defaults to the captured turn, supports query, and returns next_page start_line/start_char cursors. max_lines caps messages in conversation. No shell, writes, network, or .history access.',
        'inputSchema': {'type': 'object', 'properties': {
            'operation': {'type': 'string', 'enum': ['read', 'list', 'search', 'conversation']},
            'path': {'type': 'string'}, 'start_line': {'type': 'integer'},
            'max_lines': {'type': 'integer'}, 'start_char': {'type': 'integer'}, 'query': {'type': 'string'}},
            'required': ['operation', 'path'], 'additionalProperties': False}}


class LocalReader:
    def __init__(self, root):
        check(str(root))
        self.root = Path(root).absolute()
        self.reads = []
        self.bytes_read = 0
        self.transcripts = {}
        self.transcript_bytes_read = 0
        self.conversation_cache = {}

    def register_batch(self, batch, session, turn):
        for row in batch:
            value = row.get('transcript')
            if value:
                check(str(value))
                self.transcripts[str(Path(value).absolute())] = (row.get('session', session), row.get('turn', turn))

    def conversation(self, value):
        p = Path(value)
        if not p.is_absolute():
            p = self.root / p
        check(str(p))
        p = p.absolute()
        if str(p) not in self.transcripts or '.history' in [x.casefold() for x in p.parts]:
            raise ValueError('Only captured batch transcript paths may be read as conversation')
        session, target = self.transcripts[str(p)]
        key=(str(p),session,target)
        if key in self.conversation_cache:return self.conversation_cache[key]
        from transcript_reader import read_conversation, MAX_SCAN_BYTES
        def charge(size):self.transcript_bytes_read+=size
        result=read_conversation(p,session,target,MAX_SCAN_BYTES-self.transcript_bytes_read,on_bytes=charge)
        result['path']=str(p)
        selected=result['messages'];text=json.dumps(selected,ensure_ascii=False)
        cost=len(text.encode('utf-8'))
        if self.bytes_read+cost>MAX_TOTAL_BYTES:raise ValueError('Review read budget exceeded')
        self.bytes_read+=cost
        self.conversation_cache[key]=result
        return result

    def conversation_page(self, value, start_line=None, max_lines=8, start_char=0, query=''):
        snapshot=self.conversation(value);entries=snapshot['messages']
        if start_line is None:
            start_line=1 if query else next((x['line'] for x in entries if x['turn']==snapshot['through_turn']),1)
        if type(start_line) is not int or type(start_char) is not int or start_line<1 or start_char<0:
            raise ValueError('Invalid conversation page cursor')
        rows=[x for x in entries if x['line']>=start_line and (not query or query.casefold() in x['text'].casefold())]
        page=[];remaining=4000;cursor=None
        for entry in rows:
            offset=start_char if entry['line']==start_line else 0
            if offset>len(entry['text']):raise ValueError('Conversation character cursor exceeds source message')
            if len(page)>=max(1,min(20,int(max_lines))) or remaining==0:
                cursor={'start_line':entry['line'],'start_char':offset};break
            part=entry['text'][offset:offset+remaining];end=offset+len(part)
            page.append({**entry,'text':part,'start_char':offset,'end_char':end,'message_characters':len(entry['text'])})
            remaining-=len(part)
            if end<len(entry['text']):
                cursor={'start_line':entry['line'],'start_char':end};break
        result={k:v for k,v in snapshot.items() if k not in ('messages','truncated')}
        result.update(messages=page,next_page=cursor,history_truncated=snapshot['truncated'],
            earlier_start_line=entries[0]['line'] if entries and entries[0]['line']<start_line else None,
            coverage='Only this page was served. Continue with next_page; use query or start_line=1 for relevant earlier retained context. Older history truncation alone does not make a fully read current turn incomplete.')
        self.reads.append({'path':result['path'],'source_path':result['source_path'],'sha256':result['sha256'],
            'hash_scope':result['hash_scope'],'kind':'conversation','start_line':page[0]['line'] if page else 0,
            'end_line':page[-1]['line'] if page else 0,'text':json.dumps(page,ensure_ascii=False),
            'truncated':cursor is not None or snapshot['truncated']})
        return result

    def path(self, value):
        p = Path(value)
        if not p.is_absolute():
            p = self.root / p
        check(str(p))
        p = p.absolute()
        check_member(self.root, p)
        if not p.is_relative_to(self.root):
            raise ValueError('Only the current project may be read')
        if any(v.casefold() in {'.history', '.git'} for v in p.parts):
            raise ValueError('Excluded path')
        if p.name.casefold().startswith('.env') or p.suffix.casefold() in {'.pem', '.key', '.pfx', '.p12'}:
            raise ValueError('Secret file excluded')
        return p

    def read(self, p, start=1, count=250, start_char=0):
        if p.stat().st_size > 4_000_000:
            raise ValueError('File exceeds 4 MB read limit')
        if self.bytes_read + p.stat().st_size > MAX_TOTAL_BYTES:
            raise ValueError('Review read budget exceeded')
        raw = p.read_bytes()
        self.bytes_read += len(raw)
        if self.bytes_read > MAX_TOTAL_BYTES:
            raise ValueError('Review read budget exceeded')
        text = raw.decode('utf-8-sig')
        lines = text.splitlines()
        start = max(1, int(start))
        count = max(1, min(1000, int(count)))
        selected = lines[start-1:start-1+count]
        start_char = max(0, int(start_char or 0))
        if selected and (start_char or len(selected[0]) > LINE_SLICE_CHARS):
            # One over-long line (e.g. a minified JSON job input): page it by characters.
            line = selected[0]
            part = line[start_char:start_char + LINE_SLICE_CHARS]
            end_char = start_char + len(part)
            item = {'path': p.relative_to(self.root).as_posix(),
                    'sha256': hashlib.sha256(raw).hexdigest(), 'start_line': start,
                    'end_line': start, 'total_lines': len(lines),
                    'start_char': start_char, 'end_char': end_char, 'line_characters': len(line),
                    'next_start_char': end_char if end_char < len(line) else None,
                    'text': part}
            self.reads.append({k: v for k, v in item.items() if k != 'next_start_char'})
            return item
        total_chars = sum(map(len, selected))
        if total_chars > 160_000:
            raise ValueError(
                f'Selected text exceeds 160k characters (lines {start}-{start+len(selected)-1}, '
                f'chars={total_chars}, total_lines={len(lines)}); request fewer lines'
            )
        item = {'path': p.relative_to(self.root).as_posix(),
                'sha256': hashlib.sha256(raw).hexdigest(), 'start_line': start,
                'end_line': start + len(selected)-1, 'total_lines': len(lines),
                'text': '\n'.join(selected)}
        self.reads.append(dict(item))
        return item

    def read_bounded(self, p, start=1, max_lines=1000, max_chars=120_000):
        if p.stat().st_size > 4_000_000:
            raise ValueError('File exceeds 4 MB read limit')
        if self.bytes_read + p.stat().st_size > MAX_TOTAL_BYTES:
            raise ValueError('Review read budget exceeded')
        raw = p.read_bytes()
        self.bytes_read += len(raw)
        if self.bytes_read > MAX_TOTAL_BYTES:
            raise ValueError('Review read budget exceeded')
        text = raw.decode('utf-8-sig')
        lines = text.splitlines()
        start = max(1, int(start))
        max_lines = max(1, min(1000, int(max_lines)))
        window = lines[start-1:start-1+max_lines]
        selected, total, line_truncated = [], 0, False
        for line in window:
            extra = len(line) + (1 if selected else 0)
            if selected and total + extra > max_chars:
                break
            if not selected and len(line) > max_chars:
                selected.append(line[:max_chars])
                line_truncated = True
                break
            selected.append(line)
            total += extra
        item = {'path': p.relative_to(self.root).as_posix(),
                'sha256': hashlib.sha256(raw).hexdigest(), 'start_line': start,
                'end_line': start + len(selected) - 1 if selected else start - 1,
                'total_lines': len(lines),
                'line_truncated': line_truncated,
                'text': '\n'.join(selected)}
        self.reads.append({k: v for k, v in item.items() if k != 'line_truncated'})
        return item

    def execute(self, args):
        op = args['operation']
        if op == 'conversation':
            return self.conversation_page(args['path'],args.get('start_line'),args.get('max_lines',8),args.get('start_char',0),args.get('query',''))
        p = self.path(args['path'])
        if op == 'read':
            return self.read(p, args.get('start_line', 1), args.get('max_lines', 250), args.get('start_char', 0))
        if op == 'list':
            result = []
            for child in sorted(p.iterdir(), key=lambda x: x.name):
                try:
                    self.path(str(child))
                except ValueError:
                    continue
                result.append({'path': child.relative_to(self.root).as_posix(), 'directory': child.is_dir()})
                if len(result) >= 500:
                    break
            return {'entries': result, 'limit': 500}
        if op == 'search':
            query = args.get('query', '')
            if not query:
                raise ValueError('A literal search query is required')
            matches, checked, skipped = [], 0, []
            incomplete = False
            candidates = [p] if p.is_file() else self.walk(p)
            for candidate in candidates:
                if candidate.suffix.casefold() not in {'.md', '.txt', '.json', '.py', '.toml', '.yaml', '.yml'}:
                    continue
                checked += 1
                if checked > 400:
                    break
                try:
                    item = self.read(self.path(str(candidate)), 1, 1000)
                except (OSError, ValueError, UnicodeError) as exc:
                    incomplete = True
                    if len(skipped) < 10:
                        skipped.append({'path': str(candidate), 'reason': str(exc)[:160]})
                    if 'read budget exceeded' in str(exc):
                        break
                    continue
                # Only search matches are served to the model; do not certify the
                # full locally scanned file as model-read evidence.
                self.reads.pop()
                incomplete = incomplete or item['total_lines'] > 1000
                for n, line in enumerate(item['text'].splitlines(), 1):
                    if query.casefold() in line.casefold():
                        found = {'path': item['path'], 'sha256': item['sha256'], 'line': n, 'text': line[:4000]}
                        matches.append(found)
                        self.reads.append({**found, 'start_line': n, 'end_line': n, 'kind': 'search'})
                        if len(matches) >= 60:
                            return {'matches': matches, 'truncated': True, 'incomplete': True,
                                    'skipped': skipped, 'note': 'Partial search; absence is not established.'}
            incomplete = incomplete or checked > 400
            return {'matches': matches, 'truncated': incomplete, 'incomplete': incomplete,
                    'skipped': skipped, 'searched_first_lines_per_file': 1000,
                    'note': 'No matches means not found within the inspected scope, not proof of absence.'}
        raise ValueError('Unsupported read operation')

    def walk(self, folder):
        for current, dirs, files in os.walk(folder, followlinks=False):
            safe = []
            for name in dirs:
                try:
                    self.path(str(Path(current)/name))
                    safe.append(name)
                except ValueError:
                    pass
            dirs[:] = sorted(safe)
            for name in sorted(files):
                yield Path(current)/name

    def response(self, params):
        try:
            if params.get('tool') != TOOL['name']:
                raise ValueError('Unknown maintenance tool')
            args = params['arguments']
            if isinstance(args, str):
                args = json.loads(args)
            result = self.execute(args)
            success = True
        except Exception as exc:
            result, success = {'error': str(exc)}, False
        return {'success': success, 'contentItems': [{'type': 'inputText', 'text': json.dumps(result, ensure_ascii=False)}]}
