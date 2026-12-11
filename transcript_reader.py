"""Stream one captured transcript through its verified turn boundary."""
from collections import deque
import hashlib
import io
import json
from pathlib import Path
import time
from scope_guard import check

MAX_SCAN_BYTES = 512_000_000
# Tool results can contain screenshots and other large inline data.
MAX_LINE_BYTES = 32_000_000
MAX_SCAN_SECONDS = 15
MAX_CONTEXT_CHARS = 160_000


def read_conversation(captured, session, target, budget=MAX_SCAN_BYTES, on_bytes=None):
    source=Path(captured)
    if not source.exists() and source.suffix=='.jsonl':
        source=Path(str(source)+'.zst')
    check(str(source))
    if '.history' in [x.casefold() for x in source.parts]:
        raise ValueError('History paths are not transcript sources')
    if source.suffix=='.zst':
        try:
            from compression import zstd
        except ImportError:
            try:
                import zstandard as zstd
            except ImportError as exc:
                raise ValueError('Compressed transcript requires Python 3.14+ or installed zstandard; source retained') from exc
        stream=io.BufferedReader(zstd.open(source,'rb'))
    else:
        stream=source.open('rb')
    digest=hashlib.sha256();scanned=0;chars=0;count=0;entries=deque()
    valid_session=False;reached=False;current=None;started=time.monotonic()
    with stream:
        number=0
        while True:
            if time.monotonic()-started>MAX_SCAN_SECONDS:
                raise ValueError('Transcript scan time budget exceeded; source retained')
            line=stream.readline(min(MAX_LINE_BYTES+1,max(1,budget-scanned+1)))
            if not line:break
            number+=1;scanned+=len(line);digest.update(line)
            if on_bytes:on_bytes(len(line))
            if scanned>budget:raise ValueError('Transcript decoded scan budget exceeded; source retained')
            if len(line)>MAX_LINE_BYTES:raise ValueError('Transcript record exceeds bounded line limit')
            try:obj=json.loads(line)
            except (ValueError,UnicodeDecodeError):continue
            if not isinstance(obj,dict):continue
            payload=obj.get('payload',{})
            if not isinstance(payload,dict):continue
            kind=obj.get('type')
            if kind=='session_meta':
                if payload.get('id')!=session:raise ValueError('Transcript session identity mismatch')
                valid_session=True
            if kind=='turn_context' or kind=='event_msg' and payload.get('type')=='task_started':
                current=payload.get('turn_id',current)
            if kind=='response_item' and payload.get('type')=='message' and payload.get('role') in ('user','assistant'):
                text='\n'.join(x.get('text','') for x in payload.get('content',[]) if isinstance(x,dict) and x.get('type') in ('input_text','output_text','text'))
                if text:
                    count+=1;entries.append({'line':number,'turn':current,'role':payload['role'],'text':text});chars+=len(text)
                    while entries and (chars>MAX_CONTEXT_CHARS or len(entries)>4096):chars-=len(entries.popleft()['text'])
            if kind=='event_msg' and payload.get('type') in ('task_complete','turn_aborted') and payload.get('turn_id')==target:
                reached=True;break
    if not valid_session or not reached:
        raise ValueError('Transcript session identity or requested completed turn boundary not established')
    return {'source_path':str(source),'sha256':digest.hexdigest(),'hash_scope':'decoded_prefix_through_turn',
            'bytes_scanned':scanned,'messages':list(entries),'truncated':len(entries)<count,'through_turn':target}
