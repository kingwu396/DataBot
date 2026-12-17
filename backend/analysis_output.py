"""Prepare related evidence, validate model advice and render the report."""
import re
from collections import defaultdict
from json import dumps

from evidence import EXPORT_FAILURE, LEVEL, MISSING_MODULE, priority


ANALYSIS_STAGES = ('数据同步', '数据校验', '数据处理', '训练', '预测', '结果生成', '结果导出', '结果上传', '待确认')
ISSUE_REFERENCE = re.compile(r'(?<![A-Za-z0-9])F\d+(?![A-Za-z0-9])')


def analysis_inputs(findings, line_offset, entry_budget, *, prior_records=()):
    inputs = []
    prior_by_line = {record['current']['original_line']: record for record in prior_records}
    by_task = defaultdict(list)
    for finding in findings:
        entry = {key: finding[key] for key in ('id', 'kind', 'severity', 'summary', 'evidence', 'error_record_count')}
        entry['evidence_line'] = finding['line'] + line_offset
        entry['lines'] = [line + line_offset for line in finding['lines']]
        if len(entry['lines']) > 64:
            # Keep all citations in the report and ZIP; only the prompt is compacted.
            entry['total_cited_lines'] = len(entry['lines'])
            entry['lines'] = sorted(set(entry['lines'][:32] + entry['lines'][-31:] + [entry['evidence_line']]))
        for key in ('severity_note', 'review_status', 'review_reason'):
            if finding.get(key):
                entry[key] = finding[key]
        if finding.get('verified_counts'):
            entry['verified_counts'] = [
                {key: value + line_offset if key in ('zero_line', 'positive_line') else value
                 for key, value in count.items()} for count in finding['verified_counts']
            ]
        if finding.get('business_observation'):
            entry['source'] = '原文已核对的业务线索，原因与影响待确认'
        if finding.get('review_records'):
            records = sorted(finding['review_records'], key=lambda item: not item.get('conclusion'))
            snippets = [{'line': item['line'] + line_offset, 'text': item['text'][:320]}
                        for item in records]
            entry['review_records'] = snippets
            while snippets and len(dumps(entry, ensure_ascii=False).encode()) > entry_budget:
                snippets.pop()
            if not snippets:
                del entry['review_records']
        prior = [prior_by_line[line] for line in entry['lines'] if line in prior_by_line]
        if prior:
            entry['prior_task_records'] = [
                {'relation': record['relation'], 'previous_state': record['previous']['state'],
                 'previous_text': record['previous']['text'], 'current_line': record['current']['original_line']}
                for record in prior[:2]
            ]
            while entry['prior_task_records'] and len(dumps(entry, ensure_ascii=False).encode()) > entry_budget:
                entry['prior_task_records'].pop()
            if not entry['prior_task_records']:
                del entry['prior_task_records']
        inputs.append(entry)
        if (scope := finding.get('task_scope')) is not None:
            by_task[scope].append(entry)

    # Give each request the first and adjacent findings in the same task.
    # Candidate evidence travels with its issue even when the request is split.
    for entries in by_task.values():
        entries.sort(key=lambda entry: entry['evidence_line'])
        for index, entry in enumerate(entries):
            candidates = []
            for other in sorted({0, index - 1, index + 1} - {index}):
                if 0 <= other < len(entries):
                    related = entries[other]
                    candidates.append({'id': related['id'], 'line': related['evidence_line'],
                                       'evidence': related['evidence'][:240]})
            if candidates:
                entry['related_candidates'] = candidates
                # Optional context must fit alongside the issue itself, including on local models.
                while candidates and len(dumps(entry, ensure_ascii=False).encode()) > entry_budget:
                    candidates.pop()
                if not candidates:
                    del entry['related_candidates']
    return inputs


def clean(value, maximum):
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError('问题分析 Agent 返回的内容格式不正确')
    return value.strip()[:maximum]


