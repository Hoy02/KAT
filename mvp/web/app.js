// 에이전트 테스트 콘솔: /api/events 를 폴링해 대화와 툴 라벨을 그린다.
const $ = (s) => document.querySelector(s);
const stream = $("#stream"), labels = $("#labels"), input = $("#input"), send = $("#send"), shell = $(".shell");
let pendingCards = [];  // 병원 상세 카드도 답변 아래에
let speaksKorean = true;  // 환자가 마지막으로 쓴 말. 카드 문구와 버튼이 보내는 말을 맞춘다
let pendingList = null;  // 검색 결과 카드: 한 답에 하나만
let pendingMaps = [];  // 지도 카드는 에이전트 답변 아래에 붙인다
let trail = null;  // 진행 로그 블록: 답이 오면 접는다
let talk = null;  // 지금 보고 있는 대화 번호
let seq = 0, polling = false, toolNo = 0, openLabel = null, typing = null, kakaoKey = "", kakaoReady = null;

const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

// 아주 작은 마크다운: 문단, - 와 1. 목록, **굵게**. HTML 은 먼저 이스케이프한다.
function md(text) {
  // 에이전트 답변용 작은 마크다운: 문단, 목록, 표, 제목, **굵게**, `코드`
  const inline = (s) => esc(s).replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>").replace(/`([^`]+)`/g, "<code>$1</code>");
  const item = /^\s*([-*•]|\d+\.)\s+/;
  const cells = (line) => line.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
  let html = "", list = null, para = [], table = [];
  const flushPara = () => { if (para.length) html += `<p>${para.map(inline).join("<br>")}</p>`; para = []; };
  const flushList = () => { if (list) html += `<${list.tag}>${list.items.map((x) => `<li>${inline(x)}</li>`).join("")}</${list.tag}>`; list = null; };
  const flushTable = () => {
    if (!table.length) return;
    const sep = table.length > 1 && /^\s*\|?\s*:?-{2,}/.test(table[1]);
    const head = sep ? cells(table[0]) : null, body = (sep ? table.slice(2) : table).map(cells);
    html += `<div class="md-table"><table>${head ? `<thead><tr>${head.map((c) => `<th scope="col">${inline(c)}</th>`).join("")}</tr></thead>` : ""}
      <tbody>${body.map((r) => `<tr>${r.map((c) => `<td>${inline(c)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
    table = [];
  };
  const flushAll = () => { flushPara(); flushList(); flushTable(); };
  for (const line of text.trim().split("\n")) {
    const m = line.match(item), h = line.match(/^\s*(#{1,4})\s+(.+)/);
    if (/^\s*\|.*\|\s*$/.test(line)) { flushPara(); flushList(); table.push(line); continue; }
    flushTable();
    if (h) { flushPara(); flushList(); html += `<h4 class="md-h">${inline(h[2])}</h4>`; continue; }
    if (m) {
      flushPara();
      const tag = /\d/.test(m[1]) ? "ol" : "ul";
      if (list && list.tag !== tag) flushList();
      list ??= { tag, items: [] };
      list.items.push(line.replace(item, ""));
    } else if (!line.trim()) { flushPara(); flushList(); }
    else { flushList(); para.push(line); }
  }
  flushAll();
  return html;
}

function add(html, cls, tag = "div") {
  $("#chat-empty")?.remove();
  const el = document.createElement(tag);
  el.className = cls;
  el.innerHTML = html;
  stream.insertBefore(el, typing);
  stream.scrollTop = stream.scrollHeight;
  return el;
}

function setBusy(on) {
  input.disabled = on;
  send.disabled = on;
  send.setAttribute("aria-busy", on);
  if (on && !typing) {
    typing = document.createElement("div");
    typing.className = "typing";
    typing.innerHTML = "<span></span><span></span><span></span><em></em>";
    typing.querySelector("em").textContent = speaksKorean ? "답변을 준비하고 있어요" : "Working on it";
    stream.append(typing);
    stream.scrollTop = stream.scrollHeight;
  } else if (!on && typing) {
    typing.remove();
    typing = null;
    input.focus();
  }
}

function argList(obj) {
  const rows = Object.entries(obj || {}).map(([k, v]) =>
    `<dt>${esc(k)}</dt><dd>${esc(typeof v === "string" ? v : JSON.stringify(v))}</dd>`).join("");
  return rows ? `<dl class="label__args">${rows}</dl>` : `<p class="muted">인자 없음</p>`;
}

function addLabel(text) {
  $("#tools-empty")?.remove();
  const i = text.indexOf(" ");
  const name = i < 0 ? text : text.slice(0, i);
  let args = {};
  try { args = JSON.parse(text.slice(i + 1)); } catch { args = { 원문: text.slice(i + 1) }; }
  toolNo += 1;
  document.querySelectorAll(".tool-count").forEach((c) => (c.textContent = toolNo));
  const li = document.createElement("li");
  li.className = "label";
  li.id = `tool-${toolNo}`;
  li.innerHTML = `<div class="label__head"><span class="label__name">${esc(name)}</span><span class="label__no">#${toolNo}</span></div>
    ${argList(args)}
    <div class="label__stub"><span class="stamp stamp--wait">실행 중</span><div class="label__result"></div></div>`;
  labels.append(li);
  labels.scrollTop = labels.scrollHeight;
  openLabel = li;
}

// 판단 요약은 환자 대화가 아니라 툴 기록에 남긴다
function addThought(text) {
  $("#tools-empty")?.remove();
  const li = document.createElement("li");
  li.innerHTML = `<details class="think"><summary>판단 요약</summary><p>${esc(text)}</p></details>`;
  labels.append(li);
  labels.scrollTop = labels.scrollHeight;
}

// 진행 로그: 한 턴의 확인 과정을 한 블록에 한 줄씩. 진행 중에는 펼쳐 두고, 답이 오면 "확인 과정 N단계"로 접는다
function addStep(ev) {
  let d;
  try { d = JSON.parse(ev.text); } catch { return; }
  if (!trail) {
    const el = add(`<summary></summary><ol></ol>`, "trail is-live", "details");
    el.open = true;
    trail = { el, from: ev.at, n: 0 };
  }
  if (d.img) {  // AI 가 방금 연 화면: 그 페이지를 연 줄 아래에 작게 보여 준다. 새 단계로 세지 않는다
    const at = [...trail.el.querySelectorAll("li")].reverse().find((x) => x.querySelector("a")?.getAttribute("href") === d.url) || trail.el.querySelector("ol").lastElementChild;
    if (!at) return;
    const a = document.createElement("a");
    a.className = "trail__shot";
    a.href = d.img;
    a.target = "_blank";
    a.innerHTML = `<img src="${esc(d.img)}" alt="${speaksKorean ? "AI가 연 페이지 화면" : "Page as opened by AI"}" loading="lazy" width="1280" height="900">`;
    a.querySelector("img").addEventListener("error", () => a.remove());  // 보관 기간이 지난 화면
    at.append(a);
    stream.scrollTop = stream.scrollHeight;
    return;
  }
  trail.n += 1;
  trail.el.querySelector("summary").textContent = speaksKorean ? "확인하고 있어요" : "Checking";
  const li = document.createElement("li");
  li.innerHTML = /^https?:\/\//.test(d.url || "") ? `<a href="${esc(d.url)}" target="_blank" rel="noopener noreferrer">${esc(d.text)}</a>` : esc(d.text);
  trail.el.querySelector("ol").append(li);
  stream.scrollTop = stream.scrollHeight;
}

function closeTrail(at) {
  if (!trail) return;
  const sec = Math.max(1, Math.round(at - trail.from));
  trail.el.classList.remove("is-live");
  trail.el.open = false;
  trail.el.querySelector("summary").textContent = speaksKorean ? `확인 과정 ${trail.n}단계, ${sec}초` : `${trail.n} steps, ${sec}s`;
  trail = null;
}

function closeLabel(out, isError) {
  if (!openLabel) return;
  let pretty = out, summary = out;
  try {
    const obj = JSON.parse(out);
    pretty = JSON.stringify(obj, null, 2);
    summary = obj.error || obj.message || (obj.hospitals ? `병원 ${obj.hospitals.length}곳` : Object.keys(obj).slice(0, 4).join(", "));
  } catch { /* 문자열 결과는 그대로 */ }
  const stamp = openLabel.querySelector(".stamp");
  stamp.className = isError ? "stamp stamp--grey" : "stamp";
  stamp.textContent = isError ? "오류" : "결과";
  openLabel.querySelector(".label__result").innerHTML =
    `<details><summary>${esc(String(summary).slice(0, 160))}</summary><pre>${esc(pretty)}</pre></details>`;
  if (!isError && openLabel.querySelector(".label__name").textContent === "show_hospital_map") {
    try { pendingMaps.push(JSON.parse(out)); } catch { /* 결과가 JSON 이 아니면 카드 없이 */ }
  }
  openLabel = null;
}

function callCard(ev) {
  const slots = (ev.slots || []).map((s) => `${s.date} ${s.from}~${s.to}`).join(", ");
  return add(`<h3>AI 전화 요청을 승인할까요?</h3>
    <p>승인하면 MVP 발신 대기열에 들어갑니다. MVP 서버가 켜져 있으면 실제로 전화가 걸립니다.</p>
    <dl><dt>병원</dt><dd>${esc(ev.hospital)}</dd><dt>번호</dt><dd class="mono">${esc(ev.phone)}</dd>
    <dt>시술</dt><dd>${esc(ev.procedure)} (${esc(ev.purpose)})</dd><dt>희망 시간</dt><dd class="mono">${esc(slots)}</dd>
    ${ev.dial_at ? `<dt>발신 예정</dt><dd class="mono">${esc(ev.dial_at)}</dd>` : ""}
    ${ev.fallback_sms ? `<dt>받지 않으면</dt><dd class="approve__fallback">이 문자를 대신 보냅니다: ${esc(ev.fallback_sms)}</dd>` : ""}</dl>
    <div class="approve__actions"><button type="button" class="btn btn--primary" data-yes="true">대기열에 넣기</button>
    <button type="button" class="btn" data-yes="false">승인하지 않음</button></div>`, "approve");
}

// 맡기기 카드: 어디까지 대신 해도 되는지를 한 번에 보여 주고 승인받는다
function taskCard(ev) {
  const t = ev.task, ko = speaksKorean, L = (a, b) => (ko ? a : b);
  const row = (k, v) => `<dt>${k}</dt><dd>${v}</dd>`;
  return add(`<h3>${L("이 예약을 맡길까요?", "Shall I take care of this booking?")}</h3>
    <p>${L("한 번 승인하면 확정될 때까지 이어서 진행합니다. 화면을 닫아도 됩니다.", "Approve once and I will keep going until it is confirmed. You can close this page.")}</p>
    <dl>${row(L("시술", "Treatment"), esc(t.procedure) + (t.shots ? ` ${esc(t.shots)}${L("샷", " shots")}` : ""))}
    ${row(L("희망 시간", "Times"), t.slots.map((s) => `<span class="mono">${esc(s.date)} ${esc(s.from)}~${esc(s.to)}</span>`).join("<br>"))}
    ${row(L("연락 순서", "Clinics, in order"), `<ol class="approve__order">${t.clinics.map((c) => `<li>${esc(c.name)} <small class="muted">${esc(c.area || "")}</small></li>`).join("")}</ol>`)}
    ${t.max_price ? row(L("금액 상한", "Price limit"), L(`${t.max_price.toLocaleString()}원. 넘으면 먼저 묻습니다`, `KRW ${t.max_price.toLocaleString()}. I will ask you if it is higher`)) : ""}
    ${t.send_at ? row(L("첫 연락", "First contact"), `<span class="mono">${esc(t.send_at)}</span>`) : ""}</dl>
    <ul class="approve__scope">
      <li>${L("희망 시간 안에서 가능하다고 하면 그 시각으로 확정을 부탁합니다", "If a clinic offers a time you listed, I will ask them to confirm it")}</li>
      <li>${L("이름, 국적과 희망 시간을 병원에 전하고 간단한 질문에 답합니다", "I share your name, nationality and preferred times, and answer simple questions")}</li>
      <li>${L("예약금, 건강 정보, 다른 시간은 먼저 묻습니다. 결제는 하지 않습니다", "I will ask you first about deposits, health information or other times. I never pay")}</li>
      <li>${L("안 되면 병원에 알리고 다음 병원에 문의합니다", "If it does not work out, I tell the clinic and contact the next one")}</li></ul>
    <label class="approve__opt"><input type="checkbox" name="allow_call" checked> ${L("문자에 답이 없으면 AI가 전화해도 됩니다", "AI may call the clinic if they do not reply by text")}</label>
    ${t.has_phone ? `<label class="approve__opt"><input type="checkbox" name="share_phone"> ${L("병원이 물으면 내 연락처를 알려 줘도 됩니다 (전화번호, 통화에서는 이메일도)", "You may give the clinic my phone number if they ask (and my email on a call)")}</label>` : ""}
    <details class="approve__first"><summary>${L("병원에 보낼 첫 문자 보기", "See the first text to the clinic")}</summary><p class="approve__sms">${esc(t.first_text)}</p></details>
    <div class="approve__actions"><button type="button" class="btn btn--primary" data-yes="true">${L("맡기기", "Go ahead")}</button>
    <button type="button" class="btn" data-yes="false">${L("맡기지 않음", "Not now")}</button></div>`, "approve approve--task");
}

function approvalCard(ev) {
  const el = ev.task ? taskCard(ev) : ev.sms !== undefined ? add(`<h3>병원에 이 문자를 보낼까요?</h3>
    <p>서비스 번호로 병원에 보냅니다. 답장이 오면 AI 컨시어지가 정리해 알려 드립니다.</p>
    <dl><dt>병원</dt><dd>${esc(ev.hospital)}</dd><dt>번호</dt><dd class="mono">${esc(ev.phone)}</dd>
    ${ev.send_at ? `<dt>보낼 시각</dt><dd class="mono">${esc(ev.send_at)} (지금은 영업시간이 아님)</dd>` : ""}
    <dt>내용</dt><dd class="approve__sms">${esc(ev.sms)}</dd></dl>
    <div class="approve__actions"><button type="button" class="btn btn--primary" data-yes="true">보내기</button>
    <button type="button" class="btn" data-yes="false">보내지 않음</button></div>`, "approve") : callCard(ev);
  el.querySelector("[data-yes='true']").focus({ preventScroll: !!ev.task });
  if (ev.task) stream.scrollTop = el.offsetTop - stream.offsetTop - 12;  // 긴 카드는 제목부터 읽게
  el.addEventListener("click", async (e) => {
    const b = e.target.closest("button[data-yes]");
    if (!b) return;
    const options = Object.fromEntries([...el.querySelectorAll("input[type=checkbox]")].map((x) => [x.name, x.checked]));
    el.querySelectorAll("button, input").forEach((x) => (x.disabled = true));
    await fetch("/api/approve", { method: "POST", body: JSON.stringify({ yes: b.dataset.yes === "true", options }) });
  });
  el.dataset.pending = "1";
}

function resolveApproval(ok) {
  const el = stream.querySelector(".approve[data-pending]");
  if (!el) return;
  delete el.dataset.pending;
  el.querySelectorAll("input").forEach((x) => (x.disabled = true));
  if (el.classList.contains("approve--task")) {
    const text = speaksKorean ? (ok ? "맡았습니다. 진행 상황은 '내 예약'에서 볼 수 있습니다." : "맡기지 않았습니다. 병원에 연락하지 않습니다.")
      : (ok ? "On it. You can follow progress under 내 예약 (My bookings)." : "Not started. No clinic will be contacted.");
    el.querySelector(".approve__actions").outerHTML = `<p class="approve__result">${text}</p>`;
    return;
  }
  el.querySelector(".approve__actions").outerHTML =
    `<p class="approve__result">${el.querySelector(".approve__sms") ? (ok ? "확인했습니다. 병원 영업시간에 맞춰 문자를 보냅니다." : "보내지 않았습니다.")
      : (ok ? "승인했습니다. 발신 대기열에 넣었습니다." : "승인하지 않았습니다. 전화를 걸지 않습니다.")}</p>`;
}

// 병원 이미지. 파트너 사진은 모두, 그 밖에는 첫 후보를 보여 주고 열리지 않으면 다음 후보로 바꾼다
function clinicImage(images, name, cls) {
  const box = document.createElement("div");
  box.className = cls;
  const list = (images || []).filter((x) => /^(https?:\/\/|\/(photos|api\/captures)\/)/.test(x.url));
  const label = (x) => (speaksKorean ? x.source : x.source_en);
  const figure = (x) => {
    const f = document.createElement("figure");
    f.className = `clinicimg clinicimg--${esc(x.kind)}`;
    const img = document.createElement("img");
    img.alt = x.kind === "photo" ? `${name} ${x.source}` : `${name}, ${label(x)}`;
    img.referrerPolicy = "no-referrer";
    img.decoding = "async";
    const cap = document.createElement("figcaption");
    cap.innerHTML = /^https?:\/\//.test(x.page || "") ? `<a href="${esc(x.page)}" target="_blank" rel="noopener noreferrer">${esc(label(x))}</a>` : esc(label(x));
    f.append(img, cap);
    return [f, img];
  };
  const photos = list.filter((x) => x.kind === "photo");
  if (photos.length) {
    for (const x of photos) { const [f, img] = figure(x); img.addEventListener("error", () => f.remove()); img.src = x.url; box.append(f); }
    return box;
  }
  const next = (i) => {
    box.replaceChildren();
    if (i >= list.length) return box.classList.add("is-none");
    const [f, img] = figure(list[i]);
    img.addEventListener("error", () => next(i + 1));
    img.src = list[i].url;
    box.append(f);
  };
  next(0);
  return box;
}

// 검색 결과: 옆으로 넘겨 보는 병원 카드. 순위가 아니라 찾은 순서다
function hospitalList(hospitals) {
  const el = add(`<ul class="clinics__row"></ul>`, "clinics");
  el.setAttribute("role", "group");
  el.setAttribute("aria-label", speaksKorean ? "찾은 병원" : "Clinics found");
  for (const h of hospitals) {
    const li = document.createElement("li");
    li.className = "clinics__item";
    const pic = clinicImage((h.images || []).slice(0, h.partner ? 1 : 3), h.name, "clinics__pic");
    li.append(pic);
    li.insertAdjacentHTML("beforeend", `<strong>${esc(h.name)}</strong><small class="muted">${esc(h.area)}</small>
      <button type="button" class="btn" data-say="${esc(speaksKorean ? `${h.name} 자세히 알려줘` : `Tell me more about ${h.name}`)}">${speaksKorean ? "자세히" : "Details"}</button>`);
    el.firstElementChild.append(li);
  }
  el.addEventListener("click", (e) => { const b = e.target.closest("button[data-say]"); if (b) say(b.dataset.say); });
}

// 병원 상세 카드: 바로 가는 링크와, 아직 모르는 것을 병원에 묻는 버튼. 내용은 에이전트가 환자 언어로 설명한다.
function detailCard(d) {
  const links = d.links.filter((l) => /^https?:\/\//.test(l.url)), ko = speaksKorean;
  const names = d.missing.map((m) => (ko ? m.name : m.name_en)).join(", ");
  const buttons = [names && (ko ? ["병원에 물어보기", `${d.name}에 이것들을 문자로 물어봐 줘: ${names}`] : ["Ask the clinic", `Please text ${d.name} to ask about: ${names}`]),
    ko ? ["예약 문의", `${d.name}에 예약 문의하고 싶어`] : ["Book a visit", `I would like to book a visit at ${d.name}`]].filter(Boolean);
  const p = d.public_record, badge = p && p.inbound_listed ? (ko ? `외국인환자 유치기관 명단에서 확인됨 (공공데이터 ${p.as_of} 기준)` : `Found in the government list of clinics registered for foreign patients (public data, ${p.as_of})`) : "";
  const el = add(`<h3>${esc(d.name)}</h3>
    ${badge ? `<p class="detailcard__badge">${esc(badge)}</p>` : ""}
    ${names ? `<p class="muted">${ko ? "아직 모르는 것" : "Not confirmed yet"}: ${esc(names)}</p>` : ""}
    <p class="detailcard__links">${links.map((l) => `<a href="${esc(l.url)}" target="_blank" rel="noopener noreferrer">${esc(l.name)}</a>`).join("")}</p>
    <div class="approve__actions">${buttons.map(([label, text]) => `<button type="button" class="btn" data-say="${esc(text)}">${esc(label)}</button>`).join("")}</div>`, "detailcard");
  if (d.images?.length) el.prepend(clinicImage(d.images, d.name, "detailcard__pics"));
  el.addEventListener("click", (e) => { const b = e.target.closest("button[data-say]"); if (b) say(b.dataset.say); });
}

function flushMaps() {
  if (pendingList) hospitalList(pendingList);
  pendingList = null;
  pendingCards.splice(0).forEach(detailCard);
  pendingMaps.splice(0).forEach(mapCard);
}

function render(ev) {
  switch (ev.kind) {
    case "user":
      speaksKorean = (ev.text.match(/[가-힣]/g) || []).length > (ev.text.match(/[A-Za-z]/g) || []).length;
      add(esc(ev.text), "msg msg--user");
      break;
    case "lead": {  // 툴을 부르며 하는 안내 멘트. 로그가 막 시작했으면 그 위에, 한참 진행된 뒤면 로그를 접고 아래에
      if (trail && trail.n > 2) closeTrail(ev.at);
      const el = add(md(ev.text), "msg msg--agent");
      if (trail) stream.insertBefore(el, trail.el);
      break;
    }
    case "step": addStep(ev); break;
    case "text": closeTrail(ev.at); add(md(ev.text), "msg msg--agent"); flushMaps(); break;
    case "ask": add(md(ev.text), "msg msg--agent msg--ask"); break;  // 답과 카드 다음에 따로
    case "done": closeTrail(ev.at); flushMaps(); if (!$("#panel-me").hidden) loadMe(); break;  // 답변 없이 턴이 끝나도 지도는 보여 준다
    case "think": addThought(ev.text); break;
    case "call": addLabel(ev.text); break;
    case "result": closeLabel(ev.text, false); break;
    case "error": closeLabel(ev.text, true); break;
    case "details": try { pendingCards.push(JSON.parse(ev.text)); } catch { /* 카드 없이 */ } break;
    case "hospitals": try { pendingList = JSON.parse(ev.text).hospitals; } catch { /* 카드 없이 */ } break;
    case "quote":
    case "info": add(esc(ev.text), "note"); break;
    case "event": add(`시스템 알림: ${esc(ev.text)}`, "note note--push"); break;
    case "fail": add(esc(ev.text), "fail"); break;
    case "approve": approvalCard(ev); break;
    case "approved": resolveApproval(true); break;
    case "declined": resolveApproval(false); break;
  }
}

async function poll() {
  if (polling) return;
  polling = true;
  try {
    for (;;) {
      const r = await fetch(`/api/events?since=${seq}`);
      const d = await r.json();
      if (talk && d.conversation !== talk) return location.reload();  // 다른 탭이나 기기에서 대화를 바꿨다
      talk = d.conversation;
      d.events.forEach((ev) => { render(ev); seq = ev.seq + 1; });
      if (!d.busy) break;
      setBusy(true);  // 병원 알림으로 에이전트가 먼저 말하는 중에도 입력을 막는다
      await new Promise((ok) => setTimeout(ok, 600));
    }
  } catch {
    add("콘솔 서버에 연결할 수 없습니다. python -m mvp.web 이 켜져 있는지 확인하세요.", "fail");
  } finally {
    polling = false;
    setBusy(false);
  }
}

async function say(text) {
  text = text.trim();
  if (!text || input.disabled) return;
  setBusy(true);
  const r = await fetch("/api/chat", { method: "POST", body: JSON.stringify({ text }) }).catch(() => null);
  if (!r || !r.ok) {
    const d = r ? await r.json().catch(() => ({})) : {};
    add(esc(d.error || "메시지를 보내지 못했습니다."), "fail");
    setBusy(false);
    return;
  }
  input.value = "";
  input.style.height = "";
  while (polling) await new Promise((ok) => setTimeout(ok, 100));  // 대기 중 확인이 끝난 뒤 이어서
  poll();
}

$("#composer").addEventListener("submit", (e) => { e.preventDefault(); say(input.value); });
input.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); say(input.value); }
});
input.addEventListener("input", () => { input.style.height = ""; input.style.height = `${input.scrollHeight}px`; });
stream.addEventListener("click", (e) => {
  const chip = e.target.closest(".chip");
  if (chip) say(chip.textContent);
});

const aside = $(".pane--tools"), narrow = () => matchMedia("(max-width: 60rem)").matches;

function setPanel(p) {
  aside.dataset.panel = p;
  document.querySelectorAll(".tabs__tab").forEach((t) => {
    const on = t.dataset.panel === p;
    t.setAttribute("aria-selected", on);
    t.tabIndex = on ? 0 : -1;
  });
  for (const name of ["tools", "mine", "me", "patient"]) $(`#panel-${name}`).hidden = p !== name;
  if (p === "mine") seenMine();
  if (p === "me") loadMe();
  history.replaceState(null, "", p === "tools" ? location.pathname : `#${p}`);  // 새로고침해도 같은 패널
}

function switchView(v) {
  shell.dataset.view = v;
  document.querySelectorAll(".switch__tab").forEach((t) => t.setAttribute("aria-pressed", t.dataset.view === v));
  if (v !== "chat") setPanel(v);
}

function showPanel(p) { narrow() ? switchView(p) : setPanel(p); }

document.querySelectorAll(".switch__tab").forEach((t) => t.addEventListener("click", () => switchView(t.dataset.view)));
document.querySelectorAll(".tabs__tab").forEach((t) => {
  t.addEventListener("click", () => setPanel(t.dataset.panel));
  t.addEventListener("keydown", (e) => {
    const tabs = [...document.querySelectorAll(".tabs__tab")], i = tabs.indexOf(t);
    const next = { ArrowRight: tabs[(i + 1) % tabs.length], ArrowLeft: tabs[(i - 1 + tabs.length) % tabs.length] }[e.key];
    if (next) { setPanel(next.dataset.panel); next.focus(); }
  });
});

// ---------------------------------------------------------------- 환자 프로필
const profile = $("#profile"), profileMsg = $("#profile-msg");

function fillProfile(p) {
  for (const [k, v] of Object.entries(p)) if (profile.elements[k]) profile.elements[k].value = v;
  $("#patient").textContent = `${p.name} (${p.nationality || "국적 미입력"})`;
  const empty = $("#empty-name");
  if (empty) empty.textContent = p.name;
}

function profileNote(text, isError) {
  profileMsg.textContent = text;
  profileMsg.classList.toggle("is-error", isError);
}

async function savePatient(body) {
  profile.querySelectorAll("input, button").forEach((x) => (x.disabled = true));
  try {
    const r = await fetch("/api/patient", { method: "POST", body: JSON.stringify(body) });
    const d = await r.json();
    if (!r.ok) {
      profileNote(d.error || "저장하지 못했습니다.", true);
      return;
    }
    fillProfile(d.patient);
    profileNote("저장했습니다. 다음 메시지부터 이 환자로 대화합니다.", false);
  } catch {
    profileNote("콘솔 서버에 연결할 수 없습니다.", true);
  } finally {
    profile.querySelectorAll("input, button").forEach((x) => (x.disabled = false));
  }
}

profile.addEventListener("submit", (e) => {
  e.preventDefault();
  const name = profile.elements.name;
  name.setAttribute("aria-invalid", !name.value.trim());
  if (!name.value.trim()) {
    profileNote("이름은 비울 수 없습니다.", true);
    return name.focus();
  }
  savePatient({ patient: Object.fromEntries(new FormData(profile)) });
});
$("#profile-default").addEventListener("click", () => savePatient({ default: true }));
$("#patient").addEventListener("click", () => {
  showPanel("patient");
  profile.elements.name.focus();
});

$("#reset").addEventListener("click", async () => {
  const r = await fetch("/api/reset", { method: "POST" });
  if (!r.ok) return add(esc((await r.json()).error), "fail");
  location.reload();
});

// ---------------------------------------------------------------- 회원가입·로그인
const signup = $("#signup"), signupForm = $("#signup-form"), signupMsg = $("#signup-msg");

// 로그인·회원가입 전환 (세그먼트 컨트롤)
const seg = $(".seg");
seg.addEventListener("click", (e) => {
  const b = e.target.closest(".seg__btn");
  if (!b) return;
  seg.dataset.mode = b.dataset.auth;
  for (const x of seg.querySelectorAll(".seg__btn")) x.setAttribute("aria-pressed", x === b);
  $("#login-form").hidden = b.dataset.auth !== "login";
  signupForm.hidden = b.dataset.auth !== "signup";
});

function showAccount(user) {
  $(".phone").classList.toggle("is-guest", !user);
  signup.hidden = !!user;
  $("#logout").hidden = !user;
  if (!user) $("#patient").textContent = "가입 전";
}

async function account(path, body) {
  const r = await fetch(path, { method: "POST", body: JSON.stringify(body) });
  const d = await r.json();
  if (!r.ok) throw new Error(d.error || "처리하지 못했습니다.");
  location.reload();  // 회원이 바뀌면 대화·내 예약을 새로 불러온다
}

$("#login-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const data = Object.fromEntries(new FormData(e.target)), msg = $("#login-msg");
  if (!data.email || !data.password) { msg.textContent = "이메일과 비밀번호를 입력해 주세요."; return msg.classList.add("is-error"); }
  account("/api/login", data).catch((err) => { msg.textContent = err.message; msg.classList.add("is-error"); });
});
$("#signup-sample").addEventListener("click", async () => {
  const s = await (await fetch("/api/state")).json();
  for (const [k, v] of Object.entries(s.patient)) if (signupForm.elements[k]) signupForm.elements[k].value = v;
  // 샘플 이메일은 한 번만 가입할 수 있어 매번 다른 주소로
  signupForm.elements.email.value = `emily.${Date.now().toString(36)}@example.com`;
});
signupForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = signupForm.elements, data = Object.fromEntries(new FormData(signupForm));
  const consents = { terms: f.terms.checked, privacy: f.privacy.checked, health: f.health.checked, marketing: f.marketing.checked };
  const password = data.password;
  for (const k of ["terms", "privacy", "health", "marketing", "password"]) delete data[k];
  const need = ["name", "email", "stay_from", "stay_to"], bad = need.filter((k) => !String(data[k] || "").trim());
  need.forEach((k) => f[k].setAttribute("aria-invalid", bad.includes(k)));
  const note = (t) => { signupMsg.textContent = t; signupMsg.classList.add("is-error"); };
  if (bad.length) { note("이름, 이메일, 입국일, 출국일을 입력해 주세요."); return f[bad[0]].focus(); }
  if (password.length < 8) { note("비밀번호는 8자 이상이어야 합니다."); return f.password.focus(); }
  if (!consents.terms || !consents.privacy || !consents.health) return note("필수 동의 항목에 동의해 주세요.");
  const btn = signupForm.querySelector("[type=submit]");
  btn.disabled = true;
  try { await account("/api/signup", { patient: data, consents, password }); }
  catch (err) { note(err.message === "Failed to fetch" ? "콘솔 서버에 연결할 수 없습니다." : err.message); }
  finally { btn.disabled = false; }
});
$("#logout").addEventListener("click", () => account("/api/logout", {}).catch(() => {}));

