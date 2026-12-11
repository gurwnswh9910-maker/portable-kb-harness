"""Offline install smoke check. No model calls or real-project mutations."""
import argparse
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile


def verify(home):
    cfg=json.loads((home/'hooks.json').read_text(encoding='utf-8-sig'))
    target=home/'hooks/portable-kb-hooks'
    from install import PACKAGE_FILES
    from kb_hooks import VERSION
    for name in (*PACKAGE_FILES, 'runtime.json', 'skills/kb-reviewer/SKILL.md', 'skills/kb-lookup/SKILL.md'):
        if not (target/name).is_file():raise RuntimeError('Missing installed file: '+name)
    if not (home/'skills/kb-reviewer/SKILL.md').is_file():raise RuntimeError('Reviewer skill missing')
    if not (home/'skills/kb-lookup/scripts/lookup.py').is_file():raise RuntimeError('Lookup skill missing')
    with tempfile.TemporaryDirectory(prefix='hook-install-check-') as tmp:
        root=Path(tmp)
        # This smoke check verifies registration without spending a model call.
        (root/'.kb-review.json').write_text('{"recall":false,"change_notifications":false}',encoding='utf-8')
        (root/'knowledge_base').mkdir()
        (root/'knowledge_base/README.md').write_text('# Sample\n',encoding='utf-8')
        env=os.environ.copy();env['CODEX_HOME']=str(home);env.pop('KB_REVIEW_WORKER',None)
        env.pop('KB_STEERING_URL',None);env.pop('KB_STEERING_TOKEN',None)
        from scope_guard import project_allowed
        # A machine may deliberately exclude temporary folders. Do not change its policy.
        saved_home=os.environ.get('CODEX_HOME')
        try:
            os.environ['CODEX_HOME']=str(home)
            included=project_allowed(tmp)
        finally:
            if saved_home is None:os.environ.pop('CODEX_HOME',None)
            else:os.environ['CODEX_HOME']=saved_home
        if not included:
            return {'offline_install_check':'registration_only','reason':'Machine scope excludes the temporary test project',
                    'hook_trust':'not_checked','model_review':'not_run'}
        for event in ('SessionStart','UserPromptSubmit','Stop'):
            handlers=[h for g in cfg.get('hooks',{}).get(event,[]) for h in g.get('hooks',[])
                      if 'portable-kb-hooks' in h.get('command','')]
            if len(handlers)!=1:raise RuntimeError('Expected one registered handler for '+event)
            if event=='Stop':continue
            h=handlers[0]
            command=(['powershell.exe','-NoProfile','-NonInteractive','-Command',h.get('commandWindows',h['command'])]
                     if os.name=='nt' else shlex.split(h['command']))
            p=subprocess.run(command,input=json.dumps({'hook_event_name':event,'cwd':tmp,
                'session_id':'synthetic-check','turn_id':'synthetic-turn','prompt':'continue'}),
                capture_output=True,text=True,encoding='utf-8',env=env,timeout=15)
            if p.returncode:raise RuntimeError('Hook command failed: '+p.stderr[:300])
            context=json.loads(p.stdout).get('hookSpecificOutput',{}).get('additionalContext','')
            if ('KB review '+VERSION) not in context:raise RuntimeError('Missing version context')
            if h.get('async') or h.get('timeout') != 10:
                raise RuntimeError('Reminder hook must be synchronous and short, with no selector wait')
            if '$kb-lookup' not in context:raise RuntimeError('Missing lookup skill routing')
    return {'offline_install_check':'passed','hook_trust':'not_checked',
            'model_review':'not_run','next':'Review /hooks and test a real local Codex chat.'}


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--codex-home',default=os.environ.get('CODEX_HOME',str(Path.home()/'.codex')))
    args=parser.parse_args()
    try:print(json.dumps(verify(Path(args.codex_home).expanduser().resolve())))
    except Exception as exc:
        print(json.dumps({'offline_install_check':'failed','error':str(exc)}));sys.exit(1)

