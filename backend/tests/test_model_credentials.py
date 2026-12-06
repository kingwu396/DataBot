import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from stat import S_IMODE
from unittest.mock import patch

import main
from inspection_schedule import ScheduleSettings


class ModelCredentialTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.secret = root / 'key'
        overrides = patch.multiple(main, SECRET_PATH=self.secret, DATA_DIR=root, LOG_DIR=root,
                                   DB_PATH=root / 'test.sqlite3')
        overrides.start()
        self.addCleanup(overrides.stop)
        (root / 'demo.log').write_text('synthetic\n')
        self.restart()

    def restart(self):
        async def start():
            async with main.lifespan(main.app):
                pass

        asyncio.run(start())

    def save(self, url, key=None):
        settings = main.default_settings()
        settings['profiles']['openai'] = {'base_url': url, 'model': 'mock-model'}
        return main.save_settings(main.ModelSettings(**settings, api_key=key))

    def test_api_key_is_used_only_with_its_service_address(self):
        configured = self.save('http://old.example/v1/', 'old-mock-key')
        self.assertTrue(configured['has_api_key'])
        self.assertNotIn('api_key', configured)
        self.assertEqual(main.task_settings()['api_key'], 'old-mock-key')
        self.assertFalse(self.save('http://new.example/v1')['has_api_key'])
        self.assertEqual(main.task_settings()['api_key'], '')
        with patch.object(main, 'call_model') as connect, patch.object(main, 'list_models', return_value=[]) as models:
            asyncio.run(main.test_model_connection())
            asyncio.run(main.get_available_models(main.ModelsRequest(provider='openai', base_url='http://new.example/v1')))
            self.assertEqual(connect.call_args.args[0]['api_key'], '')
            self.assertEqual(models.call_args.args[2], '')
        schedule = main.save_inspection_schedule(ScheduleSettings(enabled=True, filename='demo.log'))
        _, _, config = main.claim_due_inspection(max(time.time(), schedule['next_run_at']))
        self.assertEqual(config['base_url'], 'http://new.example/v1')
        self.assertEqual(config['api_key'], '')
        self.assertTrue(self.save('http://old.example/v1')['has_api_key'])
        self.assertEqual(main.task_settings()['api_key'], 'old-mock-key')
        self.save('http://new.example/v1', 'new-mock-key')
        self.assertEqual(main.task_settings()['api_key'], 'new-mock-key')

    def test_legacy_key_keeps_its_configured_address_across_restart(self):
        self.save('http://legacy.example/v1')
        self.secret.write_text('original-mock-key')
        self.restart()
        self.assertTrue(main.get_settings()['has_api_key'])
        self.assertEqual(main.task_settings()['api_key'], 'original-mock-key')
        self.assertEqual(S_IMODE(self.secret.stat().st_mode), 0o600)
        self.save('http://unrelated.example/v1')
        self.restart()
        self.assertFalse(main.get_settings()['has_api_key'])
        self.assertEqual(main.task_settings()['api_key'], '')
