from __future__ import annotations

import json
import shutil
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from slack_mirror.core.config import load_config, resolve_config_path
from slack_mirror.service.tenant_onboarding import (
    activate_tenant,
    manage_tenant_live_units,
    normalize_tenant_name,
    render_tenant_manifest,
    scaffold_tenant,
    tenant_status,
)
from slack_mirror.service.user_env import check_live_user_env, default_user_env_paths, install_user_env


STAGE_ORDER = [
    "prerequisites",
    "managed_install",
    "managed_config",
    "workspace_scaffold",
    "slack_app_manifest",
    "credentials",
    "activation",
    "live_units",
    "browser_user",
    "final_smoke",
    "complete",
]

TERMINAL_STATES = {"complete", "skipped"}


@dataclass(frozen=True)
class InstallWizardStage:
    id: str
    state: str
    summary: str
    evidence: dict[str, Any] = field(default_factory=dict)
    next_action: str | None = None
    commands: list[list[str]] = field(default_factory=list)
    safe_to_run: bool = False
    requires_secret_input: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "state": self.state,
            "summary": self.summary,
            "evidence": self.evidence,
            "next_action": self.next_action,
            "commands": self.commands,
            "safe_to_run": self.safe_to_run,
            "requires_secret_input": self.requires_secret_input,
        }


@dataclass(frozen=True)
class InstallWizardReport:
    ok: bool
    status: str
    mode: str
    workspace: str
    config_path: str
    state_root: str
    cache_root: str
    next_stage: str | None
    stages: list[InstallWizardStage]
    planned_sequence: list[dict[str, Any]]
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "mode": self.mode,
            "workspace": self.workspace,
            "config_path": self.config_path,
            "state_root": self.state_root,
            "cache_root": self.cache_root,
            "next_stage": self.next_stage,
            "stages": [stage.to_dict() for stage in self.stages],
            "planned_sequence": self.planned_sequence,
            "warnings": self.warnings,
        }


def _command(*parts: str) -> list[str]:
    return ["slack-receipts", *parts]


def _state_path() -> Path:
    return default_user_env_paths().state_dir / "install-wizard.json"


def _load_wizard_state() -> dict[str, Any]:
    path = _state_path()
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _write_wizard_stage_result(*, workspace: str, stage: str, result: dict[str, Any]) -> None:
    path = _state_path()
    payload = _load_wizard_state()
    stage_results = dict(payload.get("stage_results") or {})
    stage_results[str(stage)] = {
        "workspace": workspace,
        "ok": bool(result.get("ok")),
        "dry_run": bool(result.get("dry_run")),
        "exit_code": result.get("exit_code"),
    }
    payload.update({"schema": "slack_receipts_install_wizard_state_v1", "stage_results": stage_results})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _stage(
    stage_id: str,
    state: str,
    summary: str,
    *,
    evidence: dict[str, Any] | None = None,
    next_action: str | None = None,
    commands: Sequence[Sequence[str]] | None = None,
    safe_to_run: bool = False,
    requires_secret_input: bool = False,
) -> InstallWizardStage:
    return InstallWizardStage(
        id=stage_id,
        state=state,
        summary=summary,
        evidence=dict(evidence or {}),
        next_action=next_action,
        commands=[list(command) for command in commands or []],
        safe_to_run=safe_to_run,
        requires_secret_input=requires_secret_input,
    )


def _read_tenant(config_path: Path, workspace: str) -> dict[str, Any] | None:
    try:
        rows = tenant_status(config_path=config_path, name=workspace)
    except Exception:
        return None
    return rows[0] if rows else None


def _config_db_path(config_path: Path) -> str | None:
    try:
        cfg = load_config(config_path)
    except Exception:
        return None
    storage = cfg.get("storage", {}) or {}
    db_path = storage.get("db_path")
    return str(db_path) if db_path else None


