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
            saved = root / "saved_datasets"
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
                        opened = post("/api/pipeline/run", {"stem": STEM})
                        path = opened["manifest_path"]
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
