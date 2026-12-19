import tempfile
import unittest
from pathlib import Path

from tools.sparse_helper import merge_sparse_chunks, sparse, unsparse


class SparseTests(unittest.TestCase):
    def test_merges_raw_chunks_in_order(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "super_sparsechunk.0"
            second = root / "super_sparsechunk.1"
            first.write_bytes(b"first")
            second.write_bytes(b"second")
            output = root / "super.img"
            merge_sparse_chunks([first, second], output)
            self.assertEqual(output.read_bytes(), b"firstsecond")

    def test_round_trips_a_sparse_image(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = root / "raw.img"
            raw.write_bytes(b"A" * 4096 + b"\0" * 4096 + b"B" * 4096)
            compact = root / "compact.img"
            restored = root / "restored.img"
            sparse(raw, compact)
            unsparse(compact, restored)
            self.assertEqual(restored.read_bytes(), raw.read_bytes())


if __name__ == "__main__":
    unittest.main()