def _frontend_user_count(db_path: str | None) -> int | None:
    if not db_path:
        return None
    path = Path(db_path).expanduser()
    if not path.exists():
        return None
    try:
        conn = sqlite3.connect(path)
        try:
            row = conn.execute("SELECT COUNT(*) FROM auth_users").fetchone()
            return int(row[0] or 0)
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def _planned_sequence(
    *,
    workspace: str,
    domain: str | None,
    display_name: str | None,
    skip_live_units: bool,
    skip_browser_user: bool,
) -> list[dict[str, Any]]:
    onboard = _command("tenants", "onboard", "--name", workspace)
    if domain:
        onboard.extend(["--domain", domain])
    else:
        onboard.extend(["--domain", "<slack-workspace-domain>"])
    if display_name:
        onboard.extend(["--display-name", display_name])
    return [
        {
            "stage": "prerequisites",
            "description": "Check local tooling and writeable user runtime directories.",
            "command": _command("install-wizard", "doctor", "--json"),
            "mutates": False,
        },
        {
            "stage": "managed_install",
            "description": "Install or refresh the isolated user runtime.",
            "command": _command("user-env", "install"),
            "mutates": True,
        },
        {
            "stage": "workspace_scaffold",
            "description": "Create a disabled workspace entry and render the Slack app manifest.",
            "command": onboard,
            "mutates": True,
        },
        {
            "stage": "credentials",
            "description": "Pause for Slack app installation and dotenv credential entry; values are never emitted by the wizard.",
            "command": _command("tenants", "credentials", workspace, "--credential", "token=<xoxb-...>", "--credential", "app_token=<xapp-...>"),
            "mutates": True,
            "requires_secret_input": True,
        },
        {
            "stage": "activation",
            "description": "Enable the credential-ready workspace and sync DB state.",
            "command": _command("tenants", "activate", workspace, *(["--skip-live-units"] if skip_live_units else [])),
            "mutates": True,
        },
        {
            "stage": "live_units",
            "description": "Start managed live sync units.",
            "command": _command("tenants", "live", workspace, "start"),
            "mutates": not skip_live_units,
            "skipped": skip_live_units,
        },
        {
            "stage": "browser_user",
            "description": "Create or rotate a local browser login.",
            "command": _command("user-env", "provision-frontend-user", "--username", "<email>", "--password-env", "<ENV_VAR>"),
            "mutates": not skip_browser_user,
            "requires_secret_input": not skip_browser_user,
            "skipped": skip_browser_user,
        },
        {
            "stage": "final_smoke",
            "description": "Run the managed runtime smoke gate.",
            "command": _command("user-env", "check-live", "--json"),
            "mutates": False,
        },
    ]


