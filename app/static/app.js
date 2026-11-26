/* Single-page controller for the two-executor alarm dispatch drill. */

const STATUS_LABEL = {
  loading: "台账装载/接续中",
  paused: "暂停中",
  running: "关联执行中",
  succeeded: "整单成功",
  failed: "失败/整单无结果",
  rejected: "未接单",
};

const SIDE_LABEL = {
  idle: "未开始",
  prepared: "已准备",
  loading: "装载中",
  loaded: "已装载",
  running: "计算中",
  succeeded: "已算完",
  failed: "失败",
};

const MACHINES = ["M1", "M2"];

async function api(url, options = {}) {
  const resp = await fetch(url, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  const payload = await resp.json();
  return { ok: resp.ok && payload.ok !== false, payload };
}

function setFormMsg(text, isError) {
  const el = document.getElementById("form-msg");
  el.textContent = text;
  el.className = "form-msg " + (isError ? "err" : "ok");
  if (text) {
    setTimeout(() => {
      if (el.textContent === text) {
        el.textContent = "";
        el.className = "form-msg";
      }
    }, 8000);
  }
}

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[ch]));
}

// ------------------------------------------------------------- capacity bar
function renderCapacity(state) {
  for (const m of MACHINES) {
    const info = state.machines[m];
    const input = document.getElementById(`cap-${m}`);
    if (document.activeElement !== input) {
      input.value = info.capacity;
    }
    document.getElementById(`cap-info-${m}`).textContent =
      `已预留 ${info.reserved} 行 / 剩余 ${info.remaining} 行`;
  }
}

function readTags(a) {
  const tags = [];
  tags.push(a.alarm_cross
    ? `<span class="tag-cross">改派·跨机读告警</span>`
    : `<span class="tag-local">告警来源机</span>`);
  if (a.ledger_loaded) {
    tags.push(`<span class="tag-local">台账已装本机批内·复用</span>`);
  } else if (a.team || a.ledger_source) {
    tags.push(a.ledger_cross
      ? `<span class="tag-cross">远查原机台账·跨机</span>`
      : `<span class="tag-local">本机台账读取</span>`);
  }
  if (!a.team && !a.ledger_source) {
    tags.push(`<span class="tag-cross">无台账，班组留空</span>`);
  }
  return tags.join(" ");
}

