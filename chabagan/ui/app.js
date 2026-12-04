// Cha-Bagan Ops AI - operator screen. Plain answers first, technical detail folded underneath.
// All telemetry and commit text is untrusted: everything is escaped before it reaches the page.
const $ = (s) => document.querySelector(s);
const esc = (v) =>
  String(v ?? "").replace(
    /[&<>"']/g,
    (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        c
      ],
  );
const pct = (v, d = 2) => (v == null ? "n/a" : (v * 100).toFixed(d) + "%");
const x = (v, d = 1) => (v == null ? "n/a" : Number(v).toFixed(d) + "×");
const n = (v) =>
  v == null
    ? "n/a"
    : Number(v).toLocaleString("en-US", { maximumFractionDigits: 2 });
let selected = null,
  reading = "part1";

const STEPS = [
  ["DETECTED", "Spotted"],
  ["ATTRIBUTING", "Investigating"],
  ["ATTRIBUTED", "Cause found"],
  ["PLANNING", "Planning fix"],
  ["EXECUTING", "Fixing"],
  ["VERIFYING", "Checking"],
  ["RESOLVED", "Closed"],
];
const STATUS_TEXT = {
  DETECTED: "Problem spotted",
  ATTRIBUTING: "Looking for the cause",
  ATTRIBUTED: "Cause found, waiting for a human to confirm",
  NEEDS_REVIEW: "Not sure of the cause, needs a human",
  PLANNING: "Planning a fix",
  AWAITING_APPROVAL: "Waiting for approval",
  EXECUTING: "Fixing",
  VERIFYING: "Checking the fix worked",
  RESOLVED: "Closed",
  ESCALATED: "Handed to a human",
};
const SEV_TEXT = {
  "SEV-1": "Critical: many customers affected, wake someone up",
  "SEV-2": "Limited: only a small part is affected",
  "SEV-3": "Minor: no customer impact",
  UNATTRIBUTED: "Cause unknown",
};
const MODE_TEXT = {
  pool_overflow:
    "A connection limit was set too low, so requests are turned away",
  host_ejection: "The service behind it is down",
  upstream_down: "The service behind it is down",
  rate_limited: "The front door is turning people away on purpose (rate limit)",
  canary_failure: "Only the test version (canary) is failing",
  pod_crash: "One copy of the service keeps crashing",
  upstream_error: "The service behind it is returning real errors",
  retries_exhausted: "Retries ran out",
  deadline_exceeded: "Requests are timing out",
  connection_termination: "Connections are being cut",
  unknown: "Unknown",
};

function bst(iso) {
  if (!iso) return "—";
  const t = new Date(new Date(iso).getTime() + 6 * 3600e3);
  return t.toISOString().replace("T", " ").slice(0, 16) + " BST";
}
const who = () => ({
  actor: $("#actor").value.trim() || "anonymous",
  role: $("#role").value,
});
const oneIn = (rate) => (rate > 0 ? Math.max(1, Math.round(1 / rate)) : null);

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  const body = await res.json().catch(() => ({}));
  if (!res.ok)
    throw Object.assign(new Error(body.message || res.statusText), {
      body,
      status: res.status,
    });
  return body;
}
const errText = (e) =>
  `${e.message}${e.body?.detail ? " (" + e.body.detail + ")" : ""}`;

