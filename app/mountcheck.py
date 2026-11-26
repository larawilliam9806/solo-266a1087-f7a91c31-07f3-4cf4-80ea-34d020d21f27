"""Compatibility alias for the mount-check engine."""

from .mount_check import *  # noqa: F401,F403
from .mounts import MAX_SYMLINK_FOLLOWS, check_mounts, evaluate_mount_check  # noqa: F401
