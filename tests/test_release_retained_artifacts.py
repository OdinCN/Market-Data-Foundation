import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from market_data_foundation.runtime.retained_artifacts import (
    ArtifactMismatch,
    RetainedArtifacts,
    retained_file,
)


class TestRetainedArtifacts(unittest.TestCase):
    def test_moved_members_keep_exact_bytes_and_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            new, old = base / "data", base / "former"
            new.mkdir()
            member = new / "record.json"
            member.write_bytes(b"retained")
            pin = hashlib.sha256(b"retained").hexdigest()
            receipt = base / "manifest.json"
            receipt.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "previous_root": str(old),
                        "members": {"record.json": pin},
                    }
                )
            )
            with patch.dict(
                "os.environ",
                {
                    "MDF_ARTIFACT_ROOT": str(new),
                    "MDF_ARTIFACT_MANIFEST": str(receipt),
                    "MDF_ARTIFACT_MANIFEST_SHA256": hashlib.sha256(
                        receipt.read_bytes()
                    ).hexdigest(),
                },
            ):
                self.assertEqual(retained_file(old / member.name, sha256=pin), member)
                with self.assertRaises(ArtifactMismatch):
                    retained_file(old / "unmapped.json", sha256=pin)
                member.write_bytes(b"changed")
                with self.assertRaises(ArtifactMismatch):
                    retained_file(old / member.name)
                receipt.write_bytes(b"wrong")
                with self.assertRaises(ArtifactMismatch):
                    retained_file(old / member.name)

    def test_no_escape_and_no_ambient_parent_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            new = root / "bound"
            new.mkdir()
            other = root / "other"
            other.write_bytes(b"not bound")
            (new / "alias").symlink_to(other)
            bound = RetainedArtifacts(new)
            for name in [other, new / ".." / "other", "alias", "../other"]:
                with self.subTest(name=name), self.assertRaises(ArtifactMismatch):
                    bound.file(name)
            with self.assertRaises(FileNotFoundError):
                bound.file("missing")
