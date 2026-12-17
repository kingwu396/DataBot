"""Offline end-to-end quality probes. Run from backend with PYTHONPATH=. (see report)."""
import argparse
import asyncio
import io
import json
import re
import time
from collections import Counter
from contextlib import ExitStack
from dataclasses import dataclass
from unittest.mock import patch
from zipfile import ZipFile

import feishu
import main
import model_agents
import summary_agents
import summary_review
import test_alerts as fixture


@dataclass
class Case:
    name: str
    records: list[str]
    # Expected source line -> final level. Identical events can share an analysis.
    expected: dict[int, str]
    fault: str = ''
    upload: bool = False


def cases():
    log = fixture.log
    for count in (79, 80, 81, 1000):
        for position in (count, 1):
            records = [log('局部校验失败', location=i) for i in range(1, count + 1)]
            records[position - 1] = log('关键任务整体失败', 'CRITICAL', position)
            levels = dict.fromkeys(range(1, count + 1), '一般')
            levels[position] = '严重'
            label = f'T01-{count}-' + ('last' if position == count else 'first')
            yield Case(label, records, levels)
            if count == 81:
                yield Case(label + '-multi', records, levels, 'multi')
                if position == count:
                    yield Case('T01-81-split', records, levels, 'split')
            if count == 80 and position == count:
                yield Case('T01-local', records + [log('缺失字段: 2 个', 'INFO'),
                                                   log('77天毛利标准: 0 元/只', 'INFO'),
                                                   log('毛利匹配差: 3 元/只', 'INFO')],
                           {**levels, 81: '待确认', 82: '待确认', 83: '待确认'})

    for label, details, level in (
        ('upgrade', ['仅个别对象受影响', '关键任务整体失败'], '严重'),
        ('reverse', ['关键任务整体失败', '仅个别对象受影响'], '严重'),
        ('unsupported', ['仅个别对象受影响', '重复报告局部失败'], '一般'),
    ):
        records = [log('同步失败') + f'Traceback (most recent call last):\nRuntimeError: {detail}\n'
                   for detail in details]
        yield Case('T02-' + label, records, {1: level, 4: level})
    for upload in (False, True):
        yield Case('T03-' + ('upload' if upload else 'inspection'),
                   [log('局部错误', location=i) for i in range(1, 4)] + [log('关键任务整体失败', 'CRITICAL')],
                   {1: '一般', 2: '一般', 3: '一般', 4: '严重'}, upload=upload)
    repeated = [log('对象 A 数值 -1 校验失败')] * 1000
    repeated[499] = log('对象 B 数值 -99，关键任务整体失败', 'CRITICAL')
    yield Case('T04-repeat', repeated, {1: '一般', 500: '严重'})
    for skipped in (0, 4000):
        yield Case(f'T05-skip-{skipped}', [log(f'读取10000条，写出6000条，跳过{skipped}条', 'INFO')],
                   {} if skipped else {1: '待确认'})
    yield Case('T06-task', [log('批次 east 开始同步', 'INFO'), log('批次 west 已完成同步', 'INFO'),
                           log('批次 east 重试成功，已完成同步', 'INFO')], {}, 'review')
    yield Case('T07-normal', [log('任务成功，预期零条结果', 'INFO')], {})
    for fault in ('timeout', 'truncated', 'missing_id', 'archive'):
        yield Case('T07-' + fault, [log('关键任务整体失败', 'CRITICAL')], {}, fault)


class Model:
    """Only respond to references actually supplied to the model. Never call a service."""

    def __init__(self, case):
        self.case = case
        self.responses = []
        self.reviewed = []
        self.splits = 0
        # R references restart in each summary batch. Resolve them independently
        # of the program under test, even when that program drops a finding.
        self.source_lines = {}
        self.offsets = {}
        line, offset = 1, 0
        for record in case.records:
            self.source_lines.setdefault(record[20:].rstrip(), line)
            self.offsets[f'B{offset}'] = line
            line += record.count('\n')
            offset += len(record.encode())

    def __call__(self, config, system, user, timeout):
        body = user.split('\n', 1)[1]
        if system == model_agents.ANALYZE_SYSTEM:
            if self.case.fault == 'missing_id':
                return '{"issues":[]}'
            return fixture.fake_model(config, system, user, timeout)
        if system == summary_review.REVIEW_SYSTEM:
            reviews = []
            for query in json.loads(body):
                refs = [r['ref'] for r in query['records'] if r['same_task_completed']]
                self.reviewed.extend(refs)
                reviews.append({'id': query['id'], 'refs': refs, 'decision': '排除'})
            return json.dumps({'reviews': reviews})
        if self.case.fault == 'timeout':
            raise model_agents.ModelError('模拟模型超时', True)
        if self.case.fault == 'truncated':
            raise model_agents.ModelLengthError('模拟输入截断')
        if system.startswith(model_agents.IDENTIFY_SYSTEM):
            samples = []
            for ref, line in re.findall(r'^\[(B\d+)\] (.*)$', body, re.M):
                if 'sync.py[line:' in line:
                    samples.append(([ref], line))
                else:
                    samples[-1][0].append(ref)
                    samples[-1] = (samples[-1][0], samples[-1][1] + '\n' + line)
        else:
            samples = [([row['ref']], row['sample']) for row in map(json.loads, body.splitlines())
                       if 'sample' in row]
        if self.case.fault == 'split' and len(samples) > 50:
            self.splits += 1
            raise model_agents.ModelLengthError('模拟长度限制')
        findings, returned = [], []
        for refs, text in samples:
            if '开始同步' in text:
                level, kind, title = '待确认', '待确认线索', '未见完成记录'
            elif '跳过0条' in text:
                level, kind, title = '待确认', '待确认线索', '输入输出差额需核对'
            elif '] ERROR:' in text or '] CRITICAL:' in text:
                # Deliberately inject one unsupported severity for the negative control.
                severe = '关键任务整体失败' in text or '重复报告局部失败' in text
                level, kind, title = '严重' if severe else '一般', '明确错误', text.split(': ')[-1].strip()
            else:
                continue
            findings.append(dict(refs=refs, summary=title, severity=level, kind=kind))
            line = self.offsets[refs[0]] if refs[0].startswith('B') else self.source_lines[text]
            returned.append(dict(line=line, **findings[-1]))
        self.responses.append(returned)
        return json.dumps({'findings': findings}, ensure_ascii=False)


