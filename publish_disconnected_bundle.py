"""Verify a collected bundle and identify its disconnected release."""

import argparse
import hashlib
import json
import re
import zipfile
from pathlib import PurePosixPath

import disconnected_build_inventory as inventory


def release_tag(pinned, identity):
    match = re.fullmatch(r"([^@]+)@sha256:([0-9a-f]{64})", pinned)
    if not match:
        raise ValueError("invalid pinned builder")
    repository, digest = match.groups()
    if not re.fullmatch(r"[0-9a-f]{64}", identity):
        raise ValueError("invalid inventory identity")
    repository_id = repository.encode("utf-8").hex()
    return f"disconnected-build-{repository_id}-sha256-{digest[:12]}-{identity}"


def inspect_bundle(path):
    with zipfile.ZipFile(path) as bundle:
        names = bundle.namelist()
        if len(names) != len(set(names)) or "SHA256SUMS" not in names:
            raise ValueError("duplicate entries or missing SHA256SUMS")
        sums = {}
        for line in bundle.read("SHA256SUMS").decode().splitlines():
            match = re.fullmatch(r"([0-9a-f]{64})  (.+)", line)
            if not match:
                raise ValueError("invalid checksum manifest")
            digest, name = match.groups()
            rel = PurePosixPath(name)
            if (
                name in sums
                or rel.is_absolute()
                or ".." in rel.parts
                or str(rel) != name
            ):
                raise ValueError(f"invalid checksum entry: {name}")
            sums[name] = digest
        if set(sums) != set(names) - {"SHA256SUMS"}:
            raise ValueError("checksum manifest does not cover bundle")
        for name, expected in sums.items():
            digest = hashlib.sha256()
            with bundle.open(name) as payload:
                while chunk := payload.read(1024 * 1024):
                    digest.update(chunk)
            if digest.hexdigest() != expected:
                raise ValueError(f"checksum mismatch: {name}")
        data = json.loads(bundle.read(inventory._INVENTORY_NAME))
        if (
            data.get("complete") is not True
            or data.get("runtime_version_limit") is not None
        ):
            raise ValueError("bundle is not a complete release")
        for _, artifact in inventory.artifact_jobs(data):
            if sums.get(artifact["archive"]) != artifact["sha256"]:
                raise ValueError(f"inventory checksum mismatch: {artifact['archive']}")
        builders = [item for item in data["images"] if item["role"] == "builder"]
        if len(builders) != 1:
            raise ValueError("expected one builder")
        identity = inventory.inventory_identity(data)
        return release_tag(builders[0]["pinned"], identity), identity


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle")
    args = parser.parse_args()
    try:
        tag, identity = inspect_bundle(args.bundle)
        print(f"tag={tag}\nidentity={identity}")
    except (ValueError, KeyError, OSError, zipfile.BadZipFile) as exc:
        parser.exit(1, f"bundle verification error: {exc}\n")


if __name__ == "__main__":
    main()
