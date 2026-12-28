import contextlib
import copy
import hashlib
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from disconnected_build_inventory_test_support import InventoryFixture

import collect_disconnected_bundle as collector


class CollectorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.output = Path(self.temp.name) / "bundle.zip"
        self.data = {
            "images": [{"source": "example/image:tag", "archive": "images/image.tar"}],
            "operator_artifacts": [
                {"source": "https://example/operator", "archive": "operators/operator"}
            ],
            "runtimes": {
                "python": [
                    {"source": "https://example/runtime", "archive": "runtime/runtime"}
                ]
            },
            "complete": False,
        }

    def test_collect(self):
        def download(root, engine, kind, artifact):
            path = root / artifact["archive"]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(kind.encode())
            artifact["sha256"] = hashlib.sha256(kind.encode()).hexdigest()

        def validate(data, root, engine):
            data["complete"] = False

        progress = io.StringIO()
        output = io.StringIO()
        with (
            contextlib.redirect_stderr(progress),
            contextlib.redirect_stdout(output),
            patch.object(
                collector.inventory, "generate", return_value=self.data
            ) as generate,
            patch.object(collector, "_download", side_effect=download),
            patch.object(collector.inventory, "validate", side_effect=validate),
        ):
            collector.collect({}, [], self.output, "builder", "docker", 3, 2)
        self.assertEqual(output.getvalue(), "")
        for message in (
            "Resolving images",
            "Collecting 3 artifacts",
            "Verifying collected",
            "Creating bundle ZIP",
            "Verifying bundle ZIP",
            "Bundle ready",
        ):
            self.assertIn(message, progress.getvalue())
        generate.assert_called_once_with(
            "docker", "builder", {}, 3, pinned_builder=None, previous=None
        )
        with zipfile.ZipFile(self.output) as bundle:
            data = json.loads(bundle.read("release-inventory.json"))
            self.assertFalse(data["complete"])
            sums = bundle.read("SHA256SUMS").decode().splitlines()
            self.assertEqual(len(sums), 5)
            for line in sums:
                digest, name = line.split("  ", 1)
                self.assertEqual(digest, hashlib.sha256(bundle.read(name)).hexdigest())
            self.assertEqual(
                set(bundle.namelist()),
                {item["archive"] for item in collector._artifacts(data)}
                | {"README.md", "SHA256SUMS", "release-inventory.json"},
            )
            readme = bundle.read("README.md").decode()
            for text in (
                "images/",
                "internal registry",
                "runtime/",
                "S3 runtime bucket",
                "full mirror object path",
                "original host and path",
                "release-inventory.json",
                "checksums",
                "sha256sum -c SHA256SUMS",
            ):
                self.assertIn(text, readme)

    def test_failure_removes_stale_package(self):
        self.output.write_bytes(b"stale")
        with (
            patch.object(collector.inventory, "generate", return_value=self.data),
            patch.object(
                collector, "_download", side_effect=ValueError("failed download")
            ),
            self.assertRaisesRegex(ValueError, "failed download"),
        ):
            collector.collect({}, [], self.output, "builder", "docker", None, 2)
        self.assertFalse(self.output.exists())

    def test_invalid_limits_remove_stale_package(self):
        for option in ("--workers", "--runtime-version-limit"):
            for value in ("0", "three"):
                with self.subTest(option=option, value=value):
                    self.output.write_bytes(b"stale")
                    args = [
                        "collector", "--selection", "selection.json", "--evidence",
                        "evidence.json", "--output", str(self.output), option, value,
                    ]
                    with (
                        patch("sys.argv", args),
                        patch("sys.stderr", new_callable=io.StringIO),
                        self.assertRaises(SystemExit),
                    ):
                        collector.main()
                    self.assertFalse(self.output.exists())

    def test_release_metadata_uses_verified_inventory(self):
        data = {
            "platform": "linux/amd64",
            "images": [{
                "role": "builder",
                "pinned": "example/builder@sha256:" + "a" * 64,
            }],
            "operator_artifacts": [],
            "runtimes": {},
            "runtime_version_limit": None,
            "complete": True,
        }
        selection = Path(self.temp.name) / "selection.json"
        selection.write_text("{}")
        output = io.StringIO()
        with (
            patch("sys.argv", [
                "collector", "--selection", str(selection), "--skip-evidence",
                "--output", str(self.output), "--release-metadata",
            ]),
            patch.object(collector, "collect", return_value=data),
            contextlib.redirect_stdout(output),
        ):
            collector.main()
        identity = collector.inventory.inventory_identity(data)
        self.assertEqual(
            output.getvalue(),
            f"tag={collector.publication.release_tag(data['images'][0]['pinned'], identity)}\n"
            f"identity={identity}\n",
        )

    def test_release_metadata_rejects_limited_inventory(self):
        with (
            patch("sys.argv", [
                "collector", "--selection", "selection.json", "--skip-evidence",
                "--output", str(self.output), "--release-metadata",
                "--runtime-version-limit", "2",
            ]),
            patch.object(collector, "collect") as collect,
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit),
        ):
            collector.main()
        collect.assert_not_called()

    def test_release_metadata_allows_explicit_limited_inventory(self):
        data = {
            "platform": "linux/amd64",
            "images": [{"role": "builder", "pinned": "example/builder@sha256:" + "a" * 64}],
            "operator_artifacts": [], "runtimes": {},
            "runtime_version_limit": 2, "complete": False,
        }
        selection = Path(self.temp.name) / "selection.json"
        selection.write_text("{}")
        output = io.StringIO()
        with (
            patch("sys.argv", [
                "collector", "--selection", str(selection), "--skip-evidence",
                "--output", str(self.output), "--release-metadata",
                "--runtime-version-limit", "2", "--allow-partial-release",
            ]),
            patch.object(collector, "collect", return_value=data),
            contextlib.redirect_stdout(output),
        ):
            collector.main()
        identity = collector.inventory.inventory_identity(data)
        self.assertIn(f"identity={identity}\n", output.getvalue())

    def test_release_metadata_rejects_inconsistent_limited_inventory(self):
        data = {"complete": False, "runtime_version_limit": 3}
        selection = Path(self.temp.name) / "selection.json"
        selection.write_text("{}")
        with (
            patch("sys.argv", [
                "collector", "--selection", str(selection), "--skip-evidence",
                "--output", str(self.output), "--release-metadata",
                "--runtime-version-limit", "2", "--allow-partial-release",
            ]),
            patch.object(collector, "collect", return_value=data),
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit),
        ):
            collector.main()

    def test_collect_rejects_conflicting_archive_paths(self):
        data = copy.deepcopy(self.data)
        data["operator_artifacts"][0]["archive"] = data["images"][0]["archive"]
        with (
            patch.object(collector.inventory, "generate", return_value=data),
            patch.object(collector, "_download") as download,
            self.assertRaisesRegex(ValueError, "conflicting archive path"),
        ):
            collector.collect({}, [], self.output, "builder", "docker", None, 2)
        download.assert_not_called()

    def test_collect_rejects_duplicate_image_source_tags(self):
        data = copy.deepcopy(self.data)
        data["images"].append(
            {"source": "example/image:tag", "archive": "images/duplicate.tar"}
        )
        with (
            patch.object(collector.inventory, "generate", return_value=data),
            patch.object(collector, "_download") as download,
            self.assertRaisesRegex(ValueError, "duplicate image source tag"),
        ):
            collector.collect({}, [], self.output, "builder", "docker", None, 2)
        download.assert_not_called()

    def test_collect_rejects_archive_path_traversal(self):
        data = copy.deepcopy(self.data)
        data["images"][0]["archive"] = "../image.tar"
        with (
            patch.object(collector.inventory, "generate", return_value=data),
            patch.object(collector, "_download") as download,
            self.assertRaisesRegex(ValueError, "invalid archive path"),
        ):
            collector.collect({}, [], self.output, "builder", "docker", None, 2)
        download.assert_not_called()

    def test_collect_downloads_identical_runtime_archive_once(self):
        data = copy.deepcopy(self.data)
        runtime = data["runtimes"]["python"][0]
        runtime["upstream_checksum"] = "sha256:" + hashlib.sha256(b"runtime").hexdigest()
        data["runtimes"]["go"] = [copy.deepcopy(runtime)]
        downloads = []

        def download(root, engine, kind, artifact):
            downloads.append((kind, artifact["archive"]))
            path = root / artifact["archive"]
            path.parent.mkdir(parents=True, exist_ok=True)
            content = kind.encode()
            path.write_bytes(content)
            artifact["sha256"] = hashlib.sha256(content).hexdigest()

        with (
            patch.object(collector.inventory, "generate", return_value=data),
            patch.object(collector, "_download", side_effect=download),
            patch.object(collector.inventory, "validate"),
        ):
            collector.collect({}, [], self.output, "builder", "docker", None, 2)

        self.assertEqual(
            downloads.count(("runtime", runtime["archive"])),
            1,
        )
        with zipfile.ZipFile(self.output) as bundle:
            inventory = json.loads(bundle.read("release-inventory.json"))
        python_runtime = inventory["runtimes"]["python"][0]
        go_runtime = inventory["runtimes"]["go"][0]
        self.assertEqual(python_runtime["sha256"], go_runtime["sha256"])

    def test_collect_rejects_archive_path_aliases(self):
        for path in ("images//image.tar",):
            with self.subTest(path=path):
                data = copy.deepcopy(self.data)
                data["operator_artifacts"][0]["archive"] = path
                with (
                    patch.object(collector.inventory, "generate", return_value=data),
                    patch.object(collector, "_download") as download,
                    self.assertRaisesRegex(ValueError, "invalid archive path"),
                ):
                    collector.collect({}, [], self.output, "builder", "docker", None, 2)
                download.assert_not_called()


