"use strict";

const $ = (sel, root = document) => root.querySelector(sel);
const el = (tag, attrs = {}, ...children) => {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") node.className = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (v === true) node.setAttribute(k, "");
    else node.setAttribute(k, v);
  }
  for (const c of children.flat()) if (c !== null && c !== undefined) node.append(c);
  return node;
};

let MODE = "local";
let ME = null;
let INFO = {};

async function api(path, options = {}) {
  const res = await fetch(path, { credentials: "same-origin", ...options });
  if (!res.ok) {
    let detail = res.statusText;
    try { detail = (await res.json()).detail || detail; } catch { /* not JSON */ }
    if (res.status === 401 && MODE === "server") showSignIn();
    const err = new Error(detail);
    err.status = res.status;
    throw err;
  }
  return res.status === 204 ? null : res.json();
}

/* ---------------------------------------------------------------- analytics (PostHog, when configured) */

let analytics = null;

function loadAnalytics(config) {
  // Loaded from PostHog's own host (allowed by the page's Content-Security-Policy); book titles and file names
  // are never sent, only event names, kinds and sizes. No screen recording (see the privacy policy).
  const assets = config.host.replace(".i.posthog.com", "-assets.i.posthog.com");
  const script = el("script", { src: `${assets}/static/array.js`, async: true });
  script.addEventListener("load", () => {
    if (!window.posthog) return;
    window.posthog.init(config.key, {
      api_host: config.host, person_profiles: "identified_only", capture_pageview: true,
      autocapture: false, disable_session_recording: true,
    });
    analytics = window.posthog;
    if (ME) analytics.identify(ME.id, { email: ME.email, name: ME.name });
  });
  document.head.append(script);
}

function track(event, props = {}) {
  try { analytics?.capture(event, props); } catch { /* analytics never breaks the app */ }
}

/* ---------------------------------------------------------------- account */

function showSignIn() {
  for (const id of ["home", "review", "review-epub", "admin"]) $(`#${id}`).classList.add("hidden");
  $("#signin").classList.remove("hidden");
  $("#account").replaceChildren();
  const reason = new URLSearchParams(location.search).get("signin");
  const messages = {
    failed: "Signing in didn't work. Please try again.",
    unverified: "Your Google account's e-mail address isn't verified.",
    blocked: "This account has been blocked. If you think this is a mistake, contact the site owner.",
  };
  const msg = $("#signin-msg");
  msg.textContent = messages[reason] || "";
  msg.classList.toggle("hidden", !messages[reason]);
  $("#guest-box").classList.toggle("hidden", !INFO.guests);
}

/* Guests: a library for this browser without signing in, after Cloudflare's bot check when it is on. */

function signinError(text) {
  const msg = $("#signin-msg");
  msg.textContent = text;
  msg.classList.remove("hidden");
}

async function startGuest(token = "") {
  try {
    await api("/auth/guest", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ turnstile: token }) });
  } catch (err) {
    signinError(err.message);
    $("#guest-start").disabled = false;
    return;
  }
  track("guest_started");
  await loadMe();
  show("home");
  renderAiBanner();
  refreshJobs();
}

function loadTurnstile() {
  return new Promise((resolve, reject) => {
    // (The widget's box must not have the id "turnstile": an element id would also appear as window.turnstile.)
    if (window.turnstile?.render) return resolve(window.turnstile);
    const script = el("script", { src: "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit", async: true });
    script.addEventListener("load", () => resolve(window.turnstile));
    script.addEventListener("error", () => reject(new Error("The browser check could not load. Please sign in with Google instead.")));
    document.head.append(script);
  });
}

let turnstileWidget = null;

$("#guest-start").addEventListener("click", async () => {
  $("#guest-start").disabled = true;
  $("#signin-msg").classList.add("hidden");
  if (!INFO.turnstile) { startGuest(); return; }
  try {
    const turnstile = await loadTurnstile();
    if (turnstileWidget !== null) { turnstile.reset(turnstileWidget); return; } // a retry: check again
    turnstileWidget = turnstile.render("#turnstile-box", {
      sitekey: INFO.turnstile,
      theme: matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light",
      callback: token => startGuest(token),
      "error-callback": () => { signinError("The browser check failed. Please try again."); $("#guest-start").disabled = false; },
    });
  } catch (err) {
    signinError(err.message);
    $("#guest-start").disabled = false;
  }
});

async function loadMe() {
  ME = await api("/api/me");
  renderAccount();
  if (analytics) analytics.identify(ME.id, { email: ME.email, name: ME.name });
  return ME;
}

function renderAccount() {
  const box = $("#account");
  if (MODE !== "server" || !ME) { box.replaceChildren(); return; }
  const b = ME.balance;
  if (ME.role === "guest") {
    box.replaceChildren(
      el("div", { class: "who" }, el("span", {}, "Guest"),
        el("span", { class: "muted", title: "Free pages for guests this month" }, `${b.available.toLocaleString()} pages left`)),
      el("a", { class: "button", href: "/auth/login", title: "Keep your books and get more pages" },
        el("button", { type: "button", class: "primary" }, "Sign in with Google")),
    );
    return;
  }
  if (b.unlimited) {
    box.replaceChildren(...[
      ME.picture ? el("img", { class: "avatar", src: ME.picture, alt: "", referrerpolicy: "no-referrer" }) : null,
      el("div", { class: "who" }, el("span", {}, ME.name || ME.email), el("span", { class: "muted" }, "Unlimited pages")),
      ME.ai ? el("button", { type: "button", class: "ghost", onclick: () => openAiProviders() }, "AI keys") : null,
      ME.role === "admin" ? el("button", { type: "button", class: "ghost", onclick: openAdmin }, "Dashboard") : null,
      el("button", { type: "button", class: "ghost", onclick: signOut }, "Sign out"),
    ].filter(Boolean));
    return;
  }
  const total = b.free_allowance + b.paid;
  const pct = total ? Math.round((100 * b.available) / total) : 0;
  const pages = el("div", { class: "who" },
    el("span", {}, ME.name || ME.email),
    el("span", { class: "muted", title: `${b.free_left} of ${b.free_allowance} free pages left this month${b.paid ? `, plus ${b.paid} paid pages` : ""}` },
      `${b.available.toLocaleString()} pages left`),
    el("div", { class: `meter ${pct < 15 ? "low" : ""}`, role: "meter", "aria-valuemin": "0", "aria-valuemax": String(total), "aria-valuenow": String(b.available), "aria-label": "Pages left" },
      el("div", { style: `width:${pct}%` })),
  );
  box.replaceChildren(...[
    ME.picture ? el("img", { class: "avatar", src: ME.picture, alt: "", referrerpolicy: "no-referrer" }) : null,
    pages,
    ME.ai ? el("button", { type: "button", class: "ghost", onclick: () => openAiProviders() }, "AI keys") : null,
    ME.role === "admin" ? el("button", { type: "button", class: "ghost", onclick: openAdmin }, "Dashboard") : null,
    el("button", { type: "button", class: "ghost", onclick: signOut }, "Sign out"),
  ].filter(Boolean));
}

async function signOut() {
  try { await api("/auth/logout", { method: "POST" }); } catch { /* signed out anyway */ }
  try { analytics?.reset(); } catch { /* ignore */ }
  location.href = "/";
}

const STATUS = {
  queued: "Waiting", preparing: "Converting", review: "Ready for review",
  building: "Building", done: "Done", failed: "Failed",
};
const ACTIVE = new Set(["queued", "preparing", "building"]);

/* ---------------------------------------------------------------- usage limits of the user's own keys */

// When a provider's usage limit is reached, a job waits until it resets (resume_at), or stops with that time suggested.
function fmtWhen(ts) {
  const d = new Date(ts * 1000), now = new Date();
  const tomorrow = new Date(now); tomorrow.setDate(now.getDate() + 1);
  const time = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  if (d.toDateString() === now.toDateString()) return `today at ${time}`;
  if (d.toDateString() === tomorrow.toDateString()) return `tomorrow at ${time}`;
  return `on ${d.toLocaleDateString([], { weekday: "short", day: "numeric", month: "short" })} at ${time}`;
}
const waitingForLimit = job => job.status === "queued" && job.resume_at && job.resume_at * 1000 > Date.now();
const stoppedByLimit = job => job.status === "failed" && job.resume_at && job.resume_at * 1000 > Date.now();

async function resumeJob(job, when) {
  try {
    await api(`/api/jobs/${job.id}/resume`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ when }) });
    track("job_resumed", { when });
  } catch (err) { alert(err.message); }
  refreshJobs();
}

async function holdJob(job) {
  try { await api(`/api/jobs/${job.id}/hold`, { method: "POST" }); } catch (err) { alert(err.message); }
  refreshJobs();
}

// What a card shows for a job a usage limit stopped or holds, and its buttons.
function limitControls(job, card, buttons) {
  if (waitingForLimit(job)) {
    card.append(el("div", { class: "limit-note", dir: "auto" },
      el("strong", {}, `Paused until ${fmtWhen(job.resume_at)}. `),
      `${job.notice ? `${job.notice}. ` : ""}It continues on its own then, from where it stopped.`));
    buttons.prepend(el("button", { type: "button", onclick: () => resumeJob(job, "now") }, "Try now"));
    buttons.insertBefore(el("button", { type: "button", class: "ghost", onclick: () => holdJob(job) }, "Don't continue on its own"),
      buttons.querySelector(".danger"));
  } else if (stoppedByLimit(job)) {
    card.append(el("div", { class: "limit-note" },
      `The usage limit resets ${fmtWhen(job.resume_at)}. Schedule the book to continue then? Finished parts are kept.`));
    buttons.prepend(el("button", { type: "button", class: "primary", onclick: () => resumeJob(job, "reset") }, `Continue ${fmtWhen(job.resume_at)}`));
  }
}

/* ---------------------------------------------------------------- AI tools on the public site */

const aiTools = () => INFO.mode === "local" || ME?.ai || (INFO.ai && ME?.role === "guest");
const needsSignIn = () => INFO.mode === "server" && ME?.role === "guest";
const snDialog = $("#signin-needed");
const openSignIn = () => snDialog.showModal();
$("#sn-close").addEventListener("click", () => snDialog.close());
$("#sn-cancel").addEventListener("click", () => snDialog.close());

/* ---------------------------------------------------------------- header chips */

async function loadInfo() {
  try {
    const info = await api("/api/info");
    INFO = info;
    MODE = info.mode;
    $("#restart-app").classList.toggle("hidden", !info.can_restart);
    if (info.posthog) loadAnalytics(info.posthog);
    const chips = $("#chips");
    $("#add-to-library-box").classList.toggle("hidden", !info.library);
    if (MODE === "server") { chips.replaceChildren(); return info; }
    chips.replaceChildren(info.tesseract && info.epubcheck
      ? el("span", { class: "chip ok", title: "Tesseract reads scanned PDFs; EPUBCheck validates every book" }, el("span", { class: "dot" }), "OCR and EPUBCheck ready")
      : el("span", { class: "chip warn" }, el("span", { class: "dot" }),
        [!info.tesseract && "Tesseract missing", !info.epubcheck && "no EPUBCheck"].filter(Boolean).join(" · ")));
    return info;
  } catch { return { mode: "local" }; /* the page still works without it */ }
}

/* ---------------------------------------------------------------- upload */

const form = $("#upload");
const fileInput = $("#file");
const drop = $("#drop");
let chosen = null;

function choose(file) {
  if (!file) return;
  if (!/\.(pdf|epub)$/i.test(file.name) && !["application/pdf", "application/epub+zip"].includes(file.type)) {
    alertMessage(`${file.name} is not a PDF or EPUB file.`);
    return;
  }
  chosen = file;
  drop.classList.add("has-file");
  $("#drop-title").textContent = file.name;
  $("#drop-sub").textContent = `${(file.size / 1048576).toFixed(1)} MB · click to choose another`;
  $("#convert").disabled = false;
}

function alertMessage(text) {
  $("#drop-sub").textContent = text;
}

fileInput.addEventListener("change", () => choose(fileInput.files[0]));
for (const ev of ["dragenter", "dragover"]) drop.addEventListener(ev, e => { e.preventDefault(); drop.classList.add("over"); });
for (const ev of ["dragleave", "drop"]) drop.addEventListener(ev, e => { e.preventDefault(); drop.classList.remove("over"); });
drop.addEventListener("drop", e => choose(e.dataTransfer.files[0]));

form.addEventListener("submit", e => {
  e.preventDefault();
  if (!chosen) return;
  const data = new FormData(form);
  data.set("file", chosen, chosen.name);
  data.set("cover", form.cover.checked ? "true" : "false");
  data.set("review", form.review.checked ? "true" : "false");
  data.set("add_to_library", INFO.library && form.add_to_library.checked ? "true" : "false");

  const bar = $("#upload-progress");
  bar.classList.remove("hidden");
  $("#convert").disabled = true;
  const xhr = new XMLHttpRequest();
  xhr.open("POST", "/api/jobs");
  xhr.upload.onprogress = ev => { if (ev.lengthComputable) bar.firstElementChild.style.width = `${(100 * ev.loaded) / ev.total}%`; };
  xhr.onload = () => {
    bar.classList.add("hidden");
    bar.firstElementChild.style.width = "0";
    if (xhr.status >= 200 && xhr.status < 300) {
      track("book_uploaded", { kind: /\.epub$/i.test(chosen.name) ? "epub" : "pdf", size_mb: Math.round(chosen.size / 1048576), review: form.review.checked, tool: INTENT || "" });
      try { if (INTENT && INTENT !== "ebook") setNextStep(JSON.parse(xhr.responseText).id, INTENT); } catch { /* the book is still there */ }
      chosen = null;
      form.reset();
      drop.classList.remove("has-file");
      chooseTool(null);
      refreshJobs();
    } else {
      let msg = "Upload failed";
      try { msg = JSON.parse(xhr.responseText).detail || msg; } catch { /* keep default */ }
      alertMessage(msg);
      $("#convert").disabled = false;
    }
  };
  xhr.onerror = () => { bar.classList.add("hidden"); alertMessage("Upload failed: is the server still running?"); $("#convert").disabled = false; };
  xhr.send(data);
});

/* ---------------------------------------------------------------- tools: what to do with the book

   Choosing a tool first (Translate, Fix, Audiobook, E-book) sets up the upload for it. The book is made into an
   e-book as usual (without the review step for the AI tools), and when it is ready the tool's dialog opens by itself.
   The chosen next step is kept in this browser per book, so it survives a reload. */

