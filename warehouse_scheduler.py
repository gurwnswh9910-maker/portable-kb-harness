"""Explicit, user-owned OS wake-up for the KB warehouse; never grants hook trust."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import tomllib
from xml.sax.saxutils import escape

from warehouse import home_path
from kb_hooks import write_json


def identity(home):
    return 'CodexKBWarehouse-' + hashlib.sha256(str(home).encode()).hexdigest()[:16]


def control_fingerprint(home):
    """Only this package's definitions/trust and global hook switches matter."""
    from scope_guard import check
    check(home)
    check(home/'config.toml');check(home/'hooks.json')
    config=tomllib.loads((home/'config.toml').read_text(encoding='utf-8-sig'))
    if config.get('features',{}).get('hooks') is not True:
        raise ValueError('Codex hooks feature is disabled or unspecified')
    hooks=json.loads((home/'hooks.json').read_text(encoding='utf-8-sig'))
    if hooks.get('enabled',True) is False:raise ValueError('User hooks are disabled')
    state=config.get('hooks',{}).get('state',{})
    owned=[]
    for event,native in [('SessionStart','session_start'),('UserPromptSubmit','user_prompt_submit'),('Stop','stop')]:
        found=[]
        for group_index,group in enumerate(hooks.get('hooks',{}).get(event,[])):
            for hook_index,handler in enumerate(group.get('hooks',[])):
                if 'portable-kb-hooks' in handler.get('command',''):
                    key=f'{home / "hooks.json"}:{native}:{group_index}:{hook_index}'
                    found.append({'key':key,'handler':handler,'group':{k:v for k,v in group.items() if k!='hooks'},
                                  'state':state.get(key)})
        if len(found)!=1:raise ValueError('Expected one package hook: '+event)
        owned.extend(found)
    global_settings={k:v for k,v in config.get('hooks',{}).items() if k!='state'}
    return hashlib.sha256(json.dumps([owned,global_settings],sort_keys=True,ensure_ascii=True).encode()).hexdigest()


def fingerprint(home):
    """Record the package version for compatibility with older schedulers."""
    from scope_guard import check
    control=control_fingerprint(home)
    package=home/'hooks/portable-kb-hooks'
    from install import PACKAGE_FILES
    files=[]
    for name in PACKAGE_FILES:
        p=package/name;check(p)
        files.append((name,hashlib.sha256(p.read_bytes()).hexdigest()))
    for name in ('kb-reviewer','kb-lookup'):
        p=package/'skills'/name/'SKILL.md';check(p)
        files.append((str(p.relative_to(package)),hashlib.sha256(p.read_bytes()).hexdigest()))
    return hashlib.sha256(json.dumps([control,files],
        sort_keys=True,ensure_ascii=True).encode()).hexdigest()


def authorized(home):
    try:
        from scope_guard import check
        p=home/'kb-warehouse/scheduler.json';check(p)
        saved=json.loads(p.read_text(encoding='utf-8'))
        return saved.get('enabled') is True and saved.get('control_hash')==control_fingerprint(home)
    except (OSError,ValueError,TypeError,KeyError,AttributeError):return False


def notice(con):
    """Check current authorization without starting a model or scheduler process."""
    if authorized(home_path()):return ''
    count=con.execute("SELECT count(*) FROM turns WHERE status NOT IN ('completed','ignored')").fetchone()[0]
    return f' KB warehouse inactive or re-enable required; {count} unprocessed turns retained. Check warehouse_scheduler.py status/enable.'


