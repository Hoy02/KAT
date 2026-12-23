// 파트너 병원 관리자: 예약 요청 확정·제안, 예약 가능 시간, 병원 정보, 알림과 대기.
const $ = (s, el = document) => el.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const api = async (path, body) => {
  const r = await fetch(`/api/admin/${path}`, body ? { method: "POST", body: JSON.stringify(body) } : undefined);
  const d = await r.json().catch(() => ({}));
  if (r.status === 401 && d.login) showLogin();
  if (!r.ok) throw new Error(d.error || `요청 실패 (${r.status})`);
  return d;
};
const today = () => new Date(Date.now() + 9 * 3600e3).toISOString().slice(0, 10);  // 한국 날짜
const addDays = (d, n) => new Date(Date.parse(d) + n * 86400e3).toISOString().slice(0, 10);
const KIND = { late: "지각", arrived: "도착", other: "기타" };
// DB 시각은 UTC ISO('…+00:00'): 한국 시간으로 바꿔 보여 준다
const kst = (s) => new Date(Date.parse(s) + 9 * 3600e3).toISOString().slice(0, 16).replace("T", " ");

// ---------------------------------------------------------------- 로그인
function showLogin() {
  $("#admin-login").hidden = false;
  for (const el of document.querySelectorAll(".tabs, .admin-main, .hospital-pick, #admin-logout")) el.hidden = true;
  $("#admin-login-form").elements.email.focus();
}
$("#admin-login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const msg = $("#admin-login-msg");
  try {
    await api("login", Object.fromEntries(new FormData(e.target)));
    location.reload();
  } catch (err) { msg.textContent = err.message; }
});
$("#admin-to-signup").addEventListener("click", async () => {
  $("#admin-login").hidden = true;
  $("#admin-signup").hidden = false;
  const sel = $("#admin-signup-form").elements.hospital_id;
  const msg = $("#admin-signup-msg");
  try {
    const { hospitals } = await api("partners");
    sel.length = 1;
    for (const h of hospitals) sel.add(new Option(h.name, h.id));
  } catch (err) { msg.textContent = err.message; }
  sel.focus();
});
$("#admin-to-login").addEventListener("click", () => {
  $("#admin-signup").hidden = true;
  showLogin();
});
$("#admin-signup-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target.elements;
  const msg = $("#admin-signup-msg");
  if (!f.hospital_id.value) return (msg.textContent = "병원을 선택하세요", f.hospital_id.focus());
  if (!f.email.validity.valid) return (msg.textContent = "이메일 형식을 확인하세요", f.email.focus());
  if (f.password.value.length < 8) return (msg.textContent = "비밀번호는 8자 이상입니다", f.password.focus());
  if (f.password.value !== f.password_confirm.value) return (msg.textContent = "비밀번호와 비밀번호 확인이 다릅니다", f.password_confirm.focus());
  try {
    await api("signup", { ...Object.fromEntries(new FormData(e.target)), hospital_id: Number(f.hospital_id.value) });
    location.reload();
  } catch (err) { msg.textContent = err.message; }
});
$("#admin-logout").addEventListener("click", async () => { await api("logout", {}).catch(() => {}); location.reload(); });

const st = { hid: null, tab: "bookings", filter: "requested", day: today(), inbox: null, openRow: null };

// ---------------------------------------------------------------- URL 상태
function readHash() {
  const p = new URLSearchParams(location.hash.slice(1));
  st.hid = Number(p.get("h")) || st.hid;
  st.tab = p.get("t") || st.tab;
  st.filter = p.get("f") || st.filter;
  st.day = p.get("d") || st.day;
}
function writeHash() {
  history.replaceState(null, "", `#h=${st.hid}&t=${st.tab}&f=${st.filter}&d=${st.day}`);
}

