"""
CoderSandbox — File-Capable Execution Engine for the Coder Agent
=================================================================
A deliberate extension of JarvisCore's sandboxing model that grants
file system and subprocess access, scoped to a controlled workspace.

Design principles:
  - The existing SandboxExecutor blocks `open` for *API agents* (correct).
  - This sandbox *intentionally opens* file + subprocess access for the
    Coder agent only. The security boundary is the workspace directory
    and the bash allow-list, not Python builtins.
  - Result contract: always returns a CoderResult with structured output
    including file paths, git state, stdout, and errors.
  - Same repair & timeout guarantees as SandboxExecutor.

Output contract (result variable in generated code):
    result = {
        "success": bool,
        "files_created": [str],   # absolute paths written
        "files_modified": [str],  # absolute paths modified
        "git_branch": str | None, # branch name if git ops performed
        "stdout": str,            # captured print() output
        "data": Any,              # any structured return data
        "error": str | None,
    }
"""
import asyncio
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from jarviscore.config.paths import runtime_path

logger = logging.getLogger(__name__)


def _user_site_environment() -> Dict[str, str]:
    """Give the scrubbed child the parent's user site-packages, and nothing else.

    The child's HOME is the workspace, so Python would otherwise look for user
    packages there: a `pip install --user` of JarvisCore could not import its
    own dependencies, and code could plant packages for later runs. Pointing
    PYTHONUSERBASE at the parent's (read-only under confinement) user base, or
    disabling user site when the parent has none, mirrors the parent exactly.
    """
    import site

    user_site = site.getusersitepackages() if site.ENABLE_USER_SITE else None
    if user_site and user_site in sys.path:
        return {"PYTHONUSERBASE": site.getuserbase()}
    return {"PYTHONNOUSERSITE": "1"}


# ─────────────────────────────────────────────────────────────────
# Result Model
# ─────────────────────────────────────────────────────────────────

class _SealedEnviron(dict):
    """The process environment, withheld from generated code.

    Empty rather than absent so ordinary lookups return nothing instead of
    crashing, and explicit about why on any attempt to read a name.
    """

    def __getitem__(self, key):
        raise KeyError(
            f"{key!r}: the process environment is not readable from here. "
            "Credentials are attached by nexus_call outside the sandbox, so "
            "nothing in here needs them."
        )


class _SealedOS:
    """`os` with the environment withheld from the injected namespace.

    The real module handed generated code NEXUS_ENCRYPTION_KEY, the key the
    credential vault is encrypted with, alongside every other secret this process
    holds, and an agent duly listed them into a user-facing answer.

    This is a guard rail, not a boundary: the sandbox executes in-process, so
    `import os` still reaches the real environment. Closing that needs the
    generated code to run somewhere without the secrets, which is process
    isolation, not a namespace substitution.
    """

    environ = _SealedEnviron()
    environb = _SealedEnviron()

    @staticmethod
    def getenv(key, default=None):
        return default

    @staticmethod
    def putenv(*args, **kwargs):
        raise PermissionError("The process environment cannot be changed from here.")

    def __getattr__(self, name):
        return getattr(os, name)


@dataclass
class CoderResult:
    """Structured result from a CoderSandbox execution."""
    success: bool
    files_created: List[str] = field(default_factory=list)
    files_modified: List[str] = field(default_factory=list)
    git_branch: Optional[str] = None
    stdout: str = ""
    data: Any = None
    error: Optional[str] = None
    error_type: Optional[str] = None
    execution_time: float = 0.0
    artifacts: List[Dict[str, Any]] = field(default_factory=list)
    #: What the credential boundary refused, if it refused. Recorded there rather
    #: than read back out of a message, because generated code catches broadly and
    #: a stringified exception loses the only reliable statement of what happened.
    access_failure: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict:
        return {
            "success": self.success,
            "files_created": self.files_created,
            "files_modified": self.files_modified,
            "git_branch": self.git_branch,
            "stdout": self.stdout,
            "data": self.data,
            "error": self.error,
            "error_type": self.error_type,
            "access_failure": self.access_failure,
            "execution_time": self.execution_time,
            "artifacts": self.artifacts,
        }


# ─────────────────────────────────────────────────────────────────
# Bash Allow-List
# ─────────────────────────────────────────────────────────────────

# Commands the Coder is permitted to run via bash_exec().
# Anything not in this list raises PermissionError.
_BASH_ALLOW_LIST = {
    # Git operations — the primary use case
    "git",
    # Package/file utilities
    "pip", "pip3",
    "cp", "mv", "mkdir", "rm", "ls", "cat", "echo", "touch",
    "find", "grep", "sed", "awk", "sort", "uniq", "head", "tail", "wc", "pwd",
    # Format / convert utilities
    "pandoc", "convert", "ffmpeg", "magick",
    # Node/npm for frontend work
    "npm", "npx", "node",
    # Python itself (for running sub-scripts)
    "python", "python3",
    # curl for quick HTTP (auth-free only — no token flags validated here)
    "curl",
}

# Hard-blocked regardless of allow-list (defense in depth)
_BASH_DENY_PATTERNS = [
    r"rm\s+-rf\s+/",       # rm -rf /
    r">\s*/dev/sd",         # overwrite block devices
    r"chmod\s+777",         # world-writable
    r"sudo",                # privilege escalation
    r"&&\s*rm",             # chained delete after another command
    r"\|\s*sh",             # pipe to shell
    r"\|\s*bash",           # pipe to bash
    r"eval\s",              # eval
    r"curl.*\|\s*(bash|sh)",# curl | bash
]


class BashPermissionError(PermissionError):
    """Raised when a bash command is not on the allow-list."""
    pass


# ─────────────────────────────────────────────────────────────────
# BashExecutor
# ─────────────────────────────────────────────────────────────────