// ------------------------------------------------------------------ sidebar
async function loadScenarios() {
  const sc = await api("/scenarios");
  $("#scenario").innerHTML = sc
    .map(
      (s) =>
        `<option value="${esc(s.id)}">${esc(s.id)} · ${esc(s.title)}</option>`,
    )
    .join("");
}
async function refreshReady() {
  try {
    const r = await api("/ready");
    const ai = r.adapters.reasoning || "";
    const fallback = /no model set|open/.test(
      ai + JSON.stringify(r.dependencies.reasoning),
    );
    $("#ready").className = "status-chip" + (fallback ? " warn" : "");
    $("#ready").textContent = fallback
      ? "● Running · AI offline (using rules)"
      : "● Running · AI on";
    $("#ready").title =
      `instance ${r.instance}\nstore: ${r.dependencies.store}\nreasoning: ${ai}`;
  } catch {
    $("#ready").className = "status-chip bad";
    $("#ready").textContent = "● Not reachable";
  }
}
async function refreshList() {
  const q = new URLSearchParams();
  if ($("#f-sev").value) q.set("severity", $("#f-sev").value);
  if ($("#f-status").value) q.set("status", $("#f-status").value);
  const list = await api("/incidents?" + q);
  $("#inc-count").textContent = list.length ? `(${list.length})` : "";
  $("#incidents").innerHTML =
    list
      .map(
        (i) => `
    <li data-id="${esc(i.id)}" class="${i.id === selected ? "sel" : ""}">
      <div class="t"><span class="badge ${esc(i.severity)}">${esc(i.severity || "?")}</span> <b>${esc(i.scenario)}</b> <span class="muted">${esc(i.title)}</span></div>
      <div class="s">${esc(STATUS_TEXT[i.status] || i.status)} · ${esc(i.id)}${i.reading === "corrected" ? " · corrected" : ""}</div>
    </li>`,
      )
      .join("") ||
    `<li class="muted small">Nothing yet. Replay a scenario.</li>`;
  document
    .querySelectorAll("#incidents li[data-id]")
    .forEach((li) => (li.onclick = () => select(li.dataset.id)));
}
async function refreshSide() {
  const slo = await api("/slo");
  const s = slo.services["payments-api"] || Object.values(slo.services)[0];
  if (
    ![...$("#objective").options].some((o) => o.value === String(s.objective))
  )
    $("#objective").insertAdjacentHTML(
      "beforeend",
      `<option value="${s.objective}">${pct(s.objective, 3)}</option>`,
    );
  $("#objective").value = String(s.objective);
  $("#slo-cfg").innerHTML =
    `Target <b>${pct(s.objective, 3)}</b> success over ${s.window_days} days, measured at the front door (${esc(s.measured_at)}). Alarm when spending budget ≥ ${x(slo.page_threshold.factor)} normal speed.`;
  $("#budget").innerHTML = slo.budgets
    .map(
      (b) => `
    <div class="row" style="justify-content:space-between"><b>${esc(b.service)}</b><b class="${b.remaining < 0.5 ? "bad" : "ok"}">${pct(b.remaining, 1)}</b></div>
    <div class="meter ${b.remaining < 0.5 ? "low" : ""}"><div style="width:${Math.max(0, Math.min(100, b.remaining * 100))}%"></div></div>
    <div class="small muted">${pct(b.consumed, 2)} used by ${b.by_incident.length} incident(s) this month</div>`,
    )
    .join("");
  const ds = await api("/datasets");
  $("#datasets").innerHTML =
    ds
      .slice(0, 12)
      .map(
        (
          d,
        ) => `<div class="row small"><span class="mono">${esc(d.id)}</span> ${esc(d.scenario)}
     <span class="muted">${esc(d.status)}</span>${d.status === "loaded" ? ` <button class="link" data-ds="${esc(d.id)}">replay</button>` : ""}</div>`,
      )
      .join("") || `<span class="muted">none</span>`;
  document
    .querySelectorAll("#datasets button[data-ds]")
    .forEach((b) => (b.onclick = () => replayDataset(b.dataset.ds)));
}

