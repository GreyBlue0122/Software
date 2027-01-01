const state = { token: localStorage.getItem("ssd_admin") || "", tab: "buildings", admin: null };
const STATUS = {
  pending_accept: "待接单", accepted: "已接单", picked_up: "已取餐", delivered: "已送达",
  appealing: "申诉中", completed: "已完成", closed: "已关闭", withdrawn: "已撤回",
};
const ESCROW = {
  frozen: "已冻结", frozen_pending_arbitration: "冻结待裁定", settled: "已解冻结算", refunded: "已原路退回",
};
const FLOW = {
  freeze: "冻结", unfreeze: "解冻", refund: "退回", recharge: "充值",
  withdraw: "提现", adjustment: "调账", reversal: "冲正",
};
const root = document.getElementById("root");

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[ch]));
}

function isLocalFileUrl(url) {
  return /^\/api\/v1\/files\/file_[0-9a-f]+$/.test(url || "");
}

async function authUrl(url) {
  if (!isLocalFileUrl(url)) return "";
  const res = await fetch(url, { headers: { Authorization: "Bearer " + state.token } });
  if (!res.ok) return "";
  return URL.createObjectURL(await res.blob());
}

function toast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  setTimeout(() => el.classList.add("hidden"), 2200);
}
function idem() { return crypto.randomUUID ? crypto.randomUUID() : String(Date.now()); }

async function api(path, options = {}) {
  const headers = Object.assign({ "Content-Type": "application/json" }, options.headers || {});
  if (state.token) headers.Authorization = "Bearer " + state.token;
  if (options.idem) headers["Idempotency-Key"] = idem();
  const res = await fetch(path, { ...options, headers });
  const body = await res.json().catch(() => ({ message: "响应无法解析" }));
  if (!res.ok || body.code !== 0) throw new Error(body.message || "请求失败");
  return body.data;
}

function loginView() {
  root.innerHTML = `<div class="login">
    <h2>平台管理员登录</h2>
    <p class="muted">独立入口，预制静态账号，不开放注册。管理员不参与下单接单。</p>
    <p>工号 / 姓名</p><input id="account" value="A001" />
    <p>密码</p><input id="password" type="password" value="admin123" />
    <p><button class="primary" id="loginBtn">登录管理端</button></p>
    <p class="muted"><a href="/">返回学生端</a></p>
  </div>`;
  document.getElementById("loginBtn").onclick = async () => {
    try {
      const data = await api("/api/v1/admin/auth/login", {
        method: "POST",
        body: JSON.stringify({ account: document.getElementById("account").value, password: document.getElementById("password").value }),
      });
      state.token = data.access_token;
      state.admin = data.admin;
      localStorage.setItem("ssd_admin", state.token);
      shell();
    } catch (e) { toast(e.message); }
  };
}

function shell() {
  root.innerHTML = `<div class="layout">
    <aside>
      <h1>顺手带管理端</h1>
      <p>${state.admin ? state.admin.name + " · " + state.admin.employee_no : "运营治理"}</p>
      <button data-tab="buildings">楼栋白名单</button>
      <button data-tab="students">身份审核</button>
      <button data-tab="appeals">申诉裁定</button>
      <button data-tab="orders">全平台订单</button>
      <button data-tab="flows">交易流水</button>
      <button data-tab="adjust">人工调账</button>
      <button id="logout">退出</button>
    </aside>
    <main id="main"></main>
  </div>`;
  document.querySelectorAll("aside button[data-tab]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.tab === state.tab);
    btn.onclick = () => { state.tab = btn.dataset.tab; shell(); };
  });
  document.getElementById("logout").onclick = () => {
    state.token = ""; localStorage.removeItem("ssd_admin"); loginView();
  };
  renderMain();
}

async function renderMain() {
  const main = document.getElementById("main");
  try {
    if (state.tab === "buildings") return renderBuildings(main);
    if (state.tab === "students") return renderStudents(main);
    if (state.tab === "appeals") return renderAppeals(main);
    if (state.tab === "orders") return renderOrders(main);
    if (state.tab === "flows") return renderFlows(main);
    if (state.tab === "adjust") return renderAdjust(main);
  } catch (e) { toast(e.message); }
}

