const STATUS = {
  pending_accept: "待接单", accepted: "已接单", picked_up: "已取餐", delivered: "已送达",
  appealing: "申诉中", completed: "已完成", closed: "已关闭", withdrawn: "已撤回",
};
const ESCROW = {
  pending_freeze: "待冻结",
  freeze_failed: "冻结失败",
  frozen: "已冻结",
  frozen_pending_arbitration: "冻结待裁定",
  settled: "已解冻结算",
  refunded: "已原路退回",
};
const NOTIFY_TYPE_LABEL = {
  order_accepted: "接单通知",
  picked_up: "取餐通知",
  delivered: "送达通知",
  timeout_closed: "超时关闭提示",
  appeal_and_resolution: "申诉与裁定通知",
  withdrawal_result: "提现结果通知",
};
const OPERATOR_TYPE_LABEL = {
  student: "学生",
  admin: "管理员",
  system: "系统",
};
const GROUP_STATUS_OPTIONS = {
  in_progress: [
    { value: "", label: "全部" },
    { value: "pending_accept", label: "待接单" },
    { value: "accepted", label: "已接单" },
    { value: "picked_up", label: "已取餐" },
  ],
  pending_confirmation: [
    { value: "", label: "全部" },
    { value: "delivered", label: "已送达" },
    { value: "appealing", label: "申诉中" },
  ],
  history: [
    { value: "", label: "全部" },
    { value: "completed", label: "已完成" },
    { value: "closed", label: "已关闭" },
    { value: "withdrawn", label: "已撤回" },
  ],
};
const state = {
  token: localStorage.getItem("ssd_token") || "",
  me: null,
  tab: "pool",
  view: "login",
  orderId: null,
  poolSort: "remaining_time_asc",
  orderPerspective: "published",
  orderGroup: "in_progress",
  orderStatusFilter: "",
  inboxFilter: "all",
  lastNotifiedId: null,
};
let pageTimer = null;
const POOL_POLL_MS = 2000;
let poolPollTimer = null;
let poolFetchInFlight = false;
let poolBackoffMs = POOL_POLL_MS;
let poolPullStartY = null;

function clearPageTimers() {
  if (pageTimer !== null) {
    clearInterval(pageTimer);
    pageTimer = null;
  }
  stopPoolPolling();
}

function poolPageActive() {
  return Boolean(
    state.token && state.me && state.me.binding_completed
    && state.tab === "pool" && state.view === "pool"
    && $("tabs") && !$("tabs").classList.contains("hidden")
    && document.visibilityState === "visible"
  );
}

function stopPoolPolling() {
  if (poolPollTimer !== null) {
    clearTimeout(poolPollTimer);
    poolPollTimer = null;
  }
}

function schedulePoolPolling(delay = poolBackoffMs) {
  stopPoolPolling();
  if (!poolPageActive()) return;
  poolPollTimer = setTimeout(async () => {
    poolPollTimer = null;
    if (!poolPageActive()) return;
    if (!poolFetchInFlight) await refreshPoolQuiet();
    schedulePoolPolling();
  }, delay);
}

function updateInboxBadge(unreadCount) {
  const inbox = document.querySelector('#tabs button[data-tab="inbox"]');
  if (inbox) inbox.textContent = unreadCount ? `消息 ${unreadCount}` : "消息";
}

function formatTs(ts) {
  return String(ts || "").replace("T", " ").slice(0, 19);
}

function statusTagClass(status) {
  if (status === "completed") return "tag green";
  if (status === "closed" || status === "withdrawn" || status === "appealing") return "tag red";
  return "tag";
}

function notifyChannelText(n) {
  if (n.channel === "wechat_subscribe") return "微信订阅消息";
  return "站内信降级";
}

const $ = (id) => document.getElementById(id);
const app = $("app");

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

async function uploadImage(file, purpose) {
  const fd = new FormData();
  fd.append("file", file);
  fd.append("purpose", purpose);
  const res = await fetch("/api/v1/files/upload", { method: "POST", headers: { Authorization: "Bearer " + state.token }, body: fd });
  const body = await res.json();
  if (body.code !== 0) throw new Error(body.message);
  return body.data.url;
}

function toast(msg) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  setTimeout(() => el.classList.add("hidden"), 2400);
}

function idem() {
  return crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random();
}

async function api(path, options = {}) {
  const headers = Object.assign({ "Content-Type": "application/json" }, options.headers || {});
  if (state.token) headers.Authorization = "Bearer " + state.token;
  if (options.idem) headers["Idempotency-Key"] = idem();
  const res = await fetch(path, { ...options, headers });
  const body = await res.json().catch(() => ({ message: "响应无法解析" }));
  if (!res.ok || body.code !== 0) {
    const err = new Error(body.message || "请求失败");
    err.payload = body;
    throw err;
  }
  return body.data;
}

function setHeader(title, subtitle) {
  $("title").textContent = title;
  $("subtitle").textContent = subtitle || "";
}

function showTabs(show) {
  $("tabs").classList.toggle("hidden", !show);
  document.querySelectorAll("#tabs button").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.tab === state.tab);
  });
}

function remainText(sec) {
  if (sec == null) return "";
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  return `${m}分${String(s).padStart(2, "0")}秒`;
}

async function refreshMe() {
  if (!state.token) return;
  state.me = await api("/api/v1/students/me");
}

async function boot() {
  if (!state.token) {
    renderLogin();
    return;
  }
  try {
    await refreshMe();
    if (state.me.verify_status !== "verified") {
      renderWait();
      return;
    }
    if (!state.me.binding_completed) {
      renderBind();
      return;
    }
    renderTab();
  } catch (e) {
    state.token = "";
    localStorage.removeItem("ssd_token");
    renderLogin();
  }
}

function renderLogin() {
  showTabs(false);
  setHeader("顺手带", "先登录，再绑定本楼");
  state.view = "login";
  app.innerHTML = `
    <div class="login-hero">
      <h1>不用下楼，同楼顺手带</h1>
      <p class="muted">外卖到楼下后发布代取，本楼同学自愿接单送到寝室门口。平台不派单、不抽成。</p>
    </div>
    <div class="card">
      <label>校园账号</label>
      <input id="account" value="20230001" />
      <label>密码</label>
      <input id="password" type="password" value="123456" />
      <div class="actions">
        <button class="btn" id="loginBtn">登录</button>
      </div>
    </div>
    <div class="card">
      <p class="muted">演示账号（密码均为 123456）</p>
      <div class="demo-list">
        <button class="btn secondary" data-acc="20230001">张三 · 朋园3号楼 · 委托/代取</button>
        <button class="btn secondary" data-acc="20230002">李四 · 朋园3号楼 · 同楼接单</button>
        <button class="btn secondary" data-acc="20230003">王五 · 朋园5号楼 · 跨楼隔离对照</button>
        <button class="btn secondary" data-acc="20230004">赵六 · 审核中 · 未认证</button>
        <button class="btn secondary" data-acc="20230005">孙七 · 朋园7号楼 · 已认证待绑定（US-01）</button>
      </div>
      <p class="muted" style="margin-top:10px">管理端入口：<a href="/admin/">/admin/</a>　工号 A001 / admin123</p>
    </div>
    <div class="card">
      <p class="muted">首次使用可登记新账号，提交后进入人工审核。</p>
      <label>新账号</label><input id="newAccount" placeholder="学号" />
      <label>登录密码</label><input id="newPassword" type="password" placeholder="设置登录密码（至少 6 位）" />
      <label>姓名</label><input id="newName" placeholder="真实姓名" />
      <label>手机号</label><input id="newPhone" placeholder="用于订单联络（脱敏展示）" />
      <label>申报楼栋</label>
      <select id="newBuilding"></select>
      <div class="actions"><button class="btn ghost" id="regBtn">提交审核</button></div>
    </div>
  `;
  api("/api/v1/buildings/enabled").then((data) => {
    $("newBuilding").innerHTML = data.items.map((b) => `<option value="${esc(b.building_id)}">${esc(b.name)}</option>`).join("");
  });
  $("loginBtn").onclick = () => doLogin($("account").value, $("password").value);
  $("regBtn").onclick = async () => {
    const newAccount = $("newAccount").value.trim();
    const newPassword = $("newPassword").value.trim();
    const newName = $("newName").value.trim();
    const newPhone = $("newPhone").value.trim();
    if (!newAccount || !newPassword || !newName || !newPhone) {
      toast("请完整填写学号、密码、姓名与手机号");
      return;
    }
    if (newPassword.length < 6) {
      toast("登录密码长度至少 6 位");
      return;
    }
    try {
      const data = await api("/api/v1/auth/student/login", {
        method: "POST",
        body: JSON.stringify({
          campus_account: newAccount,
          credential: newPassword,
          name: newName,
          phone: newPhone,
          claimed_building_id: $("newBuilding").value,
        }),
      });
      state.token = data.access_token;
      localStorage.setItem("ssd_token", state.token);
      toast("已提交，等待管理员审核");
      boot();
    } catch (e) { toast(e.message); }
  };
  document.querySelectorAll("[data-acc]").forEach((btn) => {
    btn.onclick = () => doLogin(btn.dataset.acc, "123456");
  });
}