class TestCollectionValidation(InventoryFixture):

    def test_collector_validates_images_before_packaging(self):
        data = copy.deepcopy(self.data)
        output = self.root / "bundle.zip"

        def download(root, engine, kind, artifact):
            source = self.root / artifact["archive"]
            target = root / artifact["archive"]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source.read_bytes())
            artifact["sha256"] = hashlib.sha256(target.read_bytes()).hexdigest()

        with (
            patch.object(collector.inventory, "generate", return_value=data),
            patch.object(collector, "_download", side_effect=download),
            patch.object(
                collector.inventory,
                "_builder_metadata",
                return_value=(self.metadata, self.order, self.buildpacks),
            ),
        ):
            collector.collect(
                {}, data["evidence"], output, "builder", "docker", None, 2
            )
        with zipfile.ZipFile(output) as bundle:
            self.assertTrue(
                json.loads(bundle.read("release-inventory.json"))["complete"]
            )

    def test_image_download_saves_archive(self):
        artifact = copy.deepcopy(self.images[0])
        root = self.root / "download"

        def run(command, check):
            if "save" in command:
                Path(command[command.index("-o") + 1]).write_bytes(self.image_archive)

        with patch.object(collector.subprocess, "run", side_effect=run):
            collector._download(root, "docker", "image", artifact)
        self.assertEqual((root / artifact["archive"]).read_bytes(), self.image_archive)
        self.assertEqual(
            artifact["sha256"], hashlib.sha256(self.image_archive).hexdigest()
        )

    def test_collector_rejects_invalid_image_before_packaging(self):
        data = copy.deepcopy(self.data)
        output = self.root / "bundle.zip"

        def download(root, engine, kind, artifact):
            target = root / artifact["archive"]
            target.parent.mkdir(parents=True, exist_ok=True)
            content = (self.root / artifact["archive"]).read_bytes()
            target.write_bytes(content)
            artifact["sha256"] = hashlib.sha256(content).hexdigest()

        with (
            patch.object(collector.inventory, "generate", return_value=data),
            patch.object(collector, "_download", side_effect=download),
            patch.object(
                collector.inventory, "validate_image_archive",
                side_effect=ValueError("invalid image archive"),
            ),
            self.assertRaisesRegex(ValueError, "invalid image archive"),
        ):
            collector.collect({}, data["evidence"], output, "builder", "docker", None, 2)
        self.assertFalse(output.exists())

    def test_runtime_download_rejects_checksum_mismatch(self):
        artifact = copy.deepcopy(self.runtime["python"][0])
        root = self.root / "download"
        with (
            patch.object(
                collector.urllib.request, "urlopen", return_value=io.BytesIO(b"wrong")
            ),
            self.assertRaisesRegex(ValueError, "runtime checksum mismatch"),
        ):
            collector._download(root, "docker", "runtime", artifact)
        self.assertFalse((root / artifact["archive"]).exists())

    def test_runtime_cache_verifies_hits_and_replaces_corrupt_files(self):
        artifact = copy.deepcopy(self.runtime["python"][0])
        root = self.root / "download"
        cache = self.root / "cache"
        with patch.object(
            collector.urllib.request, "urlopen", return_value=io.BytesIO(self.content)
        ) as download:
            collector._download(root, "docker", "runtime", artifact, cache)
            download.assert_called_once()
        with patch.object(collector.urllib.request, "urlopen") as download:
            collector._download(root, "docker", "runtime", artifact, cache)
            download.assert_not_called()
        next(cache.iterdir()).write_bytes(b"corrupt")
        with patch.object(
            collector.urllib.request, "urlopen", return_value=io.BytesIO(self.content)
        ) as download:
            collector._download(root, "docker", "runtime", artifact, cache)
            download.assert_called_once()
        self.assertEqual(next(cache.iterdir()).read_bytes(), self.content)

    def test_runtime_cache_respects_size_limit(self):
        artifact = copy.deepcopy(self.runtime["python"][0])
        cache = self.root / "cache"
        with (
            patch.object(collector, "_CACHE_LIMIT", 0),
            patch.object(
                collector.urllib.request, "urlopen", return_value=io.BytesIO(self.content)
            ),
        ):
            collector._download(
                self.root / "download", "docker", "runtime", artifact, cache
            )
        self.assertEqual(list(cache.iterdir()), [])

    def test_missing_apache_runtime_uses_archive_with_checksum_verification(self):
        source = "https://downloads.apache.org/tomcat/example.tar.gz"
        fallback = "https://archive.apache.org/dist/tomcat/example.tar.gz"
        for payload in (self.content, b"wrong"):
            with self.subTest(payload=payload):
                artifact = copy.deepcopy(self.runtime["python"][0])
                artifact["source"] = source
                root = self.root / "download"
                error = collector.urllib.error.HTTPError(
                    source, 404, "missing", {}, None
                )
                with patch.object(
                    collector.urllib.request,
                    "urlopen",
                    side_effect=[error, io.BytesIO(payload)],
                ) as urlopen:
                    if payload == self.content:
                        collector._download(root, "docker", "runtime", artifact)
                        self.assertEqual(
                            (root / artifact["archive"]).read_bytes(), payload
                        )
                    else:
                        with self.assertRaisesRegex(
                            ValueError, "runtime checksum mismatch"
                        ):
                            collector._download(root, "docker", "runtime", artifact)
                    self.assertEqual(
                        [call.args[0] for call in urlopen.call_args_list],
                        [source, fallback],
                    )

    def test_apache_archive_is_not_used_for_other_errors(self):
        source = "https://downloads.apache.org/tomcat/example.tar.gz"
        error = collector.urllib.error.HTTPError(source, 403, "forbidden", {}, None)
        with (
            patch.object(
                collector.urllib.request, "urlopen", side_effect=error
            ) as urlopen,
            self.assertRaises(collector.urllib.error.HTTPError),
        ):
            collector._open_artifact("runtime", source)
        urlopen.assert_called_once_with(source)

    def test_operator_download_rejects_checksum_mismatch(self):
        artifact = {
            "source": "https://example/operator",
            "archive": "operators/operator",
            "sha256": hashlib.sha256(b"expected").hexdigest(),
        }
        root = self.root / "download"
        with (
            patch.object(
                collector.urllib.request, "urlopen", return_value=io.BytesIO(b"wrong")
            ),
            self.assertRaisesRegex(ValueError, "operator checksum mismatch"),
        ):
            collector._download(root, "docker", "operator", artifact)
        self.assertFalse((root / artifact["archive"]).exists())


if __name__ == "__main__":
    unittest.main()