async function renderBuildings(main) {
  const data = await api("/api/v1/admin/buildings");
  main.innerHTML = `<div class="card"><h2>楼栋白名单</h2>
    <p class="muted">停用后禁止新绑定、新发布、新接单；进行中订单继续履约。</p>
    <div class="row"><input id="bname" placeholder="例如：朋园8号楼" /><button class="primary" id="addB">新增楼栋</button></div>
    <table><thead><tr><th>名称</th><th>状态</th><th>操作</th></tr></thead>
    <tbody>${data.items.map((b) => `<tr>
      <td>${esc(b.name)}</td><td>${b.status === "enabled" ? "启用" : "停用"}</td>
      <td>
        <button class="ghost" data-edit="${esc(b.building_id)}" data-name="${esc(b.name)}">编辑</button>
        ${b.status === "enabled" ? `<button class="ghost" data-off="${esc(b.building_id)}">停用</button>` : ""}
      </td>
    </tr>`).join("")}</tbody></table></div>`;
  document.getElementById("addB").onclick = async () => {
    try { await api("/api/v1/admin/buildings", { method: "POST", body: JSON.stringify({ name: document.getElementById("bname").value }) }); renderBuildings(main); }
    catch (e) { toast(e.message); }
  };
  document.querySelectorAll("[data-off]").forEach((btn) => btn.onclick = async () => {
    const reason = prompt("停用原因（可选）", "暂停本楼新代取");
    if (reason === null) return;
    try {
      const data = await api(`/api/v1/admin/buildings/${btn.dataset.off}/disable`, {
        method: "POST",
        body: JSON.stringify({ reason }),
      });
      toast(`已停用，进行中 ${data.affected_in_progress_orders} 笔订单仍可履约`);
      renderBuildings(main);
    } catch (e) { toast(e.message); }
  });
  document.querySelectorAll("[data-edit]").forEach((btn) => btn.onclick = async () => {
    const name = prompt("新的楼栋名称", btn.dataset.name);
    if (!name) return;
    try { await api(`/api/v1/admin/buildings/${btn.dataset.edit}`, { method: "PUT", body: JSON.stringify({ name }) }); renderBuildings(main); }
    catch (e) { toast(e.message); }
  });
}

async function renderStudents(main) {
  const data = await api("/api/v1/admin/students");
  const buildings = await api("/api/v1/admin/buildings");
  main.innerHTML = `<div class="card"><h2>MVP 人工审核</h2>
    <table><thead><tr><th>学生</th><th>账号</th><th>状态</th><th>楼栋</th><th>操作</th></tr></thead>
    <tbody>${data.items.map((s) => `<tr>
      <td>${esc(s.name)}<div class="muted">${esc(s.user_id)}</div></td>
      <td>${esc(s.campus_account)}</td>
      <td>${esc(s.verify_status)}</td>
      <td>${esc(s.building_name || s.claimed_building_id || "—")}</td>
      <td>${s.verify_status !== "verified" ? `<button class="primary" data-ok="${s.user_id}" data-b="${s.claimed_building_id || ""}">通过</button>
        <button class="ghost" data-no="${s.user_id}">驳回</button>` : "已认证"}</td>
    </tr>`).join("")}</tbody></table>
    <p class="muted">启用楼栋：${buildings.items.filter((b) => b.status === "enabled").map((b) => b.name).join("、")}</p>
    </div>`;
  document.querySelectorAll("[data-ok]").forEach((btn) => btn.onclick = async () => {
    try {
      await api(`/api/v1/admin/students/${btn.dataset.ok}/verify`, {
        method: "POST",
        body: JSON.stringify({ decision: "approve", building_id: btn.dataset.b || buildings.items.find((b) => b.status === "enabled").building_id }),
      });
      toast("已通过"); renderStudents(main);
    } catch (e) { toast(e.message); }
  });
  document.querySelectorAll("[data-no]").forEach((btn) => btn.onclick = async () => {
    try {
      await api(`/api/v1/admin/students/${btn.dataset.no}/verify`, { method: "POST", body: JSON.stringify({ decision: "reject", remark: "学籍信息不符" }) });
      renderStudents(main);
    } catch (e) { toast(e.message); }
  });
}

