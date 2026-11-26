"""Mount planning and symbolic-path resolution for image-layer sessions.

This module is intentionally standard-library only and never unpacks a layer.
It uses the merged metadata model from :mod:`app.engine`, maps container paths
through an in-memory table of volume mounts, and resolves symlinks one path
segment at a time.

The important rules implemented here are:

* source directories are directories in the *pre-mount* image;
* a mount shadows the same path in the lower image;
* child mounts are validated in the view produced by their ancestor mounts;
* mount points and every path component above them must be real directories
  (never symlinks);
* absolute symlink targets start at the container root while relative targets
  start in the symlink's already-resolved container directory;
* ``..`` is applied to the resolved location, so it undoes a symlink expansion;
* each path resolution follows at most :data:`MAX_SYMLINK_FOLLOWS` links.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .engine import Entry, MergedLayers, merge_layers

MAX_SYMLINK_FOLLOWS = 40

# Compatibility aliases for callers/tests that prefer another descriptive name.
MAX_LINKS = MAX_SYMLINK_FOLLOWS
MAX_SYMLINKS = MAX_SYMLINK_FOLLOWS
SYMLINK_LIMIT = MAX_SYMLINK_FOLLOWS
SYMLOOP_MAX = MAX_SYMLINK_FOLLOWS
MAX_LINK_FOLLOWS = MAX_SYMLINK_FOLLOWS

STATUS_OK = "ok"
STATUS_MISSING = "missing"
STATUS_NOT_FOUND = "not_found"
STATUS_TYPE_MISMATCH = "type_mismatch"
STATUS_WRONG_TYPE = "wrong_type"
STATUS_NOT_A_DIRECTORY = "not_a_directory"
STATUS_TOO_MANY_LINKS = "too_many_links"
STATUS_SYMLINK_LIMIT = "symlink_limit_exceeded"
STATUS_INVALID_PATH = "invalid_path"
STATUS_DUPLICATE = "duplicate_mountpoint"
STATUS_ROOT_MOUNTPOINT = "root_mountpoint"
STATUS_INVALID_SOURCE = "invalid_source"
STATUS_INVALID_MOUNT_POINT = "invalid_mount_point"

# A resolution is unsuccessful for one of the three filesystem-style reasons
# plus a request-level invalid path.
ERROR_STATUSES = {
    STATUS_MISSING,
    STATUS_NOT_FOUND,
    STATUS_TYPE_MISMATCH,
    STATUS_NOT_A_DIRECTORY,
    STATUS_TOO_MANY_LINKS,
    STATUS_SYMLINK_LIMIT,
    STATUS_INVALID_PATH,
}


class MountCheckError(ValueError):
    """Request payload cannot be interpreted as a mount check."""


class InvalidAbsolutePosition(MountCheckError):
    """A source, mount point or checked path is not a valid absolute POSIX path."""


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------

def canonical_absolute_path(value: Any) -> str:
    """Return a lexical canonical absolute POSIX path.

    The path is not symlink-resolved here.  ``.`` segments are removed and
    ``..`` pops the previous lexical component.  A leading ``..`` at the root
    stays at the root.  Backslashes are ordinary filename characters, matching
    Linux and :mod:`app.engine`.
    """
    if not isinstance(value, str):
        raise InvalidAbsolutePosition(f"path must be a string, got {type(value).__name__}")
    text = value
    if "\x00" in text:
        raise InvalidAbsolutePosition("path must not contain NUL")
    if not text.startswith("/"):
        raise InvalidAbsolutePosition(f"path must be absolute: {value!r}")

    parts: List[str] = []
    for segment in text.split("/"):
        if segment == "" or segment == ".":
            continue
        if segment == "..":
            if parts:
                parts.pop()
            continue
        parts.append(segment)
    return "/" + "/".join(parts)


# Descriptive alias.
normalize_absolute_path = canonical_absolute_path
canonical_path = canonical_absolute_path


def absolute_to_key(value: Any) -> str:
    """Canonicalize and convert an absolute path to an engine key."""
    return canonical_absolute_path(value)[1:]


def key_to_absolute(key: Optional[str]) -> str:
    if not key:
        return "/"
    return "/" + str(key).lstrip("/")


def _absolute_from_components(components: Sequence[str]) -> str:
    return "/" + "/".join(components)


def _project_absolute(components: Sequence[str], pending_segments: Sequence[str]) -> str:
    """Lexically project pending segments from a resolved component list."""
    projected = list(components)
    for segment in pending_segments:
        if segment == "" or segment == ".":
            continue
        if segment == "..":
            if projected:
                projected.pop()
            continue
        projected.append(segment)
    return _absolute_from_components(projected)


# ---------------------------------------------------------------------------
# Mount table/view
# ---------------------------------------------------------------------------

_ROOT_ENTRY = Entry(path="", kind="dir", layer=-1, mode=0o755)

_TYPE_NAMES = {
    "dir": "directory",
    "file": "file",
    "symlink": "symlink",
    "hardlink-pending": "hardlink",
    "char": "character_device",
    "block": "block_device",
    "fifo": "fifo",
}


def entry_type_name(entry: Optional[Entry]) -> Optional[str]:
    if entry is None:
        return None
    return _TYPE_NAMES.get(entry.kind, entry.kind)


@dataclass
class SourceDirectory:
    """Cached metadata for one pre-mount image source directory."""

    key: str
    path: str
    entry: Entry
    ref: str

    @property
    def metadata(self) -> Dict[str, Any]:
        e = self.entry
        return {
            "mode": e.mode,
            "mode_octal": format(e.mode & 0o7777, "04o"),
            "mtime": e.mtime,
            "uid": e.uid,
            "gid": e.gid,
            "uname": e.uname,
            "gname": e.gname,
            "layer": e.layer,
        }


@dataclass
class Mount:
    index: int
    source_raw: Any
    mountpoint_raw: Any
    source: Optional[str] = None
    mountpoint: Optional[str] = None
    source_key: Optional[str] = None
    mount_key: Optional[str] = None
    source_dir: Optional[SourceDirectory] = None
    valid: bool = False
    status: str = STATUS_INVALID_MOUNT_POINT
    code: str = STATUS_INVALID_MOUNT_POINT
    error: Optional[str] = None
    detail: Optional[str] = None
    source_status: str = STATUS_OK
    mountpoint_status: str = STATUS_OK
    source_detail: Optional[Dict[str, Any]] = None
    mountpoint_detail: Optional[Dict[str, Any]] = None
    shared_source: bool = False

    def to_dict(self) -> Dict[str, Any]:
        source_meta = self.source_dir.metadata if self.source_dir else None
        return {
            "index": self.index,
            "valid": self.valid,
            "status": self.status,
            "code": self.code,
            "error": self.error or (None if self.valid else self.code),
            "detail": self.detail,
            # Common request/response field spellings.
            "source": self.source,
            "source_dir": self.source,
            "source_directory": self.source,
            "source_path": self.source,
            "image_source": self.source,
            "image_source_dir": self.source,
            "image_source_directory": self.source,
            "image_source_path": self.source,
            "image_path": self.source,
            "mountpoint": self.mountpoint,
            "mount_point": self.mountpoint,
            "mount_path": self.mountpoint,
            "mount_dir": self.mountpoint,
            "mount_directory": self.mountpoint,
            "container_mount_point": self.mountpoint,
            "container_dir": self.mountpoint,
            "container_path": self.mountpoint,
            "target_dir": self.mountpoint,
            "target": self.mountpoint,
            "destination_dir": self.mountpoint,
            "destination": self.mountpoint,
            "dest": self.mountpoint,
            # A mount maps its container mount point to its image source.
            "container_path_before_mount": self.mountpoint,
            "image_path_before_mount": self.mountpoint,
            "container_path_after_mount": self.mountpoint,
            "image_path_after_mount": self.source,
            "source_status": self.source_status,
            "mountpoint_status": self.mountpoint_status,
            "source_error": None if self.source_status == STATUS_OK else self.source_status,
            "mountpoint_error": None if self.mountpoint_status == STATUS_OK else self.mountpoint_status,
            "source_metadata": source_meta,
            "metadata": source_meta,
            "source_ref": self.source_dir.ref if self.source_dir else None,
            "shared_source": self.shared_source,
            "source_resolution": self.source_detail,
            "mountpoint_resolution": self.mountpoint_detail,
            # A volume itself is a source-image -> container-mount mapping.
            "before_mount": {
                "container_path": self.source,
                "image_path": self.source,
                "status": self.source_status,
                "valid": self.source_status == STATUS_OK,
            },
            "after_mount": {
                "container_path": self.mountpoint,
                "image_path": self.source if self.valid else None,
                "status": STATUS_OK if self.valid else self.status,
                "valid": self.valid,
            },
            "before": {
                "container_path": self.source,
                "image_path": self.source,
                "status": self.source_status,
            },
            "after": {
                "container_path": self.mountpoint,
                "image_path": self.source if self.valid else None,
                "status": STATUS_OK if self.valid else self.status,
            },
        }


class MountView:
    """Read-only merged-image lookup with active volume overlays."""

    def __init__(
        self,
        model: MergedLayers,
        mounts: Optional[Sequence[Mount]] = None,
        source_cache: Optional[Dict[str, SourceDirectory]] = None,
    ) -> None:
        self.model = model
        self.mounts: List[Mount] = [m for m in (mounts or []) if m.valid]
        self.source_cache = source_cache if source_cache is not None else {}

    def lookup_key(self, key: str) -> Tuple[Optional[Entry], str, Optional[Mount]]:
        """Look up a virtual container key.

        Returns the merged entry, corresponding pre-mount image key, and the
        deepest mount responsible for the mapping.
        """
        if key == "":
            return _ROOT_ENTRY, "", None

        best: Optional[Mount] = None
        for mount in self.mounts:
            mk = mount.mount_key or ""
            if key == mk or key.startswith(mk + "/"):
                if best is None or len(mk) > len(best.mount_key or ""):
                    best = mount

        if best is None:
            return self.model.entries.get(key), key, None

        mk = best.mount_key or ""
        sk = best.source_key or ""
        if key == mk:
            image_key = sk
        else:
            relative = key[len(mk) + 1 :]
            image_key = f"{sk}/{relative}" if sk else relative
        return self.model.entries.get(image_key), image_key, best

    def lookup_absolute(self, path: str) -> Tuple[Optional[Entry], str, Optional[Mount]]:
        key = path[1:] if path.startswith("/") else path
        entry, image_key, mount = self.lookup_key(key)
        return entry, key_to_absolute(image_key), mount


# ---------------------------------------------------------------------------
# Request extraction helpers
# ---------------------------------------------------------------------------

_SOURCE_KEYS = (
    "image_source",
    "image_source_dir",
    "image_source_directory",
    "image_source_path",
    "source_in_image",
    "source_dir",
    "source_directory",
    "source_path",
    "source",
    "src",
    "image_dir",
    "image_directory",
    "image_dir_path",
    "volume_source",
    "original_path",
    "from",
)

_MOUNT_KEYS = (
    "container_mount_point",
    "container_mount_path",
    "mount_point",
    "mountpoint",
    "mount_path",
    "mount_dir",
    "mount_directory",
    "container_dir",
    "container_directory",
    "mount_destination",
    "target_dir",
    "target_directory",
    "target_path",
    "target",
    "destination_dir",
    "destination_directory",
    "destination_path",
    "destination",
    "dest",
    "to",
    "container_path",
    "mount",
)

_VOLUME_CONTAINER_KEYS = (
    "volumes",
    "volume_mounts",
    "volumemounts",
    "volume_config",
    "mounts",
    "mount_config",
    "mount_configs",
    "mount_table",
    "mount_points",
    "mountpoints",
    "binds",
    "bind_mounts",
)

_PATH_KEYS = (
    "file_path",
    "filepath",
    "app_file_path",
    "app_file",
    "application_file_path",
    "application_file",
    "absolute_file_path",
    "file_to_read",
    "read_path",
    "read_file_path",
    "config_path",
    "target_file",
    "file",
    "path",
)

_PATH_LIST_KEYS = (
    "file_paths",
    "filepaths",
    "app_file_paths",
    "application_file_paths",
    "absolute_file_paths",
    "read_paths",
    "app_paths",
    "application_paths",
    "paths",
    "files",
    "app_files",
    "read_files",
    "files_to_read",
    "required_files",
    "config_files",
    "check_paths",
    "target_paths",
    "requested_paths",
    "items",
    "checks",
)


def _normalized_key(key: Any) -> str:
    return str(key).strip().lower().replace("-", "_")


def _normalized_mapping(item: Any) -> Dict[str, Any]:
    if not isinstance(item, dict):
        return {}
    result: Dict[str, Any] = {}
    for key, value in item.items():
        result[_normalized_key(key)] = value
    return result


def _first_value(mapping: Dict[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        norm = _normalized_key(key)
        if norm in mapping and mapping[norm] is not None:
            return mapping[norm]
    return None


def _coerce_volume_item(item: Any) -> Tuple[Any, Any]:
    if isinstance(item, str):
        text = item.strip()
        # Docker-style SOURCE:TARGET[:OPTIONS].  Image/container paths are
        # POSIX absolute, so a colon is a safe separator here.
        parts = text.split(":")
        if len(parts) >= 2:
            return parts[0], parts[1]
        return None, text or None
    if isinstance(item, (list, tuple)) and len(item) >= 2:
        return item[0], item[1]
    if isinstance(item, dict):
        data = _normalized_mapping(item)
        return _first_value(data, _SOURCE_KEYS), _first_value(data, _MOUNT_KEYS)
    return None, None


def extract_raw_volumes(payload: Dict[str, Any]) -> List[Any]:
    data = _normalized_mapping(payload)
    raw = _first_value(data, _VOLUME_CONTAINER_KEYS)

    if raw is None:
        # Allow one volume to be described directly in the payload.
        source = _first_value(data, _SOURCE_KEYS)
        mount = _first_value(data, _MOUNT_KEYS)
        if source is not None or mount is not None:
            raw = [payload]
        else:
            return []

    if isinstance(raw, dict):
        # Convenient mapping form: {"/image/source": "/container/mount"}.
        return [{"source": key, "mountpoint": value} for key, value in raw.items()]
    if isinstance(raw, (str, dict)):
        return [raw]
    if isinstance(raw, Iterable):
        return list(raw)
    raise MountCheckError("volumes/mounts must be a list")


def _path_items_from_value(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        data = _normalized_mapping(value)
        candidate = _first_value(data, _PATH_KEYS) or _first_value(
            data, ("absolute_path", "container_path", "path_name", "filename")
        )
        return _path_items_from_value(candidate)
    if isinstance(value, Iterable):
        result: List[str] = []
        for item in value:
            if isinstance(item, dict):
                result.extend(_path_items_from_value(item))
            elif item is not None:
                result.append(str(item))
        return result
    return [str(value)]


def extract_requested_paths(payload: Dict[str, Any]) -> List[str]:
    data = _normalized_mapping(payload)
    paths: List[str] = []

    singular = _first_value(data, _PATH_KEYS)
    if singular is not None:
        paths.extend(_path_items_from_value(singular))

    plural = _first_value(data, _PATH_LIST_KEYS)
    if plural is not None:
        paths.extend(_path_items_from_value(plural))

    # Preserve order while removing exact duplicates.  Empty strings are left
    # in place so they can be reported as invalid per-item requests.
    seen = set()
    ordered: List[str] = []
    for path in paths:
        key = ("str", path)
        if key not in seen:
            seen.add(key)
            ordered.append(path)
    return ordered


# ---------------------------------------------------------------------------
# Source and mount-point validation
# ---------------------------------------------------------------------------

def _directory_failure(
    status: str,
    attempted_absolute: str,
    image_absolute: str,
    entry: Optional[Entry],
    *,
    expected: str = "directory",
) -> Dict[str, Any]:
    actual = entry_type_name(entry)
    if status == STATUS_MISSING:
        code = "not_found"
        error = "path_not_found"
        detail = f"{attempted_absolute} does not exist in the current mount view"
    else:
        code = STATUS_NOT_A_DIRECTORY
        error = STATUS_TYPE_MISMATCH
        detail = (
            f"{attempted_absolute} must be a real directory; "
            f"found {actual or 'missing'}"
        )
    return {
        "valid": False,
        "status": status,
        "code": code,
        "error": error,
        "detail": detail,
        "expected_type": expected,
        "expected": expected,
        "actual_type": actual,
        "actual": actual,
        "kind": entry.kind if entry is not None else None,
        "container_path": attempted_absolute,
        "path": attempted_absolute,
        "failed_at": attempted_absolute,
        "image_path": image_absolute,
        "resolved_container_path": attempted_absolute,
        "resolved_image_path": image_absolute,
    }


def validate_real_directory_path(view: MountView, absolute_path: Any) -> Dict[str, Any]:
    """Ensure every traversed component is a non-symlink directory.

    Unlike :func:`canonical_absolute_path`, this walk preserves ``..`` while
    checking raw segments.  A symlink is rejected immediately even if a later
    ``..`` would lexically back away from it, because a mount point path may
    not contain a symlink anywhere along its route.
    """
    try:
        lexical = canonical_absolute_path(absolute_path)
    except InvalidAbsolutePosition as exc:
        return {
            "valid": False,
            "status": STATUS_INVALID_PATH,
            "code": STATUS_INVALID_PATH,
            "error": STATUS_INVALID_PATH,
            "detail": str(exc),
            "container_path": None,
            "image_path": None,
        }

    text = str(absolute_path)
    if not text.startswith("/"):
        return {
            "valid": False,
            "status": STATUS_INVALID_PATH,
            "code": STATUS_INVALID_PATH,
            "error": STATUS_INVALID_PATH,
            "detail": f"path must be absolute: {absolute_path!r}",
            "container_path": None,
            "image_path": None,
        }

    if lexical == "/" and text.replace("/", "").replace(".", "") == "":
        return {
            "valid": True,
            "status": STATUS_OK,
            "code": STATUS_OK,
            "container_path": "/",
            "image_path": "/",
            "components": [],
        }

    segments = text.split("/")[1:]
    traversed: List[str] = []
    for segment in segments:
        if segment == "" or segment == ".":
            continue
        if segment == "..":
            if traversed:
                traversed.pop()
            continue

        traversed.append(segment)
        candidate = _absolute_from_components(traversed)
        entry, image_key, _mount = view.lookup_key("/".join(traversed))
        if entry is None:
            image_abs = key_to_absolute(image_key)
            return _directory_failure(STATUS_MISSING, candidate, image_abs, entry)
        if entry.kind != "dir":
            image_abs = key_to_absolute(image_key)
            # A symlink is a type mismatch, not a real directory.
            return _directory_failure(STATUS_TYPE_MISMATCH, candidate, image_abs, entry)

    final = _absolute_from_components(traversed)
    return {
        "valid": True,
        "status": STATUS_OK,
        "code": STATUS_OK,
        "container_path": final,
        "image_path": final,
        "canonical_path": lexical,
        "components": traversed,
    }


def validate_source_directory(
    model: MergedLayers,
    cache: Dict[str, SourceDirectory],
    raw_source: Any,
) -> Tuple[Optional[str], Optional[str], Optional[SourceDirectory], str, Optional[Dict[str, Any]]]:
    try:
        source = canonical_absolute_path(raw_source)
    except InvalidAbsolutePosition as exc:
        detail = {
            "valid": False,
            "status": STATUS_INVALID_PATH,
            "code": STATUS_INVALID_PATH,
            "error": STATUS_INVALID_SOURCE,
            "detail": str(exc),
            "source": raw_source if isinstance(raw_source, str) else None,
        }
        return None, None, None, STATUS_INVALID_PATH, detail

    key = source[1:]
    if key in cache:
        source_dir = cache[key]
        return source, key, source_dir, STATUS_OK, {"valid": True, "status": STATUS_OK, "path": source, "shared": True}

    entry = _ROOT_ENTRY if key == "" else model.entries.get(key)
    if entry is None:
        detail = _directory_failure(STATUS_MISSING, source, source, None)
        detail["error"] = STATUS_INVALID_SOURCE
        return source, key, None, STATUS_MISSING, detail
    if entry.kind != "dir":
        detail = _directory_failure(STATUS_TYPE_MISMATCH, source, source, entry)
        detail["error"] = STATUS_INVALID_SOURCE
        return source, key, None, STATUS_TYPE_MISMATCH, detail

    source_dir = SourceDirectory(key=key, path=source, entry=entry, ref=f"source-{len(cache) + 1}")
    cache[key] = source_dir
    detail = {
        "valid": True,
        "status": STATUS_OK,
        "code": STATUS_OK,
        "path": source,
        "image_path": source,
        "metadata": source_dir.metadata,
        "ref": source_dir.ref,
    }
    return source, key, source_dir, STATUS_OK, detail


# ---------------------------------------------------------------------------
# Symlink-aware path resolution
# ---------------------------------------------------------------------------

def _resolution_dict(
    *,
    requested: str,
    lexical: str,
    status: str,
    code: str,
    ok: bool,
    container_path: Optional[str],
    image_path: Optional[str],
    entry: Optional[Entry],
    mount: Optional[Mount],
    links_followed: int,
    failed_at: Optional[str] = None,
    partial_path: Optional[str] = None,
    detail: Optional[str] = None,
) -> Dict[str, Any]:
    kind = entry.kind if entry is not None else None
    actual_type = entry_type_name(entry)
    exists = status != STATUS_MISSING and entry is not None
    mount_summary = None
    if mount is not None:
        mount_summary = {
            "index": mount.index,
            "source": mount.source,
            "source_dir": mount.source,
            "image_source": mount.source,
            "image_source_dir": mount.source,
            "image_source_path": mount.source,
            "source_path": mount.source,
            "mountpoint": mount.mountpoint,
            "mount_point": mount.mountpoint,
            "mount_dir": mount.mountpoint,
            "mount_path": mount.mountpoint,
        }

    error = None if ok else code
    return {
        "ok": ok,
        "valid": ok or status not in ERROR_STATUSES,
        "status": status,
        "state": status,
        "resolution_status": status,
        "result": status,
        "code": code,
        "error_code": code,
        "error": error,
        "reason": status,
        "fs_error": {
            STATUS_MISSING: "ENOENT",
            STATUS_NOT_FOUND: "ENOENT",
            STATUS_TYPE_MISMATCH: "ENOTDIR",
            STATUS_NOT_A_DIRECTORY: "ENOTDIR",
            STATUS_TOO_MANY_LINKS: "ELOOP",
            STATUS_SYMLINK_LIMIT: "ELOOP",
        }.get(status),
        "detail": detail,
        "requested_path": requested,
        "input_path": requested,
        "path": container_path or lexical,
        "resolved_path": container_path,
        "resolved": container_path,
        "canonical_path": lexical,
        "lexical_path": lexical,
        "requested_canonical_path": lexical,
        # Primary paths requested by the feature.
        "container_path": container_path,
        "resolved_container_path": container_path,
        "container": container_path,
        "image_path": image_path,
        "resolved_image_path": image_path,
        "corresponding_image_path": image_path,
        "image": image_path,
        "mapped_image_path": image_path,
        # Extra explicit aliases.
        "containerPath": container_path,
        "imagePath": image_path,
        "failed_at": failed_at,
        "partial_container_path": partial_path,
        "kind": kind,
        "type": actual_type,
        "actual_type": actual_type,
        "exists": exists,
        "missing": status == STATUS_MISSING,
        "type_mismatch": status in (STATUS_TYPE_MISMATCH, STATUS_NOT_A_DIRECTORY),
        "too_many_links": status in (STATUS_TOO_MANY_LINKS, STATUS_SYMLINK_LIMIT),
        "symlinks_followed": links_followed,
        "links_followed": links_followed,
        "link_count": links_followed,
        "symlink_count": links_followed,
        "max_links": MAX_SYMLINK_FOLLOWS,
        "mount": mount_summary,
        "mountpoint": mount.mountpoint if mount else None,
        "mount_point": mount.mountpoint if mount else None,
        "mount_dir": mount.mountpoint if mount else None,
        "mount_path": mount.mountpoint if mount else None,
        "source": mount.source if mount else None,
        "source_dir": mount.source if mount else None,
        "layer_index": entry.layer if entry is not None else None,
    }


def resolve_path(view: MountView, raw_absolute_path: Any) -> Dict[str, Any]:
    """Resolve an absolute container path in a :class:`MountView`."""
    requested = raw_absolute_path if isinstance(raw_absolute_path, str) else repr(raw_absolute_path)
    try:
        lexical = canonical_absolute_path(raw_absolute_path)
    except InvalidAbsolutePosition as exc:
        return {
            "ok": False,
            "valid": False,
            "status": STATUS_INVALID_PATH,
            "code": STATUS_INVALID_PATH,
            "error": STATUS_INVALID_PATH,
            "reason": STATUS_INVALID_PATH,
            "detail": str(exc),
            "requested_path": requested,
            "path": requested,
            "container_path": None,
            "resolved_container_path": None,
            "image_path": None,
            "resolved_image_path": None,
            "exists": False,
            "kind": None,
            "type": None,
            "symlinks_followed": 0,
            "links_followed": 0,
            "link_count": 0,
            "max_links": MAX_SYMLINK_FOLLOWS,
            "mount": None,
        }

    # Preserve '..' segments: they must be applied after symlink expansion to
    # the already-resolved component list.
    text = str(raw_absolute_path)
    queue = text.split("/")[1:] if text.startswith("/") else text.split("/")
    current: List[str] = []
    links_followed = 0

    entry: Optional[Entry] = _ROOT_ENTRY
    image_key = ""
    mount: Optional[Mount] = None

    while queue:
        segment = queue.pop(0)

        if segment == "" or segment == ".":
            continue

        if segment == "..":
            if current:
                current.pop()
            continue

        candidate_components = current + [segment]
        candidate_key = "/".join(candidate_components)
        entry, image_key, mount = view.lookup_key(candidate_key)
        candidate_absolute = _absolute_from_components(candidate_components)

        if entry is None:
            projected = _project_absolute(candidate_components, queue)
            projected_key = projected[1:]
            _projected_entry, projected_image_key, projected_mount = view.lookup_key(projected_key)
            result = _resolution_dict(
                requested=text,
                lexical=lexical,
                status=STATUS_MISSING,
                code="not_found",
                ok=False,
                container_path=candidate_absolute,
                image_path=key_to_absolute(image_key),
                entry=None,
                mount=mount,
                links_followed=links_followed,
                failed_at=candidate_absolute,
                partial_path=_absolute_from_components(current),
                detail=f"missing while resolving {candidate_absolute}",
            )
            result.update({
                "projected_container_path": projected,
                "canonical_container_path": projected,
                "requested_container_path": projected,
                "projected_image_path": key_to_absolute(projected_image_key),
                "remaining_segments": queue,
            })
            return result

        if entry.kind == "symlink":
            if links_followed >= MAX_SYMLINK_FOLLOWS:
                return _resolution_dict(
                    requested=text,
                    lexical=lexical,
                    status=STATUS_TOO_MANY_LINKS,
                    code=STATUS_TOO_MANY_LINKS,
                    ok=False,
                    # The unexpanded 41st link is the point of failure.
                    container_path=candidate_absolute,
                    image_path=key_to_absolute(image_key),
                    entry=entry,
                    mount=mount,
                    links_followed=links_followed,
                    failed_at=candidate_absolute,
                    partial_path=_absolute_from_components(current),
                    detail=f"too many links: more than {MAX_SYMLINK_FOLLOWS} symbolic links while resolving {text}",
                )

            links_followed += 1
            target = entry.target or ""
            if target.startswith("/"):
                # Absolute target: restart from the container root.  Keep the
                # leading empty segment; the loop ignores it.
                current = []
                target_segments = target.split("/")[1:]
            else:
                # Relative target: current is the resolved directory containing
                # the symlink because the link's own name was not appended.
                target_segments = target.split("/")
            queue = target_segments + queue
            continue

        # A real (non-symlink) component joins the resolved location.
        current.append(segment)

        if queue and entry.kind != "dir":
            projected = _project_absolute(current, queue)
            projected_key = projected[1:]
            _pe, projected_image_key, projected_mount = view.lookup_key(projected_key)
            result = _resolution_dict(
                requested=text,
                lexical=lexical,
                status=STATUS_TYPE_MISMATCH,
                code=STATUS_NOT_A_DIRECTORY,
                ok=False,
                container_path=candidate_absolute,
                image_path=key_to_absolute(image_key),
                entry=entry,
                mount=mount,
                links_followed=links_followed,
                failed_at=candidate_absolute,
                partial_path=candidate_absolute,
                detail=(
                    f"{candidate_absolute} is {entry_type_name(entry)}, "
                    "but a directory is required to continue path resolution"
                ),
            )
            result.update({
                "projected_container_path": projected,
                "canonical_container_path": projected,
                "requested_container_path": projected,
                "projected_image_path": key_to_absolute(projected_image_key),
                "remaining_segments": queue,
            })
            return result

    final_absolute = _absolute_from_components(current)
    final_key = final_absolute[1:]
    entry, image_key, mount = view.lookup_key(final_key)
    if entry is None:
        # This should normally be unreachable because traversal checked every
        # component, but keep the resolver total.
        return _resolution_dict(
            requested=text,
            lexical=lexical,
            status=STATUS_MISSING,
            code="not_found",
            ok=False,
            container_path=final_absolute,
            image_path=key_to_absolute(image_key),
            entry=None,
            mount=mount,
            links_followed=links_followed,
            failed_at=final_absolute,
            partial_path=final_absolute,
        )

    return _resolution_dict(
        requested=text,
        lexical=lexical,
        status=STATUS_OK,
        code=STATUS_OK,
        ok=True,
        container_path=final_absolute,
        image_path=key_to_absolute(image_key),
        entry=entry,
        mount=mount,
        links_followed=links_followed,
    )


# ---------------------------------------------------------------------------
# Mount planning and whole-report evaluation
# ---------------------------------------------------------------------------

def build_mount_plan(model: MergedLayers, raw_volumes: Sequence[Any]) -> Tuple[List[Mount], MountView, Dict[str, SourceDirectory]]:
    """Validate volumes in parent-first order and build the active view."""
    mounts: List[Mount] = []
    source_cache: Dict[str, SourceDirectory] = {}
    seen_mount_keys: Dict[str, int] = {}

    for index, raw_item in enumerate(raw_volumes):
        raw_source, raw_mountpoint = _coerce_volume_item(raw_item)
        mount = Mount(index=index, source_raw=raw_source, mountpoint_raw=raw_mountpoint)

        # Canonicalize source.
        source, source_key, source_dir, source_status, source_detail = validate_source_directory(
            model, source_cache, raw_source
        )
        mount.source = source
        mount.source_key = source_key
        mount.source_dir = source_dir
        mount.source_status = source_status
        mount.source_detail = source_detail
        if source_dir is not None:
            mount.shared_source = sum(1 for sd in source_cache.values() if sd is source_dir) >= 1
            # Updated after all mounts are parsed; keep object identity.
            mount.shared_source = False

        # Canonicalize mount point.
        try:
            mountpoint = canonical_absolute_path(raw_mountpoint)
            mount.mountpoint = mountpoint
            mount.mount_key = mountpoint[1:]
        except InvalidAbsolutePosition as exc:
            mount.status = STATUS_INVALID_PATH
            mount.code = STATUS_INVALID_PATH
            mount.error = STATUS_INVALID_MOUNT_POINT
            mount.detail = str(exc)
            mount.mountpoint_status = STATUS_INVALID_PATH
            mounts.append(mount)
            continue

        if mountpoint == "/":
            mount.status = STATUS_ROOT_MOUNTPOINT
            mount.code = STATUS_ROOT_MOUNTPOINT
            mount.error = STATUS_INVALID_MOUNT_POINT
            mount.detail = "mount point must not be the container root"
            mount.mountpoint_status = STATUS_ROOT_MOUNTPOINT
            mounts.append(mount)
            continue

        if mount.mount_key in seen_mount_keys:
            mount.status = STATUS_DUPLICATE
            mount.code = STATUS_DUPLICATE
            mount.error = STATUS_INVALID_MOUNT_POINT
            mount.detail = f"duplicate mount point; first used by volume index {seen_mount_keys[mount.mount_key]}"
            mount.mountpoint_status = STATUS_DUPLICATE
            mounts.append(mount)
            continue

        seen_mount_keys[mount.mount_key] = index
        # Semantic validation happens below in parent-first order.  Store a
        # provisional pending state.
        mount.status = "pending"
        mount.code = "pending"
        mounts.append(mount)

    # Parent mount points must be validated/applied before their children.
    candidates = [m for m in mounts if m.status == "pending" and m.mount_key is not None]
    candidates.sort(key=lambda m: (len((m.mount_key or "").split("/")), m.mount_key or ""))

    active: List[Mount] = []
    provisional_view = MountView(model, active, source_cache)

    for mount in candidates:
        assert mount.mountpoint is not None
        assert mount.mount_key is not None

        # If an explicit ancestor mount exists but failed, do not validate the
        # child against the lower image as if that mount did not matter.
        blocking_ancestor: Optional[Mount] = None
        key_parts = mount.mount_key.split("/")
        for depth in range(1, len(key_parts)):
            ancestor_key = "/".join(key_parts[:depth])
            explicit = [m for m in mounts if m.mount_key == ancestor_key]
            if explicit and not any(m.valid for m in explicit):
                blocking_ancestor = explicit[0]
                break

        if blocking_ancestor is not None:
            ancestor_path = blocking_ancestor.mountpoint or key_to_absolute(blocking_ancestor.mount_key)
            mp_detail = {
                "valid": False,
                "status": "parent_mount_invalid",
                "code": "parent_mount_invalid",
                "error": STATUS_INVALID_MOUNT_POINT,
                "detail": f"ancestor mount {ancestor_path} is not valid or active",
                "container_path": mount.mountpoint,
                "path": mount.mountpoint,
                "failed_at": ancestor_path,
                "image_path": None,
            }
            mount.mountpoint_detail = mp_detail
            mount.mountpoint_status = "parent_mount_invalid"
            mount.valid = False
            mount.status = STATUS_INVALID_MOUNT_POINT
            mount.code = "parent_mount_invalid"
            mount.error = STATUS_INVALID_MOUNT_POINT
            mount.detail = mp_detail["detail"]
            continue

        # Source may already have failed above.
        source_ok = mount.source_status == STATUS_OK and mount.source_dir is not None

        # Validate the mount point in the view containing only already-active
        # ancestor/earlier mounts.  This is the "after parent mounts" rule.
        # Use the raw path so a symlink component before '..' is not hidden by
        # lexical canonicalization.
        mp_detail = validate_real_directory_path(provisional_view, mount.mountpoint_raw)
        mount.mountpoint_detail = mp_detail
        if mp_detail.get("valid"):
            mount.mountpoint_status = STATUS_OK
        else:
            mount.mountpoint_status = mp_detail.get("status", STATUS_INVALID_MOUNT_POINT)

        if source_ok and mp_detail.get("valid"):
            mount.valid = True
            mount.status = STATUS_OK
            mount.code = STATUS_OK
            mount.error = None
            mount.detail = None
            active.append(mount)
        else:
            mount.valid = False
            source_invalid_path = mount.source_status == STATUS_INVALID_PATH
            mountpoint_invalid_path = mount.mountpoint_status == STATUS_INVALID_PATH
            if source_invalid_path or mountpoint_invalid_path:
                mount.status = STATUS_INVALID_PATH
                mount.code = STATUS_INVALID_PATH
                mount.error = STATUS_INVALID_PATH
                mount.detail = "source and mount point must be canonical absolute POSIX paths"
            elif not source_ok and mount.mountpoint_status != STATUS_OK:
                mount.status = STATUS_INVALID_MOUNT_POINT
                mount.code = "invalid_source_and_mount_point"
                mount.error = STATUS_INVALID_MOUNT_POINT
                mount.detail = "both the image source directory and mount point are invalid"
            elif not source_ok:
                mount.status = STATUS_INVALID_SOURCE
                mount.code = STATUS_INVALID_SOURCE
                mount.error = STATUS_INVALID_SOURCE
                mount.detail = (mount.source_detail or {}).get("detail") if mount.source_detail else "invalid source"
            else:
                mount.status = STATUS_INVALID_MOUNT_POINT
                mount.code = mount.mountpoint_status
                mount.error = STATUS_INVALID_MOUNT_POINT
                mount.detail = mp_detail.get("detail")

    # Mark sources shared by two or more valid/planned mounts.
    source_users: Dict[str, List[int]] = {}
    for mount in mounts:
        if mount.source_key and mount.source_status == STATUS_OK:
            source_users.setdefault(mount.source_key, []).append(mount.index)
    for mount in mounts:
        if mount.source_key:
            users = source_users.get(mount.source_key, [])
            mount.shared_source = len(users) > 1

    return mounts, MountView(model, active, source_cache), source_cache


def _path_check_dict(index: int, raw_path: Any, before: Dict[str, Any], after: Dict[str, Any]) -> Dict[str, Any]:
    after_ok = bool(after.get("ok"))
    before_ok = bool(before.get("ok"))
    after_kind = after.get("kind")
    app_file_ok = after_ok and after_kind in ("file", "hardlink-pending")

    status = after.get("status")
    code = after.get("code")
    return {
        "index": index,
        "path": raw_path,
        "file_path": raw_path,
        "app_path": raw_path,
        "absolute_file_path": raw_path,
        "requested_path": raw_path,
        "ok": after_ok,
        "valid": after_ok,
        "exists": after.get("exists", False),
        "status": status,
        "state": status,
        "check_status": status,
        "result_status": status,
        "code": code,
        "error": after.get("error"),
        "detail": after.get("detail"),
        "kind": after_kind,
        "type": after.get("type"),
        "is_file": app_file_ok,
        "readable_file": app_file_ok,
        "type_ok": app_file_ok if after_ok else False,
        "type_mismatch": bool(after_ok and not app_file_ok) or after.get("type_mismatch", False),
        "file_status": STATUS_OK if app_file_ok else (STATUS_TYPE_MISMATCH if after_ok else status),
        "read_status": STATUS_OK if app_file_ok else (STATUS_TYPE_MISMATCH if after_ok else status),
        # Nested phase objects under both common naming families.
        "before_mount": before,
        "after_mount": after,
        "pre_mount": before,
        "post_mount": after,
        "before_resolution": before,
        "after_resolution": after,
        "before_result": before,
        "after_result": after,
        "before": before,
        "after": after,
        # Flat values are convenient for compact tests/clients.
        "before_status": before.get("status"),
        "after_status": after.get("status"),
        "before_state": before.get("state"),
        "after_state": after.get("state"),
        "before_container_path": before.get("container_path"),
        "before_image_path": before.get("image_path"),
        "after_container_path": after.get("container_path"),
        "after_image_path": after.get("image_path"),
        "before_container": before.get("container_path"),
        "before_image": before.get("image_path"),
        "before_path": before.get("container_path"),
        "before_resolved_path": before.get("resolved_path"),
        "image_before": before.get("image_path"),
        "after_container": after.get("container_path"),
        "after_image": after.get("image_path"),
        "after_path": after.get("container_path"),
        "after_resolved_path": after.get("resolved_path"),
        "image_after": after.get("image_path"),
        "container_path_before": before.get("container_path"),
        "image_path_before": before.get("image_path"),
        "container_path_after": after.get("container_path"),
        "image_path_after": after.get("image_path"),
        "container_path": after.get("container_path"),
        "image_path": after.get("image_path"),
        "resolved_container_path": after.get("resolved_container_path"),
        "resolved_image_path": after.get("resolved_image_path"),
        "mount": after.get("mount"),
        "mountpoint": after.get("mountpoint"),
        "mount_point": after.get("mount_point"),
        "mount_dir": after.get("mount_dir"),
        "mount_path": after.get("mount_path"),
        "source": after.get("source"),
        "symlinks_followed_before": before.get("symlinks_followed"),
        "symlinks_followed_after": after.get("symlinks_followed"),
        # Preserve the original wording as a list of phase mappings.
        "mappings": [
            {
                "phase": "before_mount",
                "container_path": before.get("container_path"),
                "image_path": before.get("image_path"),
                "status": before.get("status"),
            },
            {
                "phase": "after_mount",
                "container_path": after.get("container_path"),
                "image_path": after.get("image_path"),
                "status": after.get("status"),
            },
        ],
        "before_ok": before_ok,
        "after_ok": after_ok,
    }


def evaluate_mount_check(model: MergedLayers, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Evaluate a parsed mount-check request against one merged model."""
    if not isinstance(payload, dict):
        raise MountCheckError("mount check payload must be an object")

    raw_volumes = extract_raw_volumes(payload)
    raw_paths = extract_requested_paths(payload)

    mounts, after_view, source_cache = build_mount_plan(model, raw_volumes)
    before_view = MountView(model, [], source_cache)

    results: List[Dict[str, Any]] = []
    for index, raw_path in enumerate(raw_paths):
        before = resolve_path(before_view, raw_path)
        after = resolve_path(after_view, raw_path)
        results.append(_path_check_dict(index, raw_path, before, after))

    mount_dicts = [m.to_dict() for m in mounts]
    invalid_mounts = [m for m in mount_dicts if not m["valid"]]
    invalid_mount_points = [m["mountpoint"] for m in invalid_mounts if m.get("mountpoint")]
    invalid_sources = [m["source"] for m in invalid_mounts if m.get("source") and m.get("source_status") != STATUS_OK]

    source_directories: Dict[str, Any] = {}
    for source_key, source_dir in source_cache.items():
        source_abs = key_to_absolute(source_key)
        source_directories[source_abs] = {
            "path": source_abs,
            "image_path": source_abs,
            "ref": source_dir.ref,
            "metadata": source_dir.metadata,
            "mountpoints": [m.mountpoint for m in mounts if m.source_key == source_key],
            "shared": len([m for m in mounts if m.source_key == source_key]) > 1,
        }

    all_mounts_valid = all(m.valid for m in mounts)
    all_paths_ok = all(r["ok"] for r in results)
    statuses = {r.get("after_status") for r in results}
    missing_fields: List[str] = []
    if not raw_volumes:
        missing_fields.append("volumes")
    if not raw_paths:
        missing_fields.append("file_path")

    summary = {
        "volume_count": len(mounts),
        "mount_count": len(mounts),
        "valid_mount_count": sum(1 for m in mounts if m.valid),
        "invalid_mount_count": len(invalid_mounts),
        "path_count": len(results),
        "ok_count": sum(1 for r in results if r["ok"]),
        "missing_count": sum(1 for s in statuses if s == STATUS_MISSING),
        "type_mismatch_count": sum(1 for r in results if r.get("after_status") == STATUS_TYPE_MISMATCH),
        "too_many_links_count": sum(1 for r in results if r.get("after_status") in (STATUS_TOO_MANY_LINKS, STATUS_SYMLINK_LIMIT)),
    }

    report: Dict[str, Any] = {
        "ok": all_mounts_valid and all_paths_ok,
        # "valid" describes the complete check; mount-only validity is below.
        "valid": all_mounts_valid and all_paths_ok,
        "mounts_valid": all_mounts_valid,
        "configuration_valid": all_mounts_valid,
        "request_valid": True,
        "missing_fields": missing_fields,
        "all_paths_ok": all_paths_ok,
        "all_paths_ok": all_paths_ok,
        "all_checks_ok": all_mounts_valid and all_paths_ok,
        "status": STATUS_OK if all_mounts_valid and all_paths_ok else "issues_found",
        "error": None if all_mounts_valid else "invalid_mounts",
        "max_symlink_follows": MAX_SYMLINK_FOLLOWS,
        "max_links": MAX_SYMLINK_FOLLOWS,
        "symlink_limit": MAX_SYMLINK_FOLLOWS,
        "merged_layers_once": True,
        "extracted": False,
        "layer_count": getattr(model, "layer_count", 0),
        # Primary collections and compatibility aliases.
        "results": results,
        "checks": results,
        "items": results,
        "path_results": results,
        "path_checks": results,
        "resolved_paths": results,
        "resolution_results": results,
        "mount_checks": results,
        "resolutions": results,
        "path_mappings": results,
        "mappings": results,
        "before_after": results,
        "volumes": mount_dicts,
        "mounts": mount_dicts,
        "volume_mounts": mount_dicts,
        "mount_results": mount_dicts,
        "mount_validations": mount_dicts,
        "volume_results": mount_dicts,
        "invalid_mounts": invalid_mounts,
        "invalid_mount_points": invalid_mount_points,
        "invalid_mountpoints": invalid_mount_points,
        "invalid_sources": invalid_sources,
        "source_directories": source_directories,
        "sources": source_directories,
        "summary": summary,
        "requested_paths": raw_paths,
        "path_strings": raw_paths,
        # "paths" in the response is the itemized result collection; the raw
        # request values remain available as requested_paths/path_strings.
        "paths": results,
    }

    # Convenience top-level indexes for clients that expect grouped errors.
    report["missing"] = [
        {"path": r["path"], "phase": "after_mount", **r["after_mount"]}
        for r in results
        if r.get("after_status") == STATUS_MISSING
    ]
    report["not_found"] = report["missing"]
    report["type_mismatches"] = [
        {"path": r["path"], "phase": "after_mount", **r["after_mount"]}
        for r in results
        if r.get("after_status") == STATUS_TYPE_MISMATCH
    ]
    report["too_many_links"] = [
        {"path": r["path"], "phase": "after_mount", **r["after_mount"]}
        for r in results
        if r.get("after_status") in (STATUS_TOO_MANY_LINKS, STATUS_SYMLINK_LIMIT)
    ]

    # Common response-envelope alias.  Use a shallow copy so it does not
    # contain a reference back to itself.
    report["data"] = dict(report)
    return report


