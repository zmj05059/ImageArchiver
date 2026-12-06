# Backups, drills, upgrades and incident handoff

[简体中文](reliability.md) · **English**

Set the acceptable interval between archives and the maximum time to restore each data class. Measure read, decode, write and independent comparison on representative media. Record dataset size, machine and throughput alongside the target.

| When | Action | Pass condition |
| --- | --- | --- |
| After each archive | Verify the entire archive or volume set, copy to another failure domain and verify the copy. | File lists, lengths and hashes match; the independent copy fully decodes. |
| Periodically | Restore from a backup with long names, empty directories, a large file spanning blocks and required metadata. | File bytes and business-required attributes match the reference. |
| Before upgrade or storage migration | Verify old-format collections in a fresh location and run old/new compatibility cases. | Existing deliveries remain readable and new restores meet the stated scope. |
| After large jobs | Record peak space, restore time, warnings and operator feedback. | Recovery-time and disk-margin targets still hold or the plan is updated. |

Keep originals, a usable archive and an independent copy in separate failure domains; keep an offline-readable copy where possible. Use a suitable storage layer for immutability or encryption. Protect hashes or signatures separately when publishing. Rehearse decryption, listing and full restore for encrypted wrappers, with keys backed up separately.

## Upgrade or roll back

1. Keep the last known-good application, tools, ZIP digest, source commit and job records. Extract the new version beside the previous installation.
2. Verify the package, run generated tests and then pack, verify and restore representative data. Record metadata differences.
3. Direct new jobs to independent writable paths. Finish or resume existing jobs with their recorded version before migration.
4. After qualification, switch the local launcher. On regression use a compatible known-good version and retain the failing package and evidence. [Recovery](recovery.en.md)

Label the retention period for snapshots, deliverables, working directories, backups and incidents. The app may retire its own successful scratch; copy required evidence separately. Before manual cleanup, establish ownership, retention authority, job exit and a verified backup. For incident handoff record first failure, last known-good time, executable/tool hashes, steps, source stability, block/stage, mismatched hashes, remaining space, available copies and the next operator's recovery target. Redact private paths from material shared publicly.