async function doLogin(account, password) {
  try {
    const data = await api("/api/v1/auth/student/login", {
      method: "POST",
      body: JSON.stringify({ campus_account: account, credential: password }),
    });
    state.token = data.access_token;
    state.tab = "pool";
    localStorage.setItem("ssd_token", state.token);
    if (data.building_verification && data.building_verification.message) {
      toast(data.building_verification.message);
    }
    boot();
  } catch (e) { toast(e.message); }
}

function renderWait() {
  showTabs(false);
  const rejected = state.me.verify_status === "rejected";
  setHeader(rejected ? "审核未通过" : "等待审核", state.me.name);
  const statusLabel = { unverified: "未认证", reviewing: "审核中", rejected: "已驳回" }[state.me.verify_status] || state.me.verify_status;
  app.innerHTML = `<div class="card">
    <p>当前认证状态：<b>${esc(statusLabel)}</b></p>
    ${rejected
      ? `<div class="warn-box">驳回原因：${esc(state.me.reject_remark || "管理员未填写详细说明，请核对信息后重新提交。")}</div>
         <p class="muted">核对学籍与楼栋信息后，输入原登录密码重新提交审核。</p>
         <label>姓名</label><input id="reName" value="${esc(state.me.name)}" />
         <label>手机号</label><input id="rePhone" placeholder="请重新填写手机号" />
         <label>申报楼栋</label><select id="reBuilding"></select>
         <label>原登录密码（确认身份）</label><input id="rePassword" type="password" placeholder="输入注册时的登录密码" />
         <div class="actions">
           <button class="btn" id="resubmitBtn">重新提交审核</button>
           <button class="btn secondary" id="out">退出登录</button>
         </div>`
      : `<p class="muted">MVP 阶段由管理员人工审核学籍与楼栋。通过后才能发布和接单。</p>
         <div class="actions">
           <button class="btn" id="refreshVerify">刷新审核状态</button>
           <button class="btn secondary" id="out">退出登录</button>
         </div>`}
  </div>`;
  $("out").onclick = logout;
  if ($("refreshVerify")) $("refreshVerify").onclick = boot;
  if (rejected) {
    api("/api/v1/buildings/enabled").then((data) => {
      $("reBuilding").innerHTML = data.items.map((b) => `<option value="${esc(b.building_id)}">${esc(b.name)}</option>`).join("");
    });
    $("resubmitBtn").onclick = async () => {
      const name = $("reName").value.trim();
      const phone = $("rePhone").value.trim();
      const password = $("rePassword").value.trim();
      if (!name || !phone || !password) {
        toast("请完整填写姓名、手机号和原登录密码");
        return;
      }
      try {
        const data = await api("/api/v1/auth/student/login", {
          method: "POST",
          body: JSON.stringify({
            campus_account: state.me.campus_account,
            credential: password,
            name,
            phone,
            claimed_building_id: $("reBuilding").value,
            resubmit: true,
          }),
        });
        state.token = data.access_token;
        localStorage.setItem("ssd_token", state.token);
        toast("已重新提交审核");
        boot();
      } catch (e) { toast(e.message); }
    };
  }
}

async function renderBind() {
  showTabs(false);
  setHeader("确认绑定楼栋", "绑定后只能操作本楼需求");
  const hasBuilding = Boolean(state.me.building_id && state.me.building_name);
  const enabled = state.me.building_status === "enabled";
  const canBind = hasBuilding && enabled;
  app.innerHTML = `<div class="card">
    <p>系统核验你的学籍楼栋为：</p>
    <p class="money" style="font-size:22px">${esc(hasBuilding ? state.me.building_name : "尚未核准楼栋")}</p>
    ${!hasBuilding
      ? `<div class="warn-box">暂未获取到已核准的学籍楼栋，请联系平台管理员处理。</div>`
      : (!enabled
        ? `<div class="warn-box">当前楼栋（${esc(state.me.building_name)}）未开放代取或已停用，暂时无法绑定。</div>`
        : `<p class="muted">确认后授予仅本楼的发布与接单权限，不能自行跨楼改绑。</p>`)}
    <div class="actions">
      <button class="btn" id="bindBtn" ${canBind ? "" : "disabled"}>确认绑定</button>
      <button class="btn secondary" id="out">退出登录</button>
    </div>
  </div>`;
  $("out").onclick = logout;
  if (canBind) {
    $("bindBtn").onclick = async () => {
      $("bindBtn").disabled = true;
      try {
        await api("/api/v1/auth/student/bind-building", {
          method: "POST",
          body: JSON.stringify({ building_id: state.me.building_id }),
        });
        toast("绑定成功");
        boot();
      } catch (e) {
        $("bindBtn").disabled = false;
        toast(e.message);
      }
    };
  }
}

function logout() {
  clearPageTimers();
  state.token = "";
  state.me = null;
  state.tab = "pool";
  state.view = "login";
  state.orderId = null;
  state.lastNotifiedId = null;
  localStorage.removeItem("ssd_token");
  updateInboxBadge(0);
  renderLogin();
}

async function renderTab() {
  clearPageTimers();
  showTabs(true);
  if (state.tab === "pool") return renderPool();
  if (state.tab === "publish") return renderPublish();
  if (state.tab === "orders") return renderOrders();
  if (state.tab === "inbox") return renderInbox();
  return renderMe();
}

