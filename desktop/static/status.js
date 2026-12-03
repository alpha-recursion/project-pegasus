// The splash and error screen shown while the engine is not serving the dashboard.
const desktop = window.pegasusDesktop;
const message = document.getElementById("message");
const spinner = document.getElementById("spinner");
const failed = document.getElementById("failed");
const log = document.getElementById("log");
const restart = document.getElementById("restart");

function render(status) {
  message.textContent = status.message || "Starting the engine…";
  const isFailed = status.state === "failed";
  spinner.hidden = isFailed;
  failed.hidden = !isFailed;
  log.textContent = (status.log || []).join("\n") || "(no output)";
}

restart.addEventListener("click", () => {
  render({ state: "starting", message: "Restarting the engine…", log: [] });
  desktop.restartEngine();
});

desktop.onEngineStatus(render);
desktop.engineStatus().then(render);
