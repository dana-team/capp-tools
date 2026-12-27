import copy
import gzip
import hashlib
import io
import json
import sys
import tarfile
import unittest
from pathlib import Path
from unittest.mock import patch

import disconnected_build_inventory as inventory
from disconnected_build_inventory_test_support import InventoryFixture


class InventoryTests(InventoryFixture):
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
            "images": [self.images[0], self.images[1], self.images[2], self.images[3]],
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
            ["strategy", "builder", "run"],
        )
        self.assertEqual(result["operator_artifacts"], [])
        self.assertEqual(
            result["images"][-1]["source"], self.metadata["stack"]["runImage"]["image"]
        )
        self.assertEqual(result["runtime_version_limit"], 1)
        self.assertFalse(result["complete"])

    def test_generate_reuses_previous_image_digests(self):
        builder = "example/builder-jammy-full:latest"
        pinned_builder = self.pin
        run = self.metadata["stack"]["runImage"]["image"]
        selected = self.images[2]
        selection = {
            "images": [selected],
            "builder_destination": "internal/builder",
            "run_destination": "internal/run",
            "operator_artifacts": self.operators,
        }
        previous = {
            "images": [
                selected,
                {
                    "role": "builder",
                    "archive": "images/builder.tar",
                    "source": builder,
                    "pinned": pinned_builder,
                },
                {
                    "role": "run",
                    "archive": "images/run.tar",
                    "source": run,
                    "pinned": "example/run-jammy-full@sha256:" + "c" * 64,
                },
            ]
        }
        with (
            patch.object(inventory, "_pin", side_effect=lambda engine, ref: ref) as pin,
            patch.object(
                inventory,
                "_builder_metadata",
                return_value=(self.metadata, self.order, self.buildpacks),
            ),
        ):
            result = inventory.generate(
                "docker",
                builder,
                selection,
                pinned_builder=pinned_builder,
                previous=previous,
            )
        self.assertEqual(
            [call.args[1] for call in pin.call_args_list],
            [
                pinned_builder,
                selected["pinned"],
                previous["images"][2]["pinned"],
            ],
        )
        self.assertEqual(
            result["images"][-1]["pinned"], previous["images"][2]["pinned"]
        )
        self.assertEqual(result["images"][1]["source"], builder)

    def test_generate_rejects_incompatible_previous_images(self):
        builder = "example/builder-jammy-full:latest"
        selection = {
            "images": [self.images[2]],
            "builder_destination": "internal/builder",
            "run_destination": "internal/run",
            "operator_artifacts": self.operators,
        }
        previous = {"images": [
            copy.deepcopy(self.images[2]),
            {"role": "builder", "archive": "images/builder.tar", "source": builder, "pinned": self.pin},
            {"role": "run", "archive": "images/run.tar", "source": self.metadata["stack"]["runImage"]["image"], "pinned": "run@sha256:" + "c" * 64},
        ]}
        cases = []
        duplicate = copy.deepcopy(previous)
        duplicate["images"].append(copy.deepcopy(duplicate["images"][0]))
        cases.append((duplicate, "duplicate image"))
        wrong_builder = copy.deepcopy(previous)
        wrong_builder["images"][1]["pinned"] = "different"
        cases.append((wrong_builder, "different builder digest"))
        changed_source = copy.deepcopy(previous)
        changed_source["images"][0]["source"] = "different"
        cases.append((changed_source, "image source changed"))
        with (patch.object(inventory, "_pin", side_effect=lambda engine, ref: ref),
              patch.object(inventory, "_builder_metadata", return_value=(self.metadata, self.order, self.buildpacks))):
            for old, message in cases:
                with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                    inventory.generate("docker", builder, selection, pinned_builder=self.pin, previous=old)
            with self.assertRaisesRegex(ValueError, "repository differs"):
                inventory.generate("docker", "other/builder:latest", selection, pinned_builder=self.pin)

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
        deps = self.buildpacks[("paketo-buildpacks/java-runtime", "1")]["metadata"][
            "dependencies"
        ]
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
        deps = self.buildpacks[("paketo-buildpacks/java-runtime", "1")]["metadata"][
            "dependencies"
        ]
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

    def test_accepts_index_image_id_with_matching_config(self):
        manifest = json.dumps({"config": {"digest": self.image_id}}).encode()
        manifest_id = "sha256:" + hashlib.sha256(manifest).hexdigest()
        index = json.dumps({"manifests": [{
            "digest": manifest_id,
            "platform": {"os": "linux", "architecture": "amd64"},
        }]}).encode()
        index_id = "sha256:" + hashlib.sha256(index).hexdigest()
        path = self.root / self.images[0]["archive"]
        with tarfile.open(path, "a") as archive:
            for digest, content in ((manifest_id, manifest), (index_id, index)):
                member = tarfile.TarInfo("blobs/sha256/" + digest[7:])
                member.size = len(content)
                archive.addfile(member, io.BytesIO(content))
        with patch.object(inventory, "_inspect", return_value={
            "Id": index_id, "Os": "linux", "Architecture": "amd64",
        }):
            inventory.validate_image_archive(path, "docker", self.images[0])

    def test_rejects_index_image_id_with_different_config(self):
        manifest = json.dumps({"config": {"digest": "sha256:" + "f" * 64}}).encode()
        manifest_id = "sha256:" + hashlib.sha256(manifest).hexdigest()
        path = self.root / self.images[0]["archive"]
        with tarfile.open(path, "a") as archive:
            member = tarfile.TarInfo("blobs/sha256/" + manifest_id[7:])
            member.size = len(manifest)
            archive.addfile(member, io.BytesIO(manifest))
        with (
            patch.object(inventory, "_inspect", return_value={
                "Id": manifest_id, "Os": "linux", "Architecture": "amd64",
            }),
            self.assertRaisesRegex(ValueError, "config does not match"),
        ):
            inventory.validate_image_archive(path, "docker", self.images[0])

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

    def test_validates_compressed_image_layers(self):
        for modified in (False, True):
            with self.subTest(modified=modified):
                source = io.BytesIO(self.image_archive)
                target = io.BytesIO()
                with (
                    tarfile.open(fileobj=source) as original,
                    tarfile.open(fileobj=target, mode="w") as changed,
                ):
                    for member in original:
                        content = original.extractfile(member).read()
                        if member.name == "layer.tar":
                            content = gzip.compress(b"modified" if modified else content)
                            member.size = len(content)
                        changed.addfile(member, io.BytesIO(content))
                path = self.root / self.images[0]["archive"]
                path.write_bytes(target.getvalue())
                if modified:
                    with self.assertRaisesRegex(ValueError, "layer does not match"):
                        inventory.validate_image_archive(path, "docker", self.images[0])
                else:
                    inventory.validate_image_archive(path, "docker", self.images[0])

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

    def test_complete_does_not_require_builds_operator(self):
        self.data["images"] = [
            item for item in self.data["images"]
            if item["role"] not in {"builds-operator", "image-builder-operator", "helper"}
        ]
        self.data["operator_artifacts"] = []
        self.add_evidence()
        self.assertTrue(self.validate(self.data)["complete"])

    def test_validation_without_evidence_completes_collection(self):
        data = copy.deepcopy(self.data)
        data["evidence"] = []
        with patch.object(
            inventory,
            "_builder_metadata",
            return_value=(self.metadata, self.order, self.buildpacks),
        ):
            result = inventory.validate(data, self.root, "docker", require_evidence=False)
        self.assertTrue(result["complete"])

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
