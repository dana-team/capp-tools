"""Collect a pinned disconnected build bundle independently of tool releases."""

import argparse
import concurrent.futures
import json
import os
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

import disconnected_build_inventory as inventory

_README_NAME = "README.md"
_INVENTORY_NAME = inventory._INVENTORY_NAME
_BUNDLE_METADATA_NAMES = (_README_NAME, _INVENTORY_NAME)

_README = """# Disconnected build bundle

Import the image archives into the internal registry. The `images/` directory
contains the builder, run, and selected build infrastructure images.

Upload the archives in `runtime/` to the S3 runtime bucket using the full
mirror object paths in `release-inventory.json`. Preserve those paths so the
pinned buildpacks can locate the archives.

The inventory is authoritative for artifact identities, checksums, and exact
destinations.
"""


def _artifacts(data):
    return [item for _, item in inventory.artifact_jobs(data)]


def _download(root, engine, kind, artifact):
    path = root / artifact["archive"]
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".partial")
    try:
        print(f"Collecting {kind}: {artifact['archive']}", file=sys.stderr, flush=True)
        if kind == "image":
            # Saving by tag retains a loadable reference in Docker archives.
            source = artifact["source"].split("@", 1)[0]
            if ":" not in source.rsplit("/", 1)[-1]:
                source += ":latest"
            subprocess.run([engine, "tag", artifact["pinned"], source], check=True)
            command = [engine, "save"]
            if engine == "podman":
                command += ["--format", "docker-archive"]
            subprocess.run(command + ["-o", str(temporary), source], check=True)
            inventory.validate_image_archive(temporary, engine, artifact)
        else:
            with (
                urllib.request.urlopen(artifact["source"]) as response,
                temporary.open("wb") as target,
            ):
                while chunk := response.read(1024 * 1024):
                    target.write(chunk)
            if kind == "runtime":
                inventory.verify_runtime_checksum(temporary, artifact)
            elif inventory.file_hash(temporary, "sha256") != artifact["sha256"]:
                raise ValueError("operator checksum mismatch")
        artifact["sha256"] = inventory.file_hash(temporary, "sha256")
        os.replace(temporary, path)
        print(f"Collected {kind}: {artifact['archive']}", file=sys.stderr, flush=True)
    except Exception as exc:
        raise ValueError(f"{artifact['source']}: {exc}") from exc
    finally:
        temporary.unlink(missing_ok=True)


