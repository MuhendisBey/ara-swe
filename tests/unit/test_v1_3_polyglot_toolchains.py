"""Unit tests for V1.3 Polyglot ToolchainAdapters (Rust, C, C++, Bash, Perl) and Docker argv isolation (ADR-019)."""

from __future__ import annotations

import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from control_plane.domain import (
    AgentProfileName,
    ControlPlaneError,
    WorkspaceSecurityError,
)
from control_plane.tools.contracts import ToolExecutionContext
from control_plane.tools.providers.shell_build_test import ShellBuildTestToolProvider
from control_plane.tools.toolchains import (
    BashToolchainAdapter,
    CppToolchainAdapter,
    CToolchainAdapter,
    PerlToolchainAdapter,
    RustToolchainAdapter,
    build_default_toolchain_registry,
    resolve_docker_mode,
    wrap_docker_argv,
)
from control_plane.tools.workspace import CommandResult, LocalBranchWorkspace


def _ctx(task_id: str = "poly-tc") -> ToolExecutionContext:
    return ToolExecutionContext(
        task_id=task_id,
        correlation_id="corr-poly-1",
        actor_profile=AgentProfileName.DEVELOPER,
        idempotency_key=f"{task_id}:1",
    )


def _write_exec_script(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def test_docker_runner_argv_wrapping_and_env_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CONTROL_PLANE_DOCKER_TOOLCHAIN", "true")
    assert resolve_docker_mode(None) is True
    assert resolve_docker_mode(False) is False

    monkeypatch.setenv("CONTROL_PLANE_DOCKER_TOOLCHAIN", "0")
    assert resolve_docker_mode(None) is False
    assert resolve_docker_mode(True) is True

    ws_root = (tmp_path / "demo-ws").resolve()
    ws_root.mkdir(parents=True)

    passthrough = wrap_docker_argv(
        ws_root,
        ["cargo", "build"],
        image="rust:1-slim-bookworm",
        docker_active=False,
        extra_env={"CARGO_HOME": "/tmp/cargo"},
    )
    assert passthrough == ["cargo", "build"]

    wrapped = wrap_docker_argv(
        ws_root,
        [str(ws_root / ".control-plane-build" / "test_bin"), "--verbose"],
        image="gcc:14-bookworm",
        docker_active=True,
    )
    assert wrapped[:8] == [
        "docker",
        "run",
        "--rm",
        "--init",
        "-e",
        "CI=true",
        "-e",
        "HOME=/tmp",
    ]
    assert f"{ws_root}:/workspace" in wrapped
    assert "gcc:14-bookworm" in wrapped
    assert wrapped[-2:] == ["./.control-plane-build/test_bin", "--verbose"]


def test_all_new_adapters_wrap_docker_argv_with_configured_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "control_plane.tools.toolchains.docker_runner.shutil.which",
        lambda name: "/usr/local/bin/docker" if name == "docker" else None,
    )
    ws_root = (tmp_path / "container-ws").resolve()
    ws_root.mkdir(parents=True)

    rust = RustToolchainAdapter(docker_mode=True)
    rust_argv = rust._wrap_argv(ws_root, ["cargo", "build", "--all-targets"])
    assert rust_argv[:4] == ["docker", "run", "--rm", "--init"]
    assert "CARGO_HOME=/tmp/cargo" in rust_argv
    assert "rust:1-slim-bookworm" in rust_argv
    assert rust_argv[-3:] == ["cargo", "build", "--all-targets"]

    c_ad = CToolchainAdapter(docker_mode=True, c_image="gcc:14-bookworm")
    c_argv = c_ad._wrap_argv(ws_root, ["gcc", "-std=c11", "-c", "src/a.c"])
    assert "gcc:14-bookworm" in c_argv
    assert c_argv[-4:] == ["gcc", "-std=c11", "-c", "src/a.c"]

    cpp_ad = CppToolchainAdapter(docker_mode=True)
    cpp_argv = cpp_ad._wrap_argv(ws_root, ["g++", "-std=c++20", "-c", "src/a.cpp"])
    assert "gcc:14-bookworm" in cpp_argv
    assert cpp_argv[-4:] == ["g++", "-std=c++20", "-c", "src/a.cpp"]

    bash_ad = BashToolchainAdapter(docker_mode=True)
    bash_argv = bash_ad._wrap_argv(ws_root, ["bash", "-n", "scripts/run.sh"])
    assert "debian:bookworm-slim" in bash_argv
    assert bash_argv[-3:] == ["bash", "-n", "scripts/run.sh"]

    perl_ad = PerlToolchainAdapter(docker_mode=True)
    perl_argv = perl_ad._wrap_argv(ws_root, ["prove", "-l", "t"])
    assert "perl:5.40-slim" in perl_argv
    assert perl_argv[-3:] == ["prove", "-l", "t"]


