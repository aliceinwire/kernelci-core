# SPDX-License-Identifier: LGPL-2.1-or-later
"""Exercise legacy suite reporting with real recursive GNU make commands."""

import json
import os
import shlex
import subprocess
from pathlib import Path

import pytest

from kernelci import kselftest_make
from kernelci.kbuild import KSELFTEST_LEGACY_BUILD_REPORT
from tests.test_kbuild import _kbuild, _suite_artifacts


@pytest.fixture
def legacy_tree(tmp_path):
    kbuild = _kbuild(tmp_path)
    source = tmp_path / "linux/tools/testing/selftests"
    source.mkdir(parents=True)
    # Old selftests loops retain partial success and generate the runlist
    # separately, where both failed and inapplicable suites can be absent.
    (source / "Makefile").write_text(
        "TARGETS = $(sort $(patsubst %/Makefile,%,$(wildcard */Makefile)))\n"
        ".PHONY: all install\n"
        "all:\n"
        "\t@ret=1; for target in $(TARGETS); do \\\n"
        '\t  $(MAKE) -C "$$target"; [ $$? -eq 0 ] && ret=0; \\\n'
        "\tdone; exit $$ret\n"
        "install: all\n"
        "\t@ret=1; for target in $(TARGETS); do \\\n"
        '\t  $(MAKE) -C "$$target" INSTALL_PATH="$(INSTALL_PATH)/$$target" install; \\\n'
        "\t  [ $$? -eq 0 ] && ret=0; done; exit $$ret\n"
        "\t@for target in $(TARGETS); do \\\n"
        '\t  if [ ! -d "$(INSTALL_PATH)/$$target" ]; then \\\n'
        '\t    echo "Skipping non-existent dir: $$target"; \\\n'
        "\t  else $(MAKE) -C $$target emit_tests; fi; done\n"
    )
    return kbuild, source


def _suite(source, name, build="@true", install=None):
    directory = source / name
    directory.mkdir(parents=True, exist_ok=True)
    if install is None:
        install = 'mkdir -p "$(INSTALL_PATH)"; touch "$(INSTALL_PATH)/settings"'
    (directory / "Makefile").write_text(
        f".PHONY: all install emit_tests\nall:\n\t{build}\n"
        f"install:\n\t{install}\nemit_tests:\n\t@true\n"
    )
    return directory


def _run_legacy(kbuild, source, targets, ignore_errors=False):
    kbuild._stage_kselftest_reporter()
    installed = Path(kbuild._workspace) / "installed"
    command = shlex.join(
        [
            "make",
            "-j2",
            "--no-print-directory",
            *(["-i"] if ignore_errors else []),
            f"-C{source}",
            "TARGETS=" + " ".join(targets),
            f"INSTALL_PATH={installed}",
            "ARCH=arm64",
            "install",
        ]
    )
    script = "set -euo pipefail\n" + "\n".join(kbuild._steps)
    script += f'\n{command} "${{kci_kselftest_make_args[@]}}"\n'
    run = subprocess.run(
        ["bash", "-c", script],
        cwd=kbuild._srcdir,
        capture_output=True,
        text=True,
        env={**os.environ, "LC_ALL": "C"},
    )
    assert run.returncode == 0, run.stdout + run.stderr
    artifacts = Path(kbuild._af_dir)
    (artifacts / "kselftest_targets.txt").write_text(" ".join(targets))
    files = [
        str(p.relative_to(installed))
        for p in installed.rglob("*")
        if p.is_file()
    ]
    (artifacts / "kselftest_metadata.json").write_text(
        json.dumps({"artifacts": {"kselftest": files}})
    )
    (artifacts / "build_kselftest.log").write_text(run.stdout + run.stderr)
    assert "jobserver unavailable" not in run.stderr
    return run, kbuild._kselftest_suite_results("pass")


