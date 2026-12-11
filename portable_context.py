"""KB boundary based text reads; discovery hints are never access allowlists."""
from __future__ import annotations
import copy
from pathlib import Path
from local_reader import LocalReader, TOOL
from scope_guard import check
from project_boundary import MARKERS, KB_NAMES

CONTEXT_TOOL = copy.deepcopy(TOOL)
CONTEXT_TOOL['inputSchema']['properties']['operation']['enum'] = ['read', 'list', 'search']
CONTEXT_TOOL['inputSchema']['properties']['offset'] = {'type': 'integer', 'minimum': 0}
CONTEXT_TOOL['description'] = ('Read UTF-8 KB source with hash/line evidence; list directories with offset pagination; '
    'literal search is only a navigation aid. Discover files beyond initial hints. No writes or execution.')


class KBReader(LocalReader):
    def __init__(self, root, roots, max_calls=64):
        super().__init__(root)
        if not roots:
            raise ValueError('At least one explicit KB boundary is required')
        self.roots = [super(KBReader, self).path(value) for value in roots]
        if any(p == self.root or not p.is_dir() for p in self.roots):
            raise ValueError('KB boundaries must be existing subdirectories of this project')
        self.calls = 0
        self.max_calls = max(1, int(max_calls))

    def path(self, value):
        p = Path(value)
        if not p.is_absolute():
            p = self.root / p
        check(str(p))  # Checks all ancestor redirections before any target read.
        p = p.absolute()
        if not p.is_relative_to(self.root):
            raise ValueError('Path is outside this project')
        if any(part.casefold() in {'.history', '.git'} for part in p.parts):
            raise ValueError('Excluded path')
        if p.name.casefold().startswith('.env') or p.suffix.casefold() in {'.pem', '.key', '.pfx', '.p12'}:
            raise ValueError('Secret file excluded')
        current = p if p.is_dir() else p.parent
        while current != self.root:
            for marker in (*MARKERS, *KB_NAMES):
                try:
                    # lstat never follows a marker to an external target.
                    (current / marker).lstat()
                except FileNotFoundError:
                    continue
                raise ValueError('Nested independent project is excluded')
            current = current.parent
        if '.codex' in {part.casefold() for part in p.relative_to(self.root).parts}:
            raise ValueError('Runtime state is not KB evidence')
        if not any(p.is_relative_to(base) for base in self.roots):
            raise ValueError('Path is outside the configured KB boundaries')
        return p

    def execute(self, args):
        self.calls += 1
        if self.calls > self.max_calls:
            raise ValueError('KB read call budget exhausted; coverage is incomplete')
        operation = args.get('operation')
        if operation == 'list':
            value = args.get('path', '.')
            p = super().path(value)
            if p == self.root:
                entries = self.roots
            else:
                p = self.path(value)
                entries = []
                for child in p.iterdir():
                    try:
                        entries.append(self.path(str(child)))
                    except ValueError:
                        continue
            entries = sorted(entries, key=lambda child: child.name)
            offset = max(0, int(args.get('offset', 0)))
            limit = 200
            page = entries[offset:offset+limit]
            return {'entries': [{'path': child.relative_to(self.root).as_posix(),
                                 'directory': child.is_dir()} for child in page],
                    'next_offset': offset+limit if offset+limit < len(entries) else None,
                    'total_entries': len(entries), 'limit': limit}
        if operation not in {'read', 'search'}:
            raise ValueError('Only KB read, list and literal search are allowed')
        return super().execute(args)