def test_registry_polyglot_detection_precedence_aliases_and_ignored_dirs(
    tmp_path: Path,
) -> None:
    reg = build_default_toolchain_registry()
    assert reg.available_toolchains() == [
        "bash",
        "c",
        "cpp",
        "perl",
        "python",
        "rust",
        "typescript",
    ]

    # Rust manifest takes precedence even if helper .sh exists
    ws_rust = LocalBranchWorkspace(tmp_path / "rust-crate", task_id="r1")
    ws_rust.write_text("Cargo.toml", '[package]\nname = "demo"\nversion = "0.1.0"\n')
    ws_rust.write_text("src/lib.rs", "pub fn add(a: i32, b: i32) -> i32 { a + b }\n")
    ws_rust.write_text("scripts/ci.sh", "#!/usr/bin/env bash\necho ok\n")
    ws_rust.write_text("target/debug/junk.txt", "ignored")
    ws_rust.write_text("CMakeFiles/junk.o", "ignored")
    ws_rust.write_text(".control-plane-build/junk.o", "ignored")

    listed = ws_rust.list_files(".")
    assert "src/lib.rs" in listed
    assert not any(f.startswith(("target/", "CMakeFiles/", ".control-plane-build/")) for f in listed)
    assert reg.resolve(ws_rust).toolchain_id == "rust"

    # Explicit aliases
    assert reg.resolve(ws_rust, explicit_toolchain="rs").toolchain_id == "rust"
    assert reg.resolve(ws_rust, explicit_toolchain="cargo").toolchain_id == "rust"
    assert reg.resolve(ws_rust, explicit_toolchain="c++").toolchain_id == "cpp"
    assert reg.resolve(ws_rust, explicit_toolchain="cxx").toolchain_id == "cpp"
    assert reg.resolve(ws_rust, explicit_toolchain="cmake").toolchain_id == "cpp"
    assert reg.resolve(ws_rust, explicit_toolchain="sh").toolchain_id == "bash"
    assert reg.resolve(ws_rust, explicit_toolchain="shell").toolchain_id == "bash"
    assert reg.resolve(ws_rust, explicit_toolchain="pl").toolchain_id == "perl"

    with pytest.raises(ControlPlaneError):
        reg.resolve(ws_rust, explicit_toolchain="cobol")

    # CMake + pure C resolves to "c", CMake + C++ resolves to "cpp"
    ws_cmake_c = LocalBranchWorkspace(tmp_path / "cmake-c", task_id="cc1")
    ws_cmake_c.write_text("CMakeLists.txt", "cmake_minimum_required(VERSION 3.16)\nproject(demo C)\n")
    ws_cmake_c.write_text("src/core.c", "int core(void) { return 1; }\n")
    assert reg.resolve(ws_cmake_c).toolchain_id == "c"

    ws_cmake_cpp = LocalBranchWorkspace(tmp_path / "cmake-cpp", task_id="cpp1")
    ws_cmake_cpp.write_text("CMakeLists.txt", "cmake_minimum_required(VERSION 3.16)\nproject(demo CXX)\n")
    ws_cmake_cpp.write_text("src/core.cpp", "int core() { return 1; }\n")
    assert reg.resolve(ws_cmake_cpp).toolchain_id == "cpp"

    # Extension-only C vs C++ vs Perl vs Bash
    ws_c = LocalBranchWorkspace(tmp_path / "pure-c", task_id="c2")
    ws_c.write_text("include/codec.h", "int encode(int x);\n")
    ws_c.write_text("src/codec.c", "int encode(int x) { return x + 1; }\n")
    assert reg.resolve(ws_c).toolchain_id == "c"

    ws_cpp = LocalBranchWorkspace(tmp_path / "pure-cpp", task_id="cpp2")
    ws_cpp.write_text("include/codec.hpp", "int encode(int x);\n")
    ws_cpp.write_text("src/codec.cpp", "int encode(int x) { return x + 1; }\n")
    assert reg.resolve(ws_cpp).toolchain_id == "cpp"

    ws_perl = LocalBranchWorkspace(tmp_path / "perl-app", task_id="pl1")
    ws_perl.write_text("lib/Audit/Log.pm", "package Audit::Log;\nuse strict;\n1;\n")
    ws_perl.write_text("t/log.t", "use Test::More tests => 1;\nok(1);\n")
    assert reg.resolve(ws_perl).toolchain_id == "perl"

    ws_bash = LocalBranchWorkspace(tmp_path / "bash-app", task_id="sh1")
    ws_bash.write_text("scripts/deploy.sh", "#!/usr/bin/env bash\necho deploy\n")
    assert reg.resolve(ws_bash).toolchain_id == "bash"


