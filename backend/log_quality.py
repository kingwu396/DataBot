"""Business counts whose scope can be reconstructed from the source records."""

import re
from decimal import Decimal
from hashlib import sha256

from evidence import ERROR_HEADER, resolve_finding

COUNT_PATTERNS = (
    ('result_rows', re.compile(r'计算完成[，,]\s*共([0-9]{1,9})\s*条结果')),
    ('matched_income_rules', re.compile(r'最终匹配到\s*([0-9]{1,9})\s*条收入(?:部分)?补贴[/／]扣款规则')),
)
COUNT_LABELS = {'result_rows': '计算结果数', 'matched_income_rules': '最终匹配的收入规则数'}
BALANCE = re.compile(
    r'(?:读取|预计)\s*([0-9]{1,9})\s*(条|个对象)\s*[，,]\s*(?:实际)?(?:写[入出]|完成)\s*'
    r'([0-9]{1,9})\s*(条|个对象)(?:\s*[，,]\s*(?:业务|正常)?(?:跳过|过滤)\s*([0-9]{1,9})\s*(条|个对象))?'
    r'(?=\s*(?:$|[。；;，,]))'
)
TASK_ID = re.compile(
    r'(?:批次(?:\s*ID)?(?:\s*[:=：]\s*|\s+)|任务\s*ID\s*[:=：]\s*)'
    r'([A-Za-z0-9][A-Za-z0-9_./+=-]{0,100})(?![A-Za-z0-9_./+=-])', re.I
)
SOURCE_TIME = re.compile(r'^\d{4}[-/]\d{2}[-/]\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[,.]\d+)?')
INFO_BODY = re.compile(r'^.*?\]\s*INFO\s*:\s*(.+)$', re.I)
LOSS_CLAIM = re.compile(r'(?:数据|记录|结果)?(?:已|发生|疑似|可能)?(?:丢失|缺失|少写|漏写|漏掉|丢了)'
                        r'(?:了|约)?\s*(?:\d+\s*(?:条|个对象))?(?:数据|记录|结果)?[。！!]?')
PRICING_HEADER = re.compile(r'prebreed_pricing_constraints\.py\[line:\d+\]\s+INFO:\s*(recovery_price|chick_price|feed_price)变量匹配统计')
PRICING_FIELDS = ('总变量数:', '匹配变量:', '未匹配变量:', '匹配率:')
PRICING_FIELD_PREFIX = re.compile(r'prebreed_pricing_constraints\.py\[line:\d+\]\s+INFO:\s*')
PRICING_START = re.compile(r'^开始构建(recovery_price|chick_price|feed_price)养前定价约束(?:\s+-.*)?$')
PRICING_END = re.compile(r'^(recovery_price|chick_price|feed_price)养前定价约束构建完成(?:\s+-.*)?$')

BUSINESS_RECORD = re.compile(r'^\d{4}[-/]\d{2}[-/]\d{2}[ T]\S+\s+([\w.]+)\[line:\d+\]\s+(?:INFO|WARN(?:ING)?):\s*(.*)')
MISSING_FIELDS = re.compile(r'缺失字段\s*[:：]\s*(\d{1,9})\s*个')
RESULT_ROWS = re.compile(r'.+?结果处理完成[，,]\s*共生成\s*(\d{1,9})\s*行数据')
MARGIN_STANDARD = re.compile(r'77天毛利标准\s*[:：]\s*(-?\d{1,9}(?:\.\d{1,9})?)\s*元/只')
MARGIN_DIFFERENCE = re.compile(r'毛利匹配差\s*[:：]\s*(-?\d{1,9}(?:\.\d{1,9})?)\s*元/只')
MARGIN_START = '开始计算各库存组织77天只毛利'
BUSINESS_PATTERNS = {
    'missing_fields': re.compile(r'缺失字段|缺.{0,8}字段|字段.{0,8}缺'),
    'margin_standard': re.compile(r'毛利标准|毛利匹配差'),
}