@pytest.mark.parametrize("suite", ["memfd", "core", "net/mptcp", "new_suite"])
@pytest.mark.parametrize("ignore_errors", [False, True])
def test_relative_failure_with_partial_installation(
    legacy_tree, suite, ignore_errors
):
    kbuild, source = legacy_tree
    _suite(source, "working")
    directory = _suite(source, suite)
    with (directory / "Makefile").open("a") as stream:
        stream.write("all: binary\nbinary:\n\t@false\n")

    run, results = _run_legacy(
        kbuild, source, [suite, "working"], ignore_errors=ignore_errors
    )

    assert "binary] Error" in run.stderr
    assert results == [
        ("build.kselftest." + suite.replace("/", "."), "fail"),
        ("build.kselftest.working", "pass"),
    ]


@pytest.mark.parametrize("suite", ["sparc64", "x86", "powerpc", "new_suite"])
def test_successful_architecture_noop_is_skipped(legacy_tree, suite):
    kbuild, source = legacy_tree
    _suite(source, "working")
    directory = _suite(source, suite)
    (directory / "Makefile").write_text(
        f"ifneq ($(ARCH),{suite})\n"
        "nothing:\n.PHONY: all install\n.SILENT:\n"
        "else\nall install:\n\t@false\nendif\n"
    )

    run, results = _run_legacy(kbuild, source, [suite, "working"])

    assert f"Skipping non-existent dir: {suite}" in run.stdout
    assert results == [
        (f"build.kselftest.{suite}", "skip"),
        ("build.kselftest.working", "pass"),
    ]


@pytest.mark.parametrize("phase", ["all", "install"])
@pytest.mark.parametrize("ignore_errors", [False, True])
def test_failure_is_not_hidden_by_missing_directory_message(
    legacy_tree, phase, ignore_errors
):
    kbuild, source = legacy_tree
    _suite(source, "working")
    _suite(
        source,
        "sparc64",
        build="@false" if phase == "all" else "@true",
        install="@false" if phase == "install" else "@true",
    )

    run, results = _run_legacy(
        kbuild, source, ["sparc64", "working"], ignore_errors=ignore_errors
    )

    assert "Skipping non-existent dir: sparc64" in run.stdout
    assert results[0] == ("build.kselftest.sparc64", "fail")


def test_nested_suite_owns_its_files_and_failure(legacy_tree):
    kbuild, source = legacy_tree
    _suite(source, "net", install="@true")
    _suite(source, "net/mptcp", build="@false")
    _suite(source, "network")

    _, results = _run_legacy(kbuild, source, ["net", "net/mptcp", "network"])

    assert results == [
        ("build.kselftest.net", "skip"),
        ("build.kselftest.net.mptcp", "fail"),
        ("build.kselftest.network", "pass"),
    ]


def test_failed_partial_installation_does_not_pass(legacy_tree):
    kbuild, source = legacy_tree
    _suite(source, "working")
    _suite(
        source,
        "partial_install",
        install='mkdir -p "$(INSTALL_PATH)"; '
        'touch "$(INSTALL_PATH)/settings"; false',
    )

    _, results = _run_legacy(
        kbuild, source, ["partial_install", "working"], ignore_errors=True
    )

    assert (
        Path(kbuild._workspace) / "installed/partial_install/settings"
    ).is_file()
    assert results[0] == ("build.kselftest.partial_install", "fail")


def test_missing_source_directory_is_a_failure(legacy_tree):
    kbuild, source = legacy_tree
    _suite(source, "working")

    run, results = _run_legacy(kbuild, source, ["missing", "working"])

    assert "Skipping non-existent dir: missing" in run.stdout
    assert results[0] == ("build.kselftest.missing", "fail")


def test_nested_probe_and_jobserver_keep_make_semantics(legacy_tree):
    kbuild, source = legacy_tree
    directory = _suite(source, "probes", build="$(MAKE) -f probe.mk || true")
    (directory / "probe.mk").write_text("probe:\n\t@false\n")
    _suite(source, "working")

    run, results = _run_legacy(kbuild, source, ["probes", "working"])

    assert "Error" in run.stderr
    assert results == [
        ("build.kselftest.probes", "pass"),
        ("build.kselftest.working", "pass"),
    ]


