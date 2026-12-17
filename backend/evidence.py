"""Stable source references and conservative event grouping."""
import re

STAMP = r'\d{4}[-/]\d{2}[-/]\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[,.]\d+)?'
TAGS = r'INFO|DEBUG|WARNING|WARN|ERROR|CRITICAL|FATAL'
SIMPLE = rf'^\[?(?:{TAGS})(?=[:\] \t]|$)'
START = re.compile(rf'^{STAMP}|{SIMPLE}', re.I)
SIMPLE_BYTES = re.compile(SIMPLE.encode(), re.I)
# Only the record header counts. A mention of ERROR in an INFO message is not an error.
LEVEL = re.compile(rf'(?:\][ \t]*|^(?:{STAMP}[ \t]+)?\[?)({TAGS})(?=[:\] \t\r\n]|$)', re.I)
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


def resolve_finding(item, references, chunk_number, *, event_refs=None):
    refs = item.get('refs')
    if not isinstance(refs, list) or not refs or any(not isinstance(ref, str) or ref not in references for ref in refs):
        raise RuntimeError('异常识别 Agent 返回的证据编号无效')
    refs = sorted(set(refs), key=lambda ref: int(ref[1:]))
    if not isinstance(item.get('summary'), str) or not item['summary'].strip():
        raise RuntimeError('异常识别 Agent 返回的摘要格式不正确')
    cited = [references[ref] for ref in refs]
    # Raw references are physical lines, summary references are complete records.
    # Inspect the rest of each cited raw event too, including stack lines a
    # focused error check saw but could only cite by its header reference.
    source_refs = (sorted({key for row in cited for key in event_refs[row['event_id']]},
                          key=lambda ref: int(ref[1:])) if event_refs is not None else refs)
    sources = [(ref, references[ref]['text']) for ref in source_refs if references[ref].get('complete_line', True)]
    kind = item.get('kind')
    proof = None
    if kind == '明确错误':
        for ref, source in sources:
            if proof := impact_proof(source):
                # Keep the line that established impact in the report and archive.
                if ref not in refs:
                    refs = sorted([*refs, ref], key=lambda ref: int(ref[1:]))
                    cited = [references[key] for key in refs]
                break
    counts_only = (len(sources) == len(source_refs) and bool(sources)
                   and all(references[ref]['is_header'] and not references[ref].get('continues') for ref in source_refs)
                   and all(zero_failure_count(source) for _, source in sources))
    lines = sorted({row['line'] for row in cited})
    evidence = ''.join(row['text'] for row in cited)
    event_ids = sorted({row['event_id'] for row in cited})
    error_event_ids = {row['event_id'] for row in cited if row['is_error']}
    key = title = signature = None
    for event_id in sorted(error_event_ids, key=lambda key: int(key[1:])):
        # Raw headers are keyed by their byte offset. Summary references use line numbers.
        row = references.get('B' + event_id[1:]) or next(
            (entry for entry in cited if entry['event_id'] == event_id and entry['is_header']), None)
        if row and row['is_header']:
            signature = row.get('original_digest')
            match = ERROR_HEADER.search(row['text'])
            if match:
                filename, line, message = match.groups()
                key = f'{filename}:{line}:{message}'
                title = f'{filename}:{line}：{message}'
                break
    excerpt = evidence[:1600]
    if proof and proof not in excerpt:
        excerpt = evidence[:1200] + '\n…\n' + proof
    finding = {'impact_quote': proof, 'event_signature': signature, 'event_key': key, 'event_title': title, 'summary': item['summary'][:240].strip(), 'evidence': excerpt,
            'evidence_truncated': len(evidence) > 1600, 'evidence_verified': True,
            'refs': refs, 'line': lines[0], 'lines': lines, 'occurrences': len(event_ids),
            'event_ids': event_ids, 'error_event_ids': sorted(error_event_ids),
            'error_lines': sorted({row['line'] for row in cited if row['is_error'] and row['is_header']}),
            'error_record_count': len(error_event_ids),
            'severity': item.get('severity') if item.get('severity') in ('严重','一般','提示','待确认') else '待确认',
            'kind': item.get('kind') if item.get('kind') in ('明确错误','待确认线索','普通提示') else '待确认线索',
            'chunk': chunk_number}
    if counts_only:
        # An error-level header remains covered and downloadable. Show what
        # the original record says and keep this finding out of business alerts.
        finding.update(zero_failure_count=True, severity='一般' if kind == '明确错误' else '提示',
                       summary='日志统计显示失败数为 0。',
                       severity_note='原文仅记录零失败计数和正常状态。')
    return finding


