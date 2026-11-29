"""File manager API: browse anywhere, change only inside home, credential paths always blocked.
`home` is a temp folder here, so nothing touches the real one."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import file_policy

client = TestClient(app)


@pytest.fixture()
def home(tmp_path, monkeypatch) -> Path:
    h = (tmp_path / "home").resolve()
    (h / "proj" / "src").mkdir(parents=True)
    (h / "proj" / "README.md").write_text("# hi\n")
    (h / "proj" / "src" / "main.py").write_text("print(1)\n")
    (h / ".ssh").mkdir()
    (h / ".ssh" / "id_ed25519").write_text("SECRET")
    (h / "proj" / ".env").write_text("API_KEY=x")
    (h / "notes.txt").write_text("v1")
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "sys.conf").write_text("ro")
    monkeypatch.setattr(file_policy, "home", lambda: h)
    return h


def test_list_marks_blocked_and_sorts_dirs_first(home):
    res = client.get("/api/files/list", params={"path": str(home)}).json()
    names = [e["name"] for e in res["entries"]]
    assert names.index("proj") < names.index("notes.txt")  # folders first
    ssh = next(e for e in res["entries"] if e["name"] == ".ssh")
    assert ssh["blocked"] and res["writable"] is False  # home itself can't be changed
    assert client.get("/api/files/list", params={"path": str(home / ".ssh")}).status_code == 403
    sub = client.get("/api/files/list", params={"path": str(home / "proj")}).json()
    assert sub["writable"] is True and sub["parent"] == str(home)
    assert client.get("/api/files/list", params={"path": "relative/path"}).status_code == 403
    assert client.get("/api/files/list", params={"path": "/proc"}).status_code == 403


def test_read_download_and_blocked_files(home):
    r = client.get("/api/files/read", params={"path": str(home / "proj" / "README.md")}).json()
    assert r["content"] == "# hi\n" and not r["binary"] and r["writable"]
    (home / "bin.dat").write_bytes(b"\x00\x01\x02")
    assert client.get("/api/files/read", params={"path": str(home / "bin.dat")}).json()["binary"] is True
    d = client.get("/api/files/download", params={"path": str(home / "notes.txt")})
    assert d.status_code == 200 and d.content == b"v1" and "attachment" in d.headers["content-disposition"]
    for blocked in (home / ".ssh" / "id_ed25519", home / "proj" / ".env"):
        assert client.get("/api/files/read", params={"path": str(blocked)}).status_code == 403
        assert client.get("/api/files/download", params={"path": str(blocked)}).status_code == 403
    # a symlink can't smuggle a blocked target out
    (home / "innocent").symlink_to(home / ".ssh" / "id_ed25519")
    assert client.get("/api/files/read", params={"path": str(home / "innocent")}).status_code == 403


def test_outside_home_is_read_only(home, tmp_path):
    outside = tmp_path / "outside"
    assert client.get("/api/files/read", params={"path": str(outside / "sys.conf")}).json()["writable"] is False
    assert client.post("/api/files/mkdir", json={"path": str(outside / "new")}).status_code == 403
    assert client.post("/api/files/delete", json={"paths": [str(outside / "sys.conf")]}).status_code == 403
    # copying *from* outside into home is fine
    res = client.post("/api/files/copy", json={"sources": [str(outside / "sys.conf")], "dest_dir": str(home / "proj")})
    assert res.status_code == 200 and (home / "proj" / "sys.conf").read_text() == "ro"
    assert client.post(
        "/api/files/copy", json={"sources": [str(home / "notes.txt")], "dest_dir": str(outside)}
    ).status_code == 403


def test_mkdir_rename_write_conflict(home):
    assert client.post("/api/files/mkdir", json={"path": str(home / "proj" / "docs")}).status_code == 200
    assert client.post("/api/files/mkdir", json={"path": str(home / "proj" / "docs")}).status_code == 409
    r = client.post("/api/files/rename", json={"path": str(home / "notes.txt"), "new_name": "notes.md"})
    assert r.status_code == 200 and (home / "notes.md").exists()
    assert client.post("/api/files/rename", json={"path": str(home / "notes.md"), "new_name": "../x"}).status_code == 400
    assert client.post("/api/files/rename", json={"path": str(home / "notes.md"), "new_name": ".env"}).status_code == 403
    opened = client.get("/api/files/read", params={"path": str(home / "notes.md")}).json()
    ok = client.put("/api/files/write", json={"path": str(home / "notes.md"), "content": "v2", "expected_mtime": opened["mtime"]})
    assert ok.status_code == 200 and (home / "notes.md").read_text() == "v2"
    stale = client.put("/api/files/write", json={"path": str(home / "notes.md"), "content": "v3", "expected_mtime": opened["mtime"] - 100})
    assert stale.status_code == 409 and (home / "notes.md").read_text() == "v2"
    new = client.put("/api/files/write", json={"path": str(home / "proj" / "new.txt"), "content": "n", "create": True})
    assert new.status_code == 200
    assert client.put("/api/files/write", json={"path": str(home / ".ssh" / "config"), "content": "x", "create": True}).status_code == 403


def test_copy_move_conflicts_and_blocked_trees(home):
    dest = home / "backup"
    dest.mkdir()
    src = [str(home / "proj" / "src"), str(home / "proj" / "README.md")]
    assert client.post("/api/files/copy", json={"sources": src, "dest_dir": str(dest)}).status_code == 200
    assert (dest / "src" / "main.py").exists() and (dest / "README.md").exists()
    again = client.post("/api/files/copy", json={"sources": src, "dest_dir": str(dest)})
    assert again.status_code == 409 and "README.md" in again.json()["detail"]
    assert client.post("/api/files/copy", json={"sources": src, "dest_dir": str(dest), "overwrite": True}).status_code == 200
    # a folder holding a secret can't be copied or moved wholesale
    assert client.post("/api/files/copy", json={"sources": [str(home / "proj")], "dest_dir": str(dest)}).status_code == 403
    # can't move a folder into itself
    assert client.post("/api/files/move", json={"sources": [str(dest)], "dest_dir": str(dest / "src")}).status_code == 400
    mv = client.post("/api/files/move", json={"sources": [str(dest / "README.md")], "dest_dir": str(home)})
    assert mv.status_code == 200 and (home / "README.md").exists() and not (dest / "README.md").exists()


def test_delete_to_trash_and_permanent(home):
    (home / "a.txt").write_text("a")
    (home / "b.txt").write_text("b")
    res = client.post("/api/files/delete", json={"paths": [str(home / "a.txt")]})
    assert res.status_code == 200 and not (home / "a.txt").exists()
    trash = home / ".local" / "share" / "Trash"
    assert (trash / "files" / "a.txt").read_text() == "a"
    info = (trash / "info" / "a.txt.trashinfo").read_text()
    assert f"Path={home}/a.txt" in info and "DeletionDate=" in info
    (home / "a.txt").write_text("a2")  # same name again -> no clobbering in the Trash
    client.post("/api/files/delete", json={"paths": [str(home / "a.txt")]})
    assert (trash / "files" / "a.txt.2").read_text() == "a2"
    assert client.post("/api/files/delete", json={"paths": [str(home / "b.txt")], "permanent": True}).status_code == 200
    assert not (home / "b.txt").exists() and not (trash / "files" / "b.txt").exists()
    assert client.post("/api/files/delete", json={"paths": [str(home / ".ssh")]}).status_code == 403
    assert client.get("/api/files/list", params={"path": str(trash)}).status_code == 403  # the Trash is not browsable


def test_upload(home):
    res = client.put(
        "/api/files/upload", params={"dir": str(home / "proj"), "name": "data.bin"}, content=b"\x00payload"
    )
    assert res.status_code == 200 and (home / "proj" / "data.bin").read_bytes() == b"\x00payload"
    assert client.put("/api/files/upload", params={"dir": str(home / "proj"), "name": "data.bin"}, content=b"x").status_code == 409
    assert client.put(
        "/api/files/upload", params={"dir": str(home / "proj"), "name": "data.bin", "overwrite": "true"}, content=b"x"
    ).status_code == 200
    assert client.put("/api/files/upload", params={"dir": str(home / ".ssh"), "name": "k"}, content=b"x").status_code == 403
    assert not list((home / "proj").glob(".*aod-upload"))
