"""夸克多分片下载的分段与回退逻辑。"""
from __future__ import annotations

import unittest

from drives.quark_cli import QuarkClient


class SplitRangeTests(unittest.TestCase):
    def test_splits_into_contiguous_pieces(self):
        total = 100 * 1024 * 1024
        ranges = QuarkClient.split_ranges(total, 4)
        self.assertEqual(len(ranges), 4)
        self.assertEqual(ranges[0][0], 0)
        self.assertEqual(ranges[-1][1], total - 1)
        for previous, current in zip(ranges, ranges[1:]):
            self.assertEqual(current[0], previous[1] + 1)

    def test_small_file_stays_single_piece(self):
        size = 3 * 1024 * 1024
        self.assertEqual(QuarkClient.split_ranges(size, 6), [(0, size - 1)])

    def test_single_thread_stays_single_piece(self):
        total = 100 * 1024 * 1024
        self.assertEqual(QuarkClient.split_ranges(total, 1), [(0, total - 1)])

    def test_threads_are_clamped_to_eight(self):
        self.assertEqual(len(QuarkClient.split_ranges(64 * 1024 * 1024, 99)), 8)
        self.assertEqual(len(QuarkClient.split_ranges(64 * 1024 * 1024, 0)), 1)

    def test_empty_size_has_no_range(self):
        self.assertEqual(QuarkClient.split_ranges(0, 4), [])


if __name__ == "__main__":
    unittest.main()
