"""Stable source references and conservative event grouping."""
import re

START = re.compile(r'^\d{4}[-/]\d{2}[-/]\d{2}[ T]\d{2}:\d{2}:\d{2}')
LEVEL = re.compile(r'\]\s*(INFO|WARNING|WARN|ERROR|CRITICAL|FATAL)\b', re.I)
ERROR_LEVELS = frozenset({'ERROR', 'CRITICAL', 'FATAL'})
ERROR_HEADER = re.compile(r'([\w.]+\.py)\[line:(\d+)\]\s*(?:ERROR|CRITICAL|FATAL):\s*(.+)')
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
    for event_id in sorted(error_event_ids, key=lambda key: int(key[1:])):
        # Raw headers are keyed by their byte offset. Summary references use line numbers.
        row = references.get('B' + event_id[1:]) or next(
            (entry for entry in cited if entry['event_id'] == event_id and entry['is_header']), None)
        if row and row['is_header']:
            match = ERROR_HEADER.search(row['text'])
            if match:
                filename, line, message = match.groups()
                key = f'{filename}:{line}:{message}'
                title = f'{filename}:{line}：{message}'
                break
    excerpt = evidence[:1600]
    if item.get('severity') == '严重' and len(evidence) > 1600:
        # Keep late impact evidence visible even when a traceback fills the preview.
        impact = severe_impact(evidence)
        if impact and impact not in excerpt:
            excerpt = evidence[:1200] + '\n…\n' + impact
    return {'event_key': key, 'event_title': title, 'summary': item['summary'][:240].strip(), 'evidence': excerpt,
            'evidence_truncated': len(evidence) > 1600, 'evidence_verified': True,
            'refs': refs, 'line': lines[0], 'lines': lines, 'occurrences': len(event_ids),
            'event_ids': event_ids, 'error_event_ids': sorted(error_event_ids),
            'error_record_count': len(error_event_ids),
            'severity': item.get('severity') if item.get('severity') in ('严重','一般','提示','待确认') else '待确认',
            'kind': item.get('kind') if item.get('kind') in ('明确错误','待确认线索','普通提示') else '待确认线索',
            'chunk': chunk_number}


def register_findings(segment, findings, task_scopes):
    """Assign IDs before review/grouping, independent of worker completion order."""
    segment['returned_findings'] = len(findings)
    for index, item in enumerate(findings, 1):
        item['source_id'] = f"S{segment['number']}-{index}"
        task_key = item.pop('task_key', None)
        if task_key is not None:
            item['task_scope'] = task_scopes.setdefault(task_key, len(task_scopes) + 1)
    segment['findings'] = [item for item in findings if not item.get('exclusion_reason')]
    if len(segment['findings']) < len(findings):
        segment['excluded_findings'] = [item for item in findings if item.get('exclusion_reason')]


def priority(item):
    if item['kind'] == '明确错误':
        return {'严重': 0, '一般': 1}.get(item['severity'], 2)
    return 3 if item['kind'] == '普通提示' and item['severity'] == '提示' else 2


# Resolve conflicting model grades using the cited log, never the generated summary.
SEVERE_IMPACT = re.compile(
    r'(?:关键|核心|主)[\w-]{0,16}?(?:整体|全部|全量)(?:失败|中断|终止)|'
    r'(?:进程|主程序)(?:异常|被迫|已)?(?:终止|崩溃)|(?:主要|核心)业务结果(?:无法产出|未生成)|'
    r'\b(?:critical task failed entirely|process (?:terminated|crashed))\b', re.I)
UNCERTAIN = re.compile(r'未发生|未出现|没有|不是|并非|不表示|无证据|可能|如果|假如|是否|避免|模拟|并未|未导致|不代表|未发现|不会|非关键|未见|未造成|(?:not|no)\s', re.I)


def severe_impact(text):
    for clause in re.split(r'[，。；\n]', text):
        match = SEVERE_IMPACT.search(clause)
        if match and not UNCERTAIN.search(clause):
            return clause[max(0, match.start()-120):match.end()+120]
    return None


