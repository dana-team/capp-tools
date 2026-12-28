"""Build and validate an inventory for a pinned disconnected build release."""

import argparse
import gzip
import hashlib
import io
import json
import re
import subprocess
import sys
import tarfile
import tomllib
from pathlib import Path, PurePosixPath
from urllib.parse import parse_qs, unquote, urlsplit

DEFAULT_BUILDER = "paketobuildpacks/builder-jammy-full:latest"
_INVENTORY_NAME = "release-inventory.json"
_BUILDER_ARCHIVE = "images/builder.tar"
_RUN_ARCHIVE = "images/run.tar"
_PLATFORM_OS = "linux"
_PLATFORM_ARCH = "amd64"
_PLATFORM = f"{_PLATFORM_OS}/{_PLATFORM_ARCH}"
ROOTS = {
    "python": "python",
    "go": "go",
    "javascript": "nodejs",
    "csharp": "dotnet-core",
    "java": "java",
}
DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")


def _run(*args):
    return subprocess.run(args, check=True, stdout=subprocess.PIPE).stdout


def _inspect(engine, reference):
    return json.loads(_run(engine, "image", "inspect", reference))[0]


def _inspect_platform(engine, reference):
    details = _inspect(engine, reference)
    if (
        details.get("Os") != _PLATFORM_OS
        or details.get("Architecture") != _PLATFORM_ARCH
    ):
        raise ValueError(f"{reference}: image is not Linux AMD64")
    return details


def _repository(reference):
    name = reference.split("@", 1)[0]
    if ":" in name.rsplit("/", 1)[-1]:
        name = name.rsplit(":", 1)[0]
    for prefix in ("docker.io/", "index.docker.io/"):
        if name.startswith(prefix):
            name = name[len(prefix) :]
            break
    return name


def _pin(engine, reference):
    print(f"Pulling image: {reference}", file=sys.stderr, flush=True)
    _run(engine, "pull", "--platform", _PLATFORM, reference)
    details = _inspect_platform(engine, reference)
    repository = _repository(reference)
    candidates = details.get("RepoDigests") or []
    matches = [x for x in candidates if _repository(x) == repository]
    if len(matches) != 1 or not DIGEST.fullmatch(matches[0].rsplit("@", 1)[-1]):
        raise ValueError(f"{reference}: cannot resolve an immutable image digest")
    if (
        "@" in reference
        and reference.rsplit("@", 1)[-1] != matches[0].rsplit("@", 1)[-1]
    ):
        raise ValueError(
            f"{reference}: resolved digest does not match requested digest"
        )
    print(f"Image ready: {matches[0]}", file=sys.stderr, flush=True)
    return matches[0]


def _builder_metadata(engine, pinned):
    details = _inspect(engine, pinned)
    labels = details["Config"]["Labels"]
    if labels.get(
        "io.buildpacks.stack.id"
    ) != "io.buildpacks.stacks.jammy" or "jammy-full" not in labels.get(
        "org.opencontainers.image.source", ""
    ):
        raise ValueError("builder must be a Jammy Full image")
    builder = json.loads(labels["io.buildpacks.builder.metadata"])
    order = json.loads(labels["io.buildpacks.buildpack.order"])
    archive = _run(
        engine,
        "run",
        "--rm",
        "--entrypoint",
        "/bin/sh",
        pinned,
        "-c",
        "cd /cnb/buildpacks && find . -name buildpack.toml -print | tar -c -T -",
    )
    buildpacks = {}
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        for member in tar:
            if member.isfile() and member.name.endswith("/buildpack.toml"):
                data = tomllib.loads(tar.extractfile(member).read().decode())
                bp = data["buildpack"]
                buildpacks[(bp["id"], bp["version"])] = data
    return builder, order, buildpacks


