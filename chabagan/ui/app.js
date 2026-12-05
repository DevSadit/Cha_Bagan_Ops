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
let activeReplay = null;

const STEPS = [
  ["DETECTED", "Spotted"],
  ["ATTRIBUTING", "Investigating"],
  ["ATTRIBUTED", "Cause found"],
  ["PLANNING", "Planning fix"],
  ["AWAITING_APPROVAL", "Approval"],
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
  if (activeReplay?.datasetId && !activeReplay.incidentId) {
    const detected = list.find(i => i.dataset_id === activeReplay.datasetId);
    if (detected) {
      activeReplay.incidentId = detected.id;
      select(detected.id);
    }
  }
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
    .forEach((b) => {
      b.disabled = !!activeReplay;
      b.onclick = () => replayDataset(b.dataset.ds);
    });
}

async function replayDataset(id) {
  return startReplay(id);
}

async function waitJob(job, progress = () => {}) {
  while (job.state === 'queued' || job.state === 'running') {
    progress(job);
    await new Promise(resolve => setTimeout(resolve, 1500));
    job = await api('/jobs/' + job.id);
  }
  if (job.state === 'failed') throw Object.assign(new Error(job.error?.message || 'Background job failed'), {body: job.error});
  return job.result;
}
async function startReplay(datasetId = null, saved = null) {
  if (activeReplay) return;
  activeReplay = saved || { datasetId, started: Date.now(), incidentId: null };
  $('#f-sev').value = ''; $('#f-status').value = '';
  $('#btn-replay').disabled = $('#btn-load').disabled = true;
  try {
    const job = saved ? await api('/jobs/' + saved.jobId) : await api(datasetId ? `/datasets/${datasetId}/jobs/replay` : '/jobs/replay', {
      method: 'POST', body: JSON.stringify(datasetId ? who() : {scenario: $('#scenario').value, reading, ...who()})});
    activeReplay.datasetId = job.entity_id; activeReplay.jobId = job.id;
    sessionStorage.setItem('replayJob', JSON.stringify(activeReplay));
    showReplay(await waitJob(job, j => {
      const seconds = Math.floor((Date.now()-activeReplay.started)/1000);
      $('#replay-msg').textContent = `${j.state === 'queued' ? 'Queued for worker' : activeReplay.incidentId ? activeReplay.incidentId + ': investigating' : 'Checking data'} (${seconds}s). You can refresh this page; work continues.`;
    }));
  } catch (e) {
    $('#replay-msg').innerHTML = `<span class="bad">${esc(errText(e))}</span>`;
  } finally {
    sessionStorage.removeItem('replayJob'); activeReplay = null;
    $('#btn-replay').disabled = $('#btn-load').disabled = false;
    refreshAll();
  }
}
function showReplay(r) {
  if (r.detected) {
    $("#replay-msg").innerHTML =
      `<span class="ok">✓ ${esc(r.incident_id)} ready. Problem detected at ${r.detection.detected_at_offset}s in the replayed data.</span>`;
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
      : status === "ESCALATED"
        ? ""
        : status;
  return `<div class="progress">${STEPS.map(([k, label]) => `<span class="${k === cur ? "cur" : seen.has(k) ? "done" : ""}">${label}</span>`).join("")}</div>`;
}

let lastRender = null;
function render(i) {
  const open = [...document.querySelectorAll("#detail details[data-k]")]
    .filter((d) => d.open)
    .map((d) => d.dataset.k);
  const sameIncident = lastRender === i.id;
  lastRender = i.id;
  renderInner(i);
  if (sameIncident)
    open.forEach((k) => {
      const d = document.querySelector(`#detail details[data-k="${k}"]`);
      if (d) d.open = true;
    });
}

function renderInner(i) {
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
  const investigating = !!i.analysis_pending;
  const lead = investigating
    ? `A problem has been detected. AI is investigating the cause. This page updates automatically.`
    : attributed
    ? `${hurt ? `About <b>1 in ${one}</b> customer payments fail.` : "Customers are mostly fine."} The cause is a change to <b>${esc(c.object)}</b>${victim ? `, not ${esc(a.caller)}` : ""}.`
    : `${hurt ? `About <b>1 in ${one}</b> customer payments fail.` : "Customers are mostly fine."} The helper is <b>not sure</b> what caused it and is asking a human.`;

  $("#detail").innerHTML = `
  ${banners(i)}
  ${advancedView(i)}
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
        investigating
          ? `<div class="a amber" style="font-size:20px">Investigating…</div><p>Reading logs, configuration changes and traces. Local AI can take a few minutes.</p>`
          : attributed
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
      <div class="a ${i.severity === "SEV-1" ? "red" : i.severity === "SEV-2" ? "amber" : "green"}">${esc(i.severity || "Assessing…")}</div>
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
    <div class="explain">${investigating ? "Customer impact is measured above. The explanation will appear when the investigation finishes." : esc(i.narrative?.text)}</div>
    ${i.trace_interpretation ? `<details><summary>Trace ownership and uncertainty</summary><p>${esc(i.trace_interpretation.text)}</p><ul>${(i.trace_interpretation.unknowns || []).map(u => `<li>${esc(u)}</li>`).join('')}</ul></details>` : ''}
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

  ${fixCard(i)}
  ${agentCard(i)}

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
  if (investigating) {
    document.querySelectorAll('[data-d], #btn-correct, #btn-agent, #rationale')
      .forEach(b => { b.disabled = true; });
  }
  wireFix(i);
  loadTrajectory(i.id);
}

const more = (title, hint, body) =>
  `<details class="more" data-k="${esc(title)}"><summary><span>${title}<span class="hint">${hint}</span></span></summary><div class="body">${body}</div></details>`;

// ------------------------------------------------------------------ checkpoint 2: decide, fix, check, close
const LEVEL_TEXT = {
  retry_with_backoff: "retry slowly",
  refresh: "refresh",
  circuit_break: "circuit-break",
  fall_back: "fall back",
  roll_back: "roll back",
  quarantine: "isolate",
  escalate: "hand to a human",
};
const PILL = {
  ready: "Can run now",
  approved: "Approved",
  held: "Needs approval",
  refused: "Refused",
  executed: "Done",
  failed: "Did not help",
  rejected: "Rejected",
  proposed: "Proposed",
};
const GUARD_TEXT = {
  human_recency: "Did a person change it in the last 30 min?",
  emergency_change: "Was it a declared emergency change?",
  self_heal_owner: "Does a self-healing controller own it?",
  sync_window: "Are we inside a no-change window?",
  idempotency: "Safe to run twice and undo?",
  blast_radius: "How much could it affect?",
  autonomy: "How much may the agent do alone?",
  approval: "Has a named human approved it?",
};
const G_ICON = { pass: "✓", hold: "⏸", refuse: "✗", "n/a": "·" };

function banners(i) {
  const out = [];
  if (i.kill_switch)
    out.push(
      `<div class="banner red"><b>Kill switch is ON.</b> Every incident is at L0: the agent only watches and explains. Humans can still act.</div>`,
    );
  if (i.monitored?.state === "down")
    out.push(
      `<div class="banner red"><b>The watched service is down.</b> This page still works because the helper keeps its own records (degraded mode). ${esc((i.monitored.facts || []).join(" · "))}</div>`,
    );
  if (i.status === "ESCALATED")
    out.push(
      `<div class="banner amber"><b>Handed to a human.</b> ${esc(i.escalation?.reason || "")}</div>`,
    );
  if (i.status === "RESOLVED")
    out.push(
      `<div class="banner green"><b>Closed by ${esc(i.closure?.actor)}</b> after the fix was checked. This incident used ${pct(i.closure?.error_budget_consumed, 2)} of the monthly error budget.</div>`,
    );
  return out.join("");
}

function guardList(dec) {
  return `<ul class="guards">${(dec?.decisions || [])
    .map(
      (d) =>
        `<li><span class="g ${d.verdict === "n/a" ? "na" : d.verdict}">${G_ICON[d.verdict] || "·"}</span><span><b>${esc(GUARD_TEXT[d.guard] || d.guard)}</b> <span class="muted">${esc(d.reason)}</span></span></li>`,
    )
    .join("")}</ul>`;
}

function stepCard(i, a) {
  const st = a.status || "proposed";
  const causeConfirmed = ["confirmed", "corrected"].includes(
    i.decision?.attribution,
  );
  const canDecide =
    st === "held" &&
    causeConfirmed &&
    ["PLANNING", "AWAITING_APPROVAL"].includes(i.status) &&
    a.approval?.state !== "approved";
  const canRun =
    (st === "ready" || st === "approved") &&
    causeConfirmed &&
    ["PLANNING", "AWAITING_APPROVAL"].includes(i.status);
  const change =
    a.field && a.from_value != null
      ? `<div class="cause">${esc(a.target)}<br>${esc(a.field.split(".").slice(-1)[0])}: ${esc(a.from_value)} <span class="arrow">→ ${esc(a.to_value)}</span></div>`
      : "";
  return `<div class="step ${esc(st)}">
    <div class="hd"><div><div class="lvl">Step ${a.ladder_rank} of 7 · ${esc(LEVEL_TEXT[a.ladder_level] || a.ladder_level)}</div>
      <div class="ttl">${esc(a.title)}</div></div><span class="pill ${esc(st)}">${esc(PILL[st] || st)}</span></div>
    <div class="tags"><span class="tag">${esc(a.idempotency_class)}</span><span class="tag">${a.reversibility?.reversible ? "can be undone" : "cannot be undone"}</span>
      <span class="tag">affects: ${esc(a.blast_radius?.scope)}</span>${a.edited ? `<span class="tag">edited by ${esc(a.edited.by)}</span>` : ""}</div>
    ${change}
    ${(a.related_changes || []).length ? `<div class="small"><b>This action also restores these fields on the same object:</b><table><thead><tr><th>Field</th><th>Current</th><th>Restore to</th></tr></thead><tbody>${a.related_changes.map(c => `<tr><td>${esc(c.field)}</td><td>${esc(c.current_value)}</td><td>${esc(c.previous_value)}</td></tr>`).join('')}</tbody></table></div>` : ''}
    <div class="why">${esc(a.safety_summary || "")}</div>
    ${a.approval?.actor ? `<div class="small muted">${esc(a.approval.decision)} by ${esc(a.approval.actor)} (${esc(a.approval.role)}): ${esc(a.approval.rationale)}</div>` : ""}
    ${a.outcome && st !== "proposed" ? `<div class="small muted">Result: ${esc(a.outcome.before ?? "")} → ${esc(a.outcome.after ?? a.outcome.escalated_to ?? "")}${a.outcome.note ? " · " + esc(a.outcome.note) : ""}</div>` : ""}
    ${a.outcome?.saga ? `<details><summary>Local Git PR and Saga steps</summary><p>${esc(a.outcome.saga.pull_request)} ? commit ${esc(a.outcome.saga.revision)}</p><ol>${a.outcome.saga.steps.map(s => `<li>${esc(s.step)}: ${esc(s.status)}</li>`).join('')}</ol><p class="small">Real local Git commits; simulated PR review service and cluster sync.</p></details>` : ''}
    ${a.tool === 'open_revert_pr' && i.history.some(e => e.event_type === 'saga_step' && e.data?.key === a.idempotency_key) ? `<p><a href="/sagas/${encodeURIComponent(a.idempotency_key)}" target="_blank" rel="noopener">Inspect persisted Saga and compensations</a></p>` : ''}
    <details class="small" data-k="g-${esc(a.id)}"><summary>Safety checks (${(a.safety?.decisions || []).length})</summary>${guardList(a.safety)}
      <div class="small muted">Undo: ${esc(a.reversibility?.how)} · Expected: ${esc(a.expected_effect)}</div></details>
    ${!causeConfirmed && ["held", "ready", "approved"].includes(st) ? `<div class="small muted">Confirm or correct the suggested cause above before approving or running this step.</div>` : ""}
    ${
      canDecide
        ? `<div class="inline-form"><input data-why="${esc(a.id)}" placeholder="Why? (required)">
      ${a.to_value != null ? `<input data-edit="${esc(a.id)}" placeholder="new value (optional edit)" size="10" style="min-width:120px;flex:0">` : ""}
      <button class="btn primary small" data-ap="approve" data-a="${esc(a.id)}">Approve</button>
      <button class="btn small outline-red" data-ap="reject" data-a="${esc(a.id)}">Reject</button>
      <button class="btn small" data-ap="escalate" data-a="${esc(a.id)}">Escalate</button></div>
      <div class="small muted">Approver: ${esc((a.safety?.approver_roles || []).join(" or "))}</div>`
        : ""
    }
    ${canRun ? `<div class="inline-form"><button class="btn primary small" data-run="${esc(a.id)}">▶ Run this step</button></div>` : ""}
    ${st === "executed" && a.kind !== "escalate" ? `<div class="inline-form"><button class="btn small" data-run="${esc(a.id)}" title="Send the same request again with the same idempotency key">Send the same request again</button><span class="small muted">It will not run twice. The repeat is recorded.</span></div>` : ""}
  </div>`;
}

function fixCard(i) {
  const plan = i.plan;
  const s = i.status;
  const causeConfirmed = ["confirmed", "corrected"].includes(
    i.decision?.attribution,
  );
  let body = "";
  if (!plan) {
    body =
      s === "ATTRIBUTED"
        ? causeConfirmed
          ? `<p>The cause is confirmed. Next: make a safe fix plan. The agent can do it, or you can.</p>
         <div class="toolbar"><button class="btn primary" id="btn-plan">Make a fix plan</button></div>`
          : `<p>The cause is a suggestion. Confirm or correct it above before making a fix plan.</p>`
        : s === "NEEDS_REVIEW"
          ? `<p>No plan yet: a human must first confirm or correct the cause (above).</p>`
          : `<p class="muted">No plan.</p>`;
  } else {
    body = `<p class="small muted">Plan ${esc(plan.id)} · ordered from gentlest to strongest. The AI suggests; code checks the safety rules; a human decides.</p>
      ${plan.actions.map((a) => stepCard(i, a)).join("")}
      <details class="small" data-k="considered" style="margin-top:10px"><summary>Steps we skipped, and why (${plan.considered.length})</summary>
        <ul class="clean">${plan.considered.map((c) => `<li><b>${esc(LEVEL_TEXT[c.ladder_level] || c.ladder_level)}</b>: ${esc(c.reason)}</li>`).join("")}</ul>
        ${(plan.notes || []).map((n2) => `<div class="muted">${esc(n2)}</div>`).join("")}</details>`;
  }
  const v = (i.verifications || []).slice(-1)[0];
  let check = "";
  if (s === "VERIFYING" && !i.verification)
    check = `<div class="toolbar"><button class="btn primary" id="btn-verify">Check if the fix worked</button>
      <span class="small muted">A fix that ran is not a fix that worked. This re-measures the customer failure rate.</span></div>`;
  if (v)
    check += `<h3 style="margin-top:14px">${v.recovered ? "✓ The fix worked" : "✗ The fix did not work"}</h3>
      <div class="nums"><div>Before<b>${pct(v.before.error_rate)}</b></div><div>After<b>${pct(v.after.error_rate)}</b></div>
      <div>Budget speed<b>${x(v.before.burn)} → ${x(v.after.burn)}</b></div></div>
      <div class="small">${esc(v.reason)}</div>
      <div class="small muted">Measured on the simulated cluster's next window (no real cluster is touched). ${v.observation ? `Observation ${esc(v.observation.id)}: ${esc(v.observation.start)} to ${esc(v.observation.end)}. ` : ''}${esc((v.checks || []).join(" · "))}</div>`;
  if (s === "VERIFYING" && i.verification?.recovered)
    check += `<div class="inline-form"><input id="close-why" placeholder="Closing note (required)"><button class="btn primary" id="btn-close">Close incident</button></div>`;
  if (s === "ESCALATED")
    check += `<div class="inline-form"><input id="resume-why" placeholder="Why are you taking over? (required)"><button class="btn" id="btn-resume">Take ownership and plan again</button></div>`;
  if (s === "RESOLVED")
    check += `<div class="inline-form"><input id="reopen-why" placeholder="Why reopen? (required)"><button class="btn" id="btn-reopen">Reopen</button></div>`;
  const lvl = i.autonomy_override || "";
  return `<section class="card" id="fix">
    <h2>4 · How do we fix it safely?</h2>
    ${body}${check}
    <div class="toolbar small" style="margin-top:14px"><span class="muted">Agent freedom for this incident:</span>
      <select id="autonomy">${["", "L0", "L1", "L2", "L3"].map((l) => `<option value="${l}" ${l === lvl ? "selected" : ""}>${l ? l + " · " + { L0: "watch only", L1: "suggest only", L2: "act after approval", L3: "act within the safety rules" }[l] : "from config (per action)"}</option>`).join("")}</select>
      <button class="btn small" id="btn-autonomy">Set</button></div>
    <div id="fix-msg"></div>
  </section>`;
}

function agentCard(i) {
  return `<section class="card" id="agent">
    <h2>The AI agent</h2>
    <p class="small muted">The agent reads, plans and acts only through allowed tools. Code checks every step it takes (output, tool, policy, budget). It never changes the incident by itself, and it will not run a fix until a human confirms or corrects the cause.</p>
    <div class="toolbar"><select id="agent-adapter" style="width:auto">
        <option value="configured">Configured AI (falls back to rules)</option><option value="rules">Rules only</option>
        <option value="fault">Faulty AI (scenario R)</option></select>
      <button class="btn primary" id="btn-agent">▶ Run the agent</button>
      <button class="btn" id="btn-takeover">Take over (stop it)</button>
      <button class="btn" id="btn-replay-traj">Replay steps</button></div>
    <div id="agent-state" class="small muted" style="margin-top:6px"></div>
    <ol id="traj" class="traj"></ol>
  </section>`;
}

let trajCache = {};
const selectedRuns = {};
async function loadTrajectory(id, animate = false) {
  try {
    const t = await api(`/incidents/${id}/trajectory`);
    const run = t.runs.find(r => r.run_id === selectedRuns[id]) || t.runs.slice(-1)[0];
    if ($("#traj")) {
      let picker = $("#trajectory-run");
      if (!picker) {
        $("#traj").insertAdjacentHTML("beforebegin", '<label for="trajectory-run">Recorded run</label><select id="trajectory-run"></select>');
        picker = $("#trajectory-run");
      }
      picker.innerHTML = t.runs.map(r => `<option value="${esc(r.run_id)}" ${r === run ? 'selected' : ''}>${esc(r.run_id)} (${r.steps.length} steps)</option>`).join('');
      picker.onchange = () => { selectedRuns[id] = picker.value; loadTrajectory(id); };
    }
    const st = t.running;
    $("#agent-state") &&
      ($("#agent-state").textContent = run
        ? `Run ${run.run_id}${st ? " · " + st.adapter + " · " + st.state : ""} · ${run.steps.length} steps · ${t.runs.length} run(s) recorded`
        : "The agent has not run on this incident yet.");
    if (!run || !$("#traj")) return st;
    const prev = trajCache[id] || 0;
    trajCache[id] = run.steps.length;
    const items = run.steps.map(
      (s, k) => `<li class="${(animate || k >= prev) && prev ? "new" : ""}"><span class="n">${s.step}</span><div>
        <b>${esc(s.kind)}</b>${s.tool ? ` · <span class="mono">${esc(s.tool)}</span>` : ""}${s.model_output_id ? ` <span class="muted small">(${esc(s.model_output_id)})</span>` : ""}
        <div>${esc(s.result)}</div>
        <details><summary>Step details</summary><pre>${esc(JSON.stringify({at: s.at, input_digest: s.input_digest,
          arguments: s.args, reasoning: s.reasoning_summary, result: s.result, guardrails: s.guardrails,
          duration_ms: s.duration_ms, tokens: s.tokens, budget: s.budget, model_output: s.model_output}, null, 2))}</pre></details>
        <div>${(s.guardrails || []).map((g) => `<span class="gr ${esc(g.verdict)}" title="${esc(g.reason)}">${esc(g.guardrail)} ${g.verdict === "pass" ? "✓" : g.verdict === "reject" ? "✗" : "!"}</span>`).join("")}
        <span class="small muted">${esc(s.reasoning_summary)} · ${s.duration_ms} ms${s.tokens ? " · " + s.tokens + " tokens" : ""}</span></div></div></li>`,
    );
    if (animate) {
      $("#traj").innerHTML = "";
      for (const it of items) {
        $("#traj").insertAdjacentHTML("beforeend", it);
        await new Promise((r) => setTimeout(r, 450));
      }
    } else $("#traj").innerHTML = items.join("");
    return st;
  } catch {
    return null;
  }
}

function showErr(e, where = "#fix-msg") {
  const code = e.body?.error ? `<code>${esc(e.body.error)}</code> ` : "";
  $(where).innerHTML = `<div class="err-box">${code}${esc(e.message)}${e.body?.detail ? `<div class="small">${esc(e.body.detail)}</div>` : ""}</div>`;
}

async function act(path, body, method = "POST") {
  try {
    let r = await api(path, { method, body: JSON.stringify(body) });
    if (r.id?.startsWith("JOB-")) r = await waitJob(r);
    const inc = r.incident || (r.id ? r : null);
    if (inc) render(inc);
    else select(selected);
    if (r.replayed)
      $("#fix-msg").innerHTML =
        `<div class="banner green" style="margin-top:8px">Same request received again. It did <b>not</b> run twice (changes made: ${r.effects_applied}). The repeat is recorded in the history.</div>`;
    refreshList();
    return r;
  } catch (e) {
    showErr(e);
    select(selected).then(() => showErr(e));
  }
}

function wireFix(i) {
  const id = i.id;
  if ($('#btn-learning')) $('#btn-learning').onclick = async () => {
    try { const inc = await api(`/incidents/${id}/learning`, {method:'POST', body: JSON.stringify({...who(), label:$('#learning-label').value, rationale:$('#learning-lesson').value})}); render(inc); }
    catch(e) { $('#learning-msg').textContent = errText(e); }
  };
  const on = (sel, fn) => $(sel) && ($(sel).onclick = fn);
  on("#btn-plan", () => act(`/incidents/${id}/plans`, who()));
  on("#btn-verify", () => act(`/incidents/${id}/verification`, who()));
  on("#btn-close", () =>
    act(`/incidents/${id}/closure`, { ...who(), rationale: $("#close-why").value.trim() }),
  );
  on("#btn-resume", () =>
    act(`/incidents/${id}/resume`, { ...who(), rationale: $("#resume-why").value.trim() }),
  );
  on("#btn-reopen", () =>
    act(`/incidents/${id}/reopen`, { ...who(), rationale: $("#reopen-why").value.trim() }),
  );
  on("#btn-autonomy", () => {
    const rationale = window.prompt('Why are you changing the autonomy level?')?.trim();
    if (rationale) act(`/incidents/${id}/autonomy`, { ...who(), level: $("#autonomy").value || null, rationale }, "PUT");
  });
  document.querySelectorAll("[data-ap]").forEach(
    (b) =>
      (b.onclick = () => {
        const aid = b.dataset.a;
        const edit = document.querySelector(`[data-edit="${aid}"]`)?.value.trim();
        act(`/incidents/${id}/approvals`, {
          plan_id: i.plan.id,
          action_id: aid,
          decision: b.dataset.ap,
          ...who(),
          rationale: document.querySelector(`[data-why="${aid}"]`).value.trim(),
          edits: edit && b.dataset.ap === "approve" ? { to_value: edit } : null,
        });
      }),
  );
  document.querySelectorAll("[data-run]").forEach(
    (b) =>
      (b.onclick = () => {
        const a = i.plan.actions.find((z) => z.id === b.dataset.run);
        act(`/incidents/${id}/jobs/actions`, {
          plan_id: i.plan.id,
          action_id: a.id,
          ...who(),
          idempotency_key: a.idempotency_key,
        });
      }),
  );
  on("#btn-agent", async () => {
    try {
      await api(`/incidents/${id}/jobs/agent`, { method: "POST", body: JSON.stringify({ adapter: $("#agent-adapter").value }) });
      watchAgent(id);
    } catch (e) {
      showErr(e);
    }
  });
  on("#btn-takeover", async () => {
    const rationale = window.prompt('Why are you taking over this incident?')?.trim();
    if (!rationale) return;
    await api(`/incidents/${id}/agent/takeover`, { method: "POST", body: JSON.stringify({ ...who(), rationale }) });
    select(id);
  });
  on("#btn-replay-traj", () => loadTrajectory(id, true));
}

let watching = null;
function watchAgent(id) {
  clearInterval(watching);
  watching = setInterval(async () => {
    const st = await loadTrajectory(id);
    if (!st || st.state !== "running") {
      clearInterval(watching);
      watching = null;
      select(id);
    }
  }, 700);
}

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
    return "The AI response could not be validated or completed. Rules supplied the fallback, and human review is required.";
  if (m.length && m.every(x => x.cache_hit)) return 'Validated AI analysis reused for identical evidence and model configuration. No new inference was needed.';
  if (m.every(x => x.adapter === 'rules')) return 'Deterministic rules analysis. Select the LLM adapter in configuration for semantic reasoning.';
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
$("#btn-replay").onclick = () => startReplay();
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

async function refreshKill() {
  try {
    const a = await api("/agent");
    $("#kill").classList.toggle("on", a.kill_switch);
    $("#kill").textContent = a.kill_switch ? "Kill switch: ON" : "Kill switch: off";
    $("#kill").dataset.on = a.kill_switch ? "1" : "";
  } catch {}
}
$("#kill").onclick = async () => {
  const on = !$("#kill").dataset.on;
  const rationale = window.prompt(on ? 'Why are you stopping automatic actions?' : 'Why is it safe to enable automatic actions again?')?.trim();
  if (!rationale) return;
  await api("/agent/kill-switch", {
    method: "PUT",
    body: JSON.stringify({ on, ...who(), rationale }),
  });
  await refreshKill();
  if (selected) select(selected);
};

function refreshAll() {
  refreshList().catch(() => {});
  refreshSide().catch(() => {});
  refreshReady();
  refreshKill();
  const typing = document.activeElement && document.activeElement.closest?.("#detail") &&
    ["INPUT", "SELECT", "TEXTAREA"].includes(document.activeElement.tagName);
  if (selected && !typing && !watching) select(selected);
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

async function refreshOperations() {
  try {
    const o = await api('/operations'), p = o.performance;
    $('#operations').innerHTML = `<p><b>${o.worker_alive ? 'Worker connected' : 'Worker offline'}</b> ? ${o.depth} queued ? ${o.running} running</p>
      <p>${p.requests} requests / 5 min ? p95 ${p.p95_ms == null ? 'n/a' : Math.round(p.p95_ms)+' ms'} ? success ${pct(p.success_ratio)}</p>
      ${o.alerts.map(a => `<details><summary class="${a.state === 'firing' ? 'bad' : 'ok'}">${esc(a.name)}: ${a.state}</summary><p>${esc(a.condition)}</p><p>Clears: ${esc(a.recovery)}</p></details>`).join('')}
      <p>Buffered telemetry batches: ${o.telemetry_outbox?.depth || 0}</p>
      ${o.alerts.some(a => a.name === 'controller_reverted_action' && a.state === 'firing') ? '<button class="btn small" id="ack-controller">Record controller resolution</button>' : ''}
      <p class="muted">${esc(p.measurement)}. OTel export ${p.otel_export_enabled ? 'enabled' : 'off'}.</p>`;
    if ($('#ack-controller')) $('#ack-controller').onclick = async () => {
      const rationale = window.prompt('Describe how controller ownership was resolved:')?.trim();
      if (!rationale) return;
      try { await api('/operations/acknowledge-controller',{method:'POST',body:JSON.stringify({...who(),rationale})}); refreshOperations(); }
      catch(e) { $('#operations').textContent = errText(e); }
    };
  } catch (e) { $('#operations').textContent = errText(e); }
}
refreshOperations(); setInterval(refreshOperations, 10000);
try { const saved = JSON.parse(sessionStorage.getItem('replayJob')); if (saved) startReplay(null, saved); } catch {}

function advancedView(i) {
  const h = i.slo_history, a = i.advanced_analysis;
  return `<details class="card"><summary>History, evidence and learning</summary>
    ${h ? `<p>${(h.observed_seconds/3600).toFixed(2)} hours retained ? coverage ${pct(h.coverage)} ? ${h.counter_resets.length} counter resets ? ${h.gaps.length} scrape gaps</p>
      <p>Historical budget consumed: ${pct(h.historical_budget?.consumed_fraction)} (over the retained window, extrapolated request rate for the monthly denominator).</p>
      <p>Occurrences SLI ${pct(h.occurrences.sli)} ? Timeslices SLI ${pct(h.timeslices.sli)} ? selected: ${esc(h.selected_method)}</p>
      <h3>Latency by route</h3>${(h.latency_slis || []).map(r => `<p>${esc(r.route)}: ${pct(r.sli)} within ${r.threshold_ms} ms (target ${pct(r.objective)})</p>`).join('')}
      <h3>Merchant impact</h3>${h.merchant_slis.map(r => `<p>${esc(r.merchant)}: ${r.errors}/${r.total} failures ${r.low_traffic ? '(too little traffic to evaluate)' : r.firing ? '(objective breached)' : ''}</p>`).join('')}
      <details><summary>Gap and counter-reset evidence</summary><pre>${esc(JSON.stringify({gaps:h.gaps,resets:h.counter_resets}, null, 2))}</pre></details>` : '<p>Short fixture: long windows are estimated as disclosed in the burn table.</p>'}
    ${a ? `<h3>Candidate changes</h3><table><tr><th>Object</th><th>Source / author</th><th>Finding</th></tr>${a.ranked_candidates.map(c => `<tr><td>${esc(c.object)}<br>${esc(c.field)}</td><td>${esc(c.source)}<br>${esc(c.author)}</td><td>${esc(c.assessment)}: ${esc(c.reason)}</td></tr>`).join('')}</table>
      ${a.dependencies.map(d => `<p>${esc(d.service)} ? ${esc(d.dependency)}: ${esc(d.finding)}</p>`).join('')}
      ${a.recovery.cause_removed ? `<p><b>Cause removed: yes. Symptoms resolved: ${a.recovery.symptom_resolved ? 'yes' : 'no'}.</b></p>${a.recovery.next_step ? `<p class="flag">Held: ${esc(a.recovery.next_step.reason)}</p>` : ''}` : ''}
      <details><summary>Reporter ? flag and change provenance</summary><pre>${esc(JSON.stringify(a, null, 2))}</pre></details>` : ''}
    ${(i.prior_lessons || []).map(l => `<p class="flag">Prior review ${esc(l.incident)} (${esc(l.label)}): ${esc(l.lesson)}</p>`).join('')}
    <p><a href="/incidents/${encodeURIComponent(i.id)}/postmortem" target="_blank" rel="noopener">Open postmortem JSON</a> ? <a href="/learning/calibration" target="_blank" rel="noopener">Review calibration counts</a></p>
    <label>Review outcome <select id="learning-label"><option>correct</option><option>incorrect</option><option>insufficient</option></select></label>
    <input id="learning-lesson" placeholder="What should we learn from this incident?">
    <button class="btn" id="btn-learning">Save lesson</button><div id="learning-msg"></div>
    ${i.learning ? `<p>Saved: ${esc(i.learning.label)} ? ${esc(i.learning.lesson)}</p>` : ''}
  </details>`;
}

$('#btn-live').onclick = async () => {
  $('#btn-live').disabled = true;
  $('#live-msg').textContent = 'Querying telemetry backends...';
  try {
    const r = await api('/live/capture',{method:'POST',body:JSON.stringify({...who(),service:'payments-api',history_hours:72})});
    $('#live-msg').textContent = r.gaps.length ? r.gaps.join('; ') : 'Snapshot captured. Investigating...';
    await startReplay(null,{datasetId:r.dataset_id,jobId:r.job.id,started:Date.now(),incidentId:null});
  } catch(e) { $('#live-msg').textContent = errText(e); }
  finally { $('#btn-live').disabled = false; }
};
