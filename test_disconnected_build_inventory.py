import copy
import hashlib
import io
import json
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import disconnected_build_inventory as inventory


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.content = b"runtime"
        self.sha = hashlib.sha256(self.content).hexdigest()
        self.pin = "example/builder-jammy-full@sha256:" + "a" * 64
        self.order = []
        self.buildpacks = {}
        for language, root in inventory.ROOTS.items():
            root_id = "paketo-buildpacks/" + root
            runtime_id = "paketo-buildpacks/" + language + "-runtime"
            dependency_id = {
                "python": "python",
                "go": "go",
                "javascript": "node",
                "csharp": "dotnet-sdk",
                "java": "jdk-vendor",
            }[language]
            self.order.append({"group": [{"id": root_id, "version": "1"}]})
            self.buildpacks[(root_id, "1")] = {
                "order": [{"group": [{"id": runtime_id, "version": "1"}]}]
            }
            self.buildpacks[(runtime_id, "1")] = {
                "metadata": {
                    "dependencies": [
                        {
                            "id": dependency_id,
                            "version": "1.0",
                            "os": inventory._PLATFORM_OS,
                            "arch": inventory._PLATFORM_ARCH,
                            "uri": f"https://example.org/{language}/runtime.tar.gz",
                            "checksum": "sha256:" + self.sha,
                        },
                        {
                            "id": dependency_id,
                            "version": "2.0",
                            "os": inventory._PLATFORM_OS,
                            "arch": "arm64",
                        },
                    ]
                }
            }
        self.metadata = {
            "stack": {"runImage": {"image": "example/run-jammy-full:latest"}}
        }
        self.runtime = inventory._runtime_inventory(self.order, self.buildpacks)
        roles = (
            "builds-operator",
            "image-builder-operator",
            "strategy",
            "helper",
            "builder",
            "run",
        )
        layer = b"image layer"
        config = json.dumps(
            {
                "os": inventory._PLATFORM_OS,
                "architecture": inventory._PLATFORM_ARCH,
                "rootfs": {"diff_ids": ["sha256:" + hashlib.sha256(layer).hexdigest()]},
            }
        ).encode()
        self.image_id = "sha256:" + hashlib.sha256(config).hexdigest()
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w") as archive:
            for name, content in (
                (
                    "manifest.json",
                    json.dumps(
                        [
                            {
                                "Config": "config.json",
                                "Layers": ["layer.tar"],
                                "RepoTags": [
                                    "example/"
                                    + (
                                        "builder-jammy-full"
                                        if role == "builder"
                                        else "run-jammy-full"
                                        if role == "run"
                                        else role
                                    )
                                    + ":latest"
                                    for role in roles
                                ],
                            }
                        ]
                    ).encode(),
                ),
                ("config.json", config),
                ("layer.tar", layer),
            ):
                member = tarfile.TarInfo(name)
                member.size = len(content)
                archive.addfile(member, io.BytesIO(content))
        self.image_archive = stream.getvalue()
        self.inspect = patch.object(
            inventory,
            "_inspect",
            return_value={
                "Id": self.image_id,
                "Os": inventory._PLATFORM_OS,
                "Architecture": inventory._PLATFORM_ARCH,
            },
        )
        self.inspect.start()
        self.addCleanup(self.inspect.stop)
        self.images = [
            {
                "role": role,
                "sha256": hashlib.sha256(self.image_archive).hexdigest(),
                "source": self.metadata["stack"]["runImage"]["image"]
                if role == "run"
                else (
                    "example/builder-jammy-full:latest"
                    if role == "builder"
                    else "example/" + role + ":latest"
                ),
                "pinned": self.pin
                if role == "builder"
                else "example/"
                + ("run-jammy-full" if role == "run" else role)
                + "@sha256:"
                + "b" * 64,
                "archive": "images/" + role,
                "destination": "internal/" + role,
            }
            for role in roles
        ]
        self.operators = [
            {
                "role": role,
                "source": "https://example.org/" + role,
                "version": "1",
                "archive": "operators/" + role,
                "destination": "internal/" + role,
                "sha256": self.sha,
            }
            for role in ("builds-operator", "image-builder-operator")
        ]
        self.data = {
            "platform": inventory._PLATFORM,
            "images": self.images,
            "operator_artifacts": self.operators,
            "runtimes": self.runtime,
            "complete": False,
            "evidence": [],
        }
        for image in self.images:
            self.write(image["archive"], self.image_archive)
        for artifact in self.operators:
            self.write(artifact["archive"], self.content)
        for entries in self.runtime.values():
            for artifact in entries:
                self.write(artifact["archive"], self.content)
        self.add_evidence()

    def write(self, path, content):
        path = self.root / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    def add_evidence(self):
        identity = inventory._inventory_identity(self.data)
        cases = [("buildfile", "", "", "", "", "", "")] + [
            (
                "buildpack",
                language,
                entry["version"],
                entry["buildpack"],
                entry["buildpack_version"],
                entry["dependency"],
                entry["source"],
            )
            for language, entries in self.runtime.items()
            for entry in entries
        ]
        self.data["evidence"] = [
            {
                "mode": mode,
                "language": language,
                "version": version,
                "buildpack": buildpack,
                "buildpack_version": buildpack_version,
                "dependency": dependency,
                "runtime_source": runtime_source,
                "inventory": identity,
                "environment": "disconnected",
                "external_network": False,
                "reference": "evidence/" + language,
                "result": "passed",
            }
            for mode, language, version, buildpack, buildpack_version, dependency, runtime_source in cases
        ]

    def validate(self, data):
        with patch.object(
            inventory,
            "_builder_metadata",
            return_value=(self.metadata, self.order, self.buildpacks),
        ):
            return inventory.validate(data, self.root, "docker")

    def test_pin_requires_matching_immutable_digest(self):
        digest = "sha256:" + "a" * 64
        details = {
            "Os": inventory._PLATFORM_OS,
            "Architecture": inventory._PLATFORM_ARCH,
            "RepoDigests": ["example/other@" + digest, "example/app@" + digest],
        }
        with (
            patch.object(inventory, "_run"),
            patch.object(inventory, "_inspect", return_value=details),
        ):
            self.assertEqual(
                inventory._pin("docker", "example/app:latest"), "example/app@" + digest
            )
            with self.assertRaisesRegex(ValueError, "does not match requested digest"):
                inventory._pin("docker", "example/app@sha256:" + "b" * 64)

    def test_builder_metadata_reads_pinned_buildpack_descriptors(self):
        descriptor = b'[buildpack]\nid = "example/runtime"\nversion = "1"\n'
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w") as archive:
            member = tarfile.TarInfo("./example/1/buildpack.toml")
            member.size = len(descriptor)
            archive.addfile(member, io.BytesIO(descriptor))
        labels = {
            "io.buildpacks.stack.id": "io.buildpacks.stacks.jammy",
            "org.opencontainers.image.source": "example/jammy-full",
            "io.buildpacks.builder.metadata": json.dumps(self.metadata),
            "io.buildpacks.buildpack.order": json.dumps(self.order),
        }
        with (
            patch.object(
                inventory, "_inspect", return_value={"Config": {"Labels": labels}}
            ),
            patch.object(inventory, "_run", return_value=stream.getvalue()),
        ):
            metadata, order, buildpacks = inventory._builder_metadata(
                "docker", self.pin
            )
        self.assertEqual(metadata, self.metadata)
        self.assertEqual(order, self.order)
        self.assertEqual(
            buildpacks[("example/runtime", "1")]["buildpack"]["id"], "example/runtime"
        )

    def test_generate_includes_pinned_builder_run_and_selected_images(self):
        selection = {
            "images": [self.images[0]],
            "builder_destination": "internal/builder",
            "run_destination": "internal/run",
            "operator_artifacts": self.operators,
        }
        with (
            patch.object(
                inventory,
                "_pin",
                side_effect=lambda engine, ref: (
                    ref.split(":")[0] + "@sha256:" + "a" * 64
                ),
            ),
            patch.object(
                inventory,
                "_builder_metadata",
                return_value=(self.metadata, self.order, self.buildpacks),
            ),
        ):
            result = inventory.generate(
                "docker", "example/builder-jammy-full:latest", selection, 1
            )
        self.assertEqual(
            [image["role"] for image in result["images"]],
            ["builds-operator", "builder", "run"],
        )
        self.assertEqual(
            result["images"][-1]["source"], self.metadata["stack"]["runImage"]["image"]
        )
        self.assertEqual(result["runtime_version_limit"], 1)
        self.assertFalse(result["complete"])

    def test_runtime_inventory_rejects_invalid_download_metadata(self):
        dependency = self.buildpacks[("paketo-buildpacks/python-runtime", "1")][
            "metadata"
        ]["dependencies"][0]
        for field, value, message in (
            ("uri", "http://example.org/runtime", "unsupported runtime URL"),
            ("checksum", "sha256:bad", "invalid upstream checksum"),
        ):
            with self.subTest(field=field):
                original = dependency[field]
                dependency[field] = value
                with self.assertRaisesRegex(ValueError, message):
                    inventory._runtime_inventory(self.order, self.buildpacks)
                dependency[field] = original

    def test_payload_rejects_paths_outside_root(self):
        outside = self.root.parent / (self.root.name + "-outside")
        outside.write_bytes(b"outside")
        self.addCleanup(outside.unlink)
        (self.root / "link").symlink_to(outside)
        for path in ("../" + outside.name, str(outside), "link"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                inventory._payload(self.root, path)

    def test_evidence_must_match_inventory_and_be_disconnected(self):
        for field, value in (
            ("inventory", "stale"),
            ("external_network", True),
            ("result", "failed"),
            ("reference", ""),
        ):
            with self.subTest(field=field):
                data = copy.deepcopy(self.data)
                data["evidence"][0][field] = value
                with self.assertRaisesRegex(
                    ValueError, "missing passing disconnected compatibility evidence"
                ):
                    self.validate(data)

    def test_prepare_clears_completion_before_checksum_failure(self):
        path = self.root / "inventory.json"
        self.data["complete"] = True
        path.write_text(json.dumps(self.data))
        self.write(self.runtime["python"][0]["archive"], b"incorrect")
        with (
            patch.object(
                sys,
                "argv",
                ["inventory", "prepare", "--root", str(self.root), str(path)],
            ),
            self.assertRaises(SystemExit),
        ):
            inventory.main()
        self.assertFalse(json.loads(path.read_text())["complete"])

    def test_operator_artifact_checksum_is_verified(self):
        self.write(self.operators[0]["archive"], b"incorrect")
        with self.assertRaisesRegex(ValueError, "operator artifact checksum mismatch"):
            self.validate(copy.deepcopy(self.data))

    def test_runtime_inventory_uses_metadata_and_filters_architecture(self):
        item = self.runtime["python"][0]
        self.assertEqual(item["source"], "https://example.org/python/runtime.tar.gz")
        self.assertEqual(item["destination"], "example.org/python/runtime.tar.gz")
        self.assertEqual(Path(item["archive"]).name, "runtime.tar.gz")
        self.assertEqual(len(self.runtime["python"]), 1)

    def test_inventory_includes_other_buildpack_dependencies(self):
        deps = self.buildpacks[("paketo-buildpacks/javascript-runtime", "1")][
            "metadata"
        ]["dependencies"]
        deps.append(dict(deps[0], id="yarn", sha256=self.sha, checksum=""))
        entries = inventory._runtime_inventory(self.order, self.buildpacks)[
            "javascript"
        ]
        self.assertEqual({entry["dependency"] for entry in entries}, {"node", "yarn"})
        self.assertEqual(
            next(entry for entry in entries if entry["dependency"] == "yarn")[
                "upstream_checksum"
            ],
            "sha256:" + self.sha,
        )

    def test_inventory_includes_dependencies_without_platform_fields(self):
        deps = self.buildpacks[("paketo-buildpacks/java-runtime", "1")][
            "metadata"
        ]["dependencies"]
        dependency = dict(deps[0], id="maven")
        del dependency["os"]
        del dependency["arch"]
        deps.append(dependency)
        self.runtime = inventory._runtime_inventory(self.order, self.buildpacks)
        self.data["runtimes"] = self.runtime
        self.add_evidence()
        self.assertTrue(self.validate(copy.deepcopy(self.data))["complete"])
        self.data["runtimes"]["java"] = [
            item for item in self.runtime["java"] if item["dependency"] != "maven"
        ]
        with self.assertRaisesRegex(ValueError, "runtime inventory does not match"):
            self.validate(copy.deepcopy(self.data))

    def test_inventory_filters_architecture_in_package_url(self):
        deps = self.buildpacks[("paketo-buildpacks/java-runtime", "1")][
            "metadata"
        ]["dependencies"]
        for arch in ("amd64", "arm64"):
            dependency = dict(
                deps[0], id="jattach", purl=f"pkg:generic/jattach@1?arch={arch}"
            )
            del dependency["os"]
            del dependency["arch"]
            deps.append(dependency)
        entries = inventory._runtime_inventory(self.order, self.buildpacks)["java"]
        self.assertEqual(sum(item["dependency"] == "jattach" for item in entries), 1)

    def test_rejects_conflicting_image_destinations(self):
        data = copy.deepcopy(self.data)
        data["images"][1]["destination"] = data["images"][0]["destination"]
        with self.assertRaisesRegex(ValueError, "conflicting image destination"):
            self.validate(data)

    def test_rejects_conflicting_operator_artifact_destinations(self):
        data = copy.deepcopy(self.data)
        artifact = data["operator_artifacts"][1]
        artifact["destination"] = data["operator_artifacts"][0]["destination"]
        content = b"different operator artifact"
        self.write(artifact["archive"], content)
        artifact["sha256"] = hashlib.sha256(content).hexdigest()
        with self.assertRaisesRegex(
            ValueError, "conflicting operator artifact destination"
        ):
            self.validate(data)

    def test_rejects_image_archive_without_source_tag(self):
        data = copy.deepcopy(self.data)
        data["images"][0]["source"] = "example/builds-operator:v2"
        with self.assertRaisesRegex(ValueError, "lacks a usable reference"):
            self.validate(data)

    def test_rejects_wrong_image_even_with_matching_archive_checksum(self):
        self.write(self.images[0]["archive"], b"not an image")
        self.images[0]["sha256"] = hashlib.sha256(b"not an image").hexdigest()
        self.add_evidence()
        with self.assertRaisesRegex(ValueError, "invalid image archive"):
            self.validate(copy.deepcopy(self.data))

    def test_rejects_image_archive_with_wrong_pinned_config(self):
        with (
            patch.object(
                inventory,
                "_inspect",
                return_value={
                    "Id": "sha256:" + "0" * 64,
                    "Os": inventory._PLATFORM_OS,
                    "Architecture": inventory._PLATFORM_ARCH,
                },
            ),
            self.assertRaisesRegex(ValueError, "config does not match"),
        ):
            self.validate(copy.deepcopy(self.data))

    def test_rejects_archive_without_reference_to_pinned_repository(self):
        source = io.BytesIO(self.image_archive)
        target = io.BytesIO()
        with (
            tarfile.open(fileobj=source) as original,
            tarfile.open(fileobj=target, mode="w") as changed,
        ):
            for member in original:
                content = original.extractfile(member).read()
                if member.name == "manifest.json":
                    manifest = json.loads(content)
                    manifest[0]["RepoTags"] = ["example/unrelated:latest"]
                    content = json.dumps(manifest).encode()
                    member.size = len(content)
                changed.addfile(member, io.BytesIO(content))
        contents = target.getvalue()
        self.write(self.images[0]["archive"], contents)
        self.images[0]["sha256"] = hashlib.sha256(contents).hexdigest()
        self.add_evidence()
        with self.assertRaisesRegex(ValueError, "lacks a usable reference"):
            self.validate(copy.deepcopy(self.data))

    def test_rejects_modified_image_layer(self):
        source = io.BytesIO(self.image_archive)
        target = io.BytesIO()
        with (
            tarfile.open(fileobj=source) as original,
            tarfile.open(fileobj=target, mode="w") as changed,
        ):
            for member in original:
                content = original.extractfile(member).read()
                if member.name == "layer.tar":
                    content = b"modified image layer"
                    member.size = len(content)
                changed.addfile(member, io.BytesIO(content))
        contents = target.getvalue()
        self.write(self.images[0]["archive"], contents)
        self.images[0]["sha256"] = hashlib.sha256(contents).hexdigest()
        self.add_evidence()
        with self.assertRaisesRegex(ValueError, "image layer does not match"):
            self.validate(copy.deepcopy(self.data))

    def test_runtime_inventory_does_not_use_another_language_root(self):
        python = self.buildpacks[("paketo-buildpacks/python-runtime", "1")]
        go = self.buildpacks[("paketo-buildpacks/go-runtime", "1")]
        go["metadata"]["dependencies"].append(python["metadata"]["dependencies"][0])
        python["metadata"]["dependencies"].clear()
        with self.assertRaisesRegex(ValueError, "no Linux AMD64 python runtimes"):
            inventory._runtime_inventory(self.order, self.buildpacks)

    def test_evidence_distinguishes_runtime_dependencies(self):
        deps = self.buildpacks[("paketo-buildpacks/java-runtime", "1")]["metadata"][
            "dependencies"
        ]
        other = dict(deps[0], id="jre-vendor")
        deps.append(other)
        self.runtime = inventory._runtime_inventory(self.order, self.buildpacks)
        self.data["runtimes"] = self.runtime
        self.add_evidence()
        self.data["evidence"] = [
            e for e in self.data["evidence"] if e["dependency"] != "jre-vendor"
        ]
        with self.assertRaisesRegex(
            ValueError, "missing passing disconnected compatibility evidence"
        ):
            self.validate(copy.deepcopy(self.data))

    def test_runtime_version_limit_selects_latest_per_dependency(self):
        deps = self.buildpacks[("paketo-buildpacks/java-runtime", "1")]["metadata"][
            "dependencies"
        ]
        original = deps[0]
        deps.extend(
            dict(original, version=version)
            for version in ("1.9", "1.10", "1.11-rc1", "1.11")
        )
        deps.extend(
            dict(original, id="jre-vendor", version=version)
            for version in ("2.0", "3.0")
        )
        limited = inventory._runtime_inventory(self.order, self.buildpacks, 2)
        java = limited["java"]
        self.assertEqual(
            {a["version"] for a in java if a["dependency"] == "jdk-vendor"},
            {"1.11", "1.11-rc1"},
        )
        self.assertEqual(
            {a["version"] for a in java if a["dependency"] == "jre-vendor"},
            {"2.0", "3.0"},
        )
        self.assertEqual(
            len(inventory._runtime_inventory(self.order, self.buildpacks)["java"]), 7
        )

    def test_version_ordering_compares_numeric_components(self):
        self.assertGreater(
            inventory._version_key("1.10"), inventory._version_key("1.9")
        )
        self.assertGreater(
            inventory._version_key("1.10"), inventory._version_key("1.10-rc1")
        )

    def test_version_ordering_compares_numeric_build_components(self):
        self.assertGreater(
            inventory._version_key("1.2.3+10"), inventory._version_key("1.2.3+9")
        )
        self.assertGreater(
            inventory._version_key("21.0.1+10.2.LTS"),
            inventory._version_key("21.0.1+9.12.LTS"),
        )

    def test_invalid_runtime_limit_rejected(self):
        for limit in (0, True, "3"):
            with (
                self.subTest(limit=limit),
                self.assertRaisesRegex(ValueError, "positive integer"),
            ):
                inventory._runtime_inventory(self.order, self.buildpacks, limit)

    def test_limited_inventory_validates_without_claiming_complete_release(self):
        self.data["runtime_version_limit"] = 1
        self.add_evidence()
        self.assertFalse(self.validate(copy.deepcopy(self.data))["complete"])
        data = copy.deepcopy(self.data)
        data["runtimes"]["go"].clear()
        with self.assertRaisesRegex(ValueError, "runtime inventory does not match"):
            self.validate(data)

    def test_complete_requires_artifacts_and_evidence(self):
        self.assertTrue(self.validate(copy.deepcopy(self.data))["complete"])
        for mutate in (
            lambda d: d["evidence"].clear(),
            lambda d: d["runtimes"]["go"].clear(),
            lambda d: d["images"][0].update(destination=""),
        ):
            data = copy.deepcopy(self.data)
            data["complete"] = True
            mutate(data)
            with self.assertRaises(ValueError):
                self.validate(data)
            self.assertFalse(data["complete"])

    def test_rejects_runtime_checksum_mismatch(self):
        artifact = self.runtime["python"][0]
        self.write(artifact["archive"], b"wrong")
        with self.assertRaisesRegex(ValueError, "runtime checksum mismatch"):
            self.validate(copy.deepcopy(self.data))

    def test_sha512_runtime_also_requires_sha256(self):
        key = ("paketo-buildpacks/csharp-runtime", "1")
        self.buildpacks[key]["metadata"]["dependencies"][0]["checksum"] = (
            "sha512:" + hashlib.sha512(self.content).hexdigest()
        )
        self.runtime = inventory._runtime_inventory(self.order, self.buildpacks)
        self.data["runtimes"] = self.runtime
        artifact = self.runtime["csharp"][0]
        artifact["sha256"] = self.sha
        self.add_evidence()
        self.assertTrue(self.validate(copy.deepcopy(self.data))["complete"])
        artifact["sha256"] = "0" * 64
        self.add_evidence()
        with self.assertRaisesRegex(ValueError, "runtime SHA-256 mismatch"):
            self.validate(copy.deepcopy(self.data))

    def test_missing_artifact_prevents_completion(self):
        (self.root / self.images[0]["archive"]).unlink()
        data = copy.deepcopy(self.data)
        data["complete"] = True
        with self.assertRaisesRegex(ValueError, "missing artifact"):
            self.validate(data)
        self.assertFalse(data["complete"])

    def test_pinned_builder_does_not_reresolve_mutable_tag(self):
        data = copy.deepcopy(self.data)
        with (
            patch.object(
                inventory,
                "_builder_metadata",
                return_value=(self.metadata, self.order, self.buildpacks),
            ) as metadata,
            patch.object(
                inventory, "_pin", side_effect=AssertionError("tag resolved again")
            ),
        ):
            self.assertTrue(inventory.validate(data, self.root, "docker")["complete"])
        metadata.assert_called_once_with("docker", self.pin)


if __name__ == "__main__":
    unittest.main()
