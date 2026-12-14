"""Public dispatch: new bounded delivery sets, legacy 1.x compatibility."""
from __future__ import annotations

from dataclasses import asdict, dataclass, fields
import json
from pathlib import Path
import uuid

from . import pipeline as legacy
from . import chunked
from .errors import ImageArchiverError
from .paths import normalize_user_path
from .recognizable import validate_fidelity_mode
from .resource_mode import validate_resource_mode
from .storage import MIB
from .errors import UnsafePathError
from .operation_leases import OperationLease, PathClaim
from .util import is_ascii_path

normalize_output = legacy.normalize_output


def default_work_root(output):
    path = _claim_path(output)
    if not (path.name.casefold().endswith(".volumes.json") or path.suffix == ".001"):
        return legacy.default_work_root(path)
    # Volume readers reserve the descriptor's whole parent directory because
    # its safe member names need not share the archive's filename prefix.
    # Select a sibling cache for implicit defaults; explicit paths are never
    # moved behind the user's back and are still checked by the lease.
    PathClaim(path, "read").record()
    directory = path.resolve().parent
    from .operation_leases import user_coordination_root
    candidates = [directory.parent / ".ImageArchiverWork", user_coordination_root() / "volume-work"]
    for candidate in candidates:
        PathClaim(candidate, "pool").record()
        resolved = candidate.resolve()
        if (is_ascii_path(resolved) and resolved != directory
                and directory not in resolved.parents and resolved not in directory.parents):
            return candidate
    raise UnsafePathError("Split-volume input requires an ASCII cache outside its directory; choose an explicit work directory")


def default_benchmark_work_root(output_dir):
    """Select an implicit cache outside the benchmark's exclusive result tree."""
    directory = _claim_path(output_dir).resolve()
    from .operation_leases import user_coordination_root
    candidates = [directory.parent / ".ImageArchiverWork", user_coordination_root() / "benchmark-work"]
    for candidate in candidates:
        PathClaim(candidate, "pool").record()
        resolved = candidate.resolve()
        if (is_ascii_path(resolved) and resolved != directory
                and directory not in resolved.parents and resolved not in directory.parents):
            return candidate
    raise UnsafePathError("Benchmark requires an ASCII cache outside its output directory; choose an explicit work directory")


def _reset_resource_context(context):
    """Each public operation starts with the legacy-compatible resource policy.

    Block operations apply their requested/saved mode after dispatch. A caller
    may reuse a context for callbacks/cancellation; its preceding task must not
    silently select the backend priority of a later balanced/legacy operation.
    """
    if context is not None:
        context.resource_mode = "balanced"
    return context


def _benchmark_source_impl(toolchain, source, output_dir, work_root, *, performance=None, context=None):
    context = _reset_resource_context(context)
    from .performance import PerformanceOptions
    selected = (performance or PerformanceOptions()).resolved()
    return legacy.benchmark_source(toolchain, source, output_dir, work_root, performance=selected, context=context)


@dataclass
class ArchiveOptions(legacy.PackOptions):
    archive_mode: str = "blocks"
    chunk_size_bytes: int = 512 * MIB
    cache_roots: tuple[str, ...] = ()
    similarity_order: bool = False
    block_workers: int = 1
    metadata_policy: str = "basic"
    media_policy: str = "mixed"
    resource_mode: str = "balanced"
    fidelity_mode: str = "lossless"


def validate_block_workers(value: int) -> int:
    if type(value) is not int or not 0 <= value <= 8:
        raise ImageArchiverError("Block workers must be 0 (resource-aware automatic) or 1..8")
    return value


PackOptions = ArchiveOptions