let INTENT = null;
const TOOL_TEXT = {
  translate: ["Drop the book to translate", "A PDF or EPUB in English or another language"],
  ocrfix: ["Drop the scanned Hebrew book", "A PDF or EPUB · we fix its scanning errors next"],
  audiobook: ["Drop the book to listen to", "A Hebrew or English PDF or EPUB"],
  ebook: ["Drop a PDF or EPUB here", "PDFs become clean EPUBs, scanned ones too · EPUBs are repaired"],
};
const DEFAULT_DROP = ["Drop a PDF or EPUB here", "Born-digital or scanned · Hebrew, English and other languages"];
const TOOL_NAMES = { translate: "Translate to Hebrew", ocrfix: "Fix a scanned book", audiobook: "Make an audiobook", ebook: "Make an e-book" };

const nextSteps = () => { try { return JSON.parse(localStorage.getItem("retold-next") || "{}"); } catch { return {}; } };
function setNextStep(jobId, tool) {
  const all = nextSteps();
  if (tool) all[jobId] = tool; else delete all[jobId];
  try { localStorage.setItem("retold-next", JSON.stringify(all)); } catch { /* private mode: the buttons still work */ }
}

function toolNeedsSignIn(tool) {
  return tool !== "ebook" && needsSignIn() && INFO.ai;
}

function chooseTool(tool) {
  INTENT = tool;
  for (const card of document.querySelectorAll(".tool")) card.classList.toggle("selected", card.dataset.tool === tool);
  const [title, sub] = tool ? TOOL_TEXT[tool] : DEFAULT_DROP;
  if (!chosen) { $("#drop-title").textContent = title; $("#drop-sub").textContent = sub; }
  const intent = $("#intent");
  intent.textContent = tool ? TOOL_NAMES[tool] : "";
  intent.classList.toggle("hidden", !tool);
  // The AI tools start from a finished e-book, so they skip the chapter review; it stays available on the book.
  form.review.checked = !tool || tool === "ebook";
}

for (const card of document.querySelectorAll(".tool")) {
  card.addEventListener("click", () => {
    const tool = card.dataset.tool;
    if (toolNeedsSignIn(tool)) { openSignIn(); return; }
    if (tool !== "ebook" && !aiTools() && !(tool === "audiobook" && ME?.audiobooks)) {
      alertMessage("This tool is not available on this site.");
      return;
    }
    track("tool_chosen", { tool });
    chooseTool(tool);
    $("#upload").scrollIntoView({ behavior: "smooth", block: "center" });
    if (!chosen) fileInput.click();
  });
}

// A book made for a tool is ready: open that tool's dialog once.
function runNextSteps() {
  const all = nextSteps();
  for (const [jobId, tool] of Object.entries(all)) {
    const job = allJobs.find(j => j.id === jobId);
    if (!job) { if (allJobs.length) setNextStep(jobId, null); continue; }
    if (job.status === "failed") { setNextStep(jobId, null); continue; }
    if (job.status !== "done") continue;
    if (document.querySelector("dialog[open]")) return; // wait until the person closes what they are doing
    setNextStep(jobId, null);
    const hebrew = ["he", "iw"].includes((job.language || "").split("-")[0]);
    if (tool === "audiobook") {
      if (ME?.audiobooks) openAudiobook(job);
    } else if (aiTools()) {
      openAiJob(job, tool === "translate" ? (hebrew ? "ocrfix" : "translate") : (hebrew ? "ocrfix" : "translate"));
    }
    return;
  }
}

/* The AI status line on the home page: how to connect, or what is connected. */

async function renderAiBanner() {
  const box = $("#ai-banner");
  if (MODE !== "server" && MODE !== "local") { box.classList.add("hidden"); return; }
  if (needsSignIn()) {
    if (!INFO.ai) { box.classList.add("hidden"); return; }
    box.className = "ai-banner";
    box.replaceChildren(
      el("span", { class: "ai-banner-icon", "aria-hidden": "true" }, "✦"),
      el("div", { class: "ai-banner-text" }, el("b", {}, "Sign in to use the AI tools"),
        el("span", {}, "Translate, fix and narrate books with your own free AI account. Your books and keys stay with you.")),
      el("a", { class: "button", href: "/auth/login" }, el("button", { type: "button", class: "primary" }, "Sign in with Google")));
    return;
  }
  if (!aiTools()) { box.classList.add("hidden"); return; }
  try { await loadAiProviders(); } catch { box.classList.add("hidden"); return; }
  const ready = aiProviders.filter(p => p.ready && p.needs_key);
  if (ready.length) {
    box.className = "ai-banner connected";
    box.replaceChildren(
      el("span", { class: "ai-banner-icon", "aria-hidden": "true" }, "✓"),
      el("div", { class: "ai-banner-text" }, el("b", {}, "AI connected"), el("span", {}, ready.map(p => p.label).join(" · "))),
      el("button", { type: "button", class: "ghost", onclick: () => openAiProviders() }, "Manage"));
  } else {
    box.className = "ai-banner";
    box.replaceChildren(
      el("span", { class: "ai-banner-icon", "aria-hidden": "true" }, "✦"),
      el("div", { class: "ai-banner-text" }, el("b", {}, "Connect your free AI to start"),
        el("span", {}, "One minute, once: it runs on a free account of your own, so there is nothing to pay.")),
      el("button", { type: "button", class: "primary", onclick: () => openAiProviders() }, "Connect AI"));
  }
}

/* One-click OpenRouter (OAuth with PKCE): this browser keeps the verifier; the site exchanges the code for the user's
   own key and keeps it encrypted. */

const b64url = bytes => btoa(String.fromCharCode(...new Uint8Array(bytes))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");

async function connectOpenRouter() {
  const verifier = b64url(crypto.getRandomValues(new Uint8Array(48)));
  const state = b64url(crypto.getRandomValues(new Uint8Array(16)));
  const challenge = b64url(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier)));
  sessionStorage.setItem("or-verifier", verifier);
  sessionStorage.setItem("or-state", state);
  track("ai_openrouter_connect");
  const query = new URLSearchParams({ callback_url: `${location.origin}/?openrouter=1`, code_challenge: challenge,
    code_challenge_method: "S256", key_label: "Retold", state });
  location.href = `https://openrouter.ai/auth?${query}`;
}

// Back from OpenRouter: finish connecting. Returns a message to show, or "" when this was not a return from it.
async function finishOpenRouter() {
  const q = new URLSearchParams(location.search);
  if (!q.has("openrouter")) return "";
  const verifier = sessionStorage.getItem("or-verifier"), state = sessionStorage.getItem("or-state");
  sessionStorage.removeItem("or-verifier");
  sessionStorage.removeItem("or-state");
  history.replaceState(null, "", "/");
  const code = q.get("code");
  if (!code) return "OpenRouter was not connected.";
  if (!verifier || (q.get("state") && q.get("state") !== state)) return "That OpenRouter sign-in did not start here. Please press Connect OpenRouter again.";
  try {
    aiProviders = (await api("/api/ai/openrouter/connect", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code, code_verifier: verifier }) })).providers;
    track("ai_openrouter_connected");
    return "ok";
  } catch (err) { return err.message; }
}

/* The quick way to connect: Google AI Studio in three steps (open, create, paste: saved and tested at once), or
   OpenRouter in one click. Every other provider and the model settings are under "Other providers". */

function renderQuickConnect() {
  const box = $("#aip-quick");
  const google = aiProviders.find(p => p.id === "google");
  const router = aiProviders.find(p => p.id === "openrouter");
  const cards = [];
  if (google) {
    const result = el("p", { class: "small muted qc-result", "aria-live": "polite" });
    const input = el("input", { type: "password", autocomplete: "off", spellcheck: "false", "aria-label": "Google AI Studio key",
      placeholder: google.has_key ? "Paste a new key to replace it" : "Paste the key here" });
    let busy = false;
    const save = async () => {
      const key = input.value.trim();
      if (busy || key.length < 20) return;
      busy = true;
      result.textContent = "Saving and checking the key…";
      result.className = "small muted qc-result";
      try {
        aiProviders = (await api("/api/ai/providers", { method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ google: { key } }) })).providers;
        input.value = "";
        const r = await api("/api/ai/providers/google/test?task=translate", { method: "POST" });
        track("ai_key_tested", { provider: "google", ok: r.ok, quick: true });
        if (r.ok) { renderQuickConnect(); keysChanged(); renderAiBanner(); showAipNote("Google AI Studio is connected. You're ready to go."); return; }
        result.textContent = r.message;
        result.className = "small error qc-result";
      } catch (err) { result.textContent = err.message; result.className = "small error qc-result"; }
      finally { busy = false; }
    };
    input.addEventListener("input", save);
    const paste = el("button", { type: "button", class: "ghost small", onclick: async () => {
      try { input.value = (await navigator.clipboard.readText()).trim(); save(); }
      catch { input.focus(); result.textContent = "Press Ctrl+V (or ⌘V) in the box to paste."; }
    } }, "Paste");
    cards.push(el("div", { class: "qc-card" + (google.has_key ? " done" : "") },
      el("div", { class: "qc-head" }, el("b", {}, "Google AI Studio"),
        google.has_key ? el("span", { class: "tag ok" }, `Connected ${google.key_hint}`) : el("span", { class: "tag" }, "Recommended · free")),
      el("p", { class: "small muted" }, "One free key covers translation, OCR fixes and the audiobook voices."),
      google.has_key ? null : el("ol", { class: "qc-steps" },
        el("li", {}, el("a", { class: "btn small", href: google.key_url, target: "_blank", rel: "noopener noreferrer" }, "Open Google AI Studio ↗"),
          el("span", { class: "small muted" }, " and sign in with Google")),
        el("li", {}, "Press ", el("b", {}, "Create API key"), ", then ", el("b", {}, "Copy")),
        el("li", {}, "Come back and paste it")),
      el("div", { class: "qc-paste" }, input, paste),
      result));
  }
  if (router) {
    cards.push(el("div", { class: "qc-card" + (router.has_key ? " done" : "") },
      el("div", { class: "qc-head" }, el("b", {}, "OpenRouter"),
        router.has_key ? el("span", { class: "tag ok" }, `Connected ${router.key_hint}`) : el("span", { class: "tag" }, "One click")),
      el("p", { class: "small muted" }, "No copying: sign in to OpenRouter and allow Retold. Its free models allow 50 requests a day, so a long book takes a few days."),
      el("button", { type: "button", class: router.has_key ? "ghost small" : "primary small", onclick: () => connectOpenRouter().catch(err => showAipNote(err.message, true)) },
        router.has_key ? "Connect again" : "Connect OpenRouter")));
  }
  box.replaceChildren(...cards);
}

function showAipNote(text, bad = false) {
  const note = $("#aip-note");
  note.textContent = text;
  note.className = `notice ${bad ? "bad" : "ok"}`;
}


/* ---------------------------------------------------------------- jobs list */

let pollTimer = null;

function fmtSeconds(s) {
  if (!s && s !== 0) return "";
  const m = Math.floor(s / 60);
  return m ? `${m} min ${Math.round(s % 60)} s` : `${Math.round(s)} s`;
}

function fmtLength(s) {
  const m = Math.round(s / 60);
  return m >= 60 ? `${Math.floor(m / 60)} h ${m % 60} min` : `${Math.max(m, 1)} min`;
}

function jobCard(job) {
  if (job.kind === "audio") return audioCard(job);
  const status = el("span", { class: `badge ${job.status}` }, STATUS[job.status] || job.status);
  const operation = job.options?.operation;
  const sub = [operation === "translate" ? "Hebrew translation" : operation === "ocrfix" ? "OCR correction"
    : operation === "modernize" ? "Modern Hebrew edition"
    : job.kind === "epub" ? "EPUB enrichment" : "PDF conversion"];
  if (job.authors) sub.push(job.authors);
  if (job.report?.ai) {
    const a = job.report.ai;
    const toCheck = a.flagged.length ? ` · ${a.flagged.length} to check` : "";
    sub.push(operation === "translate" ? `${a.changed.toLocaleString()} paragraphs translated${toCheck}`
      : operation === "modernize" ? `${a.changed.toLocaleString()} of ${a.paragraphs.toLocaleString()} paragraphs modernized${toCheck}`
      : `${a.changed.toLocaleString()} of ${a.paragraphs.toLocaleString()} paragraphs corrected`);
    const used = Object.entries(a.providers || {}).map(([name, n]) => `${name}: ${n} requests`);
    if (used.length) sub.push(used.join(", "));
  } else if (job.summary && job.kind === "epub") {
    const s = job.summary;
    sub.push(`EPUB ${s.version}`);
    if (!job.report) sub.push(`${s.suggestions.length} suggestions`);
  } else if (job.summary) {
    const s = job.summary;
    sub.push(`${s.pages} pages${s.scanned_pages ? ` (${s.scanned_pages} scanned, OCR ${s.ocr_lang})` : ""}`);
    sub.push(`${job.report ? job.report.toc_entries : s.toc_entries} chapters`);
  }
  if (job.report) {
    const r = job.report;
    if (r.changes?.length) sub.push(`${r.changes.length} improvements`);
    sub.push(`${(r.size / 1048576).toFixed(1)} MB`);
    if (r.validation) sub.push(r.validation.ok ? "EPUBCheck passed" : `EPUBCheck: ${r.validation.errors.length} errors`);
  }

  const buttons = el("div", { class: "buttons" });
  if (job.status === "done") {
    buttons.append(el("a", { class: "button", href: `/api/jobs/${job.id}/epub`, onclick: () => track("book_downloaded", { kind: job.kind }) },
      el("button", { class: "primary", type: "button" }, "Download EPUB")));
    const guest = needsSignIn() && INFO.ai;
    if (ME?.audiobooks || guest) buttons.append(el("button", { type: "button", onclick: () => guest ? openSignIn() : openAudiobook(job) }, "Make audiobook"));
    if (aiTools()) {
      const hebrew = ["he", "iw"].includes((job.language || "").split("-")[0]);
      const open = task => () => needsSignIn() ? openSignIn() : openAiJob(job, task);
      buttons.append(el("button", { type: "button", onclick: open(hebrew ? "ocrfix" : "translate") },
        hebrew ? "Fix OCR errors" : "Translate to Hebrew"));
      if (hebrew) buttons.append(el("button", { type: "button", onclick: open("modernize") }, "Modernize Hebrew"));
    }
    if (INFO.library && LIB?.books.some(b => b.job_id === job.id)) buttons.append(el("button", { type: "button", disabled: true }, "In library ✓"));
    else if (INFO.library) buttons.append(el("button", { type: "button", onclick: e => addJobToLibrary(job, e.currentTarget) }, "Add to library"));
  }
  if (job.summary && !ACTIVE.has(job.status)) {
    const label = job.kind === "epub"
      ? (job.status === "review" ? "Review & enrich" : "Change improvements")
      : (job.status === "review" ? "Review & build" : "Edit chapters");
    buttons.append(el("button", { type: "button", onclick: () => openReview(job.id) }, label));
  }
  if (operation && job.status === "failed") {
    buttons.append(el("button", { type: "button", onclick: () => retryAiJob(job) }, stoppedByLimit(job) ? "Try again now" : "Try again"));
  }
  if (!ACTIVE.has(job.status) || waitingForLimit(job)) {
    buttons.append(el("button", { class: "ghost danger", type: "button", title: "Delete", onclick: () => removeJob(job) }, "Delete"));
  }

  const paused = waitingForLimit(job);
  if (paused) status.textContent = "Paused";
  const tone = job.status === "done" ? "ok" : job.status === "failed" ? "bad" : job.status === "review" || paused ? "warn" : "active";
  const card = el("div", { class: "card job with-icon" },
    el("span", { class: `job-icon ${tone}` }, icon(tone === "ok" ? "check" : tone === "bad" ? "alert" : "doc")),
    el("div", { class: "job-main" },
      el("div", { class: "name" }, el("bdi", {}, job.title || job.filename), status),
      el("div", { class: "sub muted" }, sub.join(" · ") || job.filename),
    ),
    buttons,
  );

  if (ACTIVE.has(job.status) && !paused) {
    const pct = job.total ? Math.round((100 * job.done) / job.total) : 0;
    const bar = el("div", { class: `progress ${job.total > 1 ? "" : "indeterminate"}` }, el("div", { style: job.total > 1 ? `width:${pct}%` : "" }));
    const label = job.status === "queued"
      ? (job.queue_position > 1 ? `Waiting · ${job.queue_position - 1} ahead in the queue` : job.queue_position === 1 ? "Next in the queue" : "Waiting for the previous job") :
      `${job.stage_label || "Starting"}${job.total > 1 ? ` · ${job.done}/${job.total} ${operation ? "paragraphs" : "pages"}` : ""}`;
    card.append(el("div", { class: "bar" }, bar, el("span", { class: "muted" }, label)));
    if (job.log.length) card.append(el("div", { class: "log", dir: "auto" }, job.log.slice(-4).join("\n")));
  }
  if (job.status === "failed") {
    card.append(el("div", { class: "error" }, job.error || "Failed"));
  }
  limitControls(job, card, buttons);
  if (job.status === "done" && job.report?.changes?.length) {
    card.append(el("details", { class: "changes-box" },
      el("summary", { class: "muted" }, "What was improved"),
      el("ul", { class: "changes" }, job.report.changes.map(c => el("li", { dir: "auto" }, c)))));
  }
  if (job.summary?.warnings?.length && job.status !== "failed") {
    card.append(el("div", { class: "error" }, job.summary.warnings.join(" ")));
  }
  return card;
}

