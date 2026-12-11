"""Project ownership checks, performed before any target file is opened."""
from pathlib import Path
from scope_guard import check, local_spelling

MARKERS = ('.kb-review.json', '.git')
KB_NAMES = ('개인KB', 'knowledge_base', 'kb', 'KB')

def check_member(root, path):
    root, path = Path(local_spelling(root)).absolute(), Path(local_spelling(path)).absolute()
    check(root)
    check(path)
    if not path.is_relative_to(root):
        raise ValueError('Path belongs outside the current project')
    # Include a directory target, so walkers prune the boundary before entering it.
    current = path if path.is_dir() else path.parent
    while current != root:
        for marker in (*MARKERS, *KB_NAMES):
            candidate = current / marker
            check(candidate)
            if candidate.exists():
                raise ValueError('Nested independent project is excluded')
        current = current.parent
    return path

def is_member(root, path):
    try:
        check_member(root, path)
        return True
    except (OSError, ValueError):
        return False