// ---------------------------------------------------------------- 테스트 시계
function showClock(s) {
  $("#clock-now").textContent = s.now;
  $("#clock-note").textContent = s.shifted ? "(앞당김)" : "";
  $("#phone-time").textContent = s.now.slice(11);
}

document.querySelector(".clock").addEventListener("click", async (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  const body = b.hasAttribute("data-clock-reset") ? { reset: true } : { add_hours: Number(b.dataset.hours) };
  b.disabled = true;
  try {
    const r = await fetch("/api/clock", { method: "POST", body: JSON.stringify(body) });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error);
    showClock(d);
  } catch (err) {
    add(esc(`시계를 바꾸지 못했습니다: ${err.message}`), "fail");
  } finally {
    b.disabled = false;
  }
});

// ---------------------------------------------------------------- 지도 카드 (카카오맵)
function loadKakao() {
  // 첫 지도에서만 SDK 를 불러온다. 키가 없거나 막히면 링크 카드로 남는다
  kakaoReady ??= new Promise((ok, fail) => {
    const s = document.createElement("script");
    s.src = `https://dapi.kakao.com/v2/maps/sdk.js?appkey=${encodeURIComponent(kakaoKey)}&autoload=false`;
    s.onload = () => window.kakao.maps.load(ok);
    s.onerror = fail;
    document.head.append(s);
  });
  return kakaoReady;
}