function setTab(t) {
  st.tab = t;
  document.querySelectorAll(".tabs__tab").forEach((b) => {
    const on = b.dataset.tab === t;
    b.setAttribute("aria-selected", on);
    b.tabIndex = on ? 0 : -1;
  });
  if (t !== "profile") st.tab = "bookings";  // 예전 주소의 slots·inbox 탭은 대시보드 한 화면에 들어 있다
  $("#dash").hidden = t === "profile";
  $("#panel-profile").hidden = t !== "profile";
  writeHash();
  if (t === "profile") return loadProfile();
  loadInbox();
  loadSlots();
}

// ---------------------------------------------------------------- 예약 요청
function bookingRow(b) {
  const p = b.patient;
  const answers = Object.entries(b.answers).map(([k, v]) => `<dt>${esc(fieldLabel(k))}</dt><dd>${esc(v)}</dd>`).join("");
  const offer = b.offer ? `<span class="sub">제안: ${b.offer.map((o) => esc(`${o.date} ${o.time}`)).join(", ")}</span>` : "";
  const msg = b.message ? `<span class="sub">병원 메시지: ${esc(b.message)}</span>` : "";
  let acts = "";
  if (b.status === "requested") {
    acts = `<button type="button" class="btn btn--primary" data-act="confirm">확정</button>
      <button type="button" class="btn" data-open="propose">다른 시간 제안</button>
      <button type="button" class="btn btn--quiet" data-open="decline">거절</button>`;
  } else if (b.status === "confirmed") {
    acts = `<button type="button" class="btn" data-act="visited">방문 완료</button>
      <button type="button" class="btn btn--quiet" data-act="no_show">노쇼</button>`;
  }
  return `<tr data-id="${b.id}">
    <td><span class="when">${esc(b.date)} ${esc(b.time)}</span><span class="sub mono">요청 #${b.id}</span></td>
    <td class="who"><strong>${esc(p.name)} ${p.name_en ? `(${esc(p.name_en)})` : ""}</strong>
      <span>${esc(p.nationality)}, 한국어 ${esc(p.korean || "미입력")}</span>
      <span class="mono">체류 ${esc(p.stay_from)}~${esc(p.stay_to)}</span></td>
    <td>${esc(b.procedure)}</td>
    <td>${answers ? `<dl>${answers}</dl>` : '<span class="sub">없음</span>'}
      ${b.sensitive_consent ? '<span class="sub consent">민감정보 별도 동의 받음</span>' : ""}</td>
    <td><span class="status status--${b.status}">${esc(b.status_ko)}</span>${offer}${msg}</td>
    <td><div class="acts">${acts}</div></td>
  </tr>`;
}

let labels = {};
const fieldLabel = (k) => labels[k] || k;

function answerRow(id, mode) {
  const time = (i) => `<label>${i + 1}순위<span class="times"><input type="date" class="field" name="d${i}" min="${today()}" ${i ? "" : "required"} aria-label="${i + 1}순위 날짜">
    <input type="time" class="field" name="t${i}" step="1800" ${i ? "" : "required"} aria-label="${i + 1}순위 시간"></span></label>`;
  return `<tr class="answer" data-for="${id}"><td colspan="6"><form data-mode="${mode}">
    ${mode === "propose" ? `<div class="times">${[0, 1, 2].map(time).join("")}</div>` : ""}
    <label>${mode === "propose" ? "환자에게 전할 말 (선택)" : "거절 사유 (환자에게 전달)"}
      <textarea class="field" name="message" rows="2" maxlength="200" ${mode === "decline" ? "required" : ""}></textarea></label>
    <p class="err" role="alert"></p>
    <div class="acts"><button type="submit" class="btn btn--primary">${mode === "propose" ? "제안 보내기" : "거절 보내기"}</button>
      <button type="button" class="btn btn--quiet" data-close>닫기</button></div>
  </form></td></tr>`;
}

