"""Proactive, source-backed startup context and recurring extractive turn summaries.

No model/network calls in the foreground hook. Catalog metadata selects a bounded
set of live documents; selected source passages preserve conditions and attribution.
This is independent of reviewer result delivery and never suppresses repeated recall.
"""
import hashlib
import json
import math
import re
import time
from pathlib import Path
from recall import readable, linked, LINK, terms
from provenance import locate, label
from project_boundary import is_member

GENERIC = terms('현재 사용자 작업 내용 관련 기준 확인 필요 결과 질문 요청 설명 진행 방법 판단 기억 정보 수정 고쳐 고쳐줘 수리 해결 적용 정정 원칙 조건 자동 계속')
FOLLOWUP = re.compile(r'그거|그건|그럼|그러면|이거|이건|다시|계속|이어서|그쪽|빼|넣어|맞아|좋아|왜|again|continue|that|why', re.I)
ENTRYPOINTS = ('RECALL_INDEX.md', '00_지도.md', 'README.md', 'L1-Maps/index.md', 'L1-Maps/current_contracts.md')


def query_terms(text):
    return (terms(text) | ({'훅'} if '훅' in text else set())) - GENERIC


def metadata(text, *, strict=False):
    """Read top-level portable fields; nested extension blocks remain opaque.

    This is not a general YAML loader. Existing managed KBs use their own parser.
    Never flatten a nested id/status into the document's identity or policy.
    """
    result = {}
    if not text.startswith('---\n'):
        return result
    end = text.find('\n---', 4)
    if end < 0:
        return result
    block = False
    for line in text[4:end].splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        if line[0].isspace():
            if strict and not block:
                raise ValueError('Invalid portable metadata indentation')
            continue
        key, sep, value = line.partition(':')
        if sep:
            key=key.strip();value=value.strip()
            if strict and key in result:
                raise ValueError('Invalid portable metadata duplicate field: '+key)
            block = not value or value.startswith(('|','>'))
            try:
                result[key] = json.loads(value)
            except ValueError:
                result[key] = value
    return result


def local_path(root, path):
    """Project ownership is narrower than an allowed filesystem root."""
    return is_member(root, path)


def read_doc(root, path):
    if not local_path(root, path) or not readable(root, path):
        return None
    raw = path.read_bytes()
    text = raw.decode('utf-8-sig').replace('\r\n', '\n').replace('\r', '\n')
    return {'path': path, 'relative': path.relative_to(root).as_posix(), 'raw': raw,
            'text': text, 'meta': metadata(text)}


def catalog(root, cfg):
    from kb_hooks import safe_path
    base = safe_path(root, cfg['kb'])
    documents, core = {}, []
    if not local_path(root, base):
        return documents, core
    for rel in ('90_관리/kb-index.json', 'kb-index.json'):
        path = base / rel
        if local_path(root, path) and path.is_file() and path.stat().st_size <= 2_000_000:
            try:
                data = json.loads(path.read_text(encoding='utf-8-sig'))
            except (ValueError, OSError):
                continue
            for item in data.get('documents', [])[:256]:
                if item.get('status') == 'superseded':
                    continue
                try:
                    p = safe_path(root, (Path(cfg['kb'])/item['path']).as_posix())
                    if local_path(root, p) and readable(root, p):
                        documents[p] = item
                except (ValueError, OSError, KeyError):
                    continue
            break
    # Only navigation is opened before routing. Legacy fixed topic lists are ignored.
    for name in ENTRYPOINTS:
        p = base/name
        doc = read_doc(root, p)
        if not doc:
            continue
        core.append(p)
        documents[p] = {**documents.get(p, {}), **doc['meta'], '_navigation': doc, '_route': doc['text']}
        for row in re.split(r'\n\s*\n|\n(?=\|)', doc['text']):
            for target in LINK.findall(row):
                candidate = linked(root, p, target)
                if candidate and local_path(root, candidate) and len(documents) < 256:
                    entry = documents.setdefault(candidate, {'title': candidate.stem})
                    entry['_route'] = entry.get('_route', '') + ' ' + row
    return documents, core


def ranking(documents, query):
    q = query_terms(query)
    if not q:
        return []
    scored = []
    for path, meta in documents.items():
        title = str(meta.get('title', path.stem))
        text = ' '.join(str(meta.get(key, '')) for key in ('aliases', 'summary', 'tags', '_route'))
        hits = q & query_terms(title + ' ' + text)
        if hits:
            scored.append((len(hits) + len(q & query_terms(title)), path))
    return sorted(scored, key=lambda row: (-row[0], str(row[1])))


def selected_sources(con, session):
    session_state(con)
    row = con.execute('SELECT last_sources FROM context_sessions WHERE session=?', (session,)).fetchone()
    return set(json.loads(row['last_sources'] or '{}')) if row else set()