function mapCard(m) {
  const el = add(`<div class="mapcard__map" role="img" aria-label="${esc(m.name)} 위치 지도"></div>
    <div class="mapcard__body"><strong>${esc(m.name)}</strong><span>${esc(m.address)}</span>
    <span class="mapcard__links"><a href="${esc(m.map_url)}" target="_blank" rel="noopener">카카오맵에서 보기</a>
    <a href="${esc(m.directions_url)}" target="_blank" rel="noopener">길찾기</a></span></div>`, "mapcard");
  const box = el.querySelector(".mapcard__map");
  if (!kakaoKey) return box.remove();
  loadKakao().then(() => {
    // 지도는 그림(role=img)으로 두고, 열기·길찾기는 아래 링크로: SDK 안의 링크·영역은 탭 순서에서 뺀다
    new MutationObserver(() => box.querySelectorAll("a, area").forEach((e) => (e.tabIndex = -1))).observe(box, { childList: true, subtree: true });
    const pos = new kakao.maps.LatLng(m.lat, m.lng);
    const map = new kakao.maps.Map(box, { center: pos, level: 3 });
    new kakao.maps.Marker({ position: pos }).setMap(map);
  }).catch(() => { box.textContent = "지도를 불러오지 못했습니다. KAKAO_JS_KEY 와 등록 도메인을 확인하세요."; box.classList.add("mapcard__map--off"); });
}

