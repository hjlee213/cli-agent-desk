"""Run the unittest suite in parallel worker processes (stdlib only).

    python3 tests/run_parallel.py        # 2 workers
    python3 tests/run_parallel.py -j 3   # any number of workers

Each worker discovers the suite exactly as ``python3 -m unittest discover -s tests`` does and runs
only its share. Shares are whole TestCase classes, so a class's setUpClass runs in one worker.
The parent checks that every discovered test was started exactly once, so a test cannot be
dropped or run twice. Each worker gets its own XDG_* dirs and TMUX_TMPDIR under a
fresh temp directory, so tmux sockets and files never clash with the user's tmux servers.
"""

from __future__ import annotations

import argparse
import collections
import glob
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS_DIR)
# Variables the desk sets in tmux panes; children must not inherit them from this shell.
DROP_ENV = ("CLI_AGENT_DESK_CLI_IN_TMUX", "TMUX", "TMUX_PANE", "CLAUDE_CONFIG_DIR")
# Seconds per module, measured once on a loaded phone: the real tmux modules dominate the run.
# Only used to balance the split. A module not listed is weighted by its test count, so every
# discovered test still runs; a stale entry just makes the split less even.
MODULE_SECONDS = {
    "test_tmux_integration": 186,
    "test_single_desk_integration": 140,
    "test_restart_integration": 138,
    "test_bottom_layout_integration": 103,
    "test_collapse_integration": 69,
    "test_layout_integration": 41,
    "test_tmux_resize_integration": 29,
}
DEFAULT_SECONDS_PER_TEST = 0.05


def _prepare_path() -> None:
    # Plain ``python3 -m unittest`` runs with the repo root on sys.path; this script runs from tests/.
    if ROOT not in sys.path:
        sys.path.insert(0, ROOT)


