"""Shared multi-agent intake adapter: pull Claude Code & Antigravity turns into Codex state.sqlite."""
from __future__ import annotations
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from urllib.parse import unquote


USER_REQ_RE = re.compile(r'<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>', re.S)


def _norm_path(value):
    if not value:
        return ''
    s = unquote(str(value)).strip()
    if s.startswith('file:///'):
        s = s[8:]
    elif s.startswith('file://'):
        s = s[7:]
    s = s.replace('\\', '/').rstrip('/')
    if len(s) >= 2 and s[1] == ':':
        s = s[0].lower() + s[1:]
    return s


def _matches_project(candidate_path, root_path):
    norm_cand = _norm_path(candidate_path)
    norm_root = _norm_path(str(Path(root_path).resolve()))
    if not norm_cand or not norm_root:
        return False
    return norm_cand.casefold() == norm_root.casefold() or norm_cand.casefold().startswith(norm_root.casefold() + '/')


def _extract_claude_content(content):
    if isinstance(content, str):
        return content.strip(), []
    texts, tools = [], []
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get('type')
            if btype == 'text' and isinstance(block.get('text'), str):
                texts.append(block['text'])
            elif btype == 'tool_use':
                name = block.get('name') or 'tool'
                inp = block.get('input') or {}
                if isinstance(inp, dict):
                    summary = ', '.join(f"{k}={str(v)[:80]}" for k, v in list(inp.items())[:3])
                else:
                    summary = str(inp)[:140]
                tools.append(f"{name}: {summary}")
    return '\n'.join(texts).strip(), tools[:15]


def _ingest_claude_file(fp, root, con):
    try:
        st = fp.stat()
    except OSError:
        return 0
    key = f'claude:{fp}'
    sig = f'{st.st_mtime_ns}:{st.st_size}'
    row = con.execute('SELECT signature, meta FROM agent_cursors WHERE source_key=?', (key,)).fetchone()
    if row and row['signature'] == sig:
        return 0

    prev_offset, prev_line = 0, 0
    if row and row['meta']:
        try:
            meta = json.loads(row['meta'])
            if st.st_size >= int(meta.get('size', 0)):
                prev_offset = int(meta.get('offset', 0))
                prev_line = int(meta.get('line', 0))
        except (ValueError, TypeError):
            pass

    line_no = prev_line
    pending_user = None
    pending_tools = []
    inserted = 0
    now_ts = time.time()

    with fp.open('rb') as fh:
        fh.seek(prev_offset)
        for raw in fh:
            line_no += 1
            s = raw.decode('utf-8', errors='replace').strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            cwd = obj.get('cwd')
            if not cwd or not _matches_project(cwd, root):
                continue  # A record without a working directory cannot be attributed to this project.
            rtype = obj.get('type')
            if rtype not in ('user', 'assistant'):
                continue
            msg = obj.get('message') or {}
            text, tools = _extract_claude_content(msg.get('content'))
            sid = obj.get('sessionId') or fp.stem
            if rtype == 'user':
                if text and not obj.get('isMeta'):
                    pending_user = text
                    pending_tools = []
            elif rtype == 'assistant':
                if tools:
                    pending_tools.extend(tools)
                if text and pending_user:
                    ans = text
                    if pending_tools:
                        ans += '\n\n[Tools used: ' + '; '.join(pending_tools[:15]) + ']'
                    turn_id = f'claude-line-{line_no}'
                    cur = con.execute(
                        "INSERT OR IGNORE INTO turns(session,turn,prompt,answer,transcript,status,created,updated,source_agent) "
                        "VALUES(?,?,?,?,?,'pending',?,?, 'claude')",
                        (f'claude:{sid}', turn_id, pending_user, ans, str(fp), now_ts, now_ts),
                    )
                    inserted += cur.rowcount
                    pending_user = None
                    pending_tools = []
        end_offset = fh.tell()

    con.execute(
        'INSERT INTO agent_cursors(source_key,signature,meta,updated) VALUES(?,?,?,?) '
        'ON CONFLICT(source_key) DO UPDATE SET signature=excluded.signature, meta=excluded.meta, updated=excluded.updated',
        (key, sig, json.dumps({'size': st.st_size, 'offset': end_offset, 'line': line_no}), now_ts),
    )
    return inserted