let allJobs = [];
let activeKey = "";

function renderJobs() {
  const q = $("#search").value.trim().toLowerCase();
  const shown = q ? allJobs.filter(j => [j.title, j.authors, j.filename].join(" ").toLowerCase().includes(q)) : allJobs;
  $("#jobs").replaceChildren(...shown.map(jobCard));
  $("#no-jobs").classList.toggle("hidden", shown.length > 0);
  $("#no-jobs").textContent = q ? "No books match the search." : "Nothing here yet.";
}

async function refreshJobs() {
  clearTimeout(pollTimer);
  try {
    const before = activeKey;
    allJobs = await api("/api/jobs");
    // Voice names for the audiobook cards, and (while one waits or is read) whether the voice worker is online.
    if (ME?.audiobooks && allJobs.some(j => j.kind === "audio" && (ACTIVE.has(j.status) || !VOICES))) await loadVoices();
    activeKey = allJobs.filter(j => ACTIVE.has(j.status)).map(j => j.id).join();
    renderJobs();
    runNextSteps();
    if (MODE === "server" && activeKey !== before) await loadMe(); // a job started or settled: pages changed
  } catch (err) {
    if (err.status === 401) return; // signed out: the sign-in screen is showing
    $("#jobs").replaceChildren(el("p", { class: "error" }, `Cannot reach the server: ${err.message}`));
  }
  pollTimer = setTimeout(refreshJobs, allJobs.some(j => ACTIVE.has(j.status)) ? 1500 : 6000);
}

$("#search").addEventListener("input", renderJobs);

async function removeJob(job) {
  if (!confirm(`Delete "${job.title || job.filename}" and its files?`)) return;
  try { await api(`/api/jobs/${job.id}`, { method: "DELETE" }); } catch (err) { alert(err.message); }
  refreshJobs();
}

/* ---------------------------------------------------------------- audiobooks */

async function retryAudiobook(job) {
  try {
    await api(`/api/jobs/${job.id}/retry`, { method: "POST" });
    track("audiobook_retried", { engine: job.options?.engine });
  } catch (err) { alert(err.message); }
  refreshJobs();
}

// The voices on offer and whether the voice worker that makes them is online.
let VOICES = null;

async function loadVoices() {
  try { VOICES = await api("/api/voices"); } catch { /* keep what we had */ }
  return VOICES;
}

function engineOf(id) { return VOICES?.engines.find(e => e.id === id); }

function voiceLabel(job) {
  const o = job.options || {};
  const engine = engineOf(o.engine);
  const voice = engine?.voices.find(v => v.id === o.voice);
  return `${voice?.label || o.voice || ""} (${engine?.label || o.engine || ""})${o.speed && o.speed !== 1 ? `, ${Math.round(o.speed * 100)}% speed` : ""}`;
}

function audioCard(job) {
  const speaking = job.pending === "speak";
  const paused = waitingForLimit(job);
  const label = paused ? "Paused" : job.status === "building" && speaking ? "Reading aloud" : job.status === "queued" && speaking ? "Waiting for voices" : STATUS[job.status] || job.status;
  const status = el("span", { class: `badge ${job.status}` }, label);
  const sub = ["Audiobook", voiceLabel(job)];
  if (job.authors) sub.splice(1, 0, job.authors);
  if (job.summary) sub.push(`${job.summary.chapters} chapters`, job.report ? fmtLength(job.report.seconds) : `about ${fmtLength(job.summary.audio_seconds)}`);
  if (job.report) sub.push(`${(job.report.size / 1048576).toFixed(0)} MB`);

  const buttons = el("div", { class: "buttons" });
  if (job.status === "done") {
    buttons.append(el("a", { class: "button", href: `/api/jobs/${job.id}/audiobook`, onclick: () => track("audiobook_downloaded", { engine: job.options?.engine }) },
      el("button", { class: "primary", type: "button" }, "Download audiobook")));
    buttons.append(el("button", { type: "button", onclick: () => openDetails(job) }, "Edit details"));
  }
  if (job.status === "failed") {
    // The same job again: the voice worker continues from the chapters it already made.
    buttons.append(el("button", { type: "button", onclick: () => retryAudiobook(job) }, stoppedByLimit(job) ? "Try again now" : "Try again"));
  }
  if (!ACTIVE.has(job.status) || speaking) {
    buttons.append(el("button", { class: "ghost danger", type: "button", onclick: () => removeJob(job) }, ACTIVE.has(job.status) ? "Cancel" : "Delete"));
  }
  const card = el("div", { class: "card job" },
    el("div", {},
      el("div", { class: "name" }, el("bdi", {}, job.title || job.filename), status),
      el("div", { class: "sub muted" }, sub.join(" · ")),
    ),
    buttons,
  );
  if (ACTIVE.has(job.status) && !paused) {
    const pct = job.total ? Math.round((100 * job.done) / job.total) : 0;
    const bar = el("div", { class: `progress ${job.total ? "" : "indeterminate"}` }, el("div", { style: job.total ? `width:${pct}%` : "" }));
    let text;
    if (job.status === "queued" && speaking) {
      const online = VOICES?.online && VOICES.online_engines.includes(job.options?.engine);
      text = !online ? "Waiting for the voice worker to come online"
        : job.queue_position > 1 ? `${job.queue_position - 1} audiobooks ahead` : "Starting soon";
      if (job.summary) text += ` · making it takes about ${fmtLength(job.seconds_left ?? job.summary.making_seconds)}`;
    } else if (job.status === "queued") {
      text = "Waiting";
    } else if (speaking && job.total && job.done >= job.total) {
      text = "Building the audiobook file"; // everything is read; ffmpeg joins the chapters into one M4B
    } else {
      text = `${job.stage_label || "Starting"}${job.total ? ` · ${pct}%` : ""}`;
      if (job.speed) text += ` · ${job.speed.toFixed(1)}× real time`;
      if (job.seconds_left) text += ` · about ${fmtLength(job.seconds_left)} left`;
    }
    card.append(el("div", { class: "bar" }, bar, el("span", { class: "muted" }, text)));
    if (job.log.length) card.append(el("div", { class: "log", dir: "auto" }, job.log.slice(-4).join("\n")));
  }
  if (job.status === "failed") card.append(el("div", { class: "error" }, job.error || "Failed"));
  limitControls(job, card, buttons);
  return card;
}

const abDialog = $("#audiobook");
const abAudio = $("#ab-audio");
let abSource = null;
let abChapters = null;
let abChapterToken = 0;

async function openAudiobook(job) {
  if (!(await loadVoices())) { alert("The voices could not be loaded."); return; }
  abSource = job;
  abChapterToken++;
  abChapters = null;
  $("#ab-scope").value = "all";
  $("#ab-chapter-picker").classList.add("hidden");
  $("#ab-chapter-actions").classList.add("hidden");
  $("#ab-chapter-list").replaceChildren();
  const lang = (job.language || "").split("-")[0];
  $("#ab-book").textContent = job.title || job.filename;
  $("#ab-error").classList.add("hidden");
  // Only the engines the voice worker can make (the site's has no GPU for Chatterbox); all of them while it is away.
  const engines = VOICES.engines.filter(e => e.languages.includes(lang) && (!VOICES.online || VOICES.online_engines.includes(e.id)));
  if (!engines.length) {
    $("#ab-error").textContent = "Audiobooks can be made of Hebrew and English books.";
    $("#ab-error").classList.remove("hidden");
  }
  $("#ab-engine").replaceChildren(...engines.map(e => el("option", { value: e.id }, e.label)));
  $("#ab-engine").value = engines.some(e => e.id === VOICES.default.engine) ? VOICES.default.engine : engines[0]?.id || "";
  if (!$("#ab-engine").value && engines[0]) $("#ab-engine").value = engines[0].id;
  $("#ab-speed").replaceChildren(...VOICES.speeds.map(v => el("option", { value: String(v) }, v === 1 ? "Normal" : `${Math.round(v * 100)}%`)));
  $("#ab-speed").value = String(VOICES.default.speed);
  $("#ab-auto").checked = true;
  $("#ab-submit").disabled = !engines.length;
  fillVoices();
  abDialog.showModal();
}

async function loadAudiobookChapters() {
  const token = ++abChapterToken;
  const source = abSource.id;
  let preview;
  abChapters = null;
  $("#ab-chapter-actions").classList.add("hidden");
  $("#ab-chapter-list").replaceChildren();
  $("#ab-submit").disabled = true;
  $("#ab-chapter-status").textContent = "Preparing the chapter list…";
  try {
    preview = await api(`/api/jobs/${source}/audiobook/chapters`, { method: "POST" });
    let job = preview;
    while (["queued", "preparing", "building"].includes(job.status)) {
      await new Promise(resolve => setTimeout(resolve, 1000));
      job = await api(`/api/jobs/${preview.id}`);
    }
    if (job.status !== "review" || !job.summary?.chapter_list) throw new Error(job.error || "Could not prepare the chapter list.");
    if (token !== abChapterToken || abSource?.id !== source || !abDialog.open) return;
    abChapters = job.summary;
    $("#ab-chapter-list").replaceChildren(...abChapters.chapter_list.map(ch =>
      el("label", {}, el("input", { type: "checkbox", value: String(ch.index), checked: true }),
        el("span", {}, `${ch.index + 1}. ${ch.title}`))));
    $("#ab-chapter-actions").classList.remove("hidden");
    $("#ab-chapter-status").textContent = `${abChapters.chapter_list.length} sections found. Choose the ones to read.`;
  } catch (err) {
    if (token === abChapterToken && abDialog.open) {
      $("#ab-chapter-status").textContent = err.message;
      $("#ab-chapter-actions").classList.remove("hidden");
    }
  } finally {
    if (preview) await api(`/api/jobs/${preview.id}`, { method: "DELETE" }).catch(() => {});
    if (token === abChapterToken && abDialog.open) $("#ab-submit").disabled = !engineOf($("#ab-engine").value);
  }
}

$("#ab-scope").addEventListener("change", () => {
  const selected = $("#ab-scope").value === "selected";
  $("#ab-chapter-picker").classList.toggle("hidden", !selected);
  if (selected && !abChapters) loadAudiobookChapters();
});
for (const [id, checked] of [["#ab-select-all", true], ["#ab-select-none", false]]) {
  $(id).addEventListener("click", () => $("#ab-chapter-list").querySelectorAll("input").forEach(input => { input.checked = checked; }));
}
$("#ab-reload-chapters").addEventListener("click", loadAudiobookChapters);

function fillVoices() {
  const lang = (abSource.language || "").split("-")[0];
  const engine = engineOf($("#ab-engine").value);
  if (!engine) return;
  const voices = engine.voices.filter(v => v.languages.includes(lang));
  $("#ab-voice").replaceChildren(...voices.map(v => el("option", { value: v.id }, `${v.label} (${v.gender})`)));
  if (voices.some(v => v.id === VOICES.default.voice)) $("#ab-voice").value = VOICES.default.voice;
  $("#ab-quality").replaceChildren(...engine.qualities.map(q => el("option", { value: q.id }, q.label)));
  $("#ab-quality-box").classList.toggle("hidden", engine.qualities.length < 2);
  $("#ab-about").textContent = engine.about;
  const missingKey = Boolean(engine.key) && engine.has_key === false;
  $("#ab-key").classList.toggle("hidden", !missingKey);
  $("#ab-submit").disabled = missingKey;
  describeAudiobook();
}

function describeAudiobook() {
  const engine = engineOf($("#ab-engine").value);
  const lang = (abSource.language || "").split("-")[0];
  const voice = engine?.voices.find(v => v.id === $("#ab-voice").value);
  const quality = engine?.qualities.find(q => q.id === $("#ab-quality").value) || engine?.qualities[0];
  const sampleLang = engine?.id === "f5" && ["balanced", "fast"].includes(quality?.id) ? `${lang}-${quality.id}` : lang;
  $("#ab-play").disabled = !voice?.samples[sampleLang];
  const hours = quality ? 10 / quality.factor : 0;
  let text = quality ? `A 10-hour book takes about ${hours < 1 ? `${Math.round(hours * 60)} minutes` : `${Math.round(hours * 10) / 10} hours`} to make.` : "";
  if (engine?.id === "f5" && quality?.id !== "standard") text += " Fewer steps may change the sound; listen to the sample.";
  if (engine?.key === "google") text = "On Google's free tier only a few requests a day are allowed, so a long book can take several days: it pauses when the day's requests are used up and continues after Google's daily reset. With billing on in AI Studio it is much faster.";
  if (!VOICES.online) text += " The voice worker is offline right now; the audiobook will wait in the queue until it is back.";
  else if (engine && !VOICES.online_engines.includes(engine.id)) text += ` The voice worker can't make ${engine.label} voices.`;
  $("#ab-estimate").textContent = text;
}