async function renderAppeals(main) {
  const data = await api("/api/v1/admin/appeals");
  main.innerHTML = `<div class="card"><h2>申诉裁定队列</h2>
    <table><thead><tr><th>申诉</th><th>订单</th><th>楼栋</th><th>原因</th><th>状态</th><th></th></tr></thead>
    <tbody>${data.items.map((a) => `<tr>
      <td>${esc(a.appeal_id)}</td><td>${esc(a.order_id)}</td><td>${esc(a.building_name)}</td>
      <td>${a.reason === "not_delivered" ? "没送到门口" : "送错餐"}</td>
      <td>${esc(a.status)}</td>
      <td><button class="ghost" data-a="${a.appeal_id}">查阅证据</button></td>
    </tr>`).join("") || `<tr><td colspan="6">暂无申诉</td></tr>`}</tbody></table></div>
    <div id="appealDetail"></div>`;
  document.querySelectorAll("[data-a]").forEach((btn) => btn.onclick = () => openAppeal(btn.dataset.a));
}

async function openAppeal(id) {
  const a = await api(`/api/v1/admin/appeals/${id}`);
  const box = document.getElementById("appealDetail");
  const o = a.order;
  const initialPhotos = [];
  for (const url of a.initial_attachments || []) initialPhotos.push(await authUrl(url));
  const deliveryPhoto = await authUrl(o.delivery_photo_url);
  const supplementBlocks = [];
  for (const s of a.supplements || []) {
    const pics = [];
    for (const url of s.attachments || []) pics.push(await authUrl(url));
    supplementBlocks.push(`<p>${esc(s.submitter_role)}：${esc(s.statement)}</p>${pics.filter(Boolean).map((src) => `<img class="photo" src="${src}" />`).join("")}`);
  }
  box.innerHTML = `<div class="card">
    <h3>证据链 ${esc(a.appeal_id)}</h3>
    <p>原因：${esc(a.reason)} · ${esc(a.description)}</p>
    <p>发布人 ${esc(o.publisher_name)} / 接单人 ${esc(o.taker_name || "—")} · 悬赏 ¥${esc(o.reward_amount)}</p>
    <p>取餐点 ${esc(o.pickup_point)} · 凭证 ${esc(o.pickup_proof)} · 寝室 ${esc(o.dorm_room)}</p>
    <p><b>首次申诉证据</b></p>
    ${initialPhotos.filter(Boolean).map((src) => `<img class="photo" src="${src}" />`).join("") || "<p class='muted'>无首次附件</p>"}
    ${deliveryPhoto ? `<p><b>送达照片</b></p><img class="photo" src="${deliveryPhoto}" />` : "<p class='muted'>无送达照片</p>"}
    <p><b>时间轴</b></p>
    ${(a.timeline || []).map((t) => `<p>${esc(t.created_at)} · ${esc(t.from_status || "—")} → ${esc(t.to_status)} · ${esc(t.remark || "")}</p>`).join("")}
    <p><b>补充陈述与附件</b></p>
    ${supplementBlocks.join("") || "<p class='muted'>无</p>"}
    ${a.status !== "resolved" ? `
      <p>裁定理由</p><textarea id="reason"></textarea>
      <div class="row" style="margin-top:8px">
        <button class="primary" id="payTaker">裁定付给代取方</button>
        <button class="ghost" id="refundPub">裁定退回发布人</button>
        <button class="ghost" id="needMore">要求补充材料</button>
      </div>` : `<p>已裁定：${esc(a.resolution.result)} · ${esc(a.resolution.reason)}</p>`}
  </div>`;
  if (a.status === "resolved") return;
  document.getElementById("payTaker").onclick = () => resolve(id, "pay_taker");
  document.getElementById("refundPub").onclick = () => resolve(id, "refund_publisher");
  document.getElementById("needMore").onclick = async () => {
    try {
      await api(`/api/v1/admin/appeals/${id}/request-supplement`, { method: "POST", body: JSON.stringify({ instruction: document.getElementById("reason").value || "请补充门口现场说明", target: "both" }) });
      toast("已要求补充"); openAppeal(id);
    } catch (e) { toast(e.message); }
  };
}

