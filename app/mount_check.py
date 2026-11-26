"""Compatibility alias for :mod:`app.mounts`."""

from .mounts import *  # noqa: F401,F403
from .mounts import (  # noqa: F401
    MAX_LINKS,
    MAX_SYMLINK_FOLLOWS,
    SYMLINK_LIMIT,
    MountView,
    canonical_absolute_path,
    check_mount_paths,
    check_mounts,
    evaluate_mount_check,
    resolve_container_path,
    resolve_path,
    run_mount_check,
)
