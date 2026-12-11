"""Cross-process limits for this user's KB model runtimes, not the main chat."""
import json
import os
from pathlib import Path
import time


class SlotUnavailable(Exception):
    """Periodic work stays in its database instead of waiting in a process."""


class RuntimeSlot:
    # Fixed across projects so separate settings cannot accidentally bypass the cap.
    capacity = 2

    def __init__(self, deadline, cancel=None, kind='lookup', *, wait=True):
        if kind not in ('lookup', 'maintenance'):
            raise ValueError('Unknown KB runtime kind')
        self.handle = None
        self.index = None
        started = time.monotonic()
        folder = Path(os.environ.get('CODEX_HOME', Path.home()/'.codex'))/'kb-runtime-slots'
        folder.mkdir(parents=True, exist_ok=True)
        while True:
            if cancel:
                cancel()
            if time.monotonic() >= deadline:
                raise TimeoutError('KB runtime queue exceeded total time budget')
            # Background writes cannot occupy the foreground's reserved slot.
            for index in ((1,) if kind == 'maintenance' else range(self.capacity)):
                handle = (folder/('slot-'+str(index)+'.lock')).open('a+b')
                try:
                    handle.seek(0)
                    if os.name == 'nt':
                        import msvcrt
                        if (folder/('slot-'+str(index)+'.lock')).stat().st_size == 0:
                            handle.write(b'0'); handle.flush(); handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except (BlockingIOError, PermissionError):
                    handle.close()
                    continue
                except BaseException:
                    handle.close()
                    raise
                self.handle = handle
                self.index = index
                self.wait_seconds = time.monotonic()-started
                try:
                    (folder/('slot-'+str(index)+'.json')).write_text(json.dumps({
                        'pid': os.getpid(), 'kind': kind, 'acquired_at': time.time(),
                        'wait_seconds': self.wait_seconds}), encoding='utf-8')
                except BaseException:
                    self.close()
                    raise
                return
            if not wait:
                raise SlotUnavailable('KB runtime slots occupied; work remains queued')
            time.sleep(min(.1, max(0, deadline-time.monotonic())))

    def close(self):
        if self.handle is not None:
            handle=self.handle
            self.handle = None
            try:
                if os.name=='nt':
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(),msvcrt.LK_UNLCK,1)
                else:
                    import fcntl
                    fcntl.flock(handle,fcntl.LOCK_UN)
            finally:
                handle.close()  # Process death still releases ownership through the OS.
