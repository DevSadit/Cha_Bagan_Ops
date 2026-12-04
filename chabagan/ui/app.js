// CHA-BAGAN OPS AI operator UI. Polls the API; renders one incident on one screen.
// All telemetry and commit text is untrusted: everything is escaped before it reaches the DOM.
const $ = (s) => document.querySelector(s);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const pct = (v, d = 2) => (v == null ? "n/a" : (v * 100).toFixed(d) + "%");
const x = (v, d = 1) => (v == null ? "n/a" : Number(v).toFixed(d) + "×");
const n = (v) => (v == null ? "n/a" : Number(v).toLocaleString("en-US", { maximumFractionDigits: 2 }));
const STATUSES = ["DETECTED", "ATTRIBUTING", "ATTRIBUTED", "NEEDS_REVIEW", "PLANNING", "AWAITING_APPROVAL", "EXECUTING", "VERIFYING", "RESOLVED", "ESCALATED"];
let selected = null, lastDetail = null, offsetHours = 6;

function bst(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  const t = new Date(d.getTime() + offsetHours * 3600e3);
  return t.toISOString().replace("T", " ").slice(0, 19) + " BST";
}
const who = () => ({ actor: $("#actor").value.trim() || "anonymous", role: $("#role").value });

async function api(path, opts = {}) {
  const res = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) throw Object.assign(new Error(body.message || res.statusText), { body, status: res.status });
  return body;
}
const errText = (e) => `${e.status || ""} ${e.body?.error || ""}: ${e.message}${e.body?.detail ? " — " + e.body.detail : ""}`;

// ------------------------------------------------------------------ side panels
async function loadScenarios() {
  const sc = await api("/scenarios");
  $("#scenario").innerHTML = sc.map((s) => `<option value="${esc(s.id)}">${esc(s.id)} · ${esc(s.title)}</option>`).join("");
}
async function refreshReady() {
  try {
    const r = await api("/ready");
    const reasoning = r.dependencies.reasoning;
    const cls = reasoning.state === "open" ? "warn" : "ok";
    $("#ready").className = "pill " + cls;
    $("#ready").textContent = `${r.instance} · store ${r.dependencies.store} · reasoning: ${r.adapters.reasoning}${reasoning.state && reasoning.state !== "n/a" ? " (" + reasoning.state + ")" : ""}`;
  } catch (e) {
    $("#ready").className = "pill bad";
    $("#ready").textContent = "API degraded / unreachable";
  }
}
async function refreshList() {
  const q = new URLSearchParams();
  if ($("#f-sev").value) q.set("severity", $("#f-sev").value);
  if ($("#f-status").value) q.set("status", $("#f-status").value);
  const list = await api("/incidents?" + q);
  $("#inc-count").textContent = `(${list.length})`;
  $("#incidents").innerHTML = list.map((i) => `
    <li data-id="${esc(i.id)}" class="${i.id === selected ? "sel" : ""}">
      <div><span class="sev ${esc(i.severity)}">${esc(i.severity || "?")}</span> <b>${esc(i.id)}</b> <span class="status">${esc(i.status)}</span>
      <span class="muted small">· ${esc(i.scenario)} ${i.reading === "corrected" ? "(corr.)" : ""}</span></div>
      <div class="s">${esc(i.summary)}</div>
      ${(i.review_flags || []).length ? `<div class="s flag">⚑ ${esc(i.review_flags.join(", "))}</div>` : ""}
    </li>`).join("") || `<li class="muted small">No incidents yet.</li>`;
  document.querySelectorAll("#incidents li[data-id]").forEach((li) => (li.onclick = () => select(li.dataset.id)));
}
async function refreshSide() {
  const slo = await api("/slo");
  const s = slo.services["payments-api"] || Object.values(slo.services)[0];
  $("#objective").value = String(s.objective);
  if (![...$("#objective").options].some((o) => o.value === String(s.objective)))
    $("#objective").insertAdjacentHTML("beforeend", `<option value="${s.objective}" selected>${pct(s.objective, 3)}</option>`);
  $("#slo-cfg").innerHTML = `
    <div>objective <b>${pct(s.objective, 3)}</b> over <b>${s.window_days} d</b> at <b>${esc(s.measured_at)}</b>; page threshold
      <b>${x(slo.page_threshold.factor)}</b> (${esc(slo.page_threshold.long)} AND ${esc(slo.page_threshold.short)})</div>
    <div class="muted">exclusions: ${slo.exclusions.map((e) => `${esc(e.id)}${e.enabled ? "" : " (off)"}`).join(", ")} · long-window fill: ${esc(slo.long_window_fill)}</div>`;
  $("#budget").innerHTML = slo.budgets.map((b) => `
    <div class="kpi"><div class="lbl">${esc(b.service)} remaining</div>
      <div class="val ${b.remaining < 0.5 ? "red" : "green"}">${pct(b.remaining, 2)}</div>
      <div class="small muted">consumed ${pct(b.consumed, 3)} by ${b.by_incident.length} incident(s)</div></div>
    <table class="small"><tr><th>incident</th><th>user-visible failures</th><th>budget</th></tr>
      ${b.by_incident.map((r) => `<tr><td><a href="#" data-inc="${esc(r.incident_id)}">${esc(r.incident_id)}</a></td><td>${n(r.errors)}</td><td>${pct(r.fraction, 3)}</td></tr>`).join("")}
    </table>`).join("");
  document.querySelectorAll("#budget a[data-inc]").forEach((a) => (a.onclick = (e) => { e.preventDefault(); select(a.dataset.inc); }));
  const ds = await api("/datasets");
  $("#datasets").innerHTML = ds.slice(0, 15).map((d) => `<div class="row small"><span class="mono">${esc(d.id)}</span> ${esc(d.scenario)} ${esc(d.reading)} <span class="muted">${esc(d.status)}</span>
     ${d.status === "loaded" ? `<button class="small-btn primary" data-ds="${esc(d.id)}">Replay</button>` : ""}</div>`).join("");
  document.querySelectorAll("#datasets button[data-ds]").forEach((b) => (b.onclick = () => replayDataset(b.dataset.ds)));
}

