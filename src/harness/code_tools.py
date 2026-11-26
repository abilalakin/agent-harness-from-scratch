"""A tool that runs a script the model wrote.

The script runs as a separate process in the data folder, with a time limit and a
memory limit. HARNESS_SANDBOX picks how: "none" is a plain subprocess (unsafe),
"bwrap" is the same inside a bubblewrap sandbox.
"""

import os
import resource
import subprocess
import sys
from pathlib import Path

from harness.file_tools import MISSING_DATA_HINT, size_kb
from harness.tools import MAX_TOOL_OUTPUT, Tool, cap_output

TIMEOUT_SECONDS = 30
MEMORY_LIMIT_BYTES = 1024**3  # 1 GiB
OUT_DIR = "out"  # inside the data folder, so the file tools can read the results
BWRAP = "bwrap"

# Pandas only imports under the memory limit with one math thread.
_THREAD_CAPS = {"OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"}


class SandboxError(Exception):
    """The sandbox cannot be set up safely."""


def python_roots() -> list[Path]:
    """The Python installs behind the venv's interpreter, following every symlink.

    A venv's python is a symlink, often into an alias folder that is itself a link to the real
    install. Each install root on that chain is mounted read-only, and nothing wider.
    """
    candidates = []
    path = Path(sys.executable)
    seen = set()
    while path.is_symlink() and path not in seen:
        seen.add(path)
        target = path.readlink()
        path = Path(os.path.normpath(target if target.is_absolute() else path.parent / target))
        candidates.append(path.parent.parent)  # <root>/bin/pythonX.Y
    candidates.append(Path(sys.base_prefix))
    # The venv and /usr are mounted anyway, so only installs outside both count.
    venv, usr = Path(sys.prefix), Path("/usr")
    roots: list[Path] = []
    for root in candidates:
        if root not in (venv, usr) and venv not in root.parents and usr not in root.parents and root not in roots:
            roots.append(root)
    return roots


def check_python_root(root: Path, data: Path) -> None:
    """Only a folder that is a Python install may be mounted, and never one above the home or data folder."""
    home = Path.home()
    if root == home or root in home.parents or root in data.parents:
        raise SandboxError(f"refusing to mount {root} into the sandbox")
    if not any((p / "os.py").is_file() for p in (root / "lib").glob("python*")):
        raise SandboxError(f"{root} is not a Python install (no lib/pythonX.Y/os.py)")


def _limit_memory() -> None:
    """Runs in the child just before the script starts."""
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY_LIMIT_BYTES, MEMORY_LIMIT_BYTES))


def _plain_command(code: str) -> list[str]:
    # -I: no PYTHONPATH, no user site-packages, no imports from the current folder.
    return [sys.executable, "-I", "-c", code]


def _bwrap_command(data_dir: Path, code: str) -> list[str]:
    """The same Python call, inside a bubblewrap sandbox. See docs/steps/07-sandbox.md for each flag."""
    data = data_dir.resolve()
    roots = python_roots()
    for root in roots:
        check_python_root(root, data)
    # A symlink per data entry, because models write both legacy/x.xlsx and data/legacy/x.xlsx.
    entries = [e.name for e in data.iterdir() if e.name != "data"]  # /sandbox/data is the mount itself
    links = [arg for name in entries for arg in ("--symlink", f"data/{name}", f"/sandbox/{name}")]
    return [
        BWRAP,
        "--ro-bind", "/usr", "/usr",
        "--symlink", "usr/lib", "/lib",
        "--symlink", "usr/lib64", "/lib64",
        "--symlink", "usr/bin", "/bin",
        "--proc", "/proc",
        "--dev", "/dev",
        "--tmpfs", "/tmp",  # fresh and empty, gone after the run
        *(arg for root in roots for arg in ("--ro-bind", str(root), str(root))),
        "--ro-bind", sys.prefix, sys.prefix,
        "--tmpfs", "/sandbox",
        "--ro-bind", str(data), "/sandbox/data",
        "--bind", str(data / OUT_DIR), f"/sandbox/data/{OUT_DIR}",  # the only writable place
        *links,
        "--remount-ro", "/sandbox",
        "--unshare-all",  # no network, no other processes
        "--die-with-parent",  # the timeout kills bwrap, and the script with it
        "--new-session",  # no access to the terminal
        "--clearenv",
        "--setenv", "HOME", "/tmp",
        *(arg for name, value in _THREAD_CAPS.items() for arg in ("--setenv", name, value)),
        "--chdir", "/sandbox",
        "--",
        sys.executable, "-I", "-c", code,
    ]


