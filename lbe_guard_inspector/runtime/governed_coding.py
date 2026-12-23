"""Provider-neutral governed coding over existing LBE authorities.

Providers receive only LBE-generated tool definitions. LBE alone authorizes,
executes, and records receipts. Session/task persistence and completion truth
remain with their existing owners.
"""
from __future__ import annotations

import hashlib
import itertools
import json
import os
import re
import difflib
from dataclasses import replace
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Callable, Iterable, Mapping
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from agent import Context, GovernanceError, matches_any, path_allowed

from ..authority_ownership import (
    OWNER_AUTHORITY_BLOCKER,
    OWNER_SCOPE_VIOLATION,
    owner_denial_guidance,
    OwnerAuthorityAuthorization,
)
from ..evidence_service import EvidenceService
from ..memory.completion_contracts import TaskCompletionContractPersistence
from ..memory.operational_history import ChildAgentStatus, SessionOperationalHistory
from ..provider_continuation import ProviderToolContinuation, continuation_from_persisted_child_result
from ..professional_provider_events import ModelEventType, NormalizedModelEvent
from ..reasoning_contracts import LBERequest, LBEResponse, OrchestrationError
from ..reasoning_provider import ProviderConfig
from ..session_memory_runtime import SessionMemoryRuntimeBridge
from . import intent_gate
from .mode_controller import ModeRequest, resolve_mode
from .provider_event_adapters import build_native_provider_event_adapter
from .agent_guidance import AgentGuidance, ResolvedAdvisorySkills, build_agent_guidance
from .tool_orchestration import (
    GovernedToolOrchestrator,
    ToolAccessClass,
    ToolExecutionContext,
    ToolExecutionResult,
    ToolNetworkBehavior,
    ToolReceipt,
    ToolReceiptStatus,
    ToolRegistry,
    ToolRiskClass,
    ToolRequest,
    ToolSpec,
    build_workspace_glob_handler,
    build_workspace_list_handler,
    build_workspace_read_handler,
    build_workspace_search_handler,
    workspace_glob_spec,
    workspace_list_spec,
    workspace_read_spec,
    workspace_search_spec,
)

_MAX_CREATE_BYTES = 1_000_000
_MAX_WRITE_BYTES = 1_000_000
_MAX_PROCESS_OUTPUT = 128_000
_MAX_GIT_PATHS = 64

_REGISTERED_PROCESS_COMMANDS: dict[str, tuple[str, ...]] = {
    "python.version": (sys.executable, "--version"),
    "repository.git_diff_check": ("git", "diff", "--check"),
    "repository.git_status": ("git", "status", "--short", "--branch"),
}


def _resolve_workspace_policy(root: Path, relative_to_root: str) -> tuple[Context, object]:
    ctx = Context.load()
    configured_root = next((item for item in ctx.roots if item.path.resolve() == root), None)
    if configured_root is None:
        raise GovernanceError("active workspace is not a configured knowledge root")

    governance = ctx.governance
    forbidden = list(governance.get("forbidden_globs", []))
    virtual = f"{configured_root.name}/{relative_to_root}"
    if matches_any(virtual, forbidden) or matches_any(relative_to_root, forbidden):
        raise GovernanceError(f"write path is explicitly forbidden: {relative_to_root}")

    allowed_write_paths = list(governance.get("allowed_write_paths", []))
    if not path_allowed(relative_to_root, allowed_write_paths):
        raise GovernanceError(
            f"write path is not allowed: {relative_to_root}. The workspace write policy "
            "(allowed_write_paths) is owner-set; only the owner can change it."
        )

    _enforce_ui_implementation_authority(governance, relative_to_root, None)
    # Backstop for write routes that do not pass the coding controller's receipt wrapper
    # (direct `tool`, governed Cline worker): same gate, same opt-in, plain failure text.
    intent_block = intent_gate.check_paths(root, (relative_to_root,))
    if intent_block is not None:
        raise GovernanceError(intent_block.message())
    return ctx, configured_root


_UI_CONFLICT_MESSAGE = "UI technology conflict"


def _enforce_ui_implementation_authority(
    governance: Mapping[str, object], relative_to_root: str, content: str | None
) -> None:
    """Machine-enforced UI_IMPLEMENTATION_AUTHORITY at the pre-write boundary.

    Agents never choose the UI technology. Product UI is HTML/CSS/JavaScript
    only; Python TUI authorities remain legacy/reference-only and are never
    mutated. Section absent: inactive here because this runtime also serves
    installed workspaces; the canonical repository machine gate
    (scripts/check-implementation-gate.py) fail-closes when it is missing.
    Malformed or disabled section: denied (fail closed).
    """
    section = governance.get("ui_implementation_authority")
    if section is None:
        return
    if (
        not isinstance(section, dict)
        or section.get("enabled") is not True
        or section.get("fail_closed") is not True
    ):
        raise GovernanceError(
            f"{_UI_CONFLICT_MESSAGE}: invalid ui_implementation_authority state (fail closed)"
        )
    denied = str(section.get("denied_message") or _UI_CONFLICT_MESSAGE)
    normalized = relative_to_root.replace("\\", "/").lower()

    if normalized in tuple(
        str(p).replace("\\", "/").strip().lower()
        for p in section.get("legacy_reference_only_paths", [])
    ):
        raise GovernanceError(
            f"{denied}: legacy/reference-only Python TUI path may not be mutated: "
            f"{relative_to_root}"
        )

    prefixes = tuple(
        str(p).replace("\\", "/").strip().lower().rstrip("*")
        for p in section.get("product_ui_prefixes", [])
    )
    if not any(normalized.startswith(prefix) for prefix in prefixes):
        return
    if normalized.endswith(".py"):
        raise GovernanceError(
            f"{denied}: Python is not an authorized product-UI technology: {relative_to_root}"
        )
    if content is None:
        return
    lowered = content.lower()
    for token in (
        str(t).strip().lower() for t in section.get("forbidden_ui_framework_tokens", [])
    ):
        if token and re.search(rf"\b{re.escape(token)}\b", lowered):
            raise GovernanceError(
                f"{denied}: forbidden UI framework token '{token}' introduced: "
                f"{relative_to_root}"
            )


def _bounded_workspace_path(request: ToolRequest, raw_path: object) -> tuple[Path, str]:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("path must be a non-empty string")
    relative = Path(raw_path.replace("\\", "/").strip())
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("path must stay within the active workspace")
    root = Path(request.context.workspace_root).resolve()
    candidate = (root / relative).resolve()
    try:
        relative_to_root = candidate.relative_to(root).as_posix()
    except ValueError as exc:
        raise ValueError("path escapes the active workspace") from exc
    return candidate, relative_to_root


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def workspace_create_candidate_text_spec() -> ToolSpec:
    return ToolSpec(
        tool_id="workspace.create_candidate_text",
        capability="test_candidate",
        required_arguments=("path", "content"),
        access_class=ToolAccessClass.WRITE,
        network_behavior=ToolNetworkBehavior.NONE,
        risk_class=ToolRiskClass.MEDIUM,
        timeout_seconds=30.0,
        retry_policy="none",
        preconditions=(
            "relative workspace path",
            "target does not already exist",
            "parent directory already exists",
            "active governance allows the write path",
            "active governance allows at least one changed file and the patch size",
        ),
        expected_evidence=("created workspace file", "sha256"),
        failure_modes=(
            "invalid path",
            "forbidden path",
            "write path not allowed",
            "target already exists",
            "patch limit exceeded",
            "write failure",
            "authorization failure",
        ),
    )


def build_workspace_create_candidate_text_handler() -> object:
    def handler(request: ToolRequest) -> ToolExecutionResult:
        candidate, relative_to_root = _bounded_workspace_path(request, request.arguments["path"])
        content = request.arguments["content"]
        if not isinstance(content, str):
            raise ValueError("content must be a string")
        root = Path(request.context.workspace_root).resolve()
        ctx, _configured_root = _resolve_workspace_policy(root, relative_to_root)
        governance = ctx.governance
        _enforce_ui_implementation_authority(governance, relative_to_root, content)

        raw = content.encode("utf-8")
        if len(raw) > _MAX_CREATE_BYTES:
            raise ValueError(f"content exceeds bounded create limit of {_MAX_CREATE_BYTES} bytes")
        if int(governance.get("max_changed_files", 0)) < 1:
            raise GovernanceError(
                "active governance allows zero changed files. The change budget "
                "(max_changed_files) is owner-set; only the owner can raise it."
            )
        max_patch_bytes = int(governance.get("max_patch_bytes", 0))
        if max_patch_bytes < len(raw):
            raise GovernanceError(f"content exceeds active max_patch_bytes ({max_patch_bytes})")
        if not candidate.parent.is_dir():
            raise FileNotFoundError(f"parent directory does not exist: {candidate.parent}")
        if candidate.exists():
            raise FileExistsError(f"create-only target already exists: {relative_to_root}")

        with candidate.open("xb") as handle:
            handle.write(raw)
            handle.flush()
        digest = _sha256_bytes(raw)
        return ToolExecutionResult(
            output={"path": relative_to_root, "created": True, "bytes": len(raw), "sha256": digest},
            evidence=({
                "ref": f"workspace:{request.context.workspace_id}:{relative_to_root}",
                "source_type": "workspace",
                "workspace_id": request.context.workspace_id,
                "path": str(candidate),
                "hash": digest,
                "verified": True,
                "classification": "current_workspace_mutation",
                "metadata": {"relative_path": relative_to_root, "operation_id": request.operation_id, "tool_id": request.tool_id},
            },),
        )

    return handler


