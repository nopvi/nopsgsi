import base64
import struct
import tempfile
import unittest
from pathlib import Path

from modules.adb import AdbError, configure_adb


class AdbTests(unittest.TestCase):
    def _key(self, directory: Path) -> Path:
        blob = struct.pack("<II256s256sI", 64, 0, b"\x03", b"", 65537)
        path = directory / "adbkey.pub"
        path.write_bytes(base64.b64encode(blob) + b" user@host\n")
        return path

    def test_installs_key_and_sets_authentication(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "system").mkdir()
            props = root / "system" / "build.prop"
            props.write_text("ro.adb.secure=0\nro.example=keep\n")
            configure_adb(root, public_key=self._key(root))
            self.assertEqual((root / "adb_keys").read_text().count("\n"), 1)
            self.assertIn("ro.adb.secure=1", props.read_text())
            self.assertIn("ro.example=keep", props.read_text())

    def test_rejects_conflicting_modes(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(AdbError):
                configure_adb(directory, public_key=Path(directory) / "key", insecure=True)


if __name__ == "__main__":
    unittest.main()