async function resolve(id, resolution) {
  try {
    await api(`/api/v1/admin/appeals/${id}/resolve`, {
      method: "POST", idem: true,
      body: JSON.stringify({ result: resolution, reason: document.getElementById("reason").value }),
    });
    toast("裁定完成");
    renderAppeals(document.getElementById("main"));
  } catch (e) { toast(e.message); }
}

async function renderOrders(main) {
  const data = await api("/api/v1/admin/orders");
  main.innerHTML = `<div class="card"><h2>全平台订单</h2>
    <table><thead><tr><th>订单</th><th>楼栋</th><th>发布/接单</th><th>状态</th><th>资金</th><th>悬赏</th></tr></thead>
    <tbody>${data.items.map((o) => `<tr>
      <td>${esc(o.order_id)}</td><td>${esc(o.building_name)}</td>
      <td>${esc(o.publisher_name || "")} / ${esc(o.taker_name || "—")}</td>
      <td>${STATUS[o.status] || o.status}</td><td>${ESCROW[o.escrow_status] || o.escrow_status}</td><td>¥${o.reward_amount}</td>
    </tr>`).join("") || `<tr><td colspan="6">暂无订单</td></tr>`}</tbody></table></div>`;
}

async function renderFlows(main) {
  const data = await api("/api/v1/admin/fund-flows");
  main.innerHTML = `<div class="card"><h2>交易资金流水</h2>
    <table><thead><tr><th>时间</th><th>用户</th><th>类型</th><th>金额</th><th>状态</th><th>备注</th></tr></thead>
    <tbody>${data.items.map((f) => `<tr>
      <td>${esc(f.occurred_at)}</td><td>${esc(f.owner_name)}</td><td>${FLOW[f.flow_type] || f.flow_type}</td>
      <td>¥${esc(f.signed_amount || f.amount)}</td><td>${esc(f.status)}</td><td>${esc(f.remark || "")}</td>
    </tr>`).join("")}</tbody></table></div>`;
}

async function renderAdjust(main) {
  const students = await api("/api/v1/admin/students");
  main.innerHTML = `<div class="card"><h2>人工调账</h2>
    <p class="muted">必须走流水留痕，禁止直接改余额。</p>
    <p>学生</p><select id="sid">${students.items.map((s) => `<option value="${esc(s.user_id)}">${esc(s.name)} · ${esc(s.campus_account)}</option>`).join("")}</select>
    <p>方向</p><select id="dir"><option value="increase">增加</option><option value="decrease">扣减</option></select>
    <p>金额</p><input id="amt" value="1.00" />
    <p>原因</p><input id="why" value="演示补偿" />
    <p><button class="primary" id="adjBtn">提交调账</button></p>
  </div>`;
  document.getElementById("adjBtn").onclick = async () => {
    try {
      const data = await api("/api/v1/admin/wallet/adjust", {
        method: "POST", idem: true,
        body: JSON.stringify({
          student_id: document.getElementById("sid").value,
          direction: document.getElementById("dir").value,
          amount: document.getElementById("amt").value,
          reason: document.getElementById("why").value,
        }),
      });
      toast("调账后余额 ¥" + data.balance_after);
    } catch (e) { toast(e.message); }
  };
}

if (state.token) {
  state.admin = { name: "平台管理员", employee_no: "A001" };
  shell();
} else loginView();
