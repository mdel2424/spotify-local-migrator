import json
from copy import deepcopy
from threading import Thread

import httpx
from test_local_repair import make_wav

from spotify_local_migrator.gui import WorkbenchServer
from spotify_local_migrator.migration.scanner import parse_entry


def test_loopback_offline_repair_workflow(settings, capture, raw_local, tmp_path):
    expired = deepcopy(raw_local)
    expired["item"]["duration_ms"] = None
    capture.entries = [parse_entry(expired, 0), parse_entry(None, 1), parse_entry(expired, 2)]
    valid = make_wav(tmp_path / "music" / "Elizabeth.wav", 2)
    output = tmp_path / "staging"

    with WorkbenchServer(settings, 0) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = server.app.origin
        try:
            with httpx.Client(base_url=url) as browser:
                page = browser.get("/")
                assert page.status_code == 200
                assert "Local Repair Workbench" in page.text
                assert browser.get("/app.js").status_code == 200
                assert browser.get("/style.css").status_code == 200
                assert browser.get("/api/status").json()["connected"] is False
                assert browser.get("/", headers={"Host": "not-loopback.example"}).status_code == 403
                assert browser.post("/api/load", json={}).status_code == 403
                assert (
                    browser.post(
                        "/api/load",
                        json={},
                        headers={
                            "Origin": "https://other.example",
                            "X-Repair-Request": "workbench",
                        },
                    ).status_code
                    == 403
                )
                browser.headers.update({"Origin": url, "X-Repair-Request": "workbench"})
                loaded = browser.post(
                    "/api/load", json={"capture": capture.model_dump(mode="json")}
                )
                assert loaded.status_code == 200, loaded.text
                assert loaded.json()["missing"] == 2
                args = {
                    "capture_id": loaded.json()["id"],
                    "roots": [str(valid.parent)],
                    "mode": "missing",
                }
                scans = browser.post("/api/scan", json=args).json()
                assert [row["position"] for row in scans["rows"]] == [1, 3]
                assert scans["rows"][0]["candidates"][0]["path"] == str(valid)
                make_wav(valid.parent / "Elizabeth 2.wav", 3)
                assert browser.post("/api/scan", json=args).json()["index"]["files"] == 1
                fresh = browser.post("/api/scan", json={**args, "refresh": True}).json()
                assert fresh["index"]["files"] == 2
                selections = {
                    "generation": scans["generation"],
                    "directory": str(output),
                    "choices": {"1": 0, "3": 0},
                }
                assert browser.post("/api/stage", json=selections).status_code == 400
                assert not output.exists()
                selections["generation"] = fresh["generation"]
                completed = browser.post("/api/stage", json=selections)
                assert completed.status_code == 200, completed.text
                assert completed.json()["files"] == 1
                assert completed.json()["occurrences"] == 2
                manifest = json.loads((output / "manifest.json").read_text())
                assert [row["position"] for row in manifest["replacements"]] == [1, 3]
                assert (output / valid.name).read_bytes() == valid.read_bytes()
        finally:
            server.shutdown()
            thread.join()