$("#ab-engine").addEventListener("change", fillVoices);
$("#ab-add-key").addEventListener("click", () => openAiProviders("google"));
$("#ab-voice").addEventListener("change", describeAudiobook);
$("#ab-quality").addEventListener("change", describeAudiobook);
$("#ab-play").addEventListener("click", () => {
  const engine = engineOf($("#ab-engine").value);
  const voice = engine?.voices.find(v => v.id === $("#ab-voice").value);
  const lang = (abSource.language || "").split("-")[0];
  const q = $("#ab-quality").value;
  const sampleLang = engine?.id === "f5" && ["balanced", "fast"].includes(q) ? `${lang}-${q}` : lang;
  const url = voice?.samples[sampleLang];
  if (!url) return;
  if (!abAudio.paused && abAudio.getAttribute("src") === url) { abAudio.pause(); return; }
  abAudio.src = url;
  abAudio.playbackRate = Number($("#ab-speed").value) || 1;
  abAudio.play().catch(() => { /* the browser refused to play */ });
});
const closeAudiobook = () => { abAudio.pause(); abDialog.close(); };
$("#ab-close").addEventListener("click", closeAudiobook);
$("#ab-cancel").addEventListener("click", closeAudiobook);
abDialog.addEventListener("close", () => { abAudio.pause(); abChapterToken++; });
$("#ab-form").addEventListener("submit", async e => {
  e.preventDefault();
  const body = { engine: $("#ab-engine").value, voice: $("#ab-voice").value, speed: Number($("#ab-speed").value), quality: $("#ab-quality").value, auto_resume: $("#ab-auto").checked };
  if ($("#ab-scope").value === "selected") {
    if (!abChapters) { $("#ab-error").textContent = "Load the chapter list first."; $("#ab-error").classList.remove("hidden"); return; }
    body.chapters = [...$("#ab-chapter-list").querySelectorAll("input:checked")].map(input => Number(input.value));
    body.chapter_source = abChapters.chapter_source;
    if (!body.chapters.length) { $("#ab-error").textContent = "Choose at least one chapter."; $("#ab-error").classList.remove("hidden"); return; }
  }
  $("#ab-submit").disabled = true;
  try {
    await api(`/api/jobs/${abSource.id}/audiobook`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    track("audiobook_requested", { engine: body.engine, voice: body.voice });
    closeAudiobook();
    refreshJobs();
  } catch (err) {
    $("#ab-error").textContent = err.message;
    $("#ab-error").classList.remove("hidden");
  } finally {
    $("#ab-submit").disabled = false;
  }
});

/* ---------------------------------------------------------------- AI translation and OCR correction */

const aiDialog = $("#ai-dialog");
const aipDialog = $("#ai-providers-dialog");
let aiSource = null;
let aiTask = "translate";
let aiProviders = [];
let aiOrder = [];

async function loadAiProviders() {
  aiProviders = (await api("/api/ai/providers")).providers;
  return aiProviders;
}

const AI_TEXT = {
  translate: ["Translate to Hebrew", "A new Hebrew edition of the book, with its chapters, formatting and contents. Every paragraph is checked (Hebrew, length, sentences, formatting) and doubtful ones are retried; finished paragraphs are kept, so a stopped job continues where it was. A novel needs a few hundred requests."],
  modernize: ["Modernize Hebrew", "A new edition of this Hebrew book in clear, contemporary Hebrew: old-fashioned words, grammar and word order are rewritten the way a modern editor would, and scanning errors (scrambled or broken words) are repaired. Every idea, sentence, name, number and footnote mark is kept; a paragraph whose rewrite loses any of them keeps its original text and is listed to check. Several requests run at once, so a long novel takes a few hours."],
  ocrfix: ["Fix OCR errors", "A corrected copy of this scanned Hebrew book: misread letters, broken and joined words, stray characters. Corrections that change more than a few letters of a paragraph are rejected and the original kept, so the author's text is never rewritten."],
};

async function openAiJob(job, task) {
  aiSource = job;
  aiTask = task;
  $("#ai-title").textContent = AI_TEXT[task][0];
  $("#ai-about").textContent = AI_TEXT[task][1];
  $("#ai-book").textContent = job.title || job.filename;
  $("#ai-title-box").classList.toggle("hidden", task !== "translate");
  $("#ai-book-title").value = "";
  $("#ai-error").classList.add("hidden");
  try { await loadAiProviders(); } catch (err) { alert(err.message); return; }
  $("#ai-auto").checked = true;
  const preferred = {
    translate: ["cohere", "google", "nvidia", "mistral", "openrouter", "local"],
    ocrfix: ["google", "nvidia", "cohere", "mistral", "openrouter", "local"],
    modernize: ["nvidia", "openrouter", "mistral", "google", "cohere", "local"],
  }[task];
  aiOrder = preferred.filter(id => aiProviders.some(p => p.id === id && p.models[task]));
  // Cohere's models rewrite too freely for a modern edition (they shorten), so it is not ticked by default there.
  renderAiProviderList(new Set(aiProviders.filter(p => p.ready && p.id !== "local" && !(task === "modernize" && p.id === "cohere")).map(p => p.id)));
  showAiKeyState();
  aiDialog.showModal();
}

// No key yet: the dialog leads with how to get one.
function showAiKeyState() {
  const none = !aiProviders.some(p => p.ready && p.needs_key);
  $("#ai-nokey").classList.toggle("hidden", !none);
  $("#ai-providers-box").classList.toggle("hidden", none);
  $("#ai-submit").disabled = none;
}

function renderAiProviderList(checked) {
  const box = $("#ai-provider-list");
  const keep = checked || new Set([...box.querySelectorAll("input:checked")].map(i => i.value));
  box.replaceChildren(...aiOrder.map((id, index) => {
    const p = aiProviders.find(x => x.id === id);
    const move = delta => {
      const current = new Set([...box.querySelectorAll("input:checked")].map(i => i.value));
      const j = index + delta;
      if (j < 0 || j >= aiOrder.length) return;
      [aiOrder[index], aiOrder[j]] = [aiOrder[j], aiOrder[index]];
      renderAiProviderList(current);
    };
    return el("div", { class: "ai-provider" + (p.ready ? "" : " muted") },
      el("label", {}, el("input", { type: "checkbox", value: id, checked: keep.has(id), disabled: !p.ready }),
        ` ${p.label} `, el("span", { class: "muted small" }, p.models[aiTask] || "")),
      el("span", { class: "small" }, p.ready ? "" : "needs an API key"),
      el("span", {}, el("button", { type: "button", class: "ghost small", title: "Earlier", onclick: () => move(-1) }, "↑"),
        el("button", { type: "button", class: "ghost small", title: "Later", onclick: () => move(1) }, "↓")));
  }));
}

$("#ai-form").addEventListener("submit", async e => {
  e.preventDefault();
  const providers = aiOrder.filter(id => $("#ai-provider-list").querySelector(`input[value="${id}"]`)?.checked);
  if (!providers.length) {
    $("#ai-error").textContent = "Choose at least one provider (set up an API key first).";
    $("#ai-error").classList.remove("hidden");
    return;
  }
  $("#ai-submit").disabled = true;
  try {
    const body = { providers, notes: $("#ai-notes").value, title: aiTask === "translate" ? $("#ai-book-title").value : "", auto_resume: $("#ai-auto").checked };
    await api(`/api/jobs/${aiSource.id}/${aiTask}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    track(`book_${aiTask}_requested`, { providers: providers.join(",") });
    aiDialog.close();
    refreshJobs();
  } catch (err) {
    $("#ai-error").textContent = err.message;
    $("#ai-error").classList.remove("hidden");
  } finally {
    $("#ai-submit").disabled = false;
  }
});
$("#ai-close").addEventListener("click", () => aiDialog.close());
$("#ai-cancel").addEventListener("click", () => aiDialog.close());
$("#ai-setup").addEventListener("click", () => openAiProviders());
$("#ai-nokey-add").addEventListener("click", () => openAiProviders(aiTask === "translate" && INFO.mode === "local" ? "cohere" : "google"));

async function retryAiJob(job) {
  try {
    await api(`/api/jobs/${job.id}/retry`, { method: "POST" });
    refreshJobs();
  } catch (err) { alert(err.message); }
}

// The keys: per provider, what its free tier gives, how to get a key (a link and the steps), the key, a test.
async function openAiProviders(focus = "") {
  try { await loadAiProviders(); } catch (err) { alert(err.message); return; }
  const server = INFO.mode === "server";
  $("#aip-intro").textContent = server
    ? "The AI tools run on a free account of your own. Connect one below: your key is stored encrypted, used only for your books, sent only to its own provider and never shown again. Book text goes to the provider you choose, under its terms."
    : "Keys are saved only on this computer (in the app's data folder) and sent only to their own provider. Free tiers have limits; a job uses the next provider in its list when one runs out.";
  $("#aip-error").classList.add("hidden");
  if (!aipDialog.open) $("#aip-note").classList.add("hidden");
  renderQuickConnect();
  $("#aip-more").open = Boolean(focus && !["google", "openrouter"].includes(focus));
  const order = [...aiProviders].sort((a, b) => (b.id === "google") - (a.id === "google"));
  $("#aip-list").replaceChildren(...order.map(p => {
    const result = el("span", { class: "small muted", "aria-live": "polite" });
    const input = p.needs_key ? el("input", { type: "password", name: "key", autocomplete: "off", spellcheck: "false",
      "aria-label": `${p.label} API key`, placeholder: p.has_key ? `saved (${p.key_hint || "hidden"}): paste a new one to replace it` : "paste your key here" }) : null;
    const test = async () => {
      result.textContent = "Checking the key…";
      result.className = "small muted";
      try {
        await saveAiProviders(false);
        const r = await api(`/api/ai/providers/${p.id}/test?task=translate`, { method: "POST" });
        result.textContent = r.message;
        result.className = `small ${r.ok ? "ok-text" : "error"}`;
        track("ai_key_tested", { provider: p.id, ok: r.ok });
      } catch (err) { result.textContent = err.message; result.className = "small error"; }
    };
    const remove = async () => {
      if (!confirm(`Remove your ${p.label} key?`)) return;
      try {
        aiProviders = (await api(`/api/ai/providers/${p.id}/key`, { method: "DELETE" })).providers;
        openAiProviders(p.id);
      } catch (err) { alert(err.message); }
    };
    const steps = p.steps?.length ? el("ol", { class: "key-steps small" }, ...p.steps.map(step => el("li", {}, step))) : null;
    return el("fieldset", { class: "ai-provider-setup", "data-id": p.id },
      el("legend", {}, p.label, p.id === "google" ? el("span", { class: "tag" }, "Recommended: also makes audiobooks") : "",
        p.has_key ? el("span", { class: "tag ok" }, `Key saved ${p.key_hint}`) : ""),
      el("p", { class: "small" }, p.free || p.about),
      p.needs_key ? el("p", { class: "small" }, el("a", { href: p.key_url, target: "_blank", rel: "noopener noreferrer" }, p.has_key ? `Open ${p.label}'s keys page ↗` : `Get a free ${p.label} key ↗`)) : "",
      p.has_key ? "" : steps,
      input ? el("label", {}, "API key ", input) : "",
      el("details", { class: "small" }, el("summary", { class: "muted" }, "More about it, and the models"),
        el("p", { class: "muted" }, p.about),
        el("div", { class: "grid" },
          el("label", {}, "Model for translation ", el("input", { type: "text", name: "translate", value: p.models.translate || "", placeholder: p.default_models.translate || "" })),
          el("label", {}, "Model for OCR fixes ", el("input", { type: "text", name: "ocrfix", value: p.models.ocrfix || "", placeholder: p.default_models.ocrfix || "" })),
          el("label", {}, "Model for modernizing ", el("input", { type: "text", name: "modernize", value: p.models.modernize || "", placeholder: p.default_models.modernize || "" })))),
      el("div", { class: "buttons" },
        el("button", { type: "button", class: p.has_key ? "ghost small" : "small", onclick: test }, p.has_key ? "Test the key" : "Save and test"),
        p.has_key && server ? el("button", { type: "button", class: "ghost small danger", onclick: remove }, "Remove key") : "",
        result));
  }));
  if (!aipDialog.open) aipDialog.showModal();
  const target = focus && $("#aip-list").querySelector(`fieldset[data-id="${focus}"]`);
  if (target) { target.scrollIntoView({ block: "nearest" }); target.querySelector("input[name=key]")?.focus(); }
}

async function saveAiProviders(close = true) {
  const updates = {};
  for (const box of $("#aip-list").querySelectorAll("fieldset")) {
    const entry = { models: Object.fromEntries(["translate", "ocrfix", "modernize"].map(t => [t, box.querySelector(`[name=${t}]`).value])) };
    const key = box.querySelector("[name=key]");
    if (key && key.value.trim()) entry.key = key.value.trim();
    updates[box.dataset.id] = entry;
  }
  aiProviders = (await api("/api/ai/providers", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(updates) })).providers;
  for (const key of $("#aip-list").querySelectorAll("[name=key]")) {
    if (key.value) {
      const p = aiProviders.find(x => x.id === key.closest("fieldset").dataset.id);
      key.placeholder = `saved (${p?.key_hint || "hidden"}): paste a new one to replace it`;
    }
    key.value = "";
  }
  if (close) aipDialog.close();
  keysChanged();
}

// Dialogs waiting on a key see it at once.
async function keysChanged() {
  renderAiBanner();
  if (aiDialog.open) { renderAiProviderList(new Set(aiProviders.filter(p => p.ready && p.id !== "local" && !(aiTask === "modernize" && p.id === "cohere")).map(p => p.id))); showAiKeyState(); }
  if (abDialog.open && VOICES) {
    const engine = $("#ab-engine").value;
    await loadVoices();
    if ($("#ab-engine").value === engine) fillVoices();
  }
}
aipDialog.addEventListener("close", keysChanged);

$("#aip-form").addEventListener("submit", async e => {
  e.preventDefault();
  try { await saveAiProviders(true); } catch (err) {
    $("#aip-error").textContent = err.message;
    $("#aip-error").classList.remove("hidden");
  }
});
$("#aip-close").addEventListener("click", () => aipDialog.close());
$("#aip-cancel").addEventListener("click", () => aipDialog.close());

/* ---------------------------------------------------------------- audiobook details */

const dDialog = $("#details");
let dJob = null;
let dCover = null; // what Save does with the cover: null keeps it, a File replaces it, "remove" takes it out
let dPreview = "";

