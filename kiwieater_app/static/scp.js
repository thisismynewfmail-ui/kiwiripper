/* KiwiEater control panel — wires every control to a real backend action. */
(() => {
"use strict";
const $ = (id) => document.getElementById(id);
const cfg = JSON.parse(document.body.dataset.cfg || "{}");
let selected = null;        // selected project id
let lastLogId = 0;
let running = false;
let ringAngle = 0, ringSpeed = 0.004, ringState = "idle";

/* ---------- helpers ---------- */
function flash(msg){
  const d = document.createElement("div");
  d.className = "flash"; d.textContent = msg;
  document.body.appendChild(d);
  setTimeout(() => d.remove(), 2600);
}
function human(bytes){
  if(!bytes) return "0 B";
  const u = ["B","KB","MB","GB","TB"]; let i = 0; let n = bytes;
  while(n >= 1024 && i < u.length-1){ n/=1024; i++; }
  return n.toFixed(n<10&&i>0?1:0)+" "+u[i];
}
function dur(s){ s=Math.floor(s||0);
  const h=Math.floor(s/3600),m=Math.floor(s%3600/60),x=s%60;
  return (h?h+"h ":"")+(m||h?m+"m ":"")+x+"s"; }
async function api(url, opts){
  const r = await fetch(url, opts);
  return r.json().catch(()=>({}));
}

/* ---------- populate forms from config ---------- */
function fillForms(){
  const cd = cfg.crawl_defaults||{}, fs = cfg.fetch_strategy||{}, br = cfg.branding||{};
  const set=(id,v)=>{const e=$(id); if(e!=null&&v!=null) e.value=v;};
  const chk=(id,v)=>{const e=$(id); if(e) e.checked=!!v;};
  set("op_max_pages",cd.max_pages); set("op_max_depth",cd.max_depth);
  set("op_delay_min",cd.delay_min); set("op_delay_max",cd.delay_max);
  set("op_page_timeout",cd.page_timeout); set("op_max_asset_mb",cd.max_asset_mb);
  chk("op_include_images",cd.include_images); chk("op_include_video",cd.include_video);
  chk("op_same_domain_only",cd.same_domain_only);
  set("op_allowed_subdomains",(cd.allowed_subdomains||[]).join(", "));
  set("op_exclude_patterns",(cd.exclude_patterns||[]).join(", "));

  chk("fs_use_requests",fs.use_requests); chk("fs_use_cloudscraper",fs.use_cloudscraper);
  chk("fs_use_playwright",fs.use_playwright); chk("fs_browser_headless",fs.browser_headless);
  chk("fs_auto_solve_pow",fs.auto_solve_pow); chk("fs_reuse_cookies",fs.reuse_cookies);
  set("fs_challenge_wait_seconds",fs.challenge_wait_seconds);

  set("br_title",br.title); set("br_subtitle",br.subtitle);
  set("br_archive_title",br.archive_title); set("br_footer",br.footer);
  chk("net_access",cfg.network_access); set("net_host",cfg.network_host); set("net_port",cfg.port);
}

function gatherOptions(){
  const csv=(id)=>($(id).value||"").split(",").map(s=>s.trim()).filter(Boolean);
  const num=(id)=>parseFloat($(id).value);
  return {
    max_pages:num("op_max_pages"), max_depth:num("op_max_depth"),
    delay_min:num("op_delay_min"), delay_max:num("op_delay_max"),
    page_timeout:num("op_page_timeout"), max_asset_mb:num("op_max_asset_mb"),
    include_images:$("op_include_images").checked,
    include_video:$("op_include_video").checked,
    same_domain_only:$("op_same_domain_only").checked,
    allowed_subdomains:csv("op_allowed_subdomains"),
    exclude_patterns:csv("op_exclude_patterns"),
  };
}

/* ---------- availability ---------- */
async function loadAvail(){
  const a = await api("/api/availability");
  const parts = Object.entries(a).map(([k,v])=>`${k}:${v?"✔":"✘"}`);
  $("availLine").innerHTML = "Engines → " + parts.join("  ");
  if(!a.playwright){
    $("availLine").innerHTML += "<br><span style='color:var(--warn)'>Playwright missing — install it to defeat KiwiFlare.</span>";
  }
}

/* ---------- projects ---------- */
async function loadProjects(){
  const list = await api("/api/projects");
  const box = $("projects"); box.innerHTML = "";
  if(!list.length){ box.innerHTML = '<div class="muted">No cells. Register a target above.</div>'; return; }
  list.forEach(p=>{
    const div = document.createElement("div");
    div.className = "pcard" + (p.id===selected?" sel":"");
    const q = p.queue||{};
    div.innerHTML = `<div class="pn">${esc(p.name)}</div>
      <div class="pu">${esc(p.base_url)}</div>
      <div class="ps"><span class="tag">${esc(p.status||"new")}</span>
       &nbsp;${p.pages||0} pages · ${p.assets||0} assets · ${human(p.asset_bytes||0)}
       ${q.pending?` · <span style="color:var(--warn)">${q.pending} pending</span>`:""}</div>`;
    div.onclick = () => selectProject(p);
    box.appendChild(div);
  });
}
function esc(s){const d=document.createElement("div");d.textContent=s||"";return d.innerHTML;}
function selectProject(p){
  selected = p.id;
  document.querySelectorAll(".pcard").forEach(c=>c.classList.remove("sel"));
  loadProjects();
  $("selInfo").innerHTML = `Armed: <b style="color:#fff">${esc(p.name)}</b> — `+
    (p.queue&&p.queue.pending? `${p.queue.pending} pending (resumable)`:"ready");
  $("btnView").href = `/archive/${p.id}/`;
}

/* ---------- create ---------- */
$("btnCreate").onclick = async () => {
  const name = $("newName").value.trim();
  let url = $("newUrl").value.trim();
  if(!url){ flash("Source URL required"); return; }
  const r = await api("/api/projects",{method:"POST",
    headers:{"Content-Type":"application/json"},
    body:JSON.stringify({name, base_url:url, options:gatherOptions()})});
  if(r.ok){ flash("Containment cell provisioned");
    $("newName").value=""; $("newUrl").value="";
    await loadProjects(); selectProject(r.project);
  } else flash("Error: "+(r.error||"could not create"));
};
$("btnRefresh").onclick = loadProjects;

/* ---------- start / stop ---------- */
$("btnStart").onclick = async () => {
  if(!selected){ flash("Select a containment cell first"); return; }
  // persist current strategy + params to config so the crawl uses them
  await saveConfig(true);
  const r = await api(`/api/projects/${selected}/start`,{method:"POST",
    headers:{"Content-Type":"application/json"},
    body:JSON.stringify({options:gatherOptions()})});
  if(r.ok){ flash("Extraction armed"); lastLogId=0; $("term").innerHTML=""; }
  else flash("Error: "+(r.error||"already running"));
};
$("btnStop").onclick = async () => { await api("/api/stop",{method:"POST"}); flash("Halt signal sent"); };

/* ---------- config save ---------- */
async function saveConfig(silent){
  const cd = gatherOptions();
  const body = {
    crawl_defaults: cd,
    fetch_strategy: {
      use_requests:$("fs_use_requests").checked,
      use_cloudscraper:$("fs_use_cloudscraper").checked,
      use_playwright:$("fs_use_playwright").checked,
      browser_headless:$("fs_browser_headless").checked,
      auto_solve_pow:$("fs_auto_solve_pow").checked,
      reuse_cookies:$("fs_reuse_cookies").checked,
      challenge_wait_seconds:parseInt($("fs_challenge_wait_seconds").value)||180,
    },
    branding: {
      title:$("br_title").value, subtitle:$("br_subtitle").value,
      archive_title:$("br_archive_title").value, footer:$("br_footer").value,
    },
    network_access:$("net_access").checked,
    network_host:$("net_host").value,
    port:parseInt($("net_port").value)||7743,
  };
  const r = await api("/api/config",{method:"POST",
    headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
  if(!silent && r.ok){
    flash("Configuration committed");
    $("netBadge").textContent = "NETWORK: "+(body.network_access?"LAN":"LOOPBACK");
  }
  return r;
}
$("btnSaveCfg").onclick = () => saveConfig(false);

/* ---------- live status + logs poll ---------- */
function setStatus(s){
  const t = $("statusText"), led = $("led");
  t.textContent = (s.status||"idle").toUpperCase().replace("_"," ");
  running = !!s.running;
  led.className = "led";
  if(s.status==="running"){ led.classList.add("on"); ringState="run"; ringSpeed=0.05; }
  else if(s.status==="awaiting_challenge"){ led.classList.add("warn"); ringState="warn"; ringSpeed=0.12; }
  else if(s.status==="error"){ led.classList.add("err"); ringState="err"; ringSpeed=0.004; }
  else if(s.status==="done"){ led.classList.add("on"); ringState="done"; ringSpeed=0.01; }
  else { ringState="idle"; ringSpeed=0.004; }

  $("stTarget").textContent = s.base_url||"—";
  $("stCurrent").textContent = s.current_url||"—";
  $("stPages").textContent = s.pages||0;
  $("stAssets").textContent = s.assets||0;
  $("stBytes").textContent = human(s.asset_bytes||0);
  const q = s.counts||{};
  $("stQueue").textContent = (q.pending||0)+" / "+(q.total||0);
  $("stElapsed").textContent = dur(s.elapsed);
  const total = (q.total||0)||1, done=(q.done||0);
  $("prog").style.width = Math.min(100, Math.round(done/total*100))+"%";

  $("btnStart").textContent = (q.pending && q.done) ? "▶ Resume Extraction" : "▶ Begin Extraction";
  $("btnStart").disabled = running;
  $("btnStop").disabled = !running;
}
function appendLogs(logs){
  if(!logs || !logs.length) return;
  const term = $("term");
  const atBottom = term.scrollHeight - term.scrollTop - term.clientHeight < 40;
  logs.forEach(l=>{
    lastLogId = Math.max(lastLogId, l.id);
    const line = document.createElement("div");
    line.className = "l-"+l.level.toLowerCase();
    line.innerHTML = `<span class="ts">${l.ts}</span> [${l.level}] ${esc(l.msg)}`;
    term.appendChild(line);
  });
  while(term.children.length > 800) term.removeChild(term.firstChild);
  if(atBottom) term.scrollTop = term.scrollHeight;
}
async function poll(){
  try{
    const r = await api("/api/logs?since="+lastLogId);
    if(r.status) setStatus(r.status);
    appendLogs(r.logs);
  }catch(e){}
}

/* ---------- containment ring animation ---------- */
function ring(){
  const c = $("ring"); if(!c) return;
  const ctx = c.getContext("2d"); const W=180,H=180,cx=90,cy=90;
  ctx.clearRect(0,0,W,H);
  let col = "#7d858b";
  if(ringState==="run") col="#7fd1a3";
  else if(ringState==="warn") col="#e0c074";
  else if(ringState==="err") col="#e07a7a";
  else if(ringState==="done") col="#9fb8e6";
  ringAngle += ringSpeed;
  // outer ring
  ctx.strokeStyle="#2c343a"; ctx.lineWidth=2;
  ctx.beginPath(); ctx.arc(cx,cy,80,0,Math.PI*2); ctx.stroke();
  // three rotating arcs
  ctx.strokeStyle=col; ctx.lineWidth=4; ctx.shadowBlur=10; ctx.shadowColor=col;
  for(let i=0;i<3;i++){
    const a = ringAngle + i*(Math.PI*2/3);
    ctx.beginPath(); ctx.arc(cx,cy,80,a,a+0.9); ctx.stroke();
  }
  ctx.shadowBlur=0;
  // inner pulsing core
  const pulse = 14 + Math.sin(ringAngle*4)*3;
  ctx.strokeStyle=col; ctx.lineWidth=3;
  ctx.beginPath(); ctx.arc(cx,cy,pulse,0,Math.PI*2); ctx.stroke();
  // counter-rotating ticks
  ctx.strokeStyle="#3a4248"; ctx.lineWidth=2;
  for(let i=0;i<24;i++){
    const a=-ringAngle*0.5 + i*(Math.PI*2/24);
    const r1=58,r2=64;
    ctx.beginPath();
    ctx.moveTo(cx+Math.cos(a)*r1,cy+Math.sin(a)*r1);
    ctx.lineTo(cx+Math.cos(a)*r2,cy+Math.sin(a)*r2);
    ctx.stroke();
  }
  requestAnimationFrame(ring);
}

/* ---------- boot ---------- */
fillForms();
loadAvail();
loadProjects();
ring();
poll();
setInterval(poll, 1200);
})();