@pytest.mark.parametrize(
    "adapter_factory",
    [
        lambda: RustToolchainAdapter(docker_mode=False),
        lambda: CToolchainAdapter(docker_mode=False),
        lambda: CppToolchainAdapter(docker_mode=False),
        lambda: BashToolchainAdapter(docker_mode=False),
        lambda: PerlToolchainAdapter(docker_mode=False),
    ],
)
def test_path_jail_enforced_on_unit_test_across_all_new_adapters(
    tmp_path: Path, adapter_factory
) -> None:
    adapter = adapter_factory()
    ws = LocalBranchWorkspace(
        tmp_path / f"jail-{adapter.toolchain_id}",
        task_id=f"jail-{adapter.toolchain_id}",
    )
    with pytest.raises(WorkspaceSecurityError):
        adapter.unit_test(ws, target="../outside")

    provider = ShellBuildTestToolProvider(ws, explicit_toolchain=adapter.toolchain_id)
    with pytest.raises(WorkspaceSecurityError):
        provider.execute("run_unit_tests", {"target": "../../etc/passwd"}, _ctx())


def test_rust_toolchain_zero_dep_skip_cargo_fetch_clippy_fallback_and_test_stem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = LocalBranchWorkspace(tmp_path / "rust-svc", task_id="rs-unit")
    ws.write_text(
        "Cargo.toml",
        '[package]\nname = "engine"\nversion = "0.1.0"\nedition = "2021"\n\n[dependencies]\n',
    )
    ws.write_text("src/lib.rs", "pub fn double(x: i32) -> i32 { x * 2 }\n")
    ws.write_text(
        "tests/engine_test.rs",
        "#[test]\nfn check_double() { assert_eq!(engine::double(4), 8); }\n",
    )

    adapter = RustToolchainAdapter(docker_mode=False)

    # Zero dependencies -> skips cargo fetch even without cargo on host
    dep_skip = adapter.install_dependencies(ws)
    assert dep_skip.passed is True
    assert dep_skip.structured["skipped"] is True
    assert dep_skip.structured["reason"] == "zero_dependencies"

    # Now declare a dependency + Cargo.lock and verify cargo fetch --locked, build, test stem, and clippy fallback via a fake cargo binary
    fake_bin = tmp_path / "fake-bin"
    _write_exec_script(
        fake_bin / "cargo",
        "#!/usr/bin/env bash\n"
        'if [[ "$1" == "clippy" && "$2" == "--version" ]]; then\n'
        '  if [[ "${FAKE_NO_CLIPPY:-0}" == "1" ]]; then exit 1; fi\n'
        '  echo "clippy 0.1.82"\n'
        "  exit 0\n"
        "fi\n"
        'echo "FAKE_CARGO args=$*"\n'
        "exit 0\n",
    )
    monkeypatch.setenv("PATH", f"{fake_bin}:{shutil.os.environ.get('PATH', '')}")

    ws.write_text(
        "Cargo.toml",
        '[package]\nname = "engine"\nversion = "0.1.0"\nedition = "2021"\n\n'
        '[dependencies]\nserde = "1.0"\n',
    )
    ws.write_text("Cargo.lock", "# lockfile\n")

    fetch_out = adapter.install_dependencies(ws)
    assert fetch_out.passed is True
    assert "FAKE_CARGO args=fetch --locked" in fetch_out.structured["stdout"]

    build_out = adapter.build(ws)
    assert build_out.passed is True
    assert "FAKE_CARGO args=build --all-targets" in build_out.structured["stdout"]

    # Specific tests/<stem>.rs target -> cargo test --test <stem>
    stem_test = adapter.unit_test(ws, target="tests/engine_test.rs")
    assert stem_test.passed is True
    assert "FAKE_CARGO args=test --test engine_test" in stem_test.structured["stdout"]

    # Directory target -> cargo test
    all_tests = adapter.unit_test(ws, target="tests")
    assert all_tests.passed is True
    assert "FAKE_CARGO args=test" in all_tests.structured["stdout"]

    # Clippy available
    clippy_ok = adapter.static_analysis(ws)
    assert clippy_ok.passed is True
    assert "fallback" not in clippy_ok.structured
    assert (
        "FAKE_CARGO args=clippy --all-targets -- -D warnings"
        in clippy_ok.structured["stdout"]
    )

    # Clippy unavailable -> falls back cleanly to cargo check --all-targets
    monkeypatch.setenv("FAKE_NO_CLIPPY", "1")
    check_fb = adapter.static_analysis(ws)
    assert check_fb.passed is True
    assert check_fb.structured["fallback"] == "cargo_check"
    assert "FAKE_CARGO args=check --all-targets" in check_fb.structured["stdout"]


