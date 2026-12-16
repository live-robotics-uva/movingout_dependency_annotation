// Session links work at the server root and under a GitHub Pages project prefix.
const appBase = new URL("./", import.meta.url);
const indexUrl = new URL("sample_data/index.json", appBase);
const query = new URLSearchParams(location.search);
export const IS_STATIC_MODE = query.get("static") === "1" || location.hostname.endsWith(".github.io");
export const sessionId = query.get("session");
export const initialReplay = query.get("replay") === "partial" ? "partial" : "full";

export function pageUrl(editor = "", stem = "", replay = "full") {
  const url = new URL(editor ? editor + "/" : "./", appBase);
  if (IS_STATIC_MODE) url.searchParams.set("static", "1");
  if (stem) url.searchParams.set("session", stem);
  if (replay === "partial") url.searchParams.set("replay", "partial");
  return url.href;
}

export function changeReplay(mode) {
  const url = new URL(location.href);
  url.searchParams.set("replay", mode);
  history.replaceState(history.state, "", url);
}

export async function readResponseJson(response, name) {
  if (!response.headers.get("content-type")?.includes("json")) {
    if (response.redirected || response.status === 401 || response.status === 403) {
      throw new Error("Your sign-in has expired or access is restricted. Sign in again to continue.");
    }
    throw new Error("Could not load " + name + " (HTTP " + response.status + ").");
  }
  return response.json();
}

async function requestJson(url, options = {}) {
  const response = await fetch(url, { cache: "no-store", ...options });
  const result = await readResponseJson(response, "session data");
  if (!response.ok) throw new Error(result.error || "Could not open this session.");
  return result;
}

export async function listSessions() {
  const { sessions } = await requestJson(IS_STATIC_MODE ? indexUrl : "/api/sessions");
  if (!Array.isArray(sessions)) throw new Error("Invalid session list.");
  if (!IS_STATIC_MODE) return sessions;
  return sessions
    .filter((item) => item.id && item.manifest && (item.video_paths?.full || item.video))
    .map((item) => ({ ...item, stem: item.id }));
}

async function resolveSession() {
  if (!IS_STATIC_MODE) {
    const data = await requestJson("/api/sessions/open", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ stem: sessionId, observation: initialReplay }),
    });
    return {
      manifest: data.manifest,
      manifestPath: data.manifest_path,
      videoUrls: {
        full: new URL(data.video_paths.full, appBase).href,
        partial: new URL(data.video_paths.partial, appBase).href,
      },
    };
  }

  const item = (await listSessions()).find((session) => session.stem === sessionId);
  if (!item) throw new Error("This session is not available.");
  const full = item.video_paths?.full || item.video;
  const partial = item.video_paths?.partial;
  return {
    manifest: await requestJson(new URL(item.manifest, indexUrl)),
    manifestPath: item.manifest,
    videoUrls: {
      full: new URL(full, indexUrl).href,
      partial: partial ? new URL(partial, indexUrl).href : null,
    },
  };
}

export async function openSessionPage(render) {
  const root = document.getElementById("root");
  if (!sessionId) {
    location.replace(pageUrl("", "", initialReplay));
    return;
  }
  document.title = sessionId + " · " + document.title;
  root.textContent = "Opening session…";
  try {
    const session = await resolveSession();
    if (!Array.isArray(session.manifest?.conversations) || !Array.isArray(session.manifest.action_episodes)) {
      throw new Error("This session is missing prepared annotations.");
    }
    if (!session.videoUrls[initialReplay]) throw new Error("The selected replay is unavailable.");
    render(root, session);
  } catch (error) {
    root.className = "app";
    const message = document.createElement("p");
    message.setAttribute("role", "alert");
    message.textContent = error.message;
    const back = document.createElement("a");
    back.href = pageUrl();
    back.className = "sessions-link";
    back.textContent = "← All sessions";
    root.replaceChildren(message, back);
  }
}

export function downloadJson(filename, data) {
  const blob = new Blob([JSON.stringify(data, null, 2) + "\n"], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
}