function showDetailsCover(src) {
  if (dPreview) URL.revokeObjectURL(dPreview);
  dPreview = src?.startsWith("blob:") ? src : "";
  $("#d-cover").classList.toggle("hidden", !src);
  $("#d-nocover").classList.toggle("hidden", !!src);
  $("#d-cover-remove").classList.toggle("hidden", !src);
  if (src) $("#d-cover").src = src;
}

function openDetails(job) {
  dJob = job;
  dCover = null;
  $("#d-title").value = job.title || "";
  $("#d-authors").value = job.authors || "";
  $("#d-error").classList.add("hidden");
  $("#d-cover-file").value = "";
  showDetailsCover(null);
  const img = new Image(); // the cover in the file, if it has one
  img.onload = () => { if (dJob === job && dCover === null) showDetailsCover(img.src); };
  img.src = `/api/jobs/${job.id}/cover?t=${Date.now()}`;
  dDialog.showModal();
}

$("#d-cover-file").addEventListener("change", e => {
  const file = e.target.files[0];
  if (!file) return;
  dCover = file;
  showDetailsCover(URL.createObjectURL(file));
});
$("#d-cover-remove").addEventListener("click", () => {
  dCover = "remove";
  $("#d-cover-file").value = "";
  showDetailsCover(null);
});
$("#d-close").addEventListener("click", () => dDialog.close());
$("#d-cancel").addEventListener("click", () => dDialog.close());
dDialog.addEventListener("close", () => showDetailsCover(null));
$("#d-form").addEventListener("submit", async e => {
  e.preventDefault();
  const data = new FormData();
  data.set("title", $("#d-title").value);
  data.set("authors", $("#d-authors").value);
  if (dCover instanceof File) data.set("cover", dCover);
  if (dCover === "remove") data.set("remove_cover", "true");
  $("#d-submit").disabled = true;
  try {
    await api(`/api/jobs/${dJob.id}/details`, { method: "POST", body: data });
    track("audiobook_details_changed", { cover: dCover instanceof File ? "new" : dCover || "kept" });
    dDialog.close();
    refreshJobs();
  } catch (err) {
    $("#d-error").textContent = err.message;
    $("#d-error").classList.remove("hidden");
  } finally {
    $("#d-submit").disabled = false;
  }
});

/* ---------------------------------------------------------------- review */

let current = null; // { id, draft, rows } for a PDF; { id, draft } for an EPUB

function show(section) {
  for (const id of ["home", "library", "review", "review-epub", "admin", "signin"]) $(`#${id}`).classList.toggle("hidden", section !== id);
  const tabs = $("#main-tabs");
  tabs.classList.toggle("hidden", !INFO.library || !["home", "library"].includes(section));
  for (const b of tabs.querySelectorAll("button")) {
    b.classList.toggle("active", b.dataset.view === section);
    b.setAttribute("aria-current", b.dataset.view === section ? "page" : "false");
  }
  const onLibrary = INFO.library && section === "library";
  for (const id of ["#lib-pills", "#lib-sync", "#lib-settings-open"]) $(id).classList.toggle("hidden", !onLibrary);
  $("#chips").classList.toggle("hidden", onLibrary);
  if (section === "library") refreshLibrary();
  window.scrollTo(0, 0);
}

async function openReview(jobId) {
  let draft;
  try { draft = await api(`/api/jobs/${jobId}/draft`); } catch (err) { alert(err.message); return; }
  if (draft.kind === "epub") openEpubReview(jobId, draft);
  else openPdfReview(jobId, draft);
}

/* ---- PDF: chapters -------------------------------------------------------------------------------------
   Each row of `current.rows` is one chapter of the draft with the user's edits:
   { ch, title, inToc, drop, merged (joined to the chapter above), splits: [{at, title}], selected } */

function openPdfReview(jobId, draft) {
  const edits = draft.edits || {};
  const byIndex = new Map((edits.chapters || []).map(c => [c.index, c]));
  current = {
    id: jobId,
    draft,
    rows: draft.chapters.map(ch => {
      const e = byIndex.get(ch.index) || {};
      return {
        ch,
        title: e.title ?? ch.title,
        inToc: e.in_toc ?? ch.in_toc,
        drop: !!e.drop,
        merged: !!e.merge,
        splits: e.splits || [],
        selected: false,
      };
    }),
  };

  $("#review-title").textContent = edits.title || draft.title;
  $("#review-title").dir = "auto";
  $("#m-title").value = edits.title || draft.title;
  // Saved edits keep the authors as typed (a string); the draft has them as a list.
  $("#m-authors").value = typeof edits.authors === "string" ? edits.authors : (edits.authors || draft.authors || []).join(", ");
  $("#m-language").value = edits.language || draft.language;
  $("#m-cover").checked = edits.cover ?? true;
  updatePdfCover(draft.has_cover, draft.new_cover);

  const s = draft.summary || {};
  $("#m-summary").textContent = [
    `${s.pages} pages`,
    s.scanned_pages ? `${s.scanned_pages} OCR'd (${s.ocr_lang})` : "born-digital text",
    s.ocr_fixes ? `${s.ocr_fixes} OCR letter fixes` : null,
    `prepared in ${fmtSeconds(s.seconds)}`,
  ].filter(Boolean).join(" · ");
  $("#m-warnings").replaceChildren(...(s.warnings || []).map(w => el("li", {}, w)));
  renderChapters();
  show("review");
}

function updatePdfCover(hasCover, isNew) {
  const img = $("#cover");
  img.classList.toggle("hidden", !hasCover);
  $("#m-nocover").classList.toggle("hidden", hasCover);
  if (hasCover) img.src = `/api/jobs/${current.id}/cover?t=${Date.now()}`;
  $("#m-cover-wrap").classList.toggle("hidden", !hasCover);
  $("#m-cover-undo").classList.toggle("hidden", !isNew);
}

$("#m-cover-file").addEventListener("change", async e => {
  const file = e.target.files[0];
  if (!file) return;
  const data = new FormData();
  data.set("file", file, file.name);
  try {
    await api(`/api/jobs/${current.id}/cover`, { method: "POST", body: data });
    $("#m-cover").checked = true;
    updatePdfCover(true, true);
  } catch (err) { alert(err.message); }
  e.target.value = "";
});

$("#m-cover-undo").addEventListener("click", async () => {
  await api(`/api/jobs/${current.id}/cover`, { method: "DELETE" });
  const draft = await api(`/api/jobs/${current.id}/draft`);
  updatePdfCover(draft.has_cover, false);
});

function groupOf(i) {
  // The rows merged into the chapter at index i (which itself is not merged into the one above).
  const rows = current.rows;
  const out = [];
  for (let j = i + 1; j < rows.length && rows[j].merged; j++) out.push(j);
  return out;
}

function renderChapters() {
  const rows = current.rows;
  const tbody = $("#chapters tbody");
  tbody.replaceChildren(...rows.map((r, i) => chapterRow(r, i)));
  const selected = rows.filter(r => r.selected).length;
  $("#merge-selected").disabled = selected < 2;
  $("#selection-note").textContent = selected ? `${selected} selected` : "Tick two or more chapters to merge them";
  $("#select-all").checked = selected > 0 && selected === rows.length;
  const toc = rows.reduce((n, r) => n + (r.drop || r.merged ? 0 : (r.inToc && r.title ? 1 : 0)) + r.splits.filter(s => s.title).length, 0);
  $("#build-note").textContent = `${toc} entries in the table of contents`;
}

function chapterRow(r, i) {
  const ch = r.ch;
  const front = !ch.title;
  const select = el("input", { type: "checkbox", checked: r.selected, "aria-label": "Select" });
  select.addEventListener("change", () => { r.selected = select.checked; renderChapters(); });
  // A chapter that others are merged into shows the pages and words of the whole group.
  const members = r.merged ? [ch] : [ch, ...groupOf(i).map(j => current.rows[j].ch)];
  const last = members[members.length - 1].last_page;
  const pages = ch.first_page === last ? `p. ${ch.first_page}` : `p. ${ch.first_page}–${last}`;
  const images = members.reduce((n, m) => n + m.images, 0);
  const words = members.reduce((n, m) => n + m.words, 0).toLocaleString() + (images ? ` · ${images} img` : "");
  const preview = el("button", { type: "button", class: "ghost", onclick: () => openPreview(i) }, "Preview");

  if (r.merged) {
    // Cut the group here: this chapter stands on its own again, together with any merged below it.
    const unmerge = el("button", { type: "button", class: "link", onclick: () => { r.merged = false; r.inToc = !!r.title; renderChapters(); } }, "Split off again");
    return el("tr", { class: `follower ${r.selected ? "selected" : ""}` },
      el("td", { class: "c" }, select),
      el("td", {}),
      el("td", {},
        el("div", { class: "merged-into" }, "↳ merged into the chapter above: ", el("bdi", {}, ch.title || ch.snippet.slice(0, 60) || "(untitled)"), " ", unmerge)),
      el("td", { class: "num" }, pages),
      el("td", { class: "num" }, words),
      el("td", {}),
      el("td", {}, preview),
    );
  }

  const inToc = el("input", { type: "checkbox", checked: r.inToc, "aria-label": "In table of contents" });
  inToc.addEventListener("change", () => { r.inToc = inToc.checked; renderChapters(); });
  const title = el("input", { class: "title", dir: "auto", value: r.title || "", placeholder: front ? "(untitled page)" : "" });
  title.addEventListener("input", () => {
    r.title = title.value;
    if (title.value.trim() && !r.inToc) { r.inToc = true; inToc.checked = true; }
    if (!title.value.trim()) { r.inToc = false; inToc.checked = false; }
    $("#build-note").textContent = "";
  });
  title.addEventListener("change", renderChapters);
  const drop = el("input", { type: "checkbox", checked: r.drop, "aria-label": "Remove" });
  drop.addEventListener("change", () => { r.drop = drop.checked; renderChapters(); });

  const badges = [];
  const group = groupOf(i);
  if (group.length) badges.push(el("span", { class: "group-badge" }, `${group.length + 1} chapters merged`));
  if (r.splits.length) {
    badges.push(el("button", { type: "button", class: "split-badge link", onclick: () => openPreview(i) },
      `+${r.splits.length} new chapter${r.splits.length > 1 ? "s" : ""} inside`));
  }
  return el("tr", { class: `${front ? "front" : ""} ${ch.level > 1 ? "sub" : ""} ${r.drop ? "dropped" : ""} ${r.selected ? "selected" : ""}` },
    el("td", { class: "c" }, select),
    el("td", { class: "c" }, inToc),
    el("td", {}, title, badges.length ? el("div", {}, badges) : null,
      ch.snippet ? el("div", { class: "snippet muted", dir: "auto" }, ch.snippet) : null),
    el("td", { class: "num" }, pages),
    el("td", { class: "num" }, words),
    el("td", { class: "c" }, drop),
    el("td", {}, preview),
  );
}

$("#select-all").addEventListener("change", e => {
  for (const r of current.rows) r.selected = e.target.checked;
  renderChapters();
});

$("#merge-selected").addEventListener("click", () => {
  // Merge the whole range from the first to the last selected chapter into the first one.
  const rows = current.rows;
  const picked = rows.map((r, i) => (r.selected ? i : -1)).filter(i => i >= 0);
  if (picked.length < 2) return;
  let lead = picked[0];
  while (lead > 0 && rows[lead].merged) lead--; // a selected follower merges with its existing group
  const last = picked[picked.length - 1];
  for (let j = lead + 1; j <= last; j++) { rows[j].merged = true; rows[j].drop = false; }
  for (const r of rows) r.selected = false;
  const leader = rows[lead];
  leader.drop = false;
  if (!leader.title) leader.title = rows.slice(lead, last + 1).map(r => r.title).find(Boolean) || "";
  leader.inToc = !!leader.title;
  renderChapters();
  // Put the cursor in the merged chapter's title so it can be renamed right away.
  const input = $("#chapters tbody").rows[lead].querySelector("input.title");
  if (input) { input.focus(); input.select(); }
});

function collectEdits() {
  return {
    title: $("#m-title").value.trim(),
    authors: $("#m-authors").value,
    language: $("#m-language").value.trim(),
    cover: $("#m-cover").checked,
    new_cover: !$("#m-cover-undo").classList.contains("hidden"),
    chapters: current.rows.map(r => ({
      index: r.ch.index,
      title: (r.title || "").trim() !== (r.ch.title || "") ? (r.title || "").trim() : null,
      in_toc: r.inToc,
      merge: r.merged,
      drop: r.drop,
      splits: r.splits.filter(s => s.at > 0),
    })),
  };
}

$("#back").addEventListener("click", () => { show("home"); refreshJobs(); });

$("#build").addEventListener("click", async () => {
  if (!current) return;
  $("#build").disabled = true;
  try {
    await api(`/api/jobs/${current.id}/build`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(collectEdits()),
    });
    track("book_built", { kind: "pdf", chapters: current.rows.filter(r => !r.drop).length });
    show("home");
    refreshJobs();
  } catch (err) {
    alert(err.message);
  } finally {
    $("#build").disabled = false;
  }
});

/* ---- PDF: chapter preview, with "start a new chapter here" ---------------------------------------------- */

let previewRow = null;

async function openPreview(i) {
  previewRow = current.rows[i];
  const ch = previewRow.ch;
  const dialog = $("#preview");
  $("#preview-title").textContent = previewRow.title || ch.title || `Pages ${ch.first_page}–${ch.last_page}`;
  $("#preview-title").dir = "auto";
  const body = $("#preview-body");
  body.replaceChildren(el("p", { class: "muted" }, "Loading…"));
  dialog.showModal();
  let data;
  try { data = await api(`/api/jobs/${current.id}/chapters/${ch.index}`); } catch (err) { body.replaceChildren(el("p", { class: "error" }, err.message)); return; }
  previewRow.blocks = data.blocks;
  body.dir = data.direction;
  renderPreview();
}

function renderPreview() {
  const r = previewRow;
  const ch = r.ch;
  const body = $("#preview-body");
  const splitAt = new Map(r.splits.map(s => [s.at, s]));
  let page = null;
  const nodes = [el("p", { class: "muted", style: "text-indent:0;font:13px system-ui,sans-serif" },
    "Hover a paragraph and click ✂ to start a new chapter there.")];
  for (const b of r.blocks) {
    if (b.kind !== "footnote" && b.page !== page) {
      page = b.page;
      nodes.push(el("span", { class: "page" }, `page ${page}`));
    }
    const split = splitAt.get(b.n);
    if (split) nodes.push(splitLine(split));
    let node;
    if (b.kind === "heading") node = el(b.n === 0 ? "h1" : "h3", { dir: "auto" }, b.text);
    else if (b.kind === "image") node = el("figure", {}, el("img", { src: `/api/jobs/${current.id}/chapters/${ch.index}/images/${b.n}`, alt: "" }));
    else if (b.kind === "footnote") node = el("p", { class: "note", dir: "auto" }, b.text);
    else if (b.kind === "caption") node = el("p", { class: "muted", dir: "auto" }, b.text);
    else node = el("p", { dir: "auto" }, b.text);
    if (b.n > 0 && !split) {
      node = el("div", { class: "block" }, node,
        el("button", { type: "button", class: "cut", title: "Start a new chapter here", onclick: () => addSplit(b) }, "✂"));
    }
    nodes.push(node);
  }
  if (nodes.length === 1) nodes.push(el("p", { class: "muted" }, "This section has no text."));
  body.replaceChildren(...nodes);
}

