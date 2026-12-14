"""Offline T08: verify local annotations and optionally a saved acceptance run, without API calls."""
import argparse
import hashlib
import json
import sqlite3
import tempfile
from pathlib import Path
from time import perf_counter
from zipfile import ZipFile

import alerts
import main
import summary_agents
from log_quality import BusinessObservations

SOURCE = main.LOG_DIR / '2025-09-12.log'
DIGEST = 'b0c393f4909b156a94ab0830238337ee65c6257ba0120e19f1862cc28e16e4ee'
FAULTS = {491, 492, 1690015, 1693750, 1703536, 1744113, 1747848, 1757634}
OBSERVATIONS = {'missing_fields': {1703594, 1703595, 1757692, 1757693},
                'margin_standard': {1703995, 1703996, 1757863, 1757864}}
TASKS = {1665481: 1684960, 1721980: 1739058}


def require(condition, label):
    if not condition:
        raise ValueError(label)


def check_observations(findings):
    seen = {f['business_observation']: set(f['lines']) for f in findings if f.get('business_observation')}
    for key, expected in OBSERVATIONS.items():
        require(expected <= seen.get(key, set()), f'业务线索与标注不符 {key}')


def check_source():
    with SOURCE.open('rb') as source:
        require(hashlib.file_digest(source, 'sha256').hexdigest() == DIGEST, '样本版本不同，不能沿用行号')
    business = BusinessObservations()
    start = perf_counter()
    counts = main.scan_log(SOURCE, observations=business)['counts']
    check_observations(business.findings(str))
    with tempfile.TemporaryDirectory() as folder:
        directory = Path(folder) / 'index'
        related = business.related_lines()
        stats = summary_agents.build_preview(SOURCE, directory, batch_bytes=summary_agents.BATCH_BYTES - 100,
                                            transform=summary_agents.redact_sample, retain_details=True,
                                            related_lines=related)
        preview = directory / 'model_preview.jsonl'
        _, batches, _ = summary_agents.read_batches(preview)
        elapsed = perf_counter() - start
        require(stats['records'] == counts['records'] == 1758477, '原文记录数不一致')
        with preview.open(encoding='utf-8') as stream:
            pairs = {(r['task_start'], r['task_finish']) for r in map(json.loads, stream) if r.get('task_finish')}
        for line, end in TASKS.items():
            require({b for a, b in pairs if a == line} == {end}, f'任务起止不匹配 {line}')
        refs = {ref.line for _, table, _ in batches for ref in table.values() if ref.sampled}
        require(FAULTS <= refs, f'以下标注缺少代表原文 {sorted(FAULTS - refs)}')
        require(FAULTS <= {ref.line for ref in batches[0][1].values() if ref.sampled}, '首批未覆盖故障标注')
        require(set(TASKS) | set(TASKS.values()) <= refs, '任务起止缺少原文')
        observed = {}
        for index, (payload, table, _) in enumerate(batches):
            for row in map(json.loads, payload.splitlines()):
                if 'related' in row and 'sample' in row:
                    observed[table[row['ref']].line] = (row['related'], index)
        require(set(observed) == set.union(*OBSERVATIONS.values()), '业务标注缺少模型可见的原文')
        for line, label in related.items():
            require(observed[line][0] == label, '业务样本配对不一致')
            require(len({observed[k][1] for k in related if related[k] == label}) == 1, '同组业务标注未同批提交')
        print(f"local only: {stats['records']} records, {stats['groups']} groups, {len(batches)} batches, "
              f"{len(FAULTS)} marked lines, {len(TASKS)} task pairs, {len(OBSERVATIONS)} observations, "
              f"{len(observed)} business lines, {len(refs)} samples, {stats['tier_groups']}, {elapsed:.2f}s")


def check_saved(folder):
    # Only read the isolated acceptance database and its ZIP. Never start the app or send notifications.
    uri = (folder / 'result.sqlite3').resolve().as_uri() + '?mode=ro'
    with sqlite3.connect(uri, uri=True) as db:
        key, status, elapsed, encoded = db.execute(
            "SELECT id,status,elapsed,result FROM analyses WHERE filename=? AND trigger='scheduled' "
            "ORDER BY created_at DESC LIMIT 1", (SOURCE.name,)).fetchone()
    result = json.loads(encoded)
    agents = result['agents']
    rec = agents['recognition']
    require(status == 'completed' and rec['complete'] and elapsed <= 600, '历史任务不符合完成条件')
    require(rec['total_records'] == 1758477 and rec['processed_batches'] == rec['total_batches']
            and not rec['omitted_findings'], '历史任务有未覆盖批次或遗漏')
    findings = rec['findings']
    check_observations(findings)
    ids = {issue['finding_id'] for issue in agents['analysis_report']['issues']}
    require(ids == {f['id'] for f in findings}, '问题分析编号不完整')
    errors = [f for f in findings if f['kind'] == '明确错误']
    hits = {line for f in errors for line in f['lines']} & FAULTS
    require(hits == FAULTS, '明确错误标注未全部命中')
    eligible = {item['evidence_id'] for item in alerts.candidates(result, True).values()}
    with ZipFile(folder / 'evidence' / f'{key}.zip') as archive, SOURCE.open('rb') as source:
        items = json.loads(archive.read('manifest.json'))['records']
        require(len(items) == result['evidence_backup']['records'], '证据数量不一致')
        cited = set()
        for record in items:
            source.seek(record['start_byte'])
            raw = source.read(record['end_byte'] - record['start_byte'])
            require(raw == archive.read(record['file']), '归档与原文不匹配')
            cited.update(record['cited_lines'])
        require(all(set(f['lines']) <= cited for f in findings), '存在缺失证据的分析')
    print(f"saved {agents['model']}: {elapsed}s, {len(hits)} marked lines, {len(errors)} errors, "
          f"{len(ids)} analyzed, {len(eligible)} eligible alert groups, {len(items)} verified ZIP entries, "
          f"{rec['review']['pending']} pending reviews")


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--saved', type=Path, help='isolated acceptance folder with result.sqlite3 and evidence/')
    args = parser.parse_args()
    check_source()
    if args.saved:
        check_saved(args.saved)
