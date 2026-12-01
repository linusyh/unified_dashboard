from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import mcp_server
from app.main import app
from app.routers import artifacts as artifacts_router
from app.services.artifact_svc import ArtifactService


@pytest.fixture()
def isolated_artifacts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ArtifactService:
    svc = ArtifactService(data_dir=tmp_path)
    monkeypatch.setattr(artifacts_router, "artifact_service", svc)
    monkeypatch.setattr(mcp_server, "artifact_service", svc)
    return svc


def test_artifact_crud_and_versioning_api(isolated_artifacts: ArtifactService) -> None:
    client = TestClient(app)

    # Create v1
    r = client.post(
        "/api/artifacts",
        json={
            "title": "System Latency Explorer",
            "kind": "html",
            "description": "Interactive latency calculator",
            "files": {
                "index.html": "<!doctype html><html><body><h1>v1</h1><script src='./app.js'></script></body></html>",
                "app.js": "console.log('v1');",
            },
            "summary": "Initial build",
            "author": "claude",
            "tags": ["ops", "demo"],
        },
    )
    assert r.status_code == 201, r.text
    art = r.json()["artifact"]
    art_id = art["id"]
    assert art["latest_version"] == 1
    assert art["current_version"]["entrypoint"] == "index.html"
    assert sorted(art["current_version"]["files"].keys()) == ["app.js", "index.html"]
    assert (isolated_artifacts.artifacts_dir / art_id / "v1" / "index.html").is_file()

    # List & search
    listed = client.get("/api/artifacts", params={"q": "latency"}).json()["artifacts"]
    assert [a["id"] for a in listed] == [art_id]

    # Overlay update -> v2 (keeps app.js, updates index.html, adds styles.css)
    r2 = client.post(
        f"/api/artifacts/{art_id}/versions",
        json={
            "files": {
                "index.html": "<!doctype html><html><body><h1>v2</h1></body></html>",
                "styles.css": "body { color: #fff; }",
            },
            "summary": "Add styles and update heading",
            "expected_version": 1,
        },
    )
    assert r2.status_code == 201, r2.text
    assert r2.json()["created"] is True
    assert r2.json()["artifact"]["latest_version"] == 2
    assert sorted(r2.json()["version"]["files"].keys()) == ["app.js", "index.html", "styles.css"]

    # No-op save does not create a duplicate version
    r_noop = client.post(
        f"/api/artifacts/{art_id}/versions",
        json={"files": {"styles.css": "body { color: #fff; }"}, "expected_version": 2},
    )
    assert r_noop.status_code == 201
    assert r_noop.json()["created"] is False
    assert r_noop.json()["artifact"]["latest_version"] == 2

    # Optimistic concurrency conflict -> 409
    r_conflict = client.post(
        f"/api/artifacts/{art_id}/versions",
        json={"files": {"index.html": "<h1>stale</h1>"}, "expected_version": 1},
    )
    assert r_conflict.status_code == 409
    assert r_conflict.json()["detail"]["actual_version"] == 2

    # Delete a file in v3
    r3 = client.post(
        f"/api/artifacts/{art_id}/versions",
        json={"delete_files": ["styles.css"], "summary": "Drop unused stylesheet", "expected_version": 2},
    )
    assert r3.status_code == 201
    assert r3.json()["artifact"]["latest_version"] == 3
    assert "styles.css" not in r3.json()["version"]["files"]

    # Fetch specific historical version v1 (immutable)
    v1 = client.get(f"/api/artifacts/{art_id}/versions/1").json()["version"]
    assert v1["version"] == 1
    assert "<h1>v1</h1>" in v1["files"]["index.html"]

    # Non-destructive restore of v1 -> creates v4 with parent_version=1
    r_restore = client.post(f"/api/artifacts/{art_id}/restore/1", json={"summary": "Rollback to v1"})
    assert r_restore.status_code == 201
    assert r_restore.json()["created"] is True
    assert r_restore.json()["version"]["version"] == 4
    assert r_restore.json()["version"]["parent_version"] == 1
    assert "<h1>v1</h1>" in r_restore.json()["version"]["files"]["index.html"]

    # Update metadata (pin & rename)
    r_meta = client.patch(f"/api/artifacts/{art_id}", json={"title": "Latency Tool v2", "pinned": True})
    assert r_meta.status_code == 200
    assert r_meta.json()["artifact"]["title"] == "Latency Tool v2"
    assert r_meta.json()["artifact"]["pinned"] is True

    # Delete removes DB row + disk directory
    r_del = client.delete(f"/api/artifacts/{art_id}")
    assert r_del.status_code == 200
    assert not (isolated_artifacts.artifacts_dir / art_id).exists()
    assert client.get(f"/api/artifacts/{art_id}").status_code == 404


def test_artifact_path_traversal_and_validation(isolated_artifacts: ArtifactService) -> None:
    client = TestClient(app)

    for bad_path in ("../escape.html", "/etc/passwd", "a/../../b.html", "bad\\slash.html", ""):
        r = client.post(
            "/api/artifacts",
            json={"title": "Bad", "kind": "html", "files": {bad_path: "<h1>nope</h1>"}},
        )
        assert r.status_code == 400, f"Expected 400 for {bad_path!r}, got {r.status_code}"

    r_kind = client.post(
        "/api/artifacts",
        json={"title": "Bad Kind", "kind": "exe", "files": {"index.html": "<p>hi</p>"}},
    )
    assert r_kind.status_code == 400


