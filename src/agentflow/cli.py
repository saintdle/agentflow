"""CLI entrypoint and compatibility facade for agentflow.

Subcommand implementations live under :mod:`agentflow.commands`. This module
re-exports them so existing callers and tests referencing ``agentflow.cli.*``
continue to work without change.
"""

from __future__ import annotations

import sys
import types

import argparse
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import dataclasses
import datetime as dt
import fcntl
import hashlib
import hmac
import io
import json
import math
import os
from pathlib import Path
import pwd
import re
import shlex
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Iterable, Mapping
import uuid
from agentflow import __version__
from agentflow import assets as assets_backend
from agentflow import attention as attention_backend
from agentflow import audit as audit_backend
from agentflow import beads as beads_backend
from agentflow import checkpoint as checkpoint_backend
from agentflow import controller as controller_backend
from agentflow import config_commands as config_commands_backend
from agentflow import context_budget as context_budget_backend
from agentflow import context_delivery as context_delivery_backend
from agentflow import execution as execution_backend
from agentflow import execution_limits as execution_limits_backend
from agentflow import feedback as feedback_backend
from agentflow import guidance as guidance_backend
from agentflow import herdr as herdr_backend
from agentflow import model_policy as model_policy_backend
from agentflow import cli_compat as cli_compat_backend
from agentflow import outbound_package as outbound_package_backend
from agentflow import memory_runtime as memory_runtime_backend
from agentflow import events as events_backend
from agentflow import preflight as preflight_backend
from agentflow import provider_argv as provider_argv_backend
from agentflow import provider_capabilities as provider_capabilities_backend
from agentflow import history as history_backend
from agentflow import installation as installation_backend
from agentflow import launch_budget as launch_budget_backend
from agentflow import launch_recovery as launch_recovery_backend
from agentflow import readiness as readiness_backend
from agentflow import reconciliation as reconciliation_backend
from agentflow import review_verdict as review_verdict_backend
from agentflow import search as search_backend
from agentflow import session_control as session_control_backend
from agentflow import usage as usage_backend
from agentflow import privacy as privacy_backend
from agentflow import project_config as project_config_backend
from agentflow import resources as packaged_resources
from agentflow import worktree as worktree_backend
from agentflow import workspace_binding as workspace_binding_backend

from agentflow.commands import (
    authority as _cmd_authority,
    ci as _cmd_ci,
    common as _cmd_common,
    controller as _cmd_controller,
    handoff as _cmd_handoff,
    herdr as _cmd_herdr,
    install as _cmd_install,
    native as _cmd_native,
    observability as _cmd_observability,
    parser as _cmd_parser,
    preidentity as _cmd_preidentity,
    review as _cmd_review,
    status as _cmd_status,
    workspace as _cmd_workspace,
)

_COMMAND_MODULES = (
    _cmd_common,
    _cmd_status,
    _cmd_workspace,
    _cmd_ci,
    _cmd_native,
    _cmd_handoff,
    _cmd_authority,
    _cmd_preidentity,
    _cmd_observability,
    _cmd_install,
    _cmd_review,
    _cmd_herdr,
    _cmd_controller,
    _cmd_parser,
)

for _module in _COMMAND_MODULES:
    for _name, _value in _module.__dict__.items():
        if not _name.startswith("__"):
            globals()[_name] = _value


# ponytail: remove this facade once all tests patch agentflow.commands.<module> directly
class _CliFacade(types.ModuleType):
    """Propagate monkeypatches on ``agentflow.cli`` to the command submodules."""

    def __setattr__(self, name: str, value: object) -> None:
        super().__setattr__(name, value)
        if not name.startswith("__"):
            for mod in _COMMAND_MODULES:
                if name in mod.__dict__:
                    setattr(mod, name, value)

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)


if __name__ != "__main__":
    _facade = _CliFacade(__name__, __doc__)
    _facade.__dict__.update(globals())
    sys.modules[__name__] = _facade


if __name__ == "__main__":
    raise SystemExit(main())  # type: ignore[name-defined]  # noqa: F821