const stateLoaded = fetch("/api/state").then((r) => r.json()).then((s) => {
  kakaoKey = s.kakao_js_key || "";
  showClock(s);
  $("#model").textContent = `${s.model}, effort ${s.effort}`;
  fillProfile(s.patient);
  showAccount(s.user);
  if (s.user?.returning && $("#chat-empty")) $("#chat-empty h2").innerHTML = `${esc(s.user.name)}님, 다시 오셨네요.<br>무엇을 도와드릴까요?`;
}).catch(() => { $("#model").textContent = "연결 안 됨"; });

// ---------------------------------------------------------------- 내 비서: 기억과 지난 대화
async function loadMe() {
  const r = await fetch("/api/me").catch(() => null);
  if (!r || !r.ok) return;
  const d = await r.json(), none = (t) => `<li class="muted">${t}</li>`;
  $("#retain-note").textContent = `대화는 암호화해 저장하고, ${d.retain_days}일 동안 쓰지 않으면 지웁니다.`;
  $("#memories").innerHTML = d.memories.map((m) => `<li class="mine__item me__row"><span><small class="muted">${esc(m.kind_ko)}, ${esc(m.saved_on)}</small>${esc(m.content)}</span>
    <button type="button" class="btn btn--quiet" data-forget="${m.id}" aria-label="기억 지우기: ${esc(m.content)}">지우기</button></li>`).join("") || none("아직 기억하는 것이 없습니다.");
  $("#conversations").innerHTML = d.conversations.map((c) => `<li class="mine__item me__row"><span><small class="muted">${esc(c.updated_at.slice(0, 10))}${c.id === d.current ? ", 지금 대화" : ""}</small>${esc(c.title)}</span>
    <span class="me__buttons">${c.id === d.current ? "" : `<button type="button" class="btn btn--quiet" data-open="${c.id}" aria-label="이어서 대화하기: ${esc(c.title)}">이어 하기</button>`}
    <button type="button" class="btn btn--quiet" data-remove="${c.id}" aria-label="대화 지우기: ${esc(c.title)}">지우기</button></span></li>`).join("") || none("저장된 대화가 없습니다.");
}

