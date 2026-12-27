"""Run a fixed local test capability over an exact read-only project snapshot."""
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from .development import reject
from .sandbox_test import PYTHON, PYTHON_RUNTIME, PYTHON_SHA256, RUNTIME_DENIED, _digest

CODEX_SHA256 = "9e7c59c05cc1ce5677b1f94e835b2ac038ca3be14504e78d558eacdb0ea3f55d"
_DISCOVERY_ARGS = ("-I", "-S", "-B", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")
PYTHON_DISCOVERY = (PYTHON.as_posix(), *_DISCOVERY_ARGS)
_SYSTEM_ENV = frozenset({
    "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "PATHEXT", "OS", "COMSPEC", "USERNAME",
    "USERPROFILE", "LOCALAPPDATA", "PROGRAMDATA", "PUBLIC", "APPDATA",
})


@dataclass(frozen=True)
class ProjectTestSandbox:
    binary: Path
    control_root: Path
    local_python: Path | None = None
    local_python_sha256: str | None = None

    @property
    def discovery(self):
        return ((self.local_python or PYTHON).as_posix(), *_DISCOVERY_ARGS)

    def runtime_entries(self):
        if self.local_python is None:
            return PYTHON_RUNTIME, RUNTIME_DENIED
        from loommode.host.ownership import _check_namespace

        root = self.local_python.parent
        mandatory = ('python.exe', 'python313.dll', 'Lib', 'DLLs')
        optional = ('python3.dll', 'vcruntime140.dll', 'vcruntime140_1.dll', 'zlib.dll')
        files = tuple(root / name for name in (*mandatory, *optional) if (root / name).exists())
        for path in (*files, root / 'Lib' / 'site-packages', root / 'Lib' / 'ensurepip'):
            _check_namespace(path)
        if (self.local_python.name.casefold() != 'python.exe'
                or not (root / 'python313.dll').is_file()
                or not all((root / name).is_dir() for name in ('Lib', 'DLLs'))
                or any(not entry.is_file() for entry in files if entry.name not in {'Lib', 'DLLs'})):
            raise reject("use an installed Windows CPython 3.13 base runtime")
        return files, (root / 'Lib' / 'site-packages', root / 'Lib' / 'ensurepip')

    def validate(self, spec):
        if os.name != "nt" or spec.cwd != "." or spec.argv != self.discovery:
            raise reject("use the qualified Windows Python discovery test capability")
        self.runtime_entries()
        python = self.local_python or PYTHON
        python_sha256 = self.local_python_sha256 if self.local_python is not None else PYTHON_SHA256
        for path, expected in ((self.binary, CODEX_SHA256), (python, python_sha256)):
            try:
                with path.open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                        raise reject("local test launcher or interpreter identity changed")
            except OSError as exc:
                raise reject("qualified local test launcher or interpreter is unavailable") from exc

    def run(self, spec, files, expected_sources):
        from .test_runner import FixedTestRunner, test_isolation

        self.validate(spec)
        self.control_root.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="isolate-", dir=self.control_root) as directory:
            root = Path(directory)
            snapshot, home, temporary = (root / name for name in ("src", "home", "tmp"))
            for path in (snapshot, home, temporary):
                path.mkdir()
            for relative, digest in expected_sources.items():
                data = files.managed_bytes(relative)
                if hashlib.sha256(data).hexdigest() != digest:
                    raise reject("authorized source changed before the test snapshot")
                target = snapshot / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            plan = ProjectTestPlan(self, spec, snapshot, home, temporary,
                                   _digest(expected_sources))
            with test_isolation({spec.test_id: plan}):
                return FixedTestRunner(snapshot, (spec,), require_isolation=True).run(
                    spec.test_id, require_cleanup=True)


@dataclass(frozen=True)
class ProjectTestPlan:
    sandbox: ProjectTestSandbox
    spec: object
    cwd: Path
    home: Path
    temporary: Path
    source_sha256: str

    def validate(self, spec, cwd):
        if spec != self.spec or self.cwd != cwd:
            raise reject("project test identity differs from the approved snapshot")
        self.sandbox.validate(spec)

    @property
    def environment(self):
        result = {key: value for key, value in os.environ.items() if key.upper() in _SYSTEM_ENV}
        result.update(CODEX_HOME=str(self.home), TEMP=str(self.temporary), TMP=str(self.temporary),
                      PATH=str(self.sandbox.binary.parent) + os.pathsep +
                      str(Path(result["SYSTEMROOT"]) / "System32"))
        return tuple(sorted(result.items()))

    @property
    def argv(self):
        profile = "loommode_project_test"
        options = {
            "windows.sandbox": "mxc", "default_permissions": profile,
            "check_for_update_on_startup": False, "features.prefer_mxc": False,
            "features.network_proxy": False, "analytics.enabled": False, "feedback.enabled": False,
            "permissions." + profile + ".network.enabled": False,
        }
        files = {":minimal": "read", str(self.sandbox.binary): "read", str(self.cwd): "read",
                 str(self.temporary): "write", str(self.home): "deny"}
        runtime, denied = self.sandbox.runtime_entries()
        files.update({str(Path(p).resolve()): "read" for p in runtime})
        files.update({str(Path(p).resolve()): "deny" for p in denied})
        filesystem = "{ " + ", ".join(f"{json.dumps(k)} = {json.dumps(v)}" for k, v in files.items()) + " }"
        prefix = [str(self.sandbox.binary)]
        for key, value in options.items():
            prefix.extend(("-c", key + "=" + json.dumps(value)))
        prefix.extend(("-c", "permissions." + profile + ".filesystem=" + filesystem))
        # -I excludes cwd and user configuration. Add only this disposable,
        # read-only snapshot so ordinary project imports work during discovery.
        entry = (
            "import sys, unittest\n"
            "sys.path.insert(0, " + repr(str(self.cwd)) + ")\n"
            "run = unittest.main(module=None, exit=False)\n"
            "executed = run.result.testsRun - len(run.result.skipped)\n"
            "if not executed: print('No discovered test executed.', file=sys.stderr)\n"
            "raise SystemExit(0 if executed and run.result.wasSuccessful() else 1)\n"
        )
        return (*prefix, "sandbox", "--permission-profile", profile, "--sandbox-state-disable-network",
                "--cd", str(self.cwd), "--", *self.spec.argv[:4], "-c", entry, *self.spec.argv[6:])

    def evidence(self):
        value = {"isolation": "FIXED_CODEX_MXC_PROJECT_SNAPSHOT_NO_NETWORK",
                 "cwd": str(self.cwd), "argv": list(self.argv),
                 "test_id": self.spec.test_id, "spec_sha256": _digest(asdict(self.spec)),
                 "source_sha256": self.source_sha256,
                 "binary_sha256": CODEX_SHA256,
                 "python_sha256": self.sandbox.local_python_sha256 or PYTHON_SHA256,
                 "control_directory": str(self.sandbox.control_root / "receipts")}
        return {**value, "plan_sha256": _digest(value)}