def pull_claude_turns(root, con, projects_dir=None, single_file=None):
    projects_dir = Path(projects_dir) if projects_dir else (Path.home() / '.claude' / 'projects')
    if single_file:
        fp = Path(single_file)
        if not fp.is_file() or 'subagents' in fp.parts:
            return 0
        with con:
            return _ingest_claude_file(fp, root, con)
    if not projects_dir.is_dir():
        return 0
    total = 0
    with con:
        for fp in projects_dir.rglob('*.jsonl'):
            if 'subagents' in fp.parts:
                continue
            total += _ingest_claude_file(fp, root, con)
    return total


def _clean_ag_user(raw):
    m = USER_REQ_RE.search(raw or '')
    return m.group(1).strip() if m else (raw or '').strip()


def _ingest_antigravity_transcript(cid, transcript_path, root, con):
    fp = Path(transcript_path)
    if not fp.is_file():
        return 0
    st = fp.stat()
    key = f'antigravity:{cid}'
    sig = f'{st.st_mtime_ns}:{st.st_size}'
    row = con.execute('SELECT signature, meta FROM agent_cursors WHERE source_key=?', (key,)).fetchone()
    if row and row['signature'] == sig:
        return 0

    prev_offset, prev_line = 0, 0
    if row and row['meta']:
        try:
            meta = json.loads(row['meta'])
            if st.st_size >= int(meta.get('size', 0)):
                prev_offset = int(meta.get('offset', 0))
                prev_line = int(meta.get('line', 0))
        except (ValueError, TypeError):
            pass

    # If reading incrementally and a turn already started earlier, keep full scan if small (<8MB)
    # so pending user+tools+final answer always stay paired accurately.
    lines = fp.read_text(encoding='utf-8', errors='replace').splitlines()
    last_done_step = -1
    if row and row['meta']:
        try:
            last_done_step = int(json.loads(row['meta']).get('last_step', -1))
        except (ValueError, TypeError):
            pass

    inserted = 0
    now_ts = time.time()
    pending_user = None
    pending_step = -1
    pending_tools = []
    max_done_step = last_done_step

    for obj in (json.loads(l) for l in lines if l.strip()):
        if not isinstance(obj, dict):
            continue
        step_idx = obj.get('step_index', -1)
        otype = obj.get('type')
        status = obj.get('status')
        if otype == 'USER_INPUT' and status == 'DONE':
            pending_user = _clean_ag_user(obj.get('content', ''))
            pending_step = step_idx
            pending_tools = []
        elif otype == 'PLANNER_RESPONSE' and status == 'DONE':
            tcs = [tc for tc in (obj.get('tool_calls') or []) if isinstance(tc, dict)]
            for tc in tcs:
                tname = tc.get('name') or 'tool'
                args = tc.get('arguments') or {}
                if isinstance(args, dict):
                    s = ', '.join(f'{k}={str(v)[:70]}' for k, v in list(args.items())[:2])
                else:
                    s = str(args)[:120]
                pending_tools.append(f'{tname}: {s}')
            content = (obj.get('content') or '').strip()
            # Final planner turn has no pending tool_calls (or explicit content reply)
            if content and not tcs and pending_user and step_idx > last_done_step:
                ans = content
                if pending_tools:
                    ans += '\n\n[Tools used: ' + '; '.join(pending_tools[:15]) + ']'
                turn_id = f'ag-step-{step_idx}'
                cur = con.execute(
                    "INSERT OR IGNORE INTO turns(session,turn,prompt,answer,transcript,status,created,updated,source_agent) "
                    "VALUES(?,?,?,?,?,'pending',?,?, 'antigravity')",
                    (f'antigravity:{cid}', turn_id, pending_user, ans, str(fp), now_ts, now_ts),
                )
                inserted += cur.rowcount
                max_done_step = max(max_done_step, step_idx)
                pending_user = None
                pending_tools = []

    con.execute(
        'INSERT INTO agent_cursors(source_key,signature,meta,updated) VALUES(?,?,?,?) '
        'ON CONFLICT(source_key) DO UPDATE SET signature=excluded.signature, meta=excluded.meta, updated=excluded.updated',
        (key, sig, json.dumps({'size': st.st_size, 'last_step': max_done_step}), now_ts),
    )
    return inserted


