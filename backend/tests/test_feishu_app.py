"""Exercise enterprise app configuration and both alert delivery paths offline."""
import io
import json
import unittest
from unittest.mock import patch
from urllib.error import URLError

from fastapi import HTTPException

import alerts
import feishu
import feishu_profiles
import main
import test_alerts as fixture


APP = {'kind': 'app', 'name': '应用测试', 'project': '同步 Demo', 'group': '应用测试群',
       'app_id': 'cli_synthetic', 'app_secret': 'synthetic-secret', 'chat_id': 'oc_synthetic'}


class AppDeliveryTests(fixture.AlertTests):
    def create_app(self):
        return main.create_feishu_profile(feishu_profiles.ProfileDraft(**APP))

    def fake_feishu(self, request, timeout):
        if request.full_url == feishu.TOKEN_URL:
            self.assertEqual(json.loads(request.data), {
                'grant_type': 'client_credentials', 'client_id': APP['app_id'],
                'client_secret': APP['app_secret'],
            })
            return io.BytesIO(b'{"code":0,"access_token":"synthetic-token","expires_in":7200}')
        self.assertEqual(request.full_url, feishu.MESSAGE_URL)
        self.assertEqual(request.get_header('Authorization'), 'Bearer synthetic-token')
        self.requests.append(json.loads(request.data))
        return io.BytesIO(b'{"code":0,"data":{"message_id":"synthetic"}}')

    def test_app_manual_and_automatic_alerts(self):
        self.profile = self.create_app()
        self.assertTrue(self.profile['has_app_secret'])
        self.assertNotIn(APP['app_secret'], json.dumps(main.get_feishu_settings()))
        self.configure()
        row = self.inspect(fixture.log('关键任务整体失败', 'CRITICAL'))
        preview = main.preview_feishu(row['id'], feishu.PreviewRequest(profile_id=self.profile['id']))
        self.assertTrue(preview['configured'])
        self.requests = []
        self.network.side_effect = self.fake_feishu
        result = main.send_feishu(row['id'], feishu.SendRequest(
            profile_id=self.profile['id'], preview_id=preview['preview_id']))
        self.assertEqual((result['status'], result['sent']), ('sent', 1))
        self.tick()
        self.assertEqual(len(self.requests), 2)
        for request in self.requests:
            self.assertEqual(request['receive_id'], APP['chat_id'])
            self.assertEqual(request['msg_type'], 'text')
            self.assertEqual(json.loads(request['content'])['text'], preview['messages'][0])
        self.assertEqual(main.get_alerts()['deliveries'][0]['status'], 'sent')

    def test_profile_secret_binding_revision_and_restore(self):
        app = self.create_app()
        self.restart()
        self.assertEqual(main.get_feishu_settings()['profiles'][-1], app)
        payload = {**APP, 'app_secret': '', 'revision': app['revision']}
        self.assertEqual(main.update_feishu_profile(app['id'], feishu_profiles.ProfileEdit(**payload)), app)
        with self.assertRaises(HTTPException):
            main.update_feishu_profile(app['id'], feishu_profiles.ProfileEdit(**{**payload, 'app_id': 'cli_other'}))
        self.configure(profile_id=app['id'], profile_revision=app['revision'])
        row = self.inspect(fixture.log('一般同步失败'))
        self.tick()
        changed = main.update_feishu_profile(app['id'], feishu_profiles.ProfileEdit(
            **{**payload, 'chat_id': 'oc_new'}))
        self.tick(3600)
        self.network.assert_not_called()
        self.assertTrue(main.get_alerts()['problem'])
        restored = main.restore_feishu_profile(app['id'], feishu_profiles.Revision(revision=changed['revision']))
        self.configure(profile_id=app['id'], profile_revision=restored['revision'])
        self.requests = []
        self.network.side_effect = self.fake_feishu
        self.tick()
        self.assertEqual(self.requests[0]['receive_id'], APP['chat_id'])
        self.assertEqual(main.get_analysis(row['id'])['status'], 'completed')

    def test_token_and_send_failures_have_correct_delivery_state(self):
        app = self.create_app()
        profile = feishu_profiles.eligible_profile(self.root / 'feishu_webhook.json', app['id'])
        self.network.side_effect = URLError('test')
        status, error = feishu.deliver(profile, 'hello')
        self.assertEqual(status, 'failed')
        self.assertIn('消息尚未发送', error)
        self.network.assert_called_once()
        self.network.reset_mock()
        self.network.side_effect = [io.BytesIO(b'{"code":0,"access_token":"token"}'), URLError('test')]
        status, error = feishu.deliver(profile, 'hello')
        self.assertEqual(status, 'unknown')
        self.assertIn('检查群消息', error)
        self.assertEqual(self.network.call_count, 2)
        self.network.reset_mock()
        self.network.side_effect = [io.BytesIO(b'{"code":0,"access_token":"token"}'),
                                    io.BytesIO(b'{"code":230001,"msg":"secret"}')]
        status, error = feishu.deliver(profile, 'hello')
        self.assertEqual(status, 'failed')
        self.assertIn('230001', error)
        self.assertNotIn('secret', error)


if __name__ == '__main__':
    unittest.main()