def workspace_write_text_spec() -> ToolSpec:
    """Bounded create/update with optimistic concurrency for existing files."""
    return ToolSpec(
        tool_id="workspace.write_text",
        capability="modify",
        required_arguments=("path", "content"),
        optional_arguments=("expected_sha256",),
        access_class=ToolAccessClass.WRITE,
        network_behavior=ToolNetworkBehavior.NONE,
        risk_class=ToolRiskClass.MEDIUM,
        timeout_seconds=30.0,
        retry_policy="none",
        preconditions=(
            "relative workspace path",
            "active governance allows the write path",
            "parent directory already exists",
            "existing files require exact expected_sha256",
            "symlink targets are denied",
            "patch size remains bounded",
        ),
        expected_evidence=("before hash or missing state", "after sha256", "atomic replace"),
        failure_modes=("workspace escape", "forbidden path", "stale write", "symlink target", "patch limit", "write failure"),
    )


def build_workspace_write_text_handler() -> object:
    def handler(request: ToolRequest) -> ToolExecutionResult:
        candidate, relative_to_root = _bounded_workspace_path(request, request.arguments["path"])
        content = request.arguments["content"]
        if not isinstance(content, str):
            raise ValueError("content must be a string")
        root = Path(request.context.workspace_root).resolve()
        ctx, _configured_root = _resolve_workspace_policy(root, relative_to_root)
        governance = ctx.governance
        _enforce_ui_implementation_authority(governance, relative_to_root, content)

        raw = content.encode("utf-8")
        if len(raw) > _MAX_WRITE_BYTES:
            raise ValueError(f"content exceeds bounded write limit of {_MAX_WRITE_BYTES} bytes")
        if int(governance.get("max_changed_files", 0)) < 1:
            raise GovernanceError(
                "active governance allows zero changed files. The change budget "
                "(max_changed_files) is owner-set; only the owner can raise it."
            )
        max_patch_bytes = int(governance.get("max_patch_bytes", 0))
        if max_patch_bytes < len(raw):
            raise GovernanceError(f"content exceeds active max_patch_bytes ({max_patch_bytes})")
        if not candidate.parent.is_dir():
            raise FileNotFoundError(f"parent directory does not exist: {candidate.parent}")
        if candidate.is_symlink():
            raise PermissionError("symlink targets cannot be written")
        if candidate.exists() and not candidate.is_file():
            raise ValueError("workspace.write_text target must be a regular file")

        before_exists = candidate.exists()
        before_sha256 = _sha256_file(candidate) if before_exists else None
        expected = request.arguments.get("expected_sha256")
        expected_text = str(expected).strip().lower() if expected is not None else ""
        if before_exists:
            if not expected_text:
                raise GovernanceError("expected_sha256 is required when updating an existing file")
            if expected_text != before_sha256:
                raise ValueError("expected_sha256 does not match current file; stale overwrite denied")
        elif expected_text:
            raise ValueError("expected_sha256 must be omitted when creating a new file")

        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=str(candidate.parent),
                prefix=".lbe-write-",
                delete=False,
            ) as handle:
                temp_path = Path(handle.name)
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            if before_exists:
                try:
                    os.chmod(temp_path, candidate.stat().st_mode)
                except OSError:
                    pass
            os.replace(temp_path, candidate)
            temp_path = None
        finally:
            if temp_path is not None and temp_path.exists():
                temp_path.unlink(missing_ok=True)

        after_sha256 = _sha256_bytes(raw)
        return ToolExecutionResult(
            output={
                "path": relative_to_root,
                "created": not before_exists,
                "updated": before_exists,
                "bytes": len(raw),
                "before_sha256": before_sha256,
                "sha256": after_sha256,
            },
            evidence=({
                "ref": f"workspace:{request.context.workspace_id}:{relative_to_root}",
                "source_type": "workspace",
                "workspace_id": request.context.workspace_id,
                "path": str(candidate),
                "before_sha256": before_sha256,
                "after_sha256": after_sha256,
                "verified": candidate.is_file() and _sha256_file(candidate) == after_sha256,
                "classification": "current_workspace_mutation",
                "metadata": {"relative_path": relative_to_root, "operation_id": request.operation_id, "tool_id": request.tool_id},
            },),
        )

    return handler


def workspace_patch_spec() -> ToolSpec:
    """Bounded single-file replacement patch with optimistic concurrency."""
    return ToolSpec(
        tool_id="workspace.patch",
        capability="modify",
        required_arguments=("path", "content", "expected_sha256"),
        access_class=ToolAccessClass.WRITE,
        network_behavior=ToolNetworkBehavior.NONE,
        risk_class=ToolRiskClass.MEDIUM,
        timeout_seconds=30.0,
        retry_policy="none",
        preconditions=(
            "relative workspace path",
            "active governance allows the write path",
            "existing target has an exact expected_sha256",
            "absent target requires omitted expected_sha256 (create-new)",
            "patch is one bounded UTF-8 file replacement",
        ),
        expected_evidence=("before hash", "after hash", "unified diff", "atomic replace"),
        failure_modes=("workspace escape", "forbidden path", "stale write", "patch limit", "write failure"),
    )


def build_workspace_patch_handler() -> object:
    write_handler = build_workspace_write_text_handler()

    def handler(request: ToolRequest) -> ToolExecutionResult:
        path = request.arguments["path"]
        content = request.arguments["content"]
        expected = request.arguments.get("expected_sha256")
        if expected is None:
            expected = ""
        if not isinstance(path, str) or not path.strip():
            raise ValueError("path must be a non-empty relative path")
        if not isinstance(content, str):
            raise ValueError("content must be a string")
        if not isinstance(expected, str):
            raise ValueError("expected_sha256 must be a string")

        target, relative_to_root = _bounded_workspace_path(request, path)
        if target.exists():
            if not target.is_file() or target.is_symlink():
                raise ValueError("workspace.patch target must be an existing regular file")
            before = target.read_text(encoding="utf-8")
        else:
            # Create-new patch: an absent target with an omitted/empty
            # expected hash is created through the same governed write
            # handler (which re-enforces policy, bounds, and the race
            # where the target appears first). A non-empty expected hash
            # for a missing target is a stale precondition, not a create.
            if expected.strip():
                raise ValueError("expected_sha256 must be omitted when creating a new file")
            before = ""
        diff = "".join(difflib.unified_diff(
            before.splitlines(keepends=True),
            content.splitlines(keepends=True),
            fromfile=relative_to_root,
            tofile=relative_to_root,
        ))
        result = write_handler(ToolRequest(
            operation_id=request.operation_id,
            tool_id="workspace.write_text",
            arguments={"path": path, "content": content, "expected_sha256": expected},
            context=request.context,
        ))
        output = dict(result.output)
        if output.get("before_sha256") is None:
            # Create-new: report the absent preimage as an empty hash so
            # patch consumers see a uniform string field.
            output["before_sha256"] = ""
        output["patch"] = diff
        evidence = tuple(dict(item) for item in result.evidence)
        if evidence:
            evidence[0]["patch"] = diff
            evidence[0]["metadata"]["tool_id"] = request.tool_id
        return ToolExecutionResult(output=output, evidence=evidence)

    return handler


def process_run_registered_spec() -> ToolSpec:
    return ToolSpec(
        tool_id="process.run_registered",
        capability="inspect",
        required_arguments=("command_id",),
        access_class=ToolAccessClass.READ,
        network_behavior=ToolNetworkBehavior.NONE,
        risk_class=ToolRiskClass.LOW,
        timeout_seconds=300.0,
        retry_policy="none",
        preconditions=("command id exists in LBE-owned catalog", "shell=false", "cwd is canonical workspace"),
        expected_evidence=("argv", "exit code", "bounded stdout/stderr"),
        failure_modes=("unregistered command", "process timeout", "process spawn failure"),
    )


