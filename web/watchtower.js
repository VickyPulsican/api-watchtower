/* Shared by index.html (summary) and endpoints.html (details). Reads status.json; builds the page with textContent only. */
var WT = {data: null, filter: "all"};
function el(t, c, x) { var e = document.createElement(t); if (c) e.className = c; if (x !== undefined) e.textContent = x; return e; }
function pct(v) { return v == null ? "n/a" : (v * 100).toFixed(2) + "%"; }
function mmss(s) { var m = Math.floor(s / 60), x = s % 60; return m + ":" + (x < 10 ? "0" : "") + x; }
function ago(ts) { var a = Math.max(0, Date.parse(WT.data.generated) / 1000 - ts); return a < 90 ? Math.round(a) + " s ago" : Math.round(a / 60) + " min ago"; }
function shown() { return WT.data.nodes.filter(function (n) { return WT.filter == "all" || n.group == WT.filter; }); }

WT.start = function (page, render) {
  var nav = document.getElementById("nav");
  [["index.html", "Summary", "summary"], ["endpoints.html", "Endpoints", "endpoints"]].forEach(function (p) {
    var a = el("a", p[2] == page ? "on" : "", p[1]); a.href = p[0]; nav.appendChild(a);
  });
  fetch("status.json", {cache: "no-store"}).then(function (r) { return r.json(); }).then(function (d) {
    WT.data = d;
    document.getElementById("meta").textContent = "Updated " + d.generated + " · probe " + d.probe + " · " + d.tool;
    var bar = document.getElementById("bar");
    ["all", "own", "observed"].forEach(function (g) {
      var b = el("button", g == "all" ? "on" : "", g);
      b.onclick = function () { WT.filter = g; [].forEach.call(bar.children, function (c) { c.className = ""; }); b.className = "on"; render(); };
      bar.appendChild(b);
    });
    render();
  }).catch(function (e) { document.getElementById("meta").textContent = "status.json not available: " + e; });
};

WT.cell = function (w) {
  var td = el("td");
  if (!w || w.status == "no data") { td.appendChild(el("span", "nodata", "no data")); return td; }
  td.appendChild(el("span", w.status, (w.status == "within" ? "within " : "EXCEEDED ") + (w.used_pct == null ? "" : w.used_pct + "%")));
  td.appendChild(el("div", "mut", "down " + mmss(w.down_s) + " / " + mmss(w.allowed_s)));
  td.appendChild(el("div", "mut", w.days_monitored + " of " + w.days_elapsed + " days monitored" + (w.flagged_days ? ", " + w.flagged_days + " flagged" : "")));
  return td;
};

WT.renderSummary = function () {
  var d = WT.data, m = d.method, W = m.windows, box = document.getElementById("sum");
  document.getElementById("sumnote").textContent = "Target uptime " + (m.target_uptime * 100).toFixed(2) + "% = " + mmss(m.daily_budget_s) +
    " of downtime allowed per UTC day per node (a node is as bad as its worst endpoint). Today " + W.today[0] + ", last 7 days " + W["7d"][0] +
    " to " + W["7d"][1] + ", month " + W.month[0] + " to " + W.month[1] + ", long period " + W.period[0] + " to " + W.period[1] +
    ". Days without monitoring are not counted as downtime. Own nodes are probed every " + m.own_interval_s + " s, observed nodes every " + m.observed_interval_s + " s.";
  box.textContent = "";
  var t = el("table"), h = el("tr");
  ["Node", "Today", "Last 7 days", "This month", "Long period"].forEach(function (x) { h.appendChild(el("th", null, x)); });
  t.appendChild(h);
  shown().forEach(function (n) {
    var r = el("tr"), c = el("td");
    c.appendChild(el("b", null, n.node)); c.appendChild(el("div", "mut", n.group + " · " + n.stage)); r.appendChild(c);
    ["today", "7d", "month", "period"].forEach(function (k) { r.appendChild(WT.cell(n.summary[k])); });
    t.appendChild(r);
  });
  box.appendChild(t);
  document.getElementById("method").textContent = "Stages: " + m.stages.join(" < ") + ". A day counts only with at least " + m.min_monitored_hours_per_day +
    " h of monitoring; a day is flagged when its downtime is above the daily budget.";
};

WT.renderEndpoints = function () {
  var list = document.getElementById("list"); list.textContent = "";
  shown().forEach(function (n) {
    var box = el("div", "node"), head = el("div", "head"), t = el("div");
    t.appendChild(el("b", null, n.node)); t.appendChild(el("span", "mut", " · " + n.group));
    head.appendChild(t); head.appendChild(el("span", "badge " + n.stage, n.stage)); box.appendChild(head);
    n.endpoints.forEach(function (e) {
      var r = el("div", "ep"), st = (e.last && e.last.state) || "unknown";
      r.appendChild(el("span", null, e.name + " (" + e.kind + ")"));
      r.appendChild(el("span", st, st + (e.last ? " · " + ago(e.last.ts) : "")));
      r.appendChild(el("span", null, "7d " + pct(e.uptime_7d)));
      r.appendChild(el("span", null, "30d " + pct(e.uptime_30d)));
      var pw = e.summary && e.summary.period, pm = pw && pw.status != "no data";
      var c3 = el("span", pm ? pw.status : "nodata", "3 mo " + (pm ? pct(pw.uptime) : "n/a"));
      c3.title = pm ? pw.days_monitored + " of " + pw.days_elapsed + " days monitored since " + pw.start + "; downtime " + mmss(pw.down_s) + " of " + mmss(pw.allowed_s) + " allowed" : "no data yet";
      r.appendChild(c3);
      var days = el("div", "days");
      e.days.forEach(function (d) {
        var b = el("div", "d" + (d.flagged ? " f" : (d.monitored ? "" : " n")));
        b.style.height = (d.down_s == null ? 30 : Math.max(25, 100 - Math.min(100, d.down_s / 8.64))) + "%";
        b.title = d.day + (d.down_s == null ? " no data" : " down " + d.down_s + " s"); days.appendChild(b);
      });
      r.appendChild(days);
      if (e.heavy) {
        var hv = e.heavy, hl = hv.last.state, hc = hl == "ok" ? "up" : hl == "fail" ? "down" : "throttled";
        var hr = el("div", "hv");
        hr.appendChild(el("span", "mut", "heavy request: "));
        hr.appendChild(el("span", hc, hl == "capped" ? "capped (node limit below the test)" : hl));
        hr.appendChild(el("span", "mut", " · " + ago(hv.last.ts) + (hv.last.ms != null ? " · " + hv.last.ms + " ms" : "") +
          " · 7d " + pct(hv.uptime_7d) + " of " + (hv.runs_7d - hv.capped_7d) + " runs" + (hv.capped_7d ? ", " + hv.capped_7d + " capped" : "") +
          (hv.last.error && hl == "fail" ? " · " + hv.last.error : "")));
        r.appendChild(hv.last ? hr : el("span"));
      }
      box.appendChild(r);
    });
    list.appendChild(box);
  });
};
