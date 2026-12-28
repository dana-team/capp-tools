"""Collect a pinned disconnected build bundle independently of tool releases."""

import argparse
import concurrent.futures
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

import disconnected_build_inventory as inventory
import publish_disconnected_bundle as publication

_README_NAME = "README.md"
_INVENTORY_NAME = inventory._INVENTORY_NAME
_BUNDLE_METADATA_NAMES = (_README_NAME, _INVENTORY_NAME)
_CACHE_LIMIT = 3 * 1024**3
_CACHE_LOCK = threading.Lock()

_README = """# Disconnected build bundle

After extracting this ZIP, verify its contents from the extracted directory:

```sh
sha256sum -c SHA256SUMS
```

- `images/` contains the builder, run, and selected build infrastructure image
  archives. Load them and import them into the internal registry.
- `runtime/` contains runtime and buildpack dependency archives. Upload each
  archive to the S3 runtime bucket using its full mirror object path, including
  the original host and path, so the pinned buildpacks can locate it.

Use `release-inventory.json` as the authority for artifact identities,
checksums, archive paths, and exact registry and runtime mirror destinations.
The platform must configure its build strategies and mirrors to use those
internal destinations.
"""


def _artifacts(data):
    return [item for _, item in inventory.artifact_jobs(data)]


def _open_artifact(kind, source):
    try:
        return urllib.request.urlopen(source)
    except urllib.error.HTTPError as exc:
        url = urllib.parse.urlsplit(source)
        if not (
            kind == "runtime"
            and exc.code == 404
            and url.scheme == "https"
            and url.netloc == "downloads.apache.org"
        ):
            raise
        exc.close()
        fallback = urllib.parse.urlunsplit(
            ("https", "archive.apache.org", "/dist" + url.path, url.query, "")
        )
        print("Retrying from Apache archive", file=sys.stderr, flush=True)
        return urllib.request.urlopen(fallback)


def _download(root, engine, kind, artifact, runtime_cache=None):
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
        else:
            cache_entry = None
            if kind == "runtime" and runtime_cache is not None:
                cache_entry = runtime_cache / hashlib.sha256(
                    artifact["upstream_checksum"].encode()
                ).hexdigest()
            cache_hit = False
            if cache_entry is not None and cache_entry.is_file():
                try:
                    shutil.copyfile(cache_entry, temporary)
                    inventory.verify_runtime_checksum(temporary, artifact)
                    cache_hit = True
                    print(
                        f"Runtime cache hit: {artifact['archive']}",
                        file=sys.stderr,
                        flush=True,
                    )
                except (OSError, ValueError):
                    temporary.unlink(missing_ok=True)
            if not cache_hit:
                with (
                    _open_artifact(kind, artifact["source"]) as response,
                    temporary.open("wb") as target,
                ):
                    while chunk := response.read(1024 * 1024):
                        target.write(chunk)
            if kind == "runtime":
                inventory.verify_runtime_checksum(temporary, artifact)
                if cache_entry is not None and not cache_hit:
                    try:
                        with _CACHE_LOCK:
                            runtime_cache.mkdir(parents=True, exist_ok=True)
                            cache_entry.unlink(missing_ok=True)
                            cache_size = sum(
                                p.stat().st_size for p in runtime_cache.iterdir()
                                if p.is_file()
                            )
                            if cache_size + temporary.stat().st_size <= _CACHE_LIMIT:
                                with tempfile.NamedTemporaryFile(
                                    dir=runtime_cache, delete=False
                                ) as cache_file:
                                    cache_temp = Path(cache_file.name)
                                try:
                                    shutil.copyfile(temporary, cache_temp)
                                    os.replace(cache_temp, cache_entry)
                                finally:
                                    cache_temp.unlink(missing_ok=True)
                    except OSError as exc:
                        print(
                            f"Runtime cache unavailable: {exc}",
                            file=sys.stderr,
                            flush=True,
                        )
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
    runtime_cache=None,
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
                pool.submit(_download, root, engine, kind, item, runtime_cache)
                if runtime_cache is not None
                else pool.submit(_download, root, engine, kind, item)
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
        checksums = {name: item["sha256"] for name, item in by_path.items()}
        checksums.update({
            name: inventory.file_hash(root / name, "sha256")
            for name in _BUNDLE_METADATA_NAMES
        })
        (root / "SHA256SUMS").write_text(
            "".join(f"{checksums[name]}  {name}\n" for name in names)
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
            if publication.verify_bundle_contents(bundle) != data:
                raise ValueError("bundle inventory does not match collected inventory")
        os.replace(temporary_zip, output)
        print(f"Bundle ready: {output}", file=sys.stderr, flush=True)
        return data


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
    parser.add_argument(
        "--release-metadata",
        action="store_true",
        help="print release tag and inventory identity",
    )
    parser.add_argument(
        "--allow-partial-release", action="store_true",
        help="allow release metadata for a version-limited inventory",
    )
    parser.add_argument(
        "--runtime-cache", type=Path, help="directory for verified runtime downloads"
    )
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
        if (args.release_metadata and args.runtime_version_limit is not None
                and not args.allow_partial_release):
            parser.error("release metadata requires a full inventory")
        data = collect(
            json.loads(args.selection.read_text()),
            json.loads(args.evidence.read_text()) if args.evidence else [],
            args.output,
            args.builder,
            args.engine,
            args.runtime_version_limit,
            args.workers,
            pinned_builder=args.pinned_builder,
            require_evidence=not args.skip_evidence,
            runtime_cache=args.runtime_cache,
            previous=json.loads(args.previous_inventory.read_text())
            if args.previous_inventory
            else None,
        )
        if args.release_metadata:
            full = (args.runtime_version_limit is None and data.get("complete") is True
                    and data.get("runtime_version_limit") is None)
            partial = (args.allow_partial_release and data.get("complete") is False
                       and args.runtime_version_limit is not None
                       and data.get("runtime_version_limit") == args.runtime_version_limit)
            if not (full or partial):
                raise ValueError("release metadata requires a complete inventory")
            builder = next(
                image for image in data["images"] if image["role"] == "builder"
            )
            identity = inventory.inventory_identity(data)
            print(
                f"tag={publication.release_tag(builder['pinned'], identity)}\n"
                f"identity={identity}"
            )
    except (
        TypeError,
        ValueError,
        KeyError,
        OSError,
        zipfile.BadZipFile,
        subprocess.CalledProcessError,
    ) as exc:
        parser.exit(1, f"collection error: {exc}\n")


if __name__ == "__main__":
    main()
