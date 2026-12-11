"""Stage 1 lightweight turn digest extraction and gpt-6.2-sol compaction gate."""
from __future__ import annotations
import json
from pathlib import Path
import re
import time

APPSHOT_RE = re.compile(r'<appshot\b([^>]*)>.*?</appshot>', re.S | re.I)
BROWSER_COMMENT_RE = re.compile(r'^# Browser comments:.*', re.S)
OVERVIEW_SUGGESTION_PREFIX = '# Overview\n\nGenerate 0 to 3 hyperpersonalized suggestions'
# One model call per few turns: a single call over a whole backlog exceeds the Stage 1 time budget.
STAGE1_CHUNK_TURNS = 4
# Rule gate before any model call: a short exchange with no file change and no
# decision/correction wording carries nothing for the KB.
DECISION_RE = re.compile(r'(해줘|해 줘|하자|해라|하지 ?마|말고|아니|정정|수정|결정|확정|반영|바꿔|바꾸|변경|기억|규칙|앞으로|항상|금지|추가|삭제|만들|구현|배포|승인|진행|시작|중단|멈춰|보류|취소|맞아|틀렸|잘못|문제|오류|에러|실패)')
RULE_SKIP_PROMPT_CHARS = 30
RULE_SKIP_ANSWER_CHARS = 200
# Only pure thanks/greetings are dropped without the model. Short replies such as "네", "두 번째 안으로" or
# a one-line status question can carry a decision or a result, so they always reach Stage 1.
SMALLTALK_RE = re.compile(r'^(?:고마워|고맙습니다|감사(?:합니다|해요)?|땡큐|thanks?|thank you|수고(?:했어|하셨습니다|했다)?|'
                          r'안녕(?:하세요)?|hi|hello|ㅎㅇ|굿|ㅋ+|ㅎ+)(?:요)?[\s.!~^ㅋㅎ]*$', re.I)
RESULT_RE = re.compile(r'(#\d+|\b[0-9a-f]{7,40}\b|https?://|\d|완료|반영|배포|커밋|병합|확인|실패|오류|결정|변경|추가|삭제)')
OVERVIEW_SUGGESTION_ALT = '# Overview  Generate 0 to 3 hyperpersonalized suggestions'


def strip_noise(text, max_chars=14_000):
    if not text:
        return ''
    s = str(text)
    def _appshot_sub(match):
        attrs = match.group(1) or ''
        app_m = re.search(r'app="([^"]+)"', attrs)
        app_name = app_m.group(1) if app_m else 'app'
        return f'[appshot omitted: {app_name}]'
    s = APPSHOT_RE.sub(_appshot_sub, s)
    s = re.sub(r'data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=]{120,}', '[inline-image-omitted]', s)
    if len(s) > max_chars:
        head = int(max_chars * 0.65)
        tail = max_chars - head - 40
        s = s[:head] + '\n...[truncated for compaction]...\n' + (s[-tail:] if tail > 0 else '')
    return s


def is_auto_suggestion(prompt):
    p = (prompt or '').lstrip()
    return (
        p.startswith('This is an app-generated request for a suggested next user message.')
        or p.startswith(OVERVIEW_SUGGESTION_PREFIX)
        or p.startswith(OVERVIEW_SUGGESTION_ALT)
        or ('Generate 0 to 3 hyperpersonalized suggestions for what this user can do' in p[:300])
    )


def _open_transcript_lines(path):
    p = Path(path)
    if not p.exists() and p.suffix == '.jsonl':
        p = Path(str(p) + '.zst')
    if not p.is_file():
        return []
    if p.suffix == '.zst':
        try:
            from compression import zstd
        except ImportError:
            try:
                import zstandard as zstd
            except ImportError:
                return []
        with zstd.open(p, 'rb') as fh:
            raw = fh.read(32_000_000)
        return raw.decode('utf-8', errors='replace').splitlines()
    # Read up to 32 MB tail/head safely
    size = p.stat().st_size
    if size > 32_000_000:
        return []
    return p.read_text(encoding='utf-8', errors='replace').splitlines()


