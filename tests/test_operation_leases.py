"""Only synthetic paths, OS lease files and stub dispatch; no archive backends."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from image_archiver import archive_api as api
from image_archiver import operation_leases as leases
from image_archiver.errors import UnsafePathError
from image_archiver.operation import OperationCancelled


@pytest.fixture
def registry(tmp_path, monkeypatch):
    root = tmp_path / "coordination"
    monkeypatch.setattr(leases, "user_coordination_root", lambda: root)
    return root / "operation-leases"


def claim(path, mode="write", **kw):
    return leases.PathClaim(path, mode, **kw)


@pytest.mark.parametrize("relationship", ["same", "child", "parent"])
@pytest.mark.parametrize("held_mode,new_mode", [("write", "write"), ("read", "write"), ("write", "read")])
def test_intersecting_directory_claims_refuse_before_work(registry, tmp_path, relationship, held_mode, new_mode):
    parent = tmp_path / "data"
    held = parent / "nested" if relationship == "parent" else parent
    requested = parent / "nested" if relationship == "child" else parent
    with leases.OperationLease([claim(held, held_mode)]):
        with pytest.raises(UnsafePathError, match="Another window"):
            with leases.OperationLease([claim(requested, new_mode)]):
                pytest.fail("Conflicting operation entered")
    assert not parent.exists()


def test_shared_readers_and_distinct_writers_can_coexist(registry, tmp_path):
    with leases.OperationLease([claim(tmp_path / "source", "read"), claim(tmp_path / "out-a")]):
        with leases.OperationLease([claim(tmp_path / "source", "read"), claim(tmp_path / "out-b")]):
            pass


def test_cache_pool_shared_but_other_scratch_cannot_be_selected(registry, tmp_path):
    pool = tmp_path / "cache"
    first = [claim(pool, "pool"), claim(pool / "first", role="cache")]
    second = [claim(pool, "pool"), claim(pool / "second", role="cache")]
    with leases.OperationLease(first):
        with leases.OperationLease(second):
            pass
        for unsafe in [claim(pool / "first", "pool"), claim(pool / "first/inside", "pool"),
                       claim(pool / "first/data", "read"), claim(pool / "first/data")]:
            with pytest.raises(UnsafePathError, match="Another window"):
                with leases.OperationLease([unsafe]):
                    pytest.fail("Other task's scratch was admitted")


@pytest.mark.parametrize("mode", ["read", "write"])
def test_cache_pool_cannot_overlap_other_source_or_delivery(registry, tmp_path, mode):
    with leases.OperationLease([claim(tmp_path / "pool", "pool")]):
        with pytest.raises(UnsafePathError, match="Another window"):
            with leases.OperationLease([claim(tmp_path / "pool/data", mode)]):
                pass


@pytest.mark.parametrize("suffix", ["", ".sha256", ".catalog.sqlite", ".volumes.json", ".001", ".gabc.001", ".partial-x"])
def test_legacy_family_covers_sidecars_and_generations(registry, tmp_path, suffix):
    with leases.OperationLease([claim(tmp_path / "x.7z", scope="family")]):
        with pytest.raises(UnsafePathError, match="Another window"):
            with leases.OperationLease([claim(tmp_path / ("x.7z" + suffix), "read")]):
                pass
        with leases.OperationLease([claim(tmp_path / "x.7z2", "read", scope="family")]):
            pass


def test_same_operation_read_write_overlap_rejected(registry, tmp_path):
    with pytest.raises(UnsafePathError, match="This operation"):
        with leases.OperationLease([claim(tmp_path / "source", "read"), claim(tmp_path / "source/output")]):
            pass
    assert not list(registry.glob("lease-*.json"))


def test_same_operation_cache_source_overlap_rejected(registry, tmp_path):
    with pytest.raises(UnsafePathError, match="This operation"):
        with leases.OperationLease([claim(tmp_path / "cache", "pool"), claim(tmp_path / "cache/source", "read")]):
            pass


def test_exception_and_cancel_release_lease_preserving_records(registry, tmp_path):
    for exception in (RuntimeError("failure"), OperationCancelled("cancelled")):
        with pytest.raises(type(exception)):
            with leases.OperationLease([claim(tmp_path / "out")]) as lease:
                record = lease.path
                raise exception
        assert record.is_file()
        with leases.OperationLease([claim(tmp_path / "out")]):
            pass


def test_failed_add_keeps_original_claim(registry, tmp_path):
    with leases.OperationLease([claim(tmp_path / "job", role="job")]) as original:
        with leases.OperationLease([claim(tmp_path / "other")]):
            with pytest.raises(UnsafePathError, match="Another window"):
                original.add_claims([claim(tmp_path / "other")])
            with pytest.raises(UnsafePathError, match="Another window"):
                with leases.OperationLease([claim(tmp_path / "job")]):
                    pass


def test_bounded_registry_scan_refuses_and_preserves_records(registry, tmp_path, monkeypatch):
    registry.mkdir(parents=True)
    for number in range(3):
        (registry / f"lease-{number:032x}.json").write_bytes(b"0old retained evidence")
    monkeypatch.setattr(leases, "MAX_RECORDS", 2)
    with pytest.raises(UnsafePathError, match="bounded scan"):
        with leases.OperationLease([claim(tmp_path / "out")]):
            pass
    assert len(list(registry.glob("lease-*.json"))) == 3


@pytest.mark.parametrize("payload", [b"invalid", b"{}", b"x" * 1025])
def test_active_malformed_or_oversize_record_fails_closed(registry, tmp_path, monkeypatch, payload):
    with leases.OperationLease([claim(tmp_path / "one")]) as lease:
        lease.handle.seek(1)
        lease.handle.write(payload)
        lease.handle.truncate()
        monkeypatch.setattr(leases, "MAX_RECORD_BYTES", 1024)
        with pytest.raises(UnsafePathError):
            with leases.OperationLease([claim(tmp_path / "different")]):
                pass


def test_reparse_ancestor_rejected_without_following_target(registry, tmp_path, monkeypatch):
    linked = tmp_path / "alias"
    linked.mkdir()
    real_lstat = Path.lstat

    def pretend_reparse(path):
        value = real_lstat(path)
        if path == linked:
            from types import SimpleNamespace
            return SimpleNamespace(st_mode=value.st_mode, st_file_attributes=0x400)
        return value

    monkeypatch.setattr(Path, "lstat", pretend_reparse)
    with pytest.raises(UnsafePathError, match="Reparse"):
        with leases.OperationLease([claim(linked / "output")]):
            pass


def test_existing_hardlink_alias_is_the_same_resource(registry, tmp_path):
    first, alias = tmp_path / "file", tmp_path / "alias"
    first.write_bytes(b"synthetic")
    os.link(first, alias)
    with leases.OperationLease([claim(first)]):
        with pytest.raises(UnsafePathError, match="Another window"):
            with leases.OperationLease([claim(alias, "read")]):
                pass


@pytest.mark.skipif(os.name != "nt", reason="Windows path identity")
def test_windows_case_and_dot_alias_conflict(registry, tmp_path):
    first = tmp_path / "MixedCase" / "out"
    alias = tmp_path / "MIXEDCASE" / "child" / ".." / "OUT"
    with leases.OperationLease([claim(first)]):
        with pytest.raises(UnsafePathError, match="Another window"):
            with leases.OperationLease([claim(alias)]):
                pass


@pytest.mark.skipif(os.name != "nt", reason="Windows Known Folder API")
def test_fixed_user_root_ignores_environment_overrides(tmp_path, monkeypatch):
    original = leases.user_coordination_root()
    for name in ("LOCALAPPDATA", "TEMP", "TMP", "HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path / name))
    assert leases.user_coordination_root() == original
    assert not any(tmp_path.iterdir())


_CHILD = r'''
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from image_archiver.operation_leases import OperationLease, PathClaim
try:
    with OperationLease([PathClaim(Path(sys.argv[3]), sys.argv[4])], registry=Path(sys.argv[2])):
        print('held', flush=True)
        if sys.argv[5] == 'crash':
            os._exit(0)
        if sys.argv[5] == 'wait':
            sys.stdin.readline()
except Exception as exc:
    print(type(exc).__name__ + ': ' + str(exc), file=sys.stderr)
    sys.exit(7)
'''


def child_args(registry, path, mode="write", action="done"):
    return [sys.executable, "-I", "-B", "-c", _CHILD,
            str(Path(__file__).resolve().parents[1] / "src"), str(registry), str(path), mode, action]


def test_real_os_lock_blocks_other_process_then_releases(registry, tmp_path):
    with leases.OperationLease([claim(tmp_path / "out")]):
        result = subprocess.run(child_args(registry, tmp_path / "out/child"), capture_output=True, text=True, timeout=15)
        assert result.returncode == 7
        assert "Another window" in result.stderr
        shared = subprocess.run(child_args(registry, tmp_path / "other"), capture_output=True, text=True, timeout=15)
        assert shared.returncode == 0, shared.stderr
    result = subprocess.run(child_args(registry, tmp_path / "out"), capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


def test_crashed_synthetic_client_releases_without_pid_probe(registry, tmp_path, monkeypatch):
    result = subprocess.run(child_args(registry, tmp_path / "out", action="crash"), capture_output=True, text=True, timeout=15)
    assert result.returncode == 0 and result.stdout.strip() == "held"
    before = set(registry.glob("lease-*.json"))
    assert len(before) == 1
    with leases.OperationLease([claim(tmp_path / "out")]):
        pass
    assert before.issubset(set(registry.glob("lease-*.json")))


def test_cross_process_read_read_is_allowed(registry, tmp_path):
    with leases.OperationLease([claim(tmp_path / "source", "read")]):
        result = subprocess.run(child_args(registry, tmp_path / "source", "read"), capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


def test_pack_dispatch_same_source_separate_outputs_and_shared_pool(registry, tmp_path, monkeypatch):
    seen = []

    def dispatch(**kw):
        seen.append(kw)
        if len(seen) == 1:
            api.pack_archive(toolchain=None, source=tmp_path / "source", output=tmp_path / "b.iar", work_root=tmp_path / "cache")
        return {"synthetic": True}

    monkeypatch.setattr(api, "_pack_archive_impl", dispatch)
    api.pack_archive(toolchain=None, source=tmp_path / "source", output=tmp_path / "a.iar", work_root=tmp_path / "cache")
    assert len(seen) == 2
    assert seen[0]["work_root"] != seen[1]["work_root"]
    assert all(kw["work_root"].parent == tmp_path / "cache" for kw in seen)
    assert all(kw["cache_roots"] == [str(kw["work_root"])] for kw in seen)
    assert not (tmp_path / "cache").exists()


@pytest.mark.parametrize("operation", ["pack", "benchmark", "restore", "verify", "inspect"])
def test_public_entries_reject_cross_operation_overlap_before_dispatch(registry, tmp_path, monkeypatch, operation):
    for name in ("_pack_archive_impl", "_benchmark_source_impl", "_restore_archive_impl", "_verify_archive_impl", "_inspect_archive_impl"):
        monkeypatch.setattr(api, name, lambda *a, **kw: pytest.fail("Backend dispatch must not happen"))
    source, archive, output, cache = [tmp_path / name for name in ("source", "input.7z", "output", "cache")]
    held = source if operation in {"pack", "benchmark"} else archive
    with leases.OperationLease([claim(held)]):
        with pytest.raises(UnsafePathError, match="Another window"):
            if operation == "pack":
                api.pack_archive(toolchain=None, source=source, output=output, work_root=cache)
            elif operation == "benchmark":
                api.benchmark_source(None, source, output, cache)
            elif operation == "restore":
                api.restore_archive(None, archive, output, cache, restore_ads=False, restore_acl=False)
            elif operation == "verify":
                api.verify_archive(None, archive, cache, full=True)
            else:
                api.inspect_archive(None, archive, cache)


def test_nested_restore_destinations_refused_before_dispatch(registry, tmp_path, monkeypatch):
    monkeypatch.setattr(api, "_restore_archive_impl", lambda *a, **kw: pytest.fail("Backend dispatch must not happen"))
    with leases.OperationLease([claim(tmp_path / "restore")]):
        with pytest.raises(UnsafePathError, match="Another window"):
            api.restore_archive(None, tmp_path / "input.7z", tmp_path / "restore/nested", tmp_path / "cache",
                                restore_ads=False, restore_acl=False)


def test_resume_job_is_claimed_before_checkpoint_read(registry, tmp_path, monkeypatch):
    job = tmp_path / "job"
    monkeypatch.setattr(api, "_read_job_json", lambda path: pytest.fail("Do not read a held job checkpoint"))
    with leases.OperationLease([claim(job)]):
        with pytest.raises(UnsafePathError, match="Another window"):
            api.pack_archive(toolchain=None, resume_job=job)


def test_resume_claims_saved_source_output_and_old_scratch(registry, tmp_path, monkeypatch):
    job = tmp_path / "cache/job-old"
    job.mkdir(parents=True)
    config = {"source": str(tmp_path / "source"), "output": str(tmp_path / "output.iar"),
              "cache_roots": [str(tmp_path / "cache")]}
    (job / "block-job.json").write_text(json.dumps(config))
    old = tmp_path / "cache/ia-block-old"
    (job / "attempts.json").write_text(json.dumps({"paths": [str(old)]}))

    def dispatch(**kw):
        for held in (job, old, tmp_path / "source", tmp_path / "output.iar"):
            with pytest.raises(UnsafePathError, match="Another window"):
                with leases.OperationLease([claim(held)]):
                    pytest.fail("Resume resource not held")
        assert Path(kw["cache_roots"][0]).parent == tmp_path / "cache"
        return {"synthetic": True}

    monkeypatch.setattr(api, "_pack_archive_impl", dispatch)
    assert api.pack_archive(toolchain=None, resume_job=job) == {"synthetic": True}


def test_public_error_releases_all_claims(registry, tmp_path, monkeypatch):
    def cancelled(*a, **kw):
        raise OperationCancelled("synthetic cancel")
    monkeypatch.setattr(api, "_verify_archive_impl", cancelled)
    with pytest.raises(OperationCancelled):
        api.verify_archive(None, tmp_path / "input.7z", tmp_path / "cache", full=True)
    with leases.OperationLease([claim(tmp_path / "input.7z"), claim(tmp_path / "cache")]):
        pass


def test_benchmark_rejects_existing_results_before_backend(tmp_path, monkeypatch):
    from image_archiver import pipeline
    source, output, cache = [tmp_path / name for name in ("source", "results", "cache")]
    source.mkdir()
    output.mkdir()
    prior = output / "tar-only.7z"
    prior.write_bytes(b"do not replace")
    monkeypatch.setattr(pipeline, "_source_size_quick", lambda p: pytest.fail("Do not scan after detecting existing results"))
    with pytest.raises(UnsafePathError, match="already exist"):
        pipeline.benchmark_source(None, source, output, cache)
    assert prior.read_bytes() == b"do not replace"
    assert not cache.exists()


@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("mode", ["read", "write"])
@pytest.mark.parametrize("suffix", ["", "/parts", "/parts/00000001.7z"])
def test_block_partial_tree_is_reserved_before_dispatch(registry, tmp_path, monkeypatch, resume, mode, suffix):
    source, output, pool = tmp_path / "source", tmp_path / "out.iar", tmp_path / "cache"
    job = pool / "job-old"
    job.mkdir(parents=True)
    (job / "block-job.json").write_text(json.dumps({"source": str(source), "output": str(output),
                                                 "cache_roots": [str(pool)]}))
    monkeypatch.setattr(api, "_pack_archive_impl", lambda **kw: pytest.fail("Partial path conflict must precede backend dispatch"))
    with leases.OperationLease([claim(Path(str(tmp_path / ".out.iar.partial-synthetic") + suffix), mode)]):
        with pytest.raises(UnsafePathError, match="Another window"):
            if resume:
                api.pack_archive(toolchain=None, resume_job=job)
            else:
                api.pack_archive(toolchain=None, source=source, output=output, work_root=pool)


@pytest.mark.parametrize("archive_name", ["x.7z.volumes.json", "x.7z.previous-old.volumes.json", "x.7z.001"])
@pytest.mark.parametrize("part_name", ["x.7z.goldid.001", "arbitrary-safe-part.bin"])
def test_split_volume_arbitrary_members_reserved_before_dispatch(registry, tmp_path, monkeypatch, archive_name, part_name):
    folder = tmp_path / "volumes"
    monkeypatch.setattr(api, "_verify_archive_impl", lambda *a, **kw: pytest.fail("Member conflict must precede backend dispatch"))
    with leases.OperationLease([claim(folder / part_name)]):
        with pytest.raises(UnsafePathError, match="Another window"):
            api.verify_archive(None, folder / archive_name, tmp_path / "cache", full=True)


def test_split_readers_share_parent_but_reject_cache_inside_it(registry, tmp_path, monkeypatch):
    folder = tmp_path / "volumes"
    def dispatch(*args, **kw):
        with leases.OperationLease([claim(folder / "other.volumes.json", "read")]):
            pass
        for path in (folder, folder / "arbitrary-part.bin", folder / "child/part"):
            with pytest.raises(UnsafePathError, match="Another window"):
                with leases.OperationLease([claim(path)]):
                    pytest.fail("Split volume parent tree not held")
        return "synthetic"
    monkeypatch.setattr(api, "_verify_archive_impl", dispatch)
    assert api.verify_archive(None, folder / "x.7z.previous-old.volumes.json", tmp_path / "cache", full=True) == "synthetic"
    with pytest.raises(UnsafePathError, match="This operation"):
        api.verify_archive(None, folder / "x.7z.001", folder / "cache", full=True)


def test_repeated_resume_keeps_cache_sessions_at_one_level(registry, tmp_path, monkeypatch):
    pool = tmp_path / "cache"
    old_session = pool / ("session-" + "a" * 32)
    job = old_session / "job-original"
    job.mkdir(parents=True)
    config = {"source": str(tmp_path / "source"), "output": str(tmp_path / "output.iar"),
              "job_dir": str(job), "cache_roots": [str(old_session)]}
    marker = job / "block-job.json"
    seen = []
    def dispatch(**kw):
        root = Path(kw["cache_roots"][0])
        assert root.parent == pool
        assert root != old_session and root not in seen
        seen.append(root)
        config["cache_roots"] = [str(root)]
        marker.write_text(json.dumps(config))
        raise OperationCancelled("synthetic resume cancel")
    marker.write_text(json.dumps(config))
    monkeypatch.setattr(api, "_pack_archive_impl", dispatch)
    for _ in range(2):
        with pytest.raises(OperationCancelled):
            api.pack_archive(toolchain=None, resume_job=job)
    with leases.OperationLease([claim(job), claim(tmp_path / "output.iar")]):
        pass
    assert len(seen) == 2 and not any(path.exists() for path in seen)


def test_active_total_record_bytes_fail_closed(registry, tmp_path, monkeypatch):
    with leases.OperationLease([claim(tmp_path / "first")]) as first:
        with leases.OperationLease([claim(tmp_path / "second")]) as second:
            bound = max(first.path.stat().st_size, second.path.stat().st_size)
            monkeypatch.setattr(leases, "MAX_ACTIVE_RECORD_BYTES", bound)
            with pytest.raises(UnsafePathError, match="bounded total read"):
                with leases.OperationLease([claim(tmp_path / "third")]):
                    pass


@pytest.mark.skipif(os.name != "nt", reason="Windows path spelling")
@pytest.mark.parametrize("name", ["missing.", "missing ", "NUL.txt", "CON", "stream:alias"])
def test_ambiguous_nonexistent_windows_paths_fail_closed(registry, tmp_path, name):
    with pytest.raises(UnsafePathError, match="Ambiguous Windows"):
        with leases.OperationLease([claim(tmp_path / name)]):
            pass


@pytest.mark.parametrize("operation", ["inspect", "verify", "restore"])
@pytest.mark.parametrize("archive_name", ["x.7z.volumes.json", "x.7z.001"])
def test_split_defaults_use_nonoverlapping_cache_before_stub_dispatch(registry, tmp_path, monkeypatch, operation, archive_name):
    folder = tmp_path / "volumes"
    archive = folder / archive_name
    work = api.default_work_root(archive)
    assert work == tmp_path / ".ImageArchiverWork"
    def dispatch(*args, **kw):
        scoped = args[3] if operation == "restore" else args[2]
        assert scoped.parent == work
        return "synthetic"
    monkeypatch.setattr(api, "_" + operation + "_archive_impl", dispatch)
    if operation == "restore":
        result = api.restore_archive(None, archive, tmp_path / "restored", work, restore_ads=False, restore_acl=False)
    elif operation == "verify":
        result = api.verify_archive(None, archive, work, full=True)
    else:
        result = api.inspect_archive(None, archive, work)
    assert result == "synthetic" and not work.exists()


def test_split_default_uses_fixed_user_fallback_for_nonascii_sibling(registry, tmp_path):
    archive = tmp_path / "非ASCII" / "volumes" / "input.7z.volumes.json"
    assert api.default_work_root(archive) == registry.parent / "volume-work"


def test_split_default_refuses_when_all_known_caches_overlap_volume_root(registry, tmp_path):
    with pytest.raises(UnsafePathError, match="choose an explicit work directory"):
        api.default_work_root(Path(tmp_path.anchor) / "synthetic.7z.volumes.json")


def test_cli_work_planning_does_not_create_path_before_admission(registry, tmp_path, monkeypatch):
    from image_archiver import cli
    from types import SimpleNamespace
    requested = tmp_path / "busy" / "cache"
    with leases.OperationLease([claim(tmp_path / "busy")]):
        work = cli._work_for(SimpleNamespace(work_dir=str(requested)), tmp_path / "input.7z")
        assert work == requested and not requested.exists()
        monkeypatch.setattr(api, "_verify_archive_impl", lambda *a, **kw: pytest.fail("Conflicting CLI task dispatched"))
        with pytest.raises(UnsafePathError, match="Another window"):
            api.verify_archive(None, tmp_path / "input.7z", work, full=True)
    assert not requested.exists()


def test_cli_split_default_matches_shared_gui_api_selection(registry, tmp_path):
    from image_archiver import cli
    from types import SimpleNamespace
    archive = tmp_path / "volumes" / "x.7z.001"
    assert cli._work_for(SimpleNamespace(work_dir=None), archive) == api.default_work_root(archive)


@pytest.mark.skipif(os.name != "nt", reason="Windows path spelling")
def test_cli_preserves_relative_ambiguous_cache_until_admission(registry, tmp_path, monkeypatch):
    from image_archiver import cli
    from types import SimpleNamespace
    monkeypatch.chdir(tmp_path)
    work = cli._work_for(SimpleNamespace(work_dir="cache."), tmp_path / "input.7z")
    assert str(work) == "cache."
    with pytest.raises(UnsafePathError, match="Ambiguous Windows"):
        api.verify_archive(None, tmp_path / "input.7z", work, full=True)
    assert not (tmp_path / "cache").exists()


@pytest.mark.parametrize("entry", ["api", "cli", "gui_without_window"])
@pytest.mark.parametrize("cache_kind", ["default", "same", "ancestor", "child"])
def test_benchmark_defaults_and_explicit_overlap_at_each_entry(registry, tmp_path, monkeypatch, entry, cache_kind):
    from types import SimpleNamespace
    from image_archiver import cli, gui
    from image_archiver.performance import PerformanceOptions
    from image_archiver.operation import OperationContext
    source, output = tmp_path / "source", tmp_path / "results"
    source.mkdir()
    explicit = {"default": None, "same": output, "ancestor": tmp_path, "child": output / "cache"}[cache_kind]
    seen = []
    def dispatch(*args, **kw):
        assert cache_kind == "default", "Conflicting benchmark dispatched"
        seen.append(args[3])
        assert args[3].parent == tmp_path / ".ImageArchiverWork"
        return "synthetic benchmark"
    monkeypatch.setattr(api, "_benchmark_source_impl", dispatch)
    monkeypatch.setattr(cli, "_toolchain", lambda args: None)
    monkeypatch.setattr(cli, "_performance_from_args", lambda args: PerformanceOptions())
    monkeypatch.setattr(gui, "discover_toolchain", lambda: None)
    if entry == "api":
        invoke = lambda: api.benchmark_source(None, source, output, explicit or api.default_benchmark_work_root(output))
    elif entry == "cli":
        argv = ["benchmark", str(source), str(output)]
        if explicit is not None:
            argv.extend(["--work-dir", str(explicit)])
        args = cli.build_parser().parse_args(argv)
        invoke = lambda: cli._run(args)
    else:
        callbacks = []
        def value(text):
            return SimpleNamespace(get=lambda: text)
        app = SimpleNamespace(bench_source_var=value(str(source)), bench_output_var=value(str(output)),
            bench_work_var=value(str(explicit) if explicit is not None else ""),
            _performance=lambda: PerformanceOptions(),
            _input_error=lambda exc: pytest.fail(str(exc)),
            _run_task=lambda label, callback, **kw: callbacks.append(callback))
        gui.ImageArchiverApp._start_benchmark(app)
        assert len(callbacks) == 1
        invoke = lambda: callbacks[0](OperationContext(echo=False))
    if cache_kind == "default":
        assert invoke() == "synthetic benchmark" and len(seen) == 1
    else:
        with pytest.raises(UnsafePathError, match="This operation"):
            invoke()
        assert not seen
    assert not output.exists() and not (tmp_path / ".ImageArchiverWork").exists()


def test_benchmark_default_uses_fixed_user_fallback_for_nonascii_sibling(registry, tmp_path):
    output = tmp_path / "非ASCII" / "results"
    assert api.default_benchmark_work_root(output) == registry.parent / "benchmark-work"


def test_benchmark_default_refuses_overlapping_volume_root(registry, tmp_path):
    with pytest.raises(UnsafePathError, match="choose an explicit work directory"):
        api.default_benchmark_work_root(Path(tmp_path.anchor))


@pytest.mark.parametrize("relationship", ["ancestor", "same", "child"])
@pytest.mark.parametrize("mode", ["read", "write", "pool"])
def test_registry_intersection_refused_before_any_registry_write(registry, monkeypatch, relationship, mode):
    path = {"ancestor": registry.parent, "same": registry, "child": registry / "delivery"}[relationship]
    monkeypatch.setattr(leases, "_registry_guard", lambda root: pytest.fail("Registry guard must not be entered"))
    with pytest.raises(UnsafePathError, match="coordination registry"):
        with leases.OperationLease([claim(path, mode)]):
            pytest.fail("Registry-overlapping task entered")
    assert not registry.parent.exists()


@pytest.mark.parametrize("relationship", ["ancestor", "same", "child"])
@pytest.mark.parametrize("mode", ["read", "write", "pool"])
def test_registry_intersection_on_add_preserves_original_lease(registry, tmp_path, monkeypatch, relationship, mode):
    path = {"ancestor": registry.parent, "same": registry, "child": registry / "delivery"}[relationship]
    original = claim(tmp_path / "safe-job", role="job")
    with leases.OperationLease([original]) as lease:
        lease.handle.seek(1)
        before_payload = lease.handle.read()
        before_mtime = lease.path.stat().st_mtime_ns
        before_guard = (registry / "registry.lock").read_bytes()
        with monkeypatch.context() as patch:
            patch.setattr(leases, "_registry_guard", lambda root: pytest.fail("Rejected add must not enter registry guard"))
            with pytest.raises(UnsafePathError, match="coordination registry"):
                lease.add_claims([claim(path, mode)])
        lease.handle.seek(1)
        assert lease.handle.read() == before_payload
        assert lease.path.stat().st_mtime_ns == before_mtime
        assert (registry / "registry.lock").read_bytes() == before_guard
        assert lease.claims == [original]
        with pytest.raises(UnsafePathError, match="Another window"):
            with leases.OperationLease([claim(original.path)]):
                pytest.fail("Failed expansion released the original job")


@pytest.mark.parametrize("relationship", ["ancestor", "same", "child"])
@pytest.mark.parametrize("mode", ["read", "write", "pool"])
def test_registry_physical_alias_refused_before_registry_write(registry, tmp_path, monkeypatch, relationship, mode):
    alias = tmp_path / "different-drive-spelling"
    checked = leases._checked_path
    def aliased_identity(value):
        path, anchors = checked(value)
        if path == registry:
            suffix = ["nested"] if relationship == "ancestor" else []
            anchors = [*anchors, {"id": [12345, 98765], "suffix": suffix}]
        elif path == alias:
            suffix = ["nested"] if relationship == "child" else []
            anchors = [*anchors, {"id": [12345, 98765], "suffix": suffix}]
        return path, anchors
    monkeypatch.setattr(leases, "_checked_path", aliased_identity)
    monkeypatch.setattr(leases, "_registry_guard", lambda root: pytest.fail("Aliased registry conflict must precede writes"))
    with pytest.raises(UnsafePathError, match="coordination registry"):
        with leases.OperationLease([claim(alias, mode)]):
            pytest.fail("Physical alias bypassed registry exclusion")
    assert not registry.parent.exists()


def test_registry_siblings_and_fixed_user_default_caches_remain_usable(registry, tmp_path, monkeypatch):
    sibling = registry.with_name(registry.name + "-other")
    with leases.OperationLease([claim(sibling)]):
        pass
    benchmark_output = tmp_path / "非ASCII" / "results"
    benchmark_cache = api.default_benchmark_work_root(benchmark_output)
    assert benchmark_cache == registry.parent / "benchmark-work"
    monkeypatch.setattr(api, "_benchmark_source_impl", lambda *args, **kw: "synthetic benchmark")
    assert api.benchmark_source(None, tmp_path / "source", benchmark_output, benchmark_cache) == "synthetic benchmark"
    archive = tmp_path / "非ASCII" / "volumes" / "x.7z.001"
    volume_cache = api.default_work_root(archive)
    assert volume_cache == registry.parent / "volume-work"
    monkeypatch.setattr(api, "_verify_archive_impl", lambda *args, **kw: "synthetic verify")
    assert api.verify_archive(None, archive, volume_cache, full=True) == "synthetic verify"
    assert not sibling.exists() and not benchmark_cache.exists() and not volume_cache.exists()


def test_wide_public_source_cannot_be_modified_by_initial_registry_creation(registry, tmp_path, monkeypatch):
    monkeypatch.setattr(api, "_pack_archive_impl", lambda **kw: pytest.fail("Wide source must be rejected before dispatch"))
    with pytest.raises(UnsafePathError, match="coordination registry"):
        api.pack_archive(toolchain=None, source=registry.parent, output=tmp_path / "output.iar", work_root=tmp_path / "cache")
    assert not registry.parent.exists()