def _version_key(version):
    match = re.fullmatch(
        r"(\d+(?:\.\d+)*)(?:[-.]?(alpha|beta|rc|a|b)(?:[.-]?(\d+))?)?(?:\+([0-9A-Za-z.-]+))?",
        version,
        re.IGNORECASE,
    )
    if not match:
        raise ValueError(f"unsupported runtime version for ordering: {version}")
    numbers = tuple(int(part) for part in match.group(1).split("."))
    numbers = numbers + (0,) * (8 - len(numbers))
    stage = (match.group(2) or "").lower()
    rank = {"alpha": 0, "a": 0, "beta": 1, "b": 1, "rc": 2, "": 3}[stage]
    build = tuple(
        (0, int(part)) if part.isdigit() else (1, part.lower())
        for part in re.findall(r"[0-9]+|[A-Za-z]+", match.group(4) or "")
    )
    return numbers, rank, int(match.group(3) or 0), build, version


def _runtime_inventory(order, buildpacks, version_limit=None):
    if version_limit is not None and (
        type(version_limit) is not int or version_limit < 1
    ):
        raise ValueError("runtime version limit must be a positive integer")
    result = {language: [] for language in ROOTS}
    root_items = [item for entry in order for item in entry.get("group", [])]
    for language, root in ROOTS.items():
        if not any(item["id"] == f"paketo-buildpacks/{root}" for item in root_items):
            raise ValueError(f"builder does not advertise the {language} buildpack")
    for language, root in ROOTS.items():
        selected_roots = {f"paketo-buildpacks/{root}"}
        if language == "java":
            selected_roots.add("paketo-buildpacks/java-native-image")
        roots = [item for item in root_items if item["id"] in selected_roots]
        seen = set()

        def visit(item):
            key = (item["id"], item["version"])
            if key in seen:
                return
            seen.add(key)
            try:
                data = buildpacks[key]
            except KeyError as exc:
                raise ValueError(f"missing pinned buildpack {key}") from exc
            for dep in data.get("metadata", {}).get("dependencies", []):
                qualifiers = parse_qs(urlsplit(dep.get("purl", "")).query)
                if (
                    dep.get("os", _PLATFORM_OS) != _PLATFORM_OS
                    or dep.get("arch", _PLATFORM_ARCH) != _PLATFORM_ARCH
                    or any(
                        value != _PLATFORM_ARCH for value in qualifiers.get("arch", [])
                    )
                ):
                    continue
                url = dep.get("uri", "")
                parsed = urlsplit(url)
                if (
                    parsed.scheme != "https"
                    or not parsed.netloc
                    or not parsed.path
                    or parsed.query
                    or parsed.fragment
                ):
                    raise ValueError(f"unsupported runtime URL: {url}")
                basename = PurePosixPath(unquote(parsed.path)).name
                if not basename or basename in (".", ".."):
                    raise ValueError(f"invalid runtime URL: {url}")
                checksum = dep.get("checksum") or dep.get("sha256", "")
                if re.fullmatch(r"[0-9a-f]{64}", checksum):
                    checksum = "sha256:" + checksum
                algorithm, _, value = checksum.partition(":")
                if algorithm not in ("sha256", "sha512") or not re.fullmatch(
                    r"[0-9a-f]{" + str(hashlib.new(algorithm).digest_size * 2) + r"}",
                    value,
                ):
                    raise ValueError(f"{url}: missing or invalid upstream checksum")
                identity = hashlib.sha256(url.encode()).hexdigest()[:16]
                result[language].append(
                    {
                        "buildpack": key[0],
                        "buildpack_version": key[1],
                        "dependency": dep["id"],
                        "version": dep["version"],
                        "source": url,
                        "upstream_checksum": checksum,
                        "archive": f"runtime/{identity}/{basename}",
                        "destination": parsed.netloc + parsed.path,
                        "sha256": value if algorithm == "sha256" else None,
                    }
                )
            for entry in data.get("order", []):
                for child in entry.get("group", []):
                    visit(child)

        for item in roots:
            visit(item)
        if not result[language]:
            raise ValueError(f"no Linux AMD64 {language} runtimes found")
        if version_limit is not None:
            versions = {}
            for artifact in result[language]:
                versions.setdefault(artifact["dependency"], set()).add(
                    artifact["version"]
                )
            selected = {
                dependency: set(
                    sorted(values, key=_version_key, reverse=True)[:version_limit]
                )
                for dependency, values in versions.items()
            }
            result[language] = [
                artifact
                for artifact in result[language]
                if artifact["version"] in selected[artifact["dependency"]]
            ]
        result[language].sort(
            key=lambda x: (
                x["buildpack"],
                x["buildpack_version"],
                x["dependency"],
                x["version"],
                x["source"],
            )
        )
    return result