function paintPool(data) {
  app.innerHTML = `
      <p class="muted" id="poolPullHint">下拉刷新 · 前台每 2 秒自动更新</p>
      <div class="chips">
        <button data-sort="remaining_time_asc" class="${state.poolSort === "remaining_time_asc" ? "active" : ""}">剩余时间</button>
        <button data-sort="reward_desc" class="${state.poolSort === "reward_desc" ? "active" : ""}">报酬优先</button>
        <button id="refreshPool">刷新</button>
      </div>
      ${data.items.length ? data.items.map((o) => `
        <div class="card">
          <div class="row"><span class="money">¥${esc(o.reward_amount)}</span><span class="tag">${remainText(o.remaining_seconds)}</span></div>
          <p>送到 ${esc(o.target_floor)} 层 ${o.is_own_order ? "· 我发布的" : ""}</p>
          <p class="muted">取餐凭证与完整寝室号接单前隐藏</p>
          <div class="actions"><button class="btn ${o.is_own_order ? "secondary" : ""}" data-preview="${o.order_id}">${o.is_own_order ? "查看自己的单" : "查看并接单"}</button></div>
        </div>`).join("") : `<div class="empty">本楼暂无待接需求。没人发单或没人接单都是正常状态。</div>`}
    `;
  document.querySelectorAll("[data-sort]").forEach((btn) => btn.onclick = () => { state.poolSort = btn.dataset.sort; renderPool(); });
  $("refreshPool").onclick = renderPool;
  document.querySelectorAll("[data-preview]").forEach((btn) => btn.onclick = () => openPreview(btn.dataset.preview));
}

async function refreshPoolQuiet() {
  if (poolFetchInFlight) return;
  poolFetchInFlight = true;
  try {
    const data = await api(`/api/v1/orders/pool?sort=${state.poolSort}`);
    poolBackoffMs = POOL_POLL_MS;
    if (poolPageActive()) paintPool(data);
  } catch (_) {
    poolBackoffMs = Math.min(poolBackoffMs * 2, 16000);
  } finally {
    poolFetchInFlight = false;
  }
}

async function renderPool() {
  clearPageTimers();
  state.view = "pool";
  setHeader("本楼待接", `${state.me.building_name} · 仅显示报酬 / 楼层 / 剩余时间`);
  if (poolFetchInFlight) {
    schedulePoolPolling();
    return;
  }
  poolFetchInFlight = true;
  try {
    const data = await api(`/api/v1/orders/pool?sort=${state.poolSort}`);
    poolBackoffMs = POOL_POLL_MS;
    paintPool(data);
    schedulePoolPolling();
  } catch (e) {
    toast(e.message);
    poolBackoffMs = Math.min(poolBackoffMs * 2, 16000);
    schedulePoolPolling();
  } finally {
    poolFetchInFlight = false;
  }
}

async function openPreview(orderId) {
  clearPageTimers();
  state.view = "preview";
  try {
    const o = await api(`/api/v1/orders/${orderId}/preview`);
    showTabs(false);
    setHeader("接单预览", "接单前不展示取餐凭证和寝室号");
    app.innerHTML = `<div class="card">
      <div class="row"><span class="money">¥${esc(o.reward_amount)}</span><span class="tag">${STATUS[o.status]}</span></div>
      <p>目标楼层：${esc(o.target_floor)} 层</p>
      <p>剩余时间：${remainText(o.remaining_seconds)}</p>
      <p class="muted">楼栋：${esc(o.building_name)}</p>
      <div class="actions">
        ${o.is_own_order ? `<button class="btn secondary" id="openMine">这是我发布的单，去订单详情</button>` : `<button class="btn" id="acceptBtn">确认接单</button>`}
        <button class="btn ghost" id="backPool">返回列表</button>
      </div>
    </div>`;
    $("backPool").onclick = () => { state.tab = "pool"; renderTab(); };
    if ($("openMine")) $("openMine").onclick = () => openOrder(orderId);
    if ($("acceptBtn")) $("acceptBtn").onclick = async () => {
      try {
        await api(`/api/v1/orders/${orderId}/accept`, { method: "POST", body: "{}", idem: true });
        toast("接单成功");
        openOrder(orderId);
      } catch (e) { toast(e.message); renderPool(); }
    };
  } catch (e) { toast(e.message); }
}

function extractFloorFromDorm(dorm) {
  const s = String(dorm || "").trim();
  if (!s) return "";
  const m = s.match(/(\d{3,4})$/);
  if (!m) return "";
  const digits = m[1];
  const floor = digits.length === 4 ? digits.slice(0, 2) : digits.slice(0, 1);
  return String(Number(floor) || "");
}

function formatDeadlineTime(minutes) {
  const n = Number(minutes);
  if (!Number.isInteger(n) || n < 1 || n > 120) return "";
  const d = new Date(Date.now() + n * 60000);
  return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}