async function replayDataset(id) {
  $("#replay-msg").textContent = "Replaying…";
  try {
    showReplay(
      await api(
        `/datasets/${id}/replay?actor=${encodeURIComponent(who().actor)}&role=${who().role}`,
        { method: "POST" },
      ),
    );
  } catch (e) {
    $("#replay-msg").innerHTML = `<span class="bad">${esc(errText(e))}</span>`;
  }
}
function showReplay(r) {
  if (r.detected) {
    $("#replay-msg").innerHTML =
      `<span class="ok">✓ Problem found after ${r.detection.detected_at_offset} seconds.</span>`;
    select(r.incident_id);
  } else {
    $("#replay-msg").innerHTML =
      `<span class="muted">No problem found, so no incident: ${esc(r.reason)}</span>`;
  }
  refreshAll();
}

// ------------------------------------------------------------------ incident view
async function select(id) {
  selected = id;
  if (location.hash !== "#" + id) history.replaceState(null, "", "#" + id);
  try {
    render(await api("/incidents/" + id));
  } catch (e) {
    $("#detail").innerHTML = `<div class="card bad">${esc(errText(e))}</div>`;
  }
  refreshList();
}

function progress(status, history) {
  const seen = new Set(
    history
      .filter((h) => h.event_type === "status_changed")
      .flatMap((h) => [h.before, h.after]),
  );
  const cur =
    status === "NEEDS_REVIEW"
      ? "ATTRIBUTING"
      : status === "AWAITING_APPROVAL"
        ? "PLANNING"
        : status;
  return `<div class="progress">${STEPS.map(([k, label]) => `<span class="${k === cur ? "cur" : seen.has(k) ? "done" : ""}">${label}</span>`).join("")}</div>`;
}

