"""Cancel only an obsolete prompt's selector, never its parent or KB reviewer."""
import contextlib
import datetime
import hashlib
import json
from pathlib import Path
import time
from rpc import SelectionCancelled


def signal_path(state, session):
    return Path(state)/'answer-ended'/(hashlib.sha256(session.encode()).hexdigest()+'.json')


def mark_answer_ended(state, session, turn):
    from kb_hooks import write_json
    write_json(signal_path(state, session), {'turn':turn,'ended':time.time()})


class Cancellation:
    def __init__(self, state, session, turn, started, transcript=None, probe=None):
        self.signal=signal_path(state,session)
        self.turn=turn; self.started=started; self.probe=probe
        self.transcript=Path(transcript) if transcript else None
        self.next_probe=time.monotonic()+.5
        self.offset=None; self.partial=b''; self.reason=None; self.transcript_turn=None

    def check(self):
        if self.reason:
            raise SelectionCancelled(self.reason)
        if self.signal.exists():
            try:
                signal=json.loads(self.signal.read_text(encoding='utf-8'))
                if signal.get('turn')==self.turn and signal.get('ended',0)>=self.started:
                    self.reason='answer_finished'
            except (OSError,ValueError):
                pass
        # Read only new rollout bytes. The initial tail covers an answer emitted
        # before this selector acquired its lock; prior-turn finals are excluded
        # by timestamp and explicit turn identity.
        if not self.reason and self.transcript and self.transcript.is_file():
            with self.transcript.open('rb') as stream:
                size=stream.seek(0,2)
                initial=self.offset is None or self.offset>size
                if initial:
                    self.offset=max(0,size-262144);self.partial=b''
                stream.seek(self.offset)
                chunk=stream.read(1048576);self.offset=stream.tell()
            if initial and self.offset-len(chunk)>0:
                chunk=chunk.partition(b'\n')[2]
            lines=(self.partial+chunk).split(b'\n');self.partial=lines.pop()
            for line in lines:
                try:
                    event=json.loads(line);p=event.get('payload',{})
                    if event.get('type')=='turn_context':self.transcript_turn=p.get('turn_id')
                    when=datetime.datetime.fromisoformat(event['timestamp'].replace('Z','+00:00')).timestamp()
                    if when<self.started:continue
                    source_turn=event.get('metadata',{}).get('retained_source',{}).get('id',{}).get('turn_id') or self.transcript_turn
                    final=(event.get('type')=='response_item' and p.get('type')=='message'
                           and p.get('role')=='assistant' and p.get('phase')=='final_answer' and source_turn==self.turn)
                    ended=(event.get('type')=='event_msg' and p.get('type') in ('task_complete','turn_aborted')
                           and p.get('turn_id')==self.turn)
                    if final or ended:self.reason='answer_finished';break
                except (ValueError,KeyError,TypeError):
                    continue
        if not self.reason and self.probe and time.monotonic()>=self.next_probe:
            scope=self.probe();self.next_probe=time.monotonic()+.5
            if scope.get('status')!='active':
                if scope.get('error') in ('Originating turn is no longer active','Originating prompt no longer matches','User input has changed'):
                    self.reason='origin_superseded'
                else:
                    raise RuntimeError('Cancellation scope check failed: '+str(scope))
        if self.reason:
            raise SelectionCancelled(self.reason)

    @contextlib.contextmanager
    def acquire(self, path):
        from kb_hooks import lock
        # Cancel while queued too; a newer prompt must not wait for an obsolete
        # blocking OS-lock acquisition to finish its full retry interval.
        while True:
            self.check()
            manager=lock(path,blocking=False)
            try:manager.__enter__()
            except BlockingIOError:
                time.sleep(.1);continue
            break
        try:
            self.check()
            yield
        finally:
            manager.__exit__(None,None,None)
