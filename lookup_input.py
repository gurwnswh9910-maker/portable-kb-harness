"""Bounded complete evidence input for small KBs; otherwise keep navigation.

No lexical filtering or partial preload. Larger inputs retain navigation.
"""
import json


def complete_input(reader, request, navigation, max_chars):
    if type(max_chars) is not int or not 0 <= max_chars <= 24000:
        raise ValueError('Complete-input budget must be between 0 and 24000 characters')
    if not max_chars:
        return None
    payload = {'current_user_input':request['prompt'],
               'provided_context':request['context'],
               'documents':reader.documents,
               'excluded':navigation['excluded'],
               'coverage':navigation['coverage'],
               'pending_coverage':navigation.get('pending_coverage'),
               'context_coverage':'Only caller-supplied context; no inherited conversation.'}
    encoded=json.dumps(payload,ensure_ascii=False,separators=(',',':'))
    if len(encoded)>max_chars:
        return None
    # Only actually delivered full bodies authorize quotations.
    reader.reads.extend(reader.documents)
    return encoded