def build_process_run_registered_handler() -> object:
    def handler(request: ToolRequest) -> ToolExecutionResult:
        command_id = str(request.arguments["command_id"]).strip()
        argv = _REGISTERED_PROCESS_COMMANDS.get(command_id)
        if argv is None:
            raise GovernanceError(f"process command is not registered: {command_id}")
        executable = argv[0]
        if executable == "git" and shutil.which("git") is None:
            raise FileNotFoundError("git executable is unavailable")
        completed = subprocess.run(
            list(argv),
            cwd=Path(request.context.workspace_root).resolve(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
            shell=False,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )
        stdout = completed.stdout[-_MAX_PROCESS_OUTPUT:]
        stderr = completed.stderr[-_MAX_PROCESS_OUTPUT:]
        return ToolExecutionResult(
            output={"command_id": command_id, "argv": list(argv), "exit_code": completed.returncode, "stdout": stdout, "stderr": stderr},
            evidence=({
                "ref": f"process:{request.operation_id}",
                "source_type": "runtime",
                "verified": True,
                "command_id": command_id,
                "argv": list(argv),
                "exit_code": completed.returncode,
                "metadata": {"operation_id": request.operation_id, "tool_id": request.tool_id, "shell": False},
            },),
        )

    return handler


def git_status_spec() -> ToolSpec:
    return ToolSpec(
        tool_id="git.status",
        capability="inspect",
        required_arguments=(),
        access_class=ToolAccessClass.READ,
        network_behavior=ToolNetworkBehavior.NONE,
        risk_class=ToolRiskClass.LOW,
        expected_evidence=("primary repository root", "branch", "porcelain status"),
        failure_modes=("git unavailable", "not primary repository", "not main branch"),
    )


def git_stage_paths_spec() -> ToolSpec:
    return ToolSpec(
        tool_id="git.stage_paths",
        capability="modify",
        required_arguments=("paths_json",),
        access_class=ToolAccessClass.WRITE,
        network_behavior=ToolNetworkBehavior.NONE,
        risk_class=ToolRiskClass.MEDIUM,
        preconditions=("primary .git directory", "branch main", "paths were mutated by governed LBE tools in current turn"),
        expected_evidence=("staged paths", "branch main"),
        failure_modes=("worktree/branch mismatch", "path not governed this turn", "git add failure"),
    )


def git_commit_staged_spec() -> ToolSpec:
    return ToolSpec(
        tool_id="git.commit_staged",
        capability="modify",
        required_arguments=("message",),
        access_class=ToolAccessClass.WRITE,
        network_behavior=ToolNetworkBehavior.NONE,
        risk_class=ToolRiskClass.HIGH,
        preconditions=("primary .git directory", "branch main", "all staged paths were governed mutations in current turn", "hooks disabled for deterministic execution"),
        expected_evidence=("commit sha", "staged path set"),
        failure_modes=("worktree/branch mismatch", "foreign staged path", "empty staged set", "commit failure"),
    )


def _run_git(root: Path, *args: str, timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
    if shutil.which("git") is None:
        raise FileNotFoundError("git executable is unavailable")
    return subprocess.run(
        ["git", *args],
        cwd=root,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        shell=False,
    )


def _require_primary_main_git(root: Path) -> None:
    if not (root / ".git").is_dir():
        raise GovernanceError("Git mutation requires the primary repository workspace; linked worktrees are denied")
    top = _run_git(root, "rev-parse", "--show-toplevel")
    if top.returncode != 0 or Path(top.stdout.strip()).resolve() != root:
        raise GovernanceError("active workspace is not the primary Git repository root")
    branch = _run_git(root, "branch", "--show-current")
    if branch.returncode != 0 or branch.stdout.strip() != "main":
        raise GovernanceError("Git mutation is allowed only on canonical main")


def build_git_status_handler() -> object:
    def handler(request: ToolRequest) -> ToolExecutionResult:
        root = Path(request.context.workspace_root).resolve()
        _require_primary_main_git(root)
        status = _run_git(root, "status", "--short", "--branch")
        if status.returncode != 0:
            raise RuntimeError(status.stderr.strip() or "git status failed")
        return ToolExecutionResult(
            output={"branch": "main", "status": status.stdout},
            evidence=({"ref": f"git:{request.operation_id}:status", "source_type": "runtime", "verified": True, "branch": "main", "status": status.stdout, "metadata": {"operation_id": request.operation_id, "tool_id": request.tool_id}},),
        )
    return handler


def _parse_paths_json(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, str):
        raise ValueError("paths_json must be a JSON string array")
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("paths_json must be valid JSON") from exc
    if not isinstance(value, list) or not value or len(value) > _MAX_GIT_PATHS:
        raise ValueError(f"paths_json must contain between 1 and {_MAX_GIT_PATHS} paths")
    paths: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("git paths must be non-empty strings")
        relative = Path(item.replace("\\", "/").strip())
        if relative.is_absolute() or ".." in relative.parts or not relative.parts:
            raise ValueError("git paths must stay within the active workspace")
        paths.append(relative.as_posix())
    if len(set(paths)) != len(paths):
        raise ValueError("git paths must be unique")
    return tuple(paths)


def build_git_stage_paths_handler(allowed_paths: Callable[[], frozenset[str]]) -> object:
    def handler(request: ToolRequest) -> ToolExecutionResult:
        root = Path(request.context.workspace_root).resolve()
        _require_primary_main_git(root)
        paths = _parse_paths_json(request.arguments["paths_json"])
        permitted = allowed_paths()
        unexpected = tuple(path for path in paths if path not in permitted)
        if unexpected:
            raise GovernanceError("git staging is limited to paths mutated by governed LBE tools in this turn: " + ", ".join(unexpected))
        result = _run_git(root, "add", "--", *paths)
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or "git add failed")
        staged = _run_git(root, "diff", "--cached", "--name-only", "--", *paths)
        if staged.returncode != 0:
            raise RuntimeError(staged.stderr.strip() or "git staged-path inspection failed")
        staged_paths = tuple(line.strip().replace("\\", "/") for line in staged.stdout.splitlines() if line.strip())
        return ToolExecutionResult(
            output={"branch": "main", "staged_paths": list(staged_paths)},
            evidence=({"ref": f"git:{request.operation_id}:stage", "source_type": "runtime", "verified": set(staged_paths).issubset(permitted), "branch": "main", "staged_paths": list(staged_paths), "metadata": {"operation_id": request.operation_id, "tool_id": request.tool_id}},),
        )
    return handler


def _run_implementation_gate(root: Path) -> tuple[bool, str]:
    """Every sanctioned LBE runtime commit must pass the canonical machine gate.

    Canonical repository workspaces carry scripts/check-implementation-gate.py
    (wired into .githooks/pre-commit for interactive commits); the governed
    commit tool enforces the same verdict here instead of silently neutering
    hooks. Installed runtime workspaces carry no gate file and are documented
    limitations, not escape hatches.
    """
    gate = root / "scripts" / "check-implementation-gate.py"
    if not gate.is_file():
        return True, "gate absent from workspace"
    result = subprocess.run(
        [sys.executable, str(gate)],
        cwd=root,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=120.0,
        check=False,
    )
    detail = (result.stderr or result.stdout).decode("utf-8", errors="replace").strip()
    return result.returncode == 0, detail


def build_git_commit_staged_handler(allowed_paths: Callable[[], frozenset[str]]) -> object:
    def handler(request: ToolRequest) -> ToolExecutionResult:
        root = Path(request.context.workspace_root).resolve()
        _require_primary_main_git(root)
        message = str(request.arguments["message"]).strip()
        if not message or len(message) > 200 or "\n" in message or "\r" in message:
            raise ValueError("commit message must be one non-empty line of at most 200 characters")
        staged = _run_git(root, "diff", "--cached", "--name-only")
        if staged.returncode != 0:
            raise RuntimeError(staged.stderr.strip() or "git staged-path inspection failed")
        staged_paths = tuple(line.strip().replace("\\", "/") for line in staged.stdout.splitlines() if line.strip())
        if not staged_paths:
            raise GovernanceError("no staged changes are available for commit")
        permitted = allowed_paths()
        foreign = tuple(path for path in staged_paths if path not in permitted)
        if foreign:
            raise GovernanceError("refusing to commit paths not mutated by governed LBE tools in this turn: " + ", ".join(foreign))
        gate_ok, gate_detail = _run_implementation_gate(root)
        if not gate_ok:
            raise GovernanceError(f"implementation gate blocked commit: {gate_detail}")
        with tempfile.TemporaryDirectory(prefix="lbe-empty-git-hooks-") as hooks_dir:
            commit = _run_git(root, "-c", f"core.hooksPath={hooks_dir}", "commit", "-m", message, timeout=120.0)
        if commit.returncode != 0:
            raise RuntimeError(commit.stderr.strip() or commit.stdout.strip() or "git commit failed")
        head = _run_git(root, "rev-parse", "HEAD")
        if head.returncode != 0:
            raise RuntimeError(head.stderr.strip() or "cannot resolve committed HEAD")
        sha = head.stdout.strip()
        return ToolExecutionResult(
            output={"branch": "main", "commit": sha, "committed_paths": list(staged_paths)},
            evidence=({"ref": f"git:{request.operation_id}:commit:{sha}", "source_type": "runtime", "verified": True, "branch": "main", "commit": sha, "committed_paths": list(staged_paths), "metadata": {"operation_id": request.operation_id, "tool_id": request.tool_id, "hooks_neutered": True, "implementation_gate": "PASS" if gate_ok else "ABSENT"}},),
        )
    return handler


# Bounded output need for one governed tool step (a tool call plus a short rationale).
# It intersects with the configured cap and the LBE ceiling; it never raises them.
_TOOL_STEP_MAX_OUTPUT_TOKENS = 2048


class _ReceiptTrackingOrchestrator(GovernedToolOrchestrator):
    def __init__(
        self,
        *,
        registry: ToolRegistry,
        owner_authority: Callable[[], OwnerAuthorityAuthorization | None],
    ) -> None:
        super().__init__(registry=registry)
        self._observed_receipts: list[ToolReceipt] = []
        self._observed_receipt_ids: set[str] = set()
        self._owner_authority = owner_authority

    @property
    def observed_receipts(self) -> tuple[ToolReceipt, ...]:
        return tuple(self._observed_receipts)

    def invoke(self, request: ToolRequest) -> ToolReceipt:
        registered = self._registry.get(request.tool_id)
        if registered is not None and registered.spec.access_class is ToolAccessClass.WRITE:
            authority = self._owner_authority()
            proposed_paths = _proposed_mutation_paths(request)
            blocker = "no proven owner evidence package was supplied"
            if authority is not None:
                blocker = next(
                    (
                        reason
                        for path in proposed_paths
                        if (reason := authority.pre_execution_blocker(path)) is not None
                    ),
                    None,
                )
            if authority is None or blocker is not None:
                guidance = owner_denial_guidance(
                    blocker or "owner authority was not proven", authority, proposed_paths
                )
                receipt = ToolReceipt(
                    operation_id=request.operation_id,
                    tool_id=request.tool_id,
                    status=ToolReceiptStatus.DENIED,
                    authorization=None,
                    output={
                        "satisfiable_by": guidance["satisfiable_by"],
                        "next_step": guidance["next_step"],
                        "allowed_paths": guidance["allowed_paths"],
                        "proposed_paths": guidance["proposed_paths"],
                    },
                    error_code=OWNER_AUTHORITY_BLOCKER,
                    error_message=str(guidance["message"]),
                )
                if receipt.receipt_id not in self._observed_receipt_ids:
                    self._observed_receipt_ids.add(receipt.receipt_id)
                    self._observed_receipts.append(receipt)
                return receipt
            # Owner authority is proven; the workspace's own implementation gate must also
            # have a valid intent covering these paths (only when that workspace opts in).
            intent_block = intent_gate.check_paths(Path(request.context.workspace_root), proposed_paths)
            if intent_block is not None:
                receipt = ToolReceipt(
                    operation_id=request.operation_id,
                    tool_id=request.tool_id,
                    status=ToolReceiptStatus.DENIED,
                    authorization=None,
                    output=intent_block.output(),
                    error_code=intent_gate.INTENT_GATE_BLOCKED,
                    error_message=intent_block.message(),
                )
                if receipt.receipt_id not in self._observed_receipt_ids:
                    self._observed_receipt_ids.add(receipt.receipt_id)
                    self._observed_receipts.append(receipt)
                return receipt
        receipt = super().invoke(request)
        if receipt.receipt_id not in self._observed_receipt_ids:
            self._observed_receipt_ids.add(receipt.receipt_id)
            self._observed_receipts.append(receipt)
        return receipt


def _proposed_mutation_paths(request: ToolRequest) -> tuple[str, ...]:
    if request.tool_id in {"workspace.create_candidate_text", "workspace.write_text", "workspace.patch"}:
        path = str(request.arguments.get("path", "")).replace("\\", "/").strip()
        return (path,) if path else ("<missing-path>",)
    if request.tool_id == "git.stage_paths":
        try:
            paths = json.loads(str(request.arguments.get("paths_json", "[]")))
        except json.JSONDecodeError:
            return ("<invalid-paths-json>",)
        return tuple(str(path).replace("\\", "/").strip() for path in paths)
    if request.tool_id == "git.commit_staged":
        return ()
    return ("<unresolved-write-target>",)


class _GovernedCodingControllerBase:
    """Shared LBE-owned coding authority used by replaceable reasoning engines."""

    def __init__(
        self,
        *,
        runtime: SessionMemoryRuntimeBridge,
        provider_id: str,
        provider_config: ProviderConfig,
        engine_id: str,
        external_capabilities: Iterable[object] = (),
        skill_resolver: Callable[[str], ResolvedAdvisorySkills | None] | None = None,
    ) -> None:
        if not isinstance(runtime, SessionMemoryRuntimeBridge):
            raise TypeError("runtime must be SessionMemoryRuntimeBridge")
        if not isinstance(provider_config, ProviderConfig):
            raise TypeError("provider_config must be ProviderConfig")
        clean_provider = str(provider_id).strip()
        clean_engine = str(engine_id).strip()
        if not clean_provider:
            raise ValueError("provider_id must be non-empty")
        if not clean_engine:
            raise ValueError("engine_id must be non-empty")
        if runtime.session_state.provider_id != clean_provider:
            raise ValueError("provider identity does not match persisted session")
        # The persisted session is the single model authority for the model, and a
        # declared config provider_id must still agree with the session before
        # credentials are routed. Only the model is bound: a native transport
        # (anthropic, gemini, openai responses) is not an OpenAI-compatible
        # endpoint and never carried a provider_id, so the compatible-endpoint
        # rules in reasoning_config.bind_provider_config_to_session do not apply
        # at this layer. That helper owns the product-entry config path, not the
        # controller, and delegating to it here rejected implemented transports.
        session_model = (runtime.session_state.provider_model or "").strip()
        if not session_model:
            raise ValueError("persisted session does not have a selected model")
        declared_provider_id = provider_config.provider_id
        if declared_provider_id is not None and declared_provider_id.strip() != clean_provider:
            raise ValueError(
                "provider config identity does not match persisted session provider; "
                "refusing to route credentials"
            )
        if provider_config.model.strip() != session_model:
            provider_config = replace(provider_config, model=session_model)
        persisted_engine = runtime.session_state.reasoning_engine or "native-lbe"
        if persisted_engine != clean_engine:
            raise ValueError(
                f"reasoning engine does not match persisted session: "
                f"{clean_engine} != {persisted_engine}"
            )

        state = runtime.session_state
        decision = resolve_mode(ModeRequest(
            intent="fix_issue",
            permission=state.permission or "read_only",
            runtime_policy=state.runtime_policy or "audit",
            workspace_root=str(runtime.workspace_root),
        ))
        if decision.mode != "coding":
            raise ValueError("governed coding controller requires resolved coding mode")

        self._runtime = runtime
        self._provider_id = clean_provider
        self._provider_config = provider_config
        self._engine_id = clean_engine
        self._context = ToolExecutionContext(
            mode_decision=decision,
            workspace_id=runtime.project_workspace_id,
            workspace_root=runtime.workspace_root,
            configured_root_id=runtime.project_workspace_id,
        )
        self._governed_mutation_paths: set[str] = set()
        self._owner_authority: OwnerAuthorityAuthorization | None = None
        self._receipt_correlations: dict[str, dict[str, str]] = {}
        self._history = SessionOperationalHistory(store=runtime.store)
        self._active_parent_turn_id: str | None = None
        self._skill_resolver = skill_resolver

        registry = ToolRegistry()
        registry.register(workspace_read_spec(), build_workspace_read_handler(EvidenceService()))
        registry.register(workspace_list_spec(), build_workspace_list_handler())
        registry.register(workspace_glob_spec(), build_workspace_glob_handler())
        registry.register(workspace_search_spec(), build_workspace_search_handler(EvidenceService()))
        registry.register(
            workspace_create_candidate_text_spec(),
            build_workspace_create_candidate_text_handler(),
        )
        registry.register(workspace_write_text_spec(), build_workspace_write_text_handler())
        registry.register(process_run_registered_spec(), build_process_run_registered_handler())
        registry.register(git_status_spec(), build_git_status_handler())
        registry.register(
            git_stage_paths_spec(),
            build_git_stage_paths_handler(lambda: frozenset(self._governed_mutation_paths)),
        )
        registry.register(
            git_commit_staged_spec(),
            build_git_commit_staged_handler(lambda: frozenset(self._governed_mutation_paths)),
        )
        self._registry = registry
        self._external_capabilities: tuple[object, ...] = ()
        if external_capabilities:
            from .external_capabilities import register_external_capabilities

            self._external_capabilities = tuple(
                register_external_capabilities(self._registry, external_capabilities)
            )
        self._rebuild_guidance()
        self._orchestrator = _ReceiptTrackingOrchestrator(
            registry=registry,
            owner_authority=lambda: self._owner_authority,
        )

    def _rebuild_guidance(self, task: str | None = None, task_id: str | None = None) -> None:
        resolved_skills = self._skill_resolver(task) if task is not None and self._skill_resolver else None
        # The persisted completion contract is the task's durable success criteria;
        # the reasoner sees it every turn. Corrupt contracts fail closed in load().
        completion_contract = (
            TaskCompletionContractPersistence(self._runtime.store).load(
                session_id=self._runtime.session_id,
                task_id=task_id,
                project_workspace_id=self._runtime.project_workspace_id,
            )
            if task_id
            else None
        )
        self._guidance = build_agent_guidance(
            mode_decision=self._context.mode_decision,
            workspace_root=self._runtime.workspace_root,
            tools=self._registry.specs(),
            task=task,
            resolved_skills=resolved_skills,
            completion_contract=completion_contract,
        )

    @property
    def engine_id(self) -> str:
        return self._engine_id

    @property
    def external_capabilities(self) -> tuple[object, ...]:
        return self._external_capabilities

    @property
    def governed_tool_projection(self) -> tuple[dict[str, str], ...]:
        """Authoritative read-only tool + R6C policy projection for product clients."""
        return self._orchestrator.project_registry_payload(self._context)

    def _record_mutation_path(self, receipt: ToolReceipt) -> None:
        if (
            receipt.status is ToolReceiptStatus.EXECUTED
            and (registered := self._registry.get(receipt.tool_id)) is not None
            and registered.spec.access_class is ToolAccessClass.WRITE
        ):
            path = str((receipt.output or {}).get("path", "")).strip()
            if path:
                self._governed_mutation_paths.add(path.replace("\\", "/"))

    def _record_receipt_correlation(
        self,
        receipt: ToolReceipt,
        *,
        provider_tool_call_id: str | None,
        lbe_call_id: str | None,
    ) -> None:
        correlation: dict[str, str] = {}
        if provider_tool_call_id:
            correlation["provider_tool_call_id"] = str(provider_tool_call_id)
        if lbe_call_id:
            correlation["lbe_call_id"] = str(lbe_call_id)
        if correlation:
            self._receipt_correlations[receipt.receipt_id] = correlation

    def _correlated_receipt_payload(self, receipt: ToolReceipt) -> dict[str, object]:
        payload = _receipt_payload(receipt)
        payload.update(self._receipt_correlations.get(receipt.receipt_id, {}))
        return payload

    def _deterministic_result(
        self,
        *,
        turn_id: str,
        provider_output: str,
        extra: Mapping[str, object] | None = None,
    ) -> dict[str, object]:
        receipts = self._orchestrator.observed_receipts
        actual_paths = tuple(sorted(self._governed_mutation_paths))
        owner_scope_violation = None
        if self._owner_authority is not None:
            owner_scope_violation = next(
                (
                    self._owner_authority.pre_execution_blocker(path)
                    for path in actual_paths
                    if self._owner_authority.pre_execution_blocker(path) is not None
                ),
                None,
            )
        owner_decision = (
            self._owner_authority.decision_payload(
                decision="DENY" if owner_scope_violation else "ALLOW",
                actual_paths=actual_paths,
                blocking_reason=owner_scope_violation,
            )
            if self._owner_authority is not None
            else {
                "rule": OWNER_AUTHORITY_BLOCKER,
                "post_execution_rule": OWNER_SCOPE_VIOLATION,
                "decision": (
                    "DENY"
                    if self._mutated()
                    or any(receipt.error_code == OWNER_AUTHORITY_BLOCKER for receipt in receipts)
                    else "NOT_APPLICABLE"
                ),
                "blocking_reason": "no proven owner evidence package was supplied",
                "scope": {"actual_paths": list(actual_paths)},
            }
        )
        payload: dict[str, object] = {
            "runtime": "governed_provider",
            "turn_id": turn_id,
            "provider_id": self._provider_id,
            "provider_model": self._provider_config.model.strip(),
            "reasoning_engine": self._engine_id,
            "governed_tool_receipts": [self._correlated_receipt_payload(receipt) for receipt in receipts],
            "governed_tool_projection": [
                # Execution truth: one entry per governed receipt with its own
                # authorization decision. The authorized capability catalog the model
                # is offered is projected separately under workspace_profile.
                _governed_tool_projection(receipt, self._registry)
                for receipt in receipts
            ],
            "provider_output": provider_output,
            "agent_guidance": self._guidance.audit_payload(),
            "governed_mutation_paths": list(actual_paths),
            "owner_authority_decision": owner_decision,
            "external_capabilities": [
                getattr(item, "audit_payload", lambda: {})()
                for item in self._external_capabilities
            ],
            "direct_native_mutation_tools_exposed": False,
            "lbe_completion_truth": False,
        }
        if extra:
            payload.update(dict(extra))
        return payload

    def _bind_owner_authority(self, request: LBERequest) -> None:
        package = request.owner_authority_package()
        self._owner_authority = (
            OwnerAuthorityAuthorization.from_mapping(package)
            if package is not None
            else None
        )

    def _activate_parent_turn(self, parent_turn_id: str | None) -> None:
        if parent_turn_id is None:
            self._active_parent_turn_id = None
            return
        clean_turn = str(parent_turn_id).strip()
        if not clean_turn:
            raise ValueError("parent_turn_id must not be empty")
        turn = self._history.get_turn(turn_id=clean_turn)
        if turn is None:
            raise ValueError("parent operational turn was not found")
        if turn.session_id != self._runtime.session_id:
            raise ValueError("parent operational turn does not belong to the active session")
        if turn.status.value != "running":
            raise ValueError("parent operational turn is not running")
        self._active_parent_turn_id = clean_turn
        if self._registry.get("subagent.delegate") is not None:
            return

        from .external_capabilities import (
            ExternalCapabilityKind,
            ExternalCapabilityRegistration,
            register_external_capabilities,
        )

        registration = ExternalCapabilityRegistration(
            adapter_id="lbe.subagent.delegate",
            kind=ExternalCapabilityKind.SUBAGENT,
            tool_id="subagent.delegate",
            description=(
                "Delegate one bounded child reasoning task under the same LBE "
                "workspace/policy authority. Recursive child delegation is disabled."
            ),
            handler=self._execute_subagent_delegate,
            required_arguments=("task",),
            optional_arguments=("role",),
            access_class=ToolAccessClass.READ,
            network_behavior=ToolNetworkBehavior.OPTIONAL,
            risk_class=ToolRiskClass.MEDIUM,
            timeout_seconds=max(60.0, float(self._provider_config.timeout_seconds) + 5.0),
            retry_policy="none",
            expected_evidence=("child-agent lifecycle", "ToolReceipt correlation"),
            failure_modes=(
                "authorization failure",
                "child provider failure",
                "child runtime failure",
            ),
        )
        registered = register_external_capabilities(self._registry, (registration,))
        self._external_capabilities = (*self._external_capabilities, *registered)
        self._rebuild_guidance()

    def _execute_subagent_delegate(self, request: ToolRequest) -> ToolExecutionResult:
        parent_turn_id = self._active_parent_turn_id
        if parent_turn_id is None:
            raise RuntimeError("subagent delegation requires an authoritative parent turn")
        task = str(request.arguments.get("task") or "").strip()
        role = str(request.arguments.get("role") or "delegated child").strip()
        if not task:
            raise ValueError("subagent.delegate requires task")

        child_tools = tuple(
            spec.tool_id
            for spec in self._registry.specs()
            if not spec.tool_id.startswith("subagent.")
        )
        child_run = self._history.create_child_agent_run(
            session_id=self._runtime.session_id,
            turn_id=parent_turn_id,
            correlation_id=request.operation_id,
            parent_agent=f"{self._engine_id}:{self._provider_id}",
            child_tools=child_tools,
            recursive_spawn_authorized=False,
            authorization_rationale=(
                "LBE admitted bounded delegated reasoning; child execution remains "
                "behind the parent ToolRegistry and R6C authorization."
            ),
        )
        child_session_id = f"child-{uuid4().hex}"
        state = self._runtime.session_state
        from ..login_agent_transport import is_login_agent

        login_child = is_login_agent(self._provider_id)
        SessionMemoryRuntimeBridge(
            database_path=self._runtime.store.database_path,
            project_workspace_id=self._runtime.project_workspace_id,
            workspace_root=self._runtime.workspace_root,
            session_id=child_session_id,
            mode=state.mode,
            permission=state.permission,
            runtime_policy=state.runtime_policy,
            provider_id=state.provider_id,
            provider_model=state.provider_model,
            active_profile_id=state.active_profile_id,
            permission_policy_id=state.permission_policy_id,
            evidence_policy_id=state.evidence_policy_id,
            reasoning_engine="native-lbe" if login_child else "cline",
        )
        self._history.start_child_agent_run(
            session_id=self._runtime.session_id,
            turn_id=parent_turn_id,
            child_agent_run_id=child_run.child_agent_run_id,
            child_session_id=child_session_id,
        )

        allowed_specs = tuple(
            spec for spec in self._registry.specs() if not spec.tool_id.startswith("subagent.")
        )
        child_status = ChildAgentStatus.FAILED
        output_text = ""
        error_message: str | None = None

        def on_child_tool_receipt(frame: object, receipt: ToolReceipt) -> None:
            self._record_mutation_path(receipt)
            provider_tool_call_id = getattr(frame, "cline_tool_call_id", None)
            lbe_call_id = getattr(frame, "lbe_call_id", None)
            self._record_receipt_correlation(
                receipt,
                provider_tool_call_id=provider_tool_call_id,
                lbe_call_id=lbe_call_id,
            )
            self._history.project_tool_receipt(
                session_id=self._runtime.session_id,
                turn_id=parent_turn_id,
                item_id=child_run.child_agent_run_id,
                receipt=receipt,
                provider_tool_call_id=provider_tool_call_id,
                lbe_call_id=lbe_call_id,
            )
            return None

        if login_child:
            return self._execute_login_child(
                task=task,
                role=role,
                child_agent_run_id=child_run.child_agent_run_id,
                child_session_id=child_session_id,
                on_tool_receipt=on_child_tool_receipt,
            )

        from .cline_stdio_bridge import GovernedClineWorker
        from .cline_stdio_protocol import BridgeFrame, PROTOCOL_VERSION

        worker = GovernedClineWorker()
        provider: dict[str, object] = {
            "provider_id": self._provider_id,
            "model_id": self._provider_config.model.strip(),
            "base_url": _cline_provider_base_url(self._provider_config.endpoint),
        }
        if self._provider_config.api_key:
            provider["api_key"] = self._provider_config.api_key

        try:
            ready = worker.start(
                BridgeFrame(
                    protocol_version=PROTOCOL_VERSION,
                    message_id=f"child-start-{uuid4().hex}",
                    message_type="runtime.start",
                    session_id=child_session_id,
                    turn_id=child_run.child_agent_run_id,
                    payload={
                        "provider": provider,
                        "allowed_tools": [
                            _cline_allowed_tool_definition(spec) for spec in allowed_specs
                        ],
                        "system_prompt": (
                            f"{self._guidance.prompt}\n\n"
                            "You are an LBE-governed delegated child. "
                            "Use only the supplied LBE proxy tools. "
                            "Recursive delegation is unavailable.\n"
                            f"Assigned role: {role}"
                        ),
                        "max_iterations": 8,
                    },
                )
            )
            if ready.payload.get("provider_configured") is not True:
                raise RuntimeError("delegated Cline runtime did not configure the provider")
            result = worker.execute_turn(
                BridgeFrame(
                    protocol_version=PROTOCOL_VERSION,
                    message_id=f"child-turn-{uuid4().hex}",
                    message_type="turn.execute",
                    session_id=child_session_id,
                    turn_id=child_run.child_agent_run_id,
                    payload={"text": task},
                ),
                orchestrator=self._orchestrator,
                context=self._context,
                timeout_seconds=max(
                    60.0, float(self._provider_config.timeout_seconds) + 5.0
                ),
                on_tool_receipt=on_child_tool_receipt,
            )
            output_text = str(result.payload.get("output_text") or "")
            if result.message_type == "turn.completed":
                child_status = ChildAgentStatus.COMPLETED
            else:
                child_status = ChildAgentStatus.FAILED
                error_message = str(
                    result.payload.get("message")
                    or result.payload.get("code")
                    or "delegated child runtime failed"
                )
        except Exception as exc:
            child_status = ChildAgentStatus.FAILED
            error_message = f"{type(exc).__name__}: {exc}"
        finally:
            if worker.is_running:
                try:
                    worker.shutdown(
                        BridgeFrame(
                            protocol_version=PROTOCOL_VERSION,
                            message_id=f"child-shutdown-{uuid4().hex}",
                            message_type="runtime.shutdown",
                            session_id=child_session_id,
                            turn_id=child_run.child_agent_run_id,
                            payload={},
                        )
                    )
                except Exception:
                    worker.terminate()

        return ToolExecutionResult(
            output={
                "child_agent_run_id": child_run.child_agent_run_id,
                "child_session_id": child_session_id,
                "child_status": child_status.value,
                "output_text": output_text,
                "error_message": error_message,
            }
        )

    def _execute_login_child(
        self,
        *,
        task: str,
        role: str,
        child_agent_run_id: str,
        child_session_id: str,
        on_tool_receipt: Callable[[object, ToolReceipt], None],
    ) -> ToolExecutionResult:
        """Run a login-platform child through the selected CLI and LBE tool authority."""
        from types import SimpleNamespace

        adapter = build_native_provider_event_adapter(
            provider_id=self._provider_id, config=self._provider_config
        )
        specs = tuple(
            spec for spec in self._registry.specs() if not spec.tool_id.startswith("subagent.")
        )
        messages: list[dict[str, object]] = [
            {"role": "system", "content": (
                f"{self._guidance.prompt}\n\n"
                "You are an LBE-governed delegated child. Use only supplied LBE proxy tools. "
                f"Recursive delegation is unavailable. Assigned role: {role}"
            )},
            {"role": "user", "content": task},
        ]
        output_text = ""
        error_message: str | None = None
        child_status = ChildAgentStatus.FAILED
        # One sequence per child run: an id reused across iterations makes the
        # orchestrator replay an earlier receipt instead of running the new call.
        child_call_seq = itertools.count(1)
        try:
            for iteration in range(8):
                call_ids: dict[str, str] = {}
                events = adapter.complete(
                    messages=tuple(messages),
                    provider_id=self._provider_id,
                    lbe_call_id_for_provider_tool_call=lambda provider_call_id: call_ids.setdefault(
                        provider_call_id, f"lbe-{child_agent_run_id}-{next(child_call_seq)}"
                    ),
                    tools=tuple(_provider_tool_definition(index, spec) for index, spec in enumerate(specs)),
                    max_output_tokens=_TOOL_STEP_MAX_OUTPUT_TOKENS,
                )
                error = _provider_event_error(events)
                if error is not None:
                    error_message = f"{error.code}: {error.message}"
                    break
                output_text = _message_text(events) or output_text
                calls = tuple(event for event in events if event.event_type is ModelEventType.TOOL_CALL_COMPLETED)
                if not calls:
                    if any(event.event_type is ModelEventType.TURN_COMPLETED for event in events):
                        child_status = ChildAgentStatus.COMPLETED
                    else:
                        error_message = "delegated login-agent turn was incomplete"
                    break
                messages.append(_assistant_tool_message(output_text, calls))
                for event in calls:
                    assert event.provider_tool_call_id is not None
                    assert event.tool_name is not None
                    tool_id = _tool_id_for_provider_name(event.tool_name, specs)
                    receipt = self._orchestrator.invoke(ToolRequest(
                        operation_id=f"{child_agent_run_id}:{event.lbe_call_id}",
                        tool_id=tool_id,
                        arguments=dict(event.tool_arguments or {}),
                        context=self._context,
                    ))
                    on_tool_receipt(SimpleNamespace(
                        cline_tool_call_id=event.provider_tool_call_id,
                        lbe_call_id=event.lbe_call_id,
                    ), receipt)
                    messages.append({
                        "role": "tool", "tool_call_id": event.provider_tool_call_id,
                        "content": json.dumps(_receipt_payload(receipt), ensure_ascii=False, sort_keys=True),
                    })
            else:
                error_message = "delegated login-agent exceeded the eight-iteration tool limit"
        except Exception as exc:
            error_message = f"{type(exc).__name__}: {exc}"
        return ToolExecutionResult(output={
            "child_agent_run_id": child_agent_run_id,
            "child_session_id": child_session_id,
            "child_status": child_status.value,
            "output_text": output_text,
            "error_message": error_message,
        })

    def _persist_subagent_receipt(
        self,
        *,
        receipt: ToolReceipt,
        provider_tool_call_id: str | None,
        lbe_call_id: str | None,
    ) -> ProviderToolContinuation | None:
        if receipt.tool_id != "subagent.delegate":
            return None
        if receipt.status is not ToolReceiptStatus.EXECUTED:
            return None
        parent_turn_id = self._active_parent_turn_id
        if parent_turn_id is None:
            raise RuntimeError("subagent receipt has no authoritative parent turn")
        if not provider_tool_call_id or not lbe_call_id:
            raise ValueError("subagent receipt is missing provider/LBE correlation identity")
        output = dict(receipt.output or {})
        child_agent_run_id = str(output.get("child_agent_run_id") or "").strip()
        if not child_agent_run_id:
            raise ValueError("subagent receipt has no child_agent_run_id")
        raw_status = str(output.get("child_status") or "").strip()
        try:
            child_status = ChildAgentStatus(raw_status)
        except ValueError:
            child_status = ChildAgentStatus.FAILED

        self._history.project_tool_receipt(
            session_id=self._runtime.session_id,
            turn_id=parent_turn_id,
            item_id=child_agent_run_id,
            receipt=receipt,
            provider_tool_call_id=provider_tool_call_id,
            lbe_call_id=lbe_call_id,
        )
        evidence_ref = next(
            (
                str(item.get("evidence_ref"))
                for item in receipt.evidence
                if isinstance(item, Mapping) and item.get("evidence_ref")
            ),
            None,
        )
        self._history.finalize_child_agent_run(
            session_id=self._runtime.session_id,
            turn_id=parent_turn_id,
            child_agent_run_id=child_agent_run_id,
            status=child_status,
            receipt_id=receipt.receipt_id,
            evidence_ref=evidence_ref,
            authorization_rationale=(
                None
                if receipt.authorization is None
                else receipt.authorization.rationale
            ),
        )
        return continuation_from_persisted_child_result(
            history=self._history,
            session_id=self._runtime.session_id,
            turn_id=parent_turn_id,
            child_agent_run_id=child_agent_run_id,
        )

    @staticmethod
    def _continuation_payload(
        continuation: ProviderToolContinuation,
        receipt: ToolReceipt,
    ) -> dict[str, object]:
        return {
            "status": receipt.status.value,
            "output": dict(continuation.output),
            "evidence": [dict(item) for item in receipt.evidence],
            "error_code": receipt.error_code,
            "error_message": receipt.error_message,
            "receipt_id": continuation.tool_receipt_id,
            "operation_id": continuation.runtime_operation_id,
            "tool_id": continuation.tool_name,
            "is_error": continuation.is_error,
        }

    def _mutated(self) -> bool:
        return any(
            receipt.status is ToolReceiptStatus.EXECUTED
            and (registered := self._registry.get(receipt.tool_id)) is not None
            and registered.spec.access_class is ToolAccessClass.WRITE
            for receipt in self._orchestrator.observed_receipts
        )

    def _response(
        self,
        *,
        task_id: str,
        deterministic_result: Mapping[str, object],
        outcome: str,
        error: OrchestrationError | None,
    ) -> LBEResponse:
        return LBEResponse(
            task_id=task_id,
            workspace_identity={
                "workspace_id": self._runtime.project_workspace_id,
                "configured_root_id": self._runtime.project_workspace_id,
                "target_project_root": str(self._runtime.workspace_root),
            },
            workspace_profile={
                "mode": "coding",
                "provider_id": self._provider_id,
                "reasoning_engine": self._engine_id,
                "governed_tools": [spec.tool_id for spec in self._registry.specs()],
                "governed_tool_projection": [
                    dict(item) for item in self.governed_tool_projection
                ],
                "native_mutation_tools": [],
            },
            plan=None,
            deterministic_result=dict(deterministic_result),
            explanation=None,
            outcome=outcome,
            proposal=None,
            error=error,
            read_only=not self._mutated(),
        )


class GovernedProviderReasoningController(_GovernedCodingControllerBase):
    """Native-LBE provider tool loop over the shared LBE coding authority."""

    def __init__(
        self,
        *,
        runtime: SessionMemoryRuntimeBridge,
        provider_id: str,
        provider_config: ProviderConfig,
        external_capabilities: Iterable[object] = (),
        skill_resolver: Callable[[str], ResolvedAdvisorySkills | None] | None = None,
    ) -> None:
        self._adapter = build_native_provider_event_adapter(
            provider_id=provider_id,
            config=provider_config,
        )
        super().__init__(
            runtime=runtime,
            provider_id=provider_id,
            provider_config=provider_config,
            engine_id="native-lbe",
            external_capabilities=external_capabilities,
            skill_resolver=skill_resolver,
        )

    def run(self, request: LBERequest) -> LBEResponse:
        task_id = str(request.task_id or "").strip()
        if not task_id:
            raise ValueError("governed coding requires a task_id")
        self._bind_owner_authority(request)
        self._activate_parent_turn(request.parent_turn_id)
        # Select relevant SKILL.md guidance for this task, not just globally
        # at controller construction. Skills never grant executable authority.
        self._rebuild_guidance(task=request.problem, task_id=task_id)

        turn_id = f"turn-{uuid4().hex}"
        messages: list[dict[str, object]] = [
            {"role": "system", "content": self._guidance.prompt},
            {"role": "user", "content": request.problem.strip()},
        ]
        provider_output = ""
        terminal_error: OrchestrationError | None = None
        # One sequence per turn. The orchestrator is idempotent on operation_id, so
        # an id reused across iterations replays the first receipt and the new
        # tool call never runs.
        call_seq = itertools.count(1)
        provider_usage: list[dict[str, int]] = []
        provider_served: list[dict[str, str]] = []
        try:
            for _iteration in range(8):
                call_ids: dict[str, str] = {}
                events = self._adapter.complete(
                    messages=tuple(messages),
                    provider_id=self._provider_id,
                    lbe_call_id_for_provider_tool_call=lambda provider_call_id: call_ids.setdefault(
                        provider_call_id,
                        f"lbe-{turn_id}-{next(call_seq)}",
                    ),
                    tools=tuple(
                        _provider_tool_definition(index, spec)
                        for index, spec in enumerate(self._registry.specs())
                    ),
                    # Explicit bounded need for one governed tool step. It can only
                    # lower the effective output limit, never raise it.
                    max_output_tokens=_TOOL_STEP_MAX_OUTPUT_TOKENS,
                )
                for event in events:
                    if event.event_type is ModelEventType.USAGE_UPDATED and event.usage:
                        provider_usage.append(dict(event.usage))
                        provider_served.append({
                            key: str(value)
                            for key, value in (event.metadata or {}).items()
                            if key in ("served_by", "served_model") and value
                        })
                terminal_error = _provider_event_error(events)
                if terminal_error is not None:
                    break
                provider_output = _message_text(events) or provider_output
                calls = tuple(
                    event
                    for event in events
                    if event.event_type is ModelEventType.TOOL_CALL_COMPLETED
                )
                if not calls:
                    if any(
                        event.event_type is ModelEventType.TURN_COMPLETED
                        for event in events
                    ):
                        break
                    terminal_error = OrchestrationError(
                        code="PROVIDER_TURN_INCOMPLETE",
                        message=(
                            "provider returned neither a completed turn nor an "
                            "executable tool call"
                        ),
                    )
                    break
                messages.append(_assistant_tool_message(provider_output, calls))
                for event in calls:
                    assert event.provider_tool_call_id is not None
                    assert event.tool_name is not None
                    tool_id = _tool_id_for_provider_name(
                        event.tool_name, self._registry.specs()
                    )
                    receipt = self._orchestrator.invoke(ToolRequest(
                        operation_id=f"{turn_id}:{event.lbe_call_id}",
                        tool_id=tool_id,
                        arguments=dict(event.tool_arguments or {}),
                        context=self._context,
                    ))
                    self._record_mutation_path(receipt)
                    self._record_receipt_correlation(
                        receipt,
                        provider_tool_call_id=event.provider_tool_call_id,
                        lbe_call_id=event.lbe_call_id,
                    )
                    child_continuation = self._persist_subagent_receipt(
                        receipt=receipt,
                        provider_tool_call_id=event.provider_tool_call_id,
                        lbe_call_id=event.lbe_call_id,
                    )
                    continuation_payload = (
                        _receipt_payload(receipt)
                        if child_continuation is None
                        else self._continuation_payload(child_continuation, receipt)
                    )
                    messages.append({
                        "role": "tool",
                        "tool_call_id": event.provider_tool_call_id,
                        "content": json.dumps(
                            continuation_payload,
                            ensure_ascii=False,
                            sort_keys=True,
                        ),
                    })
            else:
                terminal_error = OrchestrationError(
                    code="PROVIDER_TOOL_ITERATION_LIMIT",
                    message="provider exceeded the bounded eight-iteration tool loop",
                )
        except Exception as exc:
            terminal_error = OrchestrationError(
                code="GOVERNED_PROVIDER_RUNTIME_ERROR",
                message=f"{type(exc).__name__}: {exc}",
            )

        deterministic_result = self._deterministic_result(
            turn_id=turn_id,
            provider_output=provider_output,
            # Provider-reported token usage per request, in order; never estimated.
            extra={"provider_usage": provider_usage, "provider_served": provider_served}
            if provider_usage
            else None,
        )
        if terminal_error is not None:
            return self._response(
                task_id=task_id,
                deterministic_result=deterministic_result,
                outcome="ORCHESTRATION_ERROR",
                error=terminal_error,
            )
        return self._response(
            task_id=task_id,
            deterministic_result=deterministic_result,
            outcome="COMPLETED",
            error=None,
        )


class GovernedClineCodingController(_GovernedCodingControllerBase):
    """Cline AgentRuntime transport with the same LBE-owned tool authority."""

    def __init__(
        self,
        *,
        runtime: SessionMemoryRuntimeBridge,
        provider_id: str,
        provider_config: ProviderConfig,
        external_capabilities: Iterable[object] = (),
        node_executable: str = "node",
        skill_resolver: Callable[[str], ResolvedAdvisorySkills | None] | None = None,
    ) -> None:
        super().__init__(
            runtime=runtime,
            provider_id=provider_id,
            provider_config=provider_config,
            engine_id="cline",
            external_capabilities=external_capabilities,
            skill_resolver=skill_resolver,
        )
        self._node_executable = node_executable

    def run(self, request: LBERequest) -> LBEResponse:
        task_id = str(request.task_id or "").strip()
        if not task_id:
            raise ValueError("governed coding requires a task_id")
        self._bind_owner_authority(request)
        self._activate_parent_turn(request.parent_turn_id)
        self._rebuild_guidance(task=request.problem, task_id=task_id)

        # Cline remains feature-scoped: importing the adapter/worker occurs only
        # after an explicitly persisted Cline engine selection.
        from .cline_stdio_bridge import GovernedClineWorker
        from .cline_stdio_protocol import BridgeFrame, PROTOCOL_VERSION

        turn_id = f"turn-{uuid4().hex}"
        session_id = self._runtime.session_id
        provider_output = ""
        provider_events: list[dict[str, object]] = []
        terminal_error: OrchestrationError | None = None
        worker = GovernedClineWorker(node_executable=self._node_executable)

        provider: dict[str, object] = {
            "provider_id": self._provider_id,
            "model_id": self._provider_config.model.strip(),
            "base_url": _cline_provider_base_url(self._provider_config.endpoint),
        }
        if self._provider_config.api_key:
            provider["api_key"] = self._provider_config.api_key

        start = BridgeFrame(
            protocol_version=PROTOCOL_VERSION,
            message_id=f"py-start-{uuid4().hex}",
            message_type="runtime.start",
            session_id=session_id,
            turn_id=turn_id,
            payload={
                "provider": provider,
                "allowed_tools": [
                    _cline_allowed_tool_definition(spec)
                    for spec in self._registry.specs()
                ],
                "system_prompt": self._guidance.prompt,
                "max_iterations": 8,
            },
        )

        def on_provider_event(frame: object) -> None:
            payload = dict(getattr(frame, "payload", {}) or {})
            provider_events.append(payload)

        def on_tool_receipt(
            frame: object,
            receipt: ToolReceipt,
        ) -> Mapping[str, object] | None:
            self._record_mutation_path(receipt)
            provider_tool_call_id = getattr(frame, "cline_tool_call_id", None)
            lbe_call_id = getattr(frame, "lbe_call_id", None)
            self._record_receipt_correlation(
                receipt,
                provider_tool_call_id=provider_tool_call_id,
                lbe_call_id=lbe_call_id,
            )
            child_continuation = self._persist_subagent_receipt(
                receipt=receipt,
                provider_tool_call_id=provider_tool_call_id,
                lbe_call_id=lbe_call_id,
            )
            if child_continuation is None:
                return None
            return self._continuation_payload(child_continuation, receipt)

        try:
            ready = worker.start(start)
            if ready.payload.get("provider_configured") is not True:
                raise RuntimeError("Cline AgentRuntime did not configure the provider")
            result = worker.execute_turn(
                BridgeFrame(
                    protocol_version=PROTOCOL_VERSION,
                    message_id=f"py-turn-{uuid4().hex}",
                    message_type="turn.execute",
                    session_id=session_id,
                    turn_id=turn_id,
                    payload={"text": request.problem.strip()},
                ),
                orchestrator=self._orchestrator,
                context=self._context,
                timeout_seconds=max(
                    60.0, float(self._provider_config.timeout_seconds) + 5.0
                ),
                on_provider_event=on_provider_event,
                on_tool_receipt=on_tool_receipt,
            )
            provider_output = str(result.payload.get("output_text") or "")
            if result.message_type != "turn.completed":
                terminal_error = OrchestrationError(
                    code=str(result.payload.get("code") or "CLINE_AGENTRUNTIME_FAILED"),
                    message=str(
                        result.payload.get("message")
                        or "Cline AgentRuntime failed the governed coding turn"
                    ),
                )
        except Exception as exc:
            terminal_error = OrchestrationError(
                code="GOVERNED_CLINE_RUNTIME_ERROR",
                message=f"{type(exc).__name__}: {exc}",
            )
        finally:
            if worker.is_running:
                try:
                    worker.shutdown(
                        BridgeFrame(
                            protocol_version=PROTOCOL_VERSION,
                            message_id=f"py-shutdown-{uuid4().hex}",
                            message_type="runtime.shutdown",
                            session_id=session_id,
                            turn_id=turn_id,
                            payload={},
                        )
                    )
                except Exception:
                    worker.terminate()

        deterministic_result = self._deterministic_result(
            turn_id=turn_id,
            provider_output=provider_output,
            extra={"provider_events": provider_events},
        )
        if terminal_error is not None:
            return self._response(
                task_id=task_id,
                deterministic_result=deterministic_result,
                outcome="ORCHESTRATION_ERROR",
                error=terminal_error,
            )
        return self._response(
            task_id=task_id,
            deterministic_result=deterministic_result,
            outcome="COMPLETED",
            error=None,
        )


def build_governed_coding_controller(
    *,
    runtime: SessionMemoryRuntimeBridge,
    provider_id: str,
    provider_config: ProviderConfig,
    engine_id: str | None = None,
    external_capabilities: Iterable[object] = (),
) -> _GovernedCodingControllerBase:
    """Compose the persisted engine selection over one shared LBE tool owner."""
    selected = str(
        engine_id or runtime.session_state.reasoning_engine or "native-lbe"
    ).strip()
    if selected == "native-lbe":
        return GovernedProviderReasoningController(
            runtime=runtime,
            provider_id=provider_id,
            provider_config=provider_config,
            external_capabilities=external_capabilities,
        )
    if selected == "cline":
        return GovernedClineCodingController(
            runtime=runtime,
            provider_id=provider_id,
            provider_config=provider_config,
            external_capabilities=external_capabilities,
        )
    raise ValueError(f"unsupported governed coding reasoning engine: {selected}")


def _cline_provider_base_url(endpoint: str) -> str:
    parsed = urlsplit(str(endpoint).strip())
    suffix = "/chat/completions"
    path = parsed.path[:-len(suffix)] if parsed.path.endswith(suffix) else parsed.path
    return urlunsplit((parsed.scheme, parsed.netloc, path.rstrip("/"), parsed.query, ""))


def _cline_allowed_tool_definition(spec: ToolSpec) -> dict[str, object]:
    properties = {
        name: {"type": "string"}
        for name in (*spec.required_arguments, *spec.optional_arguments)
    }
    return {
        "tool_id": spec.tool_id,
        "description": f"LBE governed tool {spec.tool_id}",
        "input_schema": {
            "type": "object",
            "properties": properties,
            "required": list(spec.required_arguments),
            "additionalProperties": False,
        },
        "timeout_ms": max(1, int(float(spec.timeout_seconds) * 1000)),
    }


def _provider_tool_definition(index: int, spec: ToolSpec) -> dict[str, object]:
    properties = {name: {"type": "string"} for name in (*spec.required_arguments, *spec.optional_arguments)}
    descriptions = {
        "workspace.read": "Read current workspace evidence through the LBE evidence owner.",
        "workspace.create_candidate_text": "Create one new UTF-8 text file inside an existing allowed workspace directory. Fails if the file already exists.",
        "workspace.write_text": "Create or update one UTF-8 text file through LBE. Updating an existing file requires its current SHA-256 to prevent stale overwrite.",
        "process.run_registered": "Run one command from the LBE-owned process catalog. Arbitrary shell commands are not accepted.",
        "git.status": "Inspect the primary canonical main Git workspace.",
        "git.stage_paths": "Stage only paths mutated by governed LBE tools during this turn. paths_json must be a JSON string array.",
        "git.commit_staged": "Commit only the governed paths staged in this turn on canonical main; deterministic execution requires the implementation gate to pass before committing.",
    }
    return {
        "type": "function",
        "function": {
            "name": f"lbe_{index}_{spec.tool_id.replace('.', '_')}",
            "description": descriptions.get(spec.tool_id, f"LBE governed tool {spec.tool_id}"),
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": list(spec.required_arguments),
                "additionalProperties": False,
            },
        },
    }