function renderBookings() {
  const box = $("#bookings");
  if (!st.inbox) return;
  const list = st.inbox.bookings.filter((b) => st.filter === "all" || b.status === st.filter);
  const count = (s) => st.inbox.bookings.filter((b) => b.status === s).length;
  $("#count-requested").textContent = count("requested");
  $("#stat-confirmed").textContent = count("confirmed");
  if (!list.length) {
    box.innerHTML = `<p class="state">${st.filter === "requested" ? "확인을 기다리는 예약 요청이 없습니다. 환자 테스트 콘솔에서 이 병원에 예약을 요청하면 여기에 들어옵니다." : "해당하는 예약이 없습니다."}</p>`;
    return;
  }
  box.innerHTML = `<table class="req"><thead><tr><th scope="col">희망 일시</th><th scope="col">환자</th><th scope="col">시술</th>
    <th scope="col">사전 질문 답변</th><th scope="col">상태</th><th scope="col">처리</th></tr></thead>
    <tbody>${list.map(bookingRow).join("")}</tbody></table>`;
  if (st.openRow) openAnswer(st.openRow.id, st.openRow.mode, false);
}

function openAnswer(id, mode, focus = true) {
  document.querySelectorAll("tr.answer").forEach((r) => r.remove());
  document.querySelectorAll("tr.is-open").forEach((r) => r.classList.remove("is-open"));
  const row = $(`tr[data-id="${id}"]`);
  if (!row) return (st.openRow = null);
  row.classList.add("is-open");
  row.insertAdjacentHTML("afterend", answerRow(id, mode));
  st.openRow = { id, mode };
  if (focus) $(`tr.answer input, tr.answer textarea`)?.focus();
}

async function act(id, action, extra = {}) {
  await api(`${st.hid}/bookings/${id}`, { action, ...extra });
  st.openRow = null;
  await Promise.all([loadInbox(), loadSlots()]);  // 확정·취소하면 그 시간의 상태도 바뀐다
}

$("#bookings").addEventListener("click", async (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  const id = Number(b.closest("tr")?.dataset.id || b.closest("tr.answer")?.dataset.for);
  if (b.dataset.open) return openAnswer(id, b.dataset.open);
  if (b.hasAttribute("data-close")) {
    st.openRow = null;
    return renderBookings();
  }
  if (b.dataset.act) {
    b.disabled = true;
    try { await act(id, b.dataset.act); } catch (err) { alertIn(b.closest("td"), err.message); b.disabled = false; }
  }
});

$("#bookings").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target, id = Number(f.closest("tr").dataset.for), mode = f.dataset.mode, err = $(".err", f);
  const times = [0, 1, 2].map((i) => ({ date: f.elements[`d${i}`]?.value, time: f.elements[`t${i}`]?.value })).filter((t) => t.date && t.time);
  if (mode === "propose" && !times.length) return (err.textContent = "제안할 날짜와 시간을 하나 이상 넣어 주세요.");
  if (mode === "decline" && !f.elements.message.value.trim()) {
    err.textContent = "거절 사유를 적어 주세요.";
    return f.elements.message.focus();
  }
  const btn = $("button[type=submit]", f);
  btn.disabled = true;
  try { await act(id, mode, { times, message: f.elements.message.value }); }
  catch (x) { err.textContent = x.message; btn.disabled = false; }
});

function alertIn(el, text) {
  el.insertAdjacentHTML("beforeend", `<p class="err" role="alert">${esc(text)}</p>`);
}

document.querySelectorAll(".segmented__btn").forEach((b) => b.addEventListener("click", () => {
  st.filter = b.dataset.filter;
  document.querySelectorAll(".segmented__btn").forEach((x) => x.setAttribute("aria-pressed", x === b));
  st.openRow = null;
  writeHash();
  renderBookings();
}));