def merge_group(members, index):
    levels = {item['severity'] for item in members}
    best = min(members, key=priority)
    note = None
    if priority(best) == 0:
        supported = next((item for item in members if priority(item) == 0 and severe_impact(item['evidence'])), None)
        if supported:
            best = supported
            if len(levels) > 1:
                note = '原文明确记录了严重影响，采用严重等级。'
        else:
            ordinary = next((item for item in members if priority(item) == 1), None)
            best = ordinary or {**best, 'severity': '一般'}
            note = '原文不足以确认严重影响，保留明确故障，按一般处理。'
    elif len(levels) > 1:
        note = '保留已核实的较高等级，其他判断见分段记录。'

    group = {**best, 'id': f'F{index}', 'source_findings': len(members),
             'source_ids': [item['source_id'] for item in members if 'source_id' in item]}
    if note:
        group['severity_note'] = note
    if len(members) == 1:
        return group
    for field in ('event_ids', 'error_event_ids', 'lines', 'refs'):
        group[field] = sorted({value for item in members for value in item[field]})
    group['occurrences'] = len(group['event_ids'])
    group['error_record_count'] = len(group['error_event_ids'])
    reviewed = {item.get('review_status') for item in members}
    if reviewed != {None}:
        records = {row['line']: row for item in members for row in item.get('review_records', [])}
        group['review_records'] = [records[line] for line in sorted(records)]
        group['review_lines'] = sorted({line for item in members for line in item.get('review_lines', [])})
        if len(reviewed) > 1:
            group.update(review_status='待确认', review_reason='合并的报错有不同复核结果，请查看各条原文。')
    if group.get('event_title') and not note:
        group['summary'] = group['event_title'][:200]
    represented = {key: count for item in members for key, count in item.get('represented_groups', {}).items()}
    if represented:
        group.update(represented_groups=represented, represented_records=sum(represented.values()))
    return group


def group_findings(items, limit=None):
    """The legacy limit argument no longer restricts processing or storage."""
    groups = []
    by_error = {}
    by_event = {}
    for item in items:
        key = item.get('event_key')
        scope = item.get('task_scope')
        group = by_error.get((key, scope))
        if group is None:
            for event in item['event_ids']:
                other = by_event.get((event, item['summary'], scope))
                if other and (not key or not other[0].get('event_key') or other[0]['event_key'] == key):
                    group = other
                    break
        if group is None:
            group = []
            groups.append(group)
        group.append(item)
        if key:
            by_error[key, scope] = group
        for event in item['event_ids']:
            by_event[event, item['summary'], scope] = group
    return [merge_group(group, index) for index, group in enumerate(groups, 1)], 0


def check_sources(recognition, observations):
    """Every returned ID must have one destination, including evidenced exclusions."""
    sources = {}
    excluded = 0
    cited_records = set()
    for segment in recognition['segments']:
        removed = segment.get('excluded_findings', [])
        items = segment['findings'] + removed
        cited_records.update(event for item in items for event in item['event_ids'])
        expected = {f"S{segment['number']}-{i+1}" for i in range(segment.get('returned_findings', 0))}
        if (len(items) != len(expected) or {item['source_id'] for item in items} != expected
                or any(not item.get('review_lines') or not item.get('exclusion_reason') for item in removed)):
            raise RuntimeError('识别编号缺失或缺少排除依据，未确认本次结果')
        excluded += len(removed)
        sources.update((item['source_id'], item) for item in segment['findings'])
    for fact in observations:
        sources[f"local-{fact['business_observation']}"] = fact
    total = len(sources)
    for group in recognition['findings']:
        lines = set(group['lines'])
        if not group.get('source_ids'):
            raise RuntimeError('存在无来源的问题，未确认本次结果')
        for key in group['source_ids']:
            source = sources.pop(key, None)
            if source is None or not lines.issuperset(source['lines']):
                raise RuntimeError('发现编号重复、无效或证据不全，未确认本次结果')
            if 'source_id' in source:
                source['finding_id'] = group['id']
    if sources or recognition['omitted_findings']:
        raise RuntimeError(f"仍有 {len(sources) + recognition['omitted_findings']} 条发现未归组，未确认本次结果")
    recognition['source_count'] = total - len(observations) + excluded
    recognition['cited_records'] = len(cited_records)
    recognition['local_count'] = len(observations)