def verify_trust(home):
    """Ask the installed Codex runtime; no model turn and no trust mutation."""
    from rpc import RPC
    from runtime_slots import RuntimeSlot
    control_fingerprint(home)  # Do not override a disabled feature even for this probe.
    cfg=json.loads((home/'hooks.json').read_text(encoding='utf-8-sig'))
    expected={}
    names={'SessionStart':'sessionStart','UserPromptSubmit':'userPromptSubmit','Stop':'stop'}
    for event,native in names.items():
        handlers=[h for g in cfg.get('hooks',{}).get(event,[]) for h in g.get('hooks',[])
                  if 'portable-kb-hooks' in h.get('command','')]
        if len(handlers)!=1:raise ValueError('Expected one package hook: '+event)
        expected[native]=handlers[0].get('commandWindows',handlers[0]['command']) if os.name=='nt' else handlers[0]['command']
    slot=RuntimeSlot(time.monotonic()+1,kind='maintenance',wait=False)
    try:
        with (home/'kb-warehouse/trust-check.log').open('a',encoding='utf-8') as log:
            client=RPC(log,{'features.hooks':True},timeout=20,slot=slot)
            try:result=client.call('hooks/list',{'cwds':[str(home)]},timeout=10)
            finally:client.close()
    finally:slot.close()
    rows=result.get('data',[])
    if not rows or any(r.get('errors') for r in rows):raise ValueError('Native hook trust unavailable')
    hooks=[h for r in rows for h in r.get('hooks',[]) if Path(h.get('sourcePath',''))==home/'hooks.json']
    for event,command in expected.items():
        found=[h for h in hooks if h.get('eventName')==event and h.get('command')==command]
        if len(found)!=1 or found[0].get('enabled') is not True or found[0].get('trustStatus')!='trusted':
            raise ValueError('Trust and enable package hooks in Codex /hooks first: '+event)


def windows_xml(home, executable, script, user):
    args=subprocess.list2cmdline(['-X','utf8',str(script),'tick','--home',str(home)])
    return f'''<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
<Triggers><TimeTrigger><Repetition><Interval>PT5M</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition><StartBoundary>2026-01-01T00:00:00</StartBoundary><Enabled>true</Enabled></TimeTrigger></Triggers>
<Principals><Principal id="Author"><UserId>{escape(user)}</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
<Settings><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy><DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries><StopIfGoingOnBatteries>false</StopIfGoingOnBatteries><StartWhenAvailable>true</StartWhenAvailable><ExecutionTimeLimit>PT12M</ExecutionTimeLimit><Hidden>true</Hidden></Settings>
<Actions Context="Author"><Exec><Command>{escape(str(executable))}</Command><Arguments>{escape(args)}</Arguments><WorkingDirectory>{escape(str(script.parent))}</WorkingDirectory></Exec></Actions></Task>'''


