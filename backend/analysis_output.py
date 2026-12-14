"""Validate concise model advice and render it with program-owned evidence."""
import re

from evidence import EXPORT_FAILURE, MISSING_MODULE, priority


def clean(value, maximum):
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError('问题分析 Agent 返回的内容格式不正确')
    return value.strip()[:maximum]


def validate_report(value, findings):
    issues = value.get('issues')
    expected = {item['id'] for item in findings}
    if not isinstance(issues, list) or len(issues) != len(expected) or len(expected) != len(findings):
        raise RuntimeError('问题分析 Agent 未覆盖要求分析的问题')
    seen = set()
    result = []
    for issue in issues:
        if (not isinstance(issue, dict) or not isinstance(issue.get('finding_id'), str)
                or issue['finding_id'] not in expected or issue['finding_id'] in seen):
            raise RuntimeError('问题分析 Agent 返回的问题编号无效')
        seen.add(issue['finding_id'])
        result.append({'finding_id': issue['finding_id'], 'possible_cause': clean(issue.get('possible_cause'), 120),
                       'next_step': clean(issue.get('next_step'), 160)})
    order = {item['id']: index for index, item in enumerate(findings)}
    return {'issues': sorted(result, key=lambda item: order[item['finding_id']])}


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
        key = ('export_module', module, priority(finding)) if module else ('finding', identifier)
        line = finding.get('source_line', finding['line']) + line_offset
        if key in groups:
            groups[key]['related_ids'].append(identifier)
            groups[key]['summary'] = f'多处详情导出失败，日志记录缺少 {module} 模块'
            continue
        action = issue['next_step']
        if module:
            action = f'先看日志第 {line} 行，确认失败的是哪项详情导出，再请维护人检查运行环境能否加载 {module}。'
        elif finding.get('business_observation') == 'missing_fields':
            action = f'先看日志第 {line} 行和后续结果行数，再对照这次输入的必填列，找出具体缺哪些。'
        elif finding.get('business_observation') == 'margin_standard':
            action = f'先看日志第 {line} 行起的标准和差值，再按同一组织查标准表，确认零是实际值还是默认值。'
        groups[key] = {'id': identifier, 'severity': finding['severity'] if finding['kind'] == '明确错误' else None,
                       'summary': finding['summary'],
                       'next_step': action, 'related_ids': []}
    return list(groups.values())[:3]


def render_report(report, findings, complete, *, summary=False, line_offset=0, incremental=False):
    by_id = {item['id']: item for item in findings}
    if summary:
        coverage = '模型已处理全部摘要批次，结论基于聚合信息和代表原文。' if complete else '部分摘要批次未完成，结论仅基于已处理的摘要及代表原文。'
    else:
        coverage = '日志识别已完整覆盖。' if complete else '仍有日志未识别，不能判断整体正常。'
        if incremental:
            coverage = '本轮巡检范围已完整识别。' if complete else '本轮巡检范围仅部分识别。'
    lines = [coverage]
    if not findings:
        return lines[0] + '\n\n已处理范围内未发现异常线索；这不代表业务一定正常。'
    lines.append('先查看明确错误，再核查待确认线索；证据可定位不代表原因和影响已经证实。')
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
            lines.append(f"- 原文复核：{escape(finding['review_status'])}。")
        if finding.get('business_observation'):
            lines.append('- 日志中的数值已核对。')
        lines.extend(['- 业务影响：待确认。',
                      '- 待确认原因：' + escape(issue['possible_cause']),
                      '- 先做这一步：' + escape(issue['next_step'])])
    return '\n'.join(lines)