async def upload(content, mode):
    file = main.UploadFile(file=io.BytesIO(content), filename='case.log')
    job = await main.upload(file) if mode == 'auto' else await main.upload(file, mode)
    async with asyncio.timeout(10):
        while True:
            row = main.get_analysis(job['id'])
            if row['status'] in ('completed', 'partial', 'failed'):
                return row
            await asyncio.sleep(.01)


def evidence(job, content):
    if (job['result'].get('evidence_backup') or {}).get('status') != 'completed':
        return {}
    files = {}
    with ZipFile(main.download_evidence(job['id']).path) as archive:
        for item in json.loads(archive.read('manifest.json'))['records']:
            data = archive.read(item['file'])
            if content[item['start_byte']:item['end_byte']] != data:
                raise ValueError('归档证据与输入不一致')
            for line in item['cited_lines']:
                files[line] = item['file']
    return files


def run(case, mode):
    sandbox = fixture.AlertTests()
    model = Model(case)
    config = {**fixture.CONFIG, 'mode': mode}
    content = ''.join(case.records).encode()
    with ExitStack() as stack:
        stack.callback(sandbox.doCleanups)
        stack.enter_context(patch.object(main, 'run_due_inspection', lambda: None))
        stack.enter_context(patch.object(main, 'run_due_backup', lambda: None))
        sandbox.setUp()
        sandbox.configure()
        stack.enter_context(patch.object(main, 'task_settings', return_value=config))
        stack.enter_context(patch.object(model_agents, 'call_model', model))
        if case.fault == 'multi':
            stack.enter_context(patch.object(model_agents, 'CHUNK_BYTES', 2400))
            stack.enter_context(patch.object(summary_agents, 'MAX_BATCH_REFS', 40))
        if case.fault == 'review':
            stack.enter_context(patch.object(summary_agents, 'MAX_BATCH_REFS', 1))
            stack.enter_context(patch.object(model_agents, 'CHUNK_BYTES',
                                             max(len(record.encode()) for record in case.records) + 1))
        if case.fault == 'archive':
            stack.enter_context(patch('evidence_backup.os.replace', side_effect=PermissionError))
        start = time.perf_counter()
        if case.upload:
            job = asyncio.run(upload(content, mode))
        else:
            sandbox.log.write_bytes(content)
            key = main.new_job(sandbox.log.name, incremental=True)
            main.inspect_file(key, sandbox.log, config)
            job = main.get_analysis(key)
        elapsed = round(time.perf_counter() - start, 4)
        with main.connect() as db:
            state = db.execute('SELECT state FROM inspection_checkpoints').fetchone()
            checkpoint = json.loads(state[0]) if state else {}
            queued = db.execute('SELECT count(*) FROM alert_inputs').fetchone()[0]
        sandbox.tick()
        alerts = main.get_alerts()
        files = evidence(job, content)
        preview = ''
        if job['status'] == 'completed' and main.alerts.candidates(job['result'], True):
            preview = '\n'.join(main.preview_feishu(
                job['id'], feishu.PreviewRequest(profile_id=sandbox.profile['id']))['messages'])
        return evaluate(case, mode, model, job, checkpoint, queued, alerts, files, preview, elapsed)


