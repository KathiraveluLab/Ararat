"use strict";

const input = document.querySelector("#results");
const metric = document.querySelector("#metric");
const chooser = document.querySelector("#protocols");
const status = document.querySelector("#status");
const comparison = document.querySelector("#comparison");
const figures = document.querySelector("#figures");
const empty = document.querySelector("#empty");
const chart = document.querySelector("#chart");
const table = document.querySelector("#values");
const chartColors = getComputedStyle(chart);
const axisNumber = new Intl.NumberFormat(undefined, { maximumSignificantDigits: 3 });
const dashPatterns = [[], [7, 3], [2, 4], [9, 3, 2, 3], [4, 4]];
let rows = [];

const series = protocols.map(([key, name], index) => {
  const label = document.createElement("label");
  const checkbox = document.createElement("input");
  checkbox.type = "checkbox";
  const swatch = document.createElement("span");
  swatch.className = "swatch";
  swatch.style.setProperty("--series", `var(--series-${key})`);
  label.append(checkbox, swatch, name);
  chooser.append(label);
  return { key, name, checkbox, label, swatch, dash: dashPatterns[index] };
});

function valueAt(row, item) {
  return row[`${item.key}_${metric.value}`];
}

function visibleSeries() {
  return series.filter(item => item.checkbox.checked && rows.some(row => valueAt(row, item) != null));
}

function drawChart(active) {
  const { width, height } = chart.getBoundingClientRect();
  if (!width) return;
  const ratio = window.devicePixelRatio;
  chart.width = Math.round(width * ratio);
  chart.height = Math.round(height * ratio);
  const context = chart.getContext("2d");
  context.scale(ratio, ratio);
  context.font = "12px system-ui";

  let maximum = 0;
  for (const row of rows) {
    for (const item of active) maximum = Math.max(maximum, valueAt(row, item) ?? 0);
  }
  if (maximum === 0) maximum = 1;
  const left = context.measureText(axisNumber.format(maximum)).width + 12;
  const right = width - 16;
  const top = 12;
  const bottom = height - 28;
  const x = index => left + (right - left) * (rows.length === 1 ? .5 : index / (rows.length - 1));
  const y = value => bottom - (bottom - top) * (value / maximum);

  context.fillStyle = chartColors.color;
  context.strokeStyle = chartColors.borderTopColor;
  context.textAlign = "right";
  context.textBaseline = "middle";
  for (let tick = 0; tick <= 4; tick++) {
    const value = maximum * (tick / 4);
    const level = y(value);
    context.fillText(axisNumber.format(value), left - 8, level);
    context.beginPath();
    context.moveTo(left, level);
    context.lineTo(right, level);
    context.stroke();
  }

  context.textAlign = "center";
  const labelStep = Math.ceil(rows.length / Math.max(1, Math.floor((right - left) / 40)));
  rows.forEach((row, index) => {
    if ((rows.length - 1 - index) % labelStep === 0) {
      context.fillText(row.daemons, x(index), bottom + 16, 36);
    }
  });

  for (const item of active) {
    const color = getComputedStyle(item.swatch).backgroundColor;
    context.strokeStyle = context.fillStyle = color;
    context.lineWidth = 2;
    context.setLineDash(item.dash);
    context.beginPath();
    let connected = false;
    rows.forEach((row, index) => {
      const value = valueAt(row, item);
      if (value == null) {
        connected = false;
        return;
      }
      if (connected) context.lineTo(x(index), y(value));
      else context.moveTo(x(index), y(value));
      connected = true;
    });
    context.stroke();
    rows.forEach((row, index) => {
      const value = valueAt(row, item);
      if (value == null) return;
      context.beginPath();
      context.arc(x(index), y(value), 3, 0, 2 * Math.PI);
      context.fill();
    });
  }
}

function heading(row, text, scope) {
  const cell = document.createElement("th");
  cell.scope = scope;
  cell.textContent = text;
  row.append(cell);
}

function render() {
  const active = visibleSeries();
  figures.hidden = !active.length;
  empty.hidden = !!active.length;
  table.replaceChildren();
  if (!active.length) return;

  table.createCaption().textContent = metric.selectedOptions[0].textContent;
  const header = table.createTHead().insertRow();
  heading(header, "Workers", "col");
  for (const item of active) heading(header, item.name, "col");
  const body = table.createTBody();
  for (const result of rows) {
    const row = body.insertRow();
    heading(row, result.daemons, "row");
    for (const item of active) row.insertCell().textContent = valueAt(result, item) ?? "—";
  }
  drawChart(active);
}

input.addEventListener("click", () => { input.value = ""; });
input.addEventListener("change", async () => {
  const [file] = input.files;
  if (!file) return;

  status.hidden = false;
  status.classList.remove("error");
  status.textContent = "Reading benchmark results…";
  input.disabled = true;
  try {
    rows = readResults(JSON.parse(await file.text()));
    for (const item of series) {
      item.checkbox.checked = rows.some(row => metrics.some(name => row[`${item.key}_${name}`] != null));
      item.label.hidden = !item.checkbox.checked;
    }
    comparison.hidden = false;
    status.textContent = `Loaded ${file.name}`;
    render();
  } catch (error) {
    comparison.hidden = true;
    status.classList.add("error");
    status.textContent = error instanceof SyntaxError
      ? "Invalid JSON. Choose an Ararat benchmark results file."
      : `${error.message} Choose another results file.`;
  } finally {
    input.disabled = false;
  }
});

metric.addEventListener("change", render);
chooser.addEventListener("change", render);
new ResizeObserver(() => {
  if (!comparison.hidden && !figures.hidden) drawChart(visibleSeries());
}).observe(chart);
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", render);