async function renderPublish() {
  state.view = "publish";
  try {
    await refreshMe();
  } catch (e) {
    toast(e.message);
  }
  const buildingEnabled = state.me.building_status === "enabled";
  const balanceCents = Math.round(Number(state.me.available_balance || 0) * 100);
  let pendingIdemKey = idem();
  let floorManuallyEdited = false;

  setHeader("发布代取", `${state.me.building_name || "未绑定"} · 楼栋自动带出且不可改`);
  app.innerHTML = `<div class="card">
    <p class="muted">可用余额 <b id="pubBalanceText">¥${esc(state.me.available_balance)}</b>。发布时冻结悬赏，确认收货后全额给代取方（0 抽成）。</p>
    ${buildingEnabled ? "" : `<div class="warn-box">当前楼栋（${esc(state.me.building_name || "未开放")}）已停用，暂时无法发布新代取需求。</div>`}
    <label for="pickup_point">取餐点</label>
    <input id="pickup_point" value="东门外卖柜" maxlength="100" />
    <p class="field-err" id="err_pickup_point"></p>

    <label for="pickup_proof">取餐凭证（取餐码 / 货架号 / 外观特征）</label>
    <div class="quick-chips" id="proofChips">
      <button type="button" data-prefix="取餐码：">取餐码</button>
      <button type="button" data-prefix="货架号：">货架号</button>
      <button type="button" data-prefix="外观特征：">外观特征</button>
    </div>
    <input id="pickup_proof" placeholder="例如：取餐码：美团 3821" maxlength="200" />
    <div class="row"><p class="field-err" id="err_pickup_proof"></p><span class="char-count" id="proofCount">0/200</span></div>

    <label for="dorm_room">寝室号</label>
    <input id="dorm_room" placeholder="例如：408" maxlength="50" />
    <p class="field-err" id="err_dorm_room"></p>

    <label for="target_floor">目标楼层（自动提取，可手动调整）</label>
    <input id="target_floor" placeholder="例如：4" maxlength="20" />
    <p class="field-err" id="err_target_floor"></p>

    <label for="reward_amount">悬赏金额（1.00–20.00 元）</label>
    <div class="quick-chips" id="rewardChips">
      <button type="button" data-reward="1.50">¥1.50</button>
      <button type="button" data-reward="2.00" class="active">¥2.00</button>
      <button type="button" data-reward="3.00">¥3.00</button>
      <button type="button" data-reward="5.00">¥5.00</button>
    </div>
    <input id="reward_amount" value="2.00" inputmode="decimal" />
    <p class="field-err" id="err_reward_amount"></p>
    <div class="warn-box hidden" id="balanceWarn"></div>

    <label for="limit">接单时限（1–120 分钟）</label>
    <div class="quick-chips" id="limitChips">
      <button type="button" data-limit="10">10 分钟</button>
      <button type="button" data-limit="15" class="active">15 分钟</button>
      <button type="button" data-limit="20">20 分钟</button>
      <button type="button" data-limit="30">30 分钟</button>
    </div>
    <input id="limit" value="15" inputmode="numeric" />
    <p class="hint-text" id="deadlineHint"></p>
    <p class="field-err" id="err_accept_time_limit_minutes"></p>

    <div class="preview-box">
      <p class="muted" style="margin:0 0 6px">本楼待接列表脱敏预览（他人可见）</p>
      <div class="row">
        <span class="money" id="pvReward">¥2.00</span>
        <span class="tag" id="pvTime">15分00秒</span>
      </div>
      <p style="margin:6px 0 4px">送到 <b id="pvFloor">-</b> 层</p>
      <p class="muted" style="margin:0">取餐凭证与完整寝室号接单前对其他同学隐藏</p>
    </div>

    <div class="actions">
      <button class="btn" id="pubBtn" ${buildingEnabled ? "" : "disabled"}>支付并冻结悬赏</button>
      <button class="btn secondary" id="goWallet">余额不足？去充值</button>
    </div>
  </div>`;

  const fieldInputMap = {
    pickup_point: "pickup_point",
    pickup_proof: "pickup_proof",
    dorm_room: "dorm_room",
    target_floor: "target_floor",
    reward_amount: "reward_amount",
    accept_time_limit_minutes: "limit",
  };

  function clearErrors() {
    Object.entries(fieldInputMap).forEach(([field, id]) => {
      const el = $(id);
      const err = $("err_" + field);
      if (el) el.classList.remove("input-error");
      if (err) err.textContent = "";
    });
  }

  function applyFieldErrors(fields) {
    clearErrors();
    let firstEl = null;
    (fields || []).forEach(({ field, message }) => {
      const inputId = fieldInputMap[field];
      const inputEl = inputId ? $(inputId) : null;
      const errEl = $("err_" + field);
      if (inputEl) {
        inputEl.classList.add("input-error");
        if (!firstEl) firstEl = inputEl;
      }
      if (errEl) errEl.textContent = message;
    });
    if (firstEl) {
      firstEl.focus();
      firstEl.scrollIntoView({ behavior: "smooth", block: "center" });
    }
  }

  function clearFieldError(field) {
    const id = fieldInputMap[field];
    const el = id ? $(id) : null;
    const err = $("err_" + field);
    if (el) el.classList.remove("input-error");
    if (err) err.textContent = "";
  }

  function refreshChips(selector, attr, val) {
    document.querySelectorAll(selector).forEach((btn) => {
      btn.classList.toggle("active", btn.dataset[attr] === String(val).trim());
    });
  }

  function updatePreview() {
    const proofLen = $("pickup_proof").value.length;
    $("proofCount").textContent = `${proofLen}/200`;

    const floorVal = $("target_floor").value.trim();
    $("pvFloor").textContent = floorVal || "-";

    const rewardRaw = $("reward_amount").value.trim();
    const rewardValid = /^\d+(\.\d{1,2})?$/.test(rewardRaw);
    const rewardNum = rewardValid ? Number(rewardRaw) : NaN;
    const rewardCents = rewardValid ? Math.round(rewardNum * 100) : NaN;
    $("pvReward").textContent = rewardValid ? `¥${rewardNum.toFixed(2)}` : "¥--";
    refreshChips("#rewardChips button", "reward", rewardRaw);

    const warn = $("balanceWarn");
    const walletBtn = $("goWallet");
    if (rewardValid && rewardCents >= 100 && rewardCents <= 2000 && rewardCents > balanceCents) {
      const diff = ((rewardCents - balanceCents) / 100).toFixed(2);
      warn.textContent = `可用余额不足（当前 ¥${state.me.available_balance}），还差 ¥${diff}，请先充值或调低悬赏。`;
      warn.classList.remove("hidden");
      walletBtn.className = "btn";
    } else {
      warn.classList.add("hidden");
      walletBtn.className = "btn secondary";
    }

    const limitRaw = $("limit").value.trim();
    refreshChips("#limitChips button", "limit", limitRaw);
    const limitInt = /^\d+$/.test(limitRaw) ? Number(limitRaw) : NaN;
    if (Number.isInteger(limitInt) && limitInt >= 1 && limitInt <= 120) {
      const dl = formatDeadlineTime(limitInt);
      $("pvTime").textContent = `${limitInt}分00秒`;
      $("deadlineHint").textContent = `预计截止时间：${dl}（超时无人接单将自动关闭并原路退回悬赏）`;
    } else {
      $("pvTime").textContent = "--";
      $("deadlineHint").textContent = "请输入 1 至 120 之间的整数分钟数";
    }
  }

  function markDirty() {
    pendingIdemKey = idem();
    updatePreview();
  }

  Object.entries(fieldInputMap).forEach(([field, id]) => {
    $(id).addEventListener("input", () => {
      clearFieldError(field);
      if (id === "dorm_room" && !floorManuallyEdited) {
        const autoFloor = extractFloorFromDorm($("dorm_room").value);
        if (autoFloor) {
          $("target_floor").value = autoFloor;
          clearFieldError("target_floor");
        }
      }
      if (id === "target_floor") {
        floorManuallyEdited = Boolean($("target_floor").value.trim());
      }
      markDirty();
    });
  });

  document.querySelectorAll("#proofChips button").forEach((btn) => {
    btn.onclick = () => {
      const prefix = btn.dataset.prefix;
      const cur = $("pickup_proof").value.trim();
      const stripped = cur.replace(/^(取餐码|货架号|外观特征)：/, "");
      $("pickup_proof").value = prefix + stripped;
      clearFieldError("pickup_proof");
      $("pickup_proof").focus();
      markDirty();
    };
  });
  document.querySelectorAll("#rewardChips button").forEach((btn) => {
    btn.onclick = () => {
      $("reward_amount").value = btn.dataset.reward;
      clearFieldError("reward_amount");
      markDirty();
    };
  });
  document.querySelectorAll("#limitChips button").forEach((btn) => {
    btn.onclick = () => {
      $("limit").value = btn.dataset.limit;
      clearFieldError("accept_time_limit_minutes");
      markDirty();
    };
  });

  $("goWallet").onclick = () => { state.tab = "me"; renderWallet(); };
  updatePreview();

  $("pubBtn").onclick = async () => {
    if (!buildingEnabled) return;
    const pickup_point = $("pickup_point").value.trim();
    const pickup_proof = $("pickup_proof").value.trim();
    const dorm_room = $("dorm_room").value.trim();
    const target_floor = $("target_floor").value.trim();
    const reward_amount = $("reward_amount").value.trim();
    const limitRaw = $("limit").value.trim();

    const localErrors = [];
    if (!pickup_point) localErrors.push({ field: "pickup_point", message: "取餐点不能为空" });
    if (!pickup_proof) localErrors.push({ field: "pickup_proof", message: "缺少取餐凭证，请填写取餐码、货架号或外观特征" });
    if (!dorm_room) localErrors.push({ field: "dorm_room", message: "寝室号不能为空" });
    if (!target_floor || (/^[+-]?\d+$/.test(target_floor) && Number(target_floor) <= 0)) {
      localErrors.push({ field: "target_floor", message: "目标楼层须为正整数或有效楼层文本" });
    }
    const rewardValid = /^\d+(\.\d{1,2})?$/.test(reward_amount);
    const rewardCents = rewardValid ? Math.round(Number(reward_amount) * 100) : -1;
    if (!rewardValid || rewardCents < 100 || rewardCents > 2000) {
      localErrors.push({ field: "reward_amount", message: "悬赏金额须在 1.00 至 20.00 元之间（最多两位小数）" });
    }
    if (!/^\d+$/.test(limitRaw) || Number(limitRaw) < 1 || Number(limitRaw) > 120) {
      localErrors.push({ field: "accept_time_limit_minutes", message: "接单时限须为 1 至 120 分钟的整数" });
    }
    if (localErrors.length) {
      applyFieldErrors(localErrors);
      toast(localErrors[0].message);
      return;
    }

    clearErrors();
    const pubBtn = $("pubBtn");
    pubBtn.disabled = true;
    pubBtn.textContent = "提交冻结中...";
    try {
      const data = await api("/api/v1/orders", {
        method: "POST",
        headers: { "Idempotency-Key": pendingIdemKey },
        body: JSON.stringify({
          pickup_point,
          pickup_proof,
          dorm_room,
          target_floor,
          reward_amount,
          accept_time_limit_minutes: Number(limitRaw),
        }),
      });
      pendingIdemKey = idem();
      toast("发布成功，已进入本楼待接池");
      await refreshMe();
      openOrder(data.order_id);
    } catch (e) {
      if (e.payload && e.payload.data && Array.isArray(e.payload.data.fields)) {
        applyFieldErrors(e.payload.data.fields);
      }
      toast(e.message);
      pubBtn.disabled = false;
      pubBtn.textContent = "支付并冻结悬赏";
    }
  };
}