// --------------------------------------------------------------- order card
function renderOrder(order) {
  const headActions = [];
  if (order.status === "paused") {
    headActions.push(
      `<button class="btn small" data-act="resume" data-oid="${order.order_id}">继续执行</button>`
    );
    headActions.push(
      `<select data-role="fail-machine">
         <option value="">设置失败模拟…</option>
         ${MACHINES.map((m) => `<option value="${m}">${m} 稍后失败</option>`).join("")}
       </select>
       <button class="btn small danger" data-act="arm-fail" data-oid="${order.order_id}">应用</button>`
    );
  }

  let body = "";

  if (order.status === "rejected") {
    body += `<div class="reject">未接单原因：${esc(order.reject_reason || "")}</div>`;
  }
  if (order.status === "failed") {
    body += `<div class="failure-note">${esc(order.fail_reason || "处理失败")}，整单无结果（不显示任何班组行）；实际跨机读取照常计入，预留容量已释放。</div>`;
  }

  // metrics: per-machine loaded rows + live reservation + cumulative reads
  const metricHtml = MACHINES.map((m) =>
    `<span class="metric">${m} 装载行数 <b>${order.loaded_rows[m] ?? 0}</b>` +
    `（当前预留 ${order.reserved[m] ?? 0}）` +
    `<span class="side ${esc(order.side_status?.[m] || "idle")}">` +
    `${SIDE_LABEL[order.side_status?.[m]] || order.side_status?.[m] || "—"}</span></span>`
  ).join("");
  const quotaText = order.status === "rejected"
    ? `预计跨机 ${order.planned_cross} / 额度 ${order.quota}`
    : `累计跨机实读 <b>${order.actual_cross}</b> / 额度 ${order.quota}`;
  const d = order.actual_detail || {};
  body += `<div class="metrics">${metricHtml}
    <span class="metric">${quotaText} 行</span>
    <span class="metric">明细：改派告警 ${d.alarm_cross ?? 0} ·
      跨机装载 ${d.load_cross ?? 0} · 远查台账 ${d.query_cross ?? 0}
      （台账合计 ${d.ledger_cross ?? 0}）</span>
  </div>`;

  // placement / loading positions
  if (order.placements) {
    const place = MACHINES.map((m) =>
      `${m}=[${(order.placements[m] || []).map(esc).join(", ") || "空批"}]`
    ).join("　");
    body += `<div class="placement">装载位置（每台本单只装一批，每条台账至少装一台，按此预留）：${place}</div>`;
  }

  if (order.status === "succeeded" && order.assignments && order.assignments.length) {
    // Teams are shown ONLY after the whole order succeeds. One row per alarm.
    body += `<table>
      <thead><tr>
        <th>告警号</th><th>设备号</th><th>处理机</th><th>责任班组</th><th>读取情况</th>
      </tr></thead><tbody>`;
    for (const a of order.assignments) {
      body += `<tr>
        <td>${esc(a.alarm_id)}</td>
        <td>${esc(a.device_id)}</td>
        <td>${esc(a.machine)}</td>
        <td class="${a.team ? "" : "blank"}">${a.team ? esc(a.team) : "（留空）"}</td>
        <td>${readTags(a)}</td>
      </tr>`;
    }
    body += `</tbody></table>`;
  } else if (order.status !== "rejected" && order.status !== "failed") {
    // Before whole-order success: show only the dispatch plan
    // (alarm id / device id / source / chosen processor), never teams.
    const plan = order.assignments || [];
    if (plan.length) {
      body += `<table class="plan-table">
        <thead><tr>
          <th>告警号</th><th>设备号</th><th>来源机</th><th>分派处理机</th><th>预计跨机成本</th>
        </tr></thead><tbody>`;
      for (const a of plan) {
        const cost = Number(a.alarm_cross || 0) + Number(a.ledger_cross || 0);
        body += `<tr>
          <td>${esc(a.alarm_id)}</td>
          <td>${esc(a.device_id)}</td>
          <td>${esc(a.source || "—")}</td>
          <td>${esc(a.machine)}</td>
          <td>${cost === 0 ? "本机读取 0" : `跨机 ${cost}`}</td>
        </tr>`;
      }
      body += `</tbody></table>`;
      body += `<div class="empty">整单成功后才显示责任班组；暂停/执行阶段不展示结果。</div>`;
    } else {
      body += `<div class="empty">台账装载/暂停阶段，分派计划生成中…</div>`;
    }
  }

  body += `<div class="events">` +
    order.events.map((e) =>
      `<div class="ev"><span class="t">${esc(e.time)}</span>${esc(e.message)}</div>`
    ).join("") + `</div>`;

  return `<div class="order">
    <div class="order-head">
      <span class="oid">${esc(order.order_id)}</span>
      <span class="badge ${esc(order.status)}">${STATUS_LABEL[order.status] || order.status}</span>
      <span class="cap-info">创建 ${esc(order.created_at)}${order.finished_at ? " · 结束 " + esc(order.finished_at) : ""}</span>
      <span class="actions">${headActions.join("")}</span>
    </div>
    <div class="order-body">${body}</div>
  </div>`;
}

function render(state) {
  renderCapacity(state);
  const wrap = document.getElementById("orders");
  if (!state.orders.length) {
    wrap.innerHTML = `<div class="empty">暂无工单，在上方录入后接单。</div>`;
    return;
  }
  // newest first
  wrap.innerHTML = state.orders.slice().reverse().map(renderOrder).join("");
}

