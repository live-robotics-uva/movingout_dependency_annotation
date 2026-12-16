# MovingOut Dependency Annotation

This repository serves the conversation annotation and dependency parsing pages independently of the Moving Out environment. It includes 23 prepared sessions, including all seven sessions from `maps_70_runs`.

## Select a session

Run `python -m annotation.server` from the repository root with Python 3.10 or later. In the [session list](http://127.0.0.1:8000/), search by map, seed or session ID. Select a map name for **Dependency Parsing** or choose **Conversation Annotation** in the same row. The page URL includes the session ID and replay selection, so you can bookmark it. **All sessions** returns to the list.

The server validates existing prepared folders in `sample_data/` and `saved_datasets/`. Each folder contains a speech manifest, a labeled manifest with action episodes and holding intervals, and both full and partial MP4 replays. The first open creates a working copy under `saved_datasets/`. **Save graph** and **Save changes** update that copy. Existing edits take precedence over bundled data.

## Azure App Service

Use Linux with the Python 3.12 runtime and deploy the repository root. Enable Microsoft authentication for authorized editors. Configure `ANNOTATION_DATA_ROOT=/home/annotation_data` for persistent sessions and `SCM_DO_BUILD_DURING_DEPLOYMENT=true` for dependency installation from `requirements.txt`. Set the startup command to:

```sh
gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 4 --timeout 120 annotation.wsgi:app
```

Use one instance and assign each session to one editor at a time. Verify that the session list opens and edits survive a restart. The health endpoint is `/api/pipeline/health`.

For local WSGI tests, install the dependencies with `python -m pip install -r requirements.txt`, then run `python -m unittest discover -s tests`. The [Container Apps guide](infra/azure/README.md) covers the Docker deployment.

## Annotate on a static site

For GitHub Pages, set **Settings → Pages → Source** to **GitHub Actions**, then run **Deploy annotation to GitHub Pages** from **Actions**. The workflow publishes the annotation UI, labeled manifests and replay videos. Run it when the bundled sessions are approved for public viewing. Replay MP4s can contain the recorded conversation.

On another static host, open the site with `?static=1`. The two annotation editors work in the browser. Use **Download JSON** to keep your edits. Static hosting has no shared session storage.