async function renderOrders() {
  clearPageTimers();
  state.view = "orders";
  setHeader("我的订单", "进行中 / 待确认 / 已终结（以服务端状态为准）");
  try {
    const params = new URLSearchParams({
      perspective: state.orderPerspective,
      status_group: state.orderGroup,
    });
    if (state.orderStatusFilter) params.set("status", state.orderStatusFilter);
    const data = await api(`/api/v1/orders/mine?${params.toString()}`);
    const counts = data.group_counts || { in_progress: 0, pending_confirmation: 0, history: 0 };
    const subOpts = GROUP_STATUS_OPTIONS[state.orderGroup] || [];
    app.innerHTML = `
      <div class="row" style="margin-bottom:8px">
        <div class="chips" style="margin-bottom:0">
          <button data-p="published" class="${state.orderPerspective === "published" ? "active" : ""}">我发布的</button>
          <button data-p="accepted" class="${state.orderPerspective === "accepted" ? "active" : ""}">我接的</button>
        </div>
        <button class="btn ghost btn-sm" id="refreshOrders">刷新状态</button>
      </div>
      <div class="chips">
        <button data-g="in_progress" class="${state.orderGroup === "in_progress" ? "active" : ""}">进行中 (${counts.in_progress || 0})</button>
        <button data-g="pending_confirmation" class="${state.orderGroup === "pending_confirmation" ? "active" : ""}">待确认 (${counts.pending_confirmation || 0})</button>
        <button data-g="history" class="${state.orderGroup === "history" ? "active" : ""}">已终结 (${counts.history || 0})</button>
      </div>
      <div class="quick-chips" style="margin:0 0 10px">
        ${subOpts.map((opt) => `<button type="button" data-st="${opt.value}" class="${state.orderStatusFilter === opt.value ? "active" : ""}">${opt.label}</button>`).join("")}
      </div>
      ${data.items.length ? data.items.map((o) => `
        <div class="card order-card" data-open="${esc(o.order_id)}">
          <div class="row">
            <div>
              <span class="${statusTagClass(o.status)}">${esc(STATUS[o.status] || o.status)}</span>
              ${o.readonly ? `<span class="tag tag-readonly">只读</span>` : ""}
            </div>
            <span class="money" style="font-size:16px">¥${esc(o.reward_amount)}</span>
          </div>
          <p class="muted" style="margin:8px 0 4px">${esc(o.building_name)} · 目标 ${esc(o.target_floor || "-")} 层 · ${esc(o.fund_status_summary)}</p>
          <p class="muted" style="margin:0">最近变更：${esc(formatTs(o.last_status_changed_at))}</p>
          ${o.remaining_seconds != null ? `<p class="countdown-line" data-remain="${Number(o.remaining_seconds)}">接单剩余：${remainText(o.remaining_seconds)}</p>` : ""}
        </div>`).join("") : `<div class="empty">这一组暂时没有订单</div>`}
    `;
    $("refreshOrders").onclick = renderOrders;
    document.querySelectorAll("[data-p]").forEach((btn) => btn.onclick = () => {
      state.orderPerspective = btn.dataset.p;
      state.orderStatusFilter = "";
      renderOrders();
    });
    document.querySelectorAll("[data-g]").forEach((btn) => btn.onclick = () => {
      state.orderGroup = btn.dataset.g;
      state.orderStatusFilter = "";
      renderOrders();
    });
    document.querySelectorAll("[data-st]").forEach((btn) => btn.onclick = () => {
      state.orderStatusFilter = btn.dataset.st;
      renderOrders();
    });
    document.querySelectorAll("[data-open]").forEach((el) => el.onclick = () => openOrder(el.dataset.open));

    const countdownEls = Array.from(document.querySelectorAll("[data-remain]"));
    if (countdownEls.length) {
      let syncing = false;
      pageTimer = setInterval(() => {
        let hitZero = false;
        countdownEls.forEach((el) => {
          const next = Math.max(0, Number(el.dataset.remain) - 1);
          el.dataset.remain = String(next);
          el.textContent = next > 0 ? `接单剩余：${remainText(next)}` : "正在向服务端同步最新状态...";
          if (next === 0) hitZero = true;
        });
        if (hitZero && !syncing) {
          syncing = true;
          clearPageTimers();
          renderOrders();
        }
      }, 1000);
    }
  } catch (e) { toast(e.message); }
}

function buildOrderStepper(status) {
  const normalSteps = [
    { key: "pending_accept", label: "待接单" },
    { key: "accepted", label: "已接单" },
    { key: "picked_up", label: "已取餐" },
    { key: "delivered", label: "已送达" },
    { key: "completed", label: "已完成" },
  ];
  if (status === "closed" || status === "withdrawn") {
    return `<div class="stepper">
      <div class="step done"><span class="dot"></span><span>待接单</span></div>
      <div class="step current danger"><span class="dot"></span><span>${STATUS[status]}</span></div>
    </div>`;
  }
  const idxMap = { pending_accept: 0, accepted: 1, picked_up: 2, delivered: 3, appealing: 3, completed: 4 };
  const activeIdx = idxMap[status] ?? 0;
  return `<div class="stepper">
    ${normalSteps.map((s, i) => {
      const cls = i < activeIdx ? "done" : (i === activeIdx ? "current" : "");
      return `<div class="step ${cls}"><span class="dot"></span><span>${s.label}</span></div>`;
    }).join("")}
  </div>${status === "appealing" ? `<p class="hint-text" style="color:var(--danger);margin-top:6px">当前处于「申诉中」，悬赏冻结待裁定，暂停结算</p>` : ""}`;
}