def register_findings(segment, findings, task_scopes, *, ignored_warning_lines=()):
    """Assign IDs before review/grouping, independent of worker completion order."""
    segment['returned_findings'] = len(findings)
    for index, item in enumerate(findings, 1):
        item['source_id'] = f"S{segment['number']}-{index}"
        if (ignored_warning_lines and item['kind'] == '普通提示' and not item['error_record_count']
                and ignored_warning_lines.issuperset(item['lines'])):
            item.update(warning_rule_matched=True, review_lines=item['lines'].copy(),
                        exclusion_reason='原文与项目配置的例行警告完全一致。')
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


# Keep the qualifiers in the original statement when grading an impact.
UNCERTAIN = re.compile(
    r'未发生|未出现|没有发生|没有导致|没有(?:关键|核心|进程)|不曾|并没有|未引发|未中断|未失败|无异常|不是|并非|不表示|无证据|可能|疑似|若|如果|假如|是否|避免|模拟|演练|'
    r'并未|未导致|不代表|未发现|不会|非关键|未见|未造成|预计|预期|假设|预防|不影响|未影响|请勿|'
    r'未整体|未全部|并不|不意味着|不等于|尚未确认|未确认|待确认|未能证明|没有证据|未崩溃|已排除|'
    r'\b(?:not|no evidence|could|if|simulated)\b', re.I)
NON_ASSERTION = re.compile(r'接近|逼近|阈值|预警|风险|概率|告警规则')
LOCAL = re.compile(r'个别|部分|局部|只(?:有|影响)|仅|单个|某个|其中一个|单站|子进程|测试环境|'
                   r'重试成功|已恢复|正常产出|仍有结果|其余.{0,16}(?:成功|正常|有结果)')
CAUSE = re.compile(r'^(?:(?:故障|失败|中断|异常|根本|具体)?原因|根因)(?:\s|[:：为是]|尚|还|待|未|不明|可能|未知|暂)')
TASK = r'预测|训练|同步|导入|导出|上传|任务|计算|主流程|主程序|生产|作业|批处理|业务|流水线|调度'
SCOPE = r'全(?:部|量|局|网|线|站|平台|公司)|所有|整体|关键|核心|主流程|主程序|主要业务|整个'
OUTAGE = (r'失败(?!\s*(?:率|数|次数|计数|任务数|阈值|风险|告警|条件|统计|[0０]\s*(?:次|条|个|项)))'
          r'|中断|终止|崩溃|停摆|宕机|停止运行|中止|瘫痪|未能执行|无法执行')
TASK_OUTAGE = re.compile(
    rf'(?:(?:{SCOPE}).{{0,24}}(?:{TASK})|(?:{TASK}).{{0,24}}(?:{SCOPE})|主流程|主程序|主要业务)'
    rf'(?:\s|本轮|本次|整体|全部|彻底|均|都|已|最终|执行|运行|处理|异常)*(?:{OUTAGE})')
NO_OUTPUT = re.compile(
    r'(?:没有|未能|未|无法|不能|无|不再)(?:生成|输出|产出|得到|返回|产生|任何|预测|正常){0,4}(?:结果|输出|产出|预测值|报表)|'
    r'(?:结果(?:文件)?|输出|产出|预测值|报表)(?:均|全都|都|全部)?(?:未生成|没有生成|未产出|无法产出|为空|缺失)|'
    r'(?:产出(?:量|数(?:量)?)?|(?:结果|输出)(?:量|数(?:量)?))\s*(?:为|[:：=])\s*(?:0(?![\d.．%％])|零)')
OUTPUT_SCOPE = re.compile(rf'(?:{SCOPE}|无一|均未)')
PROCESS = re.compile(r'(?:进程|主程序)(?:\s|已)*(?:异常退出|(?:异常|被迫)?(?:终止|中断|崩溃))|'
                     r'\bprocess (?:terminated|crashed)\b', re.I)
ENGLISH_TASK_OUTAGE = re.compile(r'\bcritical task failed entirely\b', re.I)
ZERO_FAILURE = re.compile(r'(?:(?:全站|所有站点|全量|全部|关键|核心|当日|本轮|本批|累计|预测|训练|同步|导入|导出|上传|任务|作业|执行|处理)\s*)*'
                          r'失败(?:(?:数(?:量)?|次数|计数|任务数)\s*(?:为|[:：=])?\s*[0０](?:\s*(?:次|条|个|项))?'
                          r'|\s*[0０]\s*(?:次|条|个|项))')
NORMAL_STATUS = re.compile(r'(?:(?:全部|所有|本轮|本批|预测|训练|同步|任务|作业)\s*)*'
                           r'(?:正常完成|正常运行|正常结束|执行成功|成功完成|成功)')


def message_body(line):
    tag = LEVEL.search(line)
    return line[tag.end():].lstrip(' ]:：').strip() if tag else line.strip()