def _pack_archive_impl(*, toolchain, source=None, output=None, work_root=None, options=None,
                 resume_job=None, context=None, cache_roots=None):
    context = _reset_resource_context(context)
    if resume_job:
        resume_job = normalize_user_path(resume_job).resolve()
        if (resume_job / "block-job.json").is_file():
            return chunked.pack_blocks(toolchain=toolchain, resume_job=resume_job, context=context,
                                       cache_roots=cache_roots)
        return legacy.pack_archive(toolchain=toolchain, resume_job=resume_job, context=context)
    options = options or ArchiveOptions()
    validate_block_workers(options.block_workers)
    validate_resource_mode(options.resource_mode)
    validate_fidelity_mode(options.fidelity_mode)
    if options.archive_mode == "legacy" and options.fidelity_mode != "lossless":
        raise ImageArchiverError("Recognizable lossy mode requires block format (.iar); legacy archives only support lossless mode")
    if options.archive_mode == "legacy" and options.resource_mode != "balanced":
        raise ImageArchiverError("Extreme resource mode requires block format; use balanced mode for legacy archives")
    if options.metadata_policy not in {"basic", "minimal"}:
        raise ImageArchiverError("Metadata policy must be basic or minimal")
    if options.media_policy not in {"mixed", "separate"}:
        raise ImageArchiverError("Media policy must be mixed or separate")
    if options.metadata_policy == "minimal" and (options.ntfs_metadata != "none" or options.include_zone_identifier):
        raise ImageArchiverError("Minimal metadata cannot be combined with ADS, ACL or Zone.Identifier capture")
    # Resource recheck is performed at launch, not just when the preset was selected.
    performance = options.performance().resolved()
    for key, value in performance.as_dict().items():
        setattr(options, key, value)
    if options.archive_mode == "legacy":
        if (options.similarity_order or options.cache_roots or options.block_workers != 1
                or options.metadata_policy != "basic" or options.media_policy != "mixed"):
            raise ImageArchiverError("Parallel blocks, media grouping, minimal metadata, similarity ordering and multiple caches require block mode; legacy mode requires one worker")
        values = asdict(options)
        return legacy.pack_archive(toolchain=toolchain, source=source, output=output, work_root=work_root,
            options=legacy.PackOptions(**{f.name: values[f.name] for f in fields(legacy.PackOptions)}), context=context)
    if options.archive_mode != "blocks":
        raise ImageArchiverError("Unsupported archive mode")
    if not options.full_verify:
        raise ImageArchiverError("Block mode always requires full reverse verification; do not disable it")
    if options.keep_work or options.overwrite:
        raise ImageArchiverError("--keep-work and --overwrite are legacy-only. Block mode retains checkpoints/logs but retires verified block scratch and refuses replacement.")
    if options.volume_size_bytes:
        # Bound final part sizes by reducing raw block size. Headers + expansion ceiling are accounted for.
        if options.volume_size_bytes < 64 * MIB:
            raise ImageArchiverError("Block delivery part size must be at least 64 MiB")
        options.chunk_size_bytes = min(options.chunk_size_bytes, int((options.volume_size_bytes - 50 * MIB) / 1.03))
    work_root = work_root or default_work_root(chunked.resolve_bundle_output(source, output))
    return chunked.pack_blocks(toolchain=toolchain, source=source, output=output, work_root=work_root,
                               options=options, context=context, cache_roots=cache_roots)


def _inspect_archive_impl(toolchain, archive, work_root, *, context=None):
    context = _reset_resource_context(context)
    if chunked.bundle_root(archive):
        return chunked.inspect_blocks(archive, context)
    return legacy.inspect_archive(toolchain, archive, work_root, context=context)


def _verify_archive_impl(toolchain, archive, work_root, *, full, performance=None, context=None, block_workers=1,
                   resource_mode="balanced"):
    context = _reset_resource_context(context)
    validate_block_workers(block_workers)
    validate_resource_mode(resource_mode)
    if chunked.bundle_root(archive):
        return chunked.verify_blocks(toolchain, archive, work_root, full=full, performance=performance, context=context,
                                     block_workers=block_workers, resource_mode=resource_mode)
    if resource_mode != "balanced":
        raise ImageArchiverError("Extreme resource mode requires block format; use balanced mode for legacy archives")
    if block_workers not in (0, 1):
        raise ImageArchiverError("Parallel decoding requires a block-format archive; use one worker for legacy archives")
    return legacy.verify_archive(toolchain, archive, work_root, full=full, performance=performance, context=context)