class BashExecutor:
    """
    Controlled subprocess runner with allow-list enforcement.

    Used by CoderSandbox.bash_exec() and available inside generated
    code as the `bash` callable in the namespace.

    Example (inside generated code):
        result_bash = bash("git checkout -b feat/seo-updates")
        result_bash = bash("git add .")
        result_bash = bash("git commit -m 'SEO: update meta tags'")
    """

    def __init__(
        self,
        workspace_dir: Path,
        timeout: int = 120,
        allowed_commands: Optional[set[str]] = None,
        command_environment: Optional[Dict[str, str]] = None,
        allow_unsafe_local_execution: bool = False,
    ):
        self.workspace = workspace_dir
        self.timeout = timeout
        self.allow_unsafe_local_execution = bool(allow_unsafe_local_execution)
        self.allowed_commands = _BASH_ALLOW_LIST | set(allowed_commands or ())
        allowed_environment = {
            "CARGO_HOME",
            "CARGO_TARGET_DIR",
            "GOCACHE",
            "GOMODCACHE",
            "GRADLE_USER_HOME",
            "NPM_CONFIG_CACHE",
            "PIP_CACHE_DIR",
            "RUSTUP_HOME",
        }
        self.command_environment = {
            str(key): str(value)
            for key, value in dict(command_environment or {}).items()
            if str(key) in allowed_environment and str(value)
        }

    def __call__(
        self, command: str, cwd: Optional[str] = None,
        *, protected_paths: Sequence[Path] = (),
    ) -> Dict[str, Any]:
        """
        Execute a shell command. Synchronous — run from thread pool inside sandbox.

        Args:
            command: Shell command string (not a list).
            cwd: Working directory override. Defaults to workspace_dir.

        Returns:
            {"success": bool, "stdout": str, "stderr": str, "returncode": int}
        """
        command_prefix = None
        if not self.allow_unsafe_local_execution:
            from jarviscore.execution.isolation import confinement_prefix

            command_prefix = confinement_prefix(self.workspace, protected_paths)
        if not self.allow_unsafe_local_execution and command_prefix is None:
            raise BashPermissionError(
                "Local process execution is disabled because cwd and command allow-lists "
                "do not isolate the host filesystem or network. Configure a remote/container "
                "sandbox, or explicitly set allow_unsafe_local_execution=True only for "
                "trusted code."
            )
        return self._run(command, cwd, command_prefix=command_prefix)

    def _run(
        self, command: str, cwd: Optional[str] = None,
        *, command_prefix: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        # Security: check against deny patterns first
        for pattern in _BASH_DENY_PATTERNS:
            if re.search(pattern, command, re.IGNORECASE):
                raise BashPermissionError(
                    f"Command blocked by deny pattern '{pattern}': {command!r}"
                )

        # Security: check allow-list (first token of command)
        try:
            tokens = shlex.split(command)
        except ValueError as e:
            return {"success": False, "stdout": "", "stderr": f"Invalid command syntax: {e}", "returncode": -1}

        if not tokens:
            return {"success": False, "stdout": "", "stderr": "Empty command", "returncode": -1}

        if "\n" in command or "$(" in command or "`" in command:
            raise BashPermissionError("Shell command substitution and newlines are not allowed")
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>")
        lexer.whitespace_split = True
        lexer.commenters = ""
        shell_tokens = list(lexer)
        punctuation = set(";&|<>")
        operator_tokens = [
            token for token in shell_tokens
            if token and set(token) <= punctuation
        ]
        if any("<" in token or ">" in token for token in operator_tokens):
            raise BashPermissionError("Shell redirection is not allowed")
        if "&" in operator_tokens:
            raise BashPermissionError("Background shell commands are not allowed")
        allowed_operators = {";", "&&", "||", "|"}
        unsupported = [
            token for token in operator_tokens if token not in allowed_operators
        ]
        if unsupported:
            raise BashPermissionError(
                f"Unsupported shell operator: {unsupported[0]!r}"
            )
        command_indexes = [0]
        command_indexes.extend(
            index + 1
            for index, token in enumerate(shell_tokens[:-1])
            if token in {";", "&&", "||", "|"}
        )
        for index in command_indexes:
            base_cmd = os.path.basename(shell_tokens[index])
            if base_cmd not in self.allowed_commands:
                raise BashPermissionError(
                    f"Command '{base_cmd}' is not on the Coder allow-list. "
                    f"Allowed: {sorted(self.allowed_commands)}"
                )

        workspace = self.workspace.resolve()
        requested = Path(cwd).expanduser() if cwd else workspace
        work_dir = (
            requested.resolve()
            if requested.is_absolute()
            else (workspace / requested).resolve()
        )
        if work_dir != workspace and workspace not in work_dir.parents:
            raise BashPermissionError(f"Working directory escapes workspace: {cwd!r}")
        if not work_dir.exists():
            work_dir.mkdir(parents=True, exist_ok=True)

        if os.environ.get("JARVISCORE_SANDBOX_CHILD") == "1":
            return self._spawn(command, work_dir, command_prefix=command_prefix)
        from jarviscore.control.effects import Effect, EffectDenied, content_digest, mediated

        effect = Effect(
            "process", "run",
            target=" ".join(os.path.basename(shell_tokens[index]) for index in command_indexes),
            origin="model",
            attributes={"confined": command_prefix is not None, **content_digest(command)},
        )
        try:
            with mediated(effect) as mediation:
                result = self._spawn(command, work_dir, command_prefix=command_prefix)
                mediation.done(ok=bool(result.get("success")), returncode=result.get("returncode"))
                return result
        except EffectDenied as exc:
            raise BashPermissionError(str(exc)) from exc

    def _spawn(
        self, command: str, work_dir: Path,
        *, command_prefix: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        try:
            command_dirs = {
                str(Path(found).parent)
                for allowed in self.allowed_commands
                if (found := shutil.which(allowed)) is not None
            }
            command_dirs.add(str(Path(sys.executable).parent))
            temporary_root = self.workspace / ".tmp"
            safe_env = {
                "PATH": os.pathsep.join(sorted(command_dirs)),
                "HOME": str(temporary_root / "home"),
                "TMPDIR": str(temporary_root),
                "LANG": "C.UTF-8",
            }
            safe_env.update(self.command_environment)
            Path(safe_env["TMPDIR"]).mkdir(parents=True, exist_ok=True)
            Path(safe_env["HOME"]).mkdir(parents=True, exist_ok=True)
            for name, value in self.command_environment.items():
                if name.endswith(("_HOME", "_DIR", "CACHE")):
                    Path(value).expanduser().mkdir(parents=True, exist_ok=True)
            proc = subprocess.Popen(
                [*command_prefix, "/bin/sh", "-c", command] if command_prefix is not None else command,
                shell=command_prefix is None,
                cwd=str(work_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=safe_env,
                start_new_session=os.name == "posix",
            )
            stdout, stderr = proc.communicate(timeout=self.timeout)
            return {
                "success": proc.returncode == 0,
                "stdout": stdout.strip(),
                "stderr": stderr.strip(),
                "returncode": proc.returncode,
            }
        except subprocess.TimeoutExpired:
            try:
                if os.name == "posix":
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    self._terminate_process_tree(proc)
            except ProcessLookupError:
                # The command exited between the timeout and termination attempt.
                pass
            proc.communicate()
            return {
                "success": False,
                "stdout": "",
                "stderr": f"Command timed out after {self.timeout}s",
                "returncode": -1,
                "status": "timeout",
                "timed_out": True,
                "timeout_seconds": self.timeout,
            }
        except Exception as e:
            return {
                "success": False,
                "stdout": "",
                "stderr": str(e),
                "returncode": -1,
            }

    @staticmethod
    def _terminate_process_tree(proc) -> None:
        """Terminate a Windows command shell and every descendant process."""
        try:
            terminator = subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            if terminator.returncode != 0 and proc.poll() is None:
                proc.kill()
        except OSError:
            proc.kill()


# ─────────────────────────────────────────────────────────────────
# GitHelper — convenience on top of BashExecutor
# ─────────────────────────────────────────────────────────────────

class GitHelper:
    """
    High-level git operations for the Coder agent.

    Available inside generated code as the `git` object.

    Example:
        git.checkout_branch("feat/seo-2026-04-21")
        git.add_all()
        git.commit("SEO: fix meta descriptions on /pricing")
        git.push()
        pr_info = git.describe_pr("Fix broken meta tags", "Updates 3 pages to match brand standards")
    """

    def __init__(self, bash: Callable[[str], Dict[str, Any]], workspace_dir: Path):
        self._bash = bash
        self.workspace = workspace_dir

    def checkout_branch(self, branch_name: str) -> Dict[str, Any]:
        """Create and checkout a new branch (or checkout existing)."""
        # Try creating new branch first
        r = self._bash(f"git checkout -b {shlex.quote(branch_name)}")
        if not r["success"] and "already exists" in r["stderr"]:
            r = self._bash(f"git checkout {shlex.quote(branch_name)}")
        return r

    def add(self, path: str = ".") -> Dict[str, Any]:
        return self._bash(f"git add {shlex.quote(path)}")

    def add_all(self) -> Dict[str, Any]:
        return self._bash("git add -A")

    def commit(self, message: str) -> Dict[str, Any]:
        return self._bash(f"git commit -m {shlex.quote(message)}")

    def push(self, remote: str = "origin", branch: Optional[str] = None) -> Dict[str, Any]:
        if branch:
            return self._bash(f"git push {remote} {shlex.quote(branch)}")
        return self._bash(f"git push {remote} HEAD")

    def current_branch(self) -> str:
        r = self._bash("git rev-parse --abbrev-ref HEAD")
        return r["stdout"].strip() if r["success"] else "unknown"

    def status(self) -> Dict[str, Any]:
        return self._bash("git status --short")

    def diff(self, staged: bool = True) -> str:
        flag = "--cached" if staged else ""
        r = self._bash(f"git diff {flag}")
        return r["stdout"]

    def describe_pr(self, title: str, body: str) -> Dict[str, Any]:
        """
        Returns a PR description dict (for the user to open manually or
        for gh CLI if available).
        """
        branch = self.current_branch()
        diff_stat = self._bash("git diff HEAD~1 --stat").get("stdout", "")
        return {
            "title": title,
            "body": body,
            "branch": branch,
            "diff_stat": diff_stat,
            "gh_command": f"gh pr create --title {shlex.quote(title)} --body {shlex.quote(body)}",
        }


# ─────────────────────────────────────────────────────────────────
# CoderSandbox
# ─────────────────────────────────────────────────────────────────

class CoderSandbox:
    """
    File-capable execution sandbox for the Coder agent.

    Unlike SandboxExecutor (which blocks `open`, `exec`, `subprocess`),
    this sandbox *intentionally grants* those capabilities — scoped to
    workspace_dir and gated by the bash allow-list.

    Namespace injected into generated code:
        - workspace      : Path — the allowed working directory
        - bash(cmd)      : BashExecutor call — controlled subprocess
        - git            : GitHelper — high-level git ops
        - nexus_call     : async fn(method, url, **kwargs) → HTTP response via Nexus
        - Path           : pathlib.Path — for path manipulation
        - common libs    : json, os, re, datetime, dataclasses, etc.
        - blob_path(name): helper to get a path inside workspace/.jarviscore/output/

    Agents NEVER see raw credentials — nexus_call() internally resolves
    the DynamicStrategy via NexusCallProxy.
    """

    def __init__(
        self,
        workspace_dir: Optional[Path] = None,
        timeout: int = 300,
        bash_timeout: int = 120,
        output_subdir: str = runtime_path("output"),
        nexus_call_proxy=None,  # Optional[NexusCallProxy]
        mesh_proxy=None,
        blob_storage=None,      # Optional[BlobStorage]
        artifact_prefix: str = "artifacts",
        allowed_commands: Optional[set[str]] = None,
        command_environment: Optional[Dict[str, str]] = None,
        allow_unsafe_local_execution: bool = False,
        browser_proxy=None,  # Optional[PageBroker]: the page, for browser code
    ):
        self.workspace = Path(workspace_dir) if workspace_dir else Path.cwd()
        self.timeout = timeout
        # created lazily at execute() time; idle sandbox leaves no dir
        self.output_dir = self.workspace / output_subdir
        self.output_dir.mkdir(parents=True, exist_ok=True)
        # Where a run's files end up is the developer's choice: any BlobStorage
        # backend, local or remote. The sandbox only decides that they leave.
        self.blob_storage = blob_storage
        self.artifact_prefix = artifact_prefix
        self.allow_unsafe_local_execution = bool(allow_unsafe_local_execution)
        self.protected_paths: tuple = ()

        self._bash = BashExecutor(
            self.workspace,
            timeout=bash_timeout,
            allowed_commands=allowed_commands,
            command_environment=command_environment,
            allow_unsafe_local_execution=self.allow_unsafe_local_execution,
        )
        self._git = GitHelper(self._bash, self.workspace)
        self._nexus_call_proxy = nexus_call_proxy  # NexusCallProxy | None
        self._mesh_proxy = mesh_proxy
        self.browser_proxy = browser_proxy

        logger.info(
            "CoderSandbox initialized: workspace=%s timeout=%ds nexus=%s",
            self.workspace, timeout, nexus_call_proxy is not None,
        )

    def for_workspace(
        self,
        workspace_dir: Path,
        *,
        allowed_commands: Optional[set[str]] = None,
        bash_timeout: Optional[int] = None,
        command_environment: Optional[Dict[str, str]] = None,
    ) -> "CoderSandbox":
        """Clone this sandbox configuration around another workspace root."""
        return CoderSandbox(
            workspace_dir=workspace_dir,
            timeout=self.timeout,
            bash_timeout=bash_timeout or self._bash.timeout,
            output_subdir=self._output_subdir(),
            nexus_call_proxy=self._nexus_call_proxy,
            mesh_proxy=self._mesh_proxy,
            blob_storage=self.blob_storage,
            artifact_prefix=self.artifact_prefix,
            allowed_commands=self._bash.allowed_commands | set(allowed_commands or ()),
            command_environment={
                **self._bash.command_environment,
                **dict(command_environment or {}),
            },
            allow_unsafe_local_execution=self.allow_unsafe_local_execution,
        )

    def _output_subdir(self) -> str:
        # The whole relative path: just the last part would put the runtime's output
        # folder at ``<workspace>/output``, among the project's own files.
        try:
            return self.output_dir.relative_to(self.workspace).as_posix()
        except ValueError:
            return runtime_path("output")

    def _workspace_path(self, relative: str = ".") -> Path:
        candidate = (self.workspace / relative).resolve()
        root = self.workspace.resolve()
        if candidate != root and root not in candidate.parents:
            raise ValueError(f"Path escapes the workspace: {relative!r}")
        return candidate

    def list_workspace(
        self, path: str = ".", *, recursive: bool = False, limit: int = 500
    ) -> Dict[str, Any]:
        """List bounded workspace metadata without generating code."""
        root = self.workspace.resolve()
        target = self._workspace_path(path)
        if not target.exists():
            return {"status": "not_found", "path": path, "entries": []}
        candidates = [target] if target.is_file() else (
            target.rglob("*") if recursive else target.iterdir()
        )
        entries = []
        bounded_limit = max(1, min(int(limit), 5_000))
        for candidate in sorted(candidates):
            if len(entries) >= bounded_limit:
                break
            entries.append({
                "path": candidate.resolve().relative_to(root).as_posix(),
                "kind": "directory" if candidate.is_dir() else "file",
                "size": candidate.stat().st_size if candidate.is_file() else None,
            })
        return {
            "status": "success",
            "path": path,
            "entries": entries,
            "truncated": len(entries) == bounded_limit,
        }

    def read_workspace(
        self,
        path: str,
        *,
        start_line: int = 1,
        end_line: int = 400,
        max_bytes: int = 128 * 1024,
    ) -> Dict[str, Any]:
        """Read a bounded UTF-8 line range from one workspace file."""
        target = self._workspace_path(path)
        if not target.is_file():
            return {"status": "not_found", "path": path}
        payload = target.read_bytes()
        if len(payload) > max_bytes:
            payload = payload[:max_bytes]
            byte_truncated = True
        else:
            byte_truncated = False
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError:
            return {"status": "binary", "path": path, "size": target.stat().st_size}
        lines = text.splitlines()
        first = max(1, int(start_line))
        last = max(first, min(int(end_line), first + 2_000))
        return {
            "status": "success",
            "path": path,
            "sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
            "start_line": first,
            "end_line": min(last, len(lines)),
            "content": "\n".join(lines[first - 1:last]),
            "truncated": byte_truncated or last < len(lines),
        }

    def write_workspace(
        self,
        path: str,
        content: str,
        *,
        executable: bool = False,
        max_bytes: int = 5 * 1024 * 1024,
    ) -> Dict[str, Any]:
        """Write one bounded UTF-8 file inside the copy-on-write workspace."""
        target = self._workspace_path(path)
        payload = str(content).encode("utf-8")
        bounded_max = max(1, min(int(max_bytes), 20 * 1024 * 1024))
        if len(payload) > bounded_max:
            return {
                "status": "error",
                "path": path,
                "error": f"Workspace write exceeds {bounded_max} bytes",
            }
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        if executable:
            target.chmod(target.stat().st_mode | 0o100)
        return {
            "status": "success",
            "path": path,
            "bytes": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest(),
            "executable": bool(executable),
        }

    def edit_workspace(
        self,
        path: str,
        start_line: int,
        end_line: int,
        replacement: str,
        expected_sha256: str,
        *,
        max_bytes: int = 5 * 1024 * 1024,
    ) -> Dict[str, Any]:
        """Replace an exact inclusive line range after verifying source identity."""
        target = self._workspace_path(path)
        if not target.is_file():
            return {"status": "not_found", "path": path}
        original = target.read_bytes()
        observed_sha256 = hashlib.sha256(original).hexdigest()
        if observed_sha256 != str(expected_sha256):
            return {
                "status": "conflict",
                "path": path,
                "expected_sha256": str(expected_sha256),
                "observed_sha256": observed_sha256,
            }
        try:
            text = original.decode("utf-8")
        except UnicodeDecodeError:
            return {"status": "binary", "path": path, "size": len(original)}
        lines = text.splitlines(keepends=True)
        first = int(start_line)
        last = int(end_line)
        if first < 1 or last < first or last > len(lines):
            return {
                "status": "error",
                "path": path,
                "error": f"Invalid inclusive line range {first}-{last}",
            }
        replacement_text = str(replacement)
        replaced_ended_with_newline = lines[last - 1].endswith(("\n", "\r"))
        if replacement_text and replaced_ended_with_newline and not replacement_text.endswith(
            ("\n", "\r")
        ):
            replacement_text += "\r\n" if "\r\n" in text else "\n"
        payload = (
            "".join(lines[: first - 1])
            + replacement_text
            + "".join(lines[last:])
        ).encode("utf-8")
        bounded_max = max(1, min(int(max_bytes), 20 * 1024 * 1024))
        if len(payload) > bounded_max:
            return {
                "status": "error",
                "path": path,
                "error": f"Workspace edit exceeds {bounded_max} bytes",
            }
        target.write_bytes(payload)
        return {
            "status": "success",
            "path": path,
            "bytes": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest(),
            "executable": bool(target.stat().st_mode & 0o100),
        }

    def search_workspace(
        self,
        query: str,
        *,
        path: str = ".",
        glob: str = "*",
        regex: bool = False,
        limit: int = 100,
    ) -> Dict[str, Any]:
        """Search bounded text files and return line-addressable evidence."""
        root = self.workspace.resolve()
        target = self._workspace_path(path)
        pattern = re.compile(query if regex else re.escape(query), re.IGNORECASE)
        candidates = [target] if target.is_file() else target.rglob(glob)
        matches = []
        bounded_limit = max(1, min(int(limit), 1_000))
        for candidate in sorted(candidates):
            if (
                candidate.is_symlink()
                or not candidate.is_file()
                or candidate.stat().st_size > 2 * 1024 * 1024
            ):
                continue
            try:
                lines = candidate.read_text(encoding="utf-8").splitlines()
            except (UnicodeDecodeError, OSError):
                continue
            for line_number, line in enumerate(lines, 1):
                if pattern.search(line):
                    matches.append({
                        "path": candidate.resolve().relative_to(root).as_posix(),
                        "line": line_number,
                        "text": line[:1_000],
                    })
                    if len(matches) >= bounded_limit:
                        return {"status": "success", "matches": matches, "truncated": True}
        return {"status": "success", "matches": matches, "truncated": False}

    def run_workspace(self, command: str, *, cwd: str = ".") -> Dict[str, Any]:
        """Run an allow-listed command inside the workspace."""
        target = self._workspace_path(cwd)
        if not target.is_dir():
            return {
                "success": False,
                "stdout": "",
                "stderr": f"Workspace directory not found: {cwd}",
                "returncode": -1,
            }
        result = self._bash(command, cwd=str(target), protected_paths=self.protected_paths)
        for output_field in ("stdout", "stderr"):
            value = str(result.get(output_field) or "")
            if len(value) > 100_000:
                result[output_field] = value[:100_000] + "\n[output truncated]"
        return result

    # ─────────────────────────────────────────────────────────────
    # Main Execute
    # ─────────────────────────────────────────────────────────────

    async def execute(
        self,
        code: str,
        context: Optional[Dict] = None,
        timeout: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Execute generated code in a confined child process with no parent secrets.

        Model-written code runs only when the OS confines the child (no network,
        writes only to the workspace) or the deployment explicitly opted in.
        """
        if not self.allow_unsafe_local_execution and not self.confined:
            from jarviscore.execution.isolation import confinement_unavailable_reason

            raise BashPermissionError(
                "Local generated-code execution is disabled because this host cannot "
                f"confine a child process: {confinement_unavailable_reason()}. Use macOS "
                "sandbox-exec, or Linux bubblewrap where unprivileged user namespaces are "
                "allowed, or explicitly set allow_unsafe_local_execution=True only for "
                "trusted code."
            )
        if self.browser_proxy is not None and getattr(self, "_browser_process", None) is not None:
            # The session keeps its own variables and state; the step's reads arrive with each cell.
            reads = {"browser_reads": (context or {}).get("browser_reads") or {}}
            return await self._mediated_code_run(code, context, lambda: self._execute_browser_cell(
                {"code": code, "context": reads}, timeout or self.timeout,
            ))
        return await self._execute_subprocess(code, context, timeout or self.timeout)

    async def _mediated_code_run(self, code: str, context: Optional[Dict], run) -> Dict[str, Any]:
        """Run code as a decided, recorded effect (control.effects); a refusal is the result."""
        from jarviscore.control.effects import Effect, EffectDenied, content_digest, run_mediated

        authority = (context or {}).get("_atom_authority") or {}
        effect = Effect(
            "code", "run",
            target=str(authority.get("atom") or "program"),
            origin=str(authority.get("code_origin") or "model"),
            attributes={"confined": self.confined, **content_digest(code)},
        )
        try:
            return await run_mediated(
                effect, run,
                workflow_id=(context or {}).get("workflow_id"), step_id=(context or {}).get("step_id"),
                ok=lambda result: result.get("status") == "success",
            )
        except EffectDenied as exc:
            refused = self._to_sandbox_dict(CoderResult(
                success=False, error=f"Not run: {exc}", error_type="PolicyDenied",
            ))
            # Nothing ran: an approval for it stays usable, and nobody is told it was done.
            return {**refused, "performed": False, "semantic_error": "POLICY_REFUSED"}

    @property
    def confined(self) -> bool:
        from jarviscore.execution.isolation import confinement_prefix

        return confinement_prefix(self.workspace, self.protected_paths) is not None

    async def execute_shipped_atom(
        self,
        atom,
        params: Dict[str, Any],
        context: Optional[Dict] = None,
        timeout: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Run one atom exactly as this framework package ships it.

        Needs no unsafe opt-in because nothing here is caller-written code: the
        source is read from the installed package and the arguments are data.
        The child still gets no shell.
        """
        from jarviscore.execution.atom_contract import Atom, invocation, shipped_source

        source = shipped_source(atom) if isinstance(atom, Atom) else None
        if source is None:
            raise BashPermissionError(
                "Only atoms shipped with JarvisCore run without an isolated sandbox."
            )
        code = f"{source}\n\n{invocation(atom, params)}"
        return await self._execute_subprocess(code, context, timeout or self.timeout)

    async def _execute_subprocess(
        self, code: str, context: Optional[Dict], timeout: int
    ) -> Dict[str, Any]:
        return await self._mediated_code_run(
            code, context, lambda: self._run_child(code, context, timeout),
        )

    async def _run_child(
        self, code: str, context: Optional[Dict], timeout: int
    ) -> Dict[str, Any]:
        start = time.time()
        self._access_failure = None
        before = self._snapshot_output()
        parent_socket, child_socket = socket.socketpair()
        safe_context = {
            key: value for key, value in (context or {}).items()
            if key in {
                "task", "system", "workflow_id", "step_id", "prior_outputs", "browser_state",
                "browser_reads",
            }
        }
        request = {
            "code": code, "context": safe_context,
            "workspace": str(self.workspace), "output_dir": str(self.output_dir),
            "bash_timeout": self._bash.timeout, "rpc_fd": child_socket.fileno(),
            "allow_unsafe_local_execution": self.allow_unsafe_local_execution,
            "browser": self.browser_proxy is not None,
            "browser_session": self.browser_proxy is not None,
            # The agent's tools the program may call, by name and argument order.
            "tools": (context or {}).get("_tool_signatures") or {},
        }
        command_dirs = {
            str(Path(found).parent)
            for command in self._bash.allowed_commands
            if (found := shutil.which(command)) is not None
        }
        command_dirs.add(str(Path(sys.executable).parent))
        safe_env = {
            "PATH": os.pathsep.join(sorted(command_dirs)),
            "HOME": str(self.workspace),
            "TMPDIR": str(self.workspace / ".tmp"),
            "LANG": "C.UTF-8",
            "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
            # Commands inside the child are its own scratch work, inside its confinement.
            "JARVISCORE_SANDBOX_CHILD": "1",
            **_user_site_environment(),
        }
        Path(safe_env["TMPDIR"]).mkdir(parents=True, exist_ok=True)
        from jarviscore.execution.isolation import confinement_prefix

        prefix = confinement_prefix(self.workspace, self.protected_paths) or []
        process = await asyncio.create_subprocess_exec(
            *prefix, sys.executable, "-m", "jarviscore.execution.sandbox_worker",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=safe_env, cwd=str(self.workspace),
            pass_fds=(child_socket.fileno(),), start_new_session=True,
        )
        child_socket.close()
        rpc_task = asyncio.create_task(self._serve_child_rpc(parent_socket, context or {}))
        if self.browser_proxy is not None:
            self._browser_process = process
            self._browser_socket = parent_socket
            self._browser_rpc_task = rpc_task
            self._browser_stderr = asyncio.create_task(process.stderr.read())
            return await self._execute_browser_cell(request, timeout)
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(json.dumps(request).encode()), timeout=timeout
            )
        except asyncio.TimeoutError:
            await self._terminate_process_tree(process)
            return self._to_sandbox_dict(CoderResult(
                success=False, error=f"Coder execution timed out after {timeout}s",
                error_type="ExecutionTimeout", execution_time=time.time() - start,
            ))
        except asyncio.CancelledError:
            await self._terminate_process_tree(process)
            raise
        finally:
            parent_socket.close()
            if not rpc_task.done():
                rpc_task.cancel()
            try:
                await asyncio.wait_for(
                    asyncio.gather(rpc_task, return_exceptions=True),
                    timeout=2.0,
                )
            except asyncio.TimeoutError:
                logger.warning("Sandbox RPC task did not stop within the cleanup deadline")

        if process.returncode != 0:
            return self._to_sandbox_dict(CoderResult(
                success=False, error=stderr.decode(errors="replace")[-2000:] or "Sandbox child failed.",
                error_type="SandboxProcessError", execution_time=time.time() - start,
            ))
        try:
            response = json.loads(stdout)
        except Exception:
            response = {"error": "Sandbox child returned an invalid response.", "error_type": "SandboxProtocolError"}
        if response.get("error"):
            cr = CoderResult(
                success=False, stdout=response.get("stdout", ""),
                error=response["error"], error_type=response.get("error_type"),
                execution_time=time.time() - start,
            )
        else:
            cr = self._parse_result(response.get("result"), response.get("stdout", ""), time.time() - start)
            await self._collect_artifacts(cr, before, context)
        return self._to_sandbox_dict(cr)

    @staticmethod
    async def _read_child_line(reader) -> bytes:
        parts = []
        while True:
            try:
                parts.append(await reader.readuntil(b"\n"))
                return b"".join(parts)
            except asyncio.LimitOverrunError as exc:
                parts.append(await reader.readexactly(exc.consumed))
            except asyncio.IncompleteReadError as exc:
                return b"".join([*parts, exc.partial])

    async def _execute_browser_cell(self, request: dict, timeout: int) -> Dict[str, Any]:
        started = time.time()
        process = self._browser_process
        try:
            process.stdin.write((json.dumps(request) + "\n").encode())
            await process.stdin.drain()
            line = await asyncio.wait_for(self._read_child_line(process.stdout), timeout)
            response = json.loads(line)
        except asyncio.CancelledError:
            await self.close_browser_session()
            raise
        except Exception as exc:
            timed_out = isinstance(exc, asyncio.TimeoutError)
            await self.close_browser_session()
            result = self._to_sandbox_dict(CoderResult(
                success=False,
                error=(f"Browser code timed out after {timeout}s; its session was reset."
                       if timed_out else f"Browser code session ended: {exc}"),
                error_type="ExecutionTimeout" if timed_out else "SandboxProcessError",
                execution_time=time.time() - started,
            ))
            result["session_reset"] = True
            return result
        if response.get("error"):
            parsed = CoderResult(
                success=False, stdout=response.get("stdout", ""),
                error=response["error"], error_type=response.get("error_type"),
                execution_time=time.time() - started,
            )
        else:
            parsed = self._parse_result(
                response.get("result"), response.get("stdout", ""), time.time() - started
            )
        result = self._to_sandbox_dict(parsed)
        result["browser_state"] = response.get("state") or {}
        return result

    async def close_browser_session(self) -> None:
        process = getattr(self, "_browser_process", None)
        if process is None:
            return
        self._browser_process = None
        await self._terminate_process_tree(process)
        self._browser_socket.close()
        self._browser_rpc_task.cancel()
        await asyncio.gather(self._browser_rpc_task, self._browser_stderr, return_exceptions=True)

    @staticmethod
    async def _terminate_process_tree(process) -> None:
        """Terminate the isolated sandbox session, including child processes."""
        if process.returncode is not None:
            return
        try:
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL)
            else:
                try:
                    terminator = await asyncio.create_subprocess_exec(
                        "taskkill", "/PID", str(process.pid), "/T", "/F",
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    await terminator.wait()
                    if terminator.returncode != 0 and process.returncode is None:
                        process.kill()
                except OSError:
                    process.kill()
        except ProcessLookupError:
            # The sandbox exited between the return-code check and group kill.
            pass
        await process.wait()

    async def _serve_child_rpc(self, sock: socket.socket, context: Dict[str, Any]) -> None:
        sock.setblocking(False)
        reader, writer = await asyncio.open_connection(sock=sock)
        try:
            while line := await self._read_child_line(reader):
                request = json.loads(line)
                try:
                    if request["operation"] == "browser":
                        if self.browser_proxy is None:
                            raise RuntimeError("No browser page is attached to this code.")
                        result = await self.browser_proxy.handle(request["payload"])
                    elif request["operation"] == "workspace_run":
                        payload = request["payload"]
                        result = await asyncio.to_thread(
                            self.run_workspace,
                            payload["command"],
                            cwd="." if payload["cwd"] is None else payload["cwd"],
                        )
                    elif request["operation"] == "nexus_call":
                        payload = request["payload"]
                        method = str(payload.get("method") or "GET").upper()
                        mutation = context.get("_mutation_authority")
                        if method not in {"GET", "HEAD", "OPTIONS"} and not (
                            isinstance(mutation, dict)
                            and mutation.get("atom")
                            and mutation.get("action_id")
                        ):
                            raise RuntimeError(
                                "Provider mutations must use a registered atom with "
                                "declared policy and idempotency identity."
                            )
                        requested_provider = payload.get("provider")
                        provider = str(
                            requested_provider
                            or context.get("_nexus_provider")
                            or ""
                        ).strip().lower()
                        connection_id = context.get("_nexus_connection_id")
                        catalogue = context.get("_atoms_for_system")
                        authority = context.get("_atom_authority")
                        atoms = catalogue(provider) if callable(catalogue) and provider else []
                        if atoms and not (
                            isinstance(authority, dict) and authority.get("system") == provider
                        ):
                            raise RuntimeError(
                                f"{provider} has registered atoms ({', '.join(atoms)}); "
                                "reach it through them. To extend one that falls short, call "
                                "inspect_atom_for_repair and repair_atom with gap. For an "
                                "operation none covers, write a new atom with write_code "
                                f"(atom=<{provider}_verb_object>, call=<arguments>)."
                            )
                        if requested_provider and self._nexus_call_proxy:
                            connection_id = self._nexus_call_proxy.connection_handle(provider)
                        if not self._nexus_call_proxy:
                            raise RuntimeError(
                                "This agent may not use provider credentials: it does not "
                                "declare requires_auth = True. nexus_call is for connected "
                                "providers; declare requires_auth on the agent class to use it."
                            )
                        if not connection_id:
                            raise RuntimeError("No provider account is connected for this task.")
                        # Code in the sandbox is the model's unless it runs as an atom.
                        grant = mutation if isinstance(mutation, dict) else (
                            authority if isinstance(authority, dict) else {}
                        )
                        call_authority = {
                            "workflow_id": context.get("workflow_id"),
                            "step_id": context.get("step_id"),
                            "atom": grant.get("atom"),
                            "effect": grant.get("effect"),
                            "code_origin": grant.get("code_origin") or "model",
                            "contract": grant.get("contract"),
                            "action_id": grant.get("action_id"),
                            "approval_required": grant.get("approval_required"),
                            "approval": grant.get("approval"),
                            "approver": grant.get("approver"),
                            # Parent-side list a preview's decisions are noted in.
                            "preview": grant.get("preview"),
                        }
                        call = self._recording_nexus_call(
                            lambda method, url, **kwargs: self._nexus_call_proxy.call(
                                connection_id, method, url, authority=call_authority, **kwargs
                            ),
                            provider or str(connection_id),
                        )
                        result = await call(
                            method, payload["url"], **payload.get("kwargs", {})
                        )
                    elif request["operation"] == "fetch_artifact":
                        if self.blob_storage is None:
                            raise RuntimeError("No blob storage is configured.")
                        import base64
                        content = await self.blob_storage.read(request["payload"]["key"])
                        if content is None:
                            raise FileNotFoundError(request["payload"]["key"])
                        if isinstance(content, str):
                            content = content.encode()
                        result = {"content": base64.b64encode(content).decode("ascii")}
                    elif request["operation"] == "tool_call":
                        bridge = context.get("_tool_bridge")
                        if not callable(bridge):
                            raise RuntimeError("This program was not given any tools.")
                        payload = request["payload"]
                        result = await bridge(str(payload.get("name") or ""), payload.get("params") or {})
                    elif request["operation"] == "mesh_list_peers":
                        if self._mesh_proxy is None:
                            raise RuntimeError("No mesh is attached to this agent.")
                        result = self._mesh_proxy.list_peers()
                        if hasattr(result, "__await__"):
                            result = await result
                    elif request["operation"] == "mesh_delegate":
                        if self._mesh_proxy is None:
                            raise RuntimeError("No mesh is attached to this agent.")
                        payload = request["payload"]
                        from jarviscore.control.effects import Effect, content_digest, run_mediated

                        authority = context.get("_atom_authority") or {}
                        result = await run_mediated(
                            Effect(
                                "peer", "delegate",
                                target=str(payload.get("to") or payload.get("capability") or ""),
                                origin=str(authority.get("code_origin") or "model"),
                                attributes=content_digest({"task": payload.get("task"), "context": payload.get("context")}),
                            ),
                            lambda: self._mesh_proxy.delegate(
                                to=str(payload.get("to") or ""),
                                task=str(payload.get("task") or ""),
                                context=payload.get("context"),
                                capability=payload.get("capability"),
                                timeout=payload.get("timeout"),
                            ),
                            workflow_id=context.get("workflow_id"), step_id=context.get("step_id"),
                        )
                    else:
                        raise RuntimeError("Unknown sandbox RPC operation.")
                    response = {"id": request["id"], "result": self._rpc_jsonable(result)}
                except Exception as exc:
                    response = {"id": request.get("id"), "error": str(exc), "error_type": type(exc).__name__}
                writer.write((json.dumps(response) + "\n").encode())
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    @staticmethod
    def _rpc_jsonable(value: Any) -> Any:
        import base64
        if isinstance(value, bytes):
            return {"__bytes__": base64.b64encode(value).decode("ascii")}
        if isinstance(value, dict):
            return {str(key): CoderSandbox._rpc_jsonable(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [CoderSandbox._rpc_jsonable(item) for item in value]
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        return str(value)

    # ─────────────────────────────────────────────────────────────
    # Namespace
    # ─────────────────────────────────────────────────────────────

    def get_manifest(self) -> str:
        """Return a string listing all pre-loaded modules and globals available in the sandbox."""
        ns = self._build_namespace(None)
        available = []
        import types
        for key, value in ns.items():
            if key == '__builtins__':
                continue
            if isinstance(value, types.ModuleType):
                available.append(f"- {key} (module)")
            elif isinstance(value, type):
                available.append(f"- {key} (class)")
            elif callable(value):
                available.append(f"- {key}() (function/callable)")
            else:
                available.append(f"- {key} ({type(value).__name__})")
        return "\\n".join(sorted(available))

    def _build_namespace(self, context: Optional[Dict]) -> Dict:
        """
        Build the execution namespace with all Coder capabilities injected.

        Security: context is NOT blindly injected. Only safe, non-credential
        values are explicitly extracted and placed in the namespace.
        Credentials NEVER appear here — nexus_call() is the credential boundary.
        """
        import builtins
        import datetime
        import hashlib
        import json
        import math
        import pathlib
        import re as _re
        import shutil
        import tempfile
        import textwrap
        import uuid

        workspace = self.workspace
        output_dir = self.output_dir
        bash = self._bash
        git = self._git

        def blob_path(filename: str) -> Path:
            """Return a path inside workspace/.jarviscore/output/ — safe write location."""
            p = output_dir / filename
            p.parent.mkdir(parents=True, exist_ok=True)
            return p

        storage = self.blob_storage

        async def fetch_artifact(key: str) -> Path:
            """Bring an artifact from a previous run back into this workspace.

            Long-horizon work needs yesterday's output to still be reachable,
            wherever the developer configured storage to be.
            """
            if storage is None:
                raise RuntimeError(
                    "No blob storage is configured, so artifacts from earlier "
                    "runs cannot be fetched. Configure one on the mesh."
                )
            content = await storage.read(key)
            if content is None:
                raise FileNotFoundError(f"No artifact stored at {key!r}")
            local = blob_path(key.rsplit("/", 1)[-1])
            if isinstance(content, str):
                local.write_text(content, encoding="utf-8")
            else:
                local.write_bytes(content)
            return local

        namespace = {
            "__builtins__": builtins,
            "result": None,

            # Workspace helpers
            "workspace": workspace,
            "output_dir": output_dir,
            "blob_path": blob_path,
            "fetch_artifact": fetch_artifact,

            # Controlled execution tools
            "bash": bash,
            "git": git,

            # Standard library convenience
            "Path": pathlib.Path,
            "json": json,
            "os": _SealedOS(),
            "re": _re,
            "sys": sys,
            "datetime": datetime,
            "math": math,
            "hashlib": hashlib,
            "uuid": uuid,
            "shutil": shutil,
            "tempfile": tempfile,
            "textwrap": textwrap,
        }

        # ── nexus_call ───────────────────────────────────────────────────
        # Generated code runs in a confined child process, where nexus_call is an
        # RPC the parent decides on (atom authority, operation contract, policy).
        # This namespace only describes the sandbox to the model; it never holds a
        # live nexus_call, so nothing can reach a provider from here unmediated.
        async def _nexus_described(method: str, url: str, **kwargs):
            raise RuntimeError(
                "nexus_call runs inside the sandbox's child process, where each call "
                "is decided on before it leaves."
            )
        namespace["nexus_call"] = _nexus_described

        # ── Safe context injection (explicit allowlist) ──────────────────
        # Only non-credential task metadata is passed into the sandbox.
        # _nexus_connection_id, _nexus_provider, and any other _ keys are
        # intentionally excluded to prevent accidental credential logging.
        if context:
            SAFE_CONTEXT_KEYS = {
                "task", "system", "workflow_id", "step_id",
                "prior_outputs", "registry_candidate", "_hint",
            }
            for k, v in context.items():
                if k in SAFE_CONTEXT_KEYS:
                    namespace[k] = v

        return namespace

    # ─────────────────────────────────────────────────────────────
    # SandboxExecutor-compatible dict conversion
    # ─────────────────────────────────────────────────────────────

    def _to_sandbox_dict(self, cr: "CoderResult") -> Dict[str, Any]:
        """
        Convert a CoderResult into a SandboxExecutor-compatible dict.

        The Kernel's CoderSubAgent calls sandbox.execute() and then does:
            result.get("status")  → "success" | "failure"
            result.get("error")   → str | None
            result.get("output")  → Any

        We satisfy that contract while also promoting CoderResult-specific
        fields to the top level so Coder.execute_task() can read them directly.
        """
        cr.access_failure = cr.access_failure or getattr(self, "_access_failure", None)
        d = cr.to_dict()
        return {
            # SandboxExecutor contract (what CoderSubAgent reads)
            "status":         "success" if cr.success else "failure",
            "output":         d,           # full CoderResult dict lives here
            "error":          cr.error,
            "error_type":     cr.error_type,
            "access_failure": cr.access_failure,
            "execution_time": cr.execution_time,
            "mode":           "coder_sandbox",
            # Promoted fields (convenience for Coder.execute_task())
            "files_created":  cr.files_created,
            "files_modified": cr.files_modified,
            "git_branch":     cr.git_branch,
            "data":           cr.data,
            "stdout":         cr.stdout,
            "artifacts":      cr.artifacts,
        }

    def _recording_nexus_call(self, call_fn, provider: str):
        """Wrap nexus_call so a refusal at the credential boundary is kept as fact."""
        from jarviscore.nexus.hosts import HostNotAllowed
        from jarviscore.nexus.strategy import StrategyError

        async def nexus_call(method: str, url: str, **kwargs):
            try:
                response = await call_fn(method, url, **kwargs)
            except StrategyError as exc:
                self._access_failure = {
                    "kind": "no_usable_credential",
                    "provider": provider,
                    "detail": str(exc),
                }
                raise
            except HostNotAllowed as exc:
                self._access_failure = {
                    "kind": "destination_not_owned_by_provider",
                    "provider": provider,
                    "detail": str(exc),
                }
                raise
            if not response.get("ok") and response.get("status_code") in (401, 403):
                # Evidence, not a verdict: the credential was formed and placed,
                # and the provider rejected it. What that means is decided with
                # the connection state, not here.
                self._access_failure = {
                    "kind": "provider_rejected_credential",
                    "provider": provider,
                    "status_code": response.get("status_code"),
                    "detail": str(response.get("body") or "")[:400],
                }
            return response

        return nexus_call

    # ─────────────────────────────────────────────────────────────
    # Result Parsing
    # ─────────────────────────────────────────────────────────────

    #: Keys that only this sandbox's result contract uses. `success` and `error`
    #: are excluded on purpose: atoms return those as part of their own answer.
    _ENVELOPE_KEYS = frozenset({
        "files_created", "files_modified", "git_branch", "data", "error_type", "stdout",
    })

    def _snapshot_output(self) -> Dict[str, float]:
        """Modification times of the files inside the output root (links included, never
        followed: collecting refuses them and says so)."""
        import stat

        snapshot = {}
        try:
            self.output_dir.absolute().relative_to(self.workspace.absolute())
            self.output_dir.resolve().relative_to(self.workspace.resolve())
            if self.output_dir.is_symlink():
                logger.warning("Output directory %s is a link; nothing in it is collected", self.output_dir)
                return snapshot
            for path in self.output_dir.rglob("*"):
                info = path.lstat()
                if not stat.S_ISDIR(info.st_mode):
                    snapshot[str(path)] = info.st_mtime_ns
        except (OSError, ValueError) as exc:
            logger.warning("Could not list the output directory %s: %s", self.output_dir, exc)
        return snapshot

    def _read_artifact(self, path: Path) -> bytes:
        with self._open_artifact(path) as artifact:
            return artifact.read()

    @contextmanager
    def _open_artifact(self, path: Path):
        """Open through no-follow directory descriptors, not a model-controlled link."""
        import stat

        path.absolute().relative_to(self.output_dir.absolute())
        relative = path.absolute().relative_to(self.workspace.absolute())
        if not relative.parts or any(part in (".", "..") for part in relative.parts):
            raise ValueError("Artifact path escapes its output workspace")
        if not hasattr(os, "O_NOFOLLOW") or os.open not in os.supports_dir_fd:
            raise OSError("Safe artifact reads are unavailable on this platform")
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        descriptors = [os.open(self.workspace.absolute(), directory_flags)]
        try:
            for part in relative.parts[:-1]:
                descriptors.append(os.open(part, directory_flags, dir_fd=descriptors[-1]))
            descriptor = os.open(
                relative.parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=descriptors[-1],
            )
            with os.fdopen(descriptor, "rb") as artifact:
                info = os.fstat(artifact.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("Artifacts must be regular files without links")
                yield artifact
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)

    async def _collect_artifacts(
        self, cr: "CoderResult", before: Dict[str, float], context: Optional[Dict] = None,
    ) -> None:
        """Hand what the run produced to storage, and report it as a handle.

        An agent that downloads a file has to be able to say what it produced
        and reach it again in a later run. Reporting is observed rather than
        declared, because code that forgets to list a file has still made one.
        """
        after = self._snapshot_output()
        produced = [p for p, stamp in after.items() if before.get(p) != stamp]
        if not produced:
            return
        # What the files came from is what made them: the code that just ran.
        origin = str(((context or {}).get("_atom_authority") or {}).get("code_origin") or "model")

        for path in sorted(produced):
            local = Path(path)
            try:
                with self._open_artifact(local) as artifact:
                    size = os.fstat(artifact.fileno()).st_size
                    payload = artifact.read() if self.blob_storage is not None else None
            except (OSError, ValueError) as exc:
                # Refused (a link, a hard link, a path outside the workspace, or a platform
                # without safe reads): reported with the reason, never read and never hidden.
                cr.artifacts.append({
                    "name": str(local.relative_to(self.output_dir)) if local.is_relative_to(self.output_dir) else local.name,
                    "path": str(local), "bytes": None, "key": None,
                    "error": f"Not collected: {exc}",
                })
                continue
            record: Dict[str, Any] = {
                "name": str(local.relative_to(self.output_dir)),
                "path": str(local),
                "bytes": size,
                "key": None,
            }
            if self.blob_storage is not None:
                from jarviscore.control.effects import Effect, EffectDenied, content_digest, mediated

                key = f"{self.artifact_prefix}/{record['name']}"
                try:
                    with mediated(
                        Effect("artifact", "publish", target=key, origin=origin, attributes=content_digest(payload)),
                        workflow_id=(context or {}).get("workflow_id"), step_id=(context or {}).get("step_id"),
                    ):
                        await self.blob_storage.save(key, payload)
                    record["key"] = key
                except EffectDenied as exc:
                    record["error"] = f"Not published: {exc}"
                except Exception as exc:  # noqa: BLE001 - storage must not fail the run
                    logger.warning("Could not store artifact %s: %s", key, exc)
                    record["error"] = str(exc)
            cr.artifacts.append(record)
            if path not in before:
                cr.files_created.append(path)
            elif path not in cr.files_modified:
                cr.files_modified.append(path)

    def _parse_result(
        self,
        raw: Any,
        stdout: str,
        elapsed: float,
    ) -> CoderResult:
        """
        Normalise whatever the generated code put in `result`.

        Accepts:
          - dict with our contract keys
          - str (error message or file path)
          - None (treat as success with no files)
        """
        if raw is None:
            return CoderResult(success=True, stdout=stdout, execution_time=elapsed)

        if isinstance(raw, str):
            # Bare string return — treat as a note in data
            return CoderResult(success=True, data=raw, stdout=stdout, execution_time=elapsed)

        if not isinstance(raw, dict):
            return CoderResult(success=True, data=raw, stdout=stdout, execution_time=elapsed)

        # A dict is only this sandbox's envelope when it carries a key that
        # belongs to the envelope. An atom returns its own answer shape, often
        # with `success` and `error` of its own, and reading `data` out of that
        # would discard the very thing that was asked for.
        if not (raw.keys() & self._ENVELOPE_KEYS):
            return CoderResult(
                success=bool(raw.get("success", True)),
                data=raw,
                stdout=stdout,
                error=raw.get("error"),
                execution_time=elapsed,
            )

        # Normalise file lists — accept str or list
        def _as_list(val) -> List[str]:
            if not val:
                return []
            if isinstance(val, str):
                return [val]
            return [str(v) for v in val]

        return CoderResult(
            success=raw.get("success", True),
            files_created=_as_list(raw.get("files_created")),
            files_modified=_as_list(raw.get("files_modified")),
            git_branch=raw.get("git_branch"),
            stdout=raw.get("stdout", stdout),
            data=raw.get("data"),
            error=raw.get("error"),
            error_type=raw.get("error_type"),
            execution_time=elapsed,
        )


# ─────────────────────────────────────────────────────────────────
# System prompt snippet for CodeGenerator
# ─────────────────────────────────────────────────────────────────

CODER_GENERATION_SYSTEM_PROMPT = """\
You are the JarvisCore Coder Agent — a senior Python engineer writing production scripts.

## Mission
Write a Python script that fulfills the given task.
Store the final outcome in a variable called `result` (dict matching the contract below).

## Environment — What's Available
Your code runs inside CoderSandbox with these pre-injected names:

  workspace   : pathlib.Path  — project root (safe to read/write recursively)
  output_dir  : pathlib.Path  — workspace/.jarviscore/output/ (preferred write location)
  blob_path(n): Path          — shorthand: output_dir / n (creates parent dirs)
  bash(cmd)   : BashExecutor  — run allowed shell commands (git, pip, pandoc, etc.)
  git         : GitHelper     — high-level git: checkout_branch, add_all, commit, push
  Path        : pathlib.Path  — path manipulation
  json, os, re, datetime, math, shutil, tempfile, textwrap, uuid — all imported

  You may `import` any installed package (python-pptx, reportlab, Pillow, etc.)
  You may read/write any file under workspace using standard open().

## Bash Security
bash() enforces an allow-list: git, pip, pip3, pandoc, convert, ffmpeg, npm, npx,
node, python, python3, curl, cp, mv, mkdir, rm, ls, cat, echo, find, grep, etc.
sudo, rm -rf /, eval, pipe-to-shell are hard-blocked.

## Result Contract — ALWAYS set `result` with this structure:
result = {
    "success": True,                         # bool — did the task complete?
    "files_created": ["path/to/file.pptx"],  # list of str — files written
    "files_modified": ["path/to/file.md"],   # list of str — files changed
    "git_branch": "feat/seo-2026-04-21",     # str or None
    "data": { ... },                         # any structured data to return
    "error": None,                           # str or None
}

## Output Format — EXACTLY 2 blocks
```json
{"oauth_required": false, "provider_name": null, "scopes": []}
```
```python
# your code here
result = { ... }
```
"""


# ─────────────────────────────────────────────────────────────────
# Factory
# ─────────────────────────────────────────────────────────────────

def create_coder_sandbox(
    workspace_dir: Optional[Path] = None,
    timeout: int = 300,
    bash_timeout: int = 120,
    nexus_call_proxy=None,  # Optional[NexusCallProxy] — wires nexus_call() into sandbox
    mesh_proxy=None,
    blob_storage=None,      # Optional[BlobStorage] — where a run's files end up
    artifact_prefix: str = "artifacts",
    allowed_commands: Optional[set[str]] = None,
    command_environment: Optional[Dict[str, str]] = None,
    allow_unsafe_local_execution: bool = False,
) -> CoderSandbox:
    """
    Create a CoderSandbox scoped to the given workspace directory.

    Args:
        workspace_dir:    Root directory for file operations. Defaults to cwd.
        timeout:          Max Python execution time in seconds.
        bash_timeout:     Max shell command time in seconds.
        nexus_call_proxy: NexusCallProxy instance. When provided, sandbox code
                          can call nexus_call(method, url) to make authenticated
                          API calls through Nexus. If None, nexus_call() raises
                          a RuntimeError with instructions.

    Returns:
        CoderSandbox instance.
    """
    return CoderSandbox(
        workspace_dir=workspace_dir,
        timeout=timeout,
        bash_timeout=bash_timeout,
        nexus_call_proxy=nexus_call_proxy,
        mesh_proxy=mesh_proxy,
        blob_storage=blob_storage,
        artifact_prefix=artifact_prefix,
        allowed_commands=allowed_commands,
        command_environment=command_environment,
        allow_unsafe_local_execution=allow_unsafe_local_execution,
    )
