const $ = (sel) => document.querySelector(sel);

let currentPendingItemId = null;
let lastState = null; // 最近一次 /api/state，用于分装台显示服务端入账进度

function showMsg(text, isError) {
  const el = $("#msg");
  el.textContent = text;
  el.className = "msg " + (isError ? "err" : "ok");
  el.hidden = false;
}

function esc(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

async function api(path, body) {
  const opt = body === undefined
    ? {}
    : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  const resp = await fetch(path, opt);
  const data = await resp.json().catch(() => ({ ok: false, error: "响应解析失败" }));
  if (!resp.ok || data.ok === false) {
    throw new Error(data.error || `请求失败（${resp.status}）`);
  }
  return data;
}

const BAG_STATE = { available: "在库", planned: "已入方案", picked: "已领待报", reported: "已入桶" };
const ITEM_STATE = { waiting: "待领", picked: "已领待报", reported: "已入桶" };

// ---------- 分装台：份额与单据存 localStorage，同浏览器各标签页共用 ----------

const LS_SHARE = "glaze.share";
const lsSlipsKey = (token) => "glaze.slips." + token;

function loadShare() {
  try { return JSON.parse(localStorage.getItem(LS_SHARE)); } catch { return null; }
}
function saveShare(share) {
  if (share) localStorage.setItem(LS_SHARE, JSON.stringify(share));
  else localStorage.removeItem(LS_SHARE);
}
function loadSlips(token) {
  try { return JSON.parse(localStorage.getItem(lsSlipsKey(token))) || []; } catch { return []; }
}
function saveSlips(token, slips) {
  localStorage.setItem(lsSlipsKey(token), JSON.stringify(slips));
}

function serverShare(st, token) {
  if (!st || !st.dispense) return null;
  for (const b of st.dispense) {
    const hit = (b.shares || []).find((s) => s.token === token);
    if (hit) return hit;
  }
  return null;
}

function renderStation() {
  const share = loadShare();
  $("#station-card").hidden = !share;
  if (!share) return;

  const slips = loadSlips(share.token); // 每次重读，标签页之间共用同一份
  const used = slips.reduce((a, s) => a + s.grams, 0);
  const left = share.grams - used;
  const srv = serverShare(lastState, share.token);

  $("#station-state").textContent = share.closed ? "（已关台停开）" : "";
  $("#share-info").innerHTML = `
    <table class="kv">
      <tr><th>份额凭据</th><td class="seal">${esc(share.token)}</td></tr>
      <tr><th>预留克数</th><td>${share.grams} 克</td></tr>
      <tr><th>本台已开单</th><td>${slips.length} 张 / ${used} 克（剩余可开 ${left} 克）</td></tr>
      ${srv ? `<tr><th>服务端已入账</th><td>${srv.posted_count} 张 / ${srv.posted_grams} 克</td></tr>` : ""}
      ${share.closed ? `<tr><th>关台退回</th><td>${share.returned} 克（立即可供别台预留）</td></tr>` : ""}
      ${srv && share.closed ? `<tr><th>待补克数</th><td>${srv.pending_grams} 克</td></tr>` : ""}
    </table>`;

  $("#slip-form").hidden = share.closed;
  $("#close-btn").hidden = share.closed;
  $("#slips-table").hidden = slips.length === 0;
  $("#slips-table tbody").innerHTML = slips.map((s, i) => `
    <tr>
      <td>${s.seq}</td><td>${esc(s.work_order)}</td><td>${s.grams}</td>
      <td>${s.posted ? "已入账" : "待补账"}</td>
      <td>${s.posted ? "" : `<button data-post="${i}">补账</button>`}</td>
    </tr>`).join("");
  document.querySelectorAll("[data-post]").forEach((btn) => {
    btn.onclick = () => postSlip(Number(btn.dataset.post));
  });

  $("#close-info").innerHTML = share.closed
    ? `<p class="warn">已关台：共 ${slips.length} 张 / ${used} 克，退回 ${share.returned} 克。
       未入账的原单仍可逐张乱序补账。</p>`
    : "";
}

async function postSlip(idx) {
  const share = loadShare();
  if (!share) return;
  const slips = loadSlips(share.token);
  const slip = slips[idx];
  if (!slip || slip.posted) return;
  try {
    const r = await api("/api/dispense/slip", {
      share_token: share.token, ref: slip.ref, seq: slip.seq,
      work_order: slip.work_order, grams: slip.grams,
    });
    slip.posted = true; // 重传也只入账一次，服务端按凭据幂等
    saveSlips(share.token, slips);
    showMsg(r.duplicate ? `单 #${slip.seq} 服务端已有记录，只入账一次` : `单 #${slip.seq} 已入账`, false);
  } catch (e) {
    showMsg(`单 #${slip.seq} 补账失败：${e.message}`, true);
  }
  refresh();
}

function renderDispense(dispense) {
  $("#dispense-card").hidden = dispense.length === 0;
  $("#dispense-barrels").innerHTML = dispense.map((b) => `
    <h3>桶 #${b.barrel_id}（合格签 ${esc(b.seal_token)}）</h3>
    <table>
      <thead><tr><th>桶内实重</th><th>预留中</th><th>已发</th><th>可预留</th><th>关台后待补</th></tr></thead>
      <tbody><tr>
        <td>${b.total_weight} 克</td><td>${b.reserved_open} 克</td><td>${b.issued} 克</td>
        <td><b>${b.available} 克</b></td><td>${b.pending_post} 克</td>
      </tr></tbody>
    </table>
    ${b.shares.length ? `<table>
      <thead><tr><th>份额凭据</th><th>预留</th><th>状态</th><th>实发/退回</th><th>已入账</th><th></th></tr></thead>
      <tbody>${b.shares.map((s) => `
        <tr>
          <td>${esc(s.token)}</td><td>${s.grams}</td>
          <td>${s.status === "OPEN" ? "分装中" : "已关台"}</td>
          <td>${s.status === "OPEN" ? "—" : `${s.issued_grams} / 退 ${s.returned_grams}`}</td>
          <td>${s.posted_count} 张 / ${s.posted_grams} 克${s.status !== "OPEN" && s.pending_grams > 0 ? `（待补 ${s.pending_grams} 克）` : ""}</td>
          <td>${s.status === "OPEN" ? `<button data-bind="${esc(s.token)}" data-grams="${s.grams}" data-barrel="${b.barrel_id}">绑定到本台</button>` : ""}</td>
        </tr>`).join("")}
      </tbody>
    </table>` : ""}
  `).join("");
  document.querySelectorAll("[data-bind]").forEach((btn) => {
    btn.onclick = () => {
      saveShare({ token: btn.dataset.bind, grams: Number(btn.dataset.grams),
                  barrel_id: Number(btn.dataset.barrel), closed: false, returned: 0 });
      showMsg("已绑定份额到本浏览器（各标签页共用）", false);
      renderStation();
    };
  });
}

async function refresh() {
  let st;
  try {
    st = await api("/api/state");
  } catch (e) {
    // 离线：页面与静态资源由 Service Worker 缓存，分装台凭本地份额继续开单
    $("#barrel-info").innerHTML = `<p class="warn">离线中：${esc(e.message)}。分装台仍可开单，回连后关台、补账。</p>`;
    renderStation();
    return;
  }
  lastState = st;
  const barrel = st.barrel;

  $("#new-barrel-card").hidden = !!(barrel && barrel.status === "OPEN");
  $("#bags-card").hidden = !barrel || barrel.status !== "OPEN";
  $("#plan-card").hidden = !barrel || barrel.status !== "OPEN";
  $("#pick-card").hidden = !barrel || barrel.status !== "OPEN";
  $("#seal-card").hidden = !barrel;
  $("#log-card").hidden = !barrel || st.reported_log.length === 0;

  if (!barrel) {
    $("#barrel-info").innerHTML = "<p>尚未建桶。</p>";
  } else {
    const pct = barrel.current_percent === null ? "—" : barrel.current_percent + "%";
    $("#barrel-info").innerHTML = `
      <table class="kv">
        <tr><th>状态</th><td>${barrel.status === "OPEN" ? "调配中" : "已封桶"}</td></tr>
        <tr><th>桶内总重</th><td>${barrel.total_weight} 克（上限 ${barrel.weight_cap} 克）</td></tr>
        <tr><th>色料重</th><td>${barrel.colorant_weight} 克</td></tr>
        <tr><th>当前色料比</th><td>${pct}（目标 ${barrel.target_percent}%，${barrel.ratio_ok ? "已达标" : "未达标"}）</td></tr>
        ${barrel.seal_token ? `<tr><th>合格签</th><td class="seal">${barrel.seal_token}</td></tr>` : ""}
      </table>`;

    $("#bags-stats").textContent = `（${st.bag_count}/28 袋，合计 ${st.bag_weight_sum}/10000 克）`;
    $("#bags-table tbody").innerHTML = st.bags.map(b => `
      <tr>
        <td>${esc(b.code)}</td><td>${b.total_weight}</td><td>${b.colorant_weight}</td>
        <td>${BAG_STATE[b.state] || b.state}</td>
        <td>${b.state === "available" ? `<button data-del="${b.id}">删除</button>` : ""}</td>
      </tr>`).join("");
    document.querySelectorAll("[data-del]").forEach(btn => {
      btn.onclick = async () => {
        try { await api(`/api/bags/${btn.dataset.del}/delete`, {}); showMsg("已删除", false); }
        catch (e) { showMsg(e.message, true); }
        refresh();
      };
    });

    const plan = st.plan;
    if (plan) {
      const done = plan.items.filter(i => i.state === "reported").length;
      $("#plan-info").innerHTML = `
        <p>方案 #${plan.id}：增重 ${plan.added_weight} 克，共 ${plan.items.length} 袋，已入桶 ${done} 袋。</p>
        <ol>${plan.items.map(i => `
          <li>袋 ${esc(i.code)}（标称 ${i.total_weight} 克 / 色料 ${i.colorant_weight} 克）— ${ITEM_STATE[i.state]}
            ${i.state === "reported" ? `（实称 ${i.actual_total} 克 / ${i.actual_colorant} 克）` : ""}</li>`).join("")}
        </ol>`;
    } else {
      $("#plan-info").innerHTML = "<p class='muted'>尚无方案，请点击“计算方案”。</p>";
    }

    currentPendingItemId = st.pending ? st.pending.item_id : null;
    $("#pending-info").innerHTML = st.pending
      ? `<p class="warn">袋 ${esc(st.pending.code)} 已领出，待实称上报；上报前暂停领料。</p>`
      : "";
    $("#report-form").hidden = !st.pending;

    $("#seal-info").innerHTML = barrel.seal_token
      ? `<p class="seal">已封桶，合格签：${barrel.seal_token}（${barrel.sealed_at}）</p>` : "";

    $("#log-table tbody").innerHTML = st.reported_log.map(r => `
      <tr><td>${esc(r.code)}</td><td>${r.actual_total}</td><td>${r.actual_colorant}</td><td>${r.reported_at}</td></tr>`).join("");
  }

  renderDispense(st.dispense || []);
  renderStation();
}

$("#barrel-form").onsubmit = async (e) => {
  e.preventDefault();
  const f = e.target;
  try {
    await api("/api/barrel", {
      total_weight: +f.total_weight.value,
      colorant_weight: +f.colorant_weight.value,
      weight_cap: +f.weight_cap.value,
      target_percent: +f.target_percent.value,
    });
    showMsg("建桶成功", false); f.reset();
  } catch (err) { showMsg(err.message, true); }
  refresh();
};

$("#bag-form").onsubmit = async (e) => {
  e.preventDefault();
  const f = e.target;
  try {
    await api("/api/bags", {
      code: f.code.value,
      total_weight: +f.total_weight.value,
      colorant_weight: +f.colorant_weight.value,
    });
    showMsg("已录入", false); f.reset();
  } catch (err) { showMsg(err.message, true); }
  refresh();
};

$("#plan-btn").onclick = async () => {
  try {
    const r = await api("/api/plan", {});
    showMsg(`方案已生成：增重 ${r.added_weight} 克，袋号 ${r.bag_codes.join("、") || "（无需加袋）"}`, false);
  } catch (err) { showMsg(err.message, true); }
  refresh();
};

$("#pick-btn").onclick = async () => {
  try {
    const r = await api("/api/pick", {});
    showMsg(`领到袋 ${r.code}（标称 ${r.nominal_total} 克 / 色料 ${r.nominal_colorant} 克），请实称上报`, false);
  } catch (err) { showMsg(err.message, true); }
  refresh();
};

$("#report-form").onsubmit = async (e) => {
  e.preventDefault();
  const f = e.target;
  try {
    const r = await api("/api/report", {
      item_id: currentPendingItemId,
      actual_total: +f.actual_total.value,
      actual_colorant: +f.actual_colorant.value,
    });
    showMsg(r.duplicate ? "重报已忽略，只记账一次" : "已入桶记账", false);
    f.reset();
  } catch (err) { showMsg(err.message, true); }
  refresh();
};

$("#seal-btn").onclick = async () => {
  try {
    const r = await api("/api/seal", {});
    showMsg(`封桶完成，合格签：${r.seal_token}`, false);
  } catch (err) { showMsg(err.message, true); }
  refresh();
};

// ---------- 分装：预留 / 开单 / 关台 ----------

$("#reserve-form").onsubmit = async (e) => {
  e.preventDefault();
  const f = e.target;
  try {
    const r = await api("/api/reserve", {
      seal_token: f.seal_token.value.trim(),
      grams: +f.grams.value,
    });
    saveShare({ token: r.share_token, grams: r.grams, barrel_id: r.barrel_id,
                closed: false, returned: 0 });
    $("#reserve-result").innerHTML =
      `<p class="seal">已预留 ${r.grams} 克，份额凭据 ${esc(r.share_token)}（本浏览器各标签页共用）</p>`;
    showMsg("预留成功，份额已绑定到本台", false);
    f.reset();
  } catch (err) { showMsg(err.message, true); }
  refresh();
};

$("#slip-form").onsubmit = (e) => {
  e.preventDefault();
  const f = e.target;
  const share = loadShare();
  if (!share) { showMsg("请先预留或绑定份额", true); return; }
  if (share.closed) { showMsg("已关台停开，不能再开单", true); return; }
  const workOrder = f.work_order.value.trim();
  const grams = Number(f.grams.value);
  if (!workOrder || workOrder.length > 64) { showMsg("工单号必填且不超过 64 个字符", true); return; }
  if (!Number.isInteger(grams) || grams < 1) { showMsg("实际克数必须为正整数", true); return; }
  const slips = loadSlips(share.token); // 重读：各标签页共用同一份额度
  if (slips.length >= 2048) { showMsg("每份额度最多开 2048 张单", true); return; }
  const used = slips.reduce((a, s) => a + s.grams, 0);
  if (used + grams > share.grams) {
    showMsg(`合计不能超领：已开 ${used} 克，本单 ${grams} 克，预留仅 ${share.grams} 克`, true);
    return;
  }
  slips.push({ ref: crypto.randomUUID(), seq: slips.length + 1,
               work_order: workOrder, grams, posted: false });
  saveSlips(share.token, slips);
  showMsg(`已开单 #${slips.length}（离线也有效，回连后补账）`, false);
  f.reset();
  renderStation();
};

$("#close-btn").onclick = async () => {
  const share = loadShare();
  if (!share || share.closed) return;
  const slips = loadSlips(share.token);
  const total = slips.reduce((a, s) => a + s.grams, 0);
  try {
    // 关台只传汇总：张数 + 总克数，请求体远小于 1 KiB
    const r = await api("/api/dispense/close", {
      share_token: share.token, slip_count: slips.length, total_grams: total,
    });
    share.closed = true;
    share.returned = r.returned_grams;
    saveShare(share);
    showMsg(r.duplicate ? "重复关台已忽略，未用克数只退一次"
                        : `已关台停开，退回 ${r.returned_grams} 克（立即可供别台预留）`, false);
  } catch (err) { showMsg(err.message, true); }
  refresh();
};

$("#unbind-btn").onclick = () => {
  saveShare(null);
  showMsg("已解绑本台份额（本地未入账单据保留在浏览器中）", false);
  renderStation();
};

// 同浏览器其他标签页开单/补账后，本页跟着刷新（份额共用）
window.addEventListener("storage", () => renderStation());
window.addEventListener("online", () => refresh());

if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/sw.js").catch(() => {});
}

refresh();
