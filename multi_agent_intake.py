"""Claude Code & Antigravity turns -> this project's state.sqlite `turns` (same queue as Codex).

Turn rules:
- Claude: a turn starts at a real user message (not tool_result, isMeta, compact summary or
  sidechain) and closes at the next real user message, an interruption marker, or Claude's
  end-of-turn system record. Answer = assistant text after the last tool call.
- Antigravity: a turn starts at USER_INPUT and closes at the next USER_INPUT. Answer = the last
  PLANNER_RESPONSE that has text and no tool calls (earlier ones are progress notes).
- A message sent before the previous request got its answer joins that turn (the final answer
  covers both). Built-in commands (/compact ...) and their local output are not requests.
- Conversation copies (Antigravity fork, Claude resume) are stored once: same agent + prompt + time.
- A turn still running is never stored. Claude keeps its cursor at that turn's start offset;
  Antigravity keeps the last closed step. The last turn of an idle file closes after IDLE_CLOSE_SECONDS.
- Turn ids come from the source (Claude uuid, Antigravity step), so re-reads never duplicate.
- Collection starts when it is first enabled: files that already existed get their cursor set
  to the current boundary without storing anything. Past turns come only from `backfill`.
"""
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
SYSTEM_REMINDER_RE = re.compile(r'<system-reminder>.*?</system-reminder>', re.S)
IDLE_CLOSE_SECONDS = 600
CLAUDE_END_SUBTYPES = {'stop_hook_summary', 'turn_duration'}
ENABLED_KEY = 'meta:enabled_at'
MAX_TOOLS = 15
NOTICE_PREFIX = '[자동 작업 알림: 사용자가 쓴 말이 아님]\n'
FOLLOWUP_MARK = '\n\n[답변 전 추가 지시]\n'
COMMAND_RE = re.compile(r'^\s*<command-name>/?([\w:-]+)</command-name>')
BUILTIN_COMMANDS = {'compact', 'clear', 'model', 'config', 'cost', 'context', 'status', 'help',
                    'permissions', 'resume', 'exit', 'fast', 'effort', 'login', 'logout', 'memory',
                    'mcp', 'doctor', 'usage', 'rename', 'export', 'theme', 'vim', 'hooks'}


def _norm_path(value):
    if not value:
        return ''
    s = unquote(str(value)).strip()
    if s.startswith('file:///'):
        s = s[8:]
    elif s.startswith('file://'):
        s = s[7:]
    s = s.replace('\\', '/').rstrip('/')
    if s.startswith('//?/'):
        s = s[4:]
    if len(s) >= 2 and s[1] == ':':
        s = s[0].lower() + s[1:]
    return s


def _matches_project(candidate_path, root_path):
    norm_cand = _norm_path(candidate_path)
    norm_root = _norm_path(str(Path(root_path).resolve()))
    if not norm_cand or not norm_root:
        return False
    c, r = norm_cand.casefold(), norm_root.casefold()
    return c == r or c.startswith(r + '/')


def _iso_ts(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace('Z', '+00:00')).timestamp()
    except ValueError:
        return None


def _birth(st):
    return getattr(st, 'st_birthtime', None) or st.st_ctime


def _cursor(con, key):
    row = con.execute('SELECT signature, meta FROM agent_cursors WHERE source_key=?', (key,)).fetchone()
    if not row:
        return None, {}
    try:
        meta = json.loads(row['meta'] or '{}')
    except ValueError:
        meta = {}
    return row['signature'], meta if isinstance(meta, dict) else {}


def _save_cursor(con, key, sig, meta):
    con.execute(
        'INSERT INTO agent_cursors(source_key,signature,meta,updated) VALUES(?,?,?,?) '
        'ON CONFLICT(source_key) DO UPDATE SET signature=excluded.signature, meta=excluded.meta, updated=excluded.updated',
        (key, sig, json.dumps(meta), time.time()),
    )


