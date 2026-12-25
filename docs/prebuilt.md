# Native tools

Both setup scripts verify or download the tools of the new version in the checkout's virtual environment before pip replaces the installed one, so a failed download leaves the working version in place. They run `python -I -m studioworkflow.prebuilt` again after the upgrade and before initializing the workspace, which reuses the same files. The installer never invokes Cargo. Set `STUDIOWORKFLOW_SKIP_BINARIES=1` to skip this step for plugin-only setup. The [manual setup guide](setup.md) covers the plugin and workspace.

| Package target | 1.8.5 setup |
| --- | --- |
| `windows-x64` | [1.8.5](release-1.8.5.md). Require matching SHA-256 pins for the ZIP and all four executables. |
| `macos-arm64` | 1.8.5, experimental: built and signed on another system, and checked without running it on a Mac. Setup starts each tool once and goes on without them if macOS refuses. [Build it on a Mac](mac.md#native-tools) |
| `macos-x64` | Experimental Intel qualification only. Needs an Intel build and native testing |
| `linux-x64` | 1.8.5. Needs glibc 2.28 or newer. [Build it on any system](#build-for-linux) |

The target follows the Python interpreter's reported architecture. Use native arm64 Python on Apple Silicon. An x86_64 interpreter under translation can select the Intel target. For 1.8.5 on Windows x64, native setup stops if neither a matching release pin nor a trusted local manifest is available. Use a [reviewed manifest](#qualify-a-local-archive) and local ZIP until a published pin is available. The same rule applies to every later version. Both channels reject older registered Windows ZIPs, known older Play and Team Create executables, and all four executables from 1.6.0. On macOS, setup without a pin or supplied archive warns and continues with the plugin. A supplied archive that cannot be verified stops setup. A release for another version or architecture is never substituted.

Except on Windows, setup starts each installed tool once, with no request. If the system refuses one, it writes `does-not-start.txt` beside them, prints the reason and goes on without the package. The next setup tries again. A macOS package is announced as experimental until someone confirms it on a Mac.

## Install or repair

For a configured MCP session, [inspect the active executables and repair native tools](mcp.md#binary-diagnostics-and-repair) without refreshing the Studio plugin. Keep the previous environment intact. Use the manual procedure below to verify an archive independently.

Use the setup interpreter from the checkout. With no arguments the installer verifies an existing installation or downloads the matching GitHub release when available. Supply a ZIP as the first argument for an offline installation. For the setup scripts, set `STUDIOWORKFLOW_PREBUILT_ZIP` to an absolute file path instead.

```powershell
.\.venv\Scripts\python.exe -m studioworkflow.prebuilt "$HOME\Downloads\StudioWorkflow-windows-x64.zip"
```

Network downloads have a five-minute budget starting before the connection opens. The installer checks elapsed time before and after each read, including the final empty read, and after closing the response. Reads request up to 1 MiB and use `read1` for short reads when available. The 60-second socket inactivity timeout still applies. A blocked system call, redirect or read can delay detection until control returns to Python. The installer discards a late download even if all ZIP bytes arrived. Retry or supply a matching local ZIP. Local copies and extraction have no network deadline.

An install stages the archive and files on the same volume, then renames the completed folder into `<venv>/studioworkflow-bin/<target>/<ZIP SHA-256>/`. Rerun setup when upgrading from an older Windows installation. Each version has its own folder, so files in use by the old one are never replaced and going back needs no download. If an antivirus holds the new files, the installer retries for a few seconds, then stops without changing anything. The old directory without a target or checksum receipt stays untouched. Close the tools and move a damaged installation out of the way before retrying. Restart MCP after changing the installation or its environment.

The installer limits downloads and local archives to 128 MiB and 256 entries, with 512 MiB total uncompressed and 256 MiB per tool. Put each tool at the ZIP root exactly once, stored or deflated. Use regular, unencrypted files. Include third-party notices in the release. Only the four named tools are extracted, plus `sw_core` when the manifest lists it. Header checks expect AMD64 PE32+ executables on Windows thin 64-bit Mach-O executables of the selected architecture on macOS, or x86-64 ELF executables on Linux. Setup sets Mac and Linux tools to mode `0755` and checks execute access. Keep platform security controls enabled.

The legacy Windows v1.1.0 pin covers only the ZIP. An installer that supports that pin and the target-specific layout derives `checksums.json` from the verified archive. Protect the venv as trusted application code. Replacing both the receipt and a tool would defeat this legacy corruption check. The v1.2.0, v1.3.0, v1.4.0, v1.5.0 and v1.6.0 Windows manifests pin the ZIP and each of the four tools independently. Setup checks all four on reuse. Status probes may reuse up to eight file hashes by filesystem identity, size and timestamps. Binary selection for execution rehashes the requested tool.

## Optional Rust bridge

`sw_core` is an experimental replacement for the Python bridge process. A package may include it as a fifth executable. The manifest decides: when it lists `sw_core`, a ZIP without it, or with other bytes, installs nothing. When it does not, the package is complete and the Python bridge runs as before. Setup never builds it.

## Select a local executable

[Explicit binary overrides](mcp.md#binaries) take precedence. Each nonempty value of `STUDIOWORKFLOW_TC`, `STUDIOWORKFLOW_PLAY_TEST`, `STUDIOWORKFLOW_RBX_QUERY`, `STUDIOWORKFLOW_LUAU_CHECK` or `STUDIOWORKFLOW_CORE` must be an absolute path on the machine running the CLI or MCP server. A relative value stops lookup for that tool before any fallback. StudioWorkflow does not expand `~` or environment variables in the value.

To migrate, replace a bare filename or relative path with the full path to a trusted executable, such as `C:\Local Tools\play_test.exe` on Windows or `/opt/Local Tools/play_test` on macOS. On Windows, `C:play_test.exe` is relative to the drive's current directory. Verify the file and its execute permissions separately. To restore automatic discovery, unset the variable or leave it empty. Restart the MCP client after changing its environment.

After the explicit override, both MCP `play_test` and CLI `play-test` check for a [workspace-specific Play binary](mcp.md#workspace-specific-play-binary). Verify both kinds of external selection independently. They take precedence over the venv package. At package lookup, setting either `STUDIOWORKFLOW_PREBUILT_MANIFEST` or `STUDIOWORKFLOW_PREBUILT_MANIFEST_SHA256` requires the setup venv, both settings and a verified local installation. An invalid selection or a missing local manifest installation stops discovery before builds and PATH. Unset both variables to return to the built-in pins. Empty values count as unset. `STUDIOWORKFLOW_PREBUILT_ZIP` affects installation only.

A verified installation for the active package version and host target takes precedence over local builds, even if a build is newer. A failed integrity check stops lookup. With no explicit manifest and no matching installation, lookup checks the newest local release build, then absolute PATH directories in order. Use an absolute `CARGO_TARGET_DIR` when sharing builds. Relative target directories resolve against the repository used for discovery.

## Build for Linux

`tc/linux/build.py` builds the five Linux x64 executables on Windows, macOS or Linux. It needs Rust with the `x86_64-unknown-linux-gnu` target, [cargo-zigbuild](https://github.com/rust-cross/cargo-zigbuild) and [Zig](https://ziglang.org/download/). `tc/` also needs read access to its private engine. Pass `--crate tools --crate core` to build only the public ones.

```sh
python tc/linux/build.py OUTPUT_FOLDER
```

The executables need only glibc 2.28 or newer. They have no sound library to install, because a headless Play never opens a sound device. The Vulkan loader is opened when a Play takes its first picture.

## Prepare one offline candidate

This maintainer step belongs to final validation. Use the checkout with Python 3.11 or newer. The standalone `tests/prepare_prebuilt.py` helper never builds, runs, signs, downloads or publishes tools. It does not change `RELEASES` or configure trust. It has no packaging step in setup, MCP or CI.

**Qualify the build** in an isolated checkout, venv and disposable workspace, one authorized native target at a time. Sign where applicable, then record the revision and SHA-256 of every final tool. Set [all five executable overrides](#select-a-local-executable) to their verified absolute paths in the trial CLI and MCP environments. Restart the trial MCP server and confirm each effective path and SHA-256 before functional checks. Otherwise an installed package for the active Python version can take precedence over the new build. Keep release pins and real installations unchanged throughout both trials.

1. Copy the qualified tools into a private local staging area outside any game, with no concurrent writes. Use the names below at the source root, with `.exe` only on Windows. Add `sw_core` there only when this version ships it. Compare the copies with the recorded hashes and keep Mac tools executable. Use a filesystem that provides file IDs. The helper checks the target headers. Revision, signature and behavior require separate evidence.
2. Review the license and consolidate the required third-party notices into two nonempty UTF-8 text files named `LICENSE` and `THIRD-PARTY-NOTICES.txt`. Inspect the content for private information. Only these explicit files and the named tools enter the ZIP. Other source entries are ignored. Supply absolute local paths without links, reparse points or `..`. Use regular files with a single hard link. The output parent must exist and the output directory must be new.
3. Set `PACKAGE_VERSION` in your shell to the exact version under review. It must match both `pyproject.toml` and the checkout's Python package. From the repository root, choose **one** example and substitute your actual paths.

Windows x64 in PowerShell

```powershell
.\.venv\Scripts\python.exe -I tests\prepare_prebuilt.py --version "$env:PACKAGE_VERSION" --target windows-x64 `
  --source "$HOME\Qualified tools\windows-x64" --reviewed-license "$HOME\Reviewed texts\LICENSE" `
  --reviewed-notices "$HOME\Reviewed texts\THIRD-PARTY-NOTICES.txt" --output "$HOME\Candidates\windows-x64"
```

Apple Silicon in a POSIX shell

```sh
.venv/bin/python -I tests/prepare_prebuilt.py --version "${PACKAGE_VERSION:?version required}" --target macos-arm64 \
  --source "$HOME/Qualified tools/macos-arm64" --reviewed-license "$HOME/Reviewed texts/LICENSE" \
  --reviewed-notices "$HOME/Reviewed texts/THIRD-PARTY-NOTICES.txt" --output "$HOME/Candidates/macos-arm64"
```

For experimental Intel qualification, use `macos-x64`, separate Intel inputs and a new destination. Complete native validation on Intel before claiming support.

The helper streams the members in a fixed order (six, or seven with `sw_core`) with a fixed timestamp, DEFLATE compression, mode `0755` for tools and `0644` for texts. It uses only the root filenames. Preserve the input bytes, including line endings, and record the Python and zlib versions for byte-for-byte reproduction. The installer size limits apply to preparation too.

The helper creates an `INCOMPLETE` directory while preparing the files. It exposes the final ZIP only after writing both external files. Require a successful exit, the three outputs below and no `INCOMPLETE` directory before review. Preserve a failed directory for inspection and choose a new destination to retry.

| Output | Independent review |
| --- | --- |
| `StudioWorkflow-<target>.zip` | Recompute its SHA-256, inspect exactly six entries (seven with `sw_core`) and compare each extracted tool to its qualified bytes and each text to its reviewed copy. |
| `manifest.json` | Check the version, target, final ZIP digest and the digest of each tool, including `sw_core` when it ships. The ZIP digest also covers the two texts. |
| `manifest.sha256` | Compare this record and the printed digest with an independent SHA-256 of the exact manifest bytes. Approve and convey the digest through a trusted channel before qualification. |

Never set the installer's trusted digest directly from the generated sidecar or console. Continue with the matching native installation below, one platform at a time. Packaging alone grants no release authorization.

## Qualify a local archive

**Qualify the installation** in a second disposable venv on the matching host with the candidate Python package and a fresh workspace. Run outside the build checkout. Clear all five executable overrides (including `STUDIOWORKFLOW_CORE`) and `CARGO_TARGET_DIR` in the trial environment. Confirm there is no [workspace-specific Play binary](mcp.md#workspace-specific-play-binary). Keep local builds and PATH copies of these tools out of the trial so a fallback cannot mask a missing installation.

Obtain a reviewed manifest and its SHA-256 through an independent trusted channel. Never take a pin from the ZIP or its download response. The local manifest must be a UTF-8 JSON object of at most 8 KiB with exactly these fields.

| Field | Value |
| --- | --- |
| `version` | Exact Python package version, without a leading `v` |
| `target` | One target from the table above |
| `sha256` | SHA-256 of the final ZIP bytes |
| `files` | Object mapping the exact root filenames to SHA-256 of their uncompressed bytes |

Use 64 lowercase hexadecimal digits per hash. The names are `studioworkflow-tc`, `play_test`, `rbx_query` and `luau_check`, all required, and `sw_core`, optional. Append `.exe` to each Windows name. Duplicate keys and extra manifest fields are rejected. The installer never fetches a local manifest's archive from the network.

For a Mac qualification run, set `TRUSTED_MANIFEST_SHA256` to the independently approved digest and use the second venv. Adapt the two absolute paths to the actual files.

```sh
export STUDIOWORKFLOW_PREBUILT_MANIFEST="$HOME/Release candidates/manifest.json"
export STUDIOWORKFLOW_PREBUILT_MANIFEST_SHA256="${TRUSTED_MANIFEST_SHA256:?trusted digest required}"
.venv/bin/python -m studioworkflow.prebuilt "$HOME/Release candidates/StudioWorkflow-macos-arm64.zip"
```

Keep the manifest available and both manifest variables set for the trial CLI and MCP server. Restart the trial server. Before any smoke test, confirm that all four effective paths are under `<venv>/studioworkflow-bin/<target>/<ZIP SHA-256>/` and that each file's SHA-256 matches the approved manifest. Stop on any mismatch. A missing local installation must fail lookup. Use a temporary `--plugins-dir` for setup tests, never Studio's actual plugins folder. The ZIP is only needed during installation. Unset both manifest variables to return to published pins.

For a [migration trial](setup.md#stage-a-separate-installation), leave the 1.6.1 environment and any legacy `<venv>/studioworkflow-bin/<ZIP SHA-256>/` directories intact. StudioWorkflow 1.8.5 requires a matching version and host target. Confirm that an older ZIP fails installation and that neither launcher resolves an old workspace copy, build or PATH entry.

## Preparing a release

1. Build and validate each target in an authorized environment with access to the pinned private engine. Record the engine revision, package version, executable hashes, notices and final archive hash. Sign before hashing where applicable. Capture the reviewed source commit, hashes of sources, manifests and locks, target triple, profile, features, flags, compiler, Cargo, linker and exact output paths. Record hashes before and after signing. Compare the final outputs with staging, ZIP members and installed files. Exclude PATH overrides and stale outputs.
2. Run `python tests/package.py --legal TEXTS --pin`. It adds the `Manifest` of each target to `studioworkflow/prebuilt.py` and writes `CURRENT_VERSION` and `CURRENT_ZIP_SHA256` in `tests/test_binaries_140.py`. Compare both with the reviewed ZIP before you commit them. The [release commands](../CONTRIBUTING.md#release-checks) give the whole order. The GitHub asset name is `StudioWorkflow-<target>.zip` under tag `v<version>`. Keep package versions and the installation guides in sync.
3. On each target before releasing it, validate clean installs, upgrades, repair, paths with spaces and Unicode, permissions, CLI and MCP discovery, the four real tools, cancellation and cleanup. Use mocks or disposable places. Exercise visual capture separately with explicit GPU access. Verify installed and distributed bytes against the reviewed hashes before publishing.
4. Run one heavy operation at a time on each computer. Public CI runs its Python jobs, with the mocked plugin tests, and its public Rust jobs (`tools/` and `core/`) side by side on separate hosts. It provides no evidence of private engine builds or real Mac viewport capture. Require native evidence for each target before claiming support.

**Identical Windows executables.** Unchanged inputs can produce identical `luau_check` or `rbx_query` bytes across versions. A digest identifies bytes without establishing how they were built. If any executable matches a 1.6.0 digest, stop before pinning or publishing. Preserve the build records. For an authorized investigation, rebuild just the affected target from the reviewed sources with locked dependencies and a fresh isolated target directory. Compare like stages and submit the evidence for review. The guard still rejects a match. Never relabel, modify or repackage a binary to bypass it.

**Source archive.** Set `STUDIOWORKFLOW_TEST_SDIST` to the exact candidate `.tar.gz` and require `ReleaseContractTest.test_sdist_matches_rbx_query_sources` to run against the tree that produced it. The comparison covers the save and recovery sources, their tests, build metadata and release notes. Each required file must occur once as a regular file under the versioned root and match the source size and SHA-256, including line endings. A skipped test leaves the archive unqualified.