def _governed_tool_projection(
    receipt: ToolReceipt,
    registry: ToolRegistry,
) -> dict[str, object]:
    """Project governed tool truth from the existing LBE registry + receipt owners."""
    registered = registry.get(receipt.tool_id)
    if registered is None:
        raise ValueError(
            f"governed receipt references an unregistered tool: {receipt.tool_id}"
        )
    spec = registered.spec
    authorization = receipt.authorization
    payload: dict[str, object] = {
        "tool_id": receipt.tool_id,
        "capability": spec.capability,
        "access_class": spec.access_class.value,
        "network_behavior": spec.network_behavior.value,
        "risk_class": spec.risk_class.value,
        "authorization_verdict": (
            "DENY" if authorization is None else authorization.verdict.value
        ),
        "authorization_rationale": (
            receipt.error_message if authorization is None else authorization.rationale
        ),
    }
    if receipt.error_code in {OWNER_AUTHORITY_BLOCKER, OWNER_SCOPE_VIOLATION}:
        payload["governance_rule"] = receipt.error_code
        payload["ui_label"] = "Wrong Owner / Wrong Scope"
        payload["blocking_reason"] = receipt.error_message
    return payload


def _receipt_payload(receipt: ToolReceipt) -> dict[str, object]:
    authorization = receipt.authorization
    payload: dict[str, object] = {
        "receipt_id": receipt.receipt_id,
        "operation_id": receipt.operation_id,
        "tool_id": receipt.tool_id,
        "status": receipt.status.value,
        "authorization": None if authorization is None else {"verdict": authorization.verdict.value, "rationale": authorization.rationale},
        "output": dict(receipt.output or {}),
        "evidence": [dict(item) for item in receipt.evidence],
        "error_code": receipt.error_code,
        "error_message": receipt.error_message,
    }
    if receipt.meaning is not None:
        payload["meaning"] = receipt.meaning
        payload["fix"] = list(receipt.fix)
        payload["forbidden"] = list(receipt.forbidden)
        payload["decisionOptions"] = list(receipt.decision_options)
    return payload