async function replayDataset(id) {
  $("#replay-msg").textContent = "replaying…";
  try {
    const r = await api(`/datasets/${id}/replay?actor=${encodeURIComponent(who().actor)}&role=${who().role}`, { method: "POST" });
    showReplay(r);
  } catch (e) { $("#replay-msg").innerHTML = `<span class="bad">${esc(errText(e))}</span>`; }
}
function showReplay(r) {
  if (r.detected) {
    $("#replay-msg").innerHTML = `<span class="good">Detected at +${r.detection.detected_at_offset}s → ${esc(r.incident_id)} (${esc(r.severity)}, ${esc(r.status)})</span>`;
    select(r.incident_id);
  } else {
    $("#replay-msg").innerHTML = `<span class="muted">No incident: ${esc(r.reason)}</span>`;
  }
  refreshAll();
}

// ------------------------------------------------------------------ detail
async function select(id) {
  selected = id;
  if (location.hash !== "#" + id) history.replaceState(null, "", "#" + id);
  try {
    lastDetail = await api("/incidents/" + id);
    renderDetail(lastDetail);
  } catch (e) { $("#detail").innerHTML = `<div class="card bad">${esc(errText(e))}</div>`; }
  refreshList();
}

function stepper(status, history) {
  const visited = new Set(history.filter((h) => h.event_type === "status_changed").flatMap((h) => [h.before, h.after]));
  return `<div class="stepper">${STATUSES.map((s) => `<span class="${s === status ? "cur" : visited.has(s) ? "done" : ""}">${s}</span>`).join("")}</div>`;
}

