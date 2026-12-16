"""The operations dashboard (stage-2 spec, "Dashboard").

One self-contained page served by the service itself: it loads nothing from any other
host — the styles and the script are inline and the reads go to the service's own API.
Before `dashboard-open` succeeds, no summary-* or exposure-* element is visible.
"""

DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Exposure — operations dashboard</title>
<style>
  :root { color-scheme: light dark; }
  body { font-family: system-ui, sans-serif; margin: 0; background: #f6f7f9; color: #17202a; }
  main { max-width: 60rem; margin: 0 auto; padding: 1.5rem 1rem 3rem; }
  h1 { font-size: 1.4rem; }
  h2 { font-size: 1.1rem; margin-top: 2rem; }
  .controls { display: flex; flex-wrap: wrap; gap: 0.5rem; align-items: center; }
  .controls label { font-weight: 600; }
  input[type="text"] { padding: 0.4rem 0.5rem; border: 1px solid #98a2b3; border-radius: 6px;
                       min-width: 18rem; font: inherit; }
  button, select { padding: 0.4rem 0.7rem; border: 1px solid #98a2b3; border-radius: 6px;
                   font: inherit; background: #fff; cursor: pointer; }
  button:hover { background: #eef1f4; }
  [data-testid="dashboard-error"] { margin-top: 1rem; padding: 0.7rem 0.9rem; border-radius: 6px;
                                    background: #fde8e8; color: #8a1f1f; border: 1px solid #f3b4b4; }
  dl { display: grid; grid-template-columns: max-content max-content; gap: 0.35rem 1.2rem; }
  dt { font-weight: 600; }
  dd { margin: 0; font-variant-numeric: tabular-nums; }
  [data-testid="exposures"] { margin-top: 0.75rem; }
  [data-testid^="exposure-"]:not([data-testid$="-package"]):not([data-testid$="-version"]):not(
  [data-testid$="-due"]):not([data-testid$="-state"]) { border: 1px solid #d0d5dd; border-radius: 6px;
                                    background: #fff; padding: 0.5rem 0.7rem; margin-bottom: 0.4rem;
                                    display: grid; grid-template-columns: 1fr 1fr 1fr 1fr; gap: 0.5rem; }
  [data-testid$="-package"] { font-weight: 600; }
  [data-testid$="-state"] { text-transform: capitalize; }
</style>
</head>
<body>
<main>
  <h1>Exposure — operations dashboard</h1>
  <section class="controls">
    <label for="dashboard-token">Ops token</label>
    <input id="dashboard-token" data-testid="dashboard-token" type="text"
           autocomplete="off" spellcheck="false">
    <button data-testid="dashboard-open" type="button">Open</button>
    <button data-testid="dashboard-refresh" type="button">Refresh</button>
    <label for="exposures-ecosystem">Ecosystem</label>
    <select id="exposures-ecosystem" data-testid="exposures-ecosystem">
      <option value="">every ecosystem</option>
      <option value="plain">plain</option>
      <option value="wren">wren</option>
      <option value="heron">heron</option>
      <option value="crane">crane</option>
    </select>
  </section>
  <div data-testid="dashboard-error" hidden></div>
  <section data-testid="summary-section" hidden>
    <h2>Fleet</h2>
    <dl>
      <dt>Day</dt><dd data-testid="summary-day"></dd>
      <dt>Open exposures</dt><dd data-testid="summary-open-exposures"></dd>
      <dt>Overdue</dt><dd data-testid="summary-overdue"></dd>
      <dt>Exploited open</dt><dd data-testid="summary-exploited-open"></dd>
      <dt>Risk</dt><dd data-testid="summary-risk"></dd>
    </dl>
  </section>
  <section data-testid="exposures-section" hidden>
    <h2>Exposures</h2>
    <div data-testid="exposures" hidden></div>
  </section>
</main>
<script>
(function () {
  "use strict";
  var tokenInput = document.querySelector('[data-testid="dashboard-token"]');
  var openButton = document.querySelector('[data-testid="dashboard-open"]');
  var refreshButton = document.querySelector('[data-testid="dashboard-refresh"]');
  var errorBox = document.querySelector('[data-testid="dashboard-error"]');
  var ecoSelect = document.querySelector('[data-testid="exposures-ecosystem"]');
  var exposuresBox = document.querySelector('[data-testid="exposures"]');
  var summarySection = document.querySelector('[data-testid="summary-section"]');
  var exposuresSection = document.querySelector('[data-testid="exposures-section"]');
  var opened = false;

  function summaryField(name) {
    return document.querySelector('[data-testid="summary-' + name + '"]');
  }

  function hideFleet() {
    summarySection.hidden = true;
    exposuresSection.hidden = true;
    exposuresBox.hidden = true;
    while (exposuresBox.firstChild) { exposuresBox.removeChild(exposuresBox.firstChild); }
    opened = false;
  }

  function showError(message) {
    errorBox.textContent = message;
    errorBox.hidden = false;
    hideFleet();
  }

  function readJson(path) {
    return fetch(path, { headers: { "Authorization": "Bearer " + tokenInput.value } })
      .then(function (response) {
        if (response.ok) { return response.json(); }
        return response.json().catch(function () { return null; }).then(function (body) {
          var message = body && body.error && body.error.message
            ? body.error.message : ("HTTP " + response.status);
          throw new Error(message);
        });
      });
  }

  function makeCell(testId, text) {
    var div = document.createElement("div");
    div.setAttribute("data-testid", testId);
    div.textContent = text;
    return div;
  }

  function load() {
    var ecosystem = ecoSelect.value;
    var query = ecosystem ? "?ecosystem=" + encodeURIComponent(ecosystem) : "";
    Promise.all([readJson("/summary"), readJson("/exposures" + query)])
      .then(function (results) {
        var summary = results[0];
        var listed = results[1];
        summaryField("day").textContent = String(summary.day);
        summaryField("open-exposures").textContent = String(summary.open_exposures);
        summaryField("overdue").textContent = String(summary.overdue);
        summaryField("exploited-open").textContent = String(summary.exploited_open);
        summaryField("risk").textContent = String(summary.risk);
        while (exposuresBox.firstChild) { exposuresBox.removeChild(exposuresBox.firstChild); }
        var exposures = (listed.exposures || []).slice(0, 50);
        for (var i = 0; i < exposures.length; i++) {
          var exposure = exposures[i];
          var rowId = "exposure-" + exposure.deployment_id + "/" + exposure.advisory_id;
          var row = document.createElement("div");
          row.setAttribute("data-testid", rowId);
          row.appendChild(makeCell(rowId + "-package",
                                   exposure.ecosystem + " " + exposure.package));
          row.appendChild(makeCell(rowId + "-version", String(exposure.version)));
          row.appendChild(makeCell(rowId + "-due", String(exposure.fix_by)));
          var state = exposure.exploited ? "exploited"
            : (exposure.overdue ? "overdue" : "open");
          row.appendChild(makeCell(rowId + "-state", state));
          exposuresBox.appendChild(row);
        }
        errorBox.hidden = true;
        summarySection.hidden = false;
        exposuresSection.hidden = false;
        exposuresBox.hidden = false;
        opened = true;
      })
      .catch(function (error) {
        showError(error && error.message ? error.message : "Could not read the fleet");
      });
  }

  openButton.addEventListener("click", load);
  refreshButton.addEventListener("click", load);
  ecoSelect.addEventListener("change", function () { if (opened) { load(); } });
})();
</script>
</body>
</html>
"""