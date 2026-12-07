# Security policy

[简体中文](SECURITY.md) · **English**

Use GitHub private vulnerability reporting if an archive can write outside the selected restore directory, a failed integrity check is reported as successful, or the optional sensor requests elevation without user action. The same channel accepts other security concerns. [Submit a private report](https://github.com/zmj05059/ImageArchiver/security/advisories/new)

| What you observed | Where and what to report |
| --- | --- |
| A possible integrity, confidentiality or privilege issue | Privately include the version or commit, Windows version, entry point, data affected and what you observed with generated files. An initial report can be updated later. |
| Unclear security impact | Start privately. If the form is unavailable, open a public issue requesting a private contact and keep the details private. |
| A routine bug, interface problem or feature request | Describe the expected and actual results in an issue and include a short redacted excerpt. [Issue tracker](https://github.com/zmj05059/ImageArchiver/issues) |

Triage starts with 2.7.2.8 and `main`. For older versions identify the release and archive format so maintainers can evaluate read compatibility, recovery and upgrade options. Reports are prioritized by impact. There is currently no fixed response time.

## Known dependency advisories in 2.7.2.8

On December 7, 2026, GitHub reported critical advisories for Pillow 12.3.0 in the delivery manifests and a medium advisory for the test dependency pytest 8.3.4. Visual similarity ordering uses Pillow to decode thumbnails. With the archived build, leave visual similarity ordering off for images of unknown origin. In the CLI use default path ordering. This avoids that decoding step. Replacing dependencies inside the distributed executables requires a rebuild.

In a separate Windows environment, Pillow 13.0.0 and pytest 9.0.3 passed 59 headless dashboard checks and nine generated-image ordering tests. Public CI uses these versions. Qualifying a new Windows distribution also requires aligning the runtime and build manifests and testing the unpacked executables. [Dependency upgrade history](https://github.com/zmj05059/ImageArchiver/pulls?q=is%3Apr+label%3Adependencies) · [Release acceptance](docs/verification.en.md)

## Prepare a redacted report

Use fresh input, work and restore directories and test with copies. Retain error codes, stages, options, file counts and the expected and observed SHA-256 values. Redact account names, full paths, device identifiers and volume names. Keep original photos, customer archives, raw logs, keys and access tokens local. If a credential has already been exposed, revoke or rotate it with its issuer and describe the exposure privately.

## Maintainer response

1. Record the affected releases, defaults, privileges and data in the private report. Prioritize risks to originals, writes outside the destination and corrupted archives accepted by verification.
2. Retain a redacted summary of the failure. Use generated data in an isolated directory, add a regression check and restore an older archive for an independent per-file comparison.
3. Identify affected and fixed versions, available workarounds and how users can check existing archives. Coordinate disclosure with the reporter and link the fix in the advisory and both changelogs.

[Maintainer guide](CONTRIBUTING.en.md) · [Recovery playbook](docs/operations/recovery.en.md) · [GitHub private reporting guide](https://docs.github.com/en/code-security/how-tos/report-and-fix-vulnerabilities/report-privately)