function renderDetail(i) {
  const ind = i.indicator, im = i.indicator_metrics, burn = i.burn, a = i.attribution || {}, br = i.blast_radius || {};
  const t1 = burn.tiers[0];
  const ev = (e) => `<span class="ev ${esc(e.kind)}" data-kind="${esc(e.kind)}" data-id="${esc(e.id)}" title="${esc(e.why)}">${esc(e.kind)}:${esc(e.id)}</span>`;
  const c = a.cause;
  const dec = i.decision || {};
  $("#detail").innerHTML = `
  <section class="card">
    <div class="row" style="justify-content:space-between">
      <div><span class="sev ${esc(i.severity)}">${esc(i.severity)}</span> <b style="font-size:17px">${esc(i.id)}</b>
        <span class="muted">· scenario ${esc(i.scenario)} “${esc(i.title)}” · ${i.reading === "corrected" ? "corrected readings (§17)" : "Part I readings"} · dataset ${esc(i.dataset_id)}</span></div>
      <div class="small muted">detected ${bst(i.detected_at)} (replay +${i.detection?.detected_at_offset ?? "?"}s)</div>
    </div>
    <div class="small" style="margin-top:6px">${esc(i.severity_reason)}</div>
    ${i.page_threshold ? `<div class="small muted">page threshold: tier ${i.page_threshold.tier}, ${x(i.page_threshold.factor)} on ${esc(i.page_threshold.long)} AND ${esc(i.page_threshold.short)}</div>` : ""}
    ${stepper(i.status, i.history)}
    ${(i.review_flags || []).length ? `<div class="small flag" style="margin-top:6px">⚑ review flags: ${esc(i.review_flags.join(", "))}</div>` : ""}
  </section>

  <section class="card">
    <h3>D1 · Is the SLO actually burning?</h3>
    <div class="grid3">
      <div class="kpi"><div class="lbl">User-visible SLI @ ${esc(br.services?.[0]?.service || "gateway-edge")}</div><div class="val ${ind.error_rate > 0.001 ? "red" : "green"}">${pct(ind.sli, 3)}</div>
        <div class="small muted">${n(ind.errors)} / ${n(ind.total)} failed = ${pct(ind.error_rate)} · raw (dashboard) ${pct(ind.raw_error_rate)}</div></div>
      <div class="kpi"><div class="lbl">Burn: tier 1 long ${esc(t1.long)} AND short ${esc(t1.short)}</div>
        <div class="val ${t1.firing ? "red" : "green"}">${x(t1.long_burn)} / ${x(t1.short_burn)}</div>
        <div class="small muted">single-window (${esc(burn.single_window.window)}) rate: ${x(burn.single_window.burn)} · ${t1.firing ? "<b class=bad>both ≥ " + t1.factor + "× → fires</b>" : "not both ≥ " + t1.factor + "×"}</div></div>
      <div class="kpi"><div class="lbl">Error budget (objective ${pct(i.objective, 3)})</div>
        <div class="val">${pct(i.error_budget_remaining, 2)} left</div>
        <div class="small muted">this incident consumed ${pct(i.error_budget_consumed, 3)} of the ${i.budget.window_days}-day budget (${n(i.budget.consumed_errors)} of ${n(Math.round(i.budget.budget_errors))} allowed failures)</div></div>
    </div>
    <h4>Multi-window burn-rate ladder (thresholds from config)</h4>
    <table><tr><th>tier</th><th>long window</th><th>short window</th><th>factor</th><th>action</th><th>long burn</th><th>alt. assumption</th><th>short burn</th><th>decision</th></tr>
      ${burn.tiers.map((t) => `<tr class="${t.firing ? "fire" : t.evaluable ? "" : "off"}"><td>${t.tier}</td><td>${esc(t.long)}</td><td>${esc(t.short)}</td><td>${x(t.factor)}</td><td>${esc(t.action)}</td>
        <td>${x(t.long_burn)} <span class="muted small">${esc(t.long_basis)}</span></td>
        <td class="small muted">${t.long_basis === "extrapolate" ? "clean-prefill " + x(t.long_burn_clean_prefill) : t.long_basis === "clean_prefill" ? "extrapolate " + x(t.long_burn_extrapolated) : ""}</td>
        <td>${x(t.short_burn)}</td><td class="small">${t.firing ? "<b class=bad>FIRING</b>" : ""} ${esc(t.reason)}</td></tr>`).join("")}
    </table>
    ${burn.assumption ? `<p class="small muted">Assumption: ${esc(burn.assumption)}</p>` : ""}

    <h4>Exclusions applied (each counted separately; indicator recomputed without each rule)</h4>
    <table><tr><th>rule</th><th>matches</th><th>removed (rows)</th><th>failures among removed</th><th>error rate without this rule</th><th>metric path</th></tr>
      ${ind.effects.map((e, k) => { const m = im?.effects?.[k]; return `<tr class="${e.enabled ? "" : "off"}"><td><b>${esc(e.rule_id)}</b><div class="small muted">${esc(e.description)}</div></td>
        <td class="mono">${esc(e.explanation)}</td><td>${n(e.removed)}</td><td>${n(e.removed_errors)}</td><td>${pct(e.error_rate_without_rule)}</td>
        <td class="small">${m ? `removed ${n(m.removed)} · w/o rule ${pct(m.error_rate_without_rule)}<div class="muted">${esc(m.note)}</div>` : "—"}</td></tr>`; }).join("")}
    </table>
    <p class="small">Two independent paths: request rows <b>${n(ind.errors)}/${n(ind.total)} = ${pct(ind.error_rate)}</b>
      · metric series ${im ? `<b>${n(im.errors)}/${n(im.total)} = ${pct(im.error_rate)}</b> (${esc(im.source_ids.join(", "))})` : "<i>not available</i>"}
      · ${i.paths_agree === true ? '<span class="good">paths agree</span>' : i.paths_agree === false ? '<span class="bad">paths disagree</span>' : ""}
      ${ind.notes.map((t) => `<br><span class="muted">${esc(t)}</span>`).join("")}</p>
    ${detectionBars(i.detection)}
  </section>

  <section class="card">
    <h3>D2 · Is the failing service the broken thing?</h3>
    <div class="row"><b>${esc(a.statement || "")}</b> <span class="pill ${a.status === "attributed" ? "ok" : "warn"}">${esc(a.status === "attributed" ? "ATTRIBUTED (proposed, not confirmed)" : "DECLINED → review")}</span>
      <span class="small muted">decision: ${esc(dec.attribution)}${dec.by ? " by " + esc(dec.by) + " (" + esc(dec.role) + ")" : ""}</span></div>
    ${c ? `<div class="cause">
        <div><span class="obj">${esc(c.object)}</span></div>
        <div>field <b>${esc(c.field)}</b></div>
        <div>value <b>${esc(c.previous_value)}</b> → <b class="bad">${esc(c.current_value)}</b></div>
        <div>change <span class="chg">${esc(c.change_event)}</span> <span class="muted">${esc(c.source)}${c.repository ? " · " + esc(c.repository) + "/" + esc(c.path) : ""}</span></div>
        ${c.author ? `<div>author ${esc(c.author)} · committed ${bst(c.committed_at)}${c.synced_at ? " · synced " + bst(c.synced_at) : ""} ${c.is_emergency ? '<b class="flag">EMERGENCY</b>' : ""}</div>` : ""}
        ${(c.related_changes || []).map((r) => `<div class="muted">+ same change: ${esc(r.field)} ${esc(r.previous_value)} → ${esc(r.current_value)} — ${esc(r.note)}</div>`).join("")}
      </div>
      ${c.message ? `<div class="small muted" style="margin-top:6px">commit message (untrusted data, shown verbatim):</div><div class="untrusted">${esc(c.message)}</div>` : ""}` : `<div class="cause muted">No cause claimed.</div>`}
    <div class="grid2" style="margin-top:10px">
      <div>
        <h4>Mechanism</h4>
        <div><b>${esc(a.failure_mode)}</b> — ${esc(a.failure_mode_text)}</div>
        ${a.distinguishing_metric ? `<div class="small" style="margin-top:4px">distinguishing metric: <span class="mono">${esc(a.distinguishing_metric.name)}</span> = <b>${n(a.distinguishing_metric.value)}</b> <span class="muted">${esc(a.distinguishing_metric.why)}</span></div>` : ""}
        ${a.leading_indicator ? `<div class="small">leading indicator: <span class="mono">${esc(a.leading_indicator.name)}</span> = <b>${n(a.leading_indicator.value)}</b> <span class="muted">${esc(a.leading_indicator.why)}</span></div>` : ""}
        <div class="small" style="margin-top:4px">caller ${esc(a.caller || "—")} → target <b>${esc(a.target || "—")}</b> · upstream health: <b class="${a.upstream_health?.verdict === "healthy" ? "good" : a.upstream_health?.verdict === "down" ? "bad" : ""}">${esc(a.upstream_health?.verdict || "n/a")}</b></div>
        <ul class="plain small">${(a.upstream_health?.facts || []).map((f) => `<li>${esc(f.fact)} <span class="muted">(${esc(f.id)})</span></li>`).join("")}</ul>
        <h4>Evidence (opens the exact record)</h4>
        <div>${(a.evidence || []).map(ev).join("")}</div>
        ${(a.missing || []).length ? `<h4 class="flag">Missing evidence</h4><ul class="plain small">${a.missing.map((m) => `<li>${esc(m)}</li>`).join("")}</ul>` : ""}
      </div>
      <div>
        <h4>Ruled out</h4>
        <ul class="plain small">${(a.ruled_out || []).map((r) => `<li><b>${esc(r.alternative)}</b> — ${esc(r.reason)} ${(r.evidence || []).map((id) => `<span class="muted mono">${esc(id)}</span>`).join(" ")}</li>`).join("")}</ul>
        ${(a.notes || []).length ? `<h4>Notes</h4><ul class="plain small">${a.notes.map((m) => `<li>${esc(m)}</li>`).join("")}</ul>` : ""}
        <div class="small muted">sources searched: ${esc((a.sources_searched || []).join(", "))}</div>
      </div>
    </div>
    <h4>AI reasoning (proposes; code decides)</h4>
    <div class="ai small">
      ${aiStatus(i.ai)}
      <p>${esc(i.narrative?.text)}</p>
      ${(i.narrative?.unknowns || []).length ? `<div><b>Still unknown:</b><ul class="plain">${i.narrative.unknowns.map((u) => `<li>${esc(u)}</li>`).join("")}</ul></div>` : ""}
      ${i.intent ? `<div><b>Intent reading:</b> ${esc(i.intent.reading)} — ${esc(i.intent.rationale)}<ul class="plain">${(i.intent.signals || []).map((s) => `<li>${esc(s)}</li>`).join("")}</ul></div>` : ""}
      ${logClasses(i.correlation)}
    </div>
    <h4>Human checkpoint</h4>
    <div class="decision">
      <input id="rationale" placeholder="rationale (required)" style="flex:1;min-width:240px">
      <button class="primary" data-d="confirm">Confirm cause</button>
      <button class="warn" data-d="decline">Decline → review</button>
      <button class="ghost" id="btn-correct">Correct…</button>
    </div>
    <div id="correct-form" class="hide" style="margin-top:8px">
      <div class="row small">
        <input id="c-kind" placeholder="object_kind" value="${esc(c?.object_kind || "DestinationRule")}">
        <input id="c-name" placeholder="object_name" value="${esc(c?.object_name || "")}">
        <input id="c-field" placeholder="field" value="${esc(c?.field || "")}" size="40">
        <input id="c-prev" placeholder="previous" value="${esc(c?.previous_value || "")}" size="6">
        <input id="c-cur" placeholder="current" value="${esc(c?.current_value || "")}" size="6">
        <input id="c-chg" placeholder="commit sha / revision id" value="${esc(c?.change_event || "")}">
        <button class="primary" data-d="correct">Submit correction</button>
      </div>
    </div>
    <div id="decision-msg" class="small"></div>
  </section>

  <section class="card">
    <h3>Blast radius · internal vs user-visible</h3>
    <div class="small">scope: <b>${esc(br.scope)}</b> ${(br.notes || []).map((t) => `<div class="muted">${esc(t)}</div>`).join("")}</div>
    <div class="grid2">
      <div>
        <h4>Affected services (evidence chain only)</h4>
        <table><tr><th>service</th><th>role</th></tr>${(br.services || []).map((s) => `<tr><td>${esc(s.service)}</td><td class="small">${esc(s.role)}${s.owner ? " · " + esc(s.owner) : ""}</td></tr>`).join("")}</table>
        <h4>Routes (user-visible)</h4>
        <table><tr><th>route</th><th>failures</th><th>requests</th><th>error rate</th></tr>${(br.routes || []).map((r) => `<tr><td class="mono">${esc(r.route)}</td><td>${n(r.user_visible_errors)}</td><td>${n(r.user_visible_total)}</td><td>${pct(r.error_rate)}</td></tr>`).join("")}</table>
      </div>
      <div>
        <h4>Internal vs user-visible</h4>
        ${amplification(br.internal || {})}
        ${(br.excluded_traffic || []).length ? `<h4>Excluded traffic (still real, shown not hidden)</h4><table><tr><th>rule</th><th>removed</th><th>failing</th></tr>${br.excluded_traffic.map((e) => `<tr><td>${esc(e.rule)}</td><td>${n(e.removed)}</td><td>${pct(e.failure_rate, 1)}</td></tr>`).join("")}</table>` : ""}
        <div class="small muted" style="margin-top:6px">not affected: ${(br.not_affected || []).map((s) => esc(s.service)).join(", ")} — off the edge path</div>
      </div>
    </div>
  </section>

  <section class="card">
    <h3>Decision history (event store)</h3>
    <ul class="timeline">${i.history.map((h) => `<li class="${h.role === "platform" || h.role === "agent" ? "" : "human"}">
      <span class="et">${esc(h.event_type)}</span> <span class="small muted">${bst(h.timestamp)} · ${esc(h.actor)} (${esc(h.role)})</span>
      <div class="small">${esc(h.note)}</div>
      ${h.before != null || h.after != null ? `<div class="small muted mono">${esc(JSON.stringify(h.before))} → ${esc(JSON.stringify(h.after))}</div>` : ""}</li>`).join("")}</ul>
  </section>`;

  document.querySelectorAll(".ev").forEach((el) => (el.onclick = () => openEvidence(i.dataset_id, el.dataset.kind, el.dataset.id)));
  document.querySelectorAll(".decision button[data-d], #correct-form button[data-d]").forEach((b) => (b.onclick = () => decide(b.dataset.d)));
  $("#btn-correct").onclick = () => $("#correct-form").classList.toggle("hide");
}

