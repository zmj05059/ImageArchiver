from __future__ import annotations

import pytest

from image_archiver.errors import ImageArchiverError
from image_archiver.performance import PerformanceOptions, ResourceSnapshot, make_preset, parse_size, resource_snapshot


def test_size_parser_and_effective_arguments():
    assert parse_size("0") == 0
    assert parse_size("700m") == 700 * 1024 * 1024
    assert parse_size("2 GiB") == 2 * 1024**3
    options = PerformanceOptions(
        cpu_threads=2,
        memory_budget_mb=1024,
        dictionary_mb=32,
        compression_level=7,
        solid=False,
        precomp_intense=False,
        srep_accelerator=4,
    )
    assert options.seven_zip_args() == ["-t7z", "-mx=7", "-m0=LZMA2", "-ms=off", "-mmt=2", "-md=32m"]
    assert options.precomp_args() == ["-cn"]
    assert options.srep_args() == ["-m3f", "-a4", "-mem1024mb"]


def test_memory_policy_rejects_unrealistic_dictionary():
    with pytest.raises(ImageArchiverError, match="estimated requirement"):
        PerformanceOptions(memory_budget_mb=1024, dictionary_mb=128).validate()


@pytest.mark.parametrize("ram,available,cores", [(2048, 512, 2), (2048, 1024, 2), (8192, 6000, 8), (32768, 26000, 32), (1024, 384, 1)])
@pytest.mark.parametrize("name", ["auto", "balanced", "compatible", "fast_restore"])
def test_presets_fit_conservative_budget(monkeypatch, ram, available, cores, name):
    monkeypatch.setattr("image_archiver.performance.os.cpu_count", lambda: cores)
    selected = make_preset(name, ResourceSnapshot(cores, ram, available))
    selected.validate()
    assert selected.estimated_seven_zip_memory_mb() <= selected.memory_budget_mb < available
    assert selected.cpu_threads <= cores
    assert selected.effective_dictionary_mb() <= (16 if name == "fast_restore" else 128)
    if name == "compatible":
        assert selected.dictionary_mb == 8
        assert selected.cpu_threads == 1


def test_low_memory_does_not_claim_safe_preset():
    with pytest.raises(ImageArchiverError, match="release memory"):
        make_preset("auto", ResourceSnapshot(2, 2048, 300))
    assert make_preset("manual") == PerformanceOptions()
    assert make_preset("custom") == PerformanceOptions()
    with pytest.raises(ImageArchiverError, match="Unknown"):
        make_preset("maximum_magic")
    assert resource_snapshot().logical_cores >= 1


def test_thread_count_included_in_memory_estimate(monkeypatch):
    monkeypatch.setattr("image_archiver.performance.os.cpu_count", lambda: 32)
    with pytest.raises(ImageArchiverError, match="estimated requirement"):
        PerformanceOptions(cpu_threads=32, memory_budget_mb=1024, dictionary_mb=16).validate()
    PerformanceOptions(cpu_threads=2, memory_budget_mb=512, dictionary_mb=16).validate()
    with pytest.raises(ImageArchiverError):
        PerformanceOptions(cpu_threads="many").validate()


@pytest.mark.parametrize("value", ["9" * 127, "9" * 500, "17t", "NaN", "Infinity", "-1g", "0.000000001b", "0.5m"])
def test_size_parser_rejects_unbounded_or_tiny_values(value):
    with pytest.raises(ImageArchiverError):
        parse_size(value)


def test_size_parser_decimal_precision():
    assert parse_size("1.5m") == 1572864
    assert parse_size("16t") == 16 * 1024**4


@pytest.mark.parametrize("name", ["extreme_storage", "fast", "compatible"])
def test_141_resource_presets_and_expanded_choices(name, monkeypatch):
    from image_archiver.performance import resource_limits, available_dictionary_sizes
    monkeypatch.setattr("image_archiver.performance.os.cpu_count", lambda: 32)
    resources = ResourceSnapshot(32, 131072, 100000)
    value = make_preset(name, resources)
    value.validate_resources(resources)
    assert value.estimated_seven_zip_memory_mb() <= value.memory_budget_mb
    assert 65536 in resource_limits(resources)["memory_choices_mb"]
    assert 3840 in available_dictionary_sizes(2, 90000, 9, resources)
    assert value.resolved(resources) == value


def test_141_rejects_memory_race_before_launch(monkeypatch):
    monkeypatch.setattr("image_archiver.performance.os.cpu_count", lambda: 8)
    value = PerformanceOptions(2, 8192, 128)
    with pytest.raises(ImageArchiverError, match="exceeds current"):
        value.validate_resources(ResourceSnapshot(8, 16384, 4000))
