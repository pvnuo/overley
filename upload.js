"use strict";
const el = id => document.getElementById(id);
const token = location.hash.slice(1);
const headers = {Authorization: "Bearer " + token};
let config, selected, transfer, offset = 0, busy = false, ended = false;
let expires = 0;
const mb = n => (n / 1e6).toFixed(1) + " MB";

function finish(success, message) {
  ended = true;
  busy = false;
  el("form").hidden = true;
  el("check").toggleAttribute("hidden", !success);
  el("check").style.display = "block";
  el("title").textContent = success ? "Video received" : "Link unavailable";
  el("intro").textContent = message;
  el("foot").textContent = success ? "You can close this page." : "Open your private bot chat to try again.";
}

function received() {
  finish(true, config && config.mode && config.mode !== "Main video"
    ? "Return to Telegram to finish setting up your video."
    : "Check your Telegram chat for processing updates and the finished video.");
}

async function info() {
  const res = await fetch("/api/info", {method: "POST", headers, cache: "no-store",
    signal: AbortSignal.timeout ? AbortSignal.timeout(15000) : undefined});
  if (!res.ok) throw Error("Request a fresh link with /upload in Telegram.");
  return res.json();
}

async function init() {
  if (!/^[A-Za-z0-9_-]{43}$/.test(token)) {
    finish(false, "Send /upload in Telegram, then open the link the bot sends you.");
    return;
  }
  try {
    config = await info();
    if (config.done) return received();
    el("kind").textContent = config.mode;
    el("intro").textContent = config.mode === "Main video"
      ? "Videos over 20 MB are compressed automatically. Your MP4 will arrive in Telegram."
      : "Choose the video for your " + (config.mode === "Video logo" ? "logo" : "background") + ". Finish setup in Telegram.";
    el("form").hidden = false;
    el("size").textContent = "Browse or drop a file · Up to " + config.limit / 1e6 + " MB";
    expires = Date.now() + config.remaining * 1000;
    function countdown() {
      if (ended) return;
      const left = Math.ceil((expires - Date.now()) / 1000);
      if (left <= 0 && !busy) return finish(false, "Your link expired. Request a new one with /upload in Telegram.");
      el("foot").textContent = busy ? "Keep this page open until the upload finishes." :
        "One video per link · Expires in " + Math.ceil(left / 60) + " min";
    }
    countdown();
    setInterval(countdown, 1000);
  } catch (e) {
    finish(false, "Open a fresh link with /upload in Telegram and check your connection.");
  }
}

function warning(text) {
  el("status").textContent = text;
  el("status").hidden = !text;
}

function choose(file) {
  if (!file || busy || transfer || ended) return;
  selected = null;
  el("go").disabled = true;
  el("name").textContent = file.name;
  el("size").textContent = mb(file.size) + " · Tap to change";
  if (!file.size || (!file.type.startsWith("video/") && !/\.(mp4|mov|mkv|webm|avi|m4v)$/i.test(file.name)))
    return warning("Choose a video such as an MP4 or MOV file.");
  if (file.size > config.limit) return warning("Choose a video up to " + config.limit / 1e6 + " MB.");
  selected = file;
  warning("");
  el("go").disabled = false;
}

function progress(bytes) {
  const percent = Math.min(100, Math.floor(100 * bytes / selected.size));
  el("progress").hidden = false;
  el("bar").style.width = percent + "%";
  el("bar").parentElement.setAttribute("aria-valuenow", String(percent));
  el("sent").textContent = mb(bytes) + " of " + mb(selected.size);
  el("percent").textContent = percent + "%";
}

function sendPart() {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/api/chunk");
    xhr.timeout = 235000;
    for (const [key, value] of Object.entries({...headers, "Content-Type": "application/octet-stream",
         "X-Transfer": transfer, "X-Size": selected.size, "X-Offset": offset}))
      xhr.setRequestHeader(key, String(value));
    xhr.upload.onprogress = e => progress(offset + e.loaded);
    xhr.onerror = xhr.ontimeout = () => reject(Error("Connection interrupted. Check your signal and retry."));
    xhr.onload = () => {
      if (xhr.status === 200) {
        try { return resolve(JSON.parse(xhr.responseText)); } catch {}
      }
      const err = Error(xhr.status < 500 && xhr.status !== 0 ? xhr.responseText.slice(0, 180) :
        "The service is busy or out of space. Retry in a moment.");
      err.terminal = [400,401,403,409,410,413,415].includes(xhr.status);
      reject(err);
    };
    xhr.send(selected.slice(offset, offset + config.chunk));
  });
}

async function upload() {
  if (!selected || busy || ended) return;
  busy = true;
  el("pick").classList.add("locked");
  el("go").disabled = el("file").disabled = true;
  el("action").textContent = "Uploading…";
  el("foot").textContent = "Keep this page open until the upload finishes.";
  warning("");
  if (!transfer) transfer = Array.from(crypto.getRandomValues(new Uint8Array(16)),
    b => b.toString(16).padStart(2, "0")).join("");
  let retries = 0;
  while (offset < selected.size) {
    progress(offset);
    try {
      const ack = await sendPart();
      if (ack.received !== Math.min(offset + config.chunk, selected.size)) throw Error("Upload out of sync.");
      offset = ack.received;
      if (ack.done) return received();
      retries = 0;
    } catch (e) {
      // A dropped response to the final chunk is safe to check before trying again.
      if (offset + config.chunk >= selected.size || e.terminal) {
        try { if ((await info()).done) return received(); } catch {}
      }
      if (e.terminal) return finish(false, e.message);
      if (++retries <= 2) {
        await new Promise(resolve => setTimeout(resolve, retries * 1000));
        continue;
      }
      busy = false;
      warning(e.message);
      el("action").textContent = "Retry upload";
      el("go").disabled = false;
      return;
    }
  }
}

el("go").onclick = upload;
el("file").onchange = e => choose(e.target.files[0]);
el("pick").ondragover = e => { e.preventDefault(); el("pick").classList.add("drag"); };
el("pick").ondragleave = () => el("pick").classList.remove("drag");
el("pick").ondrop = e => {
  e.preventDefault();
  el("pick").classList.remove("drag");
  choose(e.dataTransfer.files[0]);
};
init();