def order_issues(issues, findings):
    order = {item['id']: index for index, item in enumerate(findings)}
    if not isinstance(issues, list) or len(issues) != len(order) or len(order) != len(findings):
        raise RuntimeError('问题分析 Agent 未覆盖要求分析的问题')
    seen = set()
    for issue in issues:
        if (not isinstance(issue, dict) or not isinstance(issue.get('finding_id'), str)
                or issue['finding_id'] not in order or issue['finding_id'] in seen):
            raise RuntimeError('问题分析 Agent 返回的问题编号无效')
        seen.add(issue['finding_id'])
    return sorted(issues, key=lambda item: order[item['finding_id']])


def impact_record(quote, evidence):
    quote = quote.strip() if isinstance(quote, str) else ''
    if not 0 < len(quote) <= 120:
        return ''
    # Keep the original statement complete, including any qualifiers or negation.
    for row in evidence.splitlines():
        match = LEVEL.search(row)
        message = row[match.end():].lstrip(' :') if match else row.strip()
        if len(message) <= 240 and quote in message:
            return message
    return ''


def validate_report(value, inputs, *, line_offset=0, transform=str):
    ordered = order_issues(value.get('issues'), inputs)
    verified = []
    for issue, entry in zip(ordered, inputs):
        line = entry['evidence_line']
        cause = transform(clean(issue.get('possible_cause'), 120))
        action = transform(clean(issue.get('next_step'), 130))
        stage = issue.get('stage')
        criterion = issue.get('check_result')
        criterion = transform(criterion.strip()[:120]) if isinstance(criterion, str) else ''
        impact = impact_record(issue.get('impact_quote'), entry['evidence'])

        candidates = {other['id']: other['line'] for other in entry.get('related_candidates', [])}
        related = {}
        suggestions = issue.get('related_issues', [])
        if isinstance(suggestions, list):
            for proposed in suggestions:
                identifier = proposed.get('finding_id') if isinstance(proposed, dict) else None
                if not isinstance(identifier, str) or identifier not in candidates:
                    continue
                reason = proposed.get('reason')
                if isinstance(reason, str) and reason.strip():
                    related[identifier] = {'finding_id': identifier, 'line': candidates[identifier] - line_offset,
                                           'reason': transform(reason.strip()[:120])}

        allowed_basis = {line, *entry.get('lines', []), *(candidates[item] for item in related),
                         *(item['line'] for item in entry.get('review_records', []))}
        basis = issue.get('basis_lines', [line])
        mentioned = set(ISSUE_REFERENCE.findall(' '.join((cause, action, criterion))))
        if (not isinstance(basis, list) or not basis
                or any(type(ref) is not int or ref not in allowed_basis for ref in basis)
                or mentioned - {entry['id'], *related}):
            basis = [line]
            cause = '原因待确认'
            action = '核对这条报错涉及的环节和任务标识。'
            criterion = ''
        verified.append({
            'finding_id': issue['finding_id'],
            'stage': stage if stage in ANALYSIS_STAGES else '待确认',
            'impact_quote': impact,
            'possible_cause': cause,
            'basis_lines': sorted({ref - line_offset for ref in basis}),
            'related_issues': list(related.values()),
            'next_step': f'先看日志第 {line} 行，{action}',
            'check_result': criterion,
        })
    return {'issues': verified}


def escape(text):
    return re.sub(r'([\\`*_{}\[\]<>#!|])', r'\\\1', str(text)).replace('\n', ' ')