QUANTIFIED_SCOPE = re.compile(r'(?:全部|所有|每个|全批|均|每条|全都|都(?:是|没有|为|返回|匹配))')
COUNT_CONCLUSION = re.compile(r'\d|为零|零条|为空|无结果|无匹配|未匹配')
COUNT_TOPICS = {'result_rows': re.compile(r'结果|返回|产出'), 'matched_income_rules': re.compile(r'收入|匹配')}


def check_quantities(finding, source_stats, *, claims=(), ref_groups=None, repeated=False):
    numeric = COUNT_CONCLUSION.search(finding['summary'])
    relevant = {(group, metric) for group, metric in source_stats if numeric and COUNT_TOPICS[metric].search(finding['summary'])}
    submitted = set()
    valid = isinstance(claims, (list, tuple))
    if valid:
        for claim in claims:
            if (not isinstance(claim, dict) or not isinstance(claim.get('ref'), str)
                    or not ref_groups or claim['ref'] not in ref_groups):
                valid = False
                break
            metric = claim.get('metric')
            key = (ref_groups[claim['ref']], metric) if isinstance(metric, str) else None
            expected = source_stats.get(key)
            if not expected or any(type(claim.get(field)) is not int or claim[field] != expected[field]
                                   for field in ('zero', 'positive')):
                valid = False
                break
            submitted.add(key)
    selected = relevant | submitted
    if selected:
        finding['verified_counts'] = [{'metric': COUNT_LABELS[metric], **source_stats[group, metric]}
                                      for group, metric in sorted(selected)]
        statistic_lines = {row[key] for row in finding['verified_counts'] for key in ('zero_line', 'positive_line') if key in row}
        finding['lines'] = sorted(set(finding['lines']) | statistic_lines)
        label = '、'.join(sorted({COUNT_LABELS[metric] for _, metric in selected}))
        finding['summary'] = f'{label}有零值记录，实际分布见原文统计，业务影响待确认'
        if not any(row['zero'] for row in finding['verified_counts']):
            finding['summary'] = f'{label}分布见原文统计，业务影响待确认'
        if not finding['error_record_count']:
            finding.update(kind='待确认线索', severity='待确认')
    elif numeric and QUANTIFIED_SCOPE.search(finding['summary']) and repeated:
        finding['summary'] = '代表记录提示数量或结果可能存在差异，整组情况待原文复核'
        valid = False
    finding['quantity_validation'] = ('verified' if valid and selected and submitted == selected
                                       else 'corrected' if selected else 'pending' if not valid else None)
    if not valid or submitted != selected:
        finding['needs_review'] = True


def count_fact(sample):
    for name, pattern in COUNT_PATTERNS:
        match = pattern.search(sample)
        if match:
            return name, int(match[1])
    return None


def balance_fact(sample):
    if ('读取' not in sample and '预计' not in sample) or '\n' in sample:
        return None
    match = BALANCE.search(sample)
    if match and match[2] == match[4] and match[6] in (None, match[2]):
        # A missing explanation is unknown. Never infer that nothing was skipped.
        return int(match[1]), int(match[3]), int(match[5]) if match[5] else None
    return None