function splitLine(split) {
  const input = el("input", { value: split.title, dir: "auto", placeholder: "New chapter title" });
  input.addEventListener("input", () => { split.title = input.value; renderChapters(); });
  const remove = el("button", { type: "button", class: "ghost small", title: "Remove this split" }, "✕");
  remove.addEventListener("click", () => {
    previewRow.splits = previewRow.splits.filter(s => s !== split);
    renderPreview();
    renderChapters();
  });
  return el("div", { class: "split-line" }, el("span", {}, "✂ New chapter:"), input, remove);
}

function addSplit(block) {
  const guess = block.kind === "heading" ? block.text : "";
  previewRow.splits.push({ at: block.n, title: guess });
  previewRow.splits.sort((a, b) => a.at - b.at);
  renderPreview();
  renderChapters();
  const inputs = $("#preview-body").querySelectorAll(".split-line input");
  const added = [...inputs].find(inp => inp.value === guess && !inp.value) || inputs[inputs.length - 1];
  if (added) added.focus();
}

$("#preview-close").addEventListener("click", () => $("#preview").close());
$("#preview").addEventListener("click", e => { if (e.target === e.currentTarget) e.currentTarget.close(); });

/* ---- EPUB: enrichment ------------------------------------------------------------------------------- */

const EPUB_OPTIONS = [
  { key: "upgrade", label: "Upgrade to EPUB 3", help: "Adds a navigation document built from the old table of contents. Needed for most of the improvements below.",
    applies: s => !s.version.startsWith("3"), present: () => false },
  { key: "fix_language", label: "Language", help: "Sets a missing language, or corrects it when the text is plainly in another script.",
    applies: () => true, present: s => !!s.language && (!s.detected_language || s.language.split("-")[0] === s.detected_language) },
  { key: "direction", label: "Right-to-left settings and language tags", help: "Right-to-left page turning and Kindle's writing mode for Hebrew and Arabic; language and direction on chapter files that lack them.",
    applies: () => true, present: s => s.rtl_ok },
  { key: "contents_page", label: "Contents page", help: "A page listing the chapters, placed before the text, built from the book's navigation.",
    applies: s => s.toc_entries >= 2, present: s => s.has_contents_page },
  { key: "landmarks", label: "Navigation landmarks", help: "Lets readers jump to the contents and the start of the text.",
    applies: () => true, present: s => s.has_landmarks },
  { key: "accessibility", label: "Accessibility metadata", help: "Describes the book for stores and assistive technology.",
    applies: () => true, present: s => s.has_accessibility },
  { key: "cover", label: "Mark the cover image", help: "So Kindle and other readers show the cover in the library.",
    applies: s => s.has_cover, present: s => s.cover_marked },
  { key: "ocr_fixes", label: "Fix OCR letter mix-ups", help: "Hebrew: corrects non-words caused by ד/ר, ה/ח and ב/כ confusions in books that were OCR'd. Changes the text; off unless you choose it.",
    applies: s => ["he", "yi"].includes(((s.language || s.detected_language || "").split("-")[0])), present: () => false, optional: true },
];

function openEpubReview(jobId, draft) {
  current = { id: jobId, draft };
  const s = draft.summary;
  const e = draft.edits || {};
  $("#e-head").textContent = e.title || s.title || "Enrich EPUB";
  $("#e-title").value = e.title ?? s.title;
  $("#e-authors").value = typeof e.authors === "string" ? e.authors : (e.authors || s.authors || []).join(", ");
  $("#e-language").value = e.language ?? (s.language || s.detected_language || "");
  updateEpubCover(draft.has_cover, draft.new_cover);

  const before = s.validation_before;
  $("#e-summary").textContent = [
    `EPUB ${s.version}`,
    `${s.chapters} chapter files`,
    `${s.toc_entries} contents entries`,
    `${s.words.toLocaleString()} words`,
    s.language ? `language ${s.language}` : "no language set",
    before ? (before.ok ? "EPUBCheck: valid" : `EPUBCheck: ${before.count} errors in the original`) : null,
  ].filter(Boolean).join(" · ");

  const list = $("#e-options");
  list.replaceChildren(...EPUB_OPTIONS.filter(o => o.applies(s)).map(o => {
    const present = o.present(s);
    const checked = e[o.key] ?? (o.optional ? false : !present);
    const box = el("input", { type: "checkbox", checked, "data-key": o.key, id: `opt-${o.key}` });
    const state = o.optional ? el("span", { class: "state optional" }, "optional")
      : el("span", { class: `state ${present ? "present" : "missing"}` }, present ? "already fine" : "missing");
    return el("div", { class: "option" }, box,
      el("label", { class: "label", for: `opt-${o.key}` }, o.label), state,
      el("div", { class: "help" }, o.help));
  }));
  const errors = before && !before.ok ? before.errors : [];
  $("#e-validation").replaceChildren(...errors.slice(0, 8).map(x => fixedByEnrichment(x)
    ? el("li", { class: "will-fix" }, "In the original, fixed when you enrich: ", x)
    : el("li", {}, "In the original (not fixed automatically): ", x)),
    ...(errors.length > 8 ? [el("li", { class: "muted" }, `…and ${errors.length - 8} more`)] : []));
  $("#e-note").textContent = `${s.suggestions.length} suggestions`;
  show("review-epub");
}

/* EPUBCheck errors that enrichment always repairs (enrich.py: _repair, and the HTML 4 fixes of the EPUB 3 upgrade). */
function fixedByEnrichment(error) {
  return /attribute "(link|vlink|alink|text|bgcolor|background)" not allowed/.test(error)
    || (/value of attribute "id" is invalid/.test(error) && /\.ncx:\d+\)\s*$/.test(error))
    || (/attribute "summary" not allowed/.test(error) && $("#opt-upgrade")?.checked !== false)
    || (/http-equiv/i.test(error) && $("#opt-upgrade")?.checked !== false);
}

function updateEpubCover(hasCover, isNew) {
  const img = $("#e-cover");
  img.classList.toggle("hidden", !hasCover);
  $("#e-nocover").classList.toggle("hidden", hasCover);
  if (hasCover) img.src = `/api/jobs/${current.id}/cover?t=${Date.now()}`;
  $("#e-cover-undo").classList.toggle("hidden", !isNew);
}

$("#e-cover-file").addEventListener("change", async e => {
  const file = e.target.files[0];
  if (!file) return;
  const data = new FormData();
  data.set("file", file, file.name);
  try {
    await api(`/api/jobs/${current.id}/cover`, { method: "POST", body: data });
    updateEpubCover(true, true);
  } catch (err) { alert(err.message); }
  e.target.value = "";
});

$("#e-cover-undo").addEventListener("click", async () => {
  await api(`/api/jobs/${current.id}/cover`, { method: "DELETE" });
  const draft = await api(`/api/jobs/${current.id}/draft`);
  updateEpubCover(draft.has_cover, false);
});

$("#back-epub").addEventListener("click", () => { show("home"); refreshJobs(); });

$("#e-build").addEventListener("click", async () => {
  if (!current) return;
  const edits = {
    title: $("#e-title").value.trim(),
    authors: $("#e-authors").value,
    language: $("#e-language").value.trim(),
    new_cover: !$("#e-cover-undo").classList.contains("hidden"),
  };
  for (const box of $("#e-options").querySelectorAll("input[type=checkbox]")) edits[box.dataset.key] = box.checked;
  $("#e-build").disabled = true;
  try {
    await api(`/api/jobs/${current.id}/build`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(edits) });
    track("book_enriched", { new_cover: edits.new_cover });
    show("home");
    refreshJobs();
  } catch (err) {
    alert(err.message);
  } finally {
    $("#e-build").disabled = false;
  }
});

/* ---------------------------------------------------------------- admin dashboard (server mode) */

const fmtNum = n => (n >= 10000 ? `${(n / 1000).toFixed(n >= 100000 ? 0 : 1)}K` : Number(n).toLocaleString());
const fmtBytes = n => (n >= 1073741824 ? `${(n / 1073741824).toFixed(1)} GB` : n >= 1048576 ? `${(n / 1048576).toFixed(1)} MB` : `${Math.round(n / 1024)} KB`);
const fmtTime = ts => new Date(ts * 1000).toLocaleString([], { dateStyle: "short", timeStyle: "short" });
let countryNames = null;
try { countryNames = new Intl.DisplayNames([navigator.language || "en"], { type: "region" }); } catch { /* old browser */ }
const countryName = cc => (cc && cc !== "unknown" && /^[A-Z]{2}$/.test(cc) ? countryNames?.of(cc) || cc : cc === "TOR" ? "Tor network" : "Unknown");
const browserOf = ua => {
  const m = /(Edg|OPR|Chrome|Firefox|Safari)\/[\d.]+/.exec(ua || "");
  const os = /(Windows|Android|iPhone|iPad|Mac OS X|Linux)/.exec(ua || "");
  const name = m ? { Edg: "Edge", OPR: "Opera" }[m[1]] || m[1] : "Other";
  return `${name}${os ? ` · ${os[1].replace("Mac OS X", "macOS")}` : ""}`;
};

let adminTab = "overview";
let auditBefore = null;

async function openAdmin() {
  show("admin");
  await showAdminTab(adminTab);
}

$("#back-admin").addEventListener("click", () => { show("home"); refreshJobs(); });
for (const button of $("#a-tabs").querySelectorAll("button")) {
  button.addEventListener("click", () => showAdminTab(button.dataset.tab));
}

async function showAdminTab(tab) {
  adminTab = tab;
  for (const button of $("#a-tabs").querySelectorAll("button")) {
    const active = button.dataset.tab === tab;
    button.classList.toggle("active", active);
    button.setAttribute("aria-selected", String(active));
  }
  for (const name of ["overview", "users", "signins", "audit", "jobs"]) $(`#a-${name}`).classList.toggle("hidden", name !== tab);
  try {
    if (tab === "overview") await loadOverview();
    else if (tab === "users") await loadUsers();
    else if (tab === "signins") await loadSignins();
    else if (tab === "audit") { auditBefore = null; await loadAudit(false); }
    else if (tab === "jobs") await loadAdminJobs();
  } catch (err) {
    alert(err.message);
  }
}

/* ---- overview: stat tiles, three single-series column charts, countries ---- */

function tile(label, value, note = "", hero = false) {
  return el("div", { class: `tile ${hero ? "hero" : ""}` },
    el("div", { class: "label" }, label), el("div", { class: "value" }, value), note ? el("div", { class: "note" }, note) : null);
}

async function loadOverview() {
  const data = await api("/api/admin/overview");
  const s = data.stats;
  $("#a-tz").textContent = `Days in ${data.timezone}`;
  $("#a-tiles").replaceChildren(
    tile("Active users today", fmtNum(s.users_active_today), `${fmtNum(s.users_total)} users in total`, true),
    tile("Sign-ins today", fmtNum(s.signins_today), s.failed_signins_today ? `${s.failed_signins_today} failed` : ""),
    tile("New users today", fmtNum(s.users_new_today)),
    tile("Books today", fmtNum(s.books_today), `${fmtNum(s.books_total)} in total`),
    tile("Pages today", fmtNum(s.pages_today), `${fmtNum(s.pages_total)} converted in total`),
    tile("Failed today", fmtNum(s.failed_today)),
    tile("Queue", fmtNum(s.queued), `${s.running} converting now`),
    tile("Storage", fmtBytes(s.storage_bytes)),
    tile("Blocked requests today", fmtNum(s.blocked_requests_today), `${s.users_blocked} blocked users`),
    ...data.voice_workers.slice(0, 2).map(w => tile(`Voice worker ${w.name}`,
      Date.now() / 1000 - w.last_seen < 120 ? "Online" : "Offline", `${w.engines.join(", ") || "no engines"} · last seen ${fmtTime(w.last_seen)}`)),
  );
  const charts = $("#a-charts");
  charts.replaceChildren(
    columnChart("Active users per day", data.days.map(d => ({ label: d.date, value: d.active_users }))),
    columnChart("Books per day", data.days.map(d => ({ label: d.date, value: d.books }))),
    columnChart("Pages converted per day", data.days.map(d => ({ label: d.date, value: d.pages }))),
  );
  const max = Math.max(1, ...data.countries.map(c => c[1]));
  $("#a-countries tbody").replaceChildren(...(data.countries.length ? data.countries.map(([cc, n]) => el("tr", {},
    el("td", {}, countryName(cc)),
    el("td", { class: "num" }, fmtNum(n)),
    el("td", {}, el("div", { class: "inline-bar", style: `width:${(100 * n) / max}%` })),
  )) : [el("tr", {}, el("td", { colspan: "3", class: "muted" }, "No sign-ins yet."))]));
}

const tip = $("#tooltip");
function showTip(target, value, label) {
  tip.replaceChildren(el("strong", {}, value), el("span", { class: "muted" }, label));
  tip.classList.remove("hidden");
  const r = target.getBoundingClientRect();
  const w = tip.offsetWidth;
  tip.style.left = `${Math.min(Math.max(8, r.left + r.width / 2 - w / 2), window.innerWidth - w - 8)}px`;
  tip.style.top = `${Math.max(8, r.top - tip.offsetHeight - 8)}px`;
}
const hideTip = () => tip.classList.add("hidden");

function niceMax(v) {
  if (v <= 4) return 4;
  const p = 10 ** Math.floor(Math.log10(v));
  for (const m of [1, 2, 2.5, 5, 10]) if (m * p >= v) return m * p;
  return 10 * p;
}

