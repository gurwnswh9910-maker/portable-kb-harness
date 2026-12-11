"""Install portable hooks for this user. Never changes hook trust decisions."""
import argparse
import base64
import datetime
import json
import os
from pathlib import Path
import shutil
import sys

SOURCE = Path(__file__).resolve().parent
PACKAGE_FILES = ('warehouse.py','warehouse_apply.py','warehouse_worker.py','warehouse_scheduler.py','warehouse_lookup.py',
                 'focused_review.py','intake_compactor.py','freshness_check.py','multi_agent_intake.py','runtime_slots.py', 'kb_lookup.py', 'lookup_input.py', 'kb_structure.py', 'context_selection.py', 'navigation_context.py', 'bulk_context.py',
                 'parallel_context.py', 'conversation_context.py', 'kb_hooks.py', 'rpc.py', 'recall.py', 'install.py', 'README.md',
                 'verify_install.py', 'scope_guard.py', 'scope.example.json', 'start_codex.py',
                 'local_reader.py', 'transcript_reader.py', 'provenance.py', 'context_injection.py', 'ai_context.py',
                 'change_delivery.py', 'change_selection.py', 'project_boundary.py', 'artifact_registry.py',
                 'steering_bridge.py', 'async_context.py', 'context_cancel.py', 'BridgeLauncher.cs', 'portable_context.py')


def windows_command():
    bootstrap = r'''$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [Console]::OutputEncoding
$profileRoot = $env:USERPROFILE
if (-not $profileRoot) { throw 'USERPROFILE is required' }
$codexRoot = $env:CODEX_HOME
if (-not $codexRoot) { $codexRoot = Join-Path $profileRoot '.codex' }
$package = Join-Path $codexRoot 'hooks/portable-kb-hooks'
function Invoke-KbPython([string]$candidate) {
    if ($candidate -and $candidate -notmatch '[\\/]WindowsApps[\\/]' -and (Test-Path -LiteralPath $candidate -PathType Leaf)) {
        & $candidate -X utf8 (Join-Path $package 'kb_hooks.py')
        exit $LASTEXITCODE
    }
}
Invoke-KbPython (Join-Path $profileRoot '.cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe')
$runtime = Join-Path $package 'runtime.json'
if (Test-Path -LiteralPath $runtime -PathType Leaf) {
    $saved = Get-Content -LiteralPath $runtime -Raw | ConvertFrom-Json
    if ($saved.python) { Invoke-KbPython ([string]$saved.python) }
}
foreach ($name in @('python.exe', 'python3.exe')) {
    foreach ($directory in @($env:PATH -split ';')) {
        if ($directory) {
            Invoke-KbPython (Join-Path $directory.Trim('"') $name)
        }
    }
}
throw 'Python 3.11+ not found; reinstall with a local Python runtime'
'''
    # Codex's Windows command runner already supplies PowerShell. Execute in
    # that shell instead of starting a second Windows PowerShell process.
    payload = base64.b64encode(bootstrap.encode('utf-16-le')).decode('ascii')
    return "& ([scriptblock]::Create([Text.Encoding]::Unicode.GetString([Convert]::FromBase64String('" + payload + "'))))"



