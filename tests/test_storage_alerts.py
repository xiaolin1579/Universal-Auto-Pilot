import asyncio
import contextlib
import io
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from node_maintenance import maintain_node
from storage_alerts import StorageAlerts


class StorageAlertTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 1000
        self.alerts = StorageAlerts(lambda: self.now)
        self.notify = AsyncMock(return_value=True)
        self.node = SimpleNamespace(name='OnlyOne <box>', storage_source='quota',
                                    storage_used_gb=85, storage_total_gb=100,
                                    free_gb=0, storage_safety_buffer_gb=15)
        capture = contextlib.redirect_stdout(io.StringIO())
        capture.__enter__()
        self.addCleanup(capture.__exit__, None, None, None)

    async def check(self, config=None, node=None):
        await self.alerts.check(node or self.node, config or {}, self.notify)

    async def test_threshold_is_inclusive_and_does_not_use_buffered_free_space(self):
        self.node.storage_used_gb = 84.999
        await self.check()
        self.notify.assert_not_awaited()
        self.node.storage_used_gb = 85
        await self.check()
        message = self.notify.await_args.args[0]
        self.assertIn('85.00%', message)
        self.assertIn('15.00 GiB', message)
        self.assertIn('OnlyOne &lt;box&gt;', message)

    async def test_97_percent_and_full_quota_warn(self):
        for used in (97, 100):
            self.node.storage_used_gb = used
            await self.check({'id': str(used)})
        self.assertEqual(self.notify.await_count, 2)

    async def test_repeated_samples_and_shared_clients_warn_once_per_hour(self):
        await self.check({'storage_id': 'shared', 'id': 'qbit'})
        self.now += 3599
        await self.check({'storage_id': 'shared', 'id': 'rtorrent'})
        self.assertEqual(self.notify.await_count, 1)
        self.now += 1
        await self.check({'storage_id': 'shared', 'id': 'rtorrent'})
        self.assertEqual(self.notify.await_count, 2)

    async def test_independent_storages_warn_independently(self):
        await self.check({'storage_id': 'one'})
        await self.check({'storage_id': 'two'})
        self.assertEqual(self.notify.await_count, 2)

    async def test_confirmed_recovery_rearms_warning(self):
        await self.check()
        self.node.storage_used_gb = 84
        await self.check()
        self.node.storage_used_gb = 85
        await self.check()
        self.assertEqual(self.notify.await_count, 2)

    async def test_invalid_or_unknown_telemetry_never_warns_or_resets_cooldown(self):
        await self.check()
        for value in (None, True, float('nan'), float('inf'), -1, 101, '97'):
            self.node.storage_used_gb = value
            await self.check()
        self.node.storage_used_gb = 97
        for value in (None, False, 0, -1, float('inf'), float('nan'), 90, '100'):
            self.node.storage_total_gb = value
            await self.check()
        self.node.storage_total_gb = 100
        self.node.storage_source = None
        await self.check()
        self.node.storage_source = 'quota'
        self.node.storage_used_gb = 85
        await self.check()
        self.assertEqual(self.notify.await_count, 1)

    async def test_90_and_95_percent_escalate_immediately_during_reminder_cooldown(self):
        for used in (85, 90, 95, 96, 94, 95):
            self.node.storage_used_gb = used
            await self.check()
        self.assertEqual(self.notify.await_count, 3)
        self.assertIn('พื้นที่ใกล้เต็ม', self.notify.await_args.args[0])
        self.assertIn('ต่ำกว่า 80%', self.notify.await_args.args[0])

    async def test_mount_sample_supported_without_inventing_account_quota(self):
        self.node.storage_source = 'mount'
        await self.check()
        self.assertIn('mount', self.notify.await_args.args[0])

    async def test_delivery_failure_retries_after_five_minutes(self):
        for failure in (False, RuntimeError('delivery failed')):
            self.alerts = StorageAlerts(lambda: self.now)
            self.notify.reset_mock()
            self.notify.side_effect = failure if isinstance(failure, Exception) else None
            self.notify.return_value = False
            await self.check()
            self.now += 299
            await self.check()
            self.assertEqual(self.notify.await_count, 1)
            self.now += 1
            self.notify.side_effect = None
            self.notify.return_value = True
            await self.check()
            self.assertEqual(self.notify.await_count, 2)

    async def test_cancellation_is_not_swallowed(self):
        self.notify.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await self.check()

    async def test_maintenance_warns_before_cleaner_and_failed_delivery_does_not_block_it(self):
        order = []
        async def notify(message):
            order.append('warning')
            return False
        async def clean(*args, **kwargs):
            order.append('cleaner')
        app = SimpleNamespace(stop_event=threading.Event(), send_notify=notify,
            NodeCleaner=Mock(return_value=SimpleNamespace(client_changed=False)),
            update_trackers=Mock(return_value=True))
        self.node.login = Mock(return_value=True)
        self.node.refresh_status = Mock(return_value=True)
        self.node.sync_to_mapping = AsyncMock(return_value=True)
        checks = SimpleNamespace(run_cleaner=AsyncMock(side_effect=clean))
        with patch('node_maintenance.storage_alerts', self.alerts):
            self.assertTrue(await maintain_node(app, self.node, {}, {}, checks))
            self.assertEqual(order, ['warning', 'cleaner'])
            self.node.refresh_status.return_value = False
            self.alerts.next_attempt.clear()
            self.assertFalse(await maintain_node(app, self.node, {}, {}, checks))
        self.assertEqual(order, ['warning', 'cleaner'])


if __name__ == '__main__':
    unittest.main()
