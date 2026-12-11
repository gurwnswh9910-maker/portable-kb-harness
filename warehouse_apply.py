"""Replay an already validated edit plan without re-running the model."""
import json
import os
import subprocess
import sys


def resume(root,cfg,folder):
    import kb_hooks as k
    journal=json.loads((folder/'journal.json').read_text(encoding='utf-8'))
    if journal.get('version')!=2 or journal.get('kb')!=cfg['kb']:
        raise RuntimeError('Legacy or different-KB journal requires manual inspection')
    accepted=folder/'accepted-report.json'
    if k.digest(accepted.read_bytes())!=journal['report_hash']:
        raise RuntimeError('Accepted report changed; recovery halted')
    manager=k.safe_path(root,cfg['kb']+'/90_관리/kb.py')
    if journal['phase'] not in ('files_applied','completed'):
        current_manager=k.digest(manager.read_bytes()) if manager.is_file() else None
        if current_manager!=journal.get('manager_hash'):
            raise RuntimeError('KB manager changed during apply')
        if manager.is_file() and journal['phase']=='index_started' and not cfg.get('manager_replay_safe',False):
            raise RuntimeError('Custom KB manager replay safety unconfirmed; manual inspection required')
    planned=[];seen=set()
    for change in journal['changes']:
        rel=change['path'];p=k.safe_path(root,rel)
        if not p.is_relative_to(k.safe_path(root,cfg['kb'])) or p.suffix.lower()!='.md' or rel in seen:
            raise ValueError('Invalid recovery write target')
        seen.add(rel)
        index=change['index']
        if type(index) is not int or index<0:raise ValueError('Invalid recovery index')
        raw=(folder/f'{index}.after').read_bytes()
        if k.digest(raw)!=change['after']:raise RuntimeError('Saved after image changed')
        if change['before'] is not None and k.digest((folder/f'{index}.before').read_bytes())!=change['before']:
            raise RuntimeError('Saved before image changed')
        current=k.digest(p.read_bytes()) if p.exists() else None
        if current not in (change['before'],change['after']):
            raise RuntimeError('Concurrent document change; recovery will not overwrite: '+rel)
        planned.append((p,raw,change,current))
    # Preflight ALL files before resuming any remaining replacement.
    for p,raw,change,current in planned:
        if current!=change['after']:
            # Recheck immediately before replacing; cooperating writers hold apply.lock.
            if (k.digest(p.read_bytes()) if p.exists() else None)!=change['before']:
                raise RuntimeError('Concurrent document change before recovery replace: '+change['path'])
            p.parent.mkdir(parents=True,exist_ok=True)
            temp=p.with_name(p.name+'.'+folder.name+'.tmp')
            with temp.open('wb') as stream:
                stream.write(raw);stream.flush();os.fsync(stream.fileno())
            os.replace(temp,p)
        if change['path'] not in journal['applied']:
            journal['applied'].append(change['path'])
            k.write_json(folder/'journal.json',journal)
    if journal['phase'] in ('files_applied','completed'):
        return journal
    if planned:
        if manager.is_file():
            journal['phase']='index_started';k.write_json(folder/'journal.json',journal)
            result=subprocess.run([sys.executable,'-X','utf8',str(manager),'refresh'],capture_output=True,
                                  text=True,encoding='utf-8',timeout=30)
            if result.returncode:raise RuntimeError('Custom KB index refresh failed: '+result.stderr[:400])
        else:
            journal['phase']='index_started';k.write_json(folder/'journal.json',journal)
            k.refresh_catalog(root,cfg)
    journal['phase']='files_applied';k.write_json(folder/'journal.json',journal)
    return journal


def _refresh_index(root,cfg):
    import kb_hooks as k
    manager=k.safe_path(root,cfg['kb']+'/90_관리/kb.py')
    if manager.is_file():
        result=subprocess.run([sys.executable,'-X','utf8',str(manager),'refresh'],capture_output=True,
                              text=True,encoding='utf-8',timeout=30)
        if result.returncode:raise RuntimeError('Custom KB index refresh failed: '+result.stderr[:400])
    else:
        k.refresh_catalog(root,cfg)


def rollback(root,cfg,folder):
    """Undo a saved plan that could not finish, restoring before-images only where a file
    still matches this plan. A file changed by someone else stops the rollback untouched."""
    import kb_hooks as k
    journal=json.loads((folder/'journal.json').read_text(encoding='utf-8'))
    if journal.get('version')!=2 or journal.get('kb')!=cfg['kb']:
        raise RuntimeError('Legacy or different-KB journal requires manual inspection')
    targets=[];seen=set()
    for change in journal['changes']:
        rel=change['path'];p=k.safe_path(root,rel)
        if not p.is_relative_to(k.safe_path(root,cfg['kb'])) or p.suffix.lower()!='.md' or rel in seen:
            raise ValueError('Invalid rollback target')
        seen.add(rel)
        current=k.digest(p.read_bytes()) if p.exists() else None
        if current==change['before']:
            continue
        if current!=change['after']:
            raise RuntimeError('Concurrent document change; rollback will not overwrite: '+rel)
        before=None
        if change['before'] is not None:
            before=(folder/f"{change['index']}.before").read_bytes()
            if k.digest(before)!=change['before']:raise RuntimeError('Saved before image changed')
        targets.append((p,before))
    for p,before in targets:
        if before is None:
            p.unlink()
        else:
            temp=p.with_name(p.name+'.'+folder.name+'.rollback.tmp')
            with temp.open('wb') as stream:
                stream.write(before);stream.flush();os.fsync(stream.fileno())
            os.replace(temp,p)
    if targets:
        _refresh_index(root,cfg)
    journal['phase']='rolled_back';journal['rolled_back']=[str(p) for p,_ in targets]
    k.write_json(folder/'journal.json',journal)
    return journal