def evaluate(case, mode, model, job, checkpoint, queued, alerts, files, preview, elapsed):
    agents = job['result'].get('agents') or {}
    recognition = agents.get('recognition') or job['result'].get('recognition_progress') or {}
    segments = recognition.get('segments', [])
    raw = [item for segment in segments for item in segment['findings']]
    segment_lines = {line for item in raw for line in item['lines']}
    groups = recognition.get('findings', [])
    by_line = {line: item for item in groups for line in item['lines']}
    analyzed = {item['finding_id'] for item in agents.get('analysis_report', {}).get('issues', [])}
    brief = [item['id'] for item in agents.get('brief', [])]
    sent = {item['case_id'] for item in alerts['deliveries']
            if item['status'] == 'sent' and item['case_id'] is not None}
    cases = {item['evidence_id']: item for item in alerts['cases']}
    returned = {item['line']: item for batch in model.responses for item in batch}
    problems = []
    trace = []

    def check(condition, label):
        if not condition:
            problems.append(label)

    failed = case.fault in ('timeout', 'truncated', 'missing_id', 'archive')
    if failed:
        check(job['status'] in ('failed', 'partial') and checkpoint.get('pending')
              and not checkpoint.get('checkpoint') and not queued and not cases, 'failure-state')
        stage = {'missing_id': 'analyzing', 'archive': 'backing_up'}.get(case.fault, 'recognizing')
        check(job['result'].get('failure_stage', job['result'].get('agent_stage')) in (stage, 'partial'), 'failure-stage')
    else:
        check(job['status'] == 'completed' and (case.upload or 'checkpoint' in checkpoint), 'completion')
        check(not recognition.get('omitted_findings'), 'omitted')
        check(analyzed == {item['id'] for item in groups} and len(analyzed) == len(groups), 'analysis-count')
        if not case.expected:
            check(not groups and not cases and not queued, 'false-positive')
    if case.fault == 'review':
        check(model.reviewed == ['V3'] and len(segments) == 3, 'task-link')
    if case.fault == 'multi':
        check(len(segments) > 1, 'multi-batch')
    if case.fault == 'split':
        check(model.splits > 0, 'split-not-exercised')
    if case.upload:
        check(not queued and not cases and not alerts['deliveries'], 'upload-auto')
    if case.name.startswith('T01'):
        expected_model = len(case.expected) if case.name != 'T01-local' else 80
        check(set(returned) == set(range(1, expected_model + 1)), 'model-input')
    if case.name.startswith('T02'):
        check(len(cases) == 1 and len(raw) == 2, 'merge')
    if case.name.startswith('T04'):
        represented = sum(item.get('represented_records', item['occurrences']) for item in groups)
        check(represented == 1000 and len(cases) == 2, 'repeat-count')
    for line, expected in case.expected.items():
        item = by_line.get(line, {})
        key = item.get('id')
        alert = cases.get(key, {})
        status = 'sent' if alert.get('id') in sent else 'pending' if alert else None
        if not item:
            check(False, 'group' if line in segment_lines else 'segment')
        else:
            check(item['severity'] == expected, 'severity')
            check(key in analyzed, 'analysis')
            if not case.upload and expected in ('严重', '一般'):
                check(alert.get('severity') == expected and status == ('sent' if expected == '严重' else 'pending'), 'alert')
            if expected == '待确认':
                check(not alert, 'unexpected-alert')
            if expected == '严重' and not case.name.startswith('T02'):
                check(brief[:1] == [key] and preview.startswith('DataBot 严重告警')
                      and f'/{key}\n' in preview, 'brief')
        check(line in files, 'zip')
        trace.append(dict(line=line, expected=expected, model=returned.get(line, {}).get('severity'),
                          segment=line in segment_lines,
                          id=key, actual=item.get('severity'), analyzed=key in analyzed,
                          file=files.get(line), alert=status))
    return dict(case=case.name, mode=mode, status=job['status'], elapsed=elapsed,
                batches=len(segments), returned=sum(map(len, model.responses)), kept=len(raw),
                grouped=len(groups), analyzed=len(analyzed), omitted=recognition.get('omitted_findings', 0),
                zip=len(set(files.values())), alerts=len(cases), sent=len(sent), brief=brief,
                preview=re.findall(r'/(F\d+)\n', preview), problems=dict(Counter(problems)),
                checkpoint='checkpoint' in checkpoint, pending='pending' in checkpoint,
                queued=queued, stage=job['result'].get('failure_stage'), splits=model.splits,
                trace=trace, reviewed=model.reviewed,
                responses=sorted(model.responses, key=lambda batch: batch[0]['line'] if batch else 0))


def matrix():
    for case in cases():
        for mode in ('raw', 'summary', 'auto'):
            yield run(case, mode)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--json', action='store_true', help='include per-line trace and synthetic replies')
    parser.add_argument('--strict', action='store_true', help='exit nonzero on unmet targets')
    args = parser.parse_args()
    results = list(matrix())
    failures = sum(bool(r['problems']) for r in results)
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        print('case mode status seconds batches returned kept groups analyzed zip alerts sent issues')
        for row in results:
            print(*(row[key] for key in ('case', 'mode', 'status', 'elapsed', 'batches', 'returned',
                                        'kept', 'grouped', 'analyzed', 'zip', 'alerts', 'sent', 'problems')))
        print(f'{len(results)} cases, {failures} unmet targets')
    if failures and args.strict:
        raise SystemExit(1)
