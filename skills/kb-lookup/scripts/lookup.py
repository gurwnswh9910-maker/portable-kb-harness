"""Resolve the installed portable hook runtime without machine-specific paths."""
import os
from pathlib import Path
import runpy
import sys

package = Path(os.environ.get('CODEX_HOME',Path.home()/'.codex'))/'hooks/portable-kb-hooks'
entry = package/'kb_lookup.py'
if not entry.is_file():
    raise SystemExit('KB lookup runtime is missing; install the portable-kb-hooks package first.')
sys.path.insert(0,str(package))
runpy.run_path(str(entry),run_name='__main__')