def file_hash(path, algorithm):
    digest = hashlib.new(algorithm)
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_runtime_checksum(path, artifact):
    algorithm, checksum = artifact["upstream_checksum"].split(":", 1)
    if file_hash(path, algorithm) != checksum:
        raise ValueError(f"runtime checksum mismatch: {artifact['source']}")


def _manifest_contains_config(archive, image_id, config_id):
    pending = [image_id]
    visited = set()
    while pending:
        digest = pending.pop()
        if digest in visited or not DIGEST.fullmatch(digest):
            continue
        visited.add(digest)
        try:
            content = archive.extractfile("blobs/sha256/" + digest[7:]).read()
            if "sha256:" + hashlib.sha256(content).hexdigest() != digest:
                continue
            manifest = json.loads(content)
            if manifest.get("config", {}).get("digest") == config_id:
                return True
            for descriptor in manifest.get("manifests", []):
                platform = descriptor.get("platform", {})
                if platform and (
                    platform.get("os") != _PLATFORM_OS
                    or platform.get("architecture") != _PLATFORM_ARCH
                ):
                    continue
                pending.append(descriptor.get("digest", ""))
        except (KeyError, AttributeError, TypeError, json.JSONDecodeError):
            continue
    return False


def validate_image_archive(path, engine, image):
    details = _inspect_platform(engine, image["pinned"])
    try:
        with tarfile.open(path) as archive:
            manifest = json.load(archive.extractfile("manifest.json"))
            if len(manifest) != 1:
                raise ValueError("expected exactly one image")
            entry = manifest[0]
            tags = entry.get("RepoTags") or []
            source = image["source"].split("@", 1)[0]
            source_tag = (
                source.rsplit(":", 1)[-1] if ":" in source.rsplit("/", 1)[-1] else None
            )
            if source_tag is None and "@" not in image["source"]:
                source_tag = "latest"
            if not isinstance(tags, list) or not any(
                isinstance(tag, str)
                and "@" not in tag
                and re.fullmatch(
                    r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", tag.rsplit(":", 1)[-1]
                )
                and ":" in tag.rsplit("/", 1)[-1]
                and _repository(tag) == _repository(image["pinned"])
                and (source_tag is None or tag.rsplit(":", 1)[-1] == source_tag)
                for tag in tags
            ):
                raise ValueError(
                    "image archive lacks a usable reference for pinned repository"
                )
            config_bytes = archive.extractfile(entry["Config"]).read()
            config = json.loads(config_bytes)
            config_id = "sha256:" + hashlib.sha256(config_bytes).hexdigest()
            image_id = details.get("Id", "")
            if config_id != image_id and not _manifest_contains_config(
                archive, image_id, config_id
            ):
                raise ValueError("image config does not match pinned image")
            if (
                config.get("os") != _PLATFORM_OS
                or config.get("architecture") != _PLATFORM_ARCH
            ):
                raise ValueError("image archive is not Linux AMD64")
            diff_ids = config["rootfs"]["diff_ids"]
            if len(entry["Layers"]) != len(diff_ids):
                raise ValueError("image layer count does not match config")
            for name, expected in zip(entry["Layers"], diff_ids):
                digest = hashlib.sha256()
                with archive.extractfile(name) as layer:
                    magic = layer.read(2)
                    layer.seek(0)
                    stream = gzip.GzipFile(fileobj=layer) if magic == b"\x1f\x8b" else layer
                    with stream:
                        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                            digest.update(chunk)
                if "sha256:" + digest.hexdigest() != expected:
                    raise ValueError("image layer does not match config")
    except (
        tarfile.TarError,
        KeyError,
        TypeError,
        IndexError,
        OSError,
        EOFError,
        json.JSONDecodeError,
    ) as exc:
        raise ValueError(f"invalid image archive: {path}") from exc


