"""Stable source references and conservative event grouping."""
import re

START = re.compile(r'^\d{4}[-/]\d{2}[-/]\d{2}[ T]\d{2}:\d{2}:\d{2}')
LEVEL = re.compile(r'\]\s*(INFO|WARNING|WARN|ERROR|CRITICAL|FATAL)\b', re.I)
ERROR_LEVELS = frozenset({'ERROR', 'CRITICAL', 'FATAL'})
ERROR_HEADER = re.compile(r'([\w.]+\.py)\[line:(\d+)\]\s*ERROR:\s*(.+)')
EXPORT_FAILURE = re.compile(r'^\d{4}[-/]\d{2}[-/]\d{2}[ T]\S+\s+[\w.]+\[line:\d+\]\s+'
                            r'(?:WARN(?:ING)?|INFO|ERROR):[^\S\r\n]*导出[^\r\n:：]+失败[^\S\r\n]*[:：]'
                            r'[^\S\r\n]*\S[^\r\n]*',
                            re.M)
MISSING_MODULE = re.compile(r"No module named ['\"]([\w.]+)['\"]", re.I)


def number_lines(chunk, offset, first_line, previous_event=None):
    references = {}
    numbered = []
    for index, raw in enumerate(chunk.splitlines(keepends=True)):
        text = raw.decode('utf-8', errors='replace')
        is_header = bool(START.match(text))
        if previous_event is None or is_header:
            level = LEVEL.search(text[:400]) if is_header else None
            previous_event = (f'E{offset}', bool(level and level[1].upper() in ERROR_LEVELS))
        ref = f'B{offset}'
        references[ref] = {'line': first_line + index, 'text': text, 'event_id': previous_event[0],
                           'is_error': previous_event[1], 'is_header': is_header}
        numbered.append(f'[{ref}] {text}')
        offset += len(raw)
    return ''.join(numbered), references, previous_event


def resolve_finding(item, references, chunk_number):
    refs = item.get('refs')
    if not isinstance(refs, list) or not refs or any(not isinstance(ref, str) or ref not in references for ref in refs):
        raise RuntimeError('异常识别 Agent 返回的证据编号无效')
    refs = sorted(set(refs), key=lambda ref: int(ref[1:]))
    if not isinstance(item.get('summary'), str) or not item['summary'].strip():
        raise RuntimeError('异常识别 Agent 返回的摘要格式不正确')
    cited = [references[ref] for ref in refs]
    lines = sorted({row['line'] for row in cited})
    evidence = ''.join(row['text'] for row in cited)
    event_ids = sorted({row['event_id'] for row in cited})
    error_event_ids = {row['event_id'] for row in cited if row['is_error']}
    key = title = None
    for row in references.values():
        if row['is_header'] and row['event_id'] in error_event_ids:
            match = ERROR_HEADER.search(row['text'])
            if match:
                filename, line, message = match.groups()
                key = f'{filename}:{line}:{message}'
                title = f'{filename}:{line}：{message}'
                break
    return {'event_key': key, 'event_title': title, 'summary': item['summary'][:240].strip(), 'evidence': evidence[:1600],
            'evidence_truncated': len(evidence) > 1600, 'evidence_verified': True,
            'refs': refs, 'line': lines[0], 'lines': lines, 'occurrences': len(event_ids),
            'event_ids': event_ids, 'error_event_ids': sorted(error_event_ids),
            'error_record_count': len(error_event_ids),
            'severity': item.get('severity') if item.get('severity') in ('严重','一般','提示','待确认') else '待确认',
            'kind': item.get('kind') if item.get('kind') in ('明确错误','待确认线索','普通提示') else '待确认线索',
            'chunk': chunk_number}


def group_findings(items, limit):
    grouped = []
    for item in items:
        # Merge only exact source error/location keys or identical observations
        # sharing references; count distinct original records, not model returns.
        existing = next((other for other in grouped if ((item.get('event_key') and other.get('event_key') == item['event_key']) or (set(other['event_ids']) & set(item['event_ids']) and other['summary'] == item['summary']))), None)
        if existing:
            existing['source_findings'] += 1
            existing['event_ids'] = sorted(set(existing['event_ids']) | set(item['event_ids']))
            existing['error_event_ids'] = sorted(set(existing['error_event_ids']) | set(item['error_event_ids']))
            existing['error_record_count'] = len(existing['error_event_ids'])
            existing['lines'] = sorted(set(existing['lines']) | set(item['lines']))
            existing['occurrences'] = len(existing['event_ids'])
            if 'represented_groups' in item:
                existing['represented_groups'].update(item['represented_groups'])
                existing['represented_records'] = sum(existing['represented_groups'].values())
            if existing.get('event_title'):
                existing['summary'] = existing['event_title'][:200]
            if existing['severity'] != item['severity']:
                existing['severity'] = '待确认'
            continue
        grouped.append({**item, 'source_findings': 1})
        if 'represented_groups' in item:
            grouped[-1]['represented_groups'] = item['represented_groups'].copy()
    for index, item in enumerate(grouped):
        item['id'] = f'F{index + 1}'
    return grouped[:limit], max(0, len(grouped)-limit)
