"""Business counts whose scope can be reconstructed from the source records."""

import re
from hashlib import sha256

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

    def read(self, sample, line):
        if 'prebreed_pricing_constraints.py' not in sample:
            self.section = None
            return None, None
        header = PRICING_HEADER.search(sample)
        if header:
            self.section = header[1]
            self.header_line = line
            self.index = 0
            return self.section, self.header_line
        if self.section:
            field = PRICING_FIELD_PREFIX.sub('', sample, count=1)
            if field.startswith(PRICING_FIELDS[self.index]):
                section = self.section
                self.index += 1
                if self.index == len(PRICING_FIELDS):
                    self.section = None
                return section, self.header_line
        self.section = None
        return None, None