def ground_recognition(finding, item, references, task_keys):
    """Attach only attributes observable in the cited, already transformed text."""
    texts = [references[key]['text'].strip() for key in finding['refs']]
    stamp = SOURCE_TIME.match(texts[0])
    tasks = {m[1] for text in texts for m in TASK_ID.finditer(text)}
    finding['source_time'] = stamp[0] if stamp else None
    finding['source_task'] = next(iter(tasks)) if len(tasks) == 1 else None
    # Every cited record must agree. Task keys come from the source before masking.
    scopes = set(task_keys)
    if len(scopes) == 1 and None not in scopes:
        finding['task_key'] = scopes.pop()
    finding.setdefault('needs_review', item.get('needs_review') is True)

    # A bare INFO count comparison alone never proves a failure. Do not apply
    # this correction to errors, other messages, stack traces or multiple sources.
    if len(texts) != 1 or finding['error_record_count'] or not (body := INFO_BODY.fullmatch(texts[0])):
        return
    message = body[1].rstrip('。')
    if task := TASK_ID.match(message):
        message = message[task.end():].lstrip(' ，,')
    match = BALANCE.fullmatch(message)
    if not match or not (balance := balance_fact(message)):
        return
    incoming, written, skipped = balance
    unit = match[2]
    gap = incoming - written - (skipped or 0)
    if gap:
        note = '未注明跳过或过滤数量' if skipped is None else f'已计入跳过或过滤的 {skipped} {unit}'
        finding['summary'] = f'还有 {abs(gap)} {unit}差额待核对（{note}），请检查处理记录。'
    elif skipped and finding.get('represented_records', 1) == 1 and LOSS_CLAIM.fullmatch(finding['summary']):
        # Exclude only a standalone loss claim contradicted by explicit filtering.
        # Keep the original judgment and its line in the segment for inspection.
        finding['exclusion_reason'] = f'原文数量相符，{incoming} {unit}中完成 {written} {unit}，跳过或过滤 {skipped} {unit}。'
        finding['review_lines'] = finding['lines'].copy()
        return
    elif finding['kind'] == '明确错误' or LOSS_CLAIM.fullmatch(finding['summary']):
        finding['summary'] = '这条记录的数量能对上，无法据此认定有数据缺失。'
    finding.update(kind='待确认线索', severity='待确认')


def task_key(sample):
    if '批次' not in sample and '任务' not in sample:
        return None
    identifiers = {('batch' if match[0].startswith('批次') else 'task', match[1])
                   for match in TASK_ID.finditer(sample.partition('\n')[0])}
    if len(identifiers) != 1:
        return None
    kind, identifier = identifiers.pop()
    return sha256(f'{kind}:{identifier}'.encode()).hexdigest()


TASK_HEADER = re.compile(r'([\w./-]+)\[line:\d+\]\s*(\w+)\s*:\s*(.*)', re.I)
TASK_OPERATIONS = re.compile(r'养前定价|同步|校验|训练|预测|导出|上传|写入|写出|计算|处理')
TENTATIVE_STATUS = re.compile(r'如果|假设|是否|可能|预计|待确认|计划|并未|未能|没有|尚未|并非|模拟|未发生|避免|未最终失败')
RUN_START = re.compile(r'^(?:本批|本轮|任务)?\s*(?:重新开始|再次开始|开始|启动)|(?:同步|训练|预测|导出|上传)开始')
RETRYING = re.compile(r'(?:准备|正在|等待|计划|开始|将要)\s*(?:.{0,8})重试|重试中|重试已开始|'
                      r'未完成|仅完成|部分完成|又失败|再次失败')
FINAL_FAILURE = re.compile(r'最终失败|重试(?:次数|机会)?(?:已)?(?:用尽|耗尽)|'
                           r'所有重试(?:均)?失败|失败[，, ]*(?:并|后)?(?:已)?(?:终止|放弃|不再重试)|以失败结束')
RETRY_SUCCESS = re.compile(
    r'^(?:任务|本批|本轮)?\s*(?:第\s*\d+\s*次\s*)?(?:重试成功|重试后(?:已)?完成)(?=$|[\s，,。:：])'
)
DONE = re.compile(r'^(?:任务|本批|本轮|数据)?\s*(?:已完成(?:同步|校验|训练|预测|导出|上传|计算|处理)?|'
                  r'(?:同步|校验|训练|预测|导出|上传|计算|处理)(?:已完成|成功|正常结束)|'
                  r'正常结束|执行成功)(?=$|[\s，,。:：])')
TASK_FAILURE = re.compile(r'失败|出错|异常中止|异常终止|\bfailed\b', re.I)
WRITE_COUNT = re.compile(r'^(?:已)?写[出入]\s*\d+\s*(?:条|行|个)')