def _payload(root, path):
    rel = PurePosixPath(path)
    if rel.is_absolute() or ".." in rel.parts or not rel.parts:
        raise ValueError(f"invalid archive path: {path}")
    base = root.resolve()
    resolved = (base / path).resolve()
    if not resolved.is_relative_to(base) or not resolved.is_file():
        raise ValueError(f"missing artifact: {path}")
    return resolved


def artifact_jobs(inventory):
    """Yield each inventory artifact with its kind."""
    yield from (("image", item) for item in inventory["images"])
    yield from (("operator", item) for item in inventory["operator_artifacts"])
    for entries in inventory["runtimes"].values():
        yield from (("runtime", item) for item in entries)


def inventory_identity(inventory):
    content = {
        k: inventory[k]
        for k in ("platform", "images", "operator_artifacts", "runtimes")
    }
    if "runtime_version_limit" in inventory:
        content["runtime_version_limit"] = inventory["runtime_version_limit"]
    return hashlib.sha256(
        json.dumps(content, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


_inventory_identity = inventory_identity


def generate(
    engine,
    builder_ref,
    selection,
    version_limit=None,
    *,
    pinned_builder=None,
    previous=None,
):
    if version_limit is not None and (
        type(version_limit) is not int or version_limit < 1
    ):
        raise ValueError("runtime version limit must be a positive integer")
    if pinned_builder is not None and _repository(pinned_builder) != _repository(
        builder_ref
    ):
        raise ValueError("resolved builder repository differs from requested builder")
    pinned = _pin(engine, pinned_builder or builder_ref)
    previous_images = {}
    if previous is not None:
        for image in previous["images"]:
            key = (image["role"], image["archive"])
            if key in previous_images:
                raise ValueError("duplicate image in previous inventory")
            previous_images[key] = image
        old_builder = previous_images[("builder", _BUILDER_ARCHIVE)]
        if old_builder["pinned"] != pinned:
            raise ValueError("previous inventory has a different builder digest")
        builder_ref = old_builder["source"]

    def pin_image(role, archive, source):
        if previous is None:
            return _pin(engine, source)
        old = previous_images[(role, archive)]
        if old["source"] != source:
            raise ValueError(f"image source changed for {role}: {source}")
        return _pin(engine, old["pinned"])

    metadata, order, buildpacks = _builder_metadata(engine, pinned)
    run_ref = metadata["stack"]["runImage"]["image"]
    if "run-jammy-full" not in run_ref:
        raise ValueError("builder does not declare a Jammy Full run image")
    images = []
    for image in selection["images"]:
        if image.get("role") in {"builds-operator", "image-builder-operator", "helper"}:
            continue
        image = dict(image)
        image["pinned"] = pin_image(image["role"], image["archive"], image["source"])
        images.append(image)
    images.extend(
        [
            {
                "role": "builder",
                "source": builder_ref,
                "pinned": pinned,
                "archive": _BUILDER_ARCHIVE,
                "destination": selection["builder_destination"],
            },
            {
                "role": "run",
                "source": run_ref,
                "pinned": pin_image("run", _RUN_ARCHIVE, run_ref),
                "archive": _RUN_ARCHIVE,
                "destination": selection["run_destination"],
            },
        ]
    )
    return {
        "platform": _PLATFORM,
        "images": images,
        "operator_artifacts": [],
        "runtimes": _runtime_inventory(order, buildpacks, version_limit),
        "runtime_version_limit": version_limit,
        "evidence": [],
        "complete": False,
    }


def validate(inventory, root, engine, *, require_evidence=True):
    inventory["complete"] = False
    if inventory.get("platform") != _PLATFORM:
        raise ValueError("invalid platform")
    images = inventory["images"]
    roles = {image.get("role") for image in images}
    if (
        not {
            "strategy",
            "builder",
            "run",
        }
        <= roles
    ):
        raise ValueError("missing required image roles")
    if (
        sum(image.get("role") == "builder" for image in images) != 1
        or sum(image.get("role") == "run" for image in images) != 1
    ):
        raise ValueError("expected one builder and one run image")
    paths = set()
    destinations = {}
    for image in images:
        if (
            not image.get("source")
            or not image.get("destination")
            or not DIGEST.fullmatch(image.get("pinned", "").rsplit("@", 1)[-1])
            or "@" not in image["pinned"]
        ):
            raise ValueError("image is missing its identity or destination")
        if _repository(image["source"]) != _repository(image["pinned"]):
            raise ValueError("pinned image repository does not match its source")
        destination = image["destination"]
        if destination in destinations and destinations[destination] != image["pinned"]:
            raise ValueError(f"conflicting image destination: {destination}")
        destinations[destination] = image["pinned"]
        if (
            "@" in image["source"]
            and image["source"].rsplit("@", 1)[-1] != image["pinned"].rsplit("@", 1)[-1]
        ):
            raise ValueError("pinned image digest does not match its source")
        path = _payload(root, image["archive"])
        if (
            not re.fullmatch(r"[0-9a-f]{64}", image.get("sha256") or "")
            or file_hash(path, "sha256") != image["sha256"]
        ):
            raise ValueError(f"image archive checksum mismatch: {image['source']}")
        validate_image_archive(path, engine, image)
        if image["archive"] in paths:
            raise ValueError("duplicate archive path")
        paths.add(image["archive"])
    builder = next(image for image in images if image["role"] == "builder")
    metadata, order, buildpacks = _builder_metadata(engine, builder["pinned"])
    version_limit = inventory.get("runtime_version_limit")
    expected = _runtime_inventory(order, buildpacks, version_limit)
    runtimes = inventory["runtimes"]
    for language, entries in expected.items():
        actual = runtimes.get(language, [])
        if len(actual) != len(entries):
            raise ValueError("runtime inventory does not match pinned builder metadata")
        for recorded, discovered in zip(actual, entries):
            if {k: v for k, v in recorded.items() if k != "sha256"} != {
                k: v for k, v in discovered.items() if k != "sha256"
            }:
                raise ValueError(
                    "runtime inventory does not match pinned builder metadata"
                )
    if set(runtimes) != set(expected):
        raise ValueError("runtime inventory does not match pinned builder metadata")
    run = next(image for image in images if image["role"] == "run")
    if run["source"] != metadata["stack"]["runImage"]["image"]:
        raise ValueError("run image does not match the pinned builder")
    operator_destinations = {}
    for artifact in inventory["operator_artifacts"]:
        if not all(
            artifact.get(k)
            for k in ("source", "version", "destination", "sha256", "archive")
        ):
            raise ValueError("incomplete operator installation artifact")
        if (
            not re.fullmatch(r"[0-9a-f]{64}", artifact["sha256"])
            or file_hash(_payload(root, artifact["archive"]), "sha256")
            != artifact["sha256"]
        ):
            raise ValueError(
                f"operator artifact checksum mismatch: {artifact['source']}"
            )
        destination = artifact["destination"]
        if (
            destination in operator_destinations
            and operator_destinations[destination] != artifact["sha256"]
        ):
            raise ValueError(
                f"conflicting operator artifact destination: {destination}"
            )
        operator_destinations[destination] = artifact["sha256"]
    cases = {("buildfile", "", "", "", "", "", "")}
    for language, entries in runtimes.items():
        for artifact in entries:
            path = _payload(root, artifact["archive"])
            verify_runtime_checksum(path, artifact)
            if (
                not re.fullmatch(r"[0-9a-f]{64}", artifact.get("sha256") or "")
                or file_hash(path, "sha256") != artifact["sha256"]
            ):
                raise ValueError(f"runtime SHA-256 mismatch: {artifact['source']}")
            cases.add(
                (
                    "buildpack",
                    language,
                    artifact["version"],
                    artifact["buildpack"],
                    artifact["buildpack_version"],
                    artifact["dependency"],
                    artifact["source"],
                )
            )
    identity = inventory_identity(inventory)
    passed = {
        (
            e.get("mode"),
            e.get("language", ""),
            e.get("version", ""),
            e.get("buildpack", ""),
            e.get("buildpack_version", ""),
            e.get("dependency", ""),
            e.get("runtime_source", ""),
        )
        for e in inventory.get("evidence", [])
        if e.get("result") == "passed"
        and e.get("environment")
        and e.get("reference")
        and e.get("external_network") is False
        and e.get("inventory") == identity
    }
    if require_evidence and not cases <= passed:
        raise ValueError("missing passing disconnected compatibility evidence")
    inventory["complete"] = version_limit is None
    return inventory


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            "Selection JSON contains builder_destination, run_destination, images "
            "(role, source, archive, destination). Required image "
            "role is strategy. "
            "After materializing payloads, run prepare to calculate SHA-256 and "
            "print the set identity. Add evidence with inventory set to that identity, "
            "mode, language, version, buildpack, buildpack_version, dependency, "
            "runtime_source, result, "
            "environment, external_network=false "
            "and reference, then run validate."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)
    collect = sub.add_parser("generate")
    collect.add_argument("--builder", default=DEFAULT_BUILDER)
    collect.add_argument(
        "--runtime-version-limit",
        type=int,
        help="select the latest N versions per runtime for a partial test inventory",
    )
    collect.add_argument("--engine", choices=("docker", "podman"), default="docker")
    collect.add_argument("--selection", type=Path, required=True)
    collect.add_argument("--output", type=Path, required=True)
    prepare = sub.add_parser("prepare")
    prepare.add_argument("--root", type=Path, required=True)
    prepare.add_argument("inventory", type=Path)
    check = sub.add_parser("validate")
    check.add_argument("--engine", choices=("docker", "podman"), default="docker")
    check.add_argument("--root", type=Path, required=True)
    check.add_argument("inventory", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "generate":
            result = generate(
                args.engine,
                args.builder,
                json.loads(args.selection.read_text()),
                args.runtime_version_limit,
            )
            args.output.write_text(json.dumps(result, indent=2) + "\n")
        elif args.command == "prepare":
            result = json.loads(args.inventory.read_text())
            result["complete"] = False
            args.inventory.write_text(json.dumps(result, indent=2) + "\n")
            for image in result["images"]:
                image["sha256"] = file_hash(
                    _payload(args.root, image["archive"]), "sha256"
                )
            for entries in result["runtimes"].values():
                for artifact in entries:
                    path = _payload(args.root, artifact["archive"])
                    verify_runtime_checksum(path, artifact)
                    artifact["sha256"] = file_hash(path, "sha256")
            args.inventory.write_text(json.dumps(result, indent=2) + "\n")
            print(inventory_identity(result))
        else:
            result = json.loads(args.inventory.read_text())
            result["complete"] = False
            args.inventory.write_text(json.dumps(result, indent=2) + "\n")
            validate(result, args.root, args.engine)
            args.inventory.write_text(json.dumps(result, indent=2) + "\n")
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"inventory error: {exc}\n")


if __name__ == "__main__":
    main()
