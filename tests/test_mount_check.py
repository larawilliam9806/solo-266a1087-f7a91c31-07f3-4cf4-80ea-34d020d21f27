from __future__ import annotations

import io
import tarfile

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.mounts import MAX_SYMLINK_FOLLOWS, check_mounts


def tar_bytes(members):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for spec in members:
            kind = spec[0]
            if kind == "dir":
                ti = tarfile.TarInfo(spec[1])
                ti.type = tarfile.DIRTYPE
                ti.mode = 0o755
                tar.addfile(ti)
            elif kind == "file":
                _, name, data = spec
                data = data.encode() if isinstance(data, str) else data
                ti = tarfile.TarInfo(name)
                ti.size = len(data)
                tar.addfile(ti, io.BytesIO(data))
            elif kind == "symlink":
                ti = tarfile.TarInfo(spec[1])
                ti.type = tarfile.SYMTYPE
                ti.linkname = spec[2]
                tar.addfile(ti)
    return buf.getvalue()


@pytest.fixture()
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def session(client):
    sid = client.post("/sessions").json()["session_id"]
    layer = tar_bytes([
        ("dir", "etc/app"),
        ("file", "etc/app/app.conf", "base"),
        ("file", "etc/app/only-base", "base-only"),
        ("dir", "image-src"),
        ("file", "image-src/app.conf", "volume"),
        ("file", "image-src/only-volume", "volume-only"),
        ("dir", "parent/child"),
        ("file", "parent/child/f", "image-child"),
        ("dir", "parent-src/child"),
        ("file", "parent-src/child/f", "mounted-child"),
        ("dir", "nested-src"),
        ("file", "nested-src/f", "nested"),
        ("dir", "real/dir"),
        ("file", "real/dir/file", "real"),
        ("symlink", "abs-link", "/real/dir/file"),
        ("dir", "links"),
        ("symlink", "links/rel-link", "../real/dir/file"),
        ("symlink", "lexical-link", "/real/dir"),
        ("file", "not-a-dir", "x"),
    ])
    r = client.post(f"/sessions/{sid}/layers", files=[
        ("layers", ("layer.tar", layer, "application/x-tar")),
    ])
    assert r.status_code == 200
    return sid


def test_basic_mount_maps_container_path_to_image_source(session, client):
    r = client.post(f"/sessions/{session}/mount-check", json={
        "volumes": [{"image_source_dir": "/image-src", "mount_point": "/etc/app"}],
        "file_path": "/etc/app/app.conf",
    })
    assert r.status_code == 200, r.text
    body = r.json()
    item = body["results"][0]
    assert item["before_mount"]["container_path"] == "/etc/app/app.conf"
    assert item["before_mount"]["image_path"] == "/etc/app/app.conf"
    assert item["after_mount"]["container_path"] == "/etc/app/app.conf"
    assert item["after_mount"]["image_path"] == "/image-src/app.conf"
    assert item["after"]["status"] == "ok"


def test_mount_shadows_original_directory(session, client):
    body = client.post(f"/sessions/{session}/mount-check", json={
        "volumes": [{"source": "/image-src", "mountpoint": "/etc/app"}],
        "paths": ["/etc/app/only-base", "/etc/app/only-volume"],
    }).json()
    base, volume = body["results"]
    assert base["before"]["status"] == "ok"
    assert base["after"]["status"] == "missing"
    assert base["after"]["image_path"] == "/image-src/only-base"
    assert volume["after"]["status"] == "ok"
    assert volume["after"]["image_path"] == "/image-src/only-volume"