def build_brief(report, findings, line_offset):
    by_id = {item['id']: item for item in findings}
    groups = {}
    for issue in sorted(report['issues'], key=lambda row: priority(by_id[row['finding_id']])):
        finding = by_id[issue['finding_id']]
        identifier = finding['id']
        evidence = finding['evidence']
        failure = EXPORT_FAILURE.search(evidence) if finding['kind'] == '明确错误' else None
        missing_module = MISSING_MODULE.search(failure[0]) if failure else None
        module = missing_module[1] if missing_module else None
        key = ('export_module', module, priority(finding), finding.get('task_scope')) if module else ('finding', identifier)
        line = finding.get('source_line', finding['line']) + line_offset
        if key in groups:
            groups[key]['related_ids'].append(identifier)
            groups[key]['summary'] = f'多处详情导出失败，日志记录缺少 {module} 模块'
            status = groups[key].get('review_status')
            if status != finding.get('review_status'):
                groups[key]['review_status'] = '待确认'
            continue
        action = issue['next_step']
        criterion = issue.get('check_result')
        if module:
            action = f'先看日志第 {line} 行，确认失败的是哪项详情导出，再请维护人检查运行环境能否加载 {module}。'
        elif finding.get('business_observation') == 'missing_fields':
            action = f'先看日志第 {line} 行和后续结果行数，再对照这次输入的必填列，找出具体缺哪些。'
        elif finding.get('business_observation') == 'margin_standard':
            action = f'先看日志第 {line} 行起的标准和差值，再按同一组织查标准表，确认零是实际值还是默认值。'
        groups[key] = {'id': identifier, 'severity': finding['severity'] if finding['kind'] == '明确错误' else None,
                       'summary': finding['summary'],
                       'next_step': action, 'related_ids': []}
        if issue.get('stage') and issue['stage'] != '待确认':
            groups[key]['stage'] = issue['stage']
        if finding.get('review_status'):
            groups[key]['review_status'] = finding['review_status']
        if criterion and action == issue['next_step']:
            groups[key]['check_result'] = criterion
        if issue.get('related_issues'):
            groups[key]['related_issues'] = issue['related_issues']
    return list(groups.values())[:3]


def render_report(report, findings, complete, *, line_offset=0):
    by_id = {item['id']: item for item in findings}
    lines = ['本轮识别批次已全部处理。' if complete else '部分识别批次未完成，以下结论仅覆盖已处理的内容。']
    if not findings:
        return lines[0] + '\n\n已处理范围内未发现异常线索。'
    for issue in report['issues']:
        finding = by_id[issue['finding_id']]
        cited = list(dict.fromkeys([finding['line'], *finding['lines'][:8]]))[:8]
        lines.extend(['', f"### {escape(finding['id'])} · {escape(finding['kind'])} · {escape(finding['severity'])}",
                      escape(finding['summary']),
                      f"- 日志证据：第 {', '.join(str(line + line_offset) for line in cited)} 行（完整引用见下方识别结果）"])
        if finding.get('severity_note'):
            lines.append('- 分级依据：' + escape(finding['severity_note']))
        if finding.get('error_record_count'):
            lines.append(f"- 引用的报错记录：{finding['error_record_count']} 条")
        for count in finding.get('verified_counts', []):
            lines.append(f"- 本机核对的{escape(count['metric'])}：{count['zero']:,} 条为 0，{count['positive']:,} 条大于 0。")
        if finding.get('review_status'):
            review_lines = finding.get('review_lines', [])
            where = f"（原文第 {'、'.join(str(line + line_offset) for line in review_lines[:8])} 行）" if review_lines else ''
            reason = escape(finding.get('review_reason', ''))
            lines.append(f"- 原文复核为{escape(finding['review_status'])}{where}。{reason}")
        if finding.get('business_observation'):
            lines.append('- 日志中的数值已核对。')
        stage = issue.get('stage', '待确认')
        lines.append('- 疑似环节待确认。' if stage == '待确认' else '- 疑似环节为' + escape(stage) + '。')
        if issue.get('impact_quote'):
            lines.append('- 影响依据见原文「' + escape(issue['impact_quote']) + '」。')
        else:
            lines.append('- 业务影响范围待确认。')
        basis = issue.get('basis_lines', [])
        cause_refs = f"（依据第 {'、'.join(str(line + line_offset) for line in basis)} 行）" if basis else ''
        lines.append('- 可能原因 ' + escape(issue['possible_cause']) + cause_refs)
        for related in issue.get('related_issues', []):
            lines.append(f"- 同一任务标识下的可能关联 {related['finding_id']}（第 {related['line'] + line_offset} 行）。"
                         + escape(related['reason']))
        lines.append('- ' + escape(issue['next_step']))
        if issue.get('check_result'):
            lines.append('- ' + escape(issue['check_result']))
    return '\n'.join(lines)
