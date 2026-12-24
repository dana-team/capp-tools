"""Shared fixtures for disconnected build inventory tests."""

import hashlib
import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import disconnected_build_inventory as inventory


class InventoryFixture(unittest.TestCase):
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