def build_install_wizard_report(
    *,
    workspace: str = "default",
    domain: str | None = None,
    display_name: str | None = None,
    skip_live_units: bool = False,
    skip_browser_user: bool = False,
    mode: str = "status",
    config_path: str | Path | None = None,
) -> InstallWizardReport:
    paths = default_user_env_paths()
    config = Path(config_path).expanduser() if config_path else paths.config_path
    workspace_name = normalize_tenant_name(workspace)
    warnings: list[str] = []
    wizard_state = _load_wizard_state()
    stage_results = dict(wizard_state.get("stage_results") or {})

    uv_available = shutil.which("uv") is not None
    repo_pyproject = (paths.repo_root / "pyproject.toml").exists()
    prereq_state = "complete" if uv_available and repo_pyproject else "blocked"
    prereq_missing = []
    if not uv_available:
        prereq_missing.append("uv")
    if not repo_pyproject:
        prereq_missing.append("pyproject.toml")

    stages: list[InstallWizardStage] = [
        _stage(
            "prerequisites",
            prereq_state,
            "Required local tooling and source tree are present." if prereq_state == "complete" else "Required local tooling is missing.",
            evidence={"uv_available": uv_available, "repo_pyproject": repo_pyproject, "missing": prereq_missing},
            next_action=None if prereq_state == "complete" else "Install uv and run from a slack-receipts checkout.",
            commands=[_command("install-wizard", "doctor", "--json")],
            safe_to_run=True,
        )
    ]

    managed_installed = paths.receipts_wrapper_path.exists() and paths.config_path.exists() and paths.venv_dir.exists()
    stages.append(
        _stage(
            "managed_install",
            "complete" if managed_installed else ("ready" if prereq_state == "complete" else "blocked"),
            "Managed user runtime is installed." if managed_installed else "Managed user runtime is not installed yet.",
            evidence={
                "app_dir": str(paths.app_dir),
                "venv_dir": str(paths.venv_dir),
                "wrapper_present": paths.receipts_wrapper_path.exists(),
                "config_present": paths.config_path.exists(),
            },
            next_action=None if managed_installed else "Run the managed user runtime installer.",
            commands=[_command("user-env", "install")],
            safe_to_run=prereq_state == "complete",
        )
    )

    config_present = config.exists()
    dotenv_present = False
    if config_present:
        try:
            dotenv = load_config(config).get("dotenv")
            dotenv_present = bool(dotenv and Path(str(dotenv)).expanduser().exists())
        except Exception as exc:
            warnings.append(f"Config inspection failed: {exc}")
    stages.append(
        _stage(
            "managed_config",
            "complete" if config_present and dotenv_present else ("ready" if managed_installed else "blocked"),
            "Managed config and dotenv are present." if config_present and dotenv_present else "Managed config or dotenv is missing.",
            evidence={"config_path": str(config), "config_present": config_present, "dotenv_present": dotenv_present},
            next_action=None if config_present and dotenv_present else "Run user-env install or repair the managed config.",
            commands=[_command("user-env", "status", "--json")],
            safe_to_run=True,
        )
    )

    tenant = _read_tenant(config, workspace_name) if config_present else None
    workspace_ready = bool(tenant)
    scaffold_ready = bool(config_present and domain)
    onboard_command = _command("tenants", "onboard", "--name", workspace_name, "--domain", domain or "<slack-workspace-domain>")
    if display_name:
        onboard_command.extend(["--display-name", display_name])
    stages.append(
        _stage(
            "workspace_scaffold",
            "complete" if workspace_ready else ("ready" if scaffold_ready else "blocked"),
            "Workspace scaffold exists." if workspace_ready else "Workspace scaffold has not been created.",
            evidence={"workspace": workspace_name, "domain": (tenant or {}).get("domain") or domain, "tenant_present": workspace_ready},
            next_action=None if workspace_ready else "Provide --domain and scaffold the workspace.",
            commands=[onboard_command],
            safe_to_run=scaffold_ready,
        )
    )

    manifest = (tenant or {}).get("manifest") or {}
    manifest_ready = bool(manifest.get("present"))
    stages.append(
        _stage(
            "slack_app_manifest",
            "complete" if manifest_ready else ("ready" if workspace_ready else "blocked"),
            "Rendered Slack app manifest is present." if manifest_ready else "Slack app manifest still needs to be rendered.",
            evidence={"manifest_path": manifest.get("path"), "present": manifest_ready},
            next_action=None if manifest_ready else "Render/copy the Slack app manifest and create the Slack app.",
            commands=[_command("tenants", "onboard", "--name", workspace_name, "--domain", domain or "<slack-workspace-domain>", "--dry-run")],
            safe_to_run=workspace_ready,
        )
    )

    credentials_ready = bool((tenant or {}).get("credential_ready"))
    stages.append(
        _stage(
            "credentials",
            "complete" if credentials_ready else ("blocked" if workspace_ready else "blocked"),
            "Required Slack credentials are installed." if credentials_ready else "Slack credential entry is required before activation.",
            evidence={
                "missing_required_credentials": list((tenant or {}).get("missing_required_credentials") or []),
                "credential_placeholders": dict((tenant or {}).get("credential_placeholders") or {}),
            },
            next_action=None if credentials_ready else "Install the Slack app, copy credentials into the configured dotenv, then resume.",
            commands=[_command("tenants", "credentials", workspace_name, "--credential", "token=<xoxb-...>", "--credential", "app_token=<xapp-...>")],
            safe_to_run=False,
            requires_secret_input=not credentials_ready,
        )
    )

    enabled = bool((tenant or {}).get("enabled"))
    stages.append(
        _stage(
            "activation",
            "complete" if enabled else ("ready" if credentials_ready else "blocked"),
            "Workspace is enabled." if enabled else "Workspace is disabled until credentials validate.",
            evidence={"enabled": enabled, "db_synced": bool((tenant or {}).get("db_synced"))},
            next_action=None if enabled else "Activate the credential-ready workspace.",
            commands=[_command("tenants", "activate", workspace_name, *(["--skip-live-units"] if skip_live_units else []))],
            safe_to_run=credentials_ready,
        )
    )

    live_units = dict((tenant or {}).get("live_units") or {})
    live_active = bool(live_units) and all(str(value) == "active" for value in live_units.values())
    stages.append(
        _stage(
            "live_units",
            "skipped" if skip_live_units else ("complete" if live_active else ("ready" if enabled else "blocked")),
            "Live units are intentionally skipped." if skip_live_units else ("Live units are active." if live_active else "Live units are not active yet."),
            evidence={"live_units": live_units, "skip_live_units": skip_live_units},
            next_action=None if skip_live_units or live_active else "Start tenant live units.",
            commands=[_command("tenants", "live", workspace_name, "start")],
            safe_to_run=enabled and not skip_live_units,
        )
    )

    frontend_count = _frontend_user_count(_config_db_path(config)) if config_present else None
    browser_ready = bool(frontend_count and frontend_count > 0)
    stages.append(
        _stage(
            "browser_user",
            "skipped" if skip_browser_user else ("complete" if browser_ready else ("ready" if enabled else "blocked")),
            "Browser user bootstrap is intentionally skipped."
            if skip_browser_user
            else ("A local browser user exists." if browser_ready else "Create a local browser user for the installed runtime."),
            evidence={"frontend_user_count": frontend_count, "skip_browser_user": skip_browser_user},
            next_action=None if skip_browser_user or browser_ready else "Run user-env provision-frontend-user with a password env var.",
            commands=[_command("user-env", "provision-frontend-user", "--username", "<email>", "--password-env", "<ENV_VAR>")],
            safe_to_run=enabled and not skip_browser_user,
            requires_secret_input=not skip_browser_user and not browser_ready,
        )
    )

    final_smoke_result = dict(stage_results.get("final_smoke") or {})
    final_smoke_complete = bool(
        final_smoke_result.get("ok") and final_smoke_result.get("workspace") == workspace_name and not final_smoke_result.get("dry_run")
    )
    final_ready = all(stage.state in TERMINAL_STATES for stage in stages)
    stages.append(
        _stage(
            "final_smoke",
            "complete" if final_smoke_complete else ("ready" if final_ready else "blocked"),
            "Final smoke passed."
            if final_smoke_complete
            else ("Final smoke can run." if final_ready else "Final smoke is blocked until prior stages are complete or intentionally skipped."),
            evidence={"prior_complete": final_ready, "last_result": final_smoke_result, "state_path": str(_state_path())},
            next_action=None
            if final_smoke_complete
            else ("Run the managed runtime smoke gate." if final_ready else "Complete the blocked stages, then rerun status."),
            commands=[_command("user-env", "check-live", "--json")],
            safe_to_run=final_ready and not final_smoke_complete,
        )
    )

    complete = final_ready and final_smoke_complete
    stages.append(
        _stage(
            "complete",
            "complete" if complete else "blocked",
            "Install wizard is complete." if complete else "Install wizard is not complete yet.",
            evidence={"complete": complete},
            next_action=None if complete else "Run final smoke and address any reported failures.",
            commands=[_command("install-wizard", "status", "--json")],
            safe_to_run=True,
        )
    )

    next_stage = next((stage.id for stage in stages if stage.state not in TERMINAL_STATES), None)
    status = "complete" if next_stage is None else ("blocked" if any(stage.state == "blocked" for stage in stages[:-1]) else "ready")
    return InstallWizardReport(
        ok=status != "blocked",
        status=status,
        mode=mode,
        workspace=workspace_name,
        config_path=str(config),
        state_root=str(paths.state_dir),
        cache_root=str(paths.cache_dir),
        next_stage=next_stage,
        stages=stages,
        planned_sequence=_planned_sequence(
            workspace=workspace_name,
            domain=domain,
            display_name=display_name,
            skip_live_units=skip_live_units,
            skip_browser_user=skip_browser_user,
        ),
        warnings=warnings,
    )