// A single-series column chart (no legend: the title names it): <=24px bars with 4px rounded tops on one
// baseline, a 2px surface gap between neighbours, hairline grid, hover/focus tooltips, and a table view.
function columnChart(title, points) {
  const NS = "http://www.w3.org/2000/svg";
  const svgEl = (tag, attrs = {}) => {
    const n = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
    return n;
  };
  const total = points.reduce((a, p) => a + p.value, 0);
  const card = el("div", { class: "card viz" });
  const tableBtn = el("button", { type: "button", class: "ghost toggle" }, "Show table");
  card.append(el("div", { class: "chart-head" }, el("h3", {}, title), el("span", { class: "total" }, `${fmtNum(total)} in 30 days`)));
  const svg = svgEl("svg", { role: "img", "aria-label": `${title}: ${fmtNum(total)} in the last 30 days` });
  card.append(svg, tableBtn);
  const table = el("table", { class: "data hidden" },
    el("thead", {}, el("tr", {}, el("th", {}, "Date"), el("th", {}, "Value"))),
    el("tbody", {}, points.slice().reverse().map(p => el("tr", {}, el("td", {}, p.label), el("td", { class: "num" }, fmtNum(p.value))))));
  card.append(table);
  tableBtn.addEventListener("click", () => {
    table.classList.toggle("hidden");
    tableBtn.textContent = table.classList.contains("hidden") ? "Show table" : "Hide table";
  });

  const draw = () => {
    const W = Math.max(svg.clientWidth || 300, 200), H = 160, left = 30, right = 4, top = 8, bottom = 20;
    const plotW = W - left - right, plotH = H - top - bottom;
    const max = niceMax(Math.max(...points.map(p => p.value)));
    svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
    svg.replaceChildren();
    for (const t of [0, max / 2, max]) {
      const y = top + plotH - (t / max) * plotH;
      svg.append(svgEl("line", { class: t ? "gridline" : "baseline", x1: left, x2: W - right, y1: y, y2: y }));
      const label = svgEl("text", { class: "tick", x: left - 6, y: y + 4, "text-anchor": "end" });
      label.textContent = fmtNum(t);
      svg.append(label);
    }
    const band = plotW / points.length;
    const bw = Math.max(2, Math.min(24, band - 2));
    points.forEach((p, i) => {
      const x = left + i * band + (band - bw) / 2;
      const h = (p.value / max) * plotH;
      const base = top + plotH;
      if (h > 0) {
        const r = Math.min(4, bw / 2, h);
        const d = `M${x},${base} V${base - h + r} Q${x},${base - h} ${x + r},${base - h} H${x + bw - r} Q${x + bw},${base - h} ${x + bw},${base - h + r} V${base} Z`;
        svg.append(svgEl("path", { class: "bar", d }));
      }
      const hit = svgEl("rect", { class: "hit", x: left + i * band, y: top, width: band, height: plotH, tabindex: "0",
        "aria-label": `${p.label}: ${fmtNum(p.value)}` });
      const show = () => showTip(hit, fmtNum(p.value), new Date(`${p.label}T12:00:00`).toLocaleDateString([], { day: "numeric", month: "short" }));
      hit.addEventListener("pointerenter", show);
      hit.addEventListener("focus", show);
      hit.addEventListener("pointerleave", hideTip);
      hit.addEventListener("blur", hideTip);
      svg.append(hit, svgEl("rect", { class: "bar-hover", x, y: base - Math.max(h, 1), width: bw, height: Math.max(h, 1), rx: 2 }));
      const last = points.length - 1;
      if (i === 0 || i === last || ((last - i) % 7 === 0 && i >= 6)) { // weekly, counted back from today
        const label = svgEl("text", { class: "tick", x: x + bw / 2, y: H - 4, "text-anchor": i === 0 ? "start" : i === points.length - 1 ? "end" : "middle" });
        label.textContent = new Date(`${p.label}T12:00:00`).toLocaleDateString([], { day: "numeric", month: "short" });
        svg.append(label);
      }
    });
  };
  requestAnimationFrame(draw);
  new ResizeObserver(() => draw()).observe(svg);
  return card;
}

/* ---- users ---- */

let userSearchTimer = null;
$("#a-user-search").addEventListener("input", () => { clearTimeout(userSearchTimer); userSearchTimer = setTimeout(loadUsers, 250); });

async function loadUsers() {
  const users = await api(`/api/admin/users?q=${encodeURIComponent($("#a-user-search").value.trim())}`);
  $("#a-users-table tbody").replaceChildren(...users.map(u => {
    const grant = el("input", { type: "number", min: "1", value: "100", "aria-label": "Pages to grant" });
    const blocked = u.status === "blocked";
    return el("tr", {},
      el("td", {}, el("div", { class: "user-cell" },
        u.picture ? el("img", { src: u.picture, alt: "", referrerpolicy: "no-referrer" }) : null,
        el("div", {}, el("div", {}, el("bdi", {}, u.name || "-"), " ",
          u.role === "admin" ? el("span", { class: "pill admin" }, "admin") : u.role === "guest" ? el("span", { class: "pill" }, "guest") : null),
          el("div", { class: "email" }, u.email || (u.role === "guest" ? `no account · ${u.last_ip}` : ""))))),
      el("td", {}, countryName(u.last_country || "unknown")),
      el("td", { class: "num" }, u.last_login ? fmtTime(u.last_login) : "-"),
      el("td", { class: "num" }, fmtNum(u.books)),
      el("td", { class: "num" }, fmtNum(u.pages_month)),
      el("td", { class: "num", title: u.balance.unlimited ? "Admins have no page limit" : `${u.balance.free_left} free + ${u.balance.paid} paid` },
        u.balance.unlimited ? "Unlimited" : fmtNum(u.balance.available)),
      el("td", { class: "num" }, fmtBytes(u.storage)),
      el("td", {}, el("span", { class: `pill ${blocked ? "blocked" : "ok"}` }, blocked ? "blocked" : "active")),
      el("td", {}, el("div", { class: "row-actions" },
        grant,
        el("button", { type: "button", onclick: () => userAction(u, "grant", { pages: Number(grant.value) }) }, "Grant pages"),
        u.id === ME?.id ? null : el("button", { type: "button", class: blocked ? "" : "danger",
          onclick: () => (blocked || confirm(`Block ${u.email}? They will be signed out at once.`)) && userAction(u, blocked ? "unblock" : "block") },
        blocked ? "Unblock" : "Block"))),
    );
  }));
}

async function userAction(user, action, body = null) {
  try {
    await api(`/api/admin/users/${user.id}/${action}`, body
      ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }
      : { method: "POST" });
    await loadUsers();
  } catch (err) { alert(err.message); }
}

/* ---- sign-ins, audit, jobs ---- */

async function loadSignins() {
  const rows = await api("/api/admin/signins");
  $("#a-signins-table tbody").replaceChildren(...rows.map(r => el("tr", {},
    el("td", { class: "num" }, fmtTime(r.ts)),
    el("td", {}, r.email || "-"),
    el("td", { class: "num" }, r.ip || "-"),
    el("td", {}, countryName(r.country || "unknown")),
    el("td", { title: r.user_agent }, browserOf(r.user_agent)),
    el("td", {}, el("span", { class: `pill ${r.outcome}` }, r.outcome === "ok" ? "signed in" : r.details?.reason || r.outcome)),
  )));
}

$("#a-audit-action").addEventListener("change", () => { auditBefore = null; loadAudit(false); });
$("#a-audit-outcome").addEventListener("change", () => { auditBefore = null; loadAudit(false); });
$("#a-audit-more").addEventListener("click", () => loadAudit(true));
$("#a-verify").addEventListener("click", async () => {
  const out = $("#a-verify-result");
  out.textContent = "Checking…";
  try {
    const r = await api("/api/admin/audit/verify");
    out.textContent = r.intact ? `✓ Intact: all ${fmtNum(r.entries)} entries verified` : "✗ The audit log was altered!";
  } catch (err) { out.textContent = err.message; }
});

async function loadAudit(more) {
  const q = new URLSearchParams({ action: $("#a-audit-action").value, outcome: $("#a-audit-outcome").value });
  if (more && auditBefore) q.set("before", auditBefore);
  const rows = await api(`/api/admin/audit?${q}`);
  if (rows.length) auditBefore = rows[rows.length - 1].id;
  const tbody = $("#a-audit-table tbody");
  const trs = rows.map(r => el("tr", {},
    el("td", { class: "num" }, fmtTime(r.ts)),
    el("td", {}, r.action),
    el("td", {}, el("span", { class: `pill ${r.outcome}` }, r.outcome)),
    el("td", {}, r.email || "-"),
    el("td", { class: "num" }, `${r.ip || "-"} ${r.country && r.country !== "unknown" ? r.country : ""}`.trim()),
    el("td", { class: "details" }, r.target || ""),
    el("td", { class: "details" }, Object.keys(r.details || {}).length ? JSON.stringify(r.details) : ""),
  ));
  if (more) tbody.append(...trs); else tbody.replaceChildren(...trs);
  $("#a-audit-more").classList.toggle("hidden", rows.length < 200);
}

async function loadAdminJobs() {
  const rows = await api("/api/admin/jobs");
  $("#a-jobs-table tbody").replaceChildren(...rows.map(j => el("tr", {},
    el("td", { class: "num" }, fmtTime(j.created)),
    el("td", {}, j.email || "-"),
    el("td", {}, j.kind.toUpperCase()),
    el("td", {}, el("span", { class: `pill ${j.status === "failed" ? "failed" : j.status === "done" ? "ok" : ""}` }, STATUS[j.status] || j.status)),
    el("td", { class: "num" }, j.pages ? fmtNum(j.pages) : "-"),
    el("td", { class: "num" }, j.size ? fmtBytes(j.size) : "-"),
    el("td", { class: "details" }, j.worker || ""),
    el("td", { class: "details" }, j.error || ""),
  )));
}

/* ---------------------------------------------------------------- the book library (local app)
   Every EPUB in the Google Drive folder, kept in step with the Kindle by the server (shelf.py). */

let LIB = null;          // the last /api/library answer
let libTimer = null;

for (const b of $("#main-tabs").querySelectorAll("button")) {
  b.addEventListener("click", () => {
    history.replaceState(null, "", b.dataset.view === "library" ? "#library" : "#conversions");
    show(b.dataset.view);
  });
}

const fmtAgo = ts => {
  if (!ts) return "";
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  return fmtTime(ts);
};

async function refreshLibrary() {
  clearTimeout(libTimer);
  if (!INFO.library) return;
  try {
    LIB = await api("/api/library");
    renderLibraryStatus();
    renderLibrary();
    $("#lib-error").classList.add("hidden");
  } catch (err) {
    $("#lib-error").textContent = `Cannot load the library: ${err.message}`;
    $("#lib-error").classList.remove("hidden");
  }
  if (!$("#library").classList.contains("hidden")) libTimer = setTimeout(refreshLibrary, LIB?.sync.running ? 1500 : 10000);
}

const ICON = {
  check: '<path d="m5 12 5 5L20 7"/>',
  kindle: '<rect x="5" y="2" width="14" height="20" rx="2"/><path d="M9 18h6"/>',
  cloud: '<path d="M17.5 19a4.5 4.5 0 1 0-1.4-8.8A6 6 0 0 0 4.5 12.5 3.5 3.5 0 0 0 6 19Z"/>',
  doc: '<path d="M14 3H6a1 1 0 0 0-1 1v16a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1V8Z"/><path d="M14 3v5h5"/>',
  clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
  alert: '<path d="M12 9v4M12 17h.01"/><path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0Z"/>',
  headphones: '<path d="M3 18v-6a9 9 0 0 1 18 0v6"/><path d="M21 19a2 2 0 0 1-2 2h-1v-6h3ZM3 19a2 2 0 0 0 2 2h1v-6H3Z"/>',
};
function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("class", "icon");
  svg.setAttribute("aria-hidden", "true");
  svg.innerHTML = ICON[name] || "";
  return svg;
}

const LANGS = { he: "Hebrew", en: "English", ar: "Arabic", fr: "French", de: "German", es: "Spanish", ru: "Russian", it: "Italian" };
const langOf = b => (b.language || "").toLowerCase().split("-")[0];
let libFilter = "";

function renderLibraryStatus() {
  const { drive, kindle, sync, last, books } = LIB;
  const pills = [];
  if (kindle.configured) {
    const on = kindle.online === true;
    pills.push(el("span", { class: `chip ${on ? "ok" : ""}`, title: kindle.seen ? `Last seen ${fmtAgo(kindle.seen)}` : "" },
      el("span", { class: "dot" }), on ? "Kindle connected" : "Kindle asleep"));
  }
  if (drive.connected) pills.push(el("span", { class: "chip", title: drive.account }, icon("cloud"), drive.folder));
  $("#lib-pills").replaceChildren(...pills);

  const onKindle = books.filter(b => b.on_kindle).length;
  const parts = [`${books.length} ${books.length === 1 ? "book" : "books"}`];
  if (kindle.configured && books.length) parts.push(onKindle === books.length ? `all ${onKindle} on your Kindle` : `${onKindle} on your Kindle`);
  if (sync.running) parts.push("syncing now…");
  else if (last) {
    const words = { ok: "synced", partial: "synced with problems", blocked: "sync waiting for you", failed: "last sync failed" };
    parts.push(`${words[last.outcome] || last.outcome} ${fmtAgo(last.finished)}`);
  }
  const log = (last?.log || []).filter(l => !/^The Kindle is not reachable/.test(l));
  $("#lib-summary").replaceChildren(el("span", {}, drive.connected ? parts.join(" · ") : "Your books in Google Drive, on your Kindle"),
    log.length && !sync.running ? el("details", { class: "lib-log" }, el("summary", {}, `${log.length} ${log.length === 1 ? "change" : "changes"}`),
      el("ul", {}, log.slice(-30).map(l => el("li", { dir: "auto" }, l)))) : "");

  const connect = $("#lib-connect");
  connect.classList.toggle("hidden", drive.connected && kindle.configured);
  if (!drive.configured) {
    connect.replaceChildren(icon("alert"), el("span", {}, "Google Drive is not set up: data/drive-client.json is missing."));
  } else if (!drive.connected) {
    connect.replaceChildren(icon("cloud"), el("span", {}, el("strong", {}, "Connect Google Drive"), " to keep your library in the Kindle Books folder."),
      el("span", { class: "spacer" }), el("a", { class: "btn primary", href: "/api/drive/connect" }, "Connect Google Drive"));
  } else if (!kindle.configured) {
    connect.replaceChildren(icon("kindle"), el("span", {}, "Add your Kindle's address in Settings to sync it."));
  }

  const syncButton = $("#lib-sync");
  syncButton.disabled = !drive.connected || sync.running;
  syncButton.classList.toggle("spinning", !!sync.running);
  $("#lib-add-label").classList.toggle("disabled", !drive.connected);
  $("#lib-add").disabled = !drive.connected;

  const progress = $("#lib-progress");
  progress.classList.toggle("hidden", !sync.running);
  if (sync.running) {
    const pct = sync.total ? Math.round((100 * sync.done) / sync.total) : 0;
    progress.querySelector(".progress").classList.toggle("indeterminate", !sync.total);
    progress.querySelector(".progress > div").style.width = sync.total ? `${pct}%` : "";
    $("#lib-progress-label").textContent = `${sync.message || "Syncing"}${sync.total ? ` · ${sync.done} of ${sync.total}` : ""}`;
  }
  const blocked = $("#lib-blocked");
  blocked.classList.toggle("hidden", !sync.blocked?.length || sync.running);
  if (sync.blocked?.length && !sync.running) {
    blocked.replaceChildren(icon("alert"), el("div", { class: "notice-body" },
      el("p", {}, el("strong", {}, `${sync.blocked.length} books are gone from Google Drive or the Kindle. `),
        "That is more than usual, so nothing was deleted yet. If you deleted them, confirm and they will be deleted everywhere."),
      el("ul", {}, sync.blocked.slice(0, 20).map(t => el("li", { dir: "auto" }, t))),
      el("button", { type: "button", class: "danger", onclick: () => startSync(true) }, "Delete them everywhere")));
  }
}

