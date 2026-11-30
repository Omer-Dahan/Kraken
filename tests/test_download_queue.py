"""Download-queue bookkeeping: the restart notice's queue count, and two queued files
that would land on the same path.

Run from the Kraken directory:

    python -m unittest discover -s tests -t .
"""

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bot_state as state
import download_engine


class PersistedQueueCount(unittest.TestCase):
    def setUp(self):
        path = Path(tempfile.mkdtemp()) / ".queue_count"
        patcher = mock.patch.object(state, "QUEUE_COUNT_PATH", path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(state.queued_downloads.clear)
        self.path = path

    def test_a_drained_queue_leaves_nothing_to_report(self):
        """The file used to outlive the queue, so every restart warned about 1 lost file."""
        state.queued_downloads["a"] = {}
        state.record_queue_count()
        self.assertTrue(self.path.exists())
        state.queued_downloads.clear()
        state.record_queue_count()
        self.assertFalse(self.path.exists())
        self.assertEqual(state.pop_persisted_queue_count(), 0)

    def test_the_count_is_reported_once(self):
        state.queued_downloads.update(a={}, b={})
        state.record_queue_count()
        self.assertEqual(state.pop_persisted_queue_count(), 2)
        self.assertEqual(state.pop_persisted_queue_count(), 0)


class UserbotAlert(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(state, "USERBOT_ALERT_PATH", Path(tempfile.mkdtemp()) / ".alert")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_lasting_failure_is_reported_once(self):
        """Every restart of a bot-only setup used to send the same alert again."""
        self.assertTrue(state.claim_userbot_alert())
        self.assertFalse(state.claim_userbot_alert())

    def test_a_new_failure_after_recovery_is_reported(self):
        state.claim_userbot_alert()
        state.clear_userbot_alert()
        self.assertTrue(state.claim_userbot_alert())


class SamePathDownloads(unittest.TestCase):
    def test_a_path_already_being_written_is_not_written_twice(self):
        target_dir = tempfile.mkdtemp()
        path = os.path.join(target_dir, "video.mp4")
        download_engine._paths_in_flight.add(path)
        self.addCleanup(download_engine._paths_in_flight.discard, path)

        with mock.patch.object(download_engine, "_download_to_path", mock.AsyncMock()) as download, \
                self.assertLogs(level="WARNING"):
            ok = asyncio.run(download_engine.start_video_download(
                mock.MagicMock(), None, None, 1, target_dir, "video.mp4", notify=False,
            ))
        self.assertFalse(ok)
        download.assert_not_awaited()

    def test_the_claim_is_released_even_when_the_download_fails(self):
        target_dir = tempfile.mkdtemp()
        failing = mock.AsyncMock(side_effect=RuntimeError("connection lost"))
        with mock.patch.object(download_engine, "_download_to_path", failing):
            with self.assertRaises(RuntimeError):
                asyncio.run(download_engine.start_video_download(
                    mock.MagicMock(), None, None, 1, target_dir, "video.mp4", notify=False,
                ))
        self.assertNotIn(os.path.join(target_dir, "video.mp4"), download_engine._paths_in_flight)


class ThrottleReport(unittest.TestCase):
    def tracker_after(self, elapsed, connections, waits):
        tracker = download_engine.ProgressTracker(mock.MagicMock(), 1, None, "video.mp4")
        tracker.connections = connections
        tracker.start_time -= elapsed
        for seconds in waits:
            tracker.mark_throttled(seconds, False)
        return tracker

    def test_waits_count_once_however_many_connections_share_them(self):
        """Eight connections pausing a second together used to read as eight seconds."""
        tracker = self.tracker_after(elapsed=100, connections=8, waits=[1] * 8 * 25)
        self.assertAlmostEqual(tracker.throttled_share(), 0.25, places=2)
        self.assertIn("25%", tracker.throttle_notice())

    def test_no_waits_no_notice(self):
        self.assertEqual(self.tracker_after(elapsed=100, connections=4, waits=[]).throttle_notice(), "")


class WorkerPools(unittest.TestCase):
    def pools_started(self, userbot_peer):
        with mock.patch.object(state, "userbot_peer", userbot_peer), \
                mock.patch.object(state, "create_background_task"), \
                mock.patch.object(download_engine, "_download_worker") as worker:
            download_engine.start_download_workers(mock.MagicMock(), None)
        return [call.args[0] for call in worker.call_args_list]

    def test_without_the_userbot_only_the_bot_pool_runs(self):
        """Userbot workers used to fail the handover and fall back to the Bot, so a
        bot-only setup ran three downloads on the Bot account at once."""
        pools = self.pools_started(userbot_peer=None)
        self.assertEqual(pools, ["bot"] * download_engine.BOT_QUEUE_CONCURRENCY)

    def test_with_the_userbot_both_pools_run(self):
        pools = self.pools_started(userbot_peer=mock.sentinel.peer)
        self.assertEqual(pools.count("user"), download_engine.DOWNLOAD_QUEUE_CONCURRENCY)
        self.assertEqual(pools.count("bot"), download_engine.BOT_QUEUE_CONCURRENCY)


if __name__ == "__main__":
    unittest.main()