def run_install_wizard_stage(
    *,
    stage: str,
    workspace: str = "default",
    domain: str | None = None,
    display_name: str | None = None,
    skip_live_units: bool = False,
    dry_run: bool = False,
    extras: list[str] | None = None,
    config_path: str | Path | None = None,
) -> dict[str, Any]:
    stage_id = str(stage)
    workspace_name = normalize_tenant_name(workspace)
    resolved_config = resolve_config_path(config_path) if config_path else default_user_env_paths().config_path

    if stage_id == "managed_install":
        if dry_run:
            return {"ok": True, "stage": stage_id, "dry_run": True, "command": _command("user-env", "install")}
        rc = install_user_env(extras=extras or [])
        result = {"ok": rc == 0, "stage": stage_id, "exit_code": rc}
        _write_wizard_stage_result(workspace=workspace_name, stage=stage_id, result=result)
        return result
    if stage_id == "workspace_scaffold":
        if not domain:
            raise ValueError("workspace_scaffold requires --domain")
        result = scaffold_tenant(
            config_path=resolved_config,
            name=workspace_name,
            domain=domain,
            display_name=display_name,
            dry_run=dry_run,
        )
        result = {
            "ok": True,
            "stage": stage_id,
            "changed": result.changed,
            "dry_run": result.dry_run,
            "config_path": result.config_path,
            "manifest_path": result.manifest_path,
            "tenant": result.tenant,
        }
        _write_wizard_stage_result(workspace=workspace_name, stage=stage_id, result=result)
        return result
    if stage_id == "slack_app_manifest":
        result = render_tenant_manifest(
            name=workspace_name,
            display_name=display_name,
            dry_run=dry_run,
        )
        payload = {"ok": True, "stage": stage_id, "dry_run": dry_run, "manifest_path": str(result)}
        _write_wizard_stage_result(workspace=workspace_name, stage=stage_id, result=payload)
        return payload
    if stage_id == "activation":
        result = activate_tenant(
            config_path=resolved_config,
            name=workspace_name,
            dry_run=dry_run,
            install_live_units=not skip_live_units,
        )
        payload = {
            "ok": True,
            "stage": stage_id,
            "changed": result.changed,
            "dry_run": result.dry_run,
            "tenant": result.tenant,
            "live_units_installed": result.live_units_installed,
        }
        _write_wizard_stage_result(workspace=workspace_name, stage=stage_id, result=payload)
        return payload
    if stage_id == "live_units":
        result = manage_tenant_live_units(
            config_path=resolved_config,
            name=workspace_name,
            action="start",
            dry_run=dry_run,
        )
        payload = {"ok": True, "stage": stage_id, "dry_run": dry_run, "commands": result.commands, "tenant": result.tenant}
        _write_wizard_stage_result(workspace=workspace_name, stage=stage_id, result=payload)
        return payload
    if stage_id == "final_smoke":
        if dry_run:
            return {"ok": True, "stage": stage_id, "dry_run": True, "command": _command("user-env", "check-live", "--json")}
        rc = check_live_user_env(json_output=True)
        result = {"ok": rc == 0, "stage": stage_id, "exit_code": rc}
        _write_wizard_stage_result(workspace=workspace_name, stage=stage_id, result=result)
        return result
    if stage_id in {"prerequisites", "managed_config", "credentials", "browser_user", "complete"}:
        return {
            "ok": False,
            "stage": stage_id,
            "dry_run": dry_run,
            "error": "This stage is checkpoint-only; use install-wizard status for the next action.",
        }
    raise ValueError(f"Unknown install wizard stage: {stage_id}")