def _tool_id_for_provider_name(name: str, specs: tuple[ToolSpec, ...]) -> str:
    for index, spec in enumerate(specs):
        if name == f"lbe_{index}_{spec.tool_id.replace('.', '_')}":
            return spec.tool_id
    raise ValueError(f"provider requested an unregistered tool: {name}")


def _assistant_tool_message(text: str, calls: tuple[NormalizedModelEvent, ...]) -> dict[str, object]:
    tool_calls: list[dict[str, object]] = []
    for event in calls:
        call: dict[str, object] = {
            "id": event.provider_tool_call_id,
            "type": "function",
            "function": {"name": event.tool_name, "arguments": json.dumps(dict(event.tool_arguments or {}), ensure_ascii=False, sort_keys=True)},
        }
        extra_content = (event.metadata or {}).get("extra_content")
        if isinstance(extra_content, Mapping) and extra_content:
            call["extra_content"] = dict(extra_content)
        thought_signature = (event.metadata or {}).get("thought_signature")
        if isinstance(thought_signature, str) and thought_signature.strip():
            call["thought_signature"] = thought_signature
        tool_calls.append(call)
    return {
        "role": "assistant",
        "content": text or None,
        "tool_calls": tool_calls,
    }


def _provider_event_error(events: tuple[NormalizedModelEvent, ...]) -> OrchestrationError | None:
    error = next((event for event in events if event.event_type is ModelEventType.ERROR), None)
    if error is None:
        return None
    # Keep the provider's own error text. A generic "provider returned an error event"
    # hides the actual cause and makes a real provider rejection indistinguishable from
    # a transport failure.
    detail = (error.text or "").strip()
    message = "provider returned an error event"
    if detail:
        message = f"{message}: {detail}"
    return OrchestrationError(code=error.error_code or "PROVIDER_RESPONSE_ERROR", message=message)


def _message_text(events: tuple[NormalizedModelEvent, ...]) -> str:
    return "".join(event.text or "" for event in events if event.event_type is ModelEventType.MESSAGE_COMPLETED)