$("#panel-me").addEventListener("click", async (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  if (!b.dataset.open && !b.dataset.sure) {  // 지우기는 되돌릴 수 없어 한 번 더 누르게 한다
    b.dataset.sure = "1";
    b.textContent = "정말 지우기";
    setTimeout(() => { delete b.dataset.sure; b.textContent = "지우기"; }, 4000);
    return;
  }
  const [path, id] = b.dataset.open ? ["conversations/open", b.dataset.open] : b.dataset.remove ? ["conversations/delete", b.dataset.remove] : ["memories/delete", b.dataset.forget];
  const r = await fetch(`/api/${path}`, { method: "POST", body: JSON.stringify({ id: Number(id) }) });
  if (!r.ok) return add(esc((await r.json()).error), "fail");
  if (b.dataset.open || Number(b.dataset.remove) === talk) return location.reload();
  loadMe();
});

// ---------------------------------------------------------------- 내 예약: 병원 쪽 변화를 알림으로
const CALL_KO = { draft: "승인 전", queued: "발신 대기", calling: "통화 중", done: "통화 완료", failed: "실패", blocked: "차단", canceled: "취소", sms: "문자 문의" };
let mineSnap = null, unseen = 0;

function seenMine() {
  unseen = 0;
  document.querySelectorAll(".mine-count").forEach((c) => (c.textContent = ""));
}