def task_fault_key(sample):
    """Select a logged task error for model follow-up, with exact-repeat deduplication."""
    header = sample.partition('\n')[0]
    match = ERROR_HEADER.search(header)
    if match and TASK_ID.search(match[3]) and TASK_FAILURE.search(match[3]) and not FINAL_FAILURE.search(match[3]):
        return match.groups()


def task_position(task, line, sample):
    """Index explicit state transitions separately from ordinary statements."""
    header = TASK_HEADER.search(sample.partition('\n')[0])
    if not header:
        return task, line, None, ''
    emitter, level, message = header.groups()
    message = TASK_ID.sub('', message).strip(' ，,：:')
    retry = RETRY_SUCCESS.match(message)
    operation_text = message
    if retry and WRITE_COUNT.match(message[retry.end():].lstrip(' ，,。:：')):
        operation_text = message[:retry.end()]
    phases = set(TASK_OPERATIONS.findall(operation_text))
    # Output counts can accompany a status without making writes a separate stage.
    if len(phases) > 1:
        phases -= {'写入', '写出'}
    if len(phases) > 1:
        return task, line, None, ''
    operation = emitter + ':' + ('养前定价' if task.startswith('pricing:') else next(iter(phases), ''))
    if FINAL_FAILURE.search(message) and not TENTATIVE_STATUS.search(message):
        state = 'final_failure'
    elif level.upper() in ('ERROR', 'CRITICAL', 'FATAL'):
        state = 'failed'
    elif RETRYING.search(message):
        state = 'in_progress'
    elif TENTATIVE_STATUS.search(message):
        state = ''
    elif '失败' in message:
        state = 'failed'
    elif retry:
        state = 'retry_success'
    elif RUN_START.search(message):
        state = 'start'
    elif completed := DONE.match(message):
        state = 'in_progress' if message[completed.end():].lstrip()[:1].isdigit() else 'complete'
    elif PRICING_END.fullmatch(message):
        state = 'complete'
    else:
        state = ''
    return task, line, operation, state


class PricingContext:
    def __init__(self):
        self.section = None
        self.index = 0
        self.header_line = None
        self.run = None
        self.completed = {}

    def read(self, sample, line):
        if 'prebreed_pricing_constraints.py' not in sample:
            self.section = None
            return None, None, None
        field = PRICING_FIELD_PREFIX.sub('', sample, count=1).strip()
        start = PRICING_START.fullmatch(field)
        if start:
            self.section = None
            self.run = (start[1], line)
            return start[1], line, line
        finish = PRICING_END.fullmatch(field)
        if finish and self.run and self.run[0] == finish[1]:
            name, start_line = self.run
            self.completed[start_line] = line
            self.run = None
            self.section = None
            return name, start_line, start_line
        header = PRICING_HEADER.search(sample)
        if header:
            self.section = header[1]
            self.header_line = line
            self.index = 0
            return self.section, self.header_line, self.run_line(self.section)
        if self.section:
            if field.startswith(PRICING_FIELDS[self.index]):
                section = self.section
                self.index += 1
                if self.index == len(PRICING_FIELDS):
                    self.section = None
                return section, self.header_line, self.run_line(section)
        self.section = None
        return None, None, None

    def run_line(self, section):
        return self.run[1] if self.run and self.run[0] == section else None