def install(home, async_steering=False):
    # Retain the old keyword for upgrade callers; retrieval is now skill-only.
    legacy_async_requested = async_steering
    async_steering = False
    if sys.version_info < (3,11):
        raise RuntimeError('Python 3.11 or newer is required')
    from scope_guard import local_path_allowed
    home = home.expanduser()
    if not local_path_allowed(str(home)):
        raise ValueError('Installation requires a local, non-redirected directory')
    home = home.resolve()
    path = home/'hooks.json'
    config=json.loads(path.read_text(encoding='utf-8-sig')) if path.exists() else {}
    if not isinstance(config,dict) or not isinstance(config.get('hooks',{}),dict):
        raise ValueError('Invalid hooks.json object; installation not changed')
    for groups in config.get('hooks',{}).values():
        if not isinstance(groups,list) or any(not isinstance(g,dict) or
            not isinstance(g.get('hooks',[]),list) or
            any(not isinstance(h,dict) for h in g.get('hooks',[])) for g in groups):
            raise ValueError('Invalid hook group; installation not changed')
    if SOURCE == home/'hooks/portable-kb-hooks':
        raise ValueError('Run installer from a downloaded checkout, not the installed directory')
    home.mkdir(parents=True,exist_ok=True)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    backup = home/'backups'/('portable-kb-hooks-'+stamp)
    backup.mkdir(parents=True)
    target = home/'hooks/portable-kb-hooks'
    if target.exists() and target != SOURCE:
        shutil.copytree(target, backup/'previous-package')
    target.mkdir(parents=True,exist_ok=True)
    for name in sorted(PACKAGE_FILES, key=lambda name: name == 'kb_hooks.py'):
        if SOURCE != target:
            temporary = target/(name+'.install.tmp')
            shutil.copy2(SOURCE/name,temporary)
            temporary.replace(target/name)
    (target/'runtime.json').write_text(json.dumps({'python':sys.executable}, indent=2)+'\n', encoding='utf-8')
    if SOURCE != target:
        shutil.copytree(SOURCE/'skills',target/'skills',dirs_exist_ok=True)
    skill_targets = []
    for name in ('kb-reviewer','kb-lookup'):
        skill_target = home/'skills'/name
        if skill_target.exists():
            shutil.copytree(skill_target,backup/('previous-skill-'+name))
        shutil.copytree(SOURCE/'skills'/name,skill_target,dirs_exist_ok=True)
        skill_targets.append(str(skill_target))
    if path.exists():
        shutil.copy2(path,backup/'hooks.json')
    hooks=config.setdefault('hooks',{})
    original_groups=hooks.copy()
    # Preserve unrelated handlers and group metadata.
    disabled = {}
    owned_counts = {}
    for event,groups in list(hooks.items()):
        retained=[]
        for group in groups:
            group=dict(group)
            for old in group.get('hooks',[]):
                if 'portable-kb-hooks' in str(old.get('command',''))+str(old.get('commandWindows','')):
                    owned_counts[event] = owned_counts.get(event,0)+1
                    # Preserve user disablement while replacing this package's definitions.
                    disabled[event] = disabled.get(event,False) or old.get('enabled') is False or group.get('enabled') is False
            group['hooks']=[h for h in group.get('hooks',[]) if not any(
                marker in str(h.get('command',''))+str(h.get('commandWindows',''))
                for marker in ('portable-kb-hooks',))]
            if group['hooks']:
                retained.append(group)
        hooks[event]=retained
    bootstrap = "import os,runpy;from pathlib import Path;h=Path(os.environ.get('CODEX_HOME',Path.home()/'.codex'));runpy.run_path(str(h/'hooks'/'portable-kb-hooks'/'kb_hooks.py'),run_name='__main__')"
    handler={'type':'command','command':'python3 -c "'+bootstrap+'"',
             'commandWindows':windows_command(),'timeout':10,
             'statusMessage':'Project KB skill reminder and completed-work recording'}
    for event in ('SessionStart','UserPromptSubmit','Stop'):
        h=dict(handler)
        if event in ('SessionStart','UserPromptSubmit'):
            h['additionalContextLimit']=2000
        if disabled.get(event):
            h['enabled']=False
        replacement={'hooks':[h]}
        previous=original_groups.get(event,[])
        if owned_counts.get(event)==1 and replacement in previous:
            # Native trust keys include group and handler positions.
            hooks[event]=previous
        else:
            hooks.setdefault(event,[]).append(replacement)
    if not path.exists() or hooks!=original_groups:
        staged=home/('hooks.'+stamp+'.tmp')
        staged.write_text(json.dumps(config,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
        staged.replace(path)
    if (target/'desktop-bridge.json').exists():
        (target/'desktop-bridge.json').unlink()
    report={'installed':str(target),'skill':skill_targets[0],'skills':skill_targets,'backup':str(backup),
            'hook_trust':'Review the new definitions in Codex /hooks; trust was not modified.',
            'scope_config':str(home/'kb-scope.json'),
            'async_steering':async_steering,
            'retrieval':'explicit kb-lookup skill; prompt hooks never call the selector',
            'maintenance':'initial activation requires warehouse_scheduler.py enable after native hook trust; unchanged hook controls preserve activation across package updates',
            'legacy_async_requested':legacy_async_requested,
            'start_command':None,
            'dependencies':['Python >=3.11','Logged-in Codex app-server with structured output and local read tools']}
    (backup/'install.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
    return report


if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('--codex-home',default=os.environ.get('CODEX_HOME',str(Path.home()/'.codex')))
    p.add_argument('--async-steering',action='store_true')
    a=p.parse_args()
    print(json.dumps(install(Path(a.codex_home),async_steering=a.async_steering),ensure_ascii=True))