def extract_turn_context(transcript_path, session, turn, prompt, answer, explosive_mode=False):
    prompt_limit = 4_000 if explosive_mode else 10_000
    answer_limit = 4_000 if explosive_mode else 10_000
    prior_limit = 600 if explosive_mode else 1_400

    prior_users = []
    tools_used = []
    if transcript_path and session and turn:
        try:
            lines = _open_transcript_lines(transcript_path)
            sess_str = str(session)
            if sess_str.startswith('claude:'):
                # Claude Code jsonl format
                target_line = int(str(turn).split('claude-line-')[-1]) if 'claude-line-' in str(turn) else None
                all_users = []
                recent_tools = []
                for idx, raw_line in enumerate(lines, 1):
                    if not raw_line.strip():
                        continue
                    try:
                        obj = json.loads(raw_line)
                    except ValueError:
                        continue
                    rtype = obj.get('type')
                    msg = obj.get('message') or {}
                    content = msg.get('content')
                    if rtype == 'user' and not obj.get('isMeta'):
                        txt = content if isinstance(content, str) else '\n'.join(
                            b.get('text', '') for b in (content or []) if isinstance(b, dict) and b.get('type') == 'text'
                        )
                        if txt and (target_line is None or idx < target_line):
                            all_users.append(strip_noise(txt, prior_limit))
                    elif rtype == 'assistant' and isinstance(content, list):
                        for b in content:
                            if isinstance(b, dict) and b.get('type') == 'tool_use':
                                recent_tools.append(f"{b.get('name')}: {json.dumps(b.get('input') or {}, ensure_ascii=False)[:180]}")
                    if target_line is not None and idx >= target_line:
                        break
                prior_users = all_users[-3:-1] if len(all_users) >= 2 else []
                tools_used = recent_tools[-20:]
            elif sess_str.startswith('antigravity:'):
                # Antigravity brain transcript.jsonl format
                target_step = int(str(turn).split('ag-step-')[-1]) if 'ag-step-' in str(turn) else None
                all_users = []
                turn_tools = []
                for raw_line in lines:
                    if not raw_line.strip():
                        continue
                    try:
                        obj = json.loads(raw_line)
                    except ValueError:
                        continue
                    step_idx = obj.get('step_index', -1)
                    otype = obj.get('type')
                    if otype == 'USER_INPUT' and obj.get('status') == 'DONE':
                        raw_u = obj.get('content', '')
                        m = re.search(r'<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>', raw_u, re.S)
                        txt = m.group(1).strip() if m else raw_u
                        if target_step is None or step_idx < target_step:
                            all_users.append(strip_noise(txt, prior_limit))
                            turn_tools = []
                    elif otype == 'PLANNER_RESPONSE' and obj.get('status') == 'DONE':
                        for tc in (obj.get('tool_calls') or []):
                            if isinstance(tc, dict):
                                turn_tools.append(f"{tc.get('name')}: {json.dumps(tc.get('arguments') or {}, ensure_ascii=False)[:180]}")
                    if target_step is not None and step_idx >= target_step:
                        break
                prior_users = all_users[-3:-1] if len(all_users) >= 2 else []
                tools_used = turn_tools[:20]
            else:
                current_turn = None
                valid_session = False
                all_users_before = []
                turn_tools = []
                for raw_line in lines:
                    if not raw_line.strip():
                        continue
                    try:
                        obj = json.loads(raw_line)
                    except ValueError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    kind = obj.get('type')
                    payload = obj.get('payload') or {}
                    if not isinstance(payload, dict):
                        continue
                    if kind == 'session_meta':
                        if payload.get('id') != session:
                            break
                        valid_session = True
                    elif kind == 'turn_context' or (kind == 'event_msg' and payload.get('type') == 'task_started'):
                        current_turn = payload.get('turn_id', current_turn)
                    elif kind == 'response_item':
                        ptype = payload.get('type')
                        if ptype == 'message' and payload.get('role') == 'user':
                            txt = '\n'.join(
                                x.get('text', '') for x in payload.get('content', [])
                                if isinstance(x, dict) and x.get('type') in ('input_text', 'output_text', 'text')
                            )
                            if txt and current_turn != turn and not is_auto_suggestion(txt):
                                all_users_before.append(strip_noise(txt, prior_limit))
                        elif current_turn == turn and ptype in ('function_call', 'custom_tool_call', 'local_shell_call'):
                            name = payload.get('name') or ptype
                            arg_raw = payload.get('arguments') or payload.get('input') or payload.get('action') or ''
                            if isinstance(arg_raw, dict):
                                arg_str = json.dumps(arg_raw, ensure_ascii=False)
                            else:
                                arg_str = str(arg_raw)
                            turn_tools.append(f'{name}: {arg_str[:180]}')
                    elif current_turn == turn and kind == 'event_msg' and payload.get('type') == 'task_complete':
                        break
                if valid_session:
                    prior_users = all_users_before[-2:]
                    tools_used = turn_tools[:20]
        except Exception:
            pass

    return {
        'auto_suggestion': is_auto_suggestion(prompt),
        'prior_user_context': prior_users,
        'tools_and_files_used': tools_used,
        'prompt_clean': strip_noise(prompt, prompt_limit),
        'answer_clean': strip_noise(answer, answer_limit),
    }


