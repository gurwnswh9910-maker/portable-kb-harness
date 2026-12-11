"""Lazy, bounded conversation views from one captured parent and turn boundary."""
from pathlib import Path


class ConversationContext:
    def __init__(self, rpc, root, source):
        self.rpc, self.root, self.source = rpc, Path(root).resolve(), source
        self.records = None
        self.calls = 0
        self.audit = []

    def load(self):
        if self.records is not None:
            return
        if 'provided_context' in self.source:
            # Explicit skill callers provide their task context, not a fake thread identity.
            messages = self.source['provided_context']
            if not isinstance(messages,list) or any(not isinstance(x,dict) or
                    x.get('role') not in ('user','assistant') or not isinstance(x.get('text'),str)
                    for x in messages):
                raise ValueError('Invalid caller-provided context')
            self.records = []
            for index,message in reversed(list(enumerate(messages))):
                text = message['text']
                for start in range(0,len(text),2000):
                    self.records.append({'turn':f'caller-context-{index}', 'role':message['role'],
                        'part':start//2000,'parts':(len(text)+1999)//2000,'text':text[start:start+2000]})
            return
        thread = self.rpc.call('thread/read', {
            'threadId': self.source['session'], 'includeTurns': True},
            max(.1, self.rpc.deadline - __import__('time').monotonic()))['thread']
        if thread['id'] != self.source['session'] or Path(thread['cwd']).resolve() != self.root:
            raise ValueError('Conversation identity or project boundary mismatch')
        turns = thread.get('turns', [])
        boundary = self.source.get('before_turn') or self.source.get('through_turn')
        index = next((i for i, turn in enumerate(turns) if turn['id'] == boundary), None)
        if index is None:
            raise ValueError('Captured conversation boundary unavailable; do not infer missing context')
        turns = turns[:index + (0 if self.source.get('before_turn') else 1)]
        records = []
        for turn in reversed(turns):
            for item in reversed(turn.get('items', [])):
                kind = item.get('type')
                if kind == 'userMessage':
                    text = '\n'.join(x.get('text', '') for x in item.get('content', []) if x.get('type') == 'text')
                    if text.startswith('[KB_ASYNC_DELIVERY_'):
                        continue
                    role = 'user'
                elif kind == 'agentMessage':
                    text, role = item.get('text', ''), 'assistant'
                else:
                    continue
                for start in range(0, len(text), 2000):
                    records.append({'turn': turn['id'], 'role': role, 'part': start // 2000,
                                    'parts': (len(text) + 1999) // 2000, 'text': text[start:start + 2000]})
        self.records = records

    def execute(self, request):
        self.calls += 1
        if self.calls > 16:
            raise ValueError('Conversation view budget exhausted; context may be incomplete')
        self.load()
        role = request.get('path', '')
        if role not in ('', 'all', 'user', 'assistant'):
            raise ValueError('Conversation path must be all, user, or assistant; arbitrary sessions are forbidden')
        query = request.get('query', '').casefold()
        rows = [r for r in self.records if (role in ('', 'all') or r['role'] == role)
                and (not query or query in r['text'].casefold())]
        offset = max(0, int(request.get('offset', 0)))
        count = max(1, min(8, int(request.get('max_lines', 4))))
        page = rows[offset:offset + count]
        result = {'messages': page, 'next_offset': offset + count if offset + count < len(rows) else None,
                  'order': 'newest messages first; long messages split into numbered parts',
                  'coverage': 'Available parent thread text only, before the captured boundary. '
                              'Compacted history, images, attachments and tool outputs may be absent. '
                              'A keyword miss does not prove absence; page without a query when needed.'}
        if 'provided_context' in self.source:
            result['coverage'] = ('Caller-provided task context only, not a verified transcript or complete '
                'parent history. No other conversation can be fetched. Abstain on unresolved references.')
        self.audit.append({'request': request, 'result': result})
        return result