// ---------------------------------------------------------------- 알림과 대기
function renderInbox() {
  const { notices, waitlist } = st.inbox;
  const unread = notices.filter((n) => !n.read_at).length;
  $("#count-unread").textContent = unread;
  $("#stat-wait").textContent = waitlist.filter((w) => !w.notified_at).length;
  $("#notices").innerHTML = notices.length
    ? `<ul class="notes">${notices.map((n) => `<li class="${n.read_at ? "" : "is-unread"}"><time>${esc(kst(n.created_at))}</time>
        <span><strong>${esc(n.patient)}</strong>, 예약 #${n.booking_id} (${esc(n.date)} ${esc(n.time)}):
        ${esc(KIND[n.kind] || n.kind)}${n.minutes ? ` ${n.minutes}분` : ""}${n.message ? `, ${esc(n.message)}` : ""}</span>
        <span class="muted">${n.read_at ? "읽음" : "새 알림"}</span></li>`).join("")}</ul>`
    : `<p class="state">받은 알림이 없습니다.</p>`;
  $("#waitlist").innerHTML = waitlist.length
    ? `<table class="req"><thead><tr><th scope="col">날짜</th><th scope="col">환자</th><th scope="col">시술</th><th scope="col">상태</th></tr></thead><tbody>
       ${waitlist.map((w) => `<tr><td class="when">${esc(w.date)}</td><td>${esc(w.patient)}</td><td>${esc(w.procedure)}</td>
       <td>${w.notified_at ? `<span class="status status--confirmed">자리 알림 보냄</span>` : `<span class="status">대기 중</span>`}</td></tr>`).join("")}</tbody></table>`
    : `<p class="state">대기 등록한 환자가 없습니다.</p>`;
}

async function loadInbox() {
  try {
    const [inbox, prof] = await Promise.all([api(`${st.hid}/inbox`), labels.__hid === st.hid ? null : api(`${st.hid}/profile`)]);
    if (prof) labels = { __hid: st.hid, ...Object.fromEntries(prof.profile.required_fields.map((f) => [f.key, f.label])) };
    st.inbox = inbox;
    renderBookings();
    renderInbox();
  } catch (e) {
    $("#bookings").innerHTML = `<p class="state state--error">예약 목록을 불러오지 못했습니다: ${esc(e.message)}</p>`;
  }
}

$("#read-all").addEventListener("click", async () => {
  await api(`${st.hid}/notices/read`, {});
  loadInbox();
});

// ---------------------------------------------------------------- 예약 가능 시간
async function loadSlots() {
  $("#day").value = st.day;
  $("#day").min = today();
  $("#day-prev").disabled = st.day <= today();
  try {
    const d = await api(`${st.hid}/slots?date=${st.day}`);
    renderSlots(d.grid);
  } catch (e) {
    $("#slots").innerHTML = `<p class="state state--error">${esc(e.message)}</p>`;
  }
}

function renderSlots(grid) {
  $("#stat-open").textContent = grid.filter((g) => g.state === "open").length;
  $("#slots").innerHTML = grid.length ? grid.map((g) => {
    const label = { open: "예약 가능", closed: "닫음", booked: `예약 #${g.booking_id}` }[g.state];
    return `<button type="button" class="slot slot--${g.state}" data-time="${g.time}" data-state="${g.state}" ${g.state === "booked" ? "disabled" : ""}
      aria-pressed="${g.state === "open"}">${g.time}<small>${label}${g.default ? "" : ", 이날만"}</small></button>`;
  }).join("") : `<p class="state">이날은 예약 시간이 없습니다. 아래에서 시간을 추가하세요.</p>`;
}

async function setSlot(time, open) {
  try {
    const d = await api(`${st.hid}/slots`, { date: st.day, time, open });
    renderSlots(d.grid);
  } catch (e) {
    alertIn($("#slots"), e.message);
  }
}

$("#slots").addEventListener("click", (e) => {
  const b = e.target.closest(".slot");
  if (b && !b.disabled) setSlot(b.dataset.time, b.dataset.state !== "open");
});
$("#addtime").addEventListener("submit", (e) => {
  e.preventDefault();
  const t = $("#newtime").value;
  if (t) setSlot(t, true);
});
$("#day").addEventListener("change", (e) => { if (e.target.value) { st.day = e.target.value; writeHash(); loadSlots(); } });
$("#day-prev").addEventListener("click", () => { st.day = addDays(st.day, -1); writeHash(); loadSlots(); });
$("#day-next").addEventListener("click", () => { st.day = addDays(st.day, 1); writeHash(); loadSlots(); });