def enabled_at(con):
    """First time collection ran for this project; files older than this start at their end."""
    _, meta = _cursor(con, ENABLED_KEY)
    if 'time' in meta:
        return float(meta['time'])
    now = time.time()
    _save_cursor(con, ENABLED_KEY, '', {'time': now})
    return now


def _insert(con, agent, session, turn_id, prompt, answer, path, ts):
    ts = ts or time.time()
    if con.execute('SELECT 1 FROM turns WHERE source_agent=? AND prompt=? AND created=? LIMIT 1',
                   (agent, prompt, ts)).fetchone():
        return 0  # the same turn copied into another conversation file
    cur = con.execute(
        "INSERT OR IGNORE INTO turns(session,turn,prompt,answer,transcript,status,created,updated,source_agent) "
        "VALUES(?,?,?,?,?,'pending',?,?,?)",
        (session, turn_id, prompt, answer, str(path), ts, ts, agent),
    )
    return cur.rowcount


def _compose_answer(parts, tools, interrupted, missing='(최종 답변 없음)'):
    """parts: list of text strings with None marking a tool call."""
    tail = []
    for p in reversed(parts):
        if p is None:
            break
        tail.append(p)
    texts = list(reversed(tail)) or [p for p in parts if p][-1:]
    ans = '\n\n'.join(t for t in texts if t).strip() or missing
    if interrupted:
        ans = '[중단됨] ' + ans
    if tools:
        ans += '\n\n[Tools used: ' + '; '.join(tools[:MAX_TOOLS]) + ']'
    return ans


# ------------------------------------------------------------------ Claude Code
def _claude_user_text(obj):
    if obj.get('type') != 'user' or obj.get('isMeta') or obj.get('isCompactSummary') or obj.get('isSidechain'):
        return None
    content = (obj.get('message') or {}).get('content')
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        if any(isinstance(b, dict) and b.get('type') == 'tool_result' for b in content):
            return None
        text = '\n'.join(b.get('text', '') for b in content if isinstance(b, dict) and b.get('type') == 'text')
    else:
        return None
    text = SYSTEM_REMINDER_RE.sub('', text).strip()
    if text.startswith(('<local-command-stdout>', '<local-command-stderr>', '<local-command-caveat>')):
        return None
    m = COMMAND_RE.match(text)
    if m and m.group(1).lower() in BUILTIN_COMMANDS:
        return None
    return text or None


def _answered(t):
    """The turn has a reply text after its last tool call."""
    return bool(t['parts']) and t['parts'][-1] is not None


def _tool_summary(name, inp):
    if isinstance(inp, dict):
        return f"{name}: " + ', '.join(f"{k}={str(v)[:80]}" for k, v in list(inp.items())[:3])
    return f"{name}: {str(inp)[:140]}"