def pull_antigravity_turns(root, con, ag_dir=None):
    ag_dir = Path(ag_dir) if ag_dir else (Path.home() / '.gemini' / 'antigravity')
    db_path = ag_dir / 'conversation_summaries.db'
    if not db_path.is_file():
        return 0
    inserted = 0
    try:
        src = sqlite3.connect(f'{db_path.resolve().as_uri()}?mode=ro', uri=True, timeout=1.0)
        src.row_factory = sqlite3.Row
    except sqlite3.Error:
        return 0
    try:
        proj_cids = []
        for r in src.execute('SELECT conversation_id, workspace_uris FROM conversation_summaries'):
            uris = []
            try:
                parsed = json.loads(r['workspace_uris'] or '[]')
                if isinstance(parsed, list):
                    uris = parsed
            except ValueError:
                uris = [str(r['workspace_uris'] or '')]
            if any(_matches_project(u, root) for u in uris):
                proj_cids.append(r['conversation_id'])

        with con:
            for cid in proj_cids:
                tpath = ag_dir / 'brain' / cid / '.system_generated' / 'logs' / 'transcript.jsonl'
                if tpath.is_file():
                    inserted += _ingest_antigravity_transcript(cid, tpath, root, con)
                else:
                    # Fallback to conversations_fts if transcript.jsonl is missing
                    rows = src.execute(
                        'SELECT chunk_index, user_body, agent_body FROM conversations_fts '
                        'WHERE conversation_id=? AND chunk_index >= 0 ORDER BY chunk_index',
                        (cid,),
                    ).fetchall()
                    now_ts = time.time()
                    for r in rows:
                        ub = _clean_ag_user(r['user_body'])
                        ab = (r['agent_body'] or '').strip()
                        if ub and ab:
                            cur = con.execute(
                                "INSERT OR IGNORE INTO turns(session,turn,prompt,answer,transcript,status,created,updated,source_agent) "
                                "VALUES(?,?,?,?,?,'pending',?,?, 'antigravity')",
                                (f'antigravity:{cid}', f'ag-chunk-{r["chunk_index"]}', ub, ab, '', now_ts, now_ts),
                            )
                            inserted += cur.rowcount
    finally:
        src.close()
    return inserted


def pull_external_agents(root, con):
    c_cnt = pull_claude_turns(root, con)
    a_cnt = pull_antigravity_turns(root, con)
    return {'claude': c_cnt, 'antigravity': a_cnt}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--claude-stop', action='store_true')
    parser.add_argument('--root', default='')
    args = parser.parse_args()
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    import kb_hooks as k

    if args.claude_stop:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
        cwd = data.get('cwd') or args.root or os.getcwd()
        tpath = data.get('transcript_path')
        try:
            root, cfg = k.project(cwd)
            if cfg.get('enabled') is False:
                return
            con, _ = k.database(root)
            try:
                from warehouse import migrate
                migrate(con)
                cnt = pull_claude_turns(root, con, single_file=tpath)
                print(json.dumps({'status': 'ok', 'source': 'claude_stop', 'inserted': cnt}))
            finally:
                con.close()
        except Exception as exc:
            print(json.dumps({'status': 'skipped', 'error': str(exc)}))
    else:
        root, cfg = k.project(args.root or os.getcwd())
        con, _ = k.database(root)
        try:
            from warehouse import migrate
            migrate(con)
            res = pull_external_agents(root, con)
            print(json.dumps(res))
        finally:
            con.close()


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    main()
