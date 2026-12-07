# Maintainer and contributor guide

[简体中文](CONTRIBUTING.md) · **English**

For daily archive operations use the [operations handbook](docs/operations/index.en.md). Use this guide when reviewing changes or preparing a version.

## Reproduce an issue

Record the application version, Git commit, Windows and Python versions, backend hashes and the entry point used. Locate the implementation and tests in the [source map](docs/source-map.en.md). The original source baseline is tagged `archive-2.7.2.8`.

File an issue with steps, sample size, block size, expected result and actual result. Prefer generated fixtures. Keep stage names, error codes and timestamps when redacting logs. Remove personal paths, device identifiers, credentials, photos and live databases.

Branch from current `main`. Keep each pull request focused on one verifiable change. Describe format compatibility, dependency or behavior changes, tests run, skipped scenarios and reasons. Review `git diff --stat` and `git diff --check` before submission. For documentation, update the matching Chinese and English pages and test both sets of relative links.

## Choose checks for the change

| Area | Exercise | Review evidence |
| --- | --- | --- |
| Documentation | Follow changed examples from a clean directory. | Commands, paths, exit codes and recovery guidance work in both languages. |
| Packing, restore or metadata | Run the [five-file round trip](docs/quickstart.en.md) and read an older archive for every affected format. | Compare file sets, byte counts, SHA-256 and required attributes. |
| Commit, resume or concurrency | Cancel a controlled multiblock job after the first commit, resume it and exercise overlapping and independent targets. | Show valid blocks reused, single-writer behavior and an independent final restore. |
| GUI and sensors | Run [isolated checks](docs/verification.en.md), then interact with the exact Windows build at ordinary privilege. | Record unavailable or stale values, topmost toggling, multiple windows and responsiveness separately. |
| Build or dependencies | Update the relevant lock and notes, build in a fresh directory, unpack elsewhere, test the unpacked CLI. | Keep the dependency manifest, file inventory, executable/ZIP hashes and actual coverage. |

`provenance/verify_source.py` checks the historical delivery baseline. Preserve earlier manifests when changing a module and record the new version separately. [Test and field evidence](docs/verification.en.md)

## Maintain the public repository

- **For each PR**, inspect the bilingual links, archived delivery check and Windows headless regression results under Repository checks. The inventory runs against its fixed baseline commit. Windows tests run against the proposed code. Review compatibility and any required field results before merging. [Workflow definition](.github/workflows/verify.yml)
- **Monthly and when a security alert arrives**, review Dependabot PRs against upstream changes, Python and Windows support, and redistribution terms. Verify a new action's full commit SHA. For compression backends, read an older archive and restore a new archive built from the same fixtures. Test on a branch before merging. [Dependency update policy](.github/dependabot.yml)
- **For the next large-image field trial**, record file count, logical bytes, block size, actual committed blocks, peak RAM and input responsiveness. Restore into a new directory and independently compare relative paths and per-file SHA-256. For a resume test, confirm at least one block has committed before cancelling. [Acceptance matrix](docs/verification.en.md)
- **Preserve release references.** Branch from `main` for changes. Repository rules block force pushes and deletion on the default branch and updates or deletion of published `v*` and `archive-2.7.2.8` tags. Publish corrections under a new tag, linking the versions in both changelogs. Report integrity or privilege concerns using the [security policy](SECURITY.en.md).

## Release and rollback

1. Update both changelogs with version, compatibility, measured coverage and remaining field checks. Verify the build environment, origin and hashes of the tools, and the distribution terms. [Build procedure](docs/build.en.md)
2. Build into an unused directory. Independently unpack and inventory the candidate. Use the actual executables for a generated-data round trip. Bind hardware and workload observations to the exact build.
3. Tag the verified commit with a new version. In the GitHub Release record commit, platform, user-visible changes, build procedure, delivered filenames and SHA-256 digests. Retain previous tags and digests. [Distribution terms](LICENSING.en.md)
4. For a regression, record affected releases, symptoms and recovery steps in the release and changelogs. Install the previously verified version alongside the current one and test a copy. Preserve the failed artifacts. [Rollback runbook](docs/operations/reliability.en.md)
