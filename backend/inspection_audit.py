"""Independent check of the original bytes before an increment can be confirmed."""
import json
import re
from dataclasses import dataclass, field
from hashlib import sha256

from incremental import check_time

# This parser deliberately does not use the log scanner or the model's record parser.
TIMESTAMP = rb'\d{4}[-/]\d{2}[-/]\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?'
LEVELS = rb'TRACE|DEBUG|INFO|NOTICE|WARN(?:ING)?|ERROR|CRITICAL|FATAL'
HEADER = re.compile(
    rb'^(?:' + TIMESTAMP + rb'[ \t]+)?'
    rb'(?:(?:[\w./-]+\[line:\d+\]|(?:[\w./-]+[ \t]+)?-|-[ \t]+[\w./-]+[ \t]+-)[ \t]*)?'
    rb'(?:\[(' + LEVELS + rb')\]|(' + LEVELS + rb'))(?=[: \t]|$)[ \t]*(?::|-)?[ \t]*',
    re.I,
)
JSON_LEVELS = frozenset(('TRACE', 'DEBUG', 'INFO', 'NOTICE', 'WARN', 'WARNING', 'ERROR', 'CRITICAL', 'FATAL'))
ERROR_LEVELS = {'ERROR', 'CRITICAL', 'FATAL'}
FAILED_STATES = {'failed', 'failure', 'error', 'aborted', 'timeout', 'timed_out'}
TRACE_START = 'Traceback (most recent call last):'
TRACE_END = re.compile(r'^[\w.]*(?:Error|Exception|Interrupt|Exit|Warning)(?:\s*:|\s*$)')
TRACE_SEPARATOR = ('During handling of the above exception, another exception occurred:',
                   'The above exception was the direct cause of the following exception:')
STATUS = re.compile(r'\bstatus\s*[:=]\s*["\']?(failed|failure|error|aborted|timeout|timed_out)\b', re.I)
EXIT = re.compile(r'\b(?:exit[_ ]?code|return[_ ]?code)\s*[:=]\s*([+-]?\d+)\b', re.I)
BUSINESS_FAILURE = re.compile(
    r'(?:上传|同步|训练|预测|导出|读取|写入|执行)(?:任务)?(?:最终|执行)?失败'
    r'|\b(?:upload|sync|training|prediction|export|task) (?:has )?failed\b',
    re.I,
)
QUALIFIER = re.compile(
    r'并未|未曾|没有发生|不会|并非|不代表|避免|防止|如果|若|模拟|接近|失败[率数]|失败次数'
    r'|\b(?:if|not|never|simulated)\b', re.I,
)


def nonzero_exit(value):
    if type(value) is int:
        return value != 0
    return isinstance(value, str) and bool(re.fullmatch(r'[+-]?\d+', value)) and bool(value.strip('+-0'))


def failure_message(message):
    for clause in re.split(r'[，,。；;]', message):
        if QUALIFIER.search(clause):
            continue
        if (STATUS.search(clause) or any(nonzero_exit(m[1]) for m in EXIT.finditer(clause))
                or BUSINESS_FAILURE.search(clause)):
            return True
    return False


def read_header(raw, text):
    """Return whether this is a recognized header and whether it states a failure."""
    if text.lstrip().startswith('{'):
        try:
            row = json.loads(text)
        except (ValueError, RecursionError):
            return False, False
        if not isinstance(row, dict):
            return False, False
        fields = {key.lower(): value for key, value in row.items()}
        level = str(fields.get('level', fields.get('levelname', fields.get('severity', '')))).upper()
        message = fields.get('message', fields.get('msg', ''))
        if level not in JSON_LEVELS or not isinstance(message, str):
            return False, False
        status = fields.get('status')
        return True, (level in ERROR_LEVELS or
                      (isinstance(status, str) and status.strip().lower() in FAILED_STATES) or
                      any(nonzero_exit(fields.get(key)) for key in ('exit_code', 'exitcode', 'return_code', 'returncode')) or
                      failure_message(message) or TRACE_START in message)
    match = HEADER.match(raw.rstrip(b'\r\n'))
    if match is None:
        return False, False
    level = (match[1] or match[2]).decode('ascii').upper()
    message = raw[match.end():].decode('utf-8').strip()
    return True, level in ERROR_LEVELS or failure_message(message)


@dataclass
class Record:
    line: int
    start_byte: int
    end_byte: int
    fault: bool = False
    problem: str | None = None

    def location(self):
        return {'line': self.line, 'start_byte': self.start_byte, 'end_byte': self.end_byte}


@dataclass
class InspectionAudit:
    faults: dict = field(default_factory=dict)
    format_issues: dict = field(default_factory=dict)
    bytes_read: int = 0
    physical_lines: int = 0
    digest: str | None = None

    def record(self, record):
        if record.problem:
            self.format_issues[record.line] = record
        elif record.fault:
            self.faults[record.line] = record

    def view(self, missing=()):
        return {'status': 'passed' if self.digest is not None and not self.format_issues and not missing else 'blocked',
                'digest': self.digest, 'bytes': self.bytes_read, 'physical_lines': self.physical_lines,
                'required_errors': len(self.faults), 'format_issues': len(self.format_issues),
                'examples': [{**record.location(), 'reason': record.problem}
                             for record in list(self.format_issues.values())[:12]]}

    def scan(self, path, deadline):
        digest = sha256()
        record = None
        tracing = False
        has_trace = False
        with path.open('rb') as source:
            for line, raw in enumerate(source, 1):
                if line == 1 or line % 4096 == 0:
                    check_time(deadline)
                start = self.bytes_read
                self.bytes_read += len(raw)
                self.physical_lines = line
                digest.update(raw)
                try:
                    text = raw.decode('utf-8-sig' if line == 1 else 'utf-8').rstrip('\r\n')
                except UnicodeDecodeError:
                    text = None
                header, fault = read_header(raw.removeprefix(b'\xef\xbb\xbf'), text) if text else (False, False)
                if header or text is None or not raw.endswith(b'\n'):
                    if record:
                        if tracing:
                            record.problem = '异常堆栈缺少结束行'
                        self.record(record)
                    problem = ('原文编码无法识别' if text is None else
                               '记录还没有写完整' if not raw.endswith(b'\n') else None)
                    record = Record(line, start, self.bytes_read, fault, problem)
                    tracing = has_trace = False
                    continue
                if not text.strip() and not has_trace:
                    if record:
                        self.record(record)
                        record = None
                    continue
                if record and not record.problem:
                    if text.startswith(TRACE_START):
                        tracing = has_trace = record.fault = True
                    elif tracing and TRACE_END.match(text):
                        tracing = False
                    elif text in TRACE_SEPARATOR and has_trace:
                        tracing = True
                    elif (has_trace and not text.strip()) or (tracing and text.startswith((' ', '\t'))):
                        pass
                    else:
                        self.record(record)
                        record = None
                    if record:
                        record.end_byte = self.bytes_read
                        continue
                if record:
                    self.record(record)
                if text.startswith(TRACE_START):
                    record = Record(line, start, self.bytes_read, fault=True)
                    tracing = has_trace = True
                else:
                    record = Record(line, start, self.bytes_read, problem='无法确认日志格式或记录归属')
                    tracing = has_trace = False
        if record:
            if tracing:
                record.problem = '异常堆栈缺少结束行'
            self.record(record)
        check_time(deadline)
        self.digest = digest.hexdigest()
