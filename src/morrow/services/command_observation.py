"""Read literal files without recursion, following links, or retaining source bytes."""

import hashlib
import stat

from morrow.adapters.local.filesystem import FileSystemAdapter, FileSystemMutationError
from morrow.core.command_observation import ObservedFileState
from morrow.core.domain import refuse_secret_material
from morrow.services.files import LocalFileError

FILE_BUDGET = 1024 * 1024
SCAN_BUDGET = 8 * FILE_BUDGET


def unknown(reason):
    return ObservedFileState(kind="unknown", reason=reason)


def scan(files, paths, *, secrets=(), sandbox=False):
    remaining = SCAN_BUDGET
    states = []
    for path in paths:
        if sandbox:
            states.append(unknown("sandbox_scope"))
            continue
        try:
            target = files.resolver.resolve_mutation(path).target
            try:
                before = target.stat(follow_symlinks=False)
            except FileNotFoundError:
                states.append(ObservedFileState(kind="absent"))
                continue
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                states.append(unknown("unsupported_type"))
                continue
            if before.st_size > FILE_BUDGET:
                states.append(unknown("file_budget"))
                continue
            if before.st_size > remaining or remaining <= 0:
                states.append(unknown("total_budget"))
                continue
            limit = min(FILE_BUDGET, remaining)
            # Charge the allowance even if a racing read fails; failed attempts are bounded too.
            remaining -= limit
            source = FileSystemAdapter().read_confined_file(
                target,
                workspace_root=files.resolver.root,
                max_bytes=limit,
            )
            after = target.stat(follow_symlinks=False)
            if (
                source.link_count != 1
                or source.file_identity != (after.st_dev, after.st_ino)
                or not FileSystemAdapter._same_file_identity(before, after)
            ):
                states.append(unknown("unreadable_or_changed"))
                continue
            remaining += limit - len(source.raw)
            try:
                if any(secret in source.raw for secret in secrets):
                    raise ValueError("sensitive bytes")
                refuse_secret_material(
                    source.raw, label="command observation", profile="workflow_value_sensitive"
                )
            except ValueError:
                states.append(unknown("sensitive_content"))
                continue
            states.append(
                ObservedFileState(
                    kind="file",
                    sha256=hashlib.sha256(source.raw).hexdigest(),
                    byte_size=len(source.raw),
                    mode=source.mode,
                )
            )
        except (OSError, LocalFileError, FileSystemMutationError, ValueError):
            states.append(unknown("unreadable_or_changed"))
    return tuple(states)
