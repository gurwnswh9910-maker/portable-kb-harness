"""Check edited Markdown navigation against the proposed batch, without network reads."""
import re
from urllib.parse import unquote, urlsplit


def links(text):
    visible = []
    fence = False
    for line in text.splitlines():
        if line.lstrip().startswith(('```','~~~')):
            fence = not fence
            continue
        if not fence:
            visible.append(line)
    text = '\n'.join(visible)
    targets = re.findall(r'!?\[[^\]\n]*\]\(\s*(<[^>]+>|[^\s)]+)(?:\s+[^)]*)?\)',text)
    targets += re.findall(r'^\s*\[[^\]]+\]:\s*(<[^>]+>|\S+)',text,re.M)
    return set(x.strip('<>') for x in targets)


def inspect_changes(root, planned):
    from kb_hooks import safe_path
    proposed = {path:edit['content'] for path,edit in planned}
    checked, warnings = [], []
    for path,edit in planned:
        before = links(path.read_text(encoding='utf-8-sig')) if path.exists() else set()
        for target in sorted(links(edit['content'])):
            parsed = urlsplit(target)
            if parsed.scheme or parsed.netloc or not parsed.path:
                continue
            candidate = (path.parent/unquote(parsed.path)).resolve()
            try:
                relative = candidate.relative_to(root).as_posix()
                destination = safe_path(root,relative)
            except ValueError:
                # An external link can be intentional; never follow it during maintenance.
                warnings.append({'path':edit['path'],'target':target,'reason':'Outside readable project scope; not checked'})
                continue
            exists = destination in proposed or destination.exists()
            item = {'path':edit['path'],'target':target,'exists':exists}
            checked.append(item)
            if not exists:
                if target not in before:
                    raise ValueError('New KB navigation link has no target: '+edit['path']+' -> '+target)
                warnings.append({**item,'reason':'Pre-existing missing target; not introduced by this batch'})
    return {'checked_files':[edit['path'] for _,edit in planned], 'local_links':checked,
            'warnings':warnings,'coverage':'Changed Markdown and local file targets only. '
            'Fragment anchors, external URLs and semantic relationship correctness are not certified.'}
