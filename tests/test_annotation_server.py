import json
import shutil
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from annotation import server
from annotation.prepared import inspect_session


SAMPLE_DATA = Path(__file__).resolve().parents[1] / "sample_data"
STEM = "choose_target_area_two_full_difficulty_1_seed_12_20260726145256"


class PreparedSessionTest(unittest.TestCase):
    def test_all_sample_sessions_have_both_playable_assets(self):
        entries = json.loads((SAMPLE_DATA / "index.json").read_bytes())["sessions"]
        self.assertTrue(entries)
        self.assertEqual(len({entry["id"] for entry in entries}), len(entries))
        for entry in entries:
            with self.subTest(stem=entry["id"]):
                self.assertTrue(inspect_session(SAMPLE_DATA / entry["id"])["ready"])
                self.assertTrue((SAMPLE_DATA / entry["manifest"]).is_file())
                for path in entry["video_paths"].values():
                    self.assertGreater((SAMPLE_DATA / path).stat().st_size, 0)

    def test_bundle_opens_and_saves_to_a_working_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            sample = root / "sample_data"
            saved = root / "persistent" / "saved_datasets"
            shutil.copytree(SAMPLE_DATA / STEM, sample / STEM)
            original = sample / STEM / f"{STEM}_labeled.json"
            original_bytes = original.read_bytes()

            with patch.multiple(server, REPO_ROOT=root, SAMPLE_DATA=sample, SAVED_DATASETS=saved):
                with ThreadingHTTPServer(("127.0.0.1", 0), server.AnnotationHandler) as httpd:
                    worker = threading.Thread(target=httpd.serve_forever, daemon=True)
                    worker.start()
                    base = f"http://127.0.0.1:{httpd.server_address[1]}"

                    def post(endpoint, payload):
                        req = Request(base + endpoint, json.dumps(payload).encode(), {"Content-Type": "application/json"})
                        with urlopen(req, timeout=5) as response:
                            return json.load(response)

                    try:
                        with urlopen(base + "/api/sessions", timeout=5) as response:
                            self.assertEqual(json.load(response)["sessions"], [{"stem": STEM}])
                        self.assertFalse(saved.exists())
                        opened = post("/api/sessions/open", {"stem": STEM})
                        path = opened["manifest_path"]
                        self.assertEqual(path, f"saved_datasets/{STEM}/{STEM}_labeled.json")
                        manifest = opened["manifest"]
                        first_title = "Saved from the dependency editor"
                        manifest["action_episodes"][0]["title"] = first_title
                        post("/api/dependency/save", {
                            "manifest_path": path,
                            "action_episodes": manifest["action_episodes"],
                            "dependency_relations": manifest["dependency_relations"][:-1],
                        })
                        reopened = post("/api/pipeline/run", {"stem": STEM, "observation": "partial"})
                        self.assertEqual(reopened["manifest"]["action_episodes"][0]["title"], first_title)
                        self.assertEqual(len(reopened["manifest"]["dependency_relations"]), 3)
                        self.assertEqual(original.read_bytes(), original_bytes)
                        request = Request(base + "/" + reopened["video_path"], headers={"Range": "bytes=0-15"})
                        with urlopen(request, timeout=5) as response:
                            self.assertEqual(response.status, 206)
                            self.assertEqual(len(response.read()), 16)
                        with self.assertRaises(HTTPError) as denied:
                            urlopen(base + "/sample_data/" + STEM + f"/{STEM}_speech.json", timeout=5)
                        self.assertEqual(denied.exception.code, 404)
                    finally:
                        httpd.shutdown()
                        worker.join(timeout=5)

    def test_only_complete_sessions_are_listed_and_opened(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / "sample_data"
            saved = Path(tmp) / "saved_datasets"
            shutil.copytree(SAMPLE_DATA / STEM, sample / STEM)
            with patch.multiple(server, SAMPLE_DATA=sample, SAVED_DATASETS=saved):
                self.assertEqual(server._list_sessions(), [{"stem": STEM}])
                with self.assertRaises(ValueError):
                    server._open_session("../" + STEM)
                (sample / STEM / f"{STEM}_partial_replay.mp4").write_bytes(b"")
                self.assertEqual(server._list_sessions(), [])
                with self.assertRaisesRegex(ValueError, "video_partial"):
                    server._open_session(STEM)
                self.assertFalse(saved.exists())
                shutil.copytree(sample / STEM, saved / STEM)
                with self.assertRaisesRegex(ValueError, "video_partial"):
                    server._editable_manifest_path(f"saved_datasets/{STEM}/{STEM}_labeled.json")

    def test_app_service_opens_sessions_and_reuses_the_saved_copy(self):
        from annotation.wsgi import app

        with tempfile.TemporaryDirectory() as tmp:
            saved = Path(tmp).resolve() / "sessions"
            with patch.object(server, "SAVED_DATASETS", saved), app.test_client() as client:
                for page in ("/", "/dependency_parsing/", "/conversation_annotation/"):
                    with client.get(page) as response:
                        self.assertEqual(response.status_code, 200)
                self.assertEqual(client.post("/api/sessions/open", data={"file": "audio"}).status_code, 415)
                self.assertEqual(client.post("/api/sessions/open", json={"stem": "unknown"}).status_code, 404)
                self.assertEqual(client.post("/api/build-replay", json={}).status_code, 404)
                self.assertEqual(client.get("/annotation/server.py").status_code, 404)
                opened = client.post("/api/sessions/open", json={"stem": STEM}).get_json()
                for url in opened["video_paths"].values():
                    with client.get("/" + url, headers={"Range": "bytes=0-15"}) as response:
                        self.assertEqual(response.status_code, 206)
                        self.assertEqual(len(response.data), 16)
                result = client.post("/api/dependency/save", json={
                    "manifest_path": opened["manifest_path"],
                    "action_episodes": opened["manifest"]["action_episodes"],
                    "dependency_relations": opened["manifest"]["dependency_relations"][:-1],
                })
                self.assertEqual(result.status_code, 200)
                with patch.object(server, "SAMPLE_DATA", Path(tmp) / "different-deployment"):
                    self.assertEqual(client.get("/api/sessions").get_json()["sessions"], [{"stem": STEM}])
                    resumed = client.post("/api/sessions/open", json={"stem": STEM}).get_json()
                    self.assertEqual(len(resumed["manifest"]["dependency_relations"]), 3)
                    self.assertEqual(client.get("/api/metrics/compute-from-labeled").status_code, 200)
