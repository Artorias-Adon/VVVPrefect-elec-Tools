"""Run the complete suite in separate processes to reset Qt application state."""

import re
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
PROCESS_BOUNDARIES = {"tests.test_modbus_slave", "tests.test_simulator"}
SUMMARY = re.compile(r"^Ran (\d+) tests? in .+\n\nOK(?: \(.*\))?$", re.MULTILINE)


def main():
    modules = [
        ".".join(path.relative_to(ROOT).with_suffix("").parts)
        for path in sorted((ROOT / "tests").glob("test_*.py"))
    ]
    splits = [index for index, name in enumerate(modules) if name in PROCESS_BOUNDARIES]
    boundaries = [0, *splits, len(modules)]
    total = 0
    passed = True
    for start, end in zip(boundaries, boundaries[1:]):
        names = modules[start:end]
        print(f"Tests: {names[0]} through {names[-1]}", flush=True)
        try:
            result = subprocess.run(
                [sys.executable, "-m", "unittest", *names],
                cwd=ROOT,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf-8",
                errors="replace",
                timeout=420,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            print((exc.stdout or b"").decode("utf-8", errors="replace"))
            print("This test process timed out.", flush=True)
            passed = False
            continue
        print(result.stdout, end="", flush=True)
        summary = SUMMARY.search(result.stdout)
        # PySide can crash during final cleanup after a complete Windows run.
        teardown_crash = sys.platform == "win32" and (result.returncode & 0xFFFFFFFF) == 0xC0000409
        if summary and (result.returncode == 0 or teardown_crash):
            total += int(summary.group(1))
        else:
            passed = False
    print(f"{total} tests completed in passing batches.")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