// ------------------------------------------------------------------ polling
async function refresh() {
  try {
    const { payload } = await api("/api/state");
    render(payload);
  } catch (err) {
    console.error("state refresh failed", err);
  }
}
setInterval(refresh, 1000);
refresh();

// ------------------------------------------------------------------- events
document.addEventListener("click", async (ev) => {
  const btn = ev.target.closest("button[data-act]");
  if (!btn) return;
  const act = btn.dataset.act;

  if (act === "set-cap") {
    const machine = btn.dataset.machine;
    const value = Number(document.getElementById(`cap-${machine}`).value);
    const { ok, payload } = await api("/api/capacity", {
      method: "POST",
      body: JSON.stringify({ machine, capacity: value }),
    });
    if (!ok) {
      setFormMsg(payload.error || "容量保存失败", true);
    } else {
      setFormMsg(`${machine} 台账容量已更新为 ${value}`, false);
      render(payload.state);
    }
    return;
  }

  if (act === "resume") {
    const { ok, payload } = await api(`/api/orders/${btn.dataset.oid}/resume`, {
      method: "POST",
      body: "{}",
    });
    if (!ok) setFormMsg(payload.error || "继续失败", true);
    else refresh();
    return;
  }

  if (act === "arm-fail") {
    const card = btn.closest(".order");
    const machine = card.querySelector('[data-role="fail-machine"]').value;
    if (!machine) {
      setFormMsg("请先选择要模拟失败的执行器", true);
      return;
    }
    const { ok, payload } = await api(`/api/orders/${btn.dataset.oid}/fail`, {
      method: "POST",
      body: JSON.stringify({ machine }),
    });
    if (!ok) setFormMsg(payload.error || "设置失败模拟失败", true);
    else {
      setFormMsg("已设置失败模拟，点击「继续执行」后另一台先完成、该机失败", false);
      refresh();
    }
    return;
  }

  if (act === "fill-scenario") {
    document.getElementById("quota").value = 1;
    document.getElementById("cap-M1").value = 0;
    document.getElementById("cap-M2").value = 1;
    document.getElementById("alarms-M1").value = "";
    document.getElementById("alarms-M2").value = "A001,D07\nA002,D07";
    document.getElementById("ledger-M1").value = "D07,甲班";
    document.getElementById("ledger-M2").value = "";
    setFormMsg("已填入题设复现场景：先点两台「保存」容量（0 / 1），再接单", false);
    return;
  }

  if (act === "admin-exit") {
    if (!window.confirm("让网页进程立即退出？M1/M2 执行器会照常运行；用原数据卷重启网页后可恢复。")) {
      return;
    }
    try {
      await api("/api/admin/exit?delay=0.2", { method: "POST", body: "{}" });
    } catch (_) {
      // the process exits before/while responding; network failure is expected
    }
    setFormMsg("网页进程已退出；执行器继续运行，请用原数据卷重启网页容器/进程。", true);
    return;
  }
});

document.getElementById("submit-order").addEventListener("click", async () => {
  const quota = Number(document.getElementById("quota").value);
  const payload = {
    quota,
    pause_after_load: document.getElementById("pause-after-load").checked,
    alarms: {},
    ledger: {},
  };
  for (const m of MACHINES) {
    payload.alarms[m] = document.getElementById(`alarms-${m}`).value;
    payload.ledger[m] = document.getElementById(`ledger-${m}`).value;
  }
  const resp = await api("/api/orders", {
    method: "POST",
    body: JSON.stringify(payload),
  });
  if (resp.ok) {
    setFormMsg(`工单 ${resp.payload.order_id} 已接单并按装载位置预留容量`, false);
  } else {
    setFormMsg(
      `工单 ${resp.payload.order_id || ""}：${resp.payload.reject_reason || resp.payload.error || "接单失败"}`,
      true
    );
  }
  if (resp.payload.state) render(resp.payload.state);
});