def _sandbox_error(detail: str) -> str:
    return (
        f"Error: the sandbox could not start: {detail}. Install bubblewrap, "
        "or set HARNESS_SANDBOX=none to run scripts without a sandbox (unsafe)."
    )


def _snapshot(out_dir: Path) -> dict[str, tuple[float, int]]:
    """Relative path -> (mtime, size) of every file under out/, to spot new and changed files."""
    files = {}
    for p in out_dir.rglob("*"):
        if p.is_file():
            stat = p.stat()
            files[str(p.relative_to(out_dir))] = (stat.st_mtime, stat.st_size)
    return files


def run_python(data_dir: Path, code: str, sandbox: str = "bwrap") -> str:
    """Run `code` with the data folder as its working directory. Returns what it printed and wrote."""
    if not data_dir.is_dir():
        raise ValueError(MISSING_DATA_HINT)  # run_tool_call turns this into an Error: line
    out_dir = data_dir / OUT_DIR
    if out_dir.is_symlink():  # a link would make the writable bind point somewhere else
        return f"Error: data/{OUT_DIR} is a symlink. Make it a real folder."
    out_dir.mkdir(exist_ok=True)
    before = _snapshot(out_dir)

    # Fail closed: a typo must not mean "no sandbox".
    try:
        if sandbox == "bwrap":
            command = _bwrap_command(data_dir, code)
        elif sandbox == "none":
            command = _plain_command(code)
        else:
            raise ValueError(f"unknown sandbox mode {sandbox!r}: use bwrap or none")
    except SandboxError as e:
        return _sandbox_error(str(e))
    env = {"HOME": os.environ.get("HOME", "/tmp"), "PATH": os.environ.get("PATH", ""), **_THREAD_CAPS}
    try:
        done = subprocess.run(
            command,
            cwd=data_dir,
            env=env,
            capture_output=True,  # reads both pipes, so a chatty script never blocks
            text=True,
            timeout=TIMEOUT_SECONDS,
            preexec_fn=_limit_memory,
        )
        stdout, stderr, code_ = done.stdout, done.stderr, done.returncode
    except FileNotFoundError as e:  # bwrap is not installed
        return _sandbox_error(str(e))
    except subprocess.TimeoutExpired as e:
        partial_out = (e.stdout or b"").decode(errors="replace")  # bytes even with text=True
        note = f"Error: the script ran longer than {TIMEOUT_SECONDS} seconds and was stopped."
        if partial_out:
            note += f"\nOutput before that:\n{cap_output(partial_out, MAX_TOOL_OUTPUT // 2)}"
        return note

    if sandbox == "bwrap" and code_ != 0 and stderr.startswith("bwrap:"):  # bwrap failed before Python ran
        return _sandbox_error(stderr.strip())

    # An error line first, like every other tool, so the model sees the failure before the output.
    parts = [f"Error: the script exited with code {code_}"] if code_ != 0 else []
    # Half the output budget each, so the whole result fits under the tool cap.
    if stdout:
        parts.append(cap_output(stdout, MAX_TOOL_OUTPUT // 2).rstrip("\n"))
    if stderr:
        parts.append("[stderr]\n" + cap_output(stderr, MAX_TOOL_OUTPUT // 2).rstrip("\n"))
    for name, stat in sorted(_snapshot(out_dir).items()):
        if before.get(name) != stat:
            parts.append(f"[wrote {OUT_DIR}/{name} ({size_kb(stat[1])} KB)]")
    if not parts:
        return "(no output)"
    return "\n".join(parts) + "\n"


def make_code_tools(data_dir: Path, sandbox: str) -> list[Tool]:
    """The run_python tool, or nothing when the sandbox setting is "off"."""
    if sandbox == "off":
        return []

    def run(code: str) -> str:
        # The sandbox mode is fixed here, so the model chooses only the code.
        return run_python(data_dir, code, sandbox)

    return [
        Tool(
            name="run_python",
            description=(
                "Run a short Python script over the data folder and get its output. Use it for work that does "
                "not fit in a reply: counting, grouping, de-duplicating, comparing whole files or tables. "
                "pandas, openpyxl, pypdf and sqlite3 are available. The working directory is the data folder: "
                "open files with the same relative paths as the other tools, like legacy/customers_export.xlsx. "
                "Write result files only to out/. Print what you want to see."
            ),
            parameters={
                "type": "object",
                "properties": {"code": {"type": "string", "description": "The Python script to run"}},
                "required": ["code"],
            },
            fn=run,
        )
    ]
