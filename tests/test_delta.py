import bz2
import unittest

from modules.delta import DeltaError, apply_bsdiff


def _number(value: int) -> bytes:
    encoded = abs(value) | ((1 << 63) if value < 0 else 0)
    return encoded.to_bytes(8, "little")


def _patch(controls, diff: bytes, extra: bytes, size: int) -> bytes:
    control = b"".join(_number(value) for triple in controls for value in triple)
    streams = [bz2.compress(control), bz2.compress(diff), bz2.compress(extra)]
    return b"BSDIFF40" + b"".join(
        (_number(len(streams[0])), _number(len(streams[1])), _number(size), *streams)
    )


class DeltaTests(unittest.TestCase):
    def test_reconstructs_bsdiff40_with_wrapped_addition(self):
        patch = _patch([(0, 0, -1), (4, 0, 0)], bytes((1, 255, 2, 3)), b"", 4)
        self.assertEqual(apply_bsdiff(bytes((2, 255)), patch), bytes((1, 1, 1, 3)))

    def test_checks_destination_size(self):
        patch = _patch([(2, 0, 0)], bytes((1, 2)), b"", 2)
        with self.assertRaises(DeltaError):
            apply_bsdiff(b"ab", patch, expected_size=4)

    def test_rejects_truncated_stream(self):
        patch = _patch([(2, 0, 0)], bytes((1, 2)), b"", 2)
        with self.assertRaises(DeltaError):
            apply_bsdiff(b"ab", patch[:-3])


if __name__ == "__main__":
    unittest.main()