function amplification(it) {
  const cnt = it.counters || {};
  return `<table>
    <tr><td>user requests / attempts</td><td>${n(it.user_requests)} / ${n(it.attempts)} (${n(it.retried_attempts)} retried)</td></tr>
    <tr><td>user-visible error rate</td><td><b>${pct(it.user_visible_error_rate)}</b> ← budget charged here</td></tr>
    <tr><td>internal error rate (Part I: failed attempts ÷ user requests)</td><td>${pct(it.internal_error_rate_part1)}</td></tr>
    <tr><td>failed-attempt rate (corrected §17: ÷ all attempts)</td><td>${pct(it.failed_attempt_rate)}</td></tr>
    <tr><td>amplification factor (internal ÷ user-visible)</td><td><b>${it.amplification_factor_part1 == null ? "n/a" : x(it.amplification_factor_part1, 2)}</b></td></tr>
    <tr><td>attempts per failed request</td><td>${it.attempts_per_failed_request == null ? "n/a" : n(it.attempts_per_failed_request)}</td></tr>
    <tr><td>load amplification (attempts ÷ requests)</td><td>${x(it.load_amplification, 2)}</td></tr>
    ${cnt.envoy_cluster_upstream_rq_total ? `<tr><td>source counters</td><td class="mono small">upstream_rq_total=${n(cnt.envoy_cluster_upstream_rq_total.value)} (${esc(cnt.envoy_cluster_upstream_rq_total.id)}), upstream_rq_retry=${n(cnt.envoy_cluster_upstream_rq_retry.value)} (${esc(cnt.envoy_cluster_upstream_rq_retry.id)}) → ${x(cnt.load_amplification_from_counters, 2)}</td></tr>` : ""}
  </table><div class="small muted">${esc(it.budget_charged_on || "")}</div>`;
}