def _restore_archive_impl(toolchain, archive, destination, work_root, *, restore_ads, restore_acl, performance=None, context=None,
                    block_workers=1, metadata_policy="archive", resource_mode="balanced"):
    context = _reset_resource_context(context)
    validate_block_workers(block_workers)
    validate_resource_mode(resource_mode)
    if metadata_policy not in {"archive", "basic", "minimal"}:
        raise ImageArchiverError("Restore metadata policy must be archive, basic or minimal")
    if metadata_policy == "minimal" and (restore_ads or restore_acl):
        raise ImageArchiverError("Minimal restoration cannot restore ADS or ACL; omit those flags")
    if chunked.bundle_root(archive):
        return chunked.restore_blocks(toolchain, archive, destination, work_root, restore_ads=restore_ads,
                                      restore_acl=restore_acl, performance=performance, context=context,
                                      block_workers=block_workers, metadata_policy=metadata_policy, resource_mode=resource_mode)
    if resource_mode != "balanced":
        raise ImageArchiverError("Extreme resource mode requires block format; use balanced mode for legacy archives")
    if block_workers not in (0, 1) or metadata_policy == "minimal":
        raise ImageArchiverError("Parallel/minimal restoration requires a block-format archive")
    return legacy.restore_archive(toolchain, archive, destination, work_root, restore_ads=restore_ads,
                                   restore_acl=restore_acl, performance=performance, context=context)


def _claim_path(value):
    # Keep the un-resolved spelling until the lease checks every ancestor for
    # reparse points. Resolving here would conceal an unsafe alias.
    path = normalize_user_path(value)
    PathClaim(path, "read").record()
    return path.absolute()


def _scratch_claims(roots, token):
    pools = list(dict.fromkeys(_claim_path(root) for root in roots))
    scoped = [root / ("session-" + token) for root in pools]
    claims = [PathClaim(root, "pool", role="cache_pool") for root in pools]
    claims.extend(PathClaim(root, "write", role="cache") for root in scoped)
    return claims, scoped


def _resume_cache_pools(job, config, selected):
    if selected:
        return selected
    roots = [_claim_path(root) for root in config["cache_roots"]]
    # Checkpoints created by this API put the job one level below a private
    # session. A resume gets a sibling session, never unbounded nesting. Old
    # flat checkpoints and explicitly supplied cache paths retain their meaning.
    import re
    session = r"session-[0-9a-f]{32}"
    if (re.fullmatch(session, job.parent.name) and roots
            and len({root.name for root in roots}) == 1
            and all(re.fullmatch(session, root.name) for root in roots)):
        return [root.parent for root in roots]
    return roots


def _archive_claim(archive):
    path = _claim_path(archive)
    PathClaim(path, "read").record()
    if path.name.casefold() == "archive.json":
        return PathClaim(path.parent, "read")
    if path.is_dir():
        return PathClaim(path, "read")
    # A split descriptor may name arbitrary safe members, including members of
    # an older generation reached through its immutable backup. Conservatively
    # read-lock its parent tree; cache/writing tasks must use a different tree.
    name = path.name
    if name.casefold().endswith(".volumes.json") or name.endswith(".001"):
        return PathClaim(path.parent, "read")
    return PathClaim(path, "read", "family")


def _output_claims(output, blocks):
    claims = [PathClaim(output, "write", "tree" if blocks else "family")]
    if blocks:
        claims.append(PathClaim(output.with_name("." + output.name), "write", "family"))
    return claims


def _read_job_json(path):
    # Resume planning reads only a small JSON checkpoint under its held job
    # claim, before dispatch can open an active SQLite journal.
    PathClaim(path, "read").record()
    with path.open("rb") as handle:
        data = handle.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024:
        raise UnsafePathError("Resume checkpoint exceeds the bounded planning read")
    try:
        result = json.loads(data)
    except (ValueError, UnicodeError) as exc:
        raise UnsafePathError("Resume checkpoint is not valid JSON") from exc
    if not isinstance(result, dict):
        raise UnsafePathError("Resume checkpoint must be a JSON object")
    return result


