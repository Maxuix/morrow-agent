"""Child process for the frozen pytest grader. Stdout is diagnostic only."""

import json
import sys
from pathlib import Path

import pytest


class Results:
    def __init__(self, workspace):
        self.schema_version = 2
        self.workspace = Path(workspace).resolve()
        self.selected = []
        self.phases = []
        self.collection_errors = []
        self.collection_diagnostics = []

    def pytest_collection_finish(self, session):
        self.selected = [item.nodeid for item in session.items]

    def pytest_runtest_logreport(self, report):
        self.phases.append([report.nodeid, report.when, report.outcome])

    def pytest_exception_interact(self, node, call, report):
        if isinstance(report, pytest.CollectReport):
            error = call.excinfo.value
            error = error.__cause__ or error
            self.collection_errors.append(
                [report.nodeid, type(error).__name__, getattr(error, "name", None)]
            )
            paths = set()
            seen = set()
            current = call.excinfo.value
            while current is not None and id(current) not in seen:
                seen.add(id(current))
                for name in (getattr(current, "filename", None), getattr(current, "path", None)):
                    if name:
                        paths.add(str(name))
                trace = current.__traceback__
                while trace is not None:
                    paths.add(trace.tb_frame.f_code.co_filename)
                    trace = trace.tb_next
                current = current.__cause__ or current.__context__
            relative = []
            for name in paths:
                path = Path(name).resolve()
                if path.is_relative_to(self.workspace):
                    relative.append(path.relative_to(self.workspace).as_posix())
            self.collection_diagnostics.append(
                {"nodeid": report.nodeid, "paths": sorted(set(relative))}
            )


if __name__ == "__main__":
    workspace, report, config, *selection = sys.argv[1:]
    sys.path[:0] = [str(Path(workspace) / name) for name in ("src", "tests")]
    results = Results(workspace)
    status = pytest.main(
        [
            "-p",
            "pytest_asyncio.plugin",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:faulthandler",
            "-c",
            config,
            "--rootdir",
            workspace,
            "--confcutdir",
            workspace,
            "--strict-config",
            "-q",
            "-m",
            "not live",
            *selection,
        ],
        plugins=[results],
    )
    with Path(report).open("x", encoding="utf-8") as stream:
        json.dump(
            {k: v for k, v in vars(results).items() if k != "workspace"}, stream, sort_keys=True
        )
    sys.exit(status)