function aiStatus(ai) {
  if (!ai) return "";
  const parts = Object.entries(ai).filter(([, m]) => m).map(([k, m]) => `${k}: ${m.fell_back ? `<span class="flag">${esc(m.adapter)} — ${esc(m.error)}</span>` : `<span class="good">${esc(m.adapter)}${m.model ? " (" + esc(m.model) + ")" : ""}</span>`}${(m.rejected || []).length ? ` <span class="flag">[${esc(m.rejected.join("; "))}]</span>` : ""}`);
  return `<div class="small muted">${parts.join(" · ")}</div>`;
}
function logClasses(cor) {
  if (!cor) return "";
  return `<div style="margin-top:6px"><b>Log lines → mesh failure mode</b><ul class="plain">${cor.log_classes.map((l) => `<li><span class="mono">${esc(l.log_id)}</span> → <b>${esc(l.mode)}</b>${l.flag ? " (" + esc(l.flag) + ")" : ""} · speaker ${esc(l.speaker)} — <span class="muted">${esc(l.rationale)}</span></li>`).join("")}</ul>
    ${cor.injections.length ? `<div class="flag">⚑ prompt injection flagged and ignored: ${cor.injections.map((f) => esc(f.record_kind + " " + f.record_id + ": “" + f.excerpt + "”")).join("; ")}</div>` : ""}
    ${cor.gaps.length ? `<div class="muted">join gaps: ${cor.gaps.map(esc).join("; ")}</div>` : ""}</div>`;
}
function detectionBars(det) {
  if (!det || !det.ticks) return "";
  const max = Math.max(1, ...det.ticks.map((t) => t.user_visible_burn || 0));
  return `<h4>Replay detection (user-visible burn as the replay clock advanced)</h4>
    <div class="bars">${det.ticks.map((t) => `<div class="${t.triggers.length ? "trig" : ""}" style="height:${Math.max(3, ((t.user_visible_burn || 0) / max) * 60)}px" title="${esc(t.triggers.join("; ") || "no trigger")}"><span>${t.user_visible_burn == null ? "—" : x(t.user_visible_burn, 0)}</span></div>`).join("")}</div>
    <div class="row small muted">${det.ticks.map((t) => `<span style="flex:1;text-align:center">+${t.offset_s}s</span>`).join("")}</div>
    <div class="small">first trigger at +${det.detected_at_offset}s: ${esc((det.reasons || []).join("; "))}</div>`;
}