async function openOrder(orderId) {
  clearPageTimers();
  try {
    const o = await api(`/api/v1/orders/${orderId}`);
    state.orderId = orderId;
    state.view = "detail";
    showTabs(false);
    setHeader("订单详情", o.order_id);
    const f = o.fulfillment || {};
    const isPub = o.role === "publisher";
    const isTaker = o.role === "taker";
    const photo = await authUrl(o.delivery_photo_url);
    const fundText = o.fund_status_summary || o.settlement_status || ESCROW[o.escrow_status] || "尚未结算";
    app.innerHTML = `<div class="card">
      <div class="row">
        <div>
          <span class="${statusTagClass(o.status)}">${esc(STATUS[o.status] || o.status)}</span>
          ${o.readonly ? `<span class="tag tag-readonly">已终结 · 只读</span>` : ""}
        </div>
        <span class="money">¥${esc(o.reward_amount)}</span>
      </div>
      <div class="row" style="margin-top:8px">
        <p class="muted" style="margin:0">${esc(o.building_name)} · ${esc(fundText)}</p>
        <button class="btn ghost btn-sm" id="refreshOrder">刷新状态</button>
      </div>
      <p class="muted" style="margin:4px 0 0">最近变更：${esc(formatTs(o.last_status_changed_at || o.published_at))}</p>
      ${o.status === "closed" ? `<div class="warn-box">暂无人接单，请下楼自取（冻结悬赏已原路退回可用余额）</div>` : ""}
      ${o.status === "withdrawn" ? `<div class="readonly-banner">订单已撤回，悬赏不扣费${o.escrow_status === "refunded" ? "，已原路退回可用余额" : "，退款处理中"}</div>` : ""}
      ${o.readonly && o.status === "completed" ? `<div class="readonly-banner">订单已终结（${esc(fundText)}），详情为只读历史记录</div>` : ""}
      ${o.remaining_seconds != null ? `<p class="countdown-line" id="detailCountdown" data-remain="${Number(o.remaining_seconds)}">接单剩余：${remainText(o.remaining_seconds)}</p>` : ""}
      ${buildOrderStepper(o.status)}
      <hr class="divider" />
      ${f.pickup_point ? `<p>取餐点：${esc(f.pickup_point)}</p>` : `<p class="muted">取餐点接单前隐藏</p>`}
      ${f.pickup_proof ? `<p>取餐凭证：${esc(f.pickup_proof)}</p>` : `<p class="muted">取餐凭证接单前隐藏</p>`}
      ${f.dorm_room ? `<p>寝室号：${esc(f.dorm_room)}</p>` : `<p>目标楼层：${esc(f.target_floor || "-")} 层（完整寝室号接单前隐藏）</p>`}
      ${f.publisher_phone ? `<p>对方电话：${esc(isTaker ? f.publisher_phone : (f.taker_phone || "尚未接单"))}</p>` : ""}
      ${photo ? `<img class="photo" src="${photo}" alt="送达照片" />` : ""}
    </div>
    <div class="card">
      <b>状态时间轴</b>
      <div class="timeline">
        ${(o.status_timeline || []).map((n) => {
          const fromTxt = n.from_status ? `${STATUS[n.from_status] || n.from_status} → ` : "";
          const toTxt = STATUS[n.to_status] || n.to_status;
          const opType = OPERATOR_TYPE_LABEL[n.operator_type] || n.operator_type;
          const opWho = n.operator_masked && n.operator_masked !== opType ? `${opType}（${n.operator_masked}）` : opType;
          return `<div>
            <b>${esc(fromTxt + toTxt)}</b>
            <div class="muted">${esc(formatTs(n.created_at))} · 操作人：${esc(opWho)}</div>
            ${n.remark ? `<div class="muted">${esc(n.remark)}</div>` : ""}
          </div>`;
        }).join("")}
      </div>
    </div>
    <div class="card actions hidden" id="orderActions"></div>
    <div class="card hidden" id="inlineConfirm"></div>
    <div class="actions"><button class="btn ghost" id="backList">返回</button></div>`;
    $("refreshOrder").onclick = () => openOrder(orderId);
    const box = $("orderActions");
    const confirmBox = $("inlineConfirm");
    let hasActions = false;
    const add = (label, cls, fn) => {
      hasActions = true;
      const b = document.createElement("button");
      b.className = "btn " + cls;
      b.textContent = label;
      b.onclick = fn;
      box.appendChild(b);
    };
    const hideConfirm = () => {
      confirmBox.classList.add("hidden");
      confirmBox.innerHTML = "";
    };
    if (isPub && o.status === "pending_accept") {
      add("撤回需求", "secondary", () => {
        const withdrawKey = idem();
        confirmBox.classList.remove("hidden");
        confirmBox.innerHTML = `
          <b>确认撤回这笔待接需求？</b>
          <p class="muted">仅「待接单」可撤回，撤回后移出本楼待接池，悬赏 ¥${esc(o.reward_amount)} 将原路退回可用余额，不扣费。</p>
          <label for="withdrawReason">撤回原因（选填，最多 500 字）</label>
          <textarea id="withdrawReason" maxlength="500" placeholder="例如：临时决定自己下楼取餐"></textarea>
          <div class="actions">
            <button class="btn danger" id="confirmWithdrawBtn">确认撤回并退回悬赏</button>
            <button class="btn secondary" id="cancelInlineBtn">取消</button>
          </div>`;
        $("cancelInlineBtn").onclick = hideConfirm;
        $("confirmWithdrawBtn").onclick = async () => {
          const btn = $("confirmWithdrawBtn");
          btn.disabled = true;
          try {
            const reason = $("withdrawReason").value.trim();
            const res = await api(`/api/v1/orders/${orderId}/withdraw`, {
              method: "POST",
              headers: { "Idempotency-Key": withdrawKey },
              body: JSON.stringify(reason ? { reason } : {}),
            });
            toast(res.refund_status === "processing" ? "需求已撤回，悬赏将原路退回" : "需求已撤回，悬赏已原路退回");
            await refreshMe();
            openOrder(orderId);
          } catch (e) {
            toast(e.message);
            btn.disabled = false;
          }
        };
      });
    }
    if (isTaker && o.status === "accepted") {
      add("标记已取餐", "", () => act(`/api/v1/orders/${orderId}/pickup`, "已取餐"));
      add("放弃回池", "secondary", () => act(`/api/v1/orders/${orderId}/abandon`, "已放弃"));
    }
    if (isTaker && o.status === "picked_up") add("上传送达照片并标记已送达", "", () => deliver(orderId));
    if (isPub && o.status === "delivered") {
      add("确认收货并结算", "", () => {
        const confirmKey = idem();
        confirmBox.classList.remove("hidden");
        confirmBox.innerHTML = `
          <b>确认已在寝室门口拿到外卖？</b>
          <p class="muted">确认后将立即解冻 ¥${esc(o.reward_amount)} 全额划入代取同学账户（0 抽成），且不可撤销。若没送到门口或送错餐，请改用「发起申诉」。</p>
          <div class="actions">
            <button class="btn" id="confirmReceiptBtn">确认收货并立即结算</button>
            <button class="btn secondary" id="cancelInlineBtn">再核对一下</button>
          </div>`;
        $("cancelInlineBtn").onclick = hideConfirm;
        $("confirmReceiptBtn").onclick = async () => {
          const btn = $("confirmReceiptBtn");
          btn.disabled = true;
          try {
            await api(`/api/v1/orders/${orderId}/confirm-receipt`, {
              method: "POST",
              headers: { "Idempotency-Key": confirmKey },
              body: "{}",
            });
            toast("已确认收货，报酬已全额解冻入账");
            await refreshMe();
            openOrder(orderId);
          } catch (e) {
            toast(e.message);
            btn.disabled = false;
          }
        };
      });
      add("没送到 / 送错餐，发起申诉", "danger", () => appealForm(orderId));
    }
    if ((isPub || isTaker) && (o.status === "appealing" || o.appeal_summary)) add("查看申诉", "secondary", () => showAppeal(orderId));
    if (hasActions) box.classList.remove("hidden");
    $("backList").onclick = () => { state.tab = "orders"; renderTab(); };

    const detailCountdown = $("detailCountdown");
    if (detailCountdown) {
      pageTimer = setInterval(() => {
        const next = Math.max(0, Number(detailCountdown.dataset.remain) - 1);
        detailCountdown.dataset.remain = String(next);
        if (next > 0) {
          detailCountdown.textContent = `接单剩余：${remainText(next)}`;
        } else {
          detailCountdown.textContent = "已到达接单时限，正在同步服务端状态...";
          clearPageTimers();
          openOrder(orderId);
        }
      }, 1000);
    }
  } catch (e) { toast(e.message); }
}

async function act(path, okMsg) {
  try {
    await api(path, { method: "POST", body: "{}", idem: true });
    toast(okMsg);
    await refreshMe();
    openOrder(state.orderId);
  } catch (e) { toast(e.message); }
}

