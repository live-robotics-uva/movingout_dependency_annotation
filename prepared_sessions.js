import { createElement as h, useEffect, useState } from "react";

export function usePreparedOnly(staticMode) {
  const [preparedOnly, setPreparedOnly] = useState(staticMode ? false : null);
  useEffect(() => {
    if (staticMode) return;
    fetch("/api/pipeline/health")
      .then((response) => response.json())
      .then((data) => setPreparedOnly(data.mode === "prepared_only"))
      .catch(() => setPreparedOnly(false));
  }, [staticMode]);
  return preparedOnly;
}

export function PreparedSessionPicker({ onOpen, disabled }) {
  const [sessions, setSessions] = useState([]);
  const [stem, setStem] = useState("");
  const [observation, setObservation] = useState("full");
  const [files, setFiles] = useState([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");

  async function refreshSessions() {
    const response = await fetch("/api/sessions", { cache: "no-store" });
    if (!response.ok) throw new Error("Could not load saved sessions.");
    setSessions((await response.json()).sessions);
  }

  useEffect(() => {
    refreshSessions().catch((err) => setError(err.message));
  }, []);

  async function openSession(importFolder) {
    setError("");
    setLoading(true);
    try {
      let options;
      if (importFolder) {
        const labels = files.filter((file) => file.name.endsWith("_labeled.json"));
        if (labels.length !== 1) throw new Error("Choose one folder with a single *_labeled.json file.");
        const sessionStem = labels[0].name.slice(0, -"_labeled.json".length);
        const allowed = ["_speech.json", "_labeled.json", "_full_replay.mp4", "_partial_replay.mp4"];
        const form = new FormData();
        form.append("observation", observation);
        files.filter((file) => allowed.some((suffix) => file.name === sessionStem + suffix))
          .forEach((file, index) => form.append(`session_file_${index}`, file, file.name));
        options = { method: "POST", body: form };
      } else {
        options = {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ stem, observation }),
        };
      }
      const response = await fetch("/api/pipeline/run", options);
      if (response.status === 413) throw new Error("The prepared session exceeds the server upload limit.");
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || "Could not open the session.");
      setStem(result.stem);
      if (importFolder) {
        setSessions((previous) => [...previous.filter((session) => session.stem !== result.stem), { stem: result.stem }]
          .sort((a, b) => a.stem.localeCompare(b.stem)));
      }
      await onOpen(result);
    } catch (err) {
      setError(err.message);
    } finally {
      setLoading(false);
    }
  }

  const busy = disabled || loading;
  return h("section", { className: "pipeline-panel" },
    h("h2", null, "Prepared sessions"),
    h("p", null,
      h("label", { htmlFor: "prepared-saved-session" }, "Saved sessions "),
      h("select", { id: "prepared-saved-session", value: stem, disabled: busy, onChange: (event) => setStem(event.target.value) },
        h("option", { value: "" }, "Select a session"),
        sessions.map((session) => h("option", { key: session.stem, value: session.stem }, session.stem))),
      " ",
      h("label", { htmlFor: "prepared-replay" }, "Replay "),
      h("select", { id: "prepared-replay", value: observation, disabled: busy, onChange: (event) => setObservation(event.target.value) },
        h("option", { value: "full" }, "Full"),
        h("option", { value: "partial" }, "Partial")),
      " ",
      h("button", { type: "button", className: "btn-primary", disabled: busy || !stem, onClick: () => openSession(false) }, "Open saved session")),
    h("p", null,
      h("label", null, "Prepared session folder ",
        h("input", { type: "file", webkitdirectory: "", multiple: true, disabled: busy, onChange: (event) => setFiles(Array.from(event.target.files)) })),
      " ",
      h("button", { type: "button", className: "btn-secondary", disabled: busy || !files.length, onClick: () => openSession(true) }, "Import and open")),
    loading && h("p", { role: "status" }, "Opening session…"),
    error && h("p", { role: "alert", className: "status-error" }, error)
  );
}