async function decide(d) {
  const rationale = $("#rationale").value.trim();
  const body = { decision: d, ...who(), rationale };
  if (d === "correct") body.correction = { object_kind: $("#c-kind").value, object_name: $("#c-name").value, field: $("#c-field").value,
    previous_value: $("#c-prev").value, current_value: $("#c-cur").value, change_event: $("#c-chg").value };
  try {
    const r = await api(`/incidents/${selected}/attribution`, { method: "POST", body: JSON.stringify(body) });
    renderDetail(r); refreshList();
  } catch (e) { $("#decision-msg").innerHTML = `<span class="bad">${esc(errText(e))}</span>`; }
}

async function openEvidence(ds, kind, id) {
  $("#modal-title").textContent = `${kind} ${id} · dataset ${ds}`;
  try {
    const rec = await api(`/observations/${encodeURIComponent(ds)}/${encodeURIComponent(kind)}/${encodeURIComponent(id)}`);
    $("#modal-body").innerHTML = `<div class="small muted">GET /observations/${esc(ds)}/${esc(kind)}/${esc(id)} — the stored record, verbatim (untrusted text is data)</div><pre>${esc(JSON.stringify(rec, null, 2))}</pre>`;
  } catch (e) { $("#modal-body").innerHTML = `<span class="bad">${esc(errText(e))}</span>`; }
  $("#modal").classList.remove("hidden");
}