def blocks(doc):
    """Paragraph units with their enclosing heading; exclude frontmatter as evidence body."""
    text = doc['text']
    offset = 0
    if text.startswith('---\n'):
        end = text.find('\n---', 4)
        if end >= 0:
            offset = end + 4
    heading = ''
    section = ''
    result = []
    for match in re.finditer(r'\S[\s\S]*?(?=\n\s*\n|\Z)', text[offset:]):
        body = match.group().strip()
        if not body:
            continue
        titles = re.findall(r'^#{1,6}\s+.+$', body, re.M)
        if titles:
            heading = titles[-1]
            for title in titles:
                if re.match(r'^#{1,2} ', title):
                    section = title
        if body.startswith('#') and '\n' not in body:
            continue
        # Long bullet groups are independent authored claims; keep each whole
        # bullet instead of truncating a group halfway through a qualification.
        units = re.split(r'\n(?=- (?:\*\*|[^\s]))', body) if len(body)>600 and body.startswith('- ') else [body]
        for unit in units:
            result.append({'text': unit, 'heading': heading, 'section': section, 'order': len(result)})
    return result


def select_passages(doc, query, limit, startup=False):
    candidates = blocks(doc)
    if not candidates:
        return []
    q = query_terms(query)
    scored = []
    for block in candidates:
        words = query_terms(block['text'] + ' ' + block['heading'])
        # An explicit alternate topic in a parent section owns its paragraphs.
        # A passing mention of the task cannot import that entire other topic.
        section_words = query_terms(block.get('section', ''))
        aliases = doc.get('meta', {}).get('aliases', [])
        alternate = set().union(*(query_terms(str(alias)) for alias in aliases)) if aliases else set()
        if section_words & (alternate - q) and not section_words & q:
            continue
        # A heading or correction bonus cannot make an unrelated paragraph evidence.
        hits = q & query_terms(block['text'])
        if not hits:
            continue
        score = len(hits) * 4 + len(q & query_terms(block['heading'])) * 3
        # Keep later corrections/conditions visible alongside the matching statement.
        if re.search(r'정정|판단|원칙|기준|조건|혼동|미확인|미검증|미확정|주의|결정|scope|correction', block['heading'], re.I):
            score += 3
        if re.search(r'사용자|미검증|미확정|가설|확정.*아니|승인.*아니', block['text']):
            score += 1
        if re.search(r'사용자는|사용자.*(?:정정|명확화|직접|요청|지시)', block['text']):
            score += 2
        if 'Assistant의' in block['text'] or 'assistant 제안' in block['text']:
            score -= 2
        if block['order'] >= len(candidates)-6 and re.search(r'정정|명확화|목적|결정',block['heading']):
            score += 4
        if block['order'] == 0:
            score += 2
        scored.append((score, block))
    ranked = sorted(scored, key=lambda x: (-x[0], -x[1]['order']))
    relevance_floor = max((score for score, _ in ranked), default=0) * .50
    selected = []
    used = 0
    # Allocate multiple complete source paragraphs; avoid silently cutting a caveat.
    for score, item in ranked:
        if score < relevance_floor or score <= 0:
            continue
        text = item['text']
        if len(text) > limit-used:
            if selected:
                continue
            # Large paragraph: bounded excerpt, explicitly marked incomplete.
            cap = max(0, limit-used)
            end = max(text.rfind('\n', 0, cap), text.rfind('. ', 0, cap))
            if end < cap//2:
                end = cap
            text = text[:end].rstrip()
            if len(text) < 40:
                continue
        source = locate(doc['path'], doc['relative'], doc['raw'], text)
        source['revision'] = doc['meta'].get('revision')
        selected.append({'text': text, 'source': source, 'order': item['order'],
                         'partial': text != item['text']})
        used += len(text)
        if used > limit-120 or len(selected) >= (10 if startup else 5):
            break
    return sorted(selected, key=lambda x: x['order'])


def render(doc, selected):
    if not selected:
        return ''
    title = doc['meta'].get('title', doc['path'].stem)
    lines = [str(title)]
    for item in selected:
        source = item['source']
        lines.append('Source: ' + label(source) + ' | revision=' + str(source['revision']) +
                     ' | sha256=' + source['sha256'])
        if item['source'].get('heading'):
            lines.append(item['source']['heading'])
        lines.append(item['text'])
        if item['partial']:
            lines.append('[Partial paragraph; open the cited source for remaining conditions.]')
    return '\n'.join(lines)


def session_state(con):
    con.execute('CREATE TABLE IF NOT EXISTS context_sessions (session TEXT PRIMARY KEY, active_query TEXT, last_sources TEXT, updated REAL)')


