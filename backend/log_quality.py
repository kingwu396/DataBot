"""Business counts whose scope can be reconstructed from the source records."""

import re
from decimal import Decimal
from hashlib import sha256

from evidence import resolve_finding

COUNT_PATTERNS = (
    ('result_rows', re.compile(r'计算完成[，,]\s*共([0-9]{1,9})\s*条结果')),
    ('matched_income_rules', re.compile(r'最终匹配到\s*([0-9]{1,9})\s*条收入(?:部分)?补贴[/／]扣款规则')),
)
COUNT_LABELS = {'result_rows': '计算结果数', 'matched_income_rules': '最终匹配的收入规则数'}
BALANCE = re.compile(
    r'读取\s*([0-9]{1,9})\s*(条|个对象)[，,]\s*(?:实际)?写[入出]\s*([0-9]{1,9})\s*(条|个对象)'
    r'[，,]\s*(?:业务)?跳过\s*([0-9]{1,9})\s*(条|个对象)'
)
TASK_ID = re.compile(r'(?:批次\s+|任务\s*ID\s*[:=]\s*)([A-Za-z0-9][A-Za-z0-9_./+=-]{0,100})', re.I)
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


def count_fact(sample):
    for name, pattern in COUNT_PATTERNS:
        match = pattern.search(sample)
        if match:
            return name, int(match[1])
    return None


def balance_fact(sample):
    if '读取' not in sample or '跳过' not in sample:
        return None
    match = BALANCE.search(sample)
    if match and match[2] == match[4] == match[6]:
        return tuple(int(match[i]) for i in (1, 3, 5))
    return None


def task_key(sample):
    if '批次' not in sample and '任务' not in sample:
        return None
    match = TASK_ID.search(sample)
    return sha256(match[1].encode()).hexdigest() if match else None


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