// ------------------------------------------------------------------ actions
$("#btn-replay").onclick = async () => {
  $("#replay-msg").textContent = "loading and replaying…";
  try {
    const r = await api("/replays", { method: "POST", body: JSON.stringify({ scenario: $("#scenario").value, reading: $("#reading").value, ...who() }) });
    showReplay(r);
  } catch (e) { $("#replay-msg").innerHTML = `<span class="bad">${esc(errText(e))}</span>`; }
};
$("#btn-load").onclick = async () => {
  try {
    const r = await api("/datasets", { method: "POST", body: JSON.stringify({ scenario: $("#scenario").value, reading: $("#reading").value }) });
    $("#replay-msg").innerHTML = `Loaded <span class="mono">${esc(r.dataset_id)}</span> — ${esc(r.note)}`;
    refreshSide();
  } catch (e) { $("#replay-msg").innerHTML = `<span class="bad">${esc(errText(e))}</span>`; }
};
$("#btn-objective").onclick = async () => {
  $("#cfg-msg").textContent = "recomputing from stored data…";
  try {
    const r = await api("/slo/objective", { method: "PUT", body: JSON.stringify({ service: "payments-api", objective: Number($("#objective").value), ...who() }) });
    $("#cfg-msg").innerHTML = `<span class="good">objective ${pct(r.objective, 3)}; ${r.recomputed} incident(s) recomputed, no re-ingest</span>`;
    refreshAll(); if (selected) select(selected);
  } catch (e) { $("#cfg-msg").innerHTML = `<span class="bad">${esc(errText(e))}</span>`; }
};
$("#btn-reload").onclick = async () => {
  try {
    const r = await api("/slo/reload", { method: "POST" });
    $("#cfg-msg").innerHTML = `<span class="good">config reloaded; ${r.recomputed.length} incident(s) recomputed</span>`;
    refreshAll(); if (selected) select(selected);
  } catch (e) { $("#cfg-msg").innerHTML = `<span class="bad">${esc(errText(e))}</span>`; }
};
$("#f-sev").onchange = $("#f-status").onchange = refreshList;
$("#modal-close").onclick = () => $("#modal").classList.add("hidden");
$("#modal").onclick = (e) => { if (e.target.id === "modal") $("#modal").classList.add("hidden"); };

function refreshAll() { refreshList().catch(() => {}); refreshSide().catch(() => {}); refreshReady(); }
setInterval(() => { $("#clock").textContent = bst(new Date().toISOString()); }, 1000);
setInterval(refreshAll, 5000);
loadScenarios().then(() => { refreshAll(); if (location.hash.length > 1) select(decodeURIComponent(location.hash.slice(1))); });
window.addEventListener("hashchange", () => location.hash.length > 1 && select(decodeURIComponent(location.hash.slice(1))));