// ---------------------------------------------------------------- 병원 정보
const ROWS = {
  procedures: (r = {}) => `<tr><td><input aria-label="시술" placeholder="시술" name="name" value="${esc(r.name)}" required maxlength="40"></td>
    <td><input aria-label="가격 안내" placeholder="가격 안내" name="price" value="${esc(r.price)}" maxlength="100"></td>
    <td><input aria-label="유의사항" placeholder="유의사항" name="note" value="${esc(r.note)}" maxlength="200"></td><td>${del}</td></tr>`,
  doctors: (r = {}) => `<tr><td><input aria-label="의료진 이름" placeholder="의료진 이름" name="name" value="${esc(r.name)}" required maxlength="40"></td>
    <td><input aria-label="담당 시술" placeholder="담당 시술" name="procedures" value="${esc((r.procedures || []).join(", "))}" maxlength="200"></td>
    <td><input aria-label="경력" placeholder="경력" name="career" value="${esc(r.career)}" maxlength="200"></td><td>${del}</td></tr>`,
  fields: (r = {}) => `<tr><td><input aria-label="사전 질문" placeholder="사전 질문" name="label" value="${esc(r.label)}" required maxlength="80"></td>
    <td><input type="checkbox" aria-label="민감정보" name="sensitive" ${r.sensitive ? "checked" : ""}></td>
    <td><input type="checkbox" aria-label="추가 사항(선택)" name="optional" ${r.optional ? "checked" : ""}></td><td>${del}</td></tr>`,
};
const del = `<button type="button" class="btn btn--quiet" data-del>삭제</button>`;
// 예약 후 안내: 시점·항목은 서버(partner.GUIDE_WHEN, GUIDE_TOPICS)와 같은 값
const WHEN = { confirmed: "예약 확정 직후", remind_eve: "방문 전날", remind_day: "방문 당일", after_d1: "시술 다음 날", after_d3: "시술 3일째" };
const TOPICS = ["준비물", "오시는 길·주차", "당일 유의사항", "시술 후 관리", "취소·변경", "기타"];
let procNames = [];
const opts = (pairs, cur) => pairs.map(([v, t]) => `<option value="${esc(v)}" ${v === cur ? "selected" : ""}>${esc(t)}</option>`).join("");
ROWS.guides = (r = {}) => `<tr><td><select aria-label="보낼 시점" name="when">${opts(Object.entries(WHEN), r.when)}</select></td>
    <td><select aria-label="대상 시술" name="procedure">${opts([["", "전체 시술"], ...procNames.map((n) => [n, n])], r.procedure || "")}</select></td>
    <td><select aria-label="항목" name="topic">${opts(TOPICS.map((t) => [t, t]), r.topic)}</select></td>
    <td><textarea aria-label="안내 내용" name="text" rows="2" required maxlength="500">${esc(r.text)}</textarea></td><td>${del}</td></tr>`;
const guidesEmpty = () => { $("#guides-empty").hidden = !!$("#rows-guides tr"); };
const form = $("#profile"), pmsg = $("#profile-msg");

