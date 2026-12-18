const form = document.getElementById("slam-form");
const start = document.getElementById("slam-start");
const stop = document.getElementById("slam-stop");
const statusText = document.getElementById("slam-status");
const configDownload = document.getElementById("slam-config-download");
const configUpload = document.getElementById("slam-config-upload");
const configFile = document.getElementById("slam-config-file");
const configMessage = document.getElementById("slam-config-message");
const configFormat = "wave-rover-slam";
const configVersion = 1;
const settingsInputs = [...form.querySelectorAll("select[name], input[type=range][name]")];
const speed = form.elements.namedItem("max_speed_percent");
const roi = form.elements.namedItem("roi_top_percent");
const roiCurve = form.elements.namedItem("roi_curve_percent");
const roiCurveValue = document.getElementById("slam-roi-curve-value");
const roiValue = document.getElementById("slam-roi-value");
const roiShade = document.getElementById("slam-roi-shade");
const roiLine = document.getElementById("slam-roi-line");
const speedValue = document.getElementById("slam-speed");
const canvas = document.getElementById("slam-map");
const ctx = canvas.getContext("2d");
let synchronized = false;
let pending = false;
let revision = 0;

const labels = {
  idle: "Bereit",
  starting: "Position und Spur werden erfasst …",
  following: "Kartierung und Fahrt aktiv",
  paused: "Kartierung aktiv · Maximalgeschwindigkeit 0 %",
  pose_lost: "Stopp · Kameraposition konnte nicht bestimmt werden",
  track_far: "Stopp · Die nächste Spur liegt außerhalb des Fahrbereichs",
  track_recovering: "Spur wird erneut geprüft · Motoren gestoppt",
  track_lost: "Stopp · Keine befahrbare Fortsetzung der Spur sichtbar",
  camera_lost: "Stopp · Kamerabild fehlt oder ist veraltet",
  error: "Stopp · Fehler bei der Kartierung"
};

function draw({track, route}) {
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  const points = [...track, ...route];
  if (!points.length) return;
  const xs = points.map(point => point[0]);
  const ys = points.map(point => point[1]);
  const x = Math.min(...xs);
  const y = Math.min(...ys);
  const scale = Math.min(2, 600 / Math.max(1, Math.max(...xs) - x), 440 / Math.max(1, Math.max(...ys) - y));
  const project = ([px, py]) => [20 + (px - x) * scale, 20 + (py - y) * scale];
  ctx.fillStyle = "#9caebf";
  for (const point of track) {
    const [px, py] = project(point);
    ctx.fillRect(px - 2, py - 2, 4, 4);
  }
  ctx.strokeStyle = "#63deea";
  ctx.lineWidth = 3;
  ctx.beginPath();
  route.forEach((point, index) => {
    const [px, py] = project(point);
    if (index === 0) ctx.moveTo(px, py);
    else ctx.lineTo(px, py);
  });
  ctx.stroke();
}

function showRoi() {
  roiValue.textContent = `${roi.value} %`;
  roiCurveValue.textContent = `${roiCurve.value} %`;
  const top = Number(roi.value);
  const bend = Math.min(Number(roiCurve.value), 100 - top);
  const edge = top + bend;
  const control = top - bend;
  roiShade.setAttribute("d", `M 0 0 H 100 V ${edge} Q 50 ${control} 0 ${edge} Z`);
  roiLine.setAttribute("d", `M 0 ${edge} Q 50 ${control} 100 ${edge}`);
}

function show(data) {
  if (!synchronized || data.active) {
    for (const [name, value] of Object.entries(data.config)) form.elements.namedItem(name).value = value;
    speedValue.textContent = `${speed.value} %`;
    showRoi();
  }
  synchronized = true;
  for (const input of settingsInputs) input.disabled = data.active;
  configUpload.disabled = data.active;
  configFile.disabled = data.active;
  start.disabled = data.active;
  stop.disabled = !data.active;
  statusText.textContent = [labels[data.state] || data.state, data.loop_closed ? "Rundkurs wiedererkannt" : ""]
    .filter(Boolean).join(" · ");
  if (data.active) delete statusText.dataset.error;
  draw(data);
}

