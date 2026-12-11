"""Bounded artifact discovery and review decisions. Never writes original artifacts.

Manifests contain metadata only. Candidates hash changed documents under a separate
byte budget. Inclusion requires a current source read and a KB Markdown reference.
"""
from __future__ import annotations
import hashlib
import itertools
import json
import os
from pathlib import Path, PurePosixPath
import re
import time
from urllib.parse import quote
from project_boundary import check_member

DOCUMENT_TYPES = {'.md':'markdown', '.txt':'text', '.rst':'text', '.html':'html',
                  '.htm':'html', '.pdf':'pdf', '.docx':'word', '.doc':'word',
                  '.pptx':'presentation', '.ppt':'presentation', '.xlsx':'spreadsheet',
                  '.xls':'spreadsheet', '.csv':'table', '.tsv':'table', '.odt':'word',
                  '.odp':'presentation', '.ods':'spreadsheet'}
EXCLUDED = {'.git', '.codex', '.history', '__pycache__',
            'node_modules', '.venv', 'venv', '.pytest_cache'}
TEXT_TYPES = {'markdown', 'text', 'html', 'table'}


def _relative(root, value):
    if not isinstance(value, str) or not value or any(ord(c)<32 for c in value):
        raise ValueError('Expected a project-relative artifact path')
    rel = PurePosixPath(value)
    if rel.is_absolute() or '..' in rel.parts or ':' in value or '\\' in value:
        raise ValueError('Expected a project-relative POSIX path')
    if any(p.casefold() in EXCLUDED for p in rel.parts):
        raise ValueError('Excluded artifact path')
    return check_member(root, Path(root) / Path(*rel.parts))


def snapshot(root, kb='knowledge_base', *, max_entries=5000, max_dirs=1000,
             max_depth=12, max_seconds=3.0):
    """Record only size/mtime for project documents, including directly authored KB notes.

    A truncated baseline cannot establish that a previously unseen file is new;
    candidates reports such files as `unbaselined` for explicit review.
    """
    root = check_member(root, root)
    kb_path = _relative(root, kb)
    started = time.monotonic()
    files, stack, directories, visited, complete = {}, [(root, 0)], 0, 0, True
    issues = []
    while stack:
        folder, depth = stack.pop()
        if directories >= max_dirs or time.monotonic()-started > max_seconds:
            complete = False
            issues.append('scan_budget')
            break
        directories += 1
        try:
            check_member(root, folder)
            with os.scandir(folder) as entries:
                for entry in entries:
                    if visited >= max_entries or time.monotonic()-started > max_seconds:
                        complete = False
                        issues.append('scan_budget')
                        stack.clear()
                        break
                    visited += 1
                    if entry.name.casefold() in EXCLUDED or entry.name.startswith('.'):
                        continue
                    path = Path(entry.path)
                    try:
                        # Scope and project ownership are checked before entry.stat/open.
                        check_member(root, path)
                        if entry.is_dir(follow_symlinks=False):
                            if depth >= max_depth:
                                complete = False
                                issues.append('depth_budget')
                            else:
                                stack.append((path, depth+1))
                        elif entry.is_file(follow_symlinks=False) and path.suffix.casefold() in DOCUMENT_TYPES:
                            info = entry.stat(follow_symlinks=False)
                            files[path.relative_to(root).as_posix()] = {
                                'size':info.st_size, 'mtime_ns':info.st_mtime_ns,
                                'type':DOCUMENT_TYPES[path.suffix.casefold()],
                                'kind':'kb_note' if path.suffix.casefold()=='.md' and kb_path in path.parents else 'artifact'}
                    except (OSError, ValueError):
                        # Nested projects, network mounts and redirection are pruned.
                        continue
        except (OSError, ValueError):
            complete = False
            issues.append('unavailable_directory')
    return {'version':1, 'files':files, 'complete':complete,
            'issues':sorted(set(issues)), 'scanned_entries':visited}