// 병원 사진: 고르는 즉시가 아니라 '사진 올리기'를 누를 때 올라가고, 아래 병원 정보의 저장과는 따로다
let photoMax = 8;
function renderPhotos(list) {
  $("#photos").innerHTML = list.map((p, i) => `<li><img src="/photos/${p.id}" alt="${esc(p.caption || `병원 사진 ${i + 1}`)}" width="${p.width}" height="${p.height}" loading="lazy">
    <span>${i ? "" : "<strong>대표 사진</strong> "}${esc(p.caption)}</span>
    <div class="acts">${i ? `<button type="button" class="btn" data-photo="${p.id}" data-act="cover">대표로</button>` : ""}
    <button type="button" class="btn btn--quiet" data-photo="${p.id}" data-act="delete" aria-label="사진 지우기: ${esc(p.caption || `병원 사진 ${i + 1}`)}">지우기</button></div></li>`).join("");
  $("#photos-empty").hidden = list.length > 0;
  $("#photo-form button").disabled = list.length >= photoMax;
}
async function loadPhotos() {
  try { const d = await api(`${st.hid}/photos`); photoMax = d.max; renderPhotos(d.photos); }
  catch (e) { $("#photo-msg").textContent = `사진을 불러오지 못했습니다: ${e.message}`; }
}
$("#photos").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-photo]");
  if (!b) return;
  if (b.dataset.act === "delete" && !b.dataset.sure) {  // 되돌릴 수 없어 한 번 더 누르게 한다
    b.dataset.sure = "1";
    b.textContent = "정말 지우기";
    setTimeout(() => { delete b.dataset.sure; b.textContent = "지우기"; }, 4000);
    return;
  }
  try { renderPhotos((await api(`${st.hid}/photos/${b.dataset.photo}`, { action: b.dataset.act })).photos); }
  catch (err) { $("#photo-msg").textContent = err.message; }
});
$("#photo-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target.elements, msg = $("#photo-msg"), btn = $("button", e.target), files = [...f.files.files];
  if (!files.length) return (msg.textContent = "올릴 사진을 골라 주세요", f.files.focus());
  if (!f.rights.checked) return (msg.textContent = "사진 사용 권한을 확인하고 체크해 주세요", f.rights.focus());
  const big = files.find((x) => x.size > 8 * 1024 * 1024);
  if (big) return (msg.textContent = `${big.name} 은 8MB가 넘습니다`);
  btn.disabled = true;
  let done = 0;
  try {
    for (const file of files) {
      msg.textContent = `올리는 중 (${done + 1}/${files.length})`;
      const data = await new Promise((ok, no) => { const r = new FileReader(); r.onload = () => ok(r.result.split(",")[1]); r.onerror = no; r.readAsDataURL(file); });
      renderPhotos((await api(`${st.hid}/photos`, { data, caption: f.caption.value, rights: true })).photos);
      done += 1;
    }
    e.target.reset();
    msg.textContent = `${done}장을 올렸습니다. 환자에게 보이는 병원 카드에 바로 나옵니다.`;
  } catch (err) { msg.textContent = `${done ? `${done}장을 올린 뒤 멈췄습니다: ` : ""}${err.message}`; }
  finally { btn.disabled = $("#photos").children.length >= photoMax; }
});

async function loadProfile() {
  loadPhotos();
  try {
    const { profile: p } = await api(`${st.hid}/profile`);
    $("#rows-procedures").innerHTML = p.procedures.map((n) => ROWS.procedures({ name: n, price: p.prices[n], note: p.notes[n] })).join("");
    $("#rows-doctors").innerHTML = p.doctors.map(ROWS.doctors).join("");
    $("#rows-fields").innerHTML = p.required_fields.map(ROWS.fields).join("");
    procNames = p.procedures;
    $("#rows-guides").innerHTML = (p.guides || []).map(ROWS.guides).join("");
    guidesEmpty();
    form.elements.interpreter.value = p.interpreter.join(", ");
    form.elements.times.value = p.times.join(", ");
    form.elements.prepare.value = p.prepare || "";
    form.elements.cancel_policy.value = p.cancel_policy || "";
    pmsg.textContent = "";
  } catch (e) {
    pmsg.textContent = `병원 정보를 불러오지 못했습니다: ${e.message}`;
    pmsg.classList.add("is-error");
  }
}

