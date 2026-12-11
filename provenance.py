"""Resolve quoted evidence to local source locations; never infer missing citations."""
import hashlib
import json
import re


def served_lines(reads, relative, digest, raw, start, end):
    """Prove complete coverage from exact pages of the same current source."""
    lines = raw.decode('utf-8-sig').splitlines()
    if not 1 <= start <= end <= len(lines):
        return False
    spans = []
    for item in reads:
        if item.get('path') != relative or item.get('sha256') != digest:
            continue
        first, last = item.get('start_line'), item.get('end_line')
        if type(first) is not int or type(last) is not int or not 1 <= first <= last <= len(lines):
            continue
        text = item.get('text', '').replace('\r\n', '\n').replace('\r', '\n')
        expected = '\n'.join(lines[first - 1:last])
        if text in (expected, expected + '\n'):
            spans.append((first, last))
    cursor = start
    for first, last in sorted(spans):
        if first > cursor:
            break
        cursor = max(cursor, last + 1)
        if cursor > end:
            return True
    return False


def locate(path, relative, raw, quote):
    text = raw.decode('utf-8-sig').replace('\r\n', '\n').replace('\r', '\n')
    result = {'path': relative, 'absolute_path': str(path),
              'sha256': hashlib.sha256(raw).hexdigest(), 'status': 'unverified'}
    if not quote:
        result['reason'] = 'No exact source excerpt supplied'
        return result
    quote = quote.replace('\r\n', '\n').replace('\r', '\n')
    pos = text.find(quote)
    if pos < 0:
        result['reason'] = 'Excerpt not found in this version'
        return result
    if text.find(quote, pos + 1) >= 0:
        result['reason'] = 'Excerpt occurs more than once; use a more specific excerpt'
        return result
    start = text.count('\n', 0, pos) + 1
    end = start + quote.count('\n')
    headings = [line.strip() for line in text.splitlines()[:start]
                if re.match(r'^#{1,6}\s+', line)]
    result.update(status='verified', start=start, end=end,
                  heading=headings[-1] if headings else None, quote=quote)
    return result


def resolve(root, evidence, bases=None):
    from kb_hooks import safe_path
    rel = evidence['path']
    result = {'path': rel, 'claim': evidence.get('claim', ''), 'status': 'unverified'}
    try:
        path = safe_path(root, rel)
        if path.suffix.lower() not in ('.md', '.txt', '.json', '.jsonl', '.rst', '.html', '.htm', '.csv', '.tsv') or path.stat().st_size > 4_000_000:
            raise ValueError('Not a bounded local text/JSON source')
        raw = path.read_bytes()
        result.update(locate(path, rel, raw, evidence.get('quote', '')))
        if bases is not None and rel in bases and result['sha256'] != bases[rel]:
            result.update(status='stale', reason='Source changed since review inventory')
    except (OSError, ValueError, UnicodeError) as exc:
        result.update(status='unavailable', reason=str(exc)[:180])
    return result


def capture(root, report, bases, reads=None):
    # Capture BEFORE edits so a newly written summary cannot become its own evidence.
    sources = [resolve(root, x, bases) for x in report.get('evidence', [])]
    for source in sources:
        source['review_read_verified'] = False
        if reads is not None and source['status'] == 'verified':
            source['review_read_verified'] = any(
                item.get('path') == source['path'] and item.get('sha256') == source['sha256']
                and item.get('start_line', 0) <= source['start']
                and item.get('end_line', 0) >= source['end']
                and source['quote'] in item.get('text', '') for item in reads)
            if not source['review_read_verified']:
                source.update(status='unverified', reason='Quoted span was not supplied to this reviewer by the local reader')
    return {'version': 1, 'sources': sources}


def label(source):
    where = source.get('absolute_path', source['path'])
    if source.get('status') == 'verified':
        where += f":{source['start']}-{source['end']}"
        if source.get('heading'):
            where += ' | ' + source['heading']
    return (where + ' [' + source['status'] + ']' +
            (' | ' + source['reason'] if source.get('reason') else ''))


def delivery(root, folder, report):
    from kb_hooks import safe_path
    result = []
    sidecar = folder/'provenance.json'
    if sidecar.is_file():
        for old in json.loads(sidecar.read_text(encoding='utf-8')).get('sources', [])[:12]:
            current = dict(old)
            if old.get('status') == 'verified':
                try:
                    path = safe_path(root, old['path'])
                    if not path.is_file() or path.stat().st_size > 4_000_000:
                        raise ValueError('Source unavailable or oversized')
                    if hashlib.sha256(path.read_bytes()).hexdigest() != old['sha256']:
                        current.update(status='stale', reason='Source changed after review; saved lines refer to the reviewed version')
                except (OSError, ValueError):
                    current.update(status='unavailable', reason='Reviewed source is no longer readable')
            result.append('Evidence: ' + label(current) +
                          (' | supports: ' + current['claim'] if current.get('claim') else ''))
    if not result:
        result.append('Evidence: exact KB source locations were not supplied/verified for this report.')
    if sidecar.is_file():
        result.append('Evidence details (reviewed hashes and excerpts): ' + str(sidecar))
    read_log = folder/'read-evidence.json'
    if read_log.is_file():
        result.append('Source text supplied to the reviewer: ' + str(read_log))
    for edit in report.get('edits', [])[:8]:
        try:
            result.append('Updated document (not proof of the claim): ' + str(safe_path(root, edit['path'])))
        except ValueError:
            pass
    for ref in report.get('sources', [])[:8]:
        result.append('Reviewer source reference (unverified locator): ' + ref[:500])
    return '\n'.join(result)
