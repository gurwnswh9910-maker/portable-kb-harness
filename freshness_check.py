"""0.1s read-only freshness check: detects unrecorded turns or newer cross-agent chats after KB index mtime."""
from __future__ import annotations
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from urllib.parse import unquote


def kb_last_updated(root, kb_rel):
    kb_dir = Path(root) / kb_rel
    for candidate in (kb_dir / '90_관리' / 'kb-index.json', kb_dir / '00_인덱스.md', kb_dir / 'RECALL_INDEX.md'):
        if candidate.is_file():
            try:
                return candidate.stat().st_mtime
            except OSError:
                pass
    return 0.0


def norm_path(value):
    """Normalize Windows/UNC/file-URI project paths for exact comparison."""
    s = unquote(str(value or '')).strip()
    if s.startswith('file:///'):
        s = s[8:]
    elif s.startswith('file://'):
        s = s[7:]
    s = s.replace('\\', '/')
    for prefix in ('//?/UNC/', '//?/', '//./'):
        if s.startswith(prefix):
            s = ('//' + s[len(prefix):]) if prefix.endswith('UNC/') else s[len(prefix):]
            break
    if len(s) >= 3 and s[0] == '/' and s[2] == ':':
        s = s[1:]
    s = s.rstrip('/')
    return s.casefold()


def same_project(candidate, root_norm):
    """True only for the project folder itself or a path inside it (never a name substring)."""
    c = norm_path(candidate)
    return bool(c) and bool(root_norm) and (c == root_norm or c.startswith(root_norm + '/'))


def _clean_preview(text, limit=55):
    s = ' '.join(str(text or '').split())
    if s.startswith('<USER_REQUEST>'):
        s = s[len('<USER_REQUEST>'):].split('</USER_REQUEST>', 1)[0].strip()
    return (s[:limit] + '…') if len(s) > limit else s


