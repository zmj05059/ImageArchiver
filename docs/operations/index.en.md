# Production operations handbook

[简体中文](index.md) · **English**

For each delivery, retain a source snapshot identifier, the complete archive, full verification evidence and a result from an actual restore.

| Stage | Procedure |
| --- | --- |
| First deployment or move | [Install, choose permissions and plan storage](deployment.en.md) |
| Routine archive, verification and restore | [Daily runbook](runbook.en.md) |
| Space exhaustion, interruption, path conflict or integrity error | [Recovery playbook](recovery.en.md) |
| Runtime, throughput and the detachable CPU display | [Monitoring and tuning](monitoring.en.md) |
| Backup drills, upgrades and rollback | [Reliability and incident handoff](reliability.en.md) |
| Qualifying a new candidate or real workload | [Verification matrix](../verification.en.md) |

## Job record and handoff criteria

Record job ID, application version and executable hash, input/output volumes, ordered cache list, source snapshot, compression and metadata options, timestamps, logical source bytes, archive bytes, committed blocks and verification result. Record the restored root, independent hash comparison and operator. For failures, preserve the exported error, free space, last confirmed stage and the proposed recovery action. Keep complete machine paths and private logs in restricted storage.

Packing must exit successfully and return a complete transferable `.iar` with `full_verify: true`. Run an independent `verify --full` and a restore before handoff. Compare relative paths, lengths and hashes; check attributes, ADS or DACLs when required. On I/O, permission or hash errors, preserve the job, establish source stability and path ownership, then use the recovery playbook.