function notifyChange(b) {
  if (!["confirmed", "alternative", "visited", "no_show"].includes(b.status)) return;  // 알림 문장은 에이전트가 말한다
  if ($("#panel-mine").hidden) {
    unseen += 1;
    document.querySelectorAll(".mine-count").forEach((c) => (c.textContent = unseen));
  }
}

function renderMine(d) {
  const card = (title, rows, status, extra = "") => `<li class="mine__item"><div class="label__head"><span class="label__name">${title}</span>${status}</div>
    <dl class="label__args">${rows}</dl>${extra}</li>`;
  const rows = (o) => Object.entries(o).filter(([, v]) => v).map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("");
  const parts = [];
  if (d.tasks?.length) parts.push(`<h3>맡긴 예약</h3><ul class="mine__list">${d.tasks.map((t) => card(
    `#${t.id} ${esc(t.procedure)}`, rows({ 확정: t.result && `${t.result.hospital} ${t.result.date} ${t.result.time}`, 희망: t.slots.map((x) => `${x.date} ${x.from}~${x.to}`).join(", ") }),
    `<span class="pill ${{ confirmed: "pill--confirmed", asking: "pill--requested", ended: "pill--alternative" }[t.status] || ""}">${esc(t.status_ko)}</span>`,
    `<ol class="task">${t.contacts.map((c) => `<li class="task__step task__step--${c.state}"><strong>${esc(c.hospital)}</strong> <span>${esc(c.state_ko)}${c.by && c.state !== "passed" ? `, ${esc(c.by)}` : ""}${c.request_id ? ` <span class="mono muted">${esc(c.request_id)}</span>` : ""}</span>
      ${c.note ? `<small class="muted">${esc(c.note)}</small>` : ""}${c.until ? `<small class="muted">${esc(c.until)}까지 기다림</small>` : ""}</li>`).join("")}</ol>`)).join("")}</ul>`);
  if (d.bookings.length) parts.push(`<h3>파트너 예약</h3><ul class="mine__list">${d.bookings.map((b) => card(
    `${esc(b.id)} ${esc(b.hospital)}`, rows({ 시술: b.procedure, 일시: `${b.date} ${b.time}`, 제안: b.offer && b.offer.map((o) => `${o.date} ${o.time}`).join(", "), 병원: b.hospital_message }),
    `<span class="pill pill--${b.status}">${esc(b.status_ko)}</span>`)).join("")}</ul>`);
  const OUT_KO = { confirmed: "예약 확정", not_available: "희망 시간 불가", unclear: "확인 필요" };
  if (d.calls.length) parts.push(`<h3>AI 전화·문자 문의</h3><ul class="mine__list">${d.calls.map((c) => { const o = c.outcome || {}; return card(
    `${esc(c.id)} ${esc(c.hospital || "")}`, rows({ 시술: c.procedure, 희망: (c.slots || []).map((x) => `${x.date} ${x.from}~${x.to}`).join(", "),
      발신: c.status === "queued" && c.next_at && new Date(c.next_at).toLocaleString("ko-KR", { timeZone: "Asia/Seoul", dateStyle: "short", timeStyle: "short" }),
      "문자 예약": c.sms_at && new Date(c.sms_at).toLocaleString("ko-KR", { timeZone: "Asia/Seoul", dateStyle: "short", timeStyle: "short" }),
      일시: o.date && o.time && `${o.date} ${o.time}`, 가격: o.price, 통역: o.interpreter, 병원: o.notes, 메모: c.note }),
    c.outcome ? `<span class="pill ${o.result === "confirmed" ? "pill--confirmed" : "pill--alternative"}">${OUT_KO[o.result]}</span>`
      : `<span class="pill">${esc(CALL_KO[c.status] || c.status)}</span>`); }).join("")}</ul>`);
  if (d.waitlist.length) parts.push(`<h3>빈자리 대기</h3><ul class="mine__list">${d.waitlist.map((w) => card(
    esc(w.hospital), rows({ 시술: w.procedure, 날짜: w.date }),
    `<span class="pill ${w.notified_at ? "pill--confirmed" : ""}">${w.notified_at ? "자리 남" : "대기 중"}</span>`)).join("")}</ul>`);
  $("#mine").innerHTML = parts.join("") || `<p class="empty empty--tools">아직 예약이나 문의가 없습니다.</p>`;
}

$("#simsms").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target, msg = $("#simsms-msg");
  const r = await fetch("/api/sim/hospital-sms", { method: "POST", body: JSON.stringify({ ref: f.elements.ref.value.trim(), content: f.elements.content.value }) });
  const d = await r.json().catch(() => ({}));
  msg.textContent = r.ok ? `${d.ref} 건으로 도착했습니다. 에이전트가 곧 알려 드립니다.` : (d.error || "넣지 못했습니다");
  if (r.ok) f.elements.content.value = "";
});

async function pollMine() {
  try {
    const d = await (await fetch("/api/bookings")).json();
    const snap = Object.fromEntries(d.bookings.map((b) => [b.id, `${b.status}|${b.updated_at}`]));
    if (mineSnap) d.bookings.filter((b) => mineSnap[b.id] && mineSnap[b.id] !== snap[b.id]).forEach(notifyChange);
    mineSnap = snap;
    renderMine(d);
  } catch { /* 서버가 꺼져 있으면 다음 주기에 다시 */ }
}
pollMine();
setInterval(() => { if (!document.hidden) pollMine(); }, 5000);
if (["#patient", "#mine", "#me"].includes(location.hash)) showPanel(location.hash.slice(1));

stateLoaded.finally(poll); // 새로고침해도 지난 대화를 다시 그린다 (지도 카드에 키가 필요해 설정을 먼저 받는다)
setInterval(() => { if (!document.hidden && !input.disabled) poll(); }, 2500);  // 병원 응답으로 에이전트가 먼저 말을 걸 때