async function deliver(orderId) {
  const input = document.createElement("input");
  input.type = "file";
  input.accept = "image/*";
  input.onchange = async () => {
    try {
      const file = input.files[0];
      if (!file) return;
      const url = await uploadImage(file, "delivery_photo");
      await api(`/api/v1/orders/${orderId}/deliver`, {
        method: "POST",
        idem: true,
        body: JSON.stringify({ delivery_photo_url: url, remark: "已放到寝室门口" }),
      });
      toast("已送达，等待对方确认。报酬仍冻结。");
      openOrder(orderId);
    } catch (e) { toast(e.message); }
  };
  input.click();
}

function appealForm(orderId) {
  showTabs(false);
  setHeader("提交申诉", "仅已送达且未确认时可申诉");
  app.innerHTML = `<div class="card">
    <label>原因</label>
    <select id="reason"><option value="not_delivered">没送到门口</option><option value="wrong_order">送错餐</option></select>
    <label>说明</label><textarea id="desc" placeholder="请描述门口情况和餐品情况"></textarea>
    <label>现场照片（可选）</label><input id="evidence" type="file" accept="image/*" />
    <div class="actions">
      <button class="btn danger" id="sendAppeal">提交申诉</button>
      <button class="btn ghost" id="cancelAppeal">返回</button>
    </div>
  </div>`;
  $("cancelAppeal").onclick = () => openOrder(orderId);
  $("sendAppeal").onclick = async () => {
    try {
      const evidence_urls = [];
      if ($("evidence").files[0]) evidence_urls.push(await uploadImage($("evidence").files[0], "appeal_evidence"));
      await api(`/api/v1/orders/${orderId}/appeals`, {
        method: "POST", idem: true,
        body: JSON.stringify({ reason: $("reason").value, description: $("desc").value, evidence_urls }),
      });
      toast("申诉已提交，报酬冻结待裁定");
      openOrder(orderId);
    } catch (e) { toast(e.message); }
  };
}

async function showAppeal(orderId) {
  try {
    const a = await api(`/api/v1/orders/${orderId}/appeal`);
    showTabs(false);
    setHeader("申诉进展", a.appeal_id);
    const photos = [];
    for (const url of a.initial_attachments || []) photos.push(await authUrl(url));
    const supplementHtml = [];
    for (const s of a.supplements || []) {
      const pics = [];
      for (const url of s.attachments || []) pics.push(await authUrl(url));
      supplementHtml.push(`<p>${esc(s.submitter_role)}：${esc(s.statement)}</p>${pics.filter(Boolean).map((src) => `<img class="photo" src="${src}" alt="补充证据" />`).join("")}`);
    }
    app.innerHTML = `<div class="card">
      <p>状态：${esc(a.status)}</p>
      <p>原因：${a.reason === "not_delivered" ? "没送到门口" : "送错餐"}</p>
      <p>${esc(a.description)}</p>
      ${photos.filter(Boolean).map((src) => `<img class="photo" src="${src}" alt="申诉证据" />`).join("")}
      ${supplementHtml.join("")}
      ${a.resolution ? `<p>裁定：${a.resolution.result === "pay_taker" ? "付给代取方" : "退回发布人"}</p><p>${esc(a.resolution.reason)}</p>` : ""}
      <label>补充陈述</label><textarea id="stmt"></textarea>
      <label>补充照片（可选）</label><input id="supFile" type="file" accept="image/*" />
      <div class="actions">
        ${a.status !== "resolved" ? `<button class="btn" id="supBtn">提交补充</button>` : ""}
        <button class="btn ghost" id="backOd">返回订单</button>
      </div>
    </div>`;
    $("backOd").onclick = () => openOrder(orderId);
    if ($("supBtn")) $("supBtn").onclick = async () => {
      try {
        const evidence_urls = [];
        if ($("supFile").files[0]) evidence_urls.push(await uploadImage($("supFile").files[0], "appeal_evidence"));
        await api(`/api/v1/appeals/${a.appeal_id}/supplements`, { method: "POST", body: JSON.stringify({ statement: $("stmt").value, evidence_urls }) });
        toast("已补充");
        showAppeal(orderId);
      } catch (e) { toast(e.message); }
    };
  } catch (e) { toast(e.message); }
}

async function renderInbox() {
  clearPageTimers();
  state.view = "inbox";
  setHeader("消息", "订阅消息未授权或失败时自动降级站内信");
  try {
    const queryStr = state.inboxFilter === "unread" ? "?is_read=false" : (state.inboxFilter === "read" ? "?is_read=true" : "");
    const data = await api(`/api/v1/notifications${queryStr}`);
    updateInboxBadge(data.unread_count);
    if (data.items && data.items.length && state.inboxFilter !== "read") {
      const firstUnread = data.items.find((n) => !n.is_read);
      if (firstUnread) state.lastNotifiedId = firstUnread.notification_id;
    }
    app.innerHTML = `
      <div class="row" style="margin-bottom:8px">
        <div class="chips" style="margin-bottom:0">
          <button data-if="all" class="${state.inboxFilter === "all" ? "active" : ""}">全部</button>
          <button data-if="unread" class="${state.inboxFilter === "unread" ? "active" : ""}">仅未读</button>
          <button data-if="read" class="${state.inboxFilter === "read" ? "active" : ""}">已读</button>
        </div>
        <button class="btn secondary btn-sm" id="readAll" ${data.unread_count ? "" : "disabled"}>全部已读</button>
      </div>
      <p class="muted" style="margin:0 0 10px">当前未读 ${data.unread_count} 条</p>
      ${data.items.length ? data.items.map((n) => `
        <div class="card order-card" data-nid="${esc(n.notification_id)}" data-read="${n.is_read ? "1" : "0"}" data-jump="${esc(n.order_id || "")}">
          <div class="row">
            <div>
              <span class="tag ${n.type === "timeout_closed" ? "red" : (n.type === "order_accepted" ? "green" : "")}">${esc(NOTIFY_TYPE_LABEL[n.type] || n.type)}</span>
              ${n.is_read ? "" : `<span class="tag red">未读</span>`}
            </div>
            <span class="muted" style="font-size:11px">${esc(notifyChannelText(n))}</span>
          </div>
          <p style="margin:8px 0 4px"><b>${esc(n.title)}</b></p>
          <p style="margin:0 0 6px">${esc(n.content)}</p>
          <p class="muted" style="margin:0;font-size:12px">${esc(formatTs(n.created_at))}${n.order_id ? " · 点击查看订单" : ""}</p>
        </div>`).join("") : `<div class="empty">暂无符合条件的通知</div>`}
    `;
    document.querySelectorAll("[data-if]").forEach((btn) => btn.onclick = () => {
      state.inboxFilter = btn.dataset.if;
      renderInbox();
    });
    $("readAll").onclick = async () => {
      try {
        await api("/api/v1/notifications/read", { method: "POST", body: JSON.stringify({ mark_all: true }) });
        toast("已全部标记为已读");
        renderInbox();
      } catch (e) { toast(e.message); }
    };
    document.querySelectorAll("[data-nid]").forEach((el) => el.onclick = async () => {
      const nid = el.dataset.nid;
      const isRead = el.dataset.read === "1";
      const jumpOrderId = el.dataset.jump;
      if (!isRead) {
        try {
          const res = await api("/api/v1/notifications/read", {
            method: "POST",
            body: JSON.stringify({ notification_ids: [nid] }),
          });
          updateInboxBadge(res.unread_count);
        } catch (_) {}
      }
      if (jumpOrderId) openOrder(jumpOrderId);
      else renderInbox();
    });
  } catch (e) { toast(e.message); }
}