@pytest.mark.skipif(shutil.which("gcc") is None, reason="gcc required for live C11 test")
def test_c_toolchain_direct_compile_unit_test_static_analysis_and_clean_git_status(
    tmp_path: Path,
) -> None:
    ws = LocalBranchWorkspace(tmp_path / "c-codec", task_id="c-live")
    ws.write_text(
        "include/checksum.h",
        "#ifndef CHECKSUM_H\n#define CHECKSUM_H\nint compute_checksum(const int *vals, int n);\n#endif\n",
    )
    ws.write_text(
        "src/checksum.c",
        '#include "checksum.h"\n'
        "int compute_checksum(const int *vals, int n) {\n"
        "    int acc = 0;\n"
        "    for (int i = 0; i < n; ++i) { acc += vals[i]; }\n"
        "    return acc;\n"
        "}\n",
    )
    ws.write_text(
        "tests/checksum_test.c",
        "#include <assert.h>\n"
        "#include <stdio.h>\n"
        '#include "checksum.h"\n'
        "int main(void) {\n"
        "    int data[3] = {10, 20, 12};\n"
        "    assert(compute_checksum(data, 3) == 42);\n"
        '    printf("c11 checksum ok\\n");\n'
        "    return 0;\n"
        "}\n",
    )

    provider = ShellBuildTestToolProvider(ws)
    ctx = _ctx("c-live")

    assert provider.execute("install_dependencies", {}, ctx).status == "ok"

    bld = provider.execute("run_build", {}, ctx)
    assert bld.status == "ok"
    assert bld.structured["toolchain"] == "c"
    assert bld.structured["mode"] == "direct"

    tst = provider.execute("run_unit_tests", {"target": "tests"}, ctx)
    assert tst.status == "ok"
    assert "c11 checksum ok" in tst.structured["stdout"]

    lint = provider.execute("run_static_analysis", {}, ctx)
    assert lint.status == "ok"

    # Verify .control-plane-build/.gitignore prevents binary artifacts from polluting git status / commits
    ws.git_commit("feat: add C11 checksum library")
    tracked = subprocess.check_output(
        ["git", "ls-tree", "-r", "--name-only", "HEAD"], cwd=ws.root, text=True
    ).splitlines()
    assert sorted(tracked) == [
        "include/checksum.h",
        "src/checksum.c",
        "tests/checksum_test.c",
    ]


