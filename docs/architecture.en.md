# Architecture and archive format

[简体中文](architecture.md) · **English**

## Data path

```text
CLI or Tk GUI → OperationContext → path claims and resource preflight
→ source inventory and SHA-256 → reserve per-volume space for a batch
→ per block: safe TAR → Precomp → SREP → 7-Zip
→ decode and compare segment hashes → sync and commit in order
→ recheck source snapshot → publish descriptor, manifest, reports and parts
→ independently verify --full and restore
```

Both front ends use `archive_api.py` for path ownership and engine selection and `operation.py` for cancellation, events, logging and resource hints. The block engine is in `chunked.py`; the compatible older pipeline is in `pipeline.py`.

TAR holds ordered segments and their headers. A large file can span blocks; offsets, lengths and hashes describe its parts. Optional thumbnail similarity sorting changes ordering only. Precomp reversibly preprocesses selected content; SREP reduces duplicate streams. Blocks must complete reverse verification before commit. When a budget or output limit is hit, eligible blocks can use a verified TAR → 7-Zip fallback. The manifest records the method actually used. The `store_outer` preset uses Copy in the outside 7-Zip layer. Let ImageArchiver decode the inner payload for restoration.

| Object | Responsibility |
| --- | --- |
| `archive.json` and `archive.json.sha256` | Format version, archive ID, manifest hash and block count. A separately secured digest or signature is needed to establish provenance. |
| `manifest.sqlite` | Source entries, segments, blocks, tools, settings and optional NTFS metadata. |
| `parts/` | Block payloads. Copy the whole `.iar` directory during handoff. |
| Human-readable delivery reports | Logical and allocated bytes and layout, with detail governed by the metadata policy. |
| Private job and staging area | Configuration, commits, single-writer coordination and resumable state. Leave active SQLite files under application control. |

The scheduler applies batch barriers. Reservations account for both encoding and decoding scratch and pending output on the actual volume. Workers can finish out of order; the main writer commits in sequence after syncing data. Resume re-reads commit records and hashes existing blocks. The stored dictionary and per-block format determine decoder requirements.

## Restore and compatibility

Full verification decodes every block and checks segments and files. Restore validates paths, byte ranges and TAR members, assembles the files, checks whole-file hashes and publishes the recovered tree. It then applies the selected metadata policy. Only rechecked segments bound to the current manifest qualify for reuse. Reparse points, path escapes and occupied targets can stop the operation.

The default `basic` policy preserves supported times and attributes. Capture named streams with `--ntfs-metadata ads` or streams plus DACLs with `full`. Opt into playback with `--restore-ads` or `--restore-acl`. `minimal` emphasizes paths, bytes and hashes. EXIF and video containers stay within the original file bytes. Older monolithic `.7z` archives use the compatibility pipeline; a multi-volume delivery requires its `*.volumes.json` and every numbered part. Keep a second independently verified copy because the delivery has no error-correction redundancy.

## Resource and sensor boundaries

Balanced mode reserves interactive headroom. Extreme mode adjusts parallel work on block archives. The compression preset, resource mode, BelowNormal scheduling and volume budget address different constraints.

The detachable CPU window displays existing samples and can return to the main window. Optional sensor authorization is explicit in the main GUI. Stale fields clear; VID is the requested voltage and reported frequency depends on the sample source.

The CLR4 bridge for Core Temp SDK v1 writes bounded atomic JSON into the user's Windows session. Readers validate the session, Start generation, sequence and age. Automatic attachment requires a ready generation with fresh callbacks. Explicit recovery verifies ownership, host exit and lease release before requesting a new generation. Sensor sharing and path ownership for archive jobs have separate tests. [Source map](source-map.en.md) · [Acceptance matrix](verification.en.md)