def scan_claude(fp, start_offset=0, idle=IDLE_CLOSE_SECONDS, now_ts=None):
    """Return (turns, end_offset). Each turn has closed=True/False and byte offsets."""
    turns, cur = [], None
    off = start_offset
    with Path(fp).open('rb') as fh:
        fh.seek(start_offset)
        for raw in fh:
            line_start, off = off, off + len(raw)
            try:
                obj = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(obj, dict):
                continue
            kind = obj.get('type')
            if kind == 'user':
                text = _claude_user_text(obj)
                if text is None:
                    continue
                if text.startswith('[Request interrupted by user'):
                    if cur:
                        cur.update(interrupted=True, end_off=off)
                        if _answered(cur):
                            cur['closed'] = True
                            turns.append(cur)
                            cur = None
                    continue
                if text.lstrip().startswith('<task-notification>'):
                    text = NOTICE_PREFIX + text
                if cur and not cur['end_turn'] and not _answered(cur):
                    cur['prompt'] += FOLLOWUP_MARK + text   # sent while the AI was still working
                    cur['interrupted'] = False
                    cur['end_off'] = off
                    continue
                if cur:
                    cur['closed'] = True
                    turns.append(cur)
                cur = {'id': 'claude-' + str(obj.get('uuid') or f'off{line_start}'), 'start_off': line_start,
                       'end_off': off, 'prompt': text, 'cwd': obj.get('cwd'),
                       'session': 'claude:' + str(obj.get('sessionId') or Path(fp).stem),
                       'start_ts': _iso_ts(obj.get('timestamp')), 'end_ts': _iso_ts(obj.get('timestamp')),
                       'parts': [], 'tools': [], 'end_turn': False, 'closed': False, 'interrupted': False}
            elif kind == 'assistant' and cur and not obj.get('isSidechain'):
                msg = obj.get('message') or {}
                for b in msg.get('content') or []:
                    if not isinstance(b, dict):
                        continue
                    if b.get('type') == 'text' and isinstance(b.get('text'), str) and b['text'].strip():
                        cur['parts'].append(b['text'].strip())
                    elif b.get('type') == 'tool_use':
                        cur['parts'].append(None)
                        cur['tools'].append(_tool_summary(b.get('name') or 'tool', b.get('input') or {}))
                cur['end_turn'] = msg.get('stop_reason') == 'end_turn'
                cur['end_off'] = off
                cur['end_ts'] = _iso_ts(obj.get('timestamp')) or cur['end_ts']
            elif kind == 'system' and cur and obj.get('subtype') in CLAUDE_END_SUBTYPES:
                cur.update(closed=True, end_off=off)
                turns.append(cur)
                cur = None
    if cur:
        now_ts = time.time() if now_ts is None else now_ts
        if (cur['end_turn'] or cur['interrupted']) and now_ts - Path(fp).stat().st_mtime >= idle:
            cur['closed'] = True
        turns.append(cur)
    return turns, off


def _claude_answer(t):
    return _compose_answer(t['parts'], t['tools'], t['interrupted'])


def _ingest_claude_file(fp, root, con, start_at, since=None, limit=None, idle=IDLE_CLOSE_SECONDS):
    fp = Path(fp)
    try:
        st = fp.stat()
    except OSError:
        return 0
    key = f'claude:{fp}'
    sig = f'{st.st_mtime_ns}:{st.st_size}'
    old_sig, meta = _cursor(con, key)
    backfill = since is not None
    if not backfill and old_sig == sig and not meta.get('open'):
        return 0  # unchanged and nothing waiting to close
    offset = 0 if backfill else int(meta.get('offset', 0))
    if offset > st.st_size:
        offset = 0  # file replaced; uuid ids keep re-reads from duplicating
    init = not backfill and old_sig is None and _birth(st) < start_at
    turns, end = scan_claude(fp, offset, idle=idle)
    inserted = 0
    next_offset = end
    has_open = False
    for t in turns:
        if not t['closed']:
            next_offset, has_open = t['start_off'], True
            break
        if init or not _matches_project(t['cwd'], root):
            continue
        if t['prompt'].startswith(NOTICE_PREFIX) and not _answered(t):
            continue  # a background-task notice the AI did not answer: nothing to record
        if backfill and (t['start_ts'] or 0) < since:
            continue
        if limit is not None and inserted >= limit:
            break
        inserted += _insert(con, 'claude', t['session'], t['id'], t['prompt'], _claude_answer(t), fp, t['end_ts'])
    if not backfill:
        _save_cursor(con, key, sig, {'size': st.st_size, 'offset': next_offset, 'open': has_open})
    return inserted


def _claude_files(projects_dir):
    projects_dir = Path(projects_dir) if projects_dir else (Path.home() / '.claude' / 'projects')
    if not projects_dir.is_dir():
        return []
    return [fp for fp in projects_dir.rglob('*.jsonl') if 'subagents' not in fp.parts]


def pull_claude_turns(root, con, projects_dir=None, single_file=None, since=None, limit=None, idle=IDLE_CLOSE_SECONDS):
    with con:
        start_at = enabled_at(con)
        files = [Path(single_file)] if single_file else _claude_files(projects_dir)
        total = 0
        for fp in files:
            if not fp.is_file() or 'subagents' in fp.parts:
                continue
            left = None if limit is None else limit - total
            if left is not None and left <= 0:
                break
            total += _ingest_claude_file(fp, root, con, start_at, since, left, idle)
        return total