def collect(
    selection,
    evidence,
    output,
    builder,
    engine,
    runtime_version_limit,
    workers,
    *,
    pinned_builder=None,
    previous=None,
    require_evidence=True,
):
    output.unlink(missing_ok=True)
    if not isinstance(evidence, list):
        raise TypeError("evidence must be a JSON array")
    print("Resolving images and runtime inventory", file=sys.stderr, flush=True)
    data = inventory.generate(
        engine,
        builder,
        selection,
        runtime_version_limit,
        pinned_builder=pinned_builder,
        previous=previous,
    )
    artifacts = _artifacts(data)
    tags = [item["source"].split("@", 1)[0] for item in data["images"]]
    if len(tags) != len(set(tags)):
        raise ValueError("duplicate image source tag")
    jobs = list(inventory.artifact_jobs(data))
    by_path = {}
    unique_jobs = []
    for kind, item in jobs:
        path = item["archive"]
        rel = PurePosixPath(path)
        if (
            rel.is_absolute()
            or ".." in rel.parts
            or not rel.parts
            or str(rel) != path
            or path in (*_BUNDLE_METADATA_NAMES, "SHA256SUMS", "bundle.zip")
        ):
            raise ValueError(f"invalid archive path: {path}")
        previous = by_path.get(path)
        if previous is None:
            by_path[path] = item
            unique_jobs.append((kind, item))
        elif (
            kind != "runtime"
            or "upstream_checksum" not in previous
            or previous.get("source") != item.get("source")
            or previous.get("upstream_checksum") != item.get("upstream_checksum")
        ):
            raise ValueError(f"conflicting archive path: {item['archive']}")
    paths = list(by_path)
    print(f"Collecting {len(unique_jobs)} artifacts", file=sys.stderr, flush=True)
    with tempfile.TemporaryDirectory(
        prefix=".disconnected-", dir=output.parent
    ) as directory:
        root = Path(directory)
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(_download, root, engine, kind, item)
                for kind, item in unique_jobs
            ]
            for future in concurrent.futures.as_completed(futures):
                future.result()
        for item in artifacts:
            item["sha256"] = by_path[item["archive"]]["sha256"]
        data["evidence"] = evidence
        print("Verifying collected artifacts", file=sys.stderr, flush=True)
        try:
            if require_evidence:
                inventory.validate(data, root, engine)
            else:
                inventory.validate(data, root, engine, require_evidence=False)
        except ValueError as exc:
            raise ValueError(
                f"{exc}; inventory identity: {inventory.inventory_identity(data)}"
            ) from exc
        (root / _INVENTORY_NAME).write_text(json.dumps(data, indent=2) + "\n")
        (root / _README_NAME).write_text(_README)
        names = sorted(paths + list(_BUNDLE_METADATA_NAMES))
        (root / "SHA256SUMS").write_text(
            "".join(
                f"{inventory.file_hash(root / name, 'sha256')}  {name}\n"
                for name in names
            )
        )
        temporary_zip = root / "bundle.zip"
        print("Creating bundle ZIP", file=sys.stderr, flush=True)
        with zipfile.ZipFile(
            temporary_zip, "w", compression=zipfile.ZIP_STORED, allowZip64=True
        ) as bundle:
            for name in names + ["SHA256SUMS"]:
                bundle.write(root / name, name)
        with zipfile.ZipFile(temporary_zip) as bundle:
            print("Verifying bundle ZIP", file=sys.stderr, flush=True)
            if bad := bundle.testzip():
                raise ValueError(f"ZIP checksum mismatch: {bad}")
        os.replace(temporary_zip, output)
        print(f"Bundle ready: {output}", file=sys.stderr, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--selection", type=Path, required=True, help="inventory selection JSON"
    )
    evidence_group = parser.add_mutually_exclusive_group(required=True)
    evidence_group.add_argument(
        "--evidence",
        type=Path,
        help="JSON array of disconnected compatibility evidence",
    )
    evidence_group.add_argument(
        "--skip-evidence", action="store_true", help="collect without offline compatibility evidence"
    )
    parser.add_argument("--output", type=Path, required=True, help="destination ZIP")
    parser.add_argument("--builder", default=inventory.DEFAULT_BUILDER)
    parser.add_argument(
        "--pinned-builder", help="already resolved immutable builder reference"
    )
    parser.add_argument(
        "--previous-inventory", type=Path, help="verified previous release inventory"
    )
    parser.add_argument("--engine", choices=("docker", "podman"), default="docker")
    parser.add_argument("--runtime-version-limit")
    parser.add_argument("--workers", default="4")
    args = parser.parse_args()
    try:
        args.output.unlink(missing_ok=True)
        try:
            args.workers = int(args.workers)
            if args.runtime_version_limit is not None:
                args.runtime_version_limit = int(args.runtime_version_limit)
        except ValueError:
            parser.error("workers and runtime version limit must be positive integers")
        if args.workers < 1 or (
            args.runtime_version_limit is not None and args.runtime_version_limit < 1
        ):
            parser.error("workers and runtime version limit must be positive integers")
        collect(
            json.loads(args.selection.read_text()),
            json.loads(args.evidence.read_text()) if args.evidence else [],
            args.output,
            args.builder,
            args.engine,
            args.runtime_version_limit,
            args.workers,
            pinned_builder=args.pinned_builder,
            require_evidence=not args.skip_evidence,
            previous=json.loads(args.previous_inventory.read_text())
            if args.previous_inventory
            else None,
        )
    except (
        TypeError,
        ValueError,
        KeyError,
        OSError,
        subprocess.CalledProcessError,
    ) as exc:
        parser.exit(1, f"collection error: {exc}\n")


if __name__ == "__main__":
    main()
