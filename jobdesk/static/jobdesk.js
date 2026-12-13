const printButton = document.querySelector("[data-print]");
if (printButton) {
  printButton.addEventListener("click", () => window.print());
}

const scanHeader = document.querySelector("[data-scan-id]");
if (scanHeader) {
  const refreshScan = async () => {
    try {
      const response = await fetch("/scans/latest", { cache: "no-store" });
      if (response.ok) {
        const run = await response.json();
        const state = {
          scanId: run.id,
          scanState: run.status,
          scanSources: run.completed_sources,
          scanPlan: run.planned_drafts,
          scanDrafts: run.completed_drafts,
        };
        const changed = Object.entries(state).some(([key, value]) =>
          key in scanHeader.dataset && String(value ?? "") !== scanHeader.dataset[key]);
        if (changed) {
          window.location.reload();
          return;
        }
      }
    } catch {
      // A paused local service can resume before the next check.
    }
    window.setTimeout(refreshScan, 3000);
  };
  window.setTimeout(refreshScan, 3000);
}