def test_nested_mount_uses_parent_mounted_view(session, client):
    # /parent is mounted from /parent-src, whose child exists.  /parent/child
    # is then a valid nested mount from /nested-src.
    r = client.post(f"/sessions/{session}/mount-check", json={
        "mounts": [
            {"source": "/parent-src", "mountpoint": "/parent"},
            {"source": "/nested-src", "mountpoint": "/parent/child"},
        ],
        "path": "/parent/child/f",
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["mounts"][1]["valid"] is True
    item = body["results"][0]
    assert item["after"]["image_path"] == "/nested-src/f"


def test_missing_child_in_parent_source_is_invalid_mountpoint(client):
    sid = client.post("/sessions").json()["session_id"]
    layer = tar_bytes([
        ("dir", "src"),
        ("dir", "parent-src"),
        ("dir", "other-child-src"),
        ("dir", "parent/missing-child-in-parent-source"),
    ])
    client.post(f"/sessions/{sid}/layers", files=[("layers", ("l.tar", layer, "application/x-tar"))])
    body = client.post(f"/sessions/{sid}/mount-check", json={
        "volumes": [
            {"source": "/parent-src", "mountpoint": "/parent"},
            {"source": "/other-child-src", "mountpoint": "/parent/child"},
        ],
        "path": "/parent/child",
    }).json()
    child = body["mounts"][1]
    assert child["valid"] is False
    assert child["mountpoint_status"] == "missing"
    assert "/parent/child" in body["invalid_mount_points"]


def test_symlink_mountpoint_is_invalid_even_if_target_is_dir(client):
    sid = client.post("/sessions").json()["session_id"]
    layer = tar_bytes([
        ("dir", "src"),
        ("dir", "real-mount"),
        ("symlink", "link-mount", "/real-mount"),
    ])
    client.post(f"/sessions/{sid}/layers", files=[("layers", ("l.tar", layer, "application/x-tar"))])
    body = client.post(f"/sessions/{sid}/mount-check", json={
        "volumes": [{"source": "/src", "mountpoint": "/link-mount"}],
    }).json()
    mount = body["mounts"][0]
    assert mount["valid"] is False
    assert mount["mountpoint_status"] == "type_mismatch"


def test_symlink_before_dotdot_mountpoint_is_invalid(client):
    sid = client.post("/sessions").json()["session_id"]
    layer = tar_bytes([
        ("dir", "src"),
        ("dir", "real-mount"),
        ("dir", "ok"),
        ("symlink", "link-mount", "/real-mount"),
    ])
    client.post(f"/sessions/{sid}/layers", files=[("layers", ("l.tar", layer, "application/x-tar"))])
    body = client.post(f"/sessions/{sid}/mount-check", json={
        "volumes": [{"source": "/src", "mountpoint": "/link-mount/../ok"}],
    }).json()
    mount = body["mounts"][0]
    assert mount["valid"] is False
    assert mount["mountpoint_status"] == "type_mismatch"
    assert mount["mountpoint_resolution"]["failed_at"] == "/link-mount"


def test_root_relative_and_duplicate_mountpoints_rejected(session, client):
    body = client.post(f"/sessions/{session}/mount-check", json={
        "volumes": [
            {"source": "/image-src", "mountpoint": "/"},
            {"source": "/image-src", "mountpoint": "/etc/app"},
            {"source": "/image-src", "mountpoint": "/etc//app/."},
            {"source": "relative-src", "mountpoint": "/ok"},
        ],
    }).json()
    statuses = [m["status"] for m in body["mounts"]]
    assert "root_mountpoint" in statuses
    assert "duplicate_mountpoint" in statuses
    assert any(m["status"] == "invalid_path" for m in body["mounts"])


def test_symlink_absolute_relative_and_dotdot_resolution(session, client):
    body = client.post(f"/sessions/{session}/mount-check", json={
        "paths": [
            "/abs-link",
            "/links/rel-link",
            "/lexical-link/../dir/file",
        ],
    }).json()
    for item in body["results"]:
        assert item["after"]["status"] == "ok", item
        assert item["after"]["container_path"] == "/real/dir/file"
        assert item["after"]["links_followed"] >= 1


def test_type_mismatch_and_missing_statuses(session, client):
    body = client.post(f"/sessions/{session}/mount-check", json={
        "paths": ["/not-a-dir/child", "/does/not/exist"],
    }).json()
    wrong, missing = body["results"]
    assert wrong["after"]["status"] == "type_mismatch"
    assert wrong["after"]["code"] == "not_a_directory"
    assert missing["after"]["status"] == "missing"
    assert missing["after"]["code"] == "not_found"


def test_symlink_limit_is_forty(tmp_path):
    members = []
    for i in range(MAX_SYMLINK_FOLLOWS + 5):
        name = f"loop{i}"
        target = f"loop{i + 1}" if i < MAX_SYMLINK_FOLLOWS + 4 else "loop0"
        members.append(("symlink", name, target))
    layer = tmp_path / "loop.tar"
    layer.write_bytes(tar_bytes(members))
    report = check_mounts([layer], [], ["/loop0"])
    result = report["results"][0]["after_mount"]
    assert result["status"] == "too_many_links"
    assert result["links_followed"] == MAX_SYMLINK_FOLLOWS


def test_same_source_uses_shared_metadata(tmp_path):
    layer = tmp_path / "shared.tar"
    layer.write_bytes(tar_bytes([
        ("dir", "src"),
        ("file", "src/f", "x"),
        ("dir", "one"),
        ("dir", "two"),
    ]))
    report = check_mounts([layer], [
        {"source": "/src", "mountpoint": "/one"},
        {"source": "/src", "mountpoint": "/two"},
    ], ["/one/f", "/two/f"])
    assert report["mounts"][0]["source_ref"] == report["mounts"][1]["source_ref"]
    assert report["source_directories"]["/src"]["shared"] is True
    assert [r["after"]["image_path"] for r in report["results"]] == ["/src/f", "/src/f"]


def test_global_alias_and_session_id_in_body(session, client):
    r = client.post("/mount-check", json={
        "session_id": session,
        "volumes": [{"source": "/image-src", "mountpoint": "/etc/app"}],
        "file_paths": ["/etc/app/app.conf"],
    })
    assert r.status_code == 200, r.text
    assert r.json()["results"][0]["after"]["image_path"] == "/image-src/app.conf"