def _hash(path, max_bytes):
    info = path.stat()
    if info.st_size > max_bytes:
        raise ValueError('Artifact exceeds remaining hash byte budget')
    digest, count = hashlib.sha256(), 0
    with path.open('rb') as source:
        while True:
            block = source.read(min(65536, max_bytes-count+1))
            if not block:
                break
            count += len(block)
            if count > max_bytes:
                raise ValueError('Artifact grew beyond hash byte budget')
            digest.update(block)
    after = path.stat()
    if (info.st_size, info.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ValueError('Artifact changed while hashing')
    return digest.hexdigest(), count


def candidates(root, before, after=None, *, kb='knowledge_base', max_candidates=100,
               max_hash_bytes=32_000_000, referenced_paths=()):
    """Return bounded changed-document candidates; unsupported/large files stay visible."""
    after = snapshot(root, kb) if after is None else after
    old, current = before.get('files', {}), dict(after.get('files', {}))
    explicit = set()
    # Trusted batch references get priority when a bounded manifest missed files.
    # A reference is a discovery hint, never proof of authorship or authorization.
    for rel in itertools.islice(referenced_paths, max_candidates*4):
        if len(explicit) >= max_candidates:
            break
        try:
            path = _relative(root,rel)
            if path.suffix.casefold() not in DOCUMENT_TYPES or not path.is_file():
                continue
            info = path.stat()
            kb_root = _relative(root,kb)
            current[rel] = {'size':info.st_size,'mtime_ns':info.st_mtime_ns,
                'type':DOCUMENT_TYPES[path.suffix.casefold()],
                'kind':'kb_note' if path.suffix.casefold()=='.md' and kb_root in path.parents else 'artifact'}
            explicit.add(rel)
        except (OSError, ValueError, TypeError):
            continue
    found, remaining = [], max_hash_bytes
    for rel, metadata in sorted(current.items(), key=lambda item:(item[0] not in explicit,item[0])):
        if old.get(rel) == metadata and rel not in explicit:
            continue
        if len(found) >= max_candidates:
            break
        change = ('referenced' if old.get(rel)==metadata else 'modified') if rel in old else ('new' if before.get('complete') else 'unbaselined')
        item = {'path':rel, 'type':metadata['type'], 'kind':metadata.get('kind','artifact'), 'change':change,
                'size':metadata['size'], 'sha256':None, 'status':'unverified',
                'ownership':'unconfirmed', 'referenced_in_batch':rel in explicit}
        try:
            path = _relative(root, rel)
            digest, count = _hash(path, remaining)
            remaining -= count
            item.update(sha256=digest, status='hashed')
        except (OSError, ValueError) as exc:
            item['limitation'] = str(exc)[:200]
        if item['type'] not in TEXT_TYPES:
            item['read_requirement'] = 'Verified extracted text required; otherwise defer.'
        if item['sha256'] and item['kind']=='artifact':
            item['metadata_template'] = metadata_block(item,kb.rstrip('/')+'/ARTIFACTS.md')
        found.append(item)
    return found


def decision_schema():
    return {'type':'array', 'maxItems':100, 'items':{'type':'object',
            'properties':{'path':{'type':'string'}, 'sha256':{'type':['string','null']},
                          'disposition':{'type':'string','enum':['include','defer','exclude']},
                          'reason':{'type':'string'}, 'kb_path':{'type':['string','null']}},
            'required':['path','sha256','disposition','reason','kb_path'],
            'additionalProperties':False}}


def metadata_block(candidate, kb_path):
    """Required machine-readable reference plus an ordinary relative original link."""
    source = PurePosixPath(candidate['path'])
    note = PurePosixPath(kb_path)
    relative = os.path.relpath(str(source), str(note.parent)).replace('\\','/')
    return ('artifact_path: '+json.dumps(candidate['path'],ensure_ascii=False)+'\n'
            'artifact_sha256: '+candidate['sha256']+'\n'
            '[원본 문서]('+quote(relative,safe='/')+')')


def validate_decisions(root, candidate_list, decisions, reads, *, kb='knowledge_base', kb_edits=None):
    """Validate classification without modifying originals or KB.

    `kb_edits` maps project-relative Markdown paths to final proposed text. If a
    path is absent, its existing local text is read. Included candidates require
    reader evidence {path, sha256, text}; binary formats additionally require
    {kind:'extracted_text', extraction_verified:True} from a trusted extractor.
    The parent must pass trusted runtime read records, never model-written reads.
    Changed files may reflect concurrent writes; the reviewer must correlate each
    inclusion with captured conversation evidence, not infer ownership from mtime.
    Included kb_note records may edit their original location without a recursive
    hash link; the parent's normal report validator enforces managed KB metadata.
    """
    if not isinstance(decisions, list) or len(decisions)>100:
        raise ValueError('Invalid artifact decisions')
    known = {item['path']:item for item in candidate_list}
    if len(known)!=len(candidate_list):
        raise ValueError('Duplicate artifact candidate')
    kb_root = _relative(root, kb)
    edits, validated, seen = kb_edits or {}, [], set()
    for decision in decisions:
        if not isinstance(decision,dict) or set(decision)!={'path','sha256','disposition','reason','kb_path'}:
            raise ValueError('Invalid artifact decision fields')
        rel = decision['path']
        if not isinstance(rel,str) or rel not in known or rel in seen:
            raise ValueError('Unknown or duplicate artifact decision')
        seen.add(rel)
        candidate = known[rel]
        if decision['sha256'] != candidate['sha256']:
            raise ValueError('Artifact decision hash mismatch')
        disposition, reason = decision['disposition'], decision['reason']
        if disposition not in {'include','defer','exclude'} or not isinstance(reason,str) or not reason.strip() or len(reason)>2000:
            raise ValueError('Artifact disposition and explicit reason required')
        source = _relative(root,rel)
        if disposition == 'include':
            if candidate['status']!='hashed' or not re.fullmatch(r'[0-9a-f]{64}',candidate['sha256'] or ''):
                raise ValueError('Unverified artifact cannot be included')
            digest, _ = _hash(source,32_000_000)
            if digest != candidate['sha256']:
                raise ValueError('Artifact changed since candidate inventory')
            def reviewed(read):
                read_path = read.get('path')
                if read_path not in (rel,str(source)) or read.get('sha256')!=digest or not read.get('text'):
                    return False
                return candidate['type'] in TEXT_TYPES or (read.get('kind')=='extracted_text' and read.get('extraction_verified') is True)
            if not any(reviewed(read) for read in reads):
                raise ValueError('Included artifact requires verified source text read')
            note_rel = decision['kb_path']
            note = _relative(root,note_rel)
            if not note.is_relative_to(kb_root) or note.suffix.casefold()!='.md':
                raise ValueError('Included artifact must link to a project KB Markdown note')
            text = edits.get(note_rel)
            if text is None:
                if note.stat().st_size>4_000_000:
                    raise ValueError('KB note exceeds read limit')
                text = note.read_text(encoding='utf-8-sig')
            if not isinstance(text,str):
                raise ValueError('KB note text required')
            if candidate.get('kind') != 'kb_note' and (note==source or metadata_block(candidate,note_rel) not in text):
                raise ValueError('KB note must preserve artifact path, hash and original link')
        normalized = dict(decision)
        if disposition != 'include':
            normalized['kb_path'] = None
        validated.append(normalized)
    if seen != set(known):
        raise ValueError('Every discovered artifact needs a classification')
    return validated