async function request(path, config) {
  const response = await fetch(`/api/v1/slam${path}`, config === undefined ? {} : {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(config)
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error);
  return result;
}

async function refresh() {
  if (!pending) {
    const requestRevision = revision;
    try {
      const currentError = statusText.dataset.error;
      const data = await request("");
      if (requestRevision !== revision) return;
      show(data);
      if (currentError && !stop.disabled) delete statusText.dataset.error;
      else if (currentError) statusText.textContent = currentError;
    } catch (error) {
      if (requestRevision === revision) {
        statusText.textContent = error.message || "Verbindung zum Rover unterbrochen.";
        start.disabled = true;
      }
    } finally {
      setTimeout(refresh, 450);
    }
  } else {
    setTimeout(refresh, 450);
  }
}

async function command(path, config) {
  const commandRevision = ++revision;
  pending = true;
  delete statusText.dataset.error;
  try {
    const data = await request(path, config);
    if (commandRevision === revision) show(data);
  } catch (error) {
    if (commandRevision === revision) {
      statusText.dataset.error = error.message;
      statusText.textContent = error.message;
    }
  } finally {
    if (commandRevision === revision) pending = false;
  }
}

function readSettings() {
  return Object.fromEntries(settingsInputs.map(input => [
    input.name, input.type === "range" ? input.valueAsNumber : input.value
  ]));
}

function parseConfig(text) {
  const document = JSON.parse(text);
  if (document?.format !== configFormat) throw new Error("Die Datei enthält keine SLAM-Konfiguration.");
  if (document.version !== configVersion) throw new Error("Diese SLAM-Dateiversion wird nicht unterstützt.");
  const settings = document.settings;
  if (!settings || typeof settings !== "object" || Array.isArray(settings)) {
    throw new Error("Die Einstellungen fehlen in der Datei.");
  }
  for (const input of settingsInputs) {
    const value = settings[input.name];
    const valid = input.type === "range"
      ? Number.isInteger(value) && value >= Number(input.min) && value <= Number(input.max)
      : [...input.options].some(option => option.value === value);
    if (!valid) throw new Error(`Ungültiger oder fehlender Wert für ${input.name}.`);
  }
  return settings;
}

configDownload.addEventListener("click", () => {
  const settings = readSettings();
  const data = JSON.stringify({format: configFormat, version: configVersion, settings}, null, 2);
  const url = URL.createObjectURL(new Blob([data + "\n"], {type: "application/json"}));
  const link = document.createElement("a");
  link.href = url;
  link.download = `wave-rover-slam-v${configVersion}.json`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
});

configUpload.addEventListener("click", () => configFile.click());
configFile.addEventListener("change", async () => {
  const file = configFile.files[0];
  configFile.value = "";
  if (!file) return;
  try {
    const settings = parseConfig(await file.text());
    if (pending || configUpload.disabled) throw new Error("Zum Laden zuerst SLAM stoppen.");
    for (const input of settingsInputs) input.value = settings[input.name];
    synchronized = true;
    speedValue.textContent = `${speed.value} %`;
    showRoi();
    configMessage.textContent = "Konfiguration geladen. Sie gilt beim nächsten SLAM-Start.";
  } catch (error) {
    configMessage.textContent = error.message;
  }
});

speed.addEventListener("input", () => { speedValue.textContent = `${speed.value} %`; });
roi.addEventListener("input", showRoi);
roiCurve.addEventListener("input", showRoi);
form.addEventListener("submit", event => {
  event.preventDefault();
  const config = readSettings();
  start.disabled = true;
  command("/start", config);
});
stop.addEventListener("click", () => command("/stop", {}));
refresh();
