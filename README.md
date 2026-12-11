# MovingOut Dependency Annotation

This repository serves the conversation annotation and dependency parsing pages independently of the Moving Out environment. It includes 23 prepared sessions, including all seven sessions from `maps_70_runs`.

## Annotate locally or with Azure

Run `python -m annotation.server` from the repository root with Python 3.10 or later. Open [the local annotation app](http://127.0.0.1:8000/), pick an interface, then select one of the **Saved sessions**. Full and partial replays are available. Opening a bundled session for the first time creates a working copy in `saved_datasets/`. In dependency parsing, **Save graph** writes edits to that copy. Conversation edits use **Save changes**.

See the [Azure and Docker deployment guide](infra/azure/README.md) to deploy the same server with Microsoft Entra login and Azure Files for persistent edits.

## Annotate on a static site

For GitHub Pages, set **Settings → Pages → Source** to **GitHub Actions**, then run **Deploy annotation to GitHub Pages** from **Actions**. The workflow publishes the annotation UI, labeled manifests and replay videos. Run it when the bundled sessions are approved for public viewing. Replay MP4s can contain the recorded conversation.

On another static host, open the site with `?static=1`. The two annotation editors work in the browser. Use **Download JSON** to keep your edits. Static hosting has no shared session storage.