# ------------------------------------------------------------------ Antigravity
def _clean_ag_user(raw):
    m = USER_REQ_RE.search(raw or '')
    return m.group(1).strip() if m else (raw or '').strip()


def scan_antigravity(fp, idle=IDLE_CLOSE_SECONDS, now_ts=None):
    turns, cur = [], None
    for line_no, raw in enumerate(Path(fp).read_text(encoding='utf-8', errors='replace').splitlines(), 1):
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        kind, step = obj.get('type'), obj.get('step_index', -1)
        if kind == 'USER_INPUT' and obj.get('status') == 'DONE':
            if cur and (not cur['final'] or cur['tools_after_final']):
                cur['prompt'] += FOLLOWUP_MARK + _clean_ag_user(obj.get('content', ''))
                continue
            if cur:
                cur.update(closed=True, end_step=step)
                turns.append(cur)
            cur = {'id': f'ag-step-{step}', 'step': step, 'prompt': _clean_ag_user(obj.get('content', '')),
                   'start_ts': _iso_ts(obj.get('created_at')), 'end_ts': _iso_ts(obj.get('created_at')),
                   'final': None, 'tools_after_final': False, 'tools': [], 'closed': False, 'end_step': None}
        elif kind == 'PLANNER_RESPONSE' and cur and obj.get('status') == 'DONE':
            calls = [tc for tc in (obj.get('tool_calls') or []) if isinstance(tc, dict)]
            for tc in calls:
                cur['tools'].append(_tool_summary(tc.get('name') or 'tool', tc.get('arguments') or {}))
            content = (obj.get('content') or '').strip()
            if content and not calls:
                cur['final'] = content
                cur['tools_after_final'] = False
            elif calls:
                cur['tools_after_final'] = True
            cur['end_ts'] = _iso_ts(obj.get('created_at')) or cur['end_ts']
    if cur:
        now_ts = time.time() if now_ts is None else now_ts
        if cur['final'] and not cur['tools_after_final'] and now_ts - Path(fp).stat().st_mtime >= idle:
            cur['closed'] = True
        turns.append(cur)
    return turns


def _ag_answer(t):
    parts = [t['final']] if t['final'] else []
    return _compose_answer(parts, t['tools'], t['tools_after_final'])


def _ingest_antigravity_transcript(cid, fp, root, con, start_at, since=None, limit=None):
    fp = Path(fp)
    st = fp.stat()
    key = f'antigravity:{cid}'
    sig = f'{st.st_mtime_ns}:{st.st_size}'
    old_sig, meta = _cursor(con, key)
    backfill = since is not None
    if not backfill and old_sig == sig and not meta.get('open'):
        return 0
    last_closed = int(meta.get('last_closed_step', -1)) if not backfill else -1
    init = not backfill and old_sig is None and _birth(st) < start_at
    inserted = 0
    has_open = False
    for t in scan_antigravity(fp):
        if not t['closed']:
            has_open = True
            break
        if t['step'] <= last_closed and not backfill:
            continue
        if not backfill:
            last_closed = t['step']
        if init:
            continue
        if backfill and (t['start_ts'] or 0) < since:
            continue
        if limit is not None and inserted >= limit:
            break
        inserted += _insert(con, 'antigravity', f'antigravity:{cid}', t['id'], t['prompt'], _ag_answer(t), fp, t['end_ts'])
    if not backfill:
        _save_cursor(con, key, sig, {'size': st.st_size, 'last_closed_step': last_closed, 'open': has_open})
    return inserted