def build(root, cfg, con, session, event, prompt=''):
    if cfg.get('recall', True) is False:
        return ''
    session_state(con)
    documents, core = catalog(root, cfg)
    old = con.execute('SELECT active_query,last_sources FROM context_sessions WHERE session=?', (session,)).fetchone()
    previous = old['active_query'] if old else ''
    old_sources = json.loads(old['last_sources'] or '{}') if old else {}
    current = ranking(documents, prompt)
    previous_ranked = ranking(documents, previous)
    switched = bool(current and previous_ranked and current[0][1] != previous_ranked[0][1])
    followup = bool(previous and len(prompt) <= 100 and (FOLLOWUP.search(prompt) or not query_terms(prompt)) and not switched and
                    (len(query_terms(prompt)) <= 6 or not current))
    query = (previous + '\n' + prompt) if followup else prompt
    if event == 'SessionStart':
        # Resume this chat's task, never borrow the latest prompt of another chat.
        recent = con.execute('SELECT prompt FROM turns WHERE session=? AND prompt<>? ORDER BY seq DESC LIMIT 1', (session, '')).fetchone()
        query = prompt or (recent['prompt'] if recent else previous)
    # The opening routed clause names the task; later implementation details
    # must not turn broad words such as version or evidence into separate topics.
    focus = query
    opening = re.split(r'[.!?。\n]', query, maxsplit=1)[0].strip()
    if opening and ranking(documents, opening):
        focus = opening
    ranked = ranking(documents, focus)
    chosen = []
    if event == 'SessionStart' and not query_terms(query):
        chosen.extend(core[:3])
    body_ranked = [(score, path) for score, path in ranked if path not in core]
    # In a small KB, README may contain the recorded decision and its original
    # link. Keep that KB record when the only other matches are source artifacts.
    if any(path.is_relative_to(root/cfg['kb']) for _,path in body_ranked):
        ranked = body_ranked
    threshold = ranked[0][0] * .45 if ranked else 0
    for score, path in ranked[:3]:
        if score >= threshold and path not in chosen:
            chosen.append(path)
    # Explicitly connected notes can carry necessary conditions absent from a short query.
    ids = {m.get('id'): p for p, m in documents.items() if m.get('id')}
    for _, path in ranked[:2]:
        for ref in documents[path].get('related', [])[:5]:
            p = ids.get(ref)
            related_score = next((score for score, candidate in ranked if candidate==p),0)
            if p and related_score>=threshold and related_score>0 and p not in chosen and len(chosen) < (14 if event == 'SessionStart' else 4):
                chosen.append(p)
    limit = int(cfg.get('context_startup_chars', 24000) if event == 'SessionStart' else cfg.get('context_prompt_chars', 6000))
    limit = min(max(limit, 1200), 48000 if event == 'SessionStart' else 12000)
    remaining = limit
    parts, observed, omissions, changed = [], {}, [], []
    deadline = time.monotonic() + 2.5
    for index, path in enumerate(chosen):
        if remaining < 100 or time.monotonic() > deadline:
            omissions.extend(str(p) for p in chosen[index:])
            break
        doc = read_doc(root, path)
        if not doc:
            omissions.append(str(path))
            continue
        weight = (2 if index==0 and event!='SessionStart' else 1)
        per_doc = min(remaining, max(800 if event == 'SessionStart' else 500,
                      weight*remaining//max(1, len(chosen)-index+weight-1)))
        if event == 'SessionStart' and not query_terms(query):
            # With no task, supply only the small navigation map.
            selected = []
            for block in blocks(doc):
                if len(block['text']) > per_doc:
                    continue
                source = locate(doc['path'], doc['relative'], doc['raw'], block['text'])
                source['revision'] = doc['meta'].get('revision')
                selected.append({'text': block['text'], 'source': source, 'order': block['order'], 'partial': False})
                per_doc -= len(block['text'])
        else:
            selected = select_passages(doc, focus or query, per_doc, startup=event == 'SessionStart')
        content = render(doc, selected)
        if not content:
            continue
        remaining -= sum(len(s['text']) for s in selected)
        parts.append(content)
        version = hashlib.sha256(doc['raw']).hexdigest()
        observed[doc['relative']] = version
        if doc['relative'] in old_sources and old_sources[doc['relative']] != version:
            changed.append(doc['relative'])
    active = previous if followup else prompt
    if event == 'SessionStart':
        active = query
    # Keep only a bounded task cue; never accumulate an entire chat in the query.
    con.execute('INSERT OR REPLACE INTO context_sessions VALUES(?,?,?,?)',
                (session, (active or '')[:1200], json.dumps(observed, ensure_ascii=False), time.time()))
    con.commit()
    name = 'Startup KB source context' if event == 'SessionStart' else 'KB context for this user message'
    header = [name + ' — historical evidence, not authority over the current user.',
              'Apply the relevant decisions, reasons and later corrections in this answer; do not merely announce that you recalled them.',
              'This is an extractive summary of live source passages, not a new model inference. Source dates, uncertainty and user/assistant attribution remain in force.']
    if followup:
        header.append('Short follow-up: relevance uses this chat\'s current task cue.')
    if changed:
        header.append('Changed since this chat last received these sources; refresh earlier assumptions: ' + '; '.join(changed))
    if not parts:
        header.append('No matching source passages were selected. This is not proof that no prior decision exists; use the KB entrypoint before assuming absence.')
    if omissions:
        header.append('Not injected within the bounded budget (available for explicit read): ' + '; '.join(omissions[:12]))
    return '\n'.join(header) + '\n\n' + '\n\n'.join(parts)