STAGE1_SCHEMA = {
    'type': 'object',
    'properties': {
        'items': {
            'type': 'array',
            'items': {
                'type': 'object',
                'properties': {
                    'seq': {'type': 'integer'},
                    'action': {'type': 'string', 'enum': ['skip', 'record']},
                    'topic': {'type': 'string'},
                    'intent_context': {'type': 'string'},
                    'processing_context': {'type': 'string'},
                    'user_quotes': {'type': 'array', 'items': {'type': 'string'}},
                    'outcomes': {'type': 'string'},
                    'open_items': {'type': 'string'},
                    'reason': {'type': 'string'},
                },
                'required': [
                    'seq', 'action', 'topic', 'intent_context', 'processing_context',
                    'user_quotes', 'outcomes', 'open_items', 'reason'
                ],
                'additionalProperties': False,
            },
        },
    },
    'required': ['items'],
    'additionalProperties': False,
}


def stage1_schema(with_targets=False):
    if not with_targets:
        return STAGE1_SCHEMA
    import copy
    schema = copy.deepcopy(STAGE1_SCHEMA)
    item = schema['properties']['items']['items']
    item['properties']['target_docs'] = {'type': 'array', 'items': {'type': 'string'}}
    item['required'] = item['required'] + ['target_docs']
    return schema


def rule_skip(digest_obj, changed_files):
    prompt, answer = digest_obj['prompt_clean'].strip(), digest_obj['answer_clean'].strip()
    return (changed_files == 0 and len(prompt) <= RULE_SKIP_PROMPT_CHARS and len(answer) <= RULE_SKIP_ANSWER_CHARS
            and bool(SMALLTALK_RE.match(prompt)) and not DECISION_RE.search(prompt) and not RESULT_RE.search(answer))