@pytest.mark.parametrize(
    "records",
    [
        b"",
        b"all\tsparc64\t0\n",
        b"install\tsparc64\t0\n",
        b"\xff",
        b"all\tsparc64\t0\ninstall\tsparc64\t0\nbad record\n",
        b"all\tsparc64\tinvalid\ninstall\tsparc64\t0\n",
    ],
)
@pytest.mark.parametrize("files", [[], ["sparc64/settings"]])
def test_incomplete_report_never_becomes_pass_or_skip(tmp_path, records, files):
    kbuild = _suite_artifacts(tmp_path, ["sparc64"], files)
    (tmp_path / "artifacts" / KSELFTEST_LEGACY_BUILD_REPORT).write_bytes(
        records
    )
    (tmp_path / "artifacts/build_kselftest.log").write_text(
        "Skipping non-existent dir: sparc64\n"
    )

    assert kbuild._kselftest_suite_results("pass") == [
        ("build.kselftest.sparc64", "fail")
    ]


def test_native_report_takes_precedence_over_collector(tmp_path):
    kbuild = _suite_artifacts(
        tmp_path,
        ["sparc64"],
        [],
        records=[("all", "sparc64", 0), ("install", "sparc64", 0)],
    )
    (tmp_path / "artifacts" / KSELFTEST_LEGACY_BUILD_REPORT).write_text(
        "all\tsparc64\t2\ninstall\tsparc64\t0\n"
    )
    assert kbuild._kselftest_suite_results("pass") == [
        ("build.kselftest.sparc64", "skip")
    ]


@pytest.mark.parametrize(
    "metadata",
    [None, "invalid", "{}", "[]", '{"artifacts": {"kselftest": {}}}'],
)
def test_missing_artifact_evidence_is_not_a_skip(tmp_path, metadata):
    kbuild = _suite_artifacts(tmp_path, ["sparc64"], [])
    artifacts = tmp_path / "artifacts"
    (artifacts / KSELFTEST_LEGACY_BUILD_REPORT).write_text(
        "all\tsparc64\t0\ninstall\tsparc64\t0\n"
    )
    path = artifacts / "kselftest_metadata.json"
    if metadata is None:
        path.unlink()
    else:
        path.write_text(metadata)

    assert kbuild._kselftest_suite_results("pass") == [
        ("build.kselftest.sparc64", "fail")
    ]


def test_reporter_is_disabled_and_stale_report_removed_for_native_kernel(
    legacy_tree,
):
    kbuild, source = legacy_tree
    _suite(source, "working")
    with (source / "Makefile").open("a") as stream:
        stream.write("KSFT_BUILD_REPORT_VERSION := 1\n")
    report = Path(kbuild._af_dir) / KSELFTEST_LEGACY_BUILD_REPORT
    report.write_text("all\tworking\t2\n")

    _run_legacy(kbuild, source, ["working"])

    assert not report.exists()
    assert not (Path(kbuild._workspace) / "kselftest_make.py").exists()


@pytest.mark.parametrize(
    "args",
    [
        ["-C", "net", "-C", "mptcp", "install"],
        ["--directory=net/mptcp", "install"],
        ["--directory", "net/mptcp", "-f", "Makefile", "install"],
    ],
)
def test_make_directory_options(tmp_path, monkeypatch, args):
    monkeypatch.chdir(tmp_path)
    assert kselftest_make._suite_request(str(tmp_path), args) == (
        "net/mptcp",
        ["install"],
    )


@pytest.mark.parametrize(
    "args",
    [
        ["-C", "../outside", "install"],
        ["-C", "suite", "emit_tests"],
        ["-C", "suite", "clean"],
        ["all"],
    ],
)
def test_unrelated_commands_are_not_reported(tmp_path, monkeypatch, args):
    monkeypatch.chdir(tmp_path)
    assert kselftest_make._suite_request(str(tmp_path), args) is None
