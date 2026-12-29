# Release artifacts

## Download the disconnected build bundle

Run the following in an empty directory on Linux to download all 25 parts and the checksum for [this release](https://github.com/dana-team/capp-tools/releases/tag/disconnected-build-paketobuildpacks-builder-jammy-full-d50aa1137955-sha256-b480cfb7f7f1-d21294b64ff4bce0a3e4ddbaf75df86ca33468eeb40f98afe6a91b64ea831e88-52285691136-1):

```sh
base='https://github.com/dana-team/capp-tools/releases/download/disconnected-build-paketobuildpacks-builder-jammy-full-d50aa1137955-sha256-b480cfb7f7f1-d21294b64ff4bce0a3e4ddbaf75df86ca33468eeb40f98afe6a91b64ea831e88-52285691136-1'

for i in $(seq -f '%03g' 0 24); do
  wget -c "$base/bundle.zip.part-$i" || break
done
wget -c "$base/bundle.zip.sha256"
```

The downloads require about 24.3 GiB of free space. Reassembling them requires roughly another 24.3 GiB; use the commands below to verify the ZIP before extracting it. This command targets the linked release; other releases may have different part counts.

The independently published [disconnected build releases](https://github.com/dana-team/capp-tools/releases?q=disconnected-build-) contain public bundle parts for each builder. Choose the release compatible with your environment; its tag identifies the builder repository and digest prefix. Download every `bundle.zip.part-*` asset and `bundle.zip.sha256` into the same directory, then reassemble and verify the ZIP:

```sh
cat bundle.zip.part-* > bundle.zip
sha256sum -c bundle.zip.sha256  # macOS: shasum -a 256 -c bundle.zip.sha256
```

The inventory inside the ZIP records the full digest and the pinned compatible set. Each publication uses a separate release so its parts cannot be mixed with a later upload.

After downloading, run `python3 disconnected-build/publish_disconnected_bundle.py path/to/bundle.zip` from this repository to check the package checksums and confirm it is marked complete. For a version-limited release, add `--allow-partial` to verify its checksums and partial status. The inventory is authoritative for artifact identities and destinations. A runtime entry's `archive` names its ZIP payload (for example, `runtime/example.tar.gz`); its `destination` gives the full runtime mirror object path. Upload using that full path, including the original host and path expected by the buildpack.

To publish, run the **Publish disconnected build bundle** workflow manually. It uses `disconnected-build/disconnected-selection.json` for the Buildah strategy and resolves the builder, run image, and runtimes automatically. The builder defaults to `paketobuildpacks/builder-jammy-full:latest`. The optional `runtime_version_limit` input limits versions per runtime dependency; leave it blank to include all versions. Limited bundles are marked partial and omit other runtime versions. The workflow verifies collected payloads and checksums but does not test offline compatibility. The release tag includes the inventory identity, so a changed inventory produces a separate release.

The **Validate disconnected build bundle** workflow runs on pull requests, collects the latest two versions per runtime dependency, and uploads the verified inventory as a seven-day Actions artifact. Once the workflow exists on the default branch, run it manually to select a different positive runtime version limit and upload the partial ZIP. The builder, run, and strategy images are still included. Optionally set `DISCONNECTED_BUILDER`; otherwise the workflow uses the default builder. Neither run tests offline compatibility.

The workflows cache up to 3 GiB of runtime downloads and verify each cached file against its upstream checksum; GitHub cache scope controls which runs can restore them. Collection or upload failures leave any existing releases unchanged and fail the workflow run. An interrupted publication can leave a draft release, which can be deleted.