async function renderMe() {
  await refreshMe();
  setHeader("我的", `${state.me.name} · ${state.me.building_name || "未绑定"}`);
  app.innerHTML = `<div class="card">
      <p>${esc(state.me.name)} · ${esc(state.me.campus_account)}</p>
      <p class="muted">${esc(state.me.phone_masked)} · ${esc(state.me.verify_status)}</p>
      <p>可用余额 <span class="money">¥${esc(state.me.available_balance)}</span></p>
    </div>
    <div class="card actions">
      <button class="btn" id="walletBtn">钱包 / 充值 / 提现</button>
      <button class="btn secondary" id="incomeBtn">代取收入台账</button>
      <button class="btn ghost" id="resetBtn">重置演示数据</button>
      <button class="btn secondary" id="logoutBtn">退出登录</button>
    </div>`;
  $("walletBtn").onclick = renderWallet;
  $("incomeBtn").onclick = renderIncome;
  $("logoutBtn").onclick = logout;
  $("resetBtn").onclick = async () => {
    await api("/api/v1/demo/reset", { method: "POST", body: "{}" });
    toast("演示数据已重置，请重新登录");
    logout();
  };
}

async function renderWallet() {
  showTabs(true);
  state.tab = "me";
  const w = await api("/api/v1/wallet/overview");
  const flows = await api("/api/v1/wallet/flows");
  const withdrawals = await api("/api/v1/withdrawals");
  const pending = (withdrawals.items || []).find((item) => item.status === "processing");
  setHeader("我的钱包", "冻结金额不计入可用余额");
  app.innerHTML = `<div class="card">
      <p>可用余额 <span class="money">¥${esc(w.available_balance)}</span></p>
      <p>冻结中 ¥${esc(w.frozen_amount)}（委托 ¥${esc(w.frozen_as_publisher_amount)} / 待确认 ¥${esc(w.frozen_as_taker_amount)}）</p>
      <p>冻结待裁定 ¥${esc(w.frozen_pending_arbitration_amount)}</p>
      <p>累计到账 ¥${esc(w.total_received_amount)}</p>
    </div>
    <div class="card">
      <label>充值金额</label><input id="rcg" value="10.00" />
      <div class="actions"><button class="btn" id="rcgBtn">充值（原型模拟支付）</button></div>
      <label>提现金额</label><input id="wd" value="1.00" />
      <div class="actions"><button class="btn secondary" id="wdBtn">提现到微信零钱</button></div>
      ${pending ? `<p class="muted">有一笔提现处理中：${esc(pending.withdrawal_id)}</p>
        <div class="actions">
          <button class="btn" id="wdOk">模拟打款成功</button>
          <button class="btn danger" id="wdFail">模拟打款失败并冲正</button>
        </div>` : ""}
    </div>
    <div class="card">
      <b>资金流水</b>
      ${flows.items.map((f) => `<p>${esc(f.occurred_at.slice(11, 19))} · ${esc(f.flow_type)} · ¥${esc(f.signed_amount || f.amount)} · ${esc(f.remark || "")}</p>`).join("") || "<p class='muted'>暂无流水</p>"}
    </div>
    <div class="actions"><button class="btn ghost" id="backMe">返回我的</button></div>`;
  $("backMe").onclick = renderMe;
  $("rcgBtn").onclick = async () => {
    try {
      const rec = await api("/api/v1/wallet/recharges", { method: "POST", idem: true, body: JSON.stringify({ amount: $("rcg").value, payment_channel: "wechat_pay" }) });
      await api(`/api/v1/demo/recharges/${rec.recharge_order_id}/pay`, { method: "POST", body: "{}" });
      toast("充值成功");
      await refreshMe();
      renderWallet();
    } catch (e) { toast(e.message); }
  };
  $("wdBtn").onclick = async () => {
    try {
      const created = await api("/api/v1/withdrawals", { method: "POST", idem: true, body: JSON.stringify({ amount: $("wd").value, payout_method: "wechat_balance", payout_account: "wechat" }) });
      toast(created.status === "processing" ? "提现已受理，等待打款回调" : "提现已提交");
      await refreshMe();
      renderWallet();
    } catch (e) { toast(e.message); }
  };
  if ($("wdOk")) $("wdOk").onclick = async () => {
    try {
      await api(`/api/v1/demo/withdrawals/${pending.withdrawal_id}/succeed`, { method: "POST", body: "{}" });
      toast("提现已到账");
      renderWallet();
    } catch (e) { toast(e.message); }
  };
  if ($("wdFail")) $("wdFail").onclick = async () => {
    try {
      await api(`/api/v1/demo/withdrawals/${pending.withdrawal_id}/fail`, { method: "POST", body: "{}" });
      toast("打款失败，金额已冲正");
      renderWallet();
    } catch (e) { toast(e.message); }
  };
}

async function renderIncome() {
  const data = await api("/api/v1/income/ledger");
  setHeader("收入台账", "冻结不计入已到账合计");
  app.innerHTML = `<div class="card">
      <p>已到账 ¥${esc(data.summary.received_total)}</p>
      <p>冻结中（待确认） ¥${esc(data.summary.frozen_total)}</p>
      <p>冻结待裁定 ¥${esc(data.summary.frozen_pending_arbitration_total)}</p>
    </div>
    <div class="card"><b>履约中（不计入金额）</b>
      ${(data.in_progress_orders || []).map((o) => `<p>${esc(o.order_id)} · ${STATUS[o.status]} · ¥${esc(o.reward_amount)}</p>`).join("") || "<p class='muted'>无</p>"}
    </div>
    <div class="card"><b>台账明细</b>
      ${data.items.map((i) => `<p>${esc(i.order_id)} · ${esc(i.building_name)} · ${esc(i.ledger_status)} · ¥${esc(i.reward_amount)}</p>`).join("") || "<p class='muted'>暂无代取记录</p>"}
    </div>
    <div class="actions"><button class="btn ghost" id="backMe">返回我的</button></div>`;
  $("backMe").onclick = renderMe;
}

document.querySelectorAll("#tabs button").forEach((btn) => {
  btn.onclick = () => { state.tab = btn.dataset.tab; renderTab(); };
});

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "hidden") {
    stopPoolPolling();
    return;
  }
  if (poolPageActive()) renderPool();
});
window.addEventListener("pageshow", () => {
  if (poolPageActive()) renderPool();
});
app.addEventListener("touchstart", (ev) => {
  if (!poolPageActive() || app.scrollTop > 0) return;
  poolPullStartY = ev.touches[0].clientY;
}, { passive: true });
app.addEventListener("touchend", (ev) => {
  if (poolPullStartY === null || !poolPageActive()) {
    poolPullStartY = null;
    return;
  }
  const delta = (ev.changedTouches[0].clientY - poolPullStartY);
  poolPullStartY = null;
  if (delta > 70) renderPool();
}, { passive: true });

boot();
setInterval(async () => {
  if (!state.token || !state.me) return;
  try {
    const data = await api("/api/v1/notifications?is_read=false&page_size=1");
    updateInboxBadge(data.unread_count);
    const latest = data.items && data.items[0];
    if (latest && latest.notification_id !== state.lastNotifiedId) {
      const hadPrev = state.lastNotifiedId !== null;
      state.lastNotifiedId = latest.notification_id;
      if (hadPrev || latest.type === "order_accepted" || latest.type === "timeout_closed") {
        toast(`新消息：${latest.title}`);
      }
      if (state.view === "inbox" && !$("tabs").classList.contains("hidden")) {
        renderInbox();
      }
    }
  } catch (_) {}
}, 5000);