def register_os(home):
    """Explicit install action; generated files are limited to this home identity."""
    folder=home/'kb-warehouse';script=home/'hooks/portable-kb-hooks/warehouse_scheduler.py'
    from scope_guard import check
    check(folder);check(script)
    name=identity(home)
    if os.name=='nt':
        exe=Path(sys.executable).with_name('pythonw.exe')
        if not exe.is_file():raise RuntimeError('pythonw.exe is required for hidden scheduled execution')
        user=subprocess.run(['whoami'],capture_output=True,text=True,check=True).stdout.strip()
        existing=subprocess.run(['schtasks','/Query','/TN',name,'/XML'],capture_output=True)
        if existing.returncode==0:
            import xml.etree.ElementTree as ET
            # Refuse to replace an unrelated task even if its name collides.
            task=ET.fromstring(existing.stdout.decode('utf-8-sig',errors='replace'))
            command=task.find('.//{*}Command');arguments=task.find('.//{*}Arguments')
            if command is None or arguments is None or str(script) not in (arguments.text or ''):
                raise ValueError('Existing task is not owned by this warehouse')
        xml=folder/'task.xml';xml.write_text(windows_xml(home,exe,script,user),encoding='utf-16')
        subprocess.run(['schtasks','/Create','/TN',name,'/XML',str(xml),'/F'],check=True,capture_output=True)
    elif sys.platform=='darwin':
        import plistlib
        p=Path.home()/'Library/LaunchAgents'/('local.'+name+'.plist');check(p)
        if p.exists() and str(script) not in plistlib.loads(p.read_bytes()).get('ProgramArguments',[]):
            raise ValueError('Existing LaunchAgent is not owned by this warehouse')
        p.parent.mkdir(parents=True,exist_ok=True)
        p.write_bytes(plistlib.dumps({'Label':'local.'+name,'ProgramArguments':[sys.executable,'-X','utf8',str(script),'tick','--home',str(home)],'StartInterval':300,'RunAtLoad':True}))
        subprocess.run(['launchctl','bootout','gui/'+str(os.getuid())+'/local.'+name],capture_output=True)
        subprocess.run(['launchctl','bootstrap','gui/'+str(os.getuid()),str(p)],check=True,capture_output=True)
    else:
        # systemd escaping is not shell quoting.
        def q(s):return '"'+str(s).replace('\\','\\\\').replace('"','\\"').replace('%','%%').replace('\n','\\n').replace('\r','\\r')+'"'
        folder=Path.home()/'.config/systemd/user';check(folder);folder.mkdir(parents=True,exist_ok=True)
        service=folder/(name+'.service');timer=folder/(name+'.timer');check(service);check(timer)
        if service.exists() and q(script) not in service.read_text(encoding='utf-8'):
            raise ValueError('Existing user service is not owned by this warehouse')
        (folder/(name+'.service')).write_text('[Unit]\nDescription=Codex KB warehouse\n[Service]\nType=oneshot\nExecStart='+
            ' '.join(q(s) for s in [sys.executable,'-X','utf8',script,'tick','--home',home])+'\nTimeoutStartSec=720\n',encoding='utf-8')
        (folder/(name+'.timer')).write_text('[Unit]\nDescription=Codex KB warehouse wake\n[Timer]\nOnBootSec=60\nOnUnitActiveSec=300\nPersistent=true\n[Install]\nWantedBy=timers.target\n',encoding='utf-8')
        subprocess.run(['systemctl','--user','daemon-reload'],check=True,capture_output=True)
        subprocess.run(['systemctl','--user','enable','--now',name+'.timer'],check=True,capture_output=True)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('action',choices=['enable','disable','status','tick'])
    p.add_argument('--home')
    args=p.parse_args()
    if args.home:os.environ['CODEX_HOME']=args.home
    home=home_path();folder=home/'kb-warehouse'
    from scope_guard import check
    check(folder);folder.mkdir(parents=True,exist_ok=True)
    state=folder/'scheduler.json'
    try:
        if args.action=='enable':
            verify_trust(home)
            receipt={'enabled':False,'fingerprint':fingerprint(home),'control_hash':control_fingerprint(home),
                     'enabled_at':time.time(),'name':identity(home)}
            write_json(state,receipt)
            register_os(home)
            receipt['enabled']=True;write_json(state,receipt)
        elif args.action=='disable':
            write_json(state,{'enabled':False,'name':identity(home)})
            # Keep the harmless wake registered: disabled ticks start no model.
        elif args.action=='tick':
            from warehouse import tick
            started=time.time()
            with (folder/'dispatcher.log').open('a',encoding='utf-8') as log:
                from contextlib import redirect_stdout,redirect_stderr
                with redirect_stdout(log),redirect_stderr(log):
                    result=tick();write_json(folder/'last-pass.json',{'time':time.time(),'started':started,
                        'pid':os.getpid(),'command':[sys.executable,*sys.argv],**result})
            return 0
        result={'authorized':authorized(home),'name':identity(home),'state':str(state)}
        if args.action=='status':
            for key in ('last-pass','last-error'):
                p=folder/(key+'.json');check(p)
                if p.is_file():result[key]=json.loads(p.read_text(encoding='utf-8'))
        print(json.dumps(result))
        return 0
    except Exception as exc:
        write_json(folder/'last-error.json',{'time':time.time(),'error':str(exc)})
        if sys.stderr:print(str(exc),file=sys.stderr)
        return 1


if __name__=='__main__':raise SystemExit(main())