def zero_failure_count(text):
    """Only suppress a record that consists entirely of normal status/counts."""
    clauses = [clause.strip() for clause in re.split(r'[，,。；;]', message_body(text)) if clause.strip()]
    return bool(clauses and any(ZERO_FAILURE.fullmatch(clause) for clause in clauses)
                and all(ZERO_FAILURE.fullmatch(clause) or NORMAL_STATUS.fullmatch(clause) for clause in clauses))


def impact_proof(text):
    for line in text.splitlines():
        for statement in re.finditer(r'([^。；;！？?]+)([。；;！？?]?)', message_body(line)):
            sentence, punctuation = statement.groups()
            if punctuation in ('？', '?'):
                continue
            clauses = [clause.strip() for clause in re.split(r'[，,]', sentence)]
            claims = [clause for clause in clauses if not CAUSE.match(clause)]
            # A cause can be uncertain even when the outage is established.
            # Conditions and negations elsewhere in the statement still apply.
            if any(UNCERTAIN.search(clause) or LOCAL.search(clause) for clause in claims):
                continue
            for clause in claims:
                if NON_ASSERTION.search(clause):
                    continue
                match = PROCESS.search(clause) or TASK_OUTAGE.search(clause) or ENGLISH_TASK_OUTAGE.search(clause)
                if match:
                    proof = match[0]
                elif (scope := OUTPUT_SCOPE.search(clause)) and (output := NO_OUTPUT.search(clause)):
                    proof = clause[min(scope.start(), output.start()):max(scope.end(), output.end())]
                else:
                    continue
                # Shorten the quote only after validating the entire statement.
                if len(proof) <= 240:
                    return clause if len(clause) <= 240 else proof
    return None


def severe_impact(text):
    return impact_proof(text)


def needs_severity_review(group):
    return group.get('severity_review') == '待复核'


def apply_severity_review(group, judgment):
    group['severity_review'] = '待复核'
    if not isinstance(judgment, dict) or judgment.get('id') != group['id'] or group['kind'] != '明确错误':
        return
    quote = judgment.get('impact_quote')
    if not isinstance(quote, str) or not 3 <= len(quote.strip()) <= 240 or quote not in group['evidence']:
        return
    category = judgment.get('impact_type')
    if judgment.get('severity') == '严重' and category in ('关键任务失败', '全部无产出', '进程中断'):
        # Only confirm impact already validated from the complete source.
        # The review sees a bounded preview, which may omit a qualifier.
        proof = group.get('impact_quote')
        if group['severity'] != '严重' or not proof or (quote not in proof and proof not in quote):
            return
        group.update(severity='严重', impact_quote=proof, severity_note='复核原文后确认严重影响。')
    elif (judgment.get('severity') == '一般' and category == '局部' and LOCAL.search(quote)
          and group['severity'] != '严重'):
        group.update(severity_note='复核原文后确认影响局限在部分对象或环节。', impact_quote=quote)
    else:
        return
    group['severity_review'] = '已复核'


def merge_group(members, index):
    levels = {item['severity'] for item in members}
    best = min(members, key=lambda item: (bool(item.get('zero_failure_count')), priority(item)))
    note = proof = None
    review = len(levels) > 1 and '严重' in levels
    for item in members:
        if item['kind'] != '明确错误':
            continue
        supported = item.get('impact_quote')
        if supported:
            best, proof = item, supported
            review |= item['severity'] != '严重'
            note = '原文记录了严重影响，保留严重等级。'
            break
    if not proof and priority(best) == 0:
        review = True
        best = {**best, 'severity': '一般'}
        note = '已确认发生错误，原文尚不足以证明整体受影响，暂按一般告警处理。'
    elif not proof and len(levels) > 1:
        note = '保留已核实的较高等级，其他判断见分段记录。'

    group = {**best, 'id': f'F{index}', 'source_findings': len(members),
             'source_ids': [item['source_id'] for item in members if 'source_id' in item]}
    if proof:
        group.update(severity='严重', impact_quote=proof)
    if review:
        group['severity_review'] = '待复核'
    if note:
        group['severity_note'] = note
    if len(members) == 1:
        return group
    for field in ('event_ids', 'error_event_ids', 'lines', 'refs'):
        group[field] = sorted({value for item in members for value in item[field]})
    group['error_lines'] = sorted({line for item in members for line in item.get('error_lines', [])})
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
        key = item.get('event_signature') or item.get('event_key')
        scope = item.get('task_scope')
        group = by_error.get((key, scope))
        if group is None:
            for event in item['event_ids']:
                other = by_event.get((event, item['summary'], scope))
                other_key = (other[0].get('event_signature') or other[0].get('event_key')) if other else None
                if other and (not key or not other_key or other_key == key):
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