@pytest.mark.skipif(shutil.which("g++") is None, reason="g++ required for live C++20 test")
def test_cpp_toolchain_direct_and_makefile_modes(tmp_path: Path) -> None:
    ws = LocalBranchWorkspace(tmp_path / "cpp-codec", task_id="cpp-live")
    ws.write_text(
        "include/codec.hpp",
        "#pragma once\n#include <string>\nnamespace codec { std::string tag(int v); }\n",
    )
    ws.write_text(
        "src/codec.cpp",
        '#include "codec.hpp"\nnamespace codec { std::string tag(int v) { return "v=" + std::to_string(v); } }\n',
    )
    ws.write_text(
        "tests/codec_test.cpp",
        "#include <cassert>\n#include <iostream>\n"
        '#include "codec.hpp"\n'
        "int main() {\n"
        '    assert(codec::tag(7) == "v=7");\n'
        '    std::cout << "cpp20 codec ok" << std::endl;\n'
        "    return 0;\n"
        "}\n",
    )

    adapter = CppToolchainAdapter(docker_mode=False)
    assert adapter.build(ws).passed is True
    ut = adapter.unit_test(ws, target="tests/codec_test.cpp")
    assert ut.passed is True
    assert "cpp20 codec ok" in ut.structured["stdout"]
    assert adapter.static_analysis(ws).passed is True

    # Introduce an unused parameter warning -> -Werror in static_analysis catches it
    ws.write_text(
        "src/codec.cpp",
        '#include "codec.hpp"\nnamespace codec { std::string tag(int v) { int unused = 1; return std::to_string(v); } }\n',
    )
    bad_lint = adapter.static_analysis(ws)
    assert bad_lint.passed is False

    # Makefile mode
    if shutil.which("make") is not None:
        ws_mk = LocalBranchWorkspace(tmp_path / "cpp-make", task_id="cpp-mk")
        ws_mk.write_text("src/main.cpp", "int main() { return 0; }\n")
        ws_mk.write_text(
            "Makefile",
            "all:\n\t@echo make-build-ok\n\ntest:\n\t@echo make-test-ok\n",
        )
        mk_build = adapter.build(ws_mk)
        assert mk_build.passed is True
        assert mk_build.structured["mode"] == "make"
        mk_test = adapter.unit_test(ws_mk)
        assert mk_test.passed is True
        assert "make-test-ok" in mk_test.structured["stdout"]


