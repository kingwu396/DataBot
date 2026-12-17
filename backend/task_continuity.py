"""Associate explicit task transitions across confirmed windows of the same file."""
from datetime import datetime, timedelta

from log_quality import SOURCE_TIME, task_key, task_position

MAX_TRACKED_TASKS = 1024
MAX_LINKS = 256
MAX_AGE = timedelta(days=2)
RELATIONS = {
    ('start', 'failed'): '开始后失败',
    ('start', 'final_failure'): '开始后失败',
    ('start', 'complete'): '开始后完成',
    ('start', 'retry_success'): '开始后完成',
    ('failed', 'complete'): '失败后有完成记录',
    ('failed', 'retry_success'): '失败后有完成记录',
    ('failed', 'failed'): '失败后再次报错',
    ('failed', 'final_failure'): '失败后再次报错',
}


def timestamp(value):
    return datetime.fromisoformat(value.replace('/', '-').replace(',', '.'))


class TaskContinuity:
    def __init__(self, filename, first_line, saved, transform):
        self.filename = filename
        self.first_line = first_line
        self.state_by_task = dict(saved)
        self.transform = transform
        self.links = []
        self.omitted_links = 0

    def read(self, line, text):
        if ('批次' not in text and '任务' not in text) or not (stamp := SOURCE_TIME.match(text)):
            return
        if not (task := task_key(text)):
            return
        _, _, operation, state = task_position(task, line, text)
        if not operation or not operation.rsplit(':', 1)[-1] or (state not in ('start', 'failed', 'complete',
                                                                              'retry_success', 'final_failure')):
            return
        try:
            event_time = timestamp(stamp[0])
        except ValueError:
            return
        key = f'{task}:{operation}'
        previous = self.state_by_task.get(key)
        elapsed = event_time - timestamp(previous['time']) if previous else None
        if elapsed is not None and elapsed <= timedelta(0):
            return  # A delayed entry must not replace a more recent transition.
        record = {'original_line': self.first_line + line - 1, 'filename': self.filename,
                  'time': stamp[0], 'text': self.transform(text.rstrip())[:480], 'state': state}
        if previous and previous['original_line'] < self.first_line and elapsed <= MAX_AGE:
            relation = RELATIONS.get((previous['state'], state))
            if relation:
                if len(self.links) < MAX_LINKS:
                    self.links.append({'operation': operation.rsplit(':', 1)[-1], 'relation': relation,
                                       'previous': previous, 'current': record})
                else:
                    self.omitted_links += 1
        # Keep the most recent terminal state as well, so delayed failures cannot reopen it.
        self.state_by_task.pop(key, None)
        self.state_by_task[key] = record
        if len(self.state_by_task) > MAX_TRACKED_TASKS:
            del self.state_by_task[next(iter(self.state_by_task))]