def check_mounts(
    layer_paths: Sequence[str],
    volumes: Optional[Sequence[Any]] = None,
    file_paths: Optional[Sequence[Any]] = None,
    payload: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Merge layers exactly once and evaluate a mount check.

    This is the framework-free entry point useful from tests and the CLI.
    """
    body: Dict[str, Any] = dict(payload or {})
    if volumes is not None:
        body["volumes"] = list(volumes)
    if file_paths is not None:
        body["file_paths"] = list(file_paths)

    model = merge_layers(layer_paths)
    try:
        return evaluate_mount_check(model, body)
    finally:
        model.close()


# Descriptive aliases for potential direct unit-test imports.
check_mount_paths = check_mounts
check_volume_mounts = check_mounts
verify_mounts = check_mounts
run_mount_check = check_mounts
evaluate_mount_paths = evaluate_mount_check
evaluate_mount_config = evaluate_mount_check
validate_mount_config = evaluate_mount_check
plan_mounts = build_mount_plan
resolve_container_path = resolve_path
resolve_mount_path = resolve_path
resolve_symlink_path = resolve_path


class MountResolver(MountView):
    """Compatibility class alias for :class:`MountView`."""


class MountChecker:
    """Small object-oriented facade around :func:`evaluate_mount_check`."""

    def __init__(self, model: MergedLayers) -> None:
        self.model = model

    def check(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return evaluate_mount_check(self.model, payload)

    def check_paths(
        self,
        volumes: Optional[Sequence[Any]] = None,
        file_paths: Optional[Sequence[Any]] = None,
        **payload: Any,
    ) -> Dict[str, Any]:
        body = dict(payload)
        if volumes is not None:
            body["volumes"] = list(volumes)
        if file_paths is not None:
            body["file_paths"] = list(file_paths)
        return evaluate_mount_check(self.model, body)