function libraryBooks() {
  const q = $("#lib-search").value.trim().toLowerCase();
  let books = LIB.books.filter(b => !q || `${b.title} ${b.authors} ${b.name}`.toLowerCase().includes(q));
  if (libFilter === "kindle") books = books.filter(b => b.on_kindle);
  else if (libFilter === "not-kindle") books = books.filter(b => !b.on_kindle);
  else if (libFilter === "reading") books = books.filter(b => b.progress > 0);
  else if (libFilter.startsWith("lang:")) books = books.filter(b => langOf(b) === libFilter.slice(5));
  const sort = $("#lib-sort").value;
  const collator = new Intl.Collator(undefined, { sensitivity: "base", numeric: true });
  if (sort === "title") books.sort((a, b) => collator.compare(a.title, b.title));
  if (sort === "authors") books.sort((a, b) => collator.compare(a.authors || "~", b.authors || "~") || collator.compare(a.title, b.title));
  if (sort === "progress") books.sort((a, b) => (b.progress || 0) - (a.progress || 0));
  return books;
}

function coverOf(book, big = false) {
  const fallback = () => el("div", { class: `cover-fallback ${big ? "big" : ""}`, style: `--hue:${hueOf(book.title)}` },
    el("span", { dir: "auto" }, book.title), book.authors ? el("small", { dir: "auto" }, book.authors) : null);
  if (!book.cover) return fallback();
  const img = el("img", { class: `shelf-cover ${big ? "big" : ""}`, alt: big ? `Cover of ${book.title}` : "", loading: "lazy",
    src: `/api/library/books/${book.id}/cover?v=${book.updated}` });
  img.addEventListener("error", () => img.replaceWith(fallback()));
  return img;
}

function hueOf(text) {
  let h = 0;
  for (const ch of text || "") h = (h * 31 + ch.codePointAt(0)) % 360;
  return h;
}

const pctOf = b => `${Math.max(1, Math.round((b.progress || 0) * 100))}%`;

function bookTile(book) {
  const mark = book.on_kindle ? el("span", { class: "mark", title: "On your Kindle" }, icon("kindle"), "Kindle")
    : book.want_kindle ? el("span", { class: "mark waiting", title: "Copied to the Kindle at the next sync" }, icon("clock"), "Soon") : null;
  const progress = book.progress > 0 ? el("span", { class: "read", title: `${pctOf(book)} read` }, el("span", { style: `width:${pctOf(book)}` })) : null;
  return el("button", { type: "button", class: "tile", onclick: () => openBook(book), "aria-label": `${book.title}${book.authors ? `, ${book.authors}` : ""}` },
    el("span", { class: "tile-cover" }, coverOf(book), mark, progress),
    el("span", { class: "tile-text" },
      el("span", { class: "tile-title", dir: "auto" }, book.title),
      el("span", { class: "tile-author", dir: "auto" }, book.authors || " ")));
}

function readingCard(book) {
  return el("button", { type: "button", class: "reading-card", onclick: () => openBook(book) },
    el("span", { class: "reading-cover" }, coverOf(book)),
    el("span", { class: "reading-text" },
      el("span", { class: "reading-title", dir: "auto" }, book.title),
      el("span", { class: "reading-author", dir: "auto" }, book.authors || ""),
      el("span", { class: "reading-progress" },
        el("span", { class: "reading-bar" }, el("span", { style: `width:${pctOf(book)}` })),
        el("span", { class: "reading-pct" }, pctOf(book)))));
}

function renderChips() {
  const books = LIB.books;
  const langs = {};
  for (const b of books) if (langOf(b)) langs[langOf(b)] = (langs[langOf(b)] || 0) + 1;
  const langOptions = Object.keys(langs).length > 1
    ? Object.entries(langs).sort((a, b) => b[1] - a[1]).map(([code, n]) => [`lang:${code}`, LANGS[code] || code.toUpperCase(), n])
    : [];
  const options = [
    ["", "All", books.length],
    ["kindle", "On Kindle", books.filter(b => b.on_kindle).length],
    ["not-kindle", "Not on Kindle", books.filter(b => !b.on_kindle).length],
    ["reading", "Reading", books.filter(b => b.progress > 0).length],
    ...langOptions,
  ].filter(([key, , n]) => key === "" || n > 0);
  if (!options.some(([key]) => key === libFilter)) libFilter = "";
  $("#lib-chips").replaceChildren(...options.map(([key, label, n]) =>
    el("button", { type: "button", class: `filter-chip ${key === libFilter ? "active" : ""}`, "aria-pressed": key === libFilter ? "true" : "false",
      onclick: () => { libFilter = key; renderLibrary(); } }, `${label} · ${n}`)));
}

function renderLibrary() {
  const reading = LIB.books.filter(b => b.progress > 0 && b.progress < 0.995).sort((a, b) => b.updated - a.updated).slice(0, 4);
  $("#lib-continue").classList.toggle("hidden", !reading.length || !!$("#lib-search").value.trim());
  $("#lib-reading").replaceChildren(...reading.map(readingCard));
  renderChips();
  const books = libraryBooks();
  $("#lib-grid").replaceChildren(...books.map(bookTile));
  const empty = $("#lib-empty");
  empty.classList.toggle("hidden", books.length > 0);
  empty.textContent = LIB.books.length ? "No books match." : LIB.drive.connected ? "The library is empty. Sync, or add books." : "Connect Google Drive to see your library.";
  if (openBookId) {
    const book = LIB.books.find(b => b.id === openBookId);
    if (book) fillBook(book); else bookDialog.close();
  }
}

for (const id of ["#lib-search", "#lib-sort"]) $(id).addEventListener("input", () => LIB && renderLibrary());

async function startSync(allowDeletes = false) {
  try {
    const status = await api("/api/library/sync", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ allow_deletes: allowDeletes }) });
    Object.assign(LIB, status);
    renderLibraryStatus();
  } catch (err) { alert(err.message); }
  setTimeout(refreshLibrary, 500);
}
$("#lib-sync").addEventListener("click", () => startSync(false));

$("#lib-add").addEventListener("change", async e => {
  const files = [...e.target.files];
  e.target.value = "";
  const label = $("#lib-progress-label");
  $("#lib-progress").classList.remove("hidden");
  for (const [i, file] of files.entries()) {
    label.textContent = `Adding ${file.name} (${i + 1}/${files.length})`;
    const data = new FormData();
    data.set("file", file);
    try { await api("/api/library/books", { method: "POST", body: data }); }
    catch (err) { alert(`${file.name}: ${err.message}`); }
  }
  refreshLibrary();
});

async function addJobToLibrary(job, button) {
  button.disabled = true;
  button.textContent = "Adding…";
  try {
    await api(`/api/jobs/${job.id}/library`, { method: "POST" });
    button.textContent = "In the library ✓";
  } catch (err) {
    alert(err.message);
    button.disabled = false;
    button.textContent = "Add to library";
  }
}

/* ---- one book ---- */

const bookDialog = $("#book");
let openBookId = null;

function openBook(book) {
  openBookId = book.id;
  $("#bk-error").classList.add("hidden");
  fillBook(book);
  bookDialog.showModal();
}

function fillBook(book) {
  $("#bk-title").textContent = book.title;
  $("#bk-authors").textContent = book.authors || "";
  $("#bk-cover-box").replaceChildren(coverOf(book, true));
  const where = $("#bk-where");
  where.replaceChildren(
    el("span", { class: `place ${book.in_drive ? "yes" : ""}` }, icon(book.in_drive ? "check" : "clock"), book.in_drive ? "In Google Drive" : "Not in Google Drive yet"),
    el("span", { class: `place ${book.on_kindle ? "yes" : ""}` }, icon(book.on_kindle ? "check" : book.want_kindle ? "clock" : "kindle"),
      book.on_kindle ? "On your Kindle" : book.want_kindle ? "Copied to the Kindle at the next sync" : "Not on the Kindle"));
  $("#bk-reading").classList.toggle("hidden", !(book.progress > 0));
  if (book.progress > 0) {
    $("#bk-pct").textContent = pctOf(book);
    $("#bk-bar").style.width = pctOf(book);
  }
  const rows = [
    ["Read", book.progress > 0 ? null : book.on_kindle ? "Not started" : null],
    ["Language", book.language ? (LANGS[langOf(book)] || book.language) : null],
    ["Size", book.size ? fmtBytes(book.size) : null],
    ["File", book.name],
    ["Added", fmtTime(book.added)],
  ].filter(([, v]) => v);
  $("#bk-list").replaceChildren(...rows.flatMap(([k, v]) => [el("dt", {}, k), el("dd", { dir: "auto" }, v)]));
  const kindle = $("#bk-kindle");
  kindle.textContent = book.want_kindle ? "Remove from Kindle" : "Send to Kindle";
  kindle.title = book.want_kindle ? "Takes it off the Kindle; it stays in the library" : "Copies it to the Kindle at the next sync";
  $("#bk-download").href = `/api/library/books/${book.id}/epub`;
}

function bookError(message) {
  $("#bk-error").textContent = message;
  $("#bk-error").classList.remove("hidden");
}

$("#bk-close").addEventListener("click", () => bookDialog.close());
bookDialog.addEventListener("close", () => { openBookId = null; });
$("#bk-kindle").addEventListener("click", async () => {
  const book = LIB.books.find(b => b.id === openBookId);
  if (!book) return;
  try {
    await api(`/api/library/books/${book.id}/kindle`, { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ on: !book.want_kindle }) });
    refreshLibrary();
  } catch (err) { bookError(err.message); }
});
$("#bk-delete").addEventListener("click", async () => {
  const book = LIB.books.find(b => b.id === openBookId);
  if (!book) return;
  if (!confirm(`Delete "${book.title}" from the library?\n\nIt is moved to Google Drive's trash (you can restore it there for 30 days) and deleted from the Kindle, with its KOReader reading position.`)) return;
  try {
    await api(`/api/library/books/${book.id}`, { method: "DELETE" });
    bookDialog.close();
    refreshLibrary();
  } catch (err) { bookError(err.message); }
});

/* ---- settings ---- */

const settingsDialog = $("#lib-settings");
$("#lib-settings-open").addEventListener("click", () => {
  const s = LIB.settings;
  $("#ls-drive-folder").value = s.drive_folder;
  $("#ls-drive-account").textContent = LIB.drive.connected ? `Connected as ${LIB.drive.account || "your Google account"}` : "Not connected";
  $("#ls-host").value = s.host;
  $("#ls-port").value = s.port;
  $("#ls-user").value = s.user;
  $("#ls-key").value = s.key;
  $("#ls-folder").value = s.folder;
  $("#ls-auto").checked = s.auto;
  const wake = $("#ls-wake");
  if (![...wake.options].some(o => Number(o.value) === s.wake_hours)) wake.append(el("option", { value: s.wake_hours }, `${s.wake_hours} hours`));
  wake.value = String(s.wake_hours);
  $("#ls-disconnect").classList.toggle("hidden", !LIB.drive.connected);
  $("#ls-error").classList.add("hidden");
  settingsDialog.showModal();
});
$("#ls-close").addEventListener("click", () => settingsDialog.close());
$("#ls-cancel").addEventListener("click", () => settingsDialog.close());
$("#ls-form").addEventListener("submit", async e => {
  e.preventDefault();
  try {
    await api("/api/library/settings", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({
      drive_folder: $("#ls-drive-folder").value, host: $("#ls-host").value, port: Number($("#ls-port").value) || 2222,
      user: $("#ls-user").value, key: $("#ls-key").value, folder: $("#ls-folder").value,
      auto: $("#ls-auto").checked, wake_hours: Number($("#ls-wake").value),
    }) });
    settingsDialog.close();
    refreshLibrary();
  } catch (err) {
    $("#ls-error").textContent = err.message;
    $("#ls-error").classList.remove("hidden");
  }
});
$("#ls-disconnect").addEventListener("click", async () => {
  if (!confirm("Disconnect Google Drive? The books stay in Drive and on the Kindle; syncing stops until you connect again.")) return;
  await api("/api/drive/disconnect", { method: "POST" });
  settingsDialog.close();
  refreshLibrary();
});

/* ---------------------------------------------------------------- start */

(async () => {
  let connected = "";
  await loadInfo();
  if (MODE === "server") {
    try { await loadMe(); } catch { showSignIn(); return; }
    connected = await finishOpenRouter();
    history.replaceState(null, "", "/");
  } else {
    // Local mode has no sign-in, but /api/me still says whether audiobooks are on.
    try { await loadMe(); } catch { /* no audiobook buttons then */ }
  }
  if (MODE === "server") $("#jobs-title").textContent = "Your books";
  if (INFO.library) {
    show(location.hash === "#conversions" ? "home" : "library");
  } else {
    show("home");
  }
  if (MODE !== "server") connected = await finishOpenRouter();
  chooseTool(null);
  renderAiBanner();
  refreshJobs();
  if (connected) {
    await openAiProviders();
    showAipNote(connected === "ok" ? "OpenRouter is connected. You're ready to go." : connected, connected !== "ok");
  }
})();

$("#restart-app").addEventListener("click", async () => {
  if (!confirm("Restart the app and audiobook voice worker to apply installed changes? Your saved books stay in the library.")) return;
  const button = $("#restart-app"), status = $("#restart-status");
  button.disabled = true;
  status.textContent = "Restarting app and voices…";
  try {
    await api("/api/local/restart", { method: "POST", headers: { "X-PDF2EPUB-Instance": INFO.instance } });
    const deadline = Date.now() + 90000;
    while (Date.now() < deadline) {
      await new Promise(resolve => setTimeout(resolve, 1000));
      try {
        const response = await fetch("/api/info", { cache: "no-store", signal: AbortSignal.timeout(3000) });
        if (response.ok && (await response.json()).instance !== INFO.instance) { location.reload(); return; }
      } catch { /* temporarily offline */ }
    }
    status.textContent = "The app has not returned yet. Open the PDF to EPUB desktop shortcut to start it.";
  } catch (error) { status.textContent = error.message; }
  button.disabled = false;
});