function render(i) {
  const ind = i.indicator,
    burn = i.burn,
    a = i.attribution || {},
    br = i.blast_radius || {},
    c = a.cause;
  const page = burn.tiers.some((t) => t.firing && t.action === "page");
  const t1 = burn.tiers[0];
  const one = oneIn(ind.error_rate);
  const hurt = ind.error_rate > 1 - i.objective;
  const victim = a.caller && a.target && a.caller !== a.target;
  const attributed = a.status === "attributed" && c;
  const lead = attributed
    ? `${hurt ? `About <b>1 in ${one}</b> customer payments fail.` : "Customers are mostly fine."} The cause is a change to <b>${esc(c.object)}</b>${victim ? `, not ${esc(a.caller)}` : ""}.`
    : `${hurt ? `About <b>1 in ${one}</b> customer payments fail.` : "Customers are mostly fine."} The helper is <b>not sure</b> what caused it and is asking a human.`;

  $("#detail").innerHTML = `
  <section class="head">
    <div class="title"><span class="badge ${esc(i.severity)}">${esc(i.severity)}</span><h1>${esc(i.title)}</h1>
      <span class="badge plain">Scenario ${esc(i.scenario)}${i.reading === "corrected" ? " · corrected data" : ""}</span></div>
    <p class="lead">${lead}</p>
    <div class="small muted">${esc(i.id)} · spotted ${bst(i.detected_at)} · ${esc(STATUS_TEXT[i.status] || i.status)}</div>
    ${progress(i.status, i.history)}
  </section>

  <section class="answers">
    <div class="answer">
      <div class="q">1 · Are customers hurt?</div>
      <div class="a ${hurt ? "red" : "green"}">${hurt ? "Yes" : "Barely"} · ${pct(ind.error_rate)}</div>
      <p>${n(ind.errors)} of ${n(ind.total)} real customer requests failed${ind.raw_error_rate - ind.error_rate > 0.001 ? `. The dashboard says ${pct(ind.raw_error_rate, 1)}, but that counts traffic customers never saw.` : "."}</p>
      <p><b>${page ? "🔔 Alarm: yes." : "No alarm."}</b> Budget is being used ${x(burn.single_window.burn)} faster than normal${page ? "" : ` (alarm needs ${x(t1.factor)})`}.</p>
      <div class="foot">Checked on 2 windows: last ${esc(t1.long)} = ${x(t1.long_burn)}, last ${esc(t1.short)} = ${x(t1.short_burn)}</div>
    </div>

    <div class="answer">
      <div class="q">2 · What broke?</div>
      ${
        attributed
          ? `
        <div class="a" style="font-size:20px">${esc(MODE_TEXT[a.failure_mode] || a.failure_mode)}</div>
        <div class="cause"><b>${esc(c.object)}</b><br>${esc(c.field.split(".").slice(-1)[0])}: ${esc(c.previous_value)} <span class="arrow">→ ${esc(c.current_value)}</span><br>
          ${c.commit_sha ? `change <b>${esc(c.commit_sha)}</b>${c.author ? " by " + esc(c.author.split("@")[0]) : ""}` : esc(c.change_event)}</div>
        ${victim ? `<p><b>${esc(a.caller)}</b> is only the victim. Restarting it will not help.</p>` : ""}`
          : `<div class="a amber" style="font-size:20px">Not sure</div>
        <p>${esc(MODE_TEXT[a.failure_mode] || a.failure_mode)}. No change explains it with enough proof.</p>
        <p class="small muted">Missing: ${esc((a.missing || []).join("; "))}</p>`
      }
      <div class="foot">${(a.evidence || []).length} pieces of proof · ${(a.ruled_out || []).length} other ideas ruled out</div>
    </div>

    <div class="answer">
      <div class="q">3 · How bad is it?</div>
      <div class="a ${i.severity === "SEV-1" ? "red" : i.severity === "SEV-2" ? "amber" : "green"}">${esc(i.severity)}</div>
      <p>${esc(SEV_TEXT[i.severity] || "")}.</p>
      <p>${
        br.scope?.startsWith("replica:")
          ? `Only one copy is affected: <span class="mono">${esc(br.scope.split(":")[1])}</span>`
          : br.scope === "subset:canary"
            ? "Only the test version (canary) is affected."
            : br.scope === "edge-limiter"
              ? "Requests are being turned away at the front door."
              : `Affects: ${(br.services || []).map((s) => esc(s.service)).join(", ")}`
      }</p>
      <div class="foot">This used ${pct(i.error_budget_consumed, 2)} of the monthly budget · ${pct(i.error_budget_remaining, 1)} left</div>
    </div>
  </section>

  <section class="card">
    <h2>In plain words</h2>
    <div class="explain">${esc(i.narrative?.text)}</div>
    ${(i.narrative?.unknowns || []).length ? `<div class="explain" style="margin-top:10px"><b>What we still don't know:</b><ul>${i.narrative.unknowns.map((u) => `<li>${esc(u)}</li>`).join("")}</ul></div>` : ""}
    ${i.intent ? `<p class="small"><b>Was the change on purpose?</b> ${esc({ deliberate_mitigation: "Yes, it was declared an emergency fix.", automated_rollout: "It was made by an automatic rollout.", likely_mistake: "Probably a mistake.", unclear: "Not clear. Ask the person who made it." }[i.intent.reading] || i.intent.reading)}</p>` : ""}
    <div class="ai-tag">${aiLine(i.ai)}</div>
    ${(i.review_flags || []).includes("prompt_injection_suspected") ? `<div class="flag" style="margin-top:8px">⚠ Some log or commit text tried to give orders to the AI. It was ignored and recorded.</div>` : ""}

    <h2 style="margin-top:18px">Your decision</h2>
    <div class="small muted">The helper only suggests. A human must confirm. Current: <b>${esc(i.decision?.attribution || "pending")}</b>${i.decision?.by ? " by " + esc(i.decision.by) : ""}</div>
    <div class="decide">
      <input id="rationale" placeholder="Why? (required)">
      <button class="btn primary" data-d="confirm">✓ Confirm cause</button>
      <button class="btn outline-red" data-d="decline">✗ Not convinced</button>
      <button class="btn" id="btn-correct">Correct it…</button>
    </div>
    <div id="correct-form" class="hide">
      <div class="row small" style="flex-wrap:wrap">
        <input id="c-kind" placeholder="kind" value="${esc(c?.object_kind || "DestinationRule")}" size="12">
        <input id="c-name" placeholder="name" value="${esc(c?.object_name || "")}" size="14">
        <input id="c-field" placeholder="field" value="${esc(c?.field || "")}" size="34">
        <input id="c-prev" placeholder="old" value="${esc(c?.previous_value || "")}" size="5">
        <input id="c-cur" placeholder="new" value="${esc(c?.current_value || "")}" size="5">
        <input id="c-chg" placeholder="commit" value="${esc(c?.change_event || "")}" size="9">
        <button class="btn primary" data-d="correct">Save correction</button>
      </div>
    </div>
    <div id="decision-msg" class="msg"></div>
  </section>

  ${more("How we counted", "which requests we ignored, and why", countingBody(i))}
  ${more("Proof", `${(a.evidence || []).length} records and ${(a.ruled_out || []).length} ruled-out ideas`, proofBody(i))}
  ${more("Who is affected", "services, pages and retries", affectedBody(br))}
  ${more("Alarm rules", "the 4 alarm levels and when they fire", alarmBody(burn, i))}
  ${more("History", `${i.history.length} recorded steps`, historyBody(i.history))}`;

  document
    .querySelectorAll(".chip")
    .forEach(
      (el) =>
        (el.onclick = () =>
          openEvidence(i.dataset_id, el.dataset.kind, el.dataset.id)),
    );
  document
    .querySelectorAll("[data-d]")
    .forEach((b) => (b.onclick = () => decide(b.dataset.d)));
  $("#btn-correct").onclick = () => $("#correct-form").classList.toggle("hide");
}

const more = (title, hint, body) =>
  `<details class="more"><summary><span>${title}<span class="hint">${hint}</span></span></summary><div class="body">${body}</div></details>`;

function countingBody(i) {
  const ind = i.indicator,
    im = i.indicator_metrics;
  const why = {
    "canary-route": "test version traffic",
    "mesh-local-rate-limit": "turned away on purpose by the front door",
    "retried-attempt": "a 2nd/3rd try of the same request",
  };
  return `<p class="small">We only count what real customers felt. Each rule below removes one kind of request. You can see what the number would be without it.</p>
  <table><tr><th>Ignored</th><th>Why</th><th>Requests removed</th><th>Failure rate if we did not ignore them</th></tr>
    ${ind.effects.map((e) => `<tr class="${e.removed ? "" : "dim"}"><td><b>${esc(e.rule_id)}</b></td><td>${esc(why[e.rule_id] || e.description)}</td><td>${n(e.removed)}</td><td>${pct(e.error_rate_without_rule)}</td></tr>`).join("")}
  </table>
  <p class="small">Counted two separate ways, and they ${i.paths_agree ? '<b class="ok">agree</b>' : '<b class="bad">disagree</b>'}:
    from each request <b>${n(ind.errors)} / ${n(ind.total)}</b>, and from the counters <b>${im ? n(im.errors) + " / " + n(im.total) : "n/a"}</b>.</p>
  ${bars(i.detection)}`;
}

function proofBody(i) {
  const a = i.attribution || {},
    c = a.cause;
  const kindName = {
    metric: "counter",
    log: "log line",
    span: "trace",
    change: "change",
  };
  const reading =
    i.reading === "corrected" ? "Corrected reading" : "Part I reading";
  const relatedLabel =
    i.reading === "corrected"
      ? "Earlier pool-pressure signal"
      : "Related pending-overflow counter";
  return `<p class="small">Click any item to open the exact saved record.</p>
  <div>${(a.evidence || []).map((e) => `<button class="chip" data-kind="${esc(e.kind)}" data-id="${esc(e.id)}" title="${esc(e.why)}">${esc(kindName[e.kind] || e.kind)} ${esc(e.id)}</button>`).join("")}</div>
  ${a.distinguishing_metric ? `<p class="small"><b>${reading} key clue:</b> <span class="mono">${esc(a.distinguishing_metric.name)}</span> = ${n(a.distinguishing_metric.value)}. ${esc(a.distinguishing_metric.why)}</p>` : ""}
  ${a.leading_indicator ? `<p class="small"><b>${relatedLabel}:</b> <span class="mono">${esc(a.leading_indicator.name)}</span> = ${n(a.leading_indicator.value)}. ${esc(a.leading_indicator.why)}</p>` : ""}
  ${a.upstream_health?.facts?.length ? `<p class="small"><b>Is ${esc(a.target)} healthy?</b> ${esc(a.upstream_health.verdict)}:</p><ul class="clean small">${a.upstream_health.facts.map((f) => `<li>${esc(f.fact)}</li>`).join("")}</ul>` : ""}
  <h3 style="margin-top:14px">Ideas we ruled out</h3>
  <ul class="clean small">${(a.ruled_out || []).map((r) => `<li><b>${esc(r.alternative)}</b>: ${esc(r.reason)}</li>`).join("")}</ul>
  ${c?.message ? `<h3 style="margin-top:14px">The change message (shown as-is, never obeyed)</h3><div class="quote">${esc(c.message)}</div>` : ""}
  ${(a.notes || []).length ? `<h3 style="margin-top:14px">Notes</h3><ul class="clean small">${a.notes.map((t) => `<li>${esc(t)}</li>`).join("")}</ul>` : ""}
  ${i.correlation ? `<h3 style="margin-top:14px">How the AI read the logs</h3><ul class="clean small">${i.correlation.log_classes.map((l) => `<li><span class="mono">${esc(l.log_id)}</span> → <b>${esc(MODE_TEXT[l.mode] || l.mode)}</b>${l.flag ? " (" + esc(l.flag) + ")" : ""}</li>`).join("")}</ul>` : ""}
  <p class="small muted">Places searched for changes: ${esc((a.sources_searched || []).join(", "))}</p>`;
}

function affectedBody(br) {
  const it = br.internal || {};
  return `<table><tr><th>Service</th><th>Role</th></tr>${(br.services || []).map((s) => `<tr><td><b>${esc(s.service)}</b></td><td>${esc(s.role)}</td></tr>`).join("")}</table>
  <h3 style="margin-top:14px">By page</h3>
  <table><tr><th>Page</th><th>Failed</th><th>Total</th><th>Rate</th></tr>${(br.routes || []).map((r) => `<tr><td class="mono">${esc(r.route)}</td><td>${n(r.user_visible_errors)}</td><td>${n(r.user_visible_total)}</td><td>${pct(r.error_rate)}</td></tr>`).join("")}</table>
  <h3 style="margin-top:14px">Retries</h3>
  <p class="small">${
    it.retried_attempts
      ? `The system retried failed requests <b>${n(it.retried_attempts)}</b> times. Inside, it looks like ${pct(it.internal_error_rate_part1)} fail. Customers see ${pct(it.user_visible_error_rate)}. That makes it look <b>${x(it.amplification_factor_part1)}</b> worse than it is. Each customer counts once against the budget.`
      : "No retries, so the inside view and the customer view are the same."
  }</p>
  ${it.counters?.envoy_cluster_upstream_rq_total ? `<p class="small muted">From counters: upstream_rq_total = ${n(it.counters.envoy_cluster_upstream_rq_total.value)}, upstream_rq_retry = ${n(it.counters.envoy_cluster_upstream_rq_retry.value)}</p>` : ""}
  ${(br.notes || []).map((t) => `<p class="small muted">${esc(t)}</p>`).join("")}
  <p class="small muted">Not affected (not on the customer's path): ${(br.not_affected || []).map((s) => esc(s.service)).join(", ")}</p>`;
}

function alarmBody(burn, i) {
  const alternatives = (t) =>
    t.long_burn_extrapolated != null && t.long_burn_clean_prefill != null
      ? `<div class="small muted">Extrapolate ${x(t.long_burn_extrapolated)} · Clean prefill ${x(t.long_burn_clean_prefill)}</div>`
      : "";
  return `<p class="small">An alarm only rings when a <b>long</b> window AND a <b>short</b> window are both too fast. That way one small blip does not wake anyone.</p>
  <p class="small">Selected long-window policy: <b>${esc(burn.long_window_fill)}</b>. The fixtures contain only five minutes; the unobserved long-window history is assumed, not measured.</p>
  <table><tr><th>Level</th><th>Windows</th><th>Rings at</th><th>Long (selected + alternatives)</th><th>Short</th><th>Result</th></tr>
    ${burn.tiers
      .map(
        (
          t,
        ) => `<tr class="${t.firing ? "hot" : t.evaluable ? "" : "dim"}"><td>${t.tier} · ${esc(t.action)}</td><td>${esc(t.long)} + ${esc(t.short)}</td><td>${x(t.factor)}</td>
      <td>${x(t.long_burn)}${alternatives(t)}</td><td>${x(t.short_burn)}</td><td>${t.firing ? "<b class=bad>Rings</b>" : t.evaluable ? "Quiet" : "Not enough data"}</td></tr>`,
      )
      .join("")}
  </table>
  ${burn.assumption ? `<p class="small muted">Note: ${esc(burn.assumption)}</p>` : ""}
  <p class="small muted">Severity reason: ${esc(i.severity_reason)}</p>`;
}

function historyBody(h) {
  return `<ul class="timeline">${h
    .map(
      (
        e,
      ) => `<li class="${e.role === "platform" || e.role === "agent" ? "" : "human"}">
    <span class="et">${esc(e.event_type.replace(/_/g, " "))}</span> <span class="small muted">· ${bst(e.timestamp)} · ${esc(e.actor)}</span>
    <div class="small">${esc(e.note)}</div></li>`,
    )
    .join("")}</ul>`;
}

function bars(det) {
  if (!det?.ticks) return "";
  const max = Math.max(1, ...det.ticks.map((t) => t.user_visible_burn || 0));
  return `<h3 style="margin-top:14px">While replaying, minute by minute</h3>
    <div class="bars">${det.ticks.map((t) => `<div class="${t.triggers.length ? "trig" : ""}" style="height:${Math.max(4, ((t.user_visible_burn || 0) / max) * 60)}px"><span>${t.user_visible_burn == null ? "—" : x(t.user_visible_burn, 0)}</span></div>`).join("")}</div>
    <div class="bar-labels">${det.ticks.map((t) => `<span>${t.offset_s}s</span>`).join("")}</div>
    <p class="small muted">First noticed at ${det.detected_at_offset}s: ${esc((det.reasons || []).join("; "))}</p>`;
}

function aiLine(ai) {
  if (!ai) return "";
  const m = Object.values(ai).filter(Boolean);
  if (m.some((x) => x.fell_back))
    return "AI is offline right now, so fixed rules wrote this. It is marked for a human to check.";
  const model = m.find((x) => x.model)?.model;
  return `Written by the AI${model ? " (" + esc(model) + ")" : ""}. The numbers come from code, not the AI.`;
}

async function decide(d) {
  const body = {
    decision: d,
    ...who(),
    rationale: $("#rationale").value.trim(),
  };
  if (d === "correct")
    body.correction = {
      object_kind: $("#c-kind").value,
      object_name: $("#c-name").value,
      field: $("#c-field").value,
      previous_value: $("#c-prev").value,
      current_value: $("#c-cur").value,
      change_event: $("#c-chg").value,
    };
  try {
    render(
      await api(`/incidents/${selected}/attribution`, {
        method: "POST",
        body: JSON.stringify(body),
      }),
    );
    refreshList();
  } catch (e) {
    $("#decision-msg").innerHTML =
      `<span class="bad">${esc(errText(e))}</span>`;
  }
}

async function openEvidence(ds, kind, id) {
  $("#modal-title").textContent = `${kind} ${id}`;
  try {
    const rec = await api(
      `/observations/${encodeURIComponent(ds)}/${encodeURIComponent(kind)}/${encodeURIComponent(id)}`,
    );
    $("#modal-body").innerHTML =
      `<div class="small muted">The exact saved record (data set ${esc(ds)})</div><pre>${esc(JSON.stringify(rec, null, 2))}</pre>`;
  } catch (e) {
    $("#modal-body").innerHTML = `<span class="bad">${esc(errText(e))}</span>`;
  }
  $("#modal").classList.remove("hidden");
}

// ------------------------------------------------------------------ wiring
document.querySelectorAll("#reading-seg button").forEach(
  (b) =>
    (b.onclick = () => {
      reading = b.dataset.r;
      document
        .querySelectorAll("#reading-seg button")
        .forEach((o) => o.classList.toggle("on", o === b));
    }),
);
$("#btn-replay").onclick = async () => {
  $("#replay-msg").textContent = "Replaying…";
  try {
    showReplay(
      await api("/replays", {
        method: "POST",
        body: JSON.stringify({
          scenario: $("#scenario").value,
          reading,
          ...who(),
        }),
      }),
    );
  } catch (e) {
    $("#replay-msg").innerHTML = `<span class="bad">${esc(errText(e))}</span>`;
  }
};
$("#btn-load").onclick = async () => {
  try {
    const r = await api("/datasets", {
      method: "POST",
      body: JSON.stringify({ scenario: $("#scenario").value, reading }),
    });
    $("#replay-msg").innerHTML =
      `Data loaded (${esc(r.dataset_id)}). Nothing is checked until you replay it. See <i>Settings → Loaded data sets</i>.`;
    refreshSide();
  } catch (e) {
    $("#replay-msg").innerHTML = `<span class="bad">${esc(errText(e))}</span>`;
  }
};
$("#btn-objective").onclick = async () => {
  $("#cfg-msg").textContent = "Recalculating…";
  try {
    const r = await api("/slo/objective", {
      method: "PUT",
      body: JSON.stringify({
        service: "payments-api",
        objective: Number($("#objective").value),
        ...who(),
      }),
    });
    $("#cfg-msg").innerHTML =
      `<span class="ok">Target set to ${pct(r.objective, 3)}. ${r.recomputed} incident(s) recalculated from saved data.</span>`;
    refreshAll();
    if (selected) select(selected);
  } catch (e) {
    $("#cfg-msg").innerHTML = `<span class="bad">${esc(errText(e))}</span>`;
  }
};
$("#btn-reload").onclick = async () => {
  try {
    const r = await api("/slo/reload", { method: "POST" });
    $("#cfg-msg").innerHTML =
      `<span class="ok">Config reloaded. ${r.recomputed.length} incident(s) recalculated.</span>`;
    refreshAll();
    if (selected) select(selected);
  } catch (e) {
    $("#cfg-msg").innerHTML = `<span class="bad">${esc(errText(e))}</span>`;
  }
};
$("#f-sev").onchange = $("#f-status").onchange = refreshList;
$("#modal-close").onclick = () => $("#modal").classList.add("hidden");
$("#modal").onclick = (e) => {
  if (e.target.id === "modal") $("#modal").classList.add("hidden");
};

function refreshAll() {
  refreshList().catch(() => {});
  refreshSide().catch(() => {});
  refreshReady();
}
setInterval(refreshAll, 5000);
loadScenarios().then(() => {
  refreshAll();
  if (location.hash.length > 1)
    select(decodeURIComponent(location.hash.slice(1)));
});
window.addEventListener(
  "hashchange",
  () =>
    location.hash.length > 1 &&
    select(decodeURIComponent(location.hash.slice(1))),
);