class BusinessObservations:
    """Keep bounded, paired evidence for facts that can be checked without a model."""

    def __init__(self):
        self.fields = 0
        self.field_examples = []
        self.margin_previous = None
        self.margin_pairs = self.zero_standards = 0
        self.margin_example = None
        self.latest_margin_example = None

    def read(self, line, text):
        if not any(label in text for label in ('缺失字段', '结果处理完成', '77天毛利标准', '毛利匹配差', MARGIN_START)):
            return
        entry = BUSINESS_RECORD.match(text)
        if not entry:
            return
        source, message = entry[1], entry[2].strip()
        if message == MARGIN_START:
            self.latest_margin_example = self.margin_previous = None
            return
        record = (line, text[:800])
        missing = MISSING_FIELDS.fullmatch(message)
        if missing and int(missing[1]):
            self.fields += 1
            self.field_examples.append((int(missing[1]), source, record, None))
            if len(self.field_examples) > 2:
                del self.field_examples[1]
        if self.field_examples and (rows := RESULT_ROWS.fullmatch(message)):
            count, previous_source, previous, _ = self.field_examples[-1]
            if previous_source == source and previous[0] + 1 == line:
                self.field_examples[-1] = (count, source, previous, (int(rows[1]), record))
        standard = MARGIN_STANDARD.fullmatch(message)
        if standard:
            self.margin_previous = (source, record, Decimal(standard[1]))
        difference = MARGIN_DIFFERENCE.fullmatch(message)
        if difference and self.margin_previous:
            previous_source, previous, standard_value = self.margin_previous
            self.margin_previous = None
            if previous_source != source or previous[0] + 1 != line:
                return
            self.margin_pairs += 1
            if standard_value == 0:
                self.zero_standards += 1
                amount = Decimal(difference[1])
                if amount:
                    example = (amount, previous, record)
                    if self.margin_example is None or abs(amount) >= abs(self.margin_example[0]):
                        self.margin_example = example
                    if self.latest_margin_example is None or abs(amount) >= abs(self.latest_margin_example[0]):
                        self.latest_margin_example = example

    def related_lines(self):
        """Keep the exact same-source pairs, even when their values are not extrema."""
        pairs = [(field, output[1] if output else None) for _, _, field, output in self.field_examples]
        if self.margin_example:
            pairs.append(self.margin_example[1:])
            if self.latest_margin_example and self.latest_margin_example != self.margin_example:
                pairs.append(self.latest_margin_example[1:])
        return {record[0]: f'P{index}' for index, pair in enumerate(pairs, 1) for record in pair if record}

    def findings(self, transform):
        results = []
        if self.field_examples:
            count, _, latest, output = self.field_examples[-1]
            total = f'{self.fields} 处结果处理记录了字段缺失。最近一处' if self.fields > 1 else '结果处理时'
            summary = f'{total}缺失 {count} 个字段'
            if output:
                summary += f'，随后记录生成 {output[0]} 行'
            records = [record for _, _, field, pair in self.field_examples for record in (field, pair[1] if pair else None) if record]
            results.append(self.finding('missing_fields', summary + '。缺失字段名和影响待确认。',
                                        records, latest[0], transform))
        if self.margin_example:
            difference, standard, matched = self.margin_example
            summary = (f'{self.margin_pairs} 组相邻记录中，{self.zero_standards} 组的77天毛利标准为零。'
                       f'标准为零的记录中，绝对差值最大的一组记录为 {difference} 元/只。')
            records = [standard, matched]
            source_line = standard[0]
            if self.latest_margin_example and self.latest_margin_example != self.margin_example:
                recent_difference, recent_standard, recent_match = self.latest_margin_example
                summary += f'最近一轮同类记录中，绝对差值最大的一组为 {recent_difference} 元/只。'
                records.extend([recent_standard, recent_match])
                source_line = recent_standard[0]
            results.append(self.finding('margin_standard', summary + '需核对标准表。', records, source_line, transform))
        return results

    @staticmethod
    def finding(category, summary, records, source_line, transform):
        cited = {f'L{line}': {'line': line, 'text': transform(text), 'event_id': f'C{line}', 'is_error': False,
                             'is_header': True} for line, text in records}
        result = resolve_finding({'refs': list(cited), 'summary': summary,
                                  'kind': '待确认线索', 'severity': '待确认'}, cited, None)
        return {**result, 'business_observation': category, 'source_line': source_line}
