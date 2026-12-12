const $ = (s) => document.querySelector(s);
const state = { snap: null, timer: null, busy: false, fails: 0, stream: null, fltCmd: "", fltRep: "" };

async function api(path, method = "GET", body) {
  const opts = { method, headers: {} };
  if (body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(path, opts);
  const data = await res.json();
  if (!res.ok || data.ok === false) throw new Error(data.error || `${res.status}`);
  return data;
}

function toast(msg, isErr) {
  let el = $("#toast");
  if (!el) {
    el = document.createElement("div");
    el.id = "toast";
    el.className = "toast";
    document.body.appendChild(el);
  }
  el.textContent = msg;
  el.className = "toast show" + (isErr ? " err" : "");
  clearTimeout(el._t);
  el._t = setTimeout(() => (el.className = "toast"), 2200);
}

function fmtTick(t) {
  return t === null || t === undefined ? "—" : `T${t}`;
}

function statusText(s) {
  return (
    {
      queued: "排队",
      assigned: "已派",
      delivered: "已送达",
      issued: "已下发",
      fixed: "热修下发",
      "legacy-straight": "旧调度直行",
      "yield-siding": "进避车位让行",
      "leave-siding": "出避车位",
      blocked: "被占用未发",
      conflict: "互堵挂起",
      held: "回报暂扣",
      missing: "回报缺失",
      voided: "已作废",
    }[s] || s
  );
}

async function refresh() {
  if (state.busy) return;
  state.busy = true;
  try {
    const data = await api("/api/state");
    state.snap = data;
    render(data);
  } catch (e) {
    console.error(e);
  } finally {
    state.busy = false;
  }
}

function render(s) {
  $("#hud-pid").textContent = s.pid;
  $("#foot-pid").textContent = "调度服务 PID " + s.pid + "（热修/回退全程不重启）";
  $("#hud-uptime").textContent = s.uptime.toFixed(1) + "s";
  $("#hud-tick").textContent = "T" + s.tick;
  const r = s.round;
  $("#hud-round").textContent = r.no ? `第 ${r.no} 轮 · ${r.status === "active" ? "进行中" : r.status === "completed" ? "已到齐" : "待发车"}` : "—";
  const mw = $("#hud-mode-wrap");
  mw.className = "hud-item mode " + (s.mode === "fixed" ? "hot" : "legacy");
  $("#hud-mode").textContent = s.mode === "fixed" ? "v" + s.scheduler_version + " 热修" : "v" + s.scheduler_version + " 旧调度";
  $("#mode-detail").innerHTML =
    `${s.mode_label} · 热修次数 <b>${s.hotfix_count}</b> · 回退次数 <b>${s.rollback_count}</b>` +
    (s.pending_rollback ? ' · <b style="color:#e3b341">回退已登记，下一轮生效</b>' : "");

  $("#stat-received").textContent = s.stats.orders_received;
  $("#stat-delivered").textContent = s.stats.orders_delivered;
  $("#stat-dup").textContent = s.stats.duplicate_deliveries;
  $("#stat-fail").textContent = state.fails;

  renderTrack(s);
  renderCars(s);
  renderDiag(s.diagnostics);
  renderHoldButtons(s);
  renderCommands(s);
  renderReports(s);
  renderRound(s);
  renderEvents(s);
  renderSchedulerLog(s);
  $("#btn-start").disabled = s.running;
  $("#btn-pause").disabled = !s.running;
}

function renderTrack(s) {
  document.querySelectorAll(".node").forEach((n) => n.classList.remove("locked", "reserved"));
  document.querySelectorAll(".car-dot").forEach((d) => {
    d.classList.remove("show", "held");
    d.textContent = "";
  });
  const diag = s.diagnostics;
  const lockedPos = new Set();
  const reservedPos = new Set();
  (diag.items || []).forEach((it) => {
    lockedPos.add(String(it.position));
    reservedPos.add(String(it.from));
    reservedPos.add(String(it.to));
  });
  lockedPos.forEach((p) => {
    const n = document.querySelector(`.node[data-pos="${p}"]`);
    if (n) n.classList.add("locked");
  });
  reservedPos.forEach((p) => {
    const n = document.querySelector(`.node[data-pos="${p}"]`);
    if (n) n.classList.add("reserved");
  });
  s.cars.forEach((c) => {
    const node = document.querySelector(`.node[data-pos="${c.pos}"]`);
    if (!node) return;
    const dot = node.querySelector(".car-dot");
    dot.textContent = c.id;
    dot.classList.add("show");
    if (c.pending) dot.classList.add("held");
  });
}

function renderCars(s) {
  const row = $("#cars-row");
  row.innerHTML = s.cars
    .map((c) => {
      const order = c.order;
      const pend = c.pending;
      const badge = pend
        ? `<span class="badge warn">待回报 · ${statusText(pend.kind === "conflict" ? "conflict" : "held")}</span>`
        : `<span class="badge ok">空闲</span>`;
      return `
      <div class="car-card">
        <div class="cc-head"><span class="cc-id">${c.label} <span class="badge">${c.id}</span></span>${badge}</div>
        <div class="kv">位置 <b>${c.pos_label}</b> · 累计移动 <b>${c.moves}</b> 拍</div>
        <div class="kv">当前单 <b>${order ? order.id : "—"}</b> ${order ? `（${order.origin_label}→${order.dest_label} · ${order.status}）` : ""}</div>
        <div class="kv">回报暂扣 <b style="color:${c.hold ? "#e3b341" : "inherit"}">${c.hold ? "开启" : "关闭"}</b>
          ${pend ? ` · 锁定步骤 <b>${s.track.labels[pend.from] || pend.from}→${s.track.labels[pend.to] || pend.to}</b>` : ""}</div>
      </div>`;
    })
    .join("");
}

function renderDiag(d) {
  const v = $("#diag-verdict");
  const cls = d.verdict === "mutual_block" ? "mutual" : d.verdict === "waiting_report" ? "waiting" : "clear";
  v.className = "diag-verdict " + cls;
  const badge = $("#diag-badge");
  badge.className = "badge " + (cls === "mutual" ? "err" : cls === "waiting" ? "warn" : "ok");
  badge.textContent = d.label;
  $("#diag-summary").textContent = d.summary;
  $("#diag-items").innerHTML = (d.items || [])
    .map(
      (it) => `<div class="diag-item">
        <span class="t">${fmtTick(it.pending_since)}</span>
        <b>${it.car} 车</b> · 单号 <b>${it.order_id}</b> · 位置 <b>${it.position_label}</b>
        · 步骤 <b>${it.step}</b> · 回报 <b>${statusText(it.report_status)}</b>
        ${it.kind === "conflict" ? " · 互堵挂起" : ""}
      </div>`
    )
    .join("");
  $("#diag-blocked").innerHTML = (d.blocked || [])
    .map(
      (b) => `<div class="diag-item">
        <b>${b.car} 车</b>（${b.order_id}）在 ${b.position_label} 想进 <b>${b.wants}</b>，
        被 <b>${b.waiting_on}</b> 车的起止位置挡住。
      </div>`
    )
    .join("");
}

function renderHoldButtons(s) {
  const row = $("#hold-row");
  row.innerHTML = s.cars
    .map(
      (c) => `<button class="btn ${c.hold ? "warn" : ""}" data-hold="${c.id}" data-next="${c.hold ? "false" : "true"}">
        ${c.hold ? "取消暂扣" : "暂扣"} ${c.id} 车回报
      </button>`
    )
    .join("");
  row.querySelectorAll("button").forEach((b) => {
    b.onclick = async () => {
      try {
        await api("/api/hold", "POST", { car: b.dataset.hold, hold: b.dataset.next === "true" });
        toast(`${b.dataset.hold} 车回报暂扣已切换`);
        refresh();
      } catch (e) {
        toast(e.message, true);
      }
    };
  });
}

function syncTickFilter(sel, ticks, current) {
  const want = (current || "") + "|" + ticks.join(",");
  if (sel.dataset.sig === want) return current || "";
  sel.dataset.sig = want;
  sel.innerHTML = `<option value="">全部</option>` + ticks.map((t) => `<option value="${t}">T${t}</option>`).join("");
  const keys = ticks.map(String);
  sel.value = keys.includes(String(current)) ? String(current) : "";
  return sel.value;
}

function renderCommands(s) {
  const tb = $("#tbl-commands tbody");
  const ticks = [...new Set(s.commands.map((c) => c.tick))].sort((a, b) => b - a);
  state.fltCmd = syncTickFilter($("#flt-cmd"), ticks, state.fltCmd);
  const rows = state.fltCmd ? s.commands.filter((c) => String(c.tick) === state.fltCmd) : s.commands;
  $("#cmd-count").textContent = `${rows.length}/${s.commands.length} 条（近 80）`;
  tb.innerHTML = rows
    .map(
      (c) => `<tr>
        <td>${fmtTick(c.tick)}</td><td>${c.car}</td><td>${c.order_id}</td>
        <td>${s.track.labels[c.from] || c.from} → ${s.track.labels[c.to] || c.to}</td>
        <td><span class="st ${c.strategy}">${statusText(c.strategy)}</span></td>
        <td><span class="st ${c.status}">${statusText(c.status)}</span>${c.note ? `<div class="count">${c.note}</div>` : ""}</td>
      </tr>`
    )
    .join("");
}

function renderReports(s) {
  const tb = $("#tbl-reports tbody");
  const ticks = [...new Set(s.reports.map((r) => r.tick))].sort((a, b) => b - a);
  state.fltRep = syncTickFilter($("#flt-rep"), ticks, state.fltRep);
  const rows = state.fltRep ? s.reports.filter((r) => String(r.tick) === state.fltRep) : s.reports;
  $("#rep-count").textContent = `${rows.length}/${s.reports.length} 条（近 80）`;
  tb.innerHTML = rows
    .map((r) => {
      const canRelease = r.status === "held";
      return `<tr>
        <td>${fmtTick(r.tick)}</td><td>${r.car}</td><td>${r.order_id}</td>
        <td>${s.track.labels[r.from] || r.from} → ${s.track.labels[r.to] || r.to}</td>
        <td><span class="st ${r.status}">${statusText(r.status)}</span></td>
        <td>${canRelease ? `<button class="btn tiny" data-release="${r.id}" data-car="${r.car}">放行</button>` : ""}</td>
      </tr>`;
    })
    .join("");
  tb.querySelectorAll("button[data-release]").forEach((b) => {
    b.onclick = async () => {
      try {
        await api("/api/release", "POST", { car: b.dataset.car, report_id: b.dataset.release });
        toast(`已放行 ${b.dataset.car} 车回报 ${b.dataset.release}`);
        refresh();
      } catch (e) {
        toast(e.message, true);
      }
    };
  });
}

function renderRound(s) {
  const r = s.round;
  const box = $("#round-card");
  if (!r.no) {
    box.innerHTML = `<div class="count">尚未发车。点击「开始」后两车对开。</div>`;
    return;
  }
  const elapsed = r.status === "completed" ? r.completed_tick - r.start_tick : s.tick - r.start_tick;
  const arrival = (cid) => (r.arrivals[cid] ? "T" + r.arrivals[cid] : "未到");
  const orders = Object.entries(r.orders || {})
    .map(([cid, oid]) => `${cid}: ${oid}`)
    .join(" · ");
  const within = r.status === "completed" ? (elapsed <= 12 ? "是" : "否") : "—";
  const calib = s.rounds.length
    ? `<div class="round-line"><span>历史轮次</span><b>${s.rounds
        .slice(-5)
        .map((x) => `R${x.no}:${x.elapsed}拍`)
        .join(" · ")}</b></div>`
    : "";
  box.innerHTML = `
    <div class="round-line"><span>第 ${r.no} 轮 · ${r.status === "active" ? "进行中" : "已到齐"}</span><b>已用 ${r.start_tick === null ? 0 : elapsed} 拍</b></div>
    <div class="round-line"><span>本轮单号</span><b>${orders || "—"}</b></div>
    <div class="round-line"><span>到位时刻</span><b>M ${arrival("M")} · E ${arrival("E")}</b></div>
    <div class="round-line"><span>12 拍内到齐</span><b>${within}</b></div>
    ${calib}`;
  const c = s.calibration || {};
  $("#calib").innerHTML = `
    <div class="calib-row"><span>单车全程</span><b class="${c.single_car_passed ? "ok" : "err"}">${c.single_car_ticks} 拍 ${c.single_car_passed ? "✓" : "✗"}</b></div>
    <div class="calib-row"><span>修复轮 ≤12 拍</span><b class="${c.last_round_within_12 ? "ok" : "muted"}">${c.last_round_elapsed == null ? "—" : c.last_round_elapsed + " 拍 " + (c.last_round_within_12 ? "✓" : "✗")}</b></div>
    <div class="calib-row"><span>重复交付</span><b class="${c.duplicate_deliveries ? "err" : "ok"}">${c.duplicate_deliveries}</b></div>`;
}

function renderEvents(s) {
  const log = $("#event-log");
  log.innerHTML = s.events
    .map((e) => `<div class="ev ${e.kind}"><span class="tick">T${e.tick}</span>${e.message}</div>`)
    .join("");
}

function renderSchedulerLog(s) {
  const log = $("#scheduler-log");
  log.innerHTML = s.scheduler_events
    .map((e) => `<div class="sched-ev">T${e.tick} · PID ${e.pid} · ${e.message}</div>`)
    .join("");
}

// ---------------------------------------------------------------- controls
async function act(path, body) {
  try {
    const r = await api(path, "POST", body || {});
    refresh();
    return r;
  } catch (e) {
    toast(e.message, true);
    return null;
  }
}

$("#btn-start").onclick = () => act("/api/run", { action: "start", tick_ms: +$("#sel-speed").value });
$("#btn-pause").onclick = () => act("/api/run", { action: "stop" });
$("#btn-step").onclick = async () => {
  await act("/api/run", { action: "stop" });
  await act("/api/tick");
};
$("#sel-speed").onchange = () => act("/api/run", { action: state.snap && state.snap.running ? "start" : "stop", tick_ms: +$("#sel-speed").value });
$("#btn-order-0").onclick = () => act("/api/orders", { origin: 0 });
$("#btn-order-6").onclick = () => act("/api/orders", { origin: 6 });
$("#btn-order-both").onclick = () => act("/api/orders", {});
$("#btn-order-burst").onclick = async () => {
  const reqs = Array.from({ length: 20 }, (_, i) =>
    api("/api/orders", "POST", { origin: i % 2 === 0 ? 0 : 6 }).catch(() => {
      state.fails += 1;
      return null;
    })
  );
  const res = await Promise.all(reqs);
  const ok = res.filter(Boolean).length;
  toast(`并发压单完成：${ok}/20 成功`);
  refresh();
};
$("#btn-order-stream").onclick = () => {
  const btn = $("#btn-order-stream");
  if (state.stream) {
    clearInterval(state.stream);
    state.stream = null;
    btn.textContent = "持续下单：关";
    btn.classList.remove("warn");
    toast("持续下单已停止");
    return;
  }
  btn.textContent = "持续下单：开";
  btn.classList.add("warn");
  state.stream = setInterval(async () => {
    try {
      await api("/api/orders", "POST", { origin: Math.random() < 0.5 ? 0 : 6 });
    } catch (e) {
      state.fails += 1;
    }
  }, 400);
  toast("持续下单已开启（每 0.4s 一单）");
};
$("#btn-hotfix").onclick = async () => {
  const r = await act("/api/hotfix");
  if (r) toast(`热修完成 · PID ${r.pid} 不变 · 调度 v${r.scheduler_version}`);
};
$("#btn-rollback").onclick = async () => {
  const r = await act("/api/rollback");
  if (r) toast("回退已登记，下一轮生效");
};
$("#btn-reset").onclick = async () => {
  if (!confirm("重置会清空本轮演练状态（车辆回到两端站台）。确定？")) return;
  state.fails = 0;
  await act("/api/reset");
};

$("#flt-cmd").onchange = (e) => {
  state.fltCmd = e.target.value;
  if (state.snap) renderCommands(state.snap);
};
$("#flt-rep").onchange = (e) => {
  state.fltRep = e.target.value;
  if (state.snap) renderReports(state.snap);
};

refresh();
setInterval(refresh, 700);
