"""Start an explicitly selected desktop executable with the installed relay.

No registry/config/trust changes and no termination of running applications.
Fully quit the desktop application before using this launcher.
"""
import argparse
import os
from pathlib import Path
import subprocess
import sys


def launch(app, arguments=()):
    package = Path(__file__).resolve().parent
    from scope_guard import local_path_allowed
    app = Path(app).expanduser()
    if not local_path_allowed(str(app)) or not app.is_file():
        raise ValueError('Supply the absolute path to the local desktop executable (not an app bundle)')
    bridge = package / ('kb-codex.exe' if os.name == 'nt' else 'kb-codex')
    if not bridge.is_file() or not (package/'desktop-bridge.json').is_file():
        raise RuntimeError('Install with --async-steering before starting the desktop bridge')
    env = dict(os.environ, CODEX_HOME=str(package.parent.parent), CODEX_CLI_PATH=str(bridge))
    options = {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {'start_new_session': True}
    child = subprocess.Popen([str(app), *arguments], cwd=str(app.parent), env=env,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, **options)
    return child.pid


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--app', required=True)
    parser.add_argument('arguments', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    try:
        print('Desktop launch requested; PID=' + str(launch(args.app, args.arguments)))
    except (OSError, ValueError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