def _leaves(suite: unittest.TestSuite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _leaves(item)
        else:
            yield item


def discover() -> list[unittest.TestCase]:
    """Every test that ``unittest discover -s tests`` finds, in the same order."""
    suite = unittest.TestLoader().discover(start_dir=TESTS_DIR, top_level_dir=TESTS_DIR)
    return list(_leaves(suite))


def _class_key(test: unittest.TestCase) -> str:
    cls = type(test)
    return f"{cls.__module__}.{cls.__qualname__}"


def partition(tests: list[unittest.TestCase], jobs: int) -> list[list[str]]:
    """Split whole classes into ``jobs`` buckets of similar expected time (largest class first, lightest bucket next)."""
    by_class: dict[str, list[unittest.TestCase]] = collections.defaultdict(list)
    for test in tests:
        by_class[_class_key(test)].append(test)
    per_module = collections.Counter(type(t).__module__ for t in tests)

    def weight(group: list[unittest.TestCase]) -> float:
        module = type(group[0]).__module__
        if module in MODULE_SECONDS:
            return MODULE_SECONDS[module] * len(group) / per_module[module]
        return len(group) * DEFAULT_SECONDS_PER_TEST

    buckets: list[list[str]] = [[] for _ in range(jobs)]
    loads = [0.0] * jobs
    for key, group in sorted(by_class.items(), key=lambda kv: (-weight(kv[1]), kv[0])):
        lightest = min(range(jobs), key=lambda j: (loads[j], j))
        buckets[lightest].extend(t.id() for t in group)
        loads[lightest] += weight(group)
    return buckets


class _Recorder(unittest.TextTestResult):
    """TextTestResult that also remembers each started test id, for the exactly-once check."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.started: list[str] = []

    def startTest(self, test: unittest.TestCase) -> None:
        self.started.append(test.id())
        super().startTest(test)


def run_worker(ids_path: str, result_path: str) -> int:
    _prepare_path()
    with open(ids_path, encoding="utf-8") as fh:
        wanted = set(json.load(fh))
    tests = [t for t in discover() if t.id() in wanted]
    suite = unittest.TestSuite(tests)
    result = unittest.TextTestRunner(resultclass=_Recorder, verbosity=2, stream=sys.stdout).run(suite)
    data = {
        "ran": result.testsRun,
        "started": result.started,
        "failures": [[t.id(), tb] for t, tb in result.failures],
        "errors": [[t.id(), tb] for t, tb in result.errors],
        "skipped": [[t.id(), reason] for t, reason in result.skipped],
        "unexpected_successes": [t.id() for t in result.unexpectedSuccesses],
    }
    with open(result_path, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    return 0 if result.wasSuccessful() else 1


def _temp_root() -> str | None:
    # Short path under $PREFIX/tmp keeps tmux socket paths below the 108-byte unix limit.
    tmp = os.path.join(os.environ.get("PREFIX", "/data/data/com.termux/files/usr"), "tmp")
    return tmp if os.path.isdir(tmp) else None


def worker_env(wdir: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in DROP_ENV and not k.startswith("XDG_")}
    dirs = {
        "XDG_CONFIG_HOME": os.path.join(wdir, "cfg"),
        "XDG_CACHE_HOME": os.path.join(wdir, "cache"),
        "XDG_DATA_HOME": os.path.join(wdir, "data"),
        "XDG_STATE_HOME": os.path.join(wdir, "state"),
        "XDG_RUNTIME_DIR": os.path.join(wdir, "run"),
        "TMUX_TMPDIR": os.path.join(wdir, "t"),
    }
    for path in dirs.values():
        os.makedirs(path, exist_ok=True)
    os.chmod(dirs["XDG_RUNTIME_DIR"], 0o700)
    env.update(dirs)
    return env


def _stop_tmux_servers(tmux_dir: str) -> None:
    """Kill only the tmux servers started under this run's private TMUX_TMPDIR."""
    for path in glob.glob(os.path.join(tmux_dir, "tmux-*", "*")):
        try:
            if not stat.S_ISSOCK(os.stat(path).st_mode):
                continue
            subprocess.run(["tmux", "-S", path, "kill-server"], capture_output=True, timeout=10, check=False)
        except (OSError, subprocess.SubprocessError):
            pass


def _load() -> str:
    """The 1/5/15-minute load averages from ``uptime`` (os.getloadavg and /proc/loadavg are not usable here)."""
    try:
        out = subprocess.run(["uptime"], capture_output=True, text=True, timeout=5, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return "n/a"
    return out.rsplit("load average:", 1)[-1].strip() if "load average:" in out else "n/a"


def _print_list(title: str, items: list[tuple[str, str]]) -> None:
    for name, text in sorted(items):
        print(f"\n{title}: {name}\n{text.rstrip()}")


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if argv[:1] == ["--worker"]:  # internal: run one share of the suite
        return run_worker(argv[1], argv[2])

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("-j", "--jobs", type=int, default=2, help="number of worker processes (default 2)")
    args = parser.parse_args(argv)
    if args.jobs < 1:
        parser.error("--jobs must be at least 1")

    _prepare_path()
    os.chdir(ROOT)
    start = time.monotonic()
    print(f"load average before: {_load()}")
    tests = discover()
    expected = [t.id() for t in tests]
    buckets = partition(tests, args.jobs)

    base = tempfile.mkdtemp(prefix="pt", dir=_temp_root())
    procs: list[subprocess.Popen] = []
    logs = []
    try:
        for i, ids in enumerate(buckets):
            wdir = os.path.join(base, f"w{i}")
            os.makedirs(wdir)
            ids_path = os.path.join(wdir, "ids.json")
            with open(ids_path, "w", encoding="utf-8") as fh:
                json.dump(ids, fh)
            log = open(os.path.join(wdir, "log.txt"), "w", encoding="utf-8")
            logs.append(log)
            cmd = [sys.executable, os.path.abspath(__file__), "--worker", ids_path, os.path.join(wdir, "result.json")]
            procs.append(subprocess.Popen(cmd, cwd=ROOT, env=worker_env(wdir), stdout=log, stderr=subprocess.STDOUT))
        print(f"{len(tests)} tests in {len(buckets)} workers: " + ", ".join(str(len(b)) for b in buckets))

        pending = set(range(len(procs)))
        rcs: dict[int, int] = {}
        while pending:
            for i in sorted(pending):
                rc = procs[i].poll()
                if rc is not None:
                    rcs[i] = rc
                    pending.discard(i)
                    print(f"worker {i} finished at {time.monotonic() - start:.1f}s (exit {rc})")
            if pending:
                time.sleep(0.5)

        total = {"ran": 0, "failures": [], "errors": [], "skipped": 0, "unexpected": []}
        started: collections.Counter = collections.Counter()
        problems: list[str] = []
        for i in range(len(procs)):
            result_path = os.path.join(base, f"w{i}", "result.json")
            if not os.path.exists(result_path):
                with open(os.path.join(base, f"w{i}", "log.txt"), encoding="utf-8", errors="replace") as fh:
                    tail = fh.read().splitlines()[-30:]
                problems.append(f"worker {i} crashed (exit {rcs[i]}); last lines of its log:\n" + "\n".join(tail))
                continue
            with open(result_path, encoding="utf-8") as fh:
                data = json.load(fh)
            total["ran"] += data["ran"]
            total["failures"] += [tuple(x) for x in data["failures"]]
            total["errors"] += [tuple(x) for x in data["errors"]]
            total["skipped"] += len(data["skipped"])
            total["unexpected"] += data["unexpected_successes"]
            started.update(data["started"])

        expected_set = set(expected)
        missing = [t for t in expected if started[t] == 0]
        dupes = sorted(t for t, n in started.items() if n > 1)
        extra = sorted(t for t in started if t not in expected_set)
        if missing:
            problems.append(f"{len(missing)} discovered tests were not run, e.g. {missing[:5]}")
        if dupes:
            problems.append(f"{len(dupes)} tests ran more than once, e.g. {dupes[:5]}")
        if extra:
            problems.append(f"{len(extra)} tests ran that discovery did not list, e.g. {extra[:5]}")

        _print_list("FAIL", total["failures"])
        _print_list("ERROR", total["errors"])
        for item in total["unexpected"]:
            print(f"\nUNEXPECTED SUCCESS: {item}")
        for problem in problems:
            print(f"\nPROBLEM: {problem}")

        wall = time.monotonic() - start
        print(f"\nRan {total['ran']} tests in {wall:.1f}s wall with {len(procs)} workers "
              f"(load average after: {_load()})")
        bad = len(total["failures"]) + len(total["errors"]) + len(total["unexpected"]) + len(problems)
        status = []
        if total["failures"]:
            status.append(f"failures={len(total['failures'])}")
        if total["errors"]:
            status.append(f"errors={len(total['errors'])}")
        if total["unexpected"]:
            status.append(f"unexpected_successes={len(total['unexpected'])}")
        if total["skipped"]:
            status.append(f"skipped={total['skipped']}")
        if problems:
            status.append(f"problems={len(problems)}")
        print(("FAILED (" + ", ".join(status) + ")") if bad else
              ("OK (" + ", ".join(status) + ")" if status else "OK"))
        return 1 if bad else 0
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        for log in logs:
            log.close()
        for i in range(len(procs)):
            _stop_tmux_servers(os.path.join(base, f"w{i}", "t"))
        shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
