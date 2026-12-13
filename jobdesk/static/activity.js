const activity = document.querySelector("[data-activity-url]");
const pause = activity.querySelector("[data-activity-pause]");
const connection = activity.querySelector("[data-activity-connection]");
const scanButton = activity.querySelector('button[type="submit"]');
const progress = activity.querySelector("[data-activity-progress]");
const stations = activity.querySelectorAll("[data-station]");

let paused = false;
let timer;
let inFlight = false;

function setText(element, value) {
  const text = String(value);
  if (element.textContent !== text) element.textContent = text;
}

function showActivity(snapshot) {
  for (const station of stations) {
    const state = snapshot.stations[station.dataset.station];
    station.dataset.mode = state.mode;
    setText(station.querySelector("[data-activity-value]"), state.value);
    setText(station.querySelector("[data-activity-status]"), state.status);
  }
  const scan = snapshot.scan;
  scanButton.disabled = scan?.status === "running";
  setText(scanButton, scanButton.disabled ? "Scan running" : scan?.resumable ? "Resume scan" : "Scan now");
  progress.hidden = scan?.source_count == null;
  if (!progress.hidden) {
    const checks = `${scan.completed_sources} of ${scan.source_count} source checks saved.`;
    const drafts = scan.planned_drafts
      ? ` ${scan.completed_drafts} of ${scan.planned_drafts} draft jobs processed. ${scan.saved_drafts} drafts saved.`
      : "";
    setText(progress, checks + drafts);
  }
}

async function refreshActivity() {
  inFlight = true;
  const request = new AbortController();
  const timeout = window.setTimeout(() => request.abort(), 5000);
  try {
    const response = await fetch(activity.dataset.activityUrl, { cache: "no-store", signal: request.signal });
    if (!response.ok) throw new Error("Activity request failed");
    const snapshot = await response.json();
    if (!paused) {
      showActivity(snapshot);
      setText(connection, "");
      activity.removeAttribute("data-stale");
    }
  } catch {
    if (!paused) {
      setText(connection, "Connection lost. Showing the last update.");
      activity.dataset.stale = "";
    }
  } finally {
    window.clearTimeout(timeout);
    inFlight = false;
    if (!paused) timer = window.setTimeout(refreshActivity, 2500);
  }
}

pause.addEventListener("click", () => {
  paused = !paused;
  setText(pause, paused ? "Resume updates" : "Pause updates");
  if (paused) {
    window.clearTimeout(timer);
    setText(connection, "Updates paused. Showing the last update.");
    activity.dataset.stale = "";
  } else if (!inFlight) {
    refreshActivity();
  }
});
pause.hidden = false;
activity.dataset.live = "";
timer = window.setTimeout(refreshActivity, 2500);