def test_c_cpp_cmake_fallback_inside_docker_when_cmake_absent_in_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When CMakeLists.txt exists on host with cmake installed, Docker mode probes container cmake and falls back cleanly to g++."""
    monkeypatch.setattr(
        "control_plane.tools.toolchains.docker_runner.shutil.which",
        lambda name: "/usr/local/bin/docker" if name == "docker" else f"/usr/bin/{name}",
    )
    ws = LocalBranchWorkspace(tmp_path / "docker-cmake-fb", task_id="dk-fb")
    ws.write_text("CMakeLists.txt", "cmake_minimum_required(VERSION 3.20)\nproject(demo CXX)\n")
    ws.write_text("src/lib.cpp", "int sq(int x) { return x * x; }\n")

    recorded: list[list[str]] = []

    def _fake_run_argv(
        argv: list[str],
        *,
        timeout_seconds: int = 120,
        env_overrides: dict[str, str] | None = None,
    ) -> CommandResult:
        _ = (timeout_seconds, env_overrides)
        recorded.append(argv)
        if "cmake" in argv and "--version" in argv:
            return CommandResult(
                command=" ".join(argv),
                exit_code=127,
                stdout="",
                stderr="cmake: not found",
                duration_ms=5,
            )
        return CommandResult(
            command=" ".join(argv),
            exit_code=0,
            stdout="ok",
            stderr="",
            duration_ms=10,
        )

    monkeypatch.setattr(ws, "run_argv", _fake_run_argv)
    adapter = CppToolchainAdapter(docker_mode=True)
    outcome = adapter.build(ws)
    assert outcome.passed is True
    assert outcome.structured["mode"] == "direct"
    assert any("g++" in cmd for cmd in recorded)


def test_bash_toolchain_real_execution_and_syntax_error_detection(
    tmp_path: Path,
) -> None:
    ws = LocalBranchWorkspace(tmp_path / "bash-svc", task_id="bash-live")
    ws.write_text(
        "scripts/lib.sh",
        "#!/usr/bin/env bash\ngreet() { printf 'hello-%s' \"$1\"; }\n",
    )
    ws.write_text(
        "scripts/deploy.sh",
        '#!/usr/bin/env bash\nsource "$(dirname "$0")/lib.sh"\ngreet world\n',
    )
    ws.write_text(
        "tests/test_deploy.sh",
        "#!/usr/bin/env bash\nset -euo pipefail\n"
        'source "scripts/lib.sh"\n'
        '[[ "$(greet polyglot)" == "hello-polyglot" ]]\n'
        'echo "bash test suite ok"\n',
    )

    provider = ShellBuildTestToolProvider(ws)
    ctx = _ctx("bash-live")

    assert provider.execute("install_dependencies", {}, ctx).structured["skipped"] is True
    assert provider.execute("run_build", {}, ctx).status == "ok"

    ut = provider.execute("run_unit_tests", {"target": "tests"}, ctx)
    assert ut.status == "ok"
    assert "bash test suite ok" in ut.structured["stdout"]

    sa = provider.execute("run_static_analysis", {}, ctx)
    assert sa.status == "ok"

    # Syntax error fails build & static analysis
    ws.write_text("scripts/broken.sh", "#!/usr/bin/env bash\nif [[ 1 -eq 1 ]]; then\n")
    assert provider.execute("run_build", {}, ctx).status == "error"


@pytest.mark.skipif(shutil.which("perl") is None, reason="perl required for live Perl test")
def test_perl_toolchain_real_prove_and_perl_fallback_plus_strict_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = LocalBranchWorkspace(tmp_path / "perl-svc", task_id="perl-live")
    ws.write_text("cpanfile", "requires 'Carp';\n")
    ws.write_text(
        "lib/Audit/Log.pm",
        "package Audit::Log;\n"
        "use strict;\n"
        "use warnings;\n"
        "sub format_entry { my ($level, $msg) = @_; return \"[$level] $msg\"; }\n"
        "1;\n",
    )
    ws.write_text(
        "t/log.t",
        "use strict;\n"
        "use warnings;\n"
        "use Test::More tests => 1;\n"
        "use Audit::Log;\n"
        "is(Audit::Log::format_entry('INFO', 'boot'), '[INFO] boot', 'formats log');\n",
    )

    adapter = PerlToolchainAdapter(docker_mode=False)

    # Build checks syntax with perl -Ilib -c
    bld = adapter.build(ws)
    assert bld.passed is True

    # Default target="tests" automatically resolves t/ when tests/ is absent
    ut_prove = adapter.unit_test(ws, target="tests")
    assert ut_prove.passed is True

    # Mask off prove & perlcritic to verify direct perl -Ilib t/log.t and -Mstrict -Mwarnings fallback
    real_which = shutil.which
    monkeypatch.setattr(
        "control_plane.tools.toolchains.perl_adapter.shutil.which",
        lambda name: None if name in {"prove", "perlcritic", "cpanm"} else real_which(name),
    )

    dep_skip = adapter.install_dependencies(ws)
    assert dep_skip.passed is True
    assert dep_skip.structured["skipped"] is True

    ut_fallback = adapter.unit_test(ws, target="tests")
    assert ut_fallback.passed is True
    assert ut_fallback.structured["runner"] == "perl"

    sa_ok = adapter.static_analysis(ws)
    assert sa_ok.passed is True
    assert sa_ok.structured["fallback"] == "perl_strict_warnings_syntax"

    # Undeclared global fails -Mstrict static analysis even without `use strict;` in file
    ws.write_text(
        "lib/Audit/Bad.pm",
        "package Audit::Bad;\nsub broken { $undeclared_global = 42; return $undeclared_global; }\n1;\n",
    )
    sa_bad = adapter.static_analysis(ws)
    assert sa_bad.passed is False