def _ag_conversations(root, ag_dir):
    db_path = ag_dir / 'conversation_summaries.db'
    if not db_path.is_file():
        return []
    try:
        src = sqlite3.connect(f'{db_path.resolve().as_uri()}?mode=ro', uri=True, timeout=1.0)
        src.row_factory = sqlite3.Row
    except sqlite3.Error:
        return []
    try:
        out = []
        for r in src.execute('SELECT conversation_id, workspace_uris FROM conversation_summaries'):
            try:
                uris = json.loads(r['workspace_uris'] or '[]')
                uris = uris if isinstance(uris, list) else [str(uris)]
            except ValueError:
                uris = [str(r['workspace_uris'] or '')]
            if any(_matches_project(u, root) for u in uris):
                out.append(r['conversation_id'])
        return out
    finally:
        src.close()


def pull_antigravity_turns(root, con, ag_dir=None, since=None, limit=None):
    ag_dir = Path(ag_dir) if ag_dir else (Path.home() / '.gemini' / 'antigravity')
    total = 0
    with con:
        start_at = enabled_at(con)
        for cid in _ag_conversations(root, ag_dir):
            tpath = ag_dir / 'brain' / cid / '.system_generated' / 'logs' / 'transcript.jsonl'
            if not tpath.is_file():
                continue  # no turn-level log: not attributable turn by turn
            left = None if limit is None else limit - total
            if left is not None and left <= 0:
                break
            total += _ingest_antigravity_transcript(cid, tpath, root, con, start_at, since, left)
    return total


def pull_external_agents(root, con):
    return {'claude': pull_claude_turns(root, con), 'antigravity': pull_antigravity_turns(root, con)}


# ------------------------------------------------------------------ hook-side root lookup
def registered_root(cwd):
    """Nearest registered project (with .kb-review.json) containing cwd, else None.

    Claude's cwd moves into subfolders during a chat; never create a KB state there.
    """
    from warehouse import registry
    con = registry()
    try:
        roots = [r['root'] for r in con.execute('SELECT root FROM projects')]
    finally:
        con.close()
    best = None
    for r in roots:
        if _matches_project(cwd, r) and (Path(r) / '.kb-review.json').is_file():
            if best is None or len(_norm_path(r)) > len(_norm_path(best)):
                best = r
    return best


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--claude-stop', action='store_true')
    parser.add_argument('--root', default='')
    sub = parser.add_subparsers(dest='cmd')
    b = sub.add_parser('backfill', help='store past turns explicitly (period + cap)')
    b.add_argument('--root', dest='broot', required=True)
    b.add_argument('--since', required=True, help='YYYY-MM-DD (KST)')
    b.add_argument('--limit', type=int, required=True)
    b.add_argument('--agent', choices=['claude', 'antigravity', 'all'], default='all')
    args = parser.parse_args()
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    import kb_hooks as k
    from warehouse import migrate

    if args.claude_stop:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
        cwd = data.get('cwd') or os.getcwd()
        try:
            root_dir = registered_root(cwd)
            if not root_dir:
                return
            root, cfg = k.project(root_dir)
            if cfg.get('enabled') is False or cfg.get('ingest_external_agents', True) is False:
                return
            con, _ = k.database(root)
            try:
                migrate(con)
                # Stop fires after the reply ended, so the last turn is complete now
                pull_claude_turns(root, con, single_file=data.get('transcript_path'), idle=0)
            finally:
                con.close()
        except Exception:
            pass  # a capture failure must never block the chat; the worker pull retries
        return
    if args.cmd == 'backfill':
        since = datetime.fromisoformat(args.since + 'T00:00:00+09:00').timestamp()
        root, cfg = k.project(args.broot)
        con, _ = k.database(root)
        try:
            migrate(con)
            res = {}
            if args.agent in ('claude', 'all'):
                res['claude'] = pull_claude_turns(root, con, since=since, limit=args.limit)
            if args.agent in ('antigravity', 'all'):
                left = args.limit - res.get('claude', 0)
                res['antigravity'] = pull_antigravity_turns(root, con, since=since, limit=max(0, left))
            print(json.dumps(res))
        finally:
            con.close()
        return
    root, cfg = k.project(args.root or os.getcwd())
    con, _ = k.database(root)
    try:
        migrate(con)
        print(json.dumps(pull_external_agents(root, con)))
    finally:
        con.close()


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    main()