def compress_turns_stage1(rpc, cwd, items, artifacts_by_seq=None, explosive_mode=False, timeout=120, catalog=None):
    """Run Stage 1 AI compaction/gate on a bounded list of turns.

    Returns ({seq: card_dict}, usage).
    """
    artifacts_by_seq = artifacts_by_seq or {}
    cards = {}
    to_model = []

    for row in items:
        digest_obj = extract_turn_context(
            row.get('transcript'), row.get('session'), row.get('turn'),
            row.get('prompt', ''), row.get('answer', ''), explosive_mode=explosive_mode
        )
        if digest_obj['auto_suggestion'] and not artifacts_by_seq.get(row['seq']):
            cards[row['seq']] = {
                'seq': row['seq'],
                'action': 'skip',
                'topic': 'app-suggestion',
                'intent_context': 'App-generated prompt suggestion',
                'processing_context': '',
                'user_quotes': [],
                'outcomes': '',
                'open_items': '',
                'reason': 'App-generated composer/overview suggestion; no human decision',
                'target_docs': [],
            }
            continue
        if not explosive_mode and rule_skip(digest_obj, len(artifacts_by_seq.get(row['seq'], []))):
            cards[row['seq']] = {
                'seq': row['seq'], 'action': 'skip', 'topic': 'short-exchange',
                'intent_context': '', 'processing_context': '', 'user_quotes': [],
                'outcomes': '', 'open_items': '', 'target_docs': [],
                'reason': 'rule: short exchange without decision wording or file changes',
            }
            continue
        to_model.append({
            'seq': row['seq'],
            'session': row.get('session'),
            'turn': row.get('turn'),
            'status': row.get('status'),
            'prior_user_context': digest_obj['prior_user_context'],
            'tools_and_files_used': digest_obj['tools_and_files_used'],
            'prompt': digest_obj['prompt_clean'],
            'answer': digest_obj['answer_clean'],
            'changed_files_count': len(artifacts_by_seq.get(row['seq'], [])),
            'changed_files': [a.get('path') for a in artifacts_by_seq.get(row['seq'], [])[:10]],
        })

    if not to_model:
        return cards, None

    instructions = (
        'You are Stage 1 KB Intake Compactor (gpt-6.2-sol). '
        'For each turn in the input array, decide whether it should be skipped or recorded into the project KB, '
        'and compress the context so Stage 2 KB Maintenance avoids misjudgments.\n'
        'Rules:\n'
        '1. action="skip" ONLY when the turn is pure chitchat, a simple status/read-only lookup with zero new decisions, '
        'zero corrections, zero new technical findings, and changed_files_count==0.\n'
        '2. action="record" whenever there is ANY user decision, correction, preference, policy rule, bug root-cause, '
        'implementation/deployment result, architecture/process change, or resumable unfinished task.\n'
        '3. intent_context: Why the user asked this (connecting prior_user_context if present).\n'
        '4. processing_context: Which files, tools, DBs, or evidence the assistant checked while handling this turn.\n'
        '5. user_quotes: Preserve 0-3 short verbatim user phrases (<=160 chars each) for critical decisions/constraints.\n'
        '6. Write concise Korean summaries. Return one item for every input seq.'
    )
    if catalog:
        instructions += (
            '\n7. target_docs: for record items, 1-2 paths copied exactly from the KB catalog below whose current state '
            'this turn changes: the topic document first, then a meeting, status or follow-up document that tracks the '
            'same tasks if the turn completes, adds or reassigns one of them. Use [] when no listed document fits '
            '(a new topic). Skip items use [].'
            '\n\nKB catalog (path | title | summary):\n' +
            '\n'.join(f"{c['path']} | {c['title']} | {c['summary']}" for c in catalog))
    usages = []
    for start in range(0, len(to_model), STAGE1_CHUNK_TURNS):
        chunk = to_model[start:start + STAGE1_CHUNK_TURNS]
        if start:
            # Each chunk gets its own time budget on the same app-server process.
            rpc.started_at = time.monotonic()
            rpc.deadline = rpc.started_at + timeout
        payload_text = json.dumps({'turns': chunk}, ensure_ascii=False)
        result = rpc.compact_stage1(cwd, instructions + '\n\nInput:\n' + payload_text, stage1_schema(bool(catalog)), timeout=timeout)
        for card in result.get('items', []):
            cards[card['seq']] = card
        usages.append(rpc.usage)
    return cards, (usages[0] if len(usages) == 1 else usages)
