"""Compatibility alias for volume/mount checking."""

from .mounts import *  # noqa: F401,F403
from .mounts import (  # noqa: F401
    MAX_SYMLINK_FOLLOWS,
    MountView,
    check_mounts,
    evaluate_mount_check,
    resolve_path,
)