def pack_archive(*, toolchain, source=None, output=None, work_root=None, options=None,
                 resume_job=None, context=None, cache_roots=None):
    if resume_job:
        job = _claim_path(resume_job)
        with OperationLease([PathClaim(job, "write", role="job")]) as lease:
            blocks = (job / "block-job.json").is_file()
            config = _read_job_json(job / ("block-job.json" if blocks else "job.json"))
            saved_source = _claim_path(config["source"])
            saved_output = _claim_path(config["output"])
            claims = [PathClaim(saved_source, "read"), *_output_claims(saved_output, blocks)]
            if blocks:
                selected = _resume_cache_pools(job, config, cache_roots)
                cache_claims, scoped = _scratch_claims(selected, lease.id)
                claims.extend(cache_claims)
                # Older checkpoints can own unfinished scratch directly under
                # their original pool. Only those explicitly journalled paths
                # are claimed; other jobs sharing the pool remain independent.
                attempts = job / "attempts.json"
                if attempts.exists():
                    values = _read_job_json(attempts).get("paths", [])
                    if not isinstance(values, list) or len(values) > 64 or not all(isinstance(p, str) for p in values):
                        raise UnsafePathError("Resume scratch inventory exceeds its safe envelope")
                    claims.extend(PathClaim(_claim_path(p), "write", role="cache") for p in values)
                lease.add_claims(claims)
                return _pack_archive_impl(toolchain=toolchain, resume_job=job, context=context,
                                          cache_roots=[str(p) for p in scoped])
            lease.add_claims(claims)
            return _pack_archive_impl(toolchain=toolchain, resume_job=job, context=context)
    if source is None or output is None:
        raise UnsafePathError("pack requires SOURCE and OUTPUT unless --resume-job is used")
    source = _claim_path(source)
    # Validate the pasted output path BEFORE output-name resolution follows any
    # existing parent aliases. The actual output is claimed below as well.
    PathClaim(_claim_path(output), "read").record()
    options = options or ArchiveOptions()
    blocks = options.archive_mode != "legacy"
    output = (chunked.resolve_bundle_output(source, output) if blocks else legacy.resolve_archive_output(source, output))
    base = work_root or default_work_root(output)
    roots = (cache_roots or options.cache_roots or [base]) if blocks else [base]
    cache_claims, scoped = _scratch_claims(roots, uuid.uuid4().hex)
    claims = [PathClaim(source, "read"), *_output_claims(output, blocks), *cache_claims]
    with OperationLease(claims):
        return _pack_archive_impl(toolchain=toolchain, source=source, output=output, work_root=scoped[0],
                                  options=options, context=context,
                                  cache_roots=[str(p) for p in scoped] if blocks else cache_roots)


def _reading_operation(archive, work_root, *, destination=None):
    claims, scoped = _scratch_claims([work_root], uuid.uuid4().hex)
    claims.append(_archive_claim(archive))
    if destination is not None:
        claims.append(PathClaim(_claim_path(destination), "write"))
    return OperationLease(claims), scoped[0]


def inspect_archive(toolchain, archive, work_root, *, context=None):
    lease, scoped = _reading_operation(archive, work_root)
    with lease:
        return _inspect_archive_impl(toolchain, archive, scoped, context=context)


def verify_archive(toolchain, archive, work_root, *, full, performance=None, context=None, block_workers=1,
                   resource_mode="balanced"):
    lease, scoped = _reading_operation(archive, work_root)
    with lease:
        return _verify_archive_impl(toolchain, archive, scoped, full=full, performance=performance,
                                    context=context, block_workers=block_workers, resource_mode=resource_mode)


def restore_archive(toolchain, archive, destination, work_root, *, restore_ads, restore_acl, performance=None,
                    context=None, block_workers=1, metadata_policy="archive", resource_mode="balanced"):
    lease, scoped = _reading_operation(archive, work_root, destination=destination)
    with lease:
        return _restore_archive_impl(toolchain, archive, destination, scoped, restore_ads=restore_ads,
                                     restore_acl=restore_acl, performance=performance, context=context,
                                     block_workers=block_workers, metadata_policy=metadata_policy,
                                     resource_mode=resource_mode)


def benchmark_source(toolchain, source, output_dir, work_root, *, performance=None, context=None):
    claims, scoped = _scratch_claims([work_root], uuid.uuid4().hex)
    claims.extend([PathClaim(_claim_path(source), "read"), PathClaim(_claim_path(output_dir), "write")])
    with OperationLease(claims):
        return _benchmark_source_impl(toolchain, source, output_dir, scoped[0], performance=performance, context=context)
