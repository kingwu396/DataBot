import asyncio
import io
import json
import tempfile
import unittest
from pathlib import Path
from stat import S_IMODE
from unittest.mock import patch
from urllib.error import URLError

from fastapi import HTTPException

import feishu
import feishu_profiles
import main

HOOK = 'https://open.feishu.cn/open-apis/bot/v2/hook/synthetic-hook-12345'
OTHER_HOOK = 'https://open.feishu.cn/open-apis/bot/v2/hook/synthetic-other-12345'


def analysis_result():
    return {'evidence_backup': {'status': 'completed'}, 'agents': {
        'brief': [{'id':'F1', 'summary':'导入失败 token=nonreal-token <at user_id="all">团队</at>',
                   'next_step':'核对 192.0.2.7 的导入配置'}],
        'recognition': {'complete': True, 'findings': [
            {'id': 'F1', 'evidence_verified': True, 'lines': [21,22], 'event_ids': ['run-21'],
             'kind': '明确错误', 'severity': '一般', 'summary': '导入失败 token=nonreal-token <at user_id="all">团队</at>',
             'evidence': '2026-12-10 09:20:31,123 sync.py[line:42] ERROR: raw-only'},
        ]},
    }}


class FeishuTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.config_path = root / 'feishu_webhook.json'
        overrides = patch.multiple(main, DATA_DIR=root, DB_PATH=root/'test.sqlite3', SECRET_PATH=root/'model-secret')
        overrides.start()
        self.addCleanup(overrides.stop)
        self.restart()
        self.job = main.new_job('original-private-filename.log')
        main.update(self.job, status='completed', result=json.dumps(analysis_result()))

    @staticmethod
    def restart():
        async def start():
            async with main.lifespan(main.app):
                pass

        asyncio.run(start())

    def configure(self, hook=HOOK, secret='synthetic-secret', group='本地模拟群', name='测试配置'):
        return main.create_feishu_profile(feishu_profiles.ProfileDraft(name=name, project='项目 A', group=group,
                                                                        webhook=hook, signing_secret=secret))

    def update(self, profile, **changes):
        fields = {key: profile[key] for key in ('name', 'project', 'group', 'revision')}
        return main.update_feishu_profile(profile['id'], feishu_profiles.ProfileEdit(**{**fields, **changes}))

    def preview(self, redact=True, profile_id=None):
        return main.preview_feishu(self.job, feishu.PreviewRequest(redact=redact, profile_id=profile_id))

    def send(self, preview, redact=True, profile_id=None):
        return main.send_feishu(self.job, feishu.SendRequest(redact=redact, preview_id=preview['preview_id'],
                                                            profile_id=profile_id or preview['profile_id']))

    def test_preview_matches_transmitted_payload_and_history_has_no_secrets(self):
        settings = self.configure()
        self.assertEqual(settings, {'id':settings['id'], 'revision':1, 'name':'测试配置', 'project':'项目 A',
                                    'group':'本地模拟群', 'has_signing_secret':True, 'previous':None})
        self.assertEqual(S_IMODE(self.config_path.stat().st_mode), 0o600)
        self.restart()
        self.assertEqual(main.get_feishu_settings(), {'profiles':[settings]})
        plain, = self.preview(redact=False)['messages']
        self.assertIn('nonreal-token', plain)
        self.assertIn('192.0.2.7', plain)
        self.assertNotIn('<at ', plain)
        preview = self.preview()
        message, = preview['messages']
        with patch.object(feishu, 'build_opener') as opener:
            opener.return_value.open.return_value = io.BytesIO(b'{"code": 0}')
            result = self.send(preview)
            outbound = opener.return_value.open.call_args.args[0]
        self.assertEqual(outbound.full_url, HOOK)
        payload = json.loads(outbound.data)
        self.assertEqual(payload['msg_type'], 'text')
        self.assertEqual(payload['content']['text'], message)
        self.assertRegex(payload['timestamp'], r'^\d+$')
        self.assertRegex(payload['sign'], r'^[A-Za-z0-9+/]{43}=$')
        for value in ('nonreal-token', '192.0.2.7', 'raw-only', 'original-private-filename'):
            self.assertNotIn(value, message)
        self.assertIn('2026-12-10 09:20:31,123', message)
        self.assertIn(f'证据编号：{self.job[:12]}/F1', message)
        self.assertIn('本窗口新增引用 1 条', message)
        self.assertEqual(result['status'], 'sent')
        record, = main.feishu_history(self.job)
        self.assertEqual(record['target_group'], '本地模拟群')
        for value in (HOOK, 'synthetic-secret', message):
            self.assertNotIn(value, json.dumps(record))

    def test_unconfigured_and_stale_previews_cannot_send(self):
        with patch.object(feishu, 'deliver') as network:
            with self.assertRaises(HTTPException) as unconfigured:
                self.send(self.preview())
            self.assertEqual(unconfigured.exception.status_code, 400)
            profile = self.configure()
            old = self.preview()
            changed = self.update(profile, webhook=OTHER_HOOK, group='另一模拟群')
            self.assertFalse(changed['has_signing_secret'])
            with self.assertRaises(HTTPException) as stale:
                self.send(old)
            self.assertEqual(stale.exception.status_code, 409)
            network.assert_not_called()
        for bad in ('http://localhost:8000/', 'https://open.feishu.cn.example.com/open-apis/bot/v2/hook/fake', HOOK+'?extra=1'):
            with self.assertRaises(HTTPException) as invalid:
                self.configure(bad)
            self.assertEqual(invalid.exception.status_code, 400)
        self.assertEqual(main.feishu_history(self.job), [])

    def test_existing_single_profile_is_preserved_when_adding_another_target(self):
        original = {'project':'旧项目', 'group':'原来的测试群', 'webhook':HOOK, 'signing_secret':'old-secret'}
        self.config_path.write_text(json.dumps(original))
        before = self.config_path.read_bytes()
        legacy, = main.get_feishu_settings()['profiles']
        self.assertEqual(legacy['name'], '原来的测试群')
        self.assertEqual(before, self.config_path.read_bytes())
        second = self.configure(OTHER_HOOK, '', '新模拟群', '新配置')
        self.restart()
        self.assertEqual(main.get_feishu_settings()['profiles'], [legacy, second])
        self.assertEqual(S_IMODE(self.config_path.stat().st_mode), 0o600)
        with self.assertRaises(HTTPException) as no_selection:
            self.preview()
        self.assertEqual(no_selection.exception.status_code, 400)
        old_preview = self.preview(profile_id=legacy['id'])
        self.assertIn('项目：旧项目', old_preview['messages'][0])
        with patch.object(feishu, 'deliver', return_value=('sent', None)) as network:
            with self.assertRaises(HTTPException) as mismatch:
                self.send(old_preview, profile_id=second['id'])
            self.assertEqual(mismatch.exception.status_code, 409)
            network.assert_not_called()
            self.send(old_preview)
            self.assertEqual(network.call_args.args[0]['webhook'], HOOK)
            self.assertEqual(network.call_args.args[0]['signing_secret'], 'old-secret')

    def test_update_requires_current_revision_and_restores_previous_credentials(self):
        original = self.configure()
        self.assertEqual(self.update(original), original)
        updated = self.update(original, name='已改名称', group='另一模拟群', webhook=OTHER_HOOK)
        self.assertEqual(updated['previous'], {'name':original['name'], 'project':original['project'], 'group':original['group']})
        self.assertFalse(updated['has_signing_secret'])
        with self.assertRaises(HTTPException) as stale:
            self.update(original, project='过期编辑')
        self.assertEqual(stale.exception.status_code, 409)
        self.restart()
        restored = main.restore_feishu_profile(updated['id'], feishu_profiles.Revision(revision=updated['revision']))
        self.assertEqual(restored['name'], original['name'])
        self.assertEqual(restored['group'], original['group'])
        self.assertGreater(restored['revision'], updated['revision'])
        with patch.object(feishu, 'deliver', return_value=('sent', None)) as network:
            self.send(self.preview(profile_id=restored['id']))
            self.assertEqual(network.call_args.args[0]['webhook'], HOOK)
            self.assertEqual(network.call_args.args[0]['signing_secret'], 'synthetic-secret')
        with self.assertRaises(HTTPException) as duplicate:
            self.configure(name=original['name'])
        self.assertEqual(duplicate.exception.status_code, 409)

    def test_rejected_and_ambiguous_sends_are_recorded_once(self):
        self.configure()
        preview = self.preview()
        with patch.object(feishu, 'build_opener') as opener:
            opener.return_value.open.return_value = io.BytesIO(b'{"code":19021,"msg":"internal detail"}')
            failed = self.send(preview)
            self.assertIn('签名校验失败', failed['error'])
            self.assertNotIn('internal detail', failed['error'])
            opener.return_value.open.assert_called_once()
        with patch.object(feishu, 'build_opener') as opener:
            opener.return_value.open.side_effect = URLError('internal detail')
            unknown = self.send(preview)
            self.assertEqual(unknown['status'], 'unknown')
            opener.return_value.open.assert_called_once()
        self.restart()
        self.assertEqual([row['status'] for row in main.feishu_history(self.job)], ['unknown', 'failed'])

    def test_currently_sending_blocks_duplicate_and_history_deletion(self):
        self.configure()
        ready = self.preview()
        with main.connect() as db:
            feishu.reserve(db, self.job, '本地模拟群', True)
        with patch.object(feishu, 'deliver') as network:
            with self.assertRaises(HTTPException) as duplicate:
                self.send(ready)
            self.assertEqual(duplicate.exception.status_code, 409)
            with self.assertRaises(HTTPException) as deletion:
                main.delete_analyses(main.DeleteAnalysesRequest(ids=[self.job]))
            self.assertEqual(deletion.exception.status_code, 409)
            network.assert_not_called()
        self.restart()
        self.assertEqual(main.feishu_history(self.job)[0]['status'], 'unknown')

    def test_deleting_ordinary_history_singly_and_in_batches(self):
        other = [main.new_job('other.log') for _ in range(2)]
        main.update(other[0], status='partial')
        main.update(other[1], status='failed')
        self.assertEqual(main.delete_analyses(main.DeleteAnalysesRequest(ids=[self.job])),
                         {'deleted': 1, 'archived': 0})
        self.assertEqual(main.delete_analyses(main.DeleteAnalysesRequest(ids=[*other, other[0]])),
                         {'deleted': 2, 'archived': 0})
        self.assertEqual(main.history(), [])
        for identifier in [self.job, *other]:
            with self.assertRaises(HTTPException) as deleted:
                main.get_analysis(identifier)
            self.assertEqual(deleted.exception.status_code, 404)

    def test_manual_sent_and_unknown_share_remain_readable(self):
        self.configure()
        for status in ('sent', 'unknown'):
            with self.subTest(status=status):
                self.job = main.new_job('shared.log')
                main.update(self.job, status='completed', result=json.dumps(analysis_result()))
                preview = self.preview()
                self.assertIn(feishu.result_link(self.job, 'F1'), preview['messages'][0])
                with patch.object(feishu, 'deliver', return_value=(status, None)):
                    self.assertEqual(self.send(preview)['status'], status)
                self.assertEqual(main.delete_analyses(main.DeleteAnalysesRequest(ids=[self.job])),
                                 {'deleted': 0, 'archived': 1})
                self.assertNotIn(self.job, {entry['id'] for entry in main.history()})
                self.assertTrue(main.get_analysis(self.job)['archived'])
                with patch.object(feishu, 'deliver') as receiver, self.assertRaises(HTTPException) as archived:
                    self.send(preview)
                self.assertEqual(archived.exception.status_code, 409)
                receiver.assert_not_called()

    def test_failed_message_stops_the_batch_and_keeps_previously_sent_links(self):
        self.configure()
        result = analysis_result()
        findings = result['agents']['recognition']['findings']
        for number in (2, 3):
            findings.append({**findings[0], 'id': f'F{number}', 'event_ids': [f'event-{number}'],
                             'evidence': f'sync.py[line:{number}] ERROR: 其他故障 {number}'})
        main.update(self.job, result=json.dumps(result))
        preview = self.preview()
        self.assertEqual(len(preview['messages']), 3)
        with patch.object(main.time, 'sleep'), patch.object(
            feishu, 'deliver', side_effect=[('sent', None), ('failed', '模拟拒收')],
        ) as network:
            receipt = self.send(preview)
        self.assertEqual((receipt['status'], receipt['sent'], receipt['total']), ('partial', 1, 3))
        self.assertIn('第 2 条', receipt['error'])
        self.assertEqual([call.args[1] for call in network.call_args_list], preview['messages'][:2])
        self.assertEqual(main.feishu_history(self.job)[0]['status'], 'partial')
        self.assertEqual(main.delete_analyses(main.DeleteAnalysesRequest(ids=[self.job])),
                         {'deleted': 0, 'archived': 1})
