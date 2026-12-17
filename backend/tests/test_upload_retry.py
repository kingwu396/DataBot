"""Exercise retained uploads through the upload, retry and download routes."""
import asyncio
import io
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from fastapi import HTTPException

import evidence_backup
import main
import model_agents
from test_alerts import AlertTestSupport, CONFIG, log


ORIGINAL_ERROR = (log('读取失败') + 'Traceback (most recent call last):\nValueError: invalid\n').encode()
ORIGINAL = log('准备读取', 'INFO').encode() + ORIGINAL_ERROR


class UploadRetryTests(AlertTestSupport, unittest.IsolatedAsyncioTestCase):
    async def submit(self, action):
        create_task = asyncio.create_task
        tasks = []

        def schedule(coro):
            task = create_task(coro)
            tasks.append(task)
            return task

        with patch.object(main, 'task_settings', return_value=CONFIG), patch.object(asyncio, 'create_task', schedule):
            job = await action()
        task, = tasks
        await asyncio.wait_for(task, 5)
        return main.get_analysis(job['id'])

    async def upload_log(self):
        return await main.upload(main.UploadFile(file=io.BytesIO(ORIGINAL), filename='retry-example.log'), mode='raw')

    def assert_retained(self, row):
        self.assertEqual(row['status'], 'failed', row['error'])
        sources = list(self.root.glob('upload_*'))
        self.assertEqual(len(sources), 1, '失败任务应保留一份整文件副本')
        source, = sources
        self.assertEqual(source.read_bytes(), ORIGINAL)
        self.assertTrue(row['upload_retained'])
        return source

    async def assert_retry_can_download(self, row, source):
        async def retry_once():
            queued = await main.retry_upload(row['id'])
            with self.assertRaises(HTTPException) as duplicate:
                await main.retry_upload(row['id'])
            self.assertEqual(duplicate.exception.status_code, 409)
            return queued

        retried = await self.submit(retry_once)
        self.assertEqual(retried['id'], row['id'])
        self.assertEqual(retried['status'], 'completed', retried['error'])
        self.assertFalse(retried['upload_retained'])
        self.assertFalse(source.exists())
        self.assertEqual(retried['result']['evidence_backup']['verified_records'], 1)
        with ZipFile(main.download_evidence(row['id']).path) as archive:
            self.assertEqual(archive.read('line-2.log'), ORIGINAL_ERROR)

    async def test_timeout_without_backup_retains_upload_for_retry_after_restart(self):
        with patch.object(main, 'TOTAL_SECONDS', 0):
            failed = await self.submit(self.upload_log)
        source = self.assert_retained(failed)
        self.assertEqual(failed['result']['evidence_backup']['status'], 'failed')
        with self.assertRaises(HTTPException) as download:
            main.download_evidence(failed['id'])
        self.assertEqual(download.exception.status_code, 404)
        main.initialize_workspace()
        self.assertTrue(main.get_analysis(failed['id'])['upload_retained'])
        await self.assert_retry_can_download(failed, source)

    async def test_archive_verification_failure_retains_upload_for_retry(self):
        with patch.object(evidence_backup, 'verify_archive', side_effect=RuntimeError('模拟证据ZIP校验失败')):
            failed = await self.submit(self.upload_log)
        source = self.assert_retained(failed)
        self.assertEqual(failed['result']['failure_stage'], 'backing_up')
        self.assertEqual(failed['result']['evidence_backup']['status'], 'failed')
        self.assertFalse((self.root / 'evidence' / f"{failed['id']}.zip").exists())
        await self.assert_retry_can_download(failed, source)

    async def test_deleting_failed_upload_discards_retained_source(self):
        with patch.object(model_agents, 'call_model', side_effect=model_agents.ModelError('模拟模型连接失败')):
            failed = await self.submit(self.upload_log)
        source = self.assert_retained(failed)
        self.assertEqual(main.delete_analyses(main.DeleteAnalysesRequest(ids=[failed['id']]))['deleted'], 1)
        self.assertFalse(source.exists())
