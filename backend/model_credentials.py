"""Keep the saved API key and its destination in one private file."""
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

HEADER = 'DataBot API key v1\n'


def read_secret(path):
    try:
        return path.read_text(encoding='utf-8')
    except FileNotFoundError:
        return ''


def write_private_text(path, content):
    with NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, prefix='.model-key-', delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(content)
            file.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def store_key(path, base_url, api_key):
    write_private_text(path, HEADER + json.dumps({'base_url': base_url, 'api_key': api_key}))


def migrate_key(path, base_url):
    previous = read_secret(path)
    if previous and not previous.startswith(HEADER):
        store_key(path, base_url, previous)


def key_for_url(path, base_url):
    stored = read_secret(path)
    if not stored.startswith(HEADER):
        return ''
    try:
        record = json.loads(stored[len(HEADER):])
    except ValueError:
        return ''
    if isinstance(record, dict) and record.get('base_url') == base_url and isinstance(record.get('api_key'), str):
        return record['api_key']
    return ''
