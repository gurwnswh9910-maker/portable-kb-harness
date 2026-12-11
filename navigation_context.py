"""Query-independent source outlines and paginated fallback search for opt-in retrieval."""
import hashlib
import json
import re
import time
from pathlib import Path

from bulk_context import snapshot
from portable_context import KBReader

VERSION = 1
ARCHIVE_DIR = '99_과거'


def is_archived(path):
    return ('/' + ARCHIVE_DIR + '/') in ('/' + str(path).replace('\\', '/'))


def outline(doc):
    headings, links, intro = [], [], []
    fence = False
    frontmatter = doc['text'].startswith('---\n')
    for number, line in enumerate(doc['text'].splitlines(), 1):
        if frontmatter:
            if number > 1 and line == '---':
                frontmatter = False
            continue
        if line.lstrip().startswith(('```', '~~~')):
            fence = not fence
            continue
        if fence:
            continue
        match = re.match(r'^(#{1,6})\s+(.+)', line)
        if match:
            headings.append({'line':number,'title':match[2]})
        elif line.strip() and sum(map(len,intro)) < 300:
            intro.append(line.strip())
        links.extend(re.findall(r'\[[^\]]*\]\(([^)]+)\)', line))
    return {'path':doc['path'],'sha256':doc['sha256'],
            'title':headings[0]['title'] if headings else Path(doc['path']).name,
            'intro_extract':' '.join(intro)[:300], 'headings':headings,
            'links':list(dict.fromkeys(links)), 'total_lines':doc['end_line']}


class NavigationReader(KBReader):
    def prepare(self, entrypoints=(), cache_path=None, cancel=None, max_chars=350_000):
        started = time.monotonic()
        bundle = snapshot(self,cancel=cancel)
        identity = hashlib.sha256(json.dumps([str(self.root),*[str(r) for r in self.roots]]).encode()).hexdigest()
        cache = {}
        if cache_path:
            try:
                saved = json.loads(Path(cache_path).read_text(encoding='utf-8'))
                if saved.get('version') == VERSION and saved.get('identity') == identity:
                    cache = saved['documents']
            except (OSError, ValueError, KeyError, TypeError):
                pass
        self.documents = bundle['documents']
        self.outlines = []
        archived_99 = 0
        hits = 0
        for doc in self.documents:
            if cancel:
                cancel()
            if is_archived(doc['path']):
                archived_99 += 1
                continue
            cached = cache.get(doc['path'],{})
            if cached.get('sha256') == doc['sha256'] and isinstance(cached.get('headings'),list):
                item = cached
                hits += 1
            else:
                item = outline(doc)
            self.outlines.append(item)
        if cache_path:
            from kb_hooks import write_json
            write_json(Path(cache_path),{'version':VERSION,'identity':identity,
                       'documents':{x['path']:x for x in self.outlines}})
        entry_set = {self.path(v).relative_to(self.root).as_posix() for v in entrypoints}
        entries = [d for d in self.documents if d['path'] in entry_set]
        payload = {'documents':self.outlines,'entrypoints':entries,'excluded':bundle['excluded'],
                   'archived_99': archived_99,
                   'coverage':bundle['coverage'], 'outline_is_evidence':False,
                   'navigation_next_offset':None}
        if len(json.dumps(payload,ensure_ascii=False)) > max_chars:
            # Retain a page and explicitly expose the continuation; never lexical prefilter.
            payload['documents'] = []
            for card in self.outlines:
                payload['documents'].append(card)
                if len(json.dumps(payload,ensure_ascii=False)) > max_chars:
                    payload['documents'].pop()
                    break
            if not payload['documents']:
                raise ValueError('One navigation card/entrypoint exceeds input budget')
            payload['navigation_next_offset'] = len(payload['documents'])
        self.reads.extend(entries)  # Only entrypoint bodies, not outline extracts, can prove a quote.
        self.preparation = {'seconds':time.monotonic()-started,'documents':len(self.outlines),
            'cached_outlines':hits,'source_bytes':bundle['source_bytes'],
            'navigation_chars':len(json.dumps(payload,ensure_ascii=False)),
            'excluded':bundle['excluded'], 'archived_99': archived_99}
        return payload

    def execute(self, args):
        if args.get('operation') not in {'navigation','search'}:
            return super().execute(args)
        self.calls += 1
        if self.calls > self.max_calls:
            raise ValueError('KB read call budget exhausted')
        offset = max(0,int(args.get('offset',0)))
        if args['operation'] == 'navigation':
            page = self.outlines[offset:offset+20]
            return {'documents':page,'next_offset':offset+len(page) if offset+len(page)<len(self.outlines) else None,
                    'total':len(self.outlines),'outline_is_evidence':False}
        path = self.path(args['path'])
        query = args.get('query','').casefold()
        if not query:
            raise ValueError('A search query is required')
        # Archived (superseded) notes are searched only when the caller targets 99_과거 itself
        # or asks for them explicitly; a default body search returns current notes only.
        include_archived = bool(args.get('include_archived')) or is_archived(path.relative_to(self.root).as_posix() + '/')
        hits=[];skipped_archived=0
        for doc in self.documents:
            candidate=self.path(doc['path'])
            if candidate!=path and not candidate.is_relative_to(path):
                continue
            if not include_archived and is_archived(doc['path']):
                skipped_archived+=1
                continue
            for number,line in enumerate(doc['text'].splitlines(),1):
                if query in line.casefold():
                    hits.append({'path':doc['path'],'sha256':doc['sha256'],
                                 'start_line':number,'end_line':number,'text':line[:4000]})
        page=hits[offset:offset+60]
        self.reads.extend(page)
        return {'matches':page,'next_offset':offset+len(page) if offset+len(page)<len(hits) else None,
                'total_matches':len(hits),'archived_documents_skipped':skipped_archived,
                'coverage':'Prepared source snapshot, all lines of supported current files; '
                'current source hashes must still validate. Exclusions are in initial navigation. '
                + ('99_과거 (archived) notes were skipped; search with path under 99_과거 '
                   'only to trace why a rule changed.' if skipped_archived else '')}


def instructions():
    return ('Use the latest request and supplied navigation to choose useful evidence semantically. '
            'Navigation is an aid, not an access allowlist or verified evidence. No keyword prefilter '
            'has chosen the documents. Read all independently useful sections together in the first '
            'batch; do not reread supplied entrypoints or request a plan-only preparation round. '
            'Read surrounding context when needed. Check human corrections and conflicts, and '
            'distinguish historical implementation from current operation. If the initial conversation '
            'does not resolve the target, request more conversation views. Additional inspection is '
            'allowed for missing evidence, conflicts or ambiguity; two model turns are a goal, not '
            'a forced stop. Finish with short exact quotes, source paths and applicability in Korean. '
            'Quotes must be verbatim contiguous source substrings: preserve internal newlines, '
            'indentation and Markdown exactly. Never join wrapped lines or rewrite a quote. '
            'Independently decide memory and pending changes using only supplied IDs/hunks. '
            'If decision=abstain then passages MUST be []; explain missing context only in reason. '
            'If change_decision=abstain then changes MUST be []. Disabled axes must abstain. '
            'Do not solve the product task or edit documents.')