form.addEventListener("click", (e) => {
  const add = e.target.closest("[data-add]");
  if (add) {
    if (add.dataset.add === "guides") procNames = rowsOf("procedures", (q) => q("name").value.trim()).filter(Boolean);
    $(`#rows-${add.dataset.add}`).insertAdjacentHTML("beforeend", ROWS[add.dataset.add]());
    guidesEmpty();
    return $(`#rows-${add.dataset.add} tr:last-child`).querySelector("input, select").focus();
  }
  if (e.target.closest("[data-del]")) { e.target.closest("tr").remove(); guidesEmpty(); }
});

const rowsOf = (id, pick) => [...document.querySelectorAll(`#rows-${id} tr`)].map((tr) => pick((n) => tr.querySelector(`[name=${n}]`)));
const list = (s) => s.split(",").map((x) => x.trim()).filter(Boolean);

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  const profile = {
    procedures: rowsOf("procedures", (q) => ({ name: q("name").value, price: q("price").value, note: q("note").value })),
    doctors: rowsOf("doctors", (q) => ({ name: q("name").value, procedures: q("procedures").value, career: q("career").value })),
    required_fields: rowsOf("fields", (q) => ({ label: q("label").value, sensitive: q("sensitive").checked, optional: q("optional").checked })),
    interpreter: list(form.elements.interpreter.value), times: list(form.elements.times.value),
    prepare: form.elements.prepare.value, cancel_policy: form.elements.cancel_policy.value,
    guides: rowsOf("guides", (q) => ({ when: q("when").value, procedure: q("procedure").value, topic: q("topic").value, text: q("text").value })),
  };
  const btn = $("button[type=submit]", form);
  btn.disabled = true;
  try {
    await api(`${st.hid}/profile`, { profile });
    labels = {};
    pmsg.classList.remove("is-error");
    pmsg.textContent = "저장했습니다. AI 컨시어지가 바로 새 정보로 안내합니다.";
  } catch (x) {
    pmsg.classList.add("is-error");
    pmsg.textContent = x.message;
  } finally {
    btn.disabled = false;
  }
});

// ---------------------------------------------------------------- 시작
document.querySelectorAll(".tabs__tab").forEach((b) => {
  b.addEventListener("click", () => setTab(b.dataset.tab));
  b.addEventListener("keydown", (e) => {
    const tabs = [...document.querySelectorAll(".tabs__tab")], i = tabs.indexOf(b);
    const next = { ArrowRight: tabs[(i + 1) % tabs.length], ArrowLeft: tabs[(i - 1 + tabs.length) % tabs.length] }[e.key];
    if (next) { setTab(next.dataset.tab); next.focus(); }
  });
});
$("#hospital").addEventListener("change", (e) => {
  st.hid = Number(e.target.value);
  st.openRow = null;
  labels = {};
  setTab(st.tab);
});

(async () => {
  readHash();
  try {
    const { hospitals } = await api("hospitals");
    $("#admin-logout").hidden = false;
    $("#hospital").innerHTML = hospitals.map((h) => `<option value="${h.id}">${esc(h.name)} (${esc(h.area)})</option>`).join("");
    if (!hospitals.some((h) => h.id === st.hid)) st.hid = hospitals[0].id;
    $("#hospital").value = st.hid;
    document.querySelectorAll(".segmented__btn").forEach((x) => x.setAttribute("aria-pressed", x.dataset.filter === st.filter));
    setTab(st.tab);
  } catch (e) {
    if (!$("#admin-login").hidden || !$("#admin-signup").hidden) return;  // 로그인 화면을 띄웠으면 끝
    $("#bookings").innerHTML = `<p class="state state--error">서버에 연결할 수 없습니다: ${esc(e.message)}</p>`;
  }
  // 새 예약 요청·알림을 받으려고 5초마다 확인 (입력 중인 제안 폼은 다시 그려도 유지)
  setInterval(() => {
    if (document.hidden || st.tab === "profile" || !$("#admin-login").hidden || !$("#admin-signup").hidden) return;
    if (document.activeElement?.closest("tr.answer")) return;
    loadInbox();
  }, 5000);
})();
