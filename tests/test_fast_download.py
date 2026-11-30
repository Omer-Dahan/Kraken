"""How a parallel-download connection reacts when Telegram refuses a chunk.

Run from the Kraken directory:

    python -m unittest discover -s tests -t .
"""

import asyncio
import unittest
from unittest import mock

from telethon.errors import FloodPremiumWaitError, FloodWaitError, ServerError

import fast_download


def sender_answering(*outcomes):
    """An MTProtoSender stand-in whose send() raises or returns each outcome in turn."""
    sender = mock.MagicMock()
    sender.send = mock.AsyncMock(side_effect=outcomes)
    return sender


def fetch_one_chunk(sender, on_throttle=None):
    connection = fast_download.DownloadSender(
        sender, mock.MagicMock(), offset=0, limit=1024, stride=4096, count=1, on_throttle=on_throttle,
    )
    with mock.patch.object(fast_download.asyncio, "sleep", mock.AsyncMock()) as sleep:
        data = asyncio.run(connection.next())
    return data, sleep


class FloodWaits(unittest.TestCase):
    def test_a_premium_throttle_is_reported_and_waited_out(self):
        """client._call used to sleep through these itself, so on_throttle never fired."""
        throttle = FloodPremiumWaitError(request=None, capture=1)
        on_throttle = mock.Mock()
        data, sleep = fetch_one_chunk(
            sender_answering(throttle, mock.Mock(bytes=b"chunk")), on_throttle
        )
        self.assertEqual(data, b"chunk")
        on_throttle.assert_called_once_with(1, True)
        sleep.assert_awaited_once_with(1)

    def test_the_wait_is_what_telegram_asked_for(self):
        _, sleep = fetch_one_chunk(sender_answering(
            FloodWaitError(request=None, capture=3), mock.Mock(bytes=b"chunk")
        ))
        sleep.assert_awaited_once_with(3)

    def test_a_wait_of_zero_still_pauses(self):
        _, sleep = fetch_one_chunk(sender_answering(
            FloodWaitError(request=None, capture=0), mock.Mock(bytes=b"chunk")
        ))
        sleep.assert_awaited_once_with(1)

    def test_a_wait_too_long_to_sit_through_fails_the_chunk(self):
        too_long = FloodWaitError(request=None, capture=fast_download.MAX_FLOOD_SLEEP + 1)
        with self.assertRaises(FloodWaitError):
            fetch_one_chunk(sender_answering(too_long))


class PartsAndConnections(unittest.TestCase):
    def test_a_download_asks_for_whole_megabytes(self):
        """get_appropriated_part_size gave a 728MB file 256KB parts - 2778 requests."""
        transferrer = fast_download.ParallelTransferrer(mock.MagicMock(), dc_id=2)
        # Stop right after the split is decided - no sockets in a unit test.
        init = mock.AsyncMock(side_effect=RuntimeError("stop"))

        async def start(size):
            with mock.patch.object(transferrer, "_init_download", init), \
                    mock.patch.object(transferrer, "_cleanup", mock.AsyncMock()):
                async for _ in transferrer.download(mock.MagicMock(), size, connection_count=8):
                    pass

        with self.assertRaisesRegex(RuntimeError, "stop"):
            asyncio.run(start(728038008))
        connections, _, part_count, part_size = init.await_args.args[:4]
        self.assertEqual((connections, part_count, part_size), (8, 695, 1024 * 1024))

    def test_a_small_file_opens_one_connection_per_part(self):
        self.assertEqual(fast_download.connections_used(3 * 1024 * 1024, requested=8), 3)

    def test_an_empty_file_still_gets_a_connection(self):
        self.assertEqual(fast_download.connections_used(0, requested=8), 1)


class ServerErrors(unittest.TestCase):
    def test_a_transient_server_error_is_retried(self):
        """Sending past client._call lost its retry of Telegram's 5xx answers."""
        failure = ServerError(request=None, message="RPC_CALL_FAIL", code=500)
        with self.assertLogs("fast_download", "WARNING"):
            data, _ = fetch_one_chunk(sender_answering(failure, mock.Mock(bytes=b"chunk")))
        self.assertEqual(data, b"chunk")

    def test_retries_are_bounded(self):
        failure = ServerError(request=None, message="RPC_CALL_FAIL", code=500)
        sender = sender_answering(*[failure] * fast_download.MAX_FLOOD_RETRIES)
        with self.assertRaises(Exception), self.assertLogs("fast_download", "WARNING"):
            fetch_one_chunk(sender)
        self.assertEqual(sender.send.await_count, fast_download.MAX_FLOOD_RETRIES)


if __name__ == "__main__":
    unittest.main()