def test_artifact_mcp_tools(isolated_artifacts: ArtifactService) -> None:
    # create_artifact
    created_raw = mcp_server._execute_tool(
        "create_artifact",
        {
            "title": "MCP Widget",
            "kind": "svg",
            "files": {"index.svg": "<svg xmlns='http://www.w3.org/2000/svg'><circle r='10'/></svg>"},
            "author": "antigravity",
        },
    )
    created = json.loads(created_raw)
    art_id = created["id"]
    assert created["version"] == 1
    assert created["path"] == f"/artifacts/{art_id}"

    # list_artifacts
    listed = json.loads(mcp_server._execute_tool("list_artifacts", {"kind": "svg"}))
    assert any(a["id"] == art_id for a in listed)

    # update_artifact
    updated = json.loads(
        mcp_server._execute_tool(
            "update_artifact",
            {
                "artifact_id": art_id,
                "files": {"index.svg": "<svg xmlns='http://www.w3.org/2000/svg'><rect width='20' height='20'/></svg>"},
                "summary": "Switch to rect",
                "expected_version": 1,
            },
        )
    )
    assert updated["version"] == 2
    assert updated["created"] is True

    # get_artifact (specific version)
    v1 = json.loads(mcp_server._execute_tool("get_artifact", {"artifact_id": art_id, "version": 1}))
    assert "<circle" in v1["files"]["index.svg"]


def test_render_artifact_standalone_html_and_svg(isolated_artifacts: ArtifactService) -> None:
    client = TestClient(app)

    # Multi-file HTML artifact (also tests href-before-rel attribute order and backslash/closing-tag safety)
    r = client.post(
        "/api/artifacts",
        json={
            "title": "XCL <Findings>",
            "kind": "html",
            "files": {
                "index.html": (
                    "<!doctype html><html><head>"
                    '<link href="./styles.css" rel="stylesheet" />'
                    "</head><body><h1>v1</h1>"
                    '<script defer src="./app.js"></script>'
                    "</body></html>"
                ),
                "styles.css": r'body::before { content: "\2022"; } /* </style> */',
                "app.js": r"const re = /\d+/; const s = '</script>';",
            },
        },
    )
    assert r.status_code == 201, r.text
    art_id = r.json()["artifact"]["id"]

    # Create v2 with its own <title>
    r2 = client.post(
        f"/api/artifacts/{art_id}/versions",
        json={
            "files": {
                "index.html": "<!doctype html><html><head><title>Custom Title</title></head><body><h1>v2</h1></body></html>",
            },
            "expected_version": 1,
        },
    )
    assert r2.status_code == 201

    # Latest render serves v2 with sandboxed CSP and no-store cache headers
    res_latest = client.get(f"/api/artifacts/{art_id}/render")
    assert res_latest.status_code == 200
    assert res_latest.headers["content-type"].startswith("text/html")
    csp = res_latest.headers["content-security-policy"]
    assert "sandbox allow-scripts" in csp
    assert "allow-same-origin" not in csp
    assert "connect-src 'none'" in csp
    assert res_latest.headers["cache-control"] == "no-store"
    assert res_latest.headers["x-content-type-options"] == "nosniff"
    assert res_latest.headers["referrer-policy"] == "no-referrer"
    assert "<h1>v2</h1>" in res_latest.text
    assert "<title>Custom Title</title>" in res_latest.text
    assert "XCL &lt;Findings&gt;" not in res_latest.text

    # Historical version render via /versions/1/render and ?version=1 inlines CSS/JS and injects escaped title
    for url in (f"/api/artifacts/{art_id}/versions/1/render", f"/api/artifacts/{art_id}/render?version=1"):
        res_v1 = client.get(url)
        assert res_v1.status_code == 200
        assert "<title>XCL &lt;Findings&gt;</title>" in res_v1.text
        assert '<style data-artifact-file="styles.css">' in res_v1.text
        assert r'content: "\2022"' in res_v1.text
        assert r"<\/style>" in res_v1.text
        assert '<script defer data-artifact-file="app.js">' in res_v1.text
        assert r"const re = /\d+/;" in res_v1.text
        assert r"<\/script>" in res_v1.text

    # SVG artifact renders as a full-viewport HTML page
    r_svg = client.post(
        "/api/artifacts",
        json={
            "title": "Pipeline Diagram",
            "kind": "svg",
            "files": {"index.svg": "<svg xmlns='http://www.w3.org/2000/svg'><circle r='10'/></svg>"},
        },
    )
    assert r_svg.status_code == 201
    svg_id = r_svg.json()["artifact"]["id"]
    res_svg = client.get(f"/api/artifacts/{svg_id}/render")
    assert res_svg.status_code == 200
    assert "<title>Pipeline Diagram</title>" in res_svg.text
    assert "<circle r='10'/>" in res_svg.text
    assert "sandbox allow-scripts" in res_svg.headers["content-security-policy"]

    # Missing artifact or version -> 404
    assert client.get("/api/artifacts/art_missing/render").status_code == 404
    assert client.get(f"/api/artifacts/{art_id}/versions/99/render").status_code == 404
