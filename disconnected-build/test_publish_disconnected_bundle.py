import hashlib
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

import publish_disconnected_bundle as publication


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.bundle = Path(self.directory.name) / "bundle.zip"
        self.payload = b"payload"
        self.data = {
            "platform": "linux/amd64",
            "images": [
                {
                    "role": "builder",
                    "pinned": "example.org/team/builder@sha256:" + "a" * 64,
                    "archive": "images/builder.tar",
                    "sha256": hashlib.sha256(self.payload).hexdigest(),
                }
            ],
            "operator_artifacts": [],
            "runtimes": {},
            "runtime_version_limit": None,
            "complete": True,
        }

    def write_bundle(self, payload=None):
        files = {
            "release-inventory.json": json.dumps(self.data).encode(),
            "images/builder.tar": self.payload if payload is None else payload,
        }
        sums = "".join(
            f"{hashlib.sha256(value).hexdigest()}  {name}\n"
            for name, value in files.items()
        )
        with zipfile.ZipFile(self.bundle, "w") as bundle:
            for name, value in files.items():
                bundle.writestr(name, value)
            bundle.writestr("SHA256SUMS", sums)

    def test_invalid_checksum_manifest_rejected(self):
        for manifest in ("invalid\n", "a" * 64 + "  ../escape\n"):
            with self.subTest(manifest=manifest):
                with zipfile.ZipFile(self.bundle, "w") as bundle:
                    bundle.writestr("SHA256SUMS", manifest)
                with self.assertRaises(ValueError):
                    publication.inspect_bundle(self.bundle)

    def test_payload_digest_mismatch_rejected(self):
        self.write_bundle()
        with zipfile.ZipFile(self.bundle) as bundle:
            files = {name: bundle.read(name) for name in bundle.namelist()}
        files["images/builder.tar"] = b"tampered"
        with zipfile.ZipFile(self.bundle, "w") as bundle:
            for name, contents in files.items():
                bundle.writestr(name, contents)
        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            publication.inspect_bundle(self.bundle)

    def test_incomplete_flag_rejected(self):
        self.data["complete"] = False
        self.write_bundle()
        with self.assertRaisesRegex(ValueError, "not a complete release"):
            publication.inspect_bundle(self.bundle)

    def test_invalid_builder_identity_rejected(self):
        for images in ([], [self.data["images"][0], self.data["images"][0]],
                       [{**self.data["images"][0], "pinned": "builder:latest"}]):
            with self.subTest(images=images):
                self.data["images"] = images
                self.write_bundle()
                with self.assertRaises(ValueError):
                    publication.inspect_bundle(self.bundle)

    def test_non_image_artifacts_must_match_manifest(self):
        for field, entries in (("operator_artifacts", [{"archive": "missing", "sha256": "a" * 64}]),
                               ("runtimes", {"python": [{"archive": "missing", "sha256": "a" * 64}]})):
            with self.subTest(field=field):
                original = self.data[field]
                self.data[field] = entries
                self.write_bundle()
                with self.assertRaisesRegex(ValueError, "inventory checksum mismatch"):
                    publication.inspect_bundle(self.bundle)
                self.data[field] = original

    def test_release_identity(self):
        self.write_bundle()
        tag, identity = publication.inspect_bundle(self.bundle)
        self.assertEqual(
            tag,
            "disconnected-build-example-org-team-builder-"
            + hashlib.sha256(b"example.org/team/builder").hexdigest()[:12]
            + "-sha256-aaaaaaaaaaaa-" + identity,
        )
        self.assertEqual(len(identity), 64)

    def test_release_tag_distinguishes_repository_punctuation(self):
        digest = "@sha256:" + "a" * 64
        self.assertNotEqual(
            publication.release_tag("example.org/team/builder" + digest, "b" * 64),
            publication.release_tag("example-org/team/builder" + digest, "b" * 64),
        )

    def test_release_tag_distinguishes_inventory(self):
        builder = "example.org/builder@sha256:" + "a" * 64
        self.assertNotEqual(
            publication.release_tag(builder, "b" * 64),
            publication.release_tag(builder, "c" * 64),
        )

    def test_partial_bundle_rejected(self):
        self.data["runtime_version_limit"] = 3
        self.write_bundle()
        with self.assertRaisesRegex(ValueError, "not a complete release"):
            publication.inspect_bundle(self.bundle)

    def test_partial_bundle_requires_explicit_opt_in(self):
        self.data["runtime_version_limit"] = 2
        self.data["complete"] = False
        self.write_bundle()
        with self.assertRaisesRegex(ValueError, "not a complete release"):
            publication.inspect_bundle(self.bundle)
        tag, identity = publication.inspect_bundle(self.bundle, allow_partial=True)
        self.assertIn(identity, tag)

    def test_inventory_payload_mismatch_rejected(self):
        self.write_bundle(b"changed")
        with self.assertRaisesRegex(ValueError, "inventory checksum mismatch"):
            publication.inspect_bundle(self.bundle)

    def test_corrupt_payload_rejected(self):
        self.write_bundle()
        with zipfile.ZipFile(self.bundle, "a") as bundle:
            bundle.writestr("extra", b"unverified")
        with self.assertRaisesRegex(ValueError, "does not cover"):
            publication.inspect_bundle(self.bundle)


if __name__ == "__main__":
    unittest.main()
