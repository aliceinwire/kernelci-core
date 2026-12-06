# SPDX-License-Identifier: LGPL-2.1-or-later
"""Record legacy kselftest suite exit statuses around recursive make calls.

Used as MAKE by the top-level selftests Makefile. Only its direct suite
invocations are recorded; nested makes and feature probes retain their
normal semantics. This file is also staged as a standalone build helper.
"""

import os
import subprocess
import sys


def _make_arguments(directory, args):
    """Find the working directory and goals in a recursive make command."""
    goals = []
    args = iter(args)
    for arg in args:
        if arg in ("-C", "--directory"):
            directory = os.path.join(directory, next(args, ""))
        elif arg.startswith("--directory="):
            directory = os.path.join(directory, arg.split("=", 1)[1])
        elif arg.startswith("-C"):
            directory = os.path.join(directory, arg[2:])
        elif arg in (
            "-f",
            "--file",
            "--makefile",
            "-I",
            "--include-dir",
            "-o",
            "--old-file",
            "--assume-old",
            "-W",
            "--what-if",
            "--new-file",
            "--assume-new",
            "--eval",
        ):
            next(args, None)
        elif arg == "--":
            goals.extend(value for value in args if "=" not in value)
        elif not arg.startswith("-") and "=" not in arg:
            goals.append(arg)
    return directory, goals


def _suite_request(source, args):
    """Identify a direct suite build/install call without changing its args."""
    source = os.path.realpath(source)
    if os.path.realpath(os.getcwd()) != source:
        return None

    directory, goals = _make_arguments(source, args)
    suite = os.path.relpath(os.path.realpath(directory), source)
    if suite == "." or suite == ".." or suite.startswith("../"):
        return None
    # The default goal of a suite is its build. Commands such as clean and
    # emit_tests do not establish a successful build or installation.
    phases = set(goals) if goals else {"all"}
    if not phases <= {"all", "install"}:
        return None
    return suite, sorted(phases)


def main(argv=None):
    """Run make and append one record per requested suite phase."""
    source, report, *args = sys.argv[1:] if argv is None else argv
    request = _suite_request(source, args)
    environment = None
    if request is not None:
        environment = os.environ.copy()
        # TuxMake uses make -i for installation so it can package partial
        # results. Do not let that inherited flag hide a suite's failures.
        # GNU make stores short flags in the first word; leave jobserver
        # options and escaped variable assignments in the rest untouched.
        for variable in ("MAKEFLAGS", "MFLAGS"):
            flags, separator, rest = environment.get(variable, "").partition(
                " "
            )
            if flags.lstrip("-").isalpha():
                flags = flags.replace("i", "")
                if flags == "-":
                    flags = ""
                environment[variable] = flags + separator + rest
    # GNU make leaves jobserver descriptors open for recursive recipes.
    # Preserve them through the wrapper so parallel builds keep working.
    result = subprocess.run(
        ["make", *args], close_fds=False, env=environment
    ).returncode
    status = 128 - result if result < 0 else result
    if request is not None:
        suite, phases = request
        records = "".join(f"{phase}\t{suite}\t{status}\n" for phase in phases)
        try:
            # One append keeps records together when suites run in parallel.
            with open(report, "ab", buffering=0) as stream:
                stream.write(records.encode("utf-8"))
        except OSError as error:
            print(f"kselftest: cannot record {suite}: {error}", file=sys.stderr)
            return status or 2
    return status


if __name__ == "__main__":
    sys.exit(main())