def check_freshness(root, cfg, con=None, max_ms=90):
    """Return a concise 1-line warning string if newer/unrecorded activity exists, else ''."""
    started = time.monotonic()
    root_p = Path(root).resolve()
    kb_mtime = kb_last_updated(root_p, cfg.get('kb', '개인KB'))
    root_norm = norm_path(root_p.as_posix())
    partial = False
    blocked_jobs = 0
    items = []
    pending_count = 0

    # 1. Local SQLite queue (pending / interrupted / exploded / reviewing)
    if con is not None:
        try:
            cols = {r[1] for r in con.execute('PRAGMA table_info(turns)')}
            agent_expr = "COALESCE(source_agent,'codex')" if 'source_agent' in cols else "'codex'"
            row = con.execute(
                "SELECT COUNT(*) FROM turns WHERE status IN ('pending','interrupted','exploded','reviewing','queued','failed')"
            ).fetchone()
            pending_count = int(row[0]) if row else 0
            if pending_count > 0:
                rows = con.execute(
                    f"SELECT {agent_expr} AS agent, prompt FROM turns "
                    "WHERE status IN ('pending','interrupted','exploded','reviewing','queued','failed') "
                    "ORDER BY seq DESC LIMIT 3"
                ).fetchall()
                for r in rows:
                    prev = _clean_preview(r['prompt'], 48)
                    if prev and not prev.startswith('# Overview'):
                        items.append(f"{r['agent']}:\"{prev}\"")
            blocked = con.execute("SELECT COUNT(*) FROM jobs WHERE status='apply_blocked'").fetchone()
            if blocked and int(blocked[0]):
                blocked_jobs = int(blocked[0])
        except sqlite3.Error:
            pass

    # 2. Cross-agent raw index (~/.ai-memory/chat_index.sqlite) for activity newer than kb_mtime
    newer_count = 0
    if (time.monotonic() - started) * 1000 < max_ms:
        mem_db = Path(os.environ.get('AI_MEMORY_DIR', str(Path.home() / '.ai-memory'))) / 'chat_index.sqlite'
        if mem_db.is_file():
            try:
                uri = f"{mem_db.resolve().as_uri()}?mode=ro"
                mcon = sqlite3.connect(uri, uri=True, timeout=0.08)
                mcon.row_factory = sqlite3.Row
                try:
                    # Walk the (tool, ts) index newest-first and compare the full normalized path.
                    # Filtering before limiting keeps other projects' rows from hiding this project's.
                    matched_rows = []
                    for tname in ('codex', 'claude', 'antigravity'):
                        cur = mcon.execute(
                            "SELECT tool, role, project, ts, body FROM messages WHERE tool=? AND ts > ? ORDER BY ts DESC",
                            (tname, kb_mtime),
                        )
                        scanned = 0
                        for r in cur:
                            scanned += 1
                            if scanned % 200 == 0 and (time.monotonic() - started) * 1000 >= max_ms:
                                partial = True
                                break
                            if r['role'] == 'user' and same_project(r['project'], root_norm):
                                matched_rows.append(r)
                    newer_count = len(matched_rows)
                    matched_rows.sort(key=lambda r: float(r['ts'] or 0), reverse=True)
                    for r in matched_rows:
                        if len(items) >= 3:
                            break
                        prev = _clean_preview(r['body'], 48)
                        if prev and not prev.startswith('# Overview'):
                            tag = f"{r['tool']}:\"{prev}\""
                            if tag not in items:
                                items.append(tag)
                finally:
                    mcon.close()
            except sqlite3.Error:
                pass

    # 3. Also peek at Antigravity conversation_summaries.db mtime/latest workspace match if still within budget
    if (time.monotonic() - started) * 1000 < max_ms:
        ag_db = Path.home() / '.gemini' / 'antigravity' / 'conversation_summaries.db'
        if ag_db.is_file() and ag_db.stat().st_mtime > kb_mtime:
            try:
                uri = f"{ag_db.resolve().as_uri()}?mode=ro"
                acon = sqlite3.connect(uri, uri=True, timeout=0.05)
                try:
                    for cid, title, w_uris, lmt in acon.execute(
                        "SELECT conversation_id, title, workspace_uris, last_modified_time "
                        "FROM conversation_summaries ORDER BY last_modified_time DESC LIMIT 50"
                    ):
                        try:
                            uris = json.loads(w_uris or '[]')
                            if not isinstance(uris, list):
                                uris = [uris]
                        except ValueError:
                            uris = [w_uris]
                        if any(same_project(u, root_norm) for u in uris):
                            # Parse ISO timestamp
                            s = str(lmt or '').strip()
                            if s.endswith('Z'):
                                s = s[:-1] + '+00:00'
                            try:
                                ts = datetime.fromisoformat(s).timestamp()
                            except ValueError:
                                ts = 0.0
                            if ts > kb_mtime:
                                newer_count = max(newer_count, 1)
                                tag = f"antigravity:\"{_clean_preview(title or cid, 45)}\""
                                if tag not in items and len(items) < 3:
                                    items.append(tag)
                            break
                finally:
                    acon.close()
            except sqlite3.Error:
                pass

    total_alert = pending_count + newer_count
    blocked_note = ''
    if blocked_jobs:
        blocked_note = (f"[KB 반영 정지: 다른 편집과 충돌해 되돌리지 못한 반영 작업 {blocked_jobs}건. "
                        "jobs 표의 apply_blocked 상세와 해당 KB 파일을 사람이 확인해야 다음 기록이 진행됩니다.] ")
    if total_alert == 0:
        return blocked_note.strip()
    kb_str = datetime.fromtimestamp(kb_mtime).strftime('%m-%d %H:%M') if kb_mtime > 0 else '미상'
    sample = ' / '.join(items[:3]) if items else '미반영 대기 작업 있음'
    scope = ' (시간 예산 초과로 일부만 확인)' if partial else ''
    return blocked_note + (
        f"[신선도 경보: KB 기준({kb_str}) 이후 미반영·최신 대화 {total_alert}건(큐 {pending_count}·최신 {newer_count}){scope} — {sample}. "
        "현재 작업과 겹치면 search_chats.py로 최신 원문을 확인하세요.]"
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', default='')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--registered', action='store_true',
                        help='Claude hooks: use the registered project containing cwd; never create state elsewhere')
    args = parser.parse_args()
    root_arg = args.root
    if not root_arg:
        try:
            if not sys.stdin.isatty():
                raw = sys.stdin.read()
                if raw.strip():
                    root_arg = json.loads(raw).get('cwd') or ''
        except Exception:
            pass
    if not root_arg:
        root_arg = os.getcwd()
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    import kb_hooks as k
    try:
        if args.registered:
            from multi_agent_intake import registered_root
            found = registered_root(root_arg)
            if not found:
                if args.json:
                    print(json.dumps({'alert': ''}, ensure_ascii=False))
                return
            root_arg = found
        root, cfg = k.project(root_arg)
        con, _ = k.database(root)
        try:
            msg = check_freshness(root, cfg, con)
        finally:
            con.close()
    except Exception as exc:
        msg = ''
        if args.json:
            print(json.dumps({'alert': '', 'error': str(exc)}, ensure_ascii=False))
            return
    if args.json:
        print(json.dumps({'alert': msg}, ensure_ascii=False))
    elif msg:
        print(msg)


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    main()
