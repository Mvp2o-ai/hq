"use strict";
// CLI Cockpit. State comes from the desk server (pushed every 2 s); the page never invents it.
// Every action is a named command in COMMANDS: clicks, keys and the palette all call run(), and
// voice (Needle) will call the same list. Only the focused window is a live terminal.

const STATE_LABEL={working:"Working",blocked:"Needs you",idle:"Idle",paused:"Paused",done:"Stood down",stopped:"Stopped",unknown:"Unknown"};
const HEALTH={"active":["active","Active"],"needs you":["needs","Needs you"],"paused":["paused","Paused"],"stalled":["stalled","Stalled"],"finished":["done","Finished"],"received":["received","Received"]};
const NEUTRAL={bg:"#1b2331",fg:"#e8edf4",cursor:"#e8edf4"};
const MODES=[["","Claude Code's own setting"],["manual","Ask before edits"],["acceptEdits","Accept edits"],["auto","Auto"],["bypassPermissions","Bypass permissions"],["plan","Plan"]];

const S={data:null,view:"wall",orch:null,focus:null,session:null,window:null,max:false,pal:false,dlg:false,online:false,closed:false,finished:false};
const LOG=[];
const LINES={};                       // session id -> {at, lines, busy}: last lines for agent cards
let seenNotes=0;

const $=s=>document.querySelector(s);
const esc=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const A=o=>esc(JSON.stringify(o));
const D=()=>S.data;
const colorOf=p=>(D()&&D().colors[p])||NEUTRAL;
const pc=p=>{const c=colorOf(p);return `--pbg:${c.bg};--pfg:${c.fg}`};
const clock=iso=>iso?new Date(iso).toLocaleTimeString([],{hour:"numeric",minute:"2-digit"}):"";
const ago=s=>s==null?"":s<90?"just now":s<5400?Math.round(s/60)+" min ago":Math.round(s/3600)+" h ago";
const dur=s=>s>=3600&&s%3600===0?s/3600+"h":Math.round(s/60)+"m";
const byId=id=>D()?.orchestrations.find(o=>o.id===id)||D()?.finished.find(o=>o.id===id);
const isHuman=a=>a===D()?.human;
const taskOf=m=>m.address.split("/")[1]||"";
const label=(o,m)=>{const t=taskOf(m);return m.project+(t&&t!==o.id?" · "+t.replace(o.id+".",""):"")};
const humanAsks=o=>o.asks.filter(a=>isHuman(a.to));
const looseSessions=()=>(D()?.sessions||[]).slice().sort((a,b)=>rank(a.state)-rank(b.state)||a.project.localeCompare(b.project));
const rank=s=>({blocked:0,working:1,idle:2}[s]??3);

// ----- Talking to the server -------------------------------------------------------------

async function act(name,args){
  try{
    const r=await fetch("/api/act",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({name,args})});
    const j=await r.json();
    if(!j.ok){toast(j.error,true);return null}
    const notes=j.result&&j.result.notes;
    if(notes&&notes.length)toast(notes.join("\n"));
    return j.result||{};
  }catch(e){toast("The cockpit server is not answering. Is `hq desk` still running?",true);return null}
}

function connectState(){
  const ws=new WebSocket(`ws://${location.host}/ws`);
  ws.onopen=()=>{S.online=true;ws.send(JSON.stringify({type:"commands",commands:schema()}));render()};
  ws.onmessage=e=>{const m=JSON.parse(e.data);if(m.type!=="state")return;
    if(S.build&&m.state.build!==S.build){location.reload();return}      // hq was updated: load the new page
    S.build=m.state.build;S.data=m.state;showNotes();render()};
  ws.onclose=()=>{S.online=false;render();setTimeout(connectState,1500)};
}

async function refresh(){       // pull state now rather than at the next push
  try{const r=await fetch("/api/state");if(r.ok){S.data=await r.json();render()}}catch(e){}
}

function showNotes(){
  const notes=D().notes||[];
  if(notes.length&&seenNotes&&notes.length!==seenNotes)toast(notes[notes.length-1].text);
  seenNotes=notes.length||seenNotes||1;
}

let toastTimer;
function toast(text,bad){
  const t=$("#toast");t.textContent=text;t.classList.toggle("bad",!!bad);t.hidden=false;
  clearTimeout(toastTimer);toastTimer=setTimeout(()=>{t.hidden=true},bad?9000:5000);
}

// ----- The live terminal (one at a time: the focused window) -------------------------------

const T={wid:null,term:null,fit:null,ws:null,host:null,big:false,theme:null,obs:null};

function placeTerm(wid,theme,big){
  if(!wid){closeTerm();return}
  const slot=$("#slot");if(!slot)return;
  if(T.wid!==wid){closeTerm();openTerm(wid,theme,big)}
  if(T.host.parentNode!==slot){slot.appendChild(T.host);T.obs.disconnect();T.obs.observe(slot)}
  if(T.theme!==theme.bg+theme.fg){T.term.options.theme=xtheme(theme);T.theme=theme.bg+theme.fg}
  if(T.big!==big){T.term.options.fontSize=big?17:14;T.big=big}
  requestAnimationFrame(fitTerm);
}
const xtheme=c=>({background:c.bg,foreground:c.fg,cursor:c.cursor||c.fg,cursorAccent:c.bg,selectionBackground:"#ffffff44"});
const ourShortcut=e=>e.type==="keydown"&&e.metaKey&&(e.key==="k"||e.key==="K"||e.key==="["||/^[1-9]$/.test(e.key));

function openTerm(wid,theme,big){
  T.wid=wid;T.big=big;T.theme=theme.bg+theme.fg;
  T.host=document.createElement("div");T.host.style.height="100%";
  $("#slot").appendChild(T.host);
  T.term=new Terminal({fontFamily:'"SF Mono",SFMono-Regular,Menlo,monospace',fontSize:big?17:14,lineHeight:1.12,
    theme:xtheme(theme),scrollback:5000,macOptionIsMeta:true,cursorBlink:true,allowProposedApi:true});
  T.fit=new FitAddon.FitAddon();T.term.loadAddon(T.fit);
  T.term.open(T.host);
  try{const gl=new WebglAddon.WebglAddon();gl.onContextLoss(()=>gl.dispose());T.term.loadAddon(gl)}catch(e){}
  T.term.attachCustomKeyEventHandler(e=>!ourShortcut(e));
  T.term.onData(d=>send({t:"in",d}));
  T.term.onResize(({cols,rows})=>send({t:"resize",cols,rows}));
  T.obs=new ResizeObserver(()=>fitTerm());T.obs.observe($("#slot"));
  connectTerm();
  T.term.focus();
}
function send(m){if(T.ws&&T.ws.readyState===1)T.ws.send(JSON.stringify(m))}
function fitTerm(){if(T.term&&T.host&&T.host.isConnected){try{T.fit.fit()}catch(e){}}}

function connectTerm(){
  const wid=T.wid,ws=new WebSocket(`ws://${location.host}/ws/term?window=${encodeURIComponent(wid)}`);
  ws.binaryType="arraybuffer";T.ws=ws;
  ws.onopen=()=>{if(T.ws!==ws)return;T.term.reset();termMsg(null);fitTerm();send({t:"resize",cols:T.term.cols,rows:T.term.rows})};
  ws.onmessage=e=>{
    if(T.ws!==ws)return;
    if(typeof e.data!=="string"){T.term.write(new Uint8Array(e.data));return}
    const m=JSON.parse(e.data);
    if(m.t==="exit")termMsg("This window's program has ended.",wid.startsWith("claude:")?"Reattach":"Reopen");
    else if(m.t==="error")termMsg(m.text);
  };
  ws.onclose=()=>{if(T.ws===ws&&T.wid===wid)setTimeout(()=>{if(T.ws===ws&&T.wid===wid)connectTerm()},2000)};
}
function termMsg(text,button){
  let el=T.host&&T.host.parentNode&&T.host.parentNode.querySelector(".term-msg");
  if(!text){if(el)el.remove();return}
  if(!el){el=document.createElement("div");el.className="term-msg";T.host.parentNode.appendChild(el)}
  el.innerHTML=esc(text)+(button?` <button class="btn" data-cmd="window.reattach">${esc(button)}</button>`:"");
}
function closeTerm(){
  if(!T.term)return;
  const ws=T.ws;T.ws=null;if(ws)ws.close();
  T.obs.disconnect();T.term.dispose();T.host.remove();
  Object.assign(T,{wid:null,term:null,fit:null,host:null,theme:null,obs:null});
}

// ----- Pieces ----------------------------------------------------------------------------

const zone=o=>o.health==="stalled"?"stalled":o.progress<40?"bad":o.progress<80?"warn":"good";
function spark(h,z){
  const W=132,H=40,p=5,x=i=>p+i*(W-2*p)/Math.max(h.length-1,1),y=v=>H-p-v/100*(H-2*p);
  const pts=h.map((v,i)=>x(i).toFixed(1)+","+y(v).toFixed(1)).join(" "),c=`var(--${z==="stalled"?"quiet":z})`;
  return `<svg class="spark" viewBox="0 0 ${W} ${H}" role="img" aria-label="Progress over time">
   <line class="thr" x1="${p}" x2="${W-p}" y1="${y(40)}" y2="${y(40)}"/><line class="thr" x1="${p}" x2="${W-p}" y1="${y(80)}" y2="${y(80)}"/>
   <polygon points="${p},${H-p} ${pts} ${x(h.length-1)},${H-p}" style="fill:${c};opacity:.16"/>
   <polyline points="${pts}" style="fill:none;stroke:${c};stroke-width:2;stroke-linejoin:round"/>
   <circle cx="${x(h.length-1)}" cy="${y(h[h.length-1])}" r="3.2" style="fill:${c}"/></svg>`;
}
const meter=o=>{const z=zone(o),h=[0,...o.history.map(p=>p.pct)];return `<div class="meter" data-zone="${z}"><div class="pct">${o.progress}<span>%</span>${o.members.length>1?`<small>avg of ${o.members.length}</small>`:""}</div>
  <div class="track"><i style="width:${o.progress}%"></i><b style="left:40%" data-v="40"></b><b style="left:80%" data-v="80"></b></div>${spark(h.length>1?h:[0,0],z)}</div>`};
// Received: came in from a ticket, PR or channel post; its agents plan and ask, and wait for Start.
const intakeLine=o=>{const i=o.intake;return `<p class="src">${esc(i.source||"")} ${esc(i.kind||"")} ${i.url?`<a href="${esc(i.url)}" target="_blank" rel="noopener">${esc(i.ref||i.key)}</a>`:esc(i.ref||i.key)}</p>`};
const queued=o=>{const planned=o.members.filter(m=>m.state==="paused"||m.state==="done").length,q=humanAsks(o).length;
  return `<div class="queued"><span>${planned}/${o.members.length} planned · ${q} question${q===1?"":"s"} for you</span><button class="btn go" data-cmd="orch.go" data-args="${A({orch:o.id})}">▶ Start</button></div>`};
// The gauge is the members' average; a note is one member's own, so it says whose.
const noteOf=o=>{if(!o.note)return "No progress reported yet.";const m=o.members.find(x=>x.address===o.note_from);
  return (m&&o.members.length>1?`<b>${esc(label(o,m))} ${m.progress}%:</b> `:"")+esc(o.note)};
const own=m=>m.done?"":m.progress!=null?` · ${m.progress}%`:"";
const healthPill=o=>{const h=HEALTH[o.health]||["active",o.health];return `<span class="health" data-h="${h[0]}">${h[1]}${o.health==="stalled"?" · quiet "+ago(o.quiet_seconds).replace(" ago",""):""}</span>`};
const chip=(o,m,cur)=>`<button class="chip" style="${pc(m.project)}" data-state="${m.state}" data-member="${esc(m.address)}" ${cur?'aria-current="true"':""} data-cmd="window.focus" data-args="${A({orch:o.id,member:m.address})}"><span class="dot"></span>${esc(label(o,m))}<span class="st">${STATE_LABEL[m.state]||m.state}${own(m)}</span></button>`;
const askBox=a=>`<div class="ask ${a.blocking?"blocking":""}"><span class="who">${a.blocking?"Blocked on you":"Question"} · ${esc(a.from)}</span><p>${esc(a.question)}</p>
  ${a.choices.length?`<div class="choices">${a.choices.map(c=>`<button class="btn" data-cmd="ask.answer" data-args="${A({ask:a.id,text:c})}">${esc(c)}</button>`).join("")}</div>`:""}
  <form data-ask="${a.id}"><input class="field" placeholder="Type an answer" aria-label="Answer"><button class="btn">Answer</button>${dismissBtn(a)}</form></div>`;
const dismissBtn=a=>`<button type="button" class="btn later" data-cmd="ask.dismiss" data-args="${A({ask:a.id})}" title="Close it without an answer; the agent is told to go on with its own judgment">Dismiss</button>`;
// On a wall card a question is one short row, so a long one never stretches the card; Answer opens the
// orchestration, where the whole question and its choices are.
const ASKS_ON_CARD=2;
const askRow=(o,a)=>`<div class="askrow ${a.blocking?"blocking":""}"><span class="who">${a.blocking?"Blocked on you":"Question"} · ${esc(a.from.split("/")[0])}</span><p title="${esc(a.question)}">${esc(a.question)}</p>
  <span class="acts"><button class="btn" data-cmd="orch.open" data-args="${A({orch:o.id})}">Answer</button>${dismissBtn(a)}</span></div>`;
const cardAsks=o=>{const q=humanAsks(o),more=q.length-ASKS_ON_CARD;return q.length?`<div class="askrows">${q.slice(0,ASKS_ON_CARD).map(a=>askRow(o,a)).join("")}${more>0?`<button class="more" data-cmd="orch.open" data-args="${A({orch:o.id})}">+${more} more question${more===1?"":"s"}</button>`:""}</div>`:""};

function card(o){
  return `<article class="card" style="--accent:${o.accent}" data-orch="${esc(o.id)}">
    <div class="plate" data-cmd="orch.open" data-args="${A({orch:o.id})}"><div><h3><button>${esc(o.title)}</button></h3><span class="id">${esc(o.id)}</span></div><div class="side">${healthPill(o)}<button class="done" data-cmd="orch.done" data-args="${A({orch:o.id})}" title="Takes it off the wall whatever its agents say; stops nothing. Reopen is under Finished">✓ Mark done</button></div></div>
    <div class="in"><p class="desc">${esc(o.description)}</p>${o.intake?intakeLine(o):""}${o.health==="received"?queued(o):meter(o)}
     <p class="note">${noteOf(o)} <small>· last activity ${ago(o.quiet_seconds)}</small></p>
     <div class="members">${o.members.map(m=>chip(o,m)).join("")}</div>${cardAsks(o)}</div></article>`;
}
function tile(s){
  const bringing=D().bringing.includes(s.session),bg=s.kind==="background";
  const one=A({session:s.session}),many=A({sessions:[s.session]});
  const action=bg?`<button data-cmd="session.open" data-args="${one}">Open</button><button data-cmd="session.stop" data-args="${many}" title="Stops it; Resume under Closed brings it back">Stop</button><button data-cmd="session.track" data-args="${one}" title="Make it a one-agent orchestration: mail, waking, a gauge, done">Track it</button>`
    :bringing?`<button data-cmd="session.bring.cancel" data-args="${A({session:s.session})}">Waiting for it to end in ${esc(hostOf(s))} · stop waiting</button>`
    :`<button data-cmd="session.bring" data-args="${A({session:s.session,cwd:s.cwd,harness:s.harness})}">Bring here</button>`
     +`<button data-cmd="session.show" data-args="${A({session:s.session})}">Show in ${esc(hostOf(s))}</button>`;
  // Claude's own name drifts (cuttingfloor-23 became cuttingfloor-e4): the first prompt and the id's start don't.
  return `<div class="tile" style="${pc(s.project)}" draggable="true" data-session="${esc(s.session)}" title="Drag onto an orchestration to add it, or onto one of its agents to replace that agent"><span class="nm">${esc(s.name||s.session.slice(0,8))} <span class="sid">${esc(s.session.slice(0,8))}</span></span>${s.prompt?`<span class="prompt" title="${esc(s.prompt)}">${esc(s.prompt)}</span>`:""}<span class="meta" data-state="${s.state}"><span class="dot"></span>${STATE_LABEL[s.state]||esc(s.state)} · ${bg?"Background":"Terminal"} · ${esc(s.project)}</span><span class="acts">${action}</span></div>`;
}
const shellTile=w=>`<div class="tile" style="${pc(w.project)}"><span class="nm">Shell · ${esc(w.title)}</span><span class="meta">${esc(w.cwd)}${w.alive?"":" · ended"}</span><button data-cmd="shell.show" data-args="${A({window:w.window})}">Open</button></div>`;

// What a member's window shows: the live terminal when its session can be attached, otherwise why
// not and the one thing to do about it.
function windowOf(m){
  const live=m.live;
  if(live&&live.attachable)return{wid:"claude:"+m.session};
  if(live){
    const waiting=D().bringing.includes(m.session);
    const h=hostOf(live);
    return{title:"Open in "+h,text:waiting?`Waiting for it to end there: ${endIn(h)}, and it continues here.`:`Its session is open in ${h}, where only that window can type to it. Bring it here: ${endIn(h)}, and it continues in this window.`,
      cmd:waiting?["session.bring.cancel","Stop waiting"]:["session.bring","Bring here"],args:{session:m.session,cwd:m.cwd,harness:m.harness},show:m.session,host:h};
  }
  if(m.state==="unknown")return{title:"Sessions could not be listed",text:(D().errors||[]).join("; ")};
  if(!m.session)return{title:"Not launched yet",text:"The lead launches it with `hq orch add … --launch`."};
  const why=m.paused?"Paused: "+m.paused.reason:m.done?"Stood down: "+m.done.summary:"Its session is not running.";
  return{title:STATE_LABEL[m.state]||m.state,text:why,cmd:["session.resume","Resume"],args:{session:m.session,cwd:m.cwd,harness:m.harness}};
}
const hostOf=x=>(x&&x.host)||"Terminal";
const endIn=h=>h==="a terminal"?"type /exit in its terminal":`type /exit in it in ${h}, or close it`;
const panel=w=>`<div class="panel"><h4>${esc(w.title)}</h4><p>${esc(w.text)}</p>${w.cmd?`<button class="btn" data-cmd="${w.cmd[0]}" data-args="${A(w.args)}">${esc(w.cmd[1])}</button>`:""}${w.show?` <button class="btn" data-cmd="session.show" data-args="${A({session:w.show})}">Show in ${esc(w.host||"Terminal")}</button>`:""}</div>`;
const winbar=(name,sub,state,closeCmd,single)=>`<div class="tb"><strong>${esc(name)}</strong><span>${esc(sub)}</span>${state?`<span class="state" data-state="${state}"><span class="dot"></span>${STATE_LABEL[state]||esc(state)}</span>`:""}<span class="spacer"></span>
  ${closeCmd?`<button data-cmd="${closeCmd[0]}" data-args="${A(closeCmd[1])}">${esc(closeCmd[2])}</button>`:""}${single?"":`<button data-cmd="${S.max?"window.restore":"window.maximize"}">${S.max?"Restore":"Maximize"}</button>`}</div>`;

function lastLines(m){
  if(!(m.live&&m.live.attachable))return "";
  const c=LINES[m.session],now=Date.now();
  if((!c||now-c.at>5000)&&!(c&&c.busy)){
    LINES[m.session]={...(c||{lines:[]}),busy:true,at:c?c.at:0};
    fetch("/api/lines?session="+encodeURIComponent(m.session)).then(r=>r.json()).then(j=>{LINES[m.session]={at:Date.now(),lines:j.lines,busy:false};render()}).catch(()=>{LINES[m.session].busy=false});
  }
  return (c&&c.lines||[]).join("\n");
}

// ----- Views: a fixed skeleton per view, filled part by part ------------------------------------

function build(){
  if(!D())return{skel:`<p class="empty">Connecting to the cockpit server…</p>`,parts:{}};
  if(S.view==="orch")return orchView();
  if(S.view==="session")return singleView();
  return wallView();
}

function wallView(){
  const all=D().orchestrations,queue=all.filter(o=>o.health==="received"),orchs=all.filter(o=>o.health!=="received"),
    fin=D().finished,loose=looseSessions(),shells=D().shells;
  return{skel:`<div class="view" style="display:grid;gap:30px">
    <section data-part="queue"></section>
    <section><h2 class="sec">Orchestrations</h2><div data-part="orchs"></div></section>
    <section data-part="finished"></section>
    <section><h2 class="sec">Sessions outside an orchestration</h2><div data-part="loose"></div></section></div>`,
   parts:{
    queue:queue.length?`<h2 class="sec">Queue · ${queue.length}</h2><div class="grid">${queue.map(card).join("")}</div>`:"",
    orchs:orchs.length?`<div class="grid">${orchs.map(card).join("")}</div>`:`<p class="empty">No orchestrations running. Start one with New, or tell any agent “orchestrate this with …”.</p>`,
    finished:fin.length?`<p class="desc"><button class="back" style="margin:0" data-cmd="finished.toggle">${fin.length} finished · ${S.finished?"hide":"show"}</button></p>`+(S.finished?`<div class="rows">${fin.slice().reverse().map(f=>`<div class="rowdone" style="--accent:${f.accent}"><strong><button class="back" style="margin:0;font:inherit" data-cmd="orch.open" data-args="${A({orch:f.id})}">${esc(f.title)}</button></strong><span>100% · finished ${clock(f.ended.ts)} · ${esc(f.members.map(m=>m.project).filter((v,i,x)=>x.indexOf(v)===i).join(", "))}</span><span>${esc(f.ended.summary||"")}</span><span class="spacer"></span><button class="btn" data-cmd="orch.reopen" data-args="${A({orch:f.id})}">Reopen</button><button class="btn" data-cmd="orch.closeout" data-args="${A({orch:f.id})}" title="Stops its background sessions and removes clean worktrees">Close out</button></div>`).join("")}</div>`:""):"",
    loose:((loose.length||shells.length)?`<div class="loose">${shells.map(shellTile).join("")}${loose.map(tile).join("")}</div>`:`<p class="empty">No other sessions running.</p>`)+closedList()}};
}

// Sessions the person stopped or closed: off the wall, never deleted; Resume brings one back.
function closedList(){
  const c=D().closed||[];if(!c.length)return "";
  const head=`<p class="desc" style="margin-top:12px"><button class="back" style="margin:0" data-cmd="closed.toggle">${c.length} closed · ${S.closed?"hide":"show"}</button></p>`;
  if(!S.closed)return head;
  return head+`<div class="rows">${c.slice().reverse().map(x=>`<div class="rowdone"><strong>${esc(x.name||x.session.slice(0,8))}</strong><span>${esc(x.cwd||"")} · closed ${clock(x.ts)}</span><span class="spacer"></span><button class="btn" data-cmd="session.reopen" data-args="${A({session:x.session})}">Resume</button></div>`).join("")}</div>`;
}

function orchView(){
  const o=byId(S.orch);
  if(!o)return{skel:`<div class="view"><button class="btn home" data-cmd="dashboard.show">← Cockpit</button><p class="empty" style="margin-top:16px">${S.orch?"Starting "+esc(S.orch)+"…":"No orchestration."}</p></div>`,parts:{}};
  const m=o.members.find(x=>x.address===S.focus)||o.members.find(x=>x.address===o.lead)||o.members[0];
  S.focus=m.address;
  const w=windowOf(m),others=o.members.filter(x=>x!==m),asks=humanAsks(o);
  const lead=o.members.find(x=>x.address===o.lead);
  return{wid:w.wid,theme:colorOf(m.project),big:S.max,
   skel:`<div class="view" style="--accent:${o.accent};display:grid;gap:16px">
    <div class="hero" data-part="hero"></div>
    <div class="tabs" data-part="tabs"></div>
    <div class="stage" data-max="${S.max}">
     <div class="win" style="${pc(m.project)}"><div data-part="winbar"></div><div data-part="winbody"></div></div>
     <div class="side" data-part="side"></div></div></div>`,
   parts:{
    hero:`<div><button class="home" data-cmd="dashboard.show">← Cockpit</button><h2>${esc(o.title)}</h2><p>${esc(o.description)}</p>
      <p class="meta">${esc(o.id)} · led by ${esc(lead?label(o,lead):o.lead)} · max wait ${dur(o.max_wait)} · ${esc((HEALTH[o.health]||[0,o.health])[1])}${["stalled","paused"].includes(o.health)?` · <button class="back" style="margin:0" data-cmd="orch.wake" data-args="${A({orch:o.id})}">Wake it</button>`:""}${o.health==="received"?` · <button class="back" style="margin:0" data-cmd="orch.go" data-args="${A({orch:o.id})}">▶ Start</button>`:""}${o.health!=="finished"?` · <button class="back" style="margin:0" data-cmd="orch.done" data-args="${A({orch:o.id})}" title="Moves it to Finished; stops nothing">Mark done</button>`:` · <button class="back" style="margin:0" data-cmd="orch.reopen" data-args="${A({orch:o.id})}">Reopen</button>`}</p></div>
      <div class="inset">${meter(o)}<p class="note">${noteOf(o)} <small>· last activity ${ago(o.quiet_seconds)}</small></p></div>`,
    tabs:o.members.map(x=>chip(o,x,x===m)).join("")+`<kbd>⌘1–9 switch</kbd><kbd>⌘[ back</kbd>`,
    winbar:winbar(label(o,m),`${m.role} · ${m.harness==="claude"||!m.harness?"Claude Code":m.harness}${m.progress!=null?" · "+m.progress+"%":""}${m.status?" · "+m.status:""}`,m.state,
      m.done||o.health==="finished"||m.address===o.lead?null:["member.stop",{orch:o.id,member:m.address},"Stop"]),
    winbody:w.wid?`<div class="term-slot" id="slot"></div>`:panel(w),
    side:`${asks.length?`<div><h3 class="sec">Questions for you</h3><div class="rows">${asks.map(askBox).join("")}</div></div>`:""}
     <div><h3 class="sec">Agents</h3><div class="rows">${others.map(x=>`<button class="mcard" style="${pc(x.project)}" data-cmd="window.focus" data-args="${A({orch:o.id,member:x.address})}"><span class="top"><strong>${esc(label(o,x))}</strong><span class="state" data-state="${x.state}"><span class="dot"></span>${STATE_LABEL[x.state]||x.state}</span></span><span>${x.progress!=null?`<b>${x.progress}%</b> · `:""}${esc(x.paused?"Paused: "+x.paused.reason:x.done?x.done.summary:x.status||"")}</span><span class="last">${esc(lastLines(x))}</span></button>`).join("")||`<p class="desc">One agent in this orchestration.</p>`}</div></div>
     <div><h3 class="sec">Timeline</h3><div class="tl">${o.timeline.slice().reverse().map(r=>`<div class="row"><span class="t">${clock(r.ts)}</span><span class="k" data-k="${r.kind}">${esc(r.kind)}</span><span>${esc(r.text)}<br><span class="route">${esc(r.from||"")}${r.to?" → "+esc(r.to):""}</span></span></div>`).join("")||`<p class="desc">Nothing yet.</p>`}</div></div>`}};
}

function singleView(){
  let name,sub,state,w,theme,close=null;
  if(S.window){
    const sh=D().shells.find(x=>x.window===S.window);
    // A shell just opened is listed by the next state push, a moment later.
    if(!sh)return{skel:`<div class="view"><button class="btn home" data-cmd="dashboard.show">← Cockpit</button><p class="empty" style="margin-top:16px">Opening the shell…</p></div>`,parts:{}};
    name="Shell";sub=sh.cwd;w={wid:sh.window};theme=colorOf(sh.project);close=["window.close",{window:sh.window},"Close"];
  }else{
    const s=D().sessions.find(x=>x.session===S.session);
    if(!s)return{skel:`<div class="view"><button class="btn home" data-cmd="dashboard.show">← Cockpit</button><p class="empty" style="margin-top:16px">That session is no longer running.</p></div>`,parts:{}};
    name=s.name||s.session.slice(0,8);sub=`${s.project} · ${s.kind==="background"?"Background":hostOf(s)}`;state=s.state;theme=colorOf(s.project);
    w=s.kind==="background"?{wid:"claude:"+s.session}:{title:"Open in "+hostOf(s),text:`Bring it here: ${endIn(hostOf(s))}, and it continues here.`,cmd:["session.bring","Bring here"],args:{session:s.session,cwd:s.cwd,harness:s.harness},show:s.session,host:hostOf(s)};
  }
  return{wid:w.wid,theme,big:S.max,
   skel:`<div class="view" style="display:grid;gap:16px;--accent:var(--line)"><div><button class="btn home" data-cmd="dashboard.show">← Cockpit</button></div>
    <div class="stage" data-max="true"><div class="win" style="--pbg:${theme.bg};--pfg:${theme.fg}"><div data-part="winbar"></div><div data-part="winbody"></div></div></div></div>`,
   parts:{winbar:winbar(name,sub,state,close,true),winbody:w.wid?`<div class="term-slot" id="slot"></div>`:panel(w)}};
}

function render(){
  const v=build(),app=$("#app");
  if(app._skel!==v.skel){app.innerHTML=v.skel;app._skel=v.skel}
  const active=document.activeElement;
  for(const [k,html] of Object.entries(v.parts)){
    const el=app.querySelector(`[data-part="${k}"]`);
    if(!el||el._html===html)continue;
    if(active&&el.contains(active)&&active.matches("input,textarea,select")&&active.value)continue;   // never wipe what the person is typing
    el.innerHTML=html;el._html=html;
  }
  placeTerm(v.wid,v.theme||NEUTRAL,!!v.big);
  topbar();overlay();
  if(typeof voiceView==="function"){voiceView();strip()}
  $("#log").innerHTML="Command log (🎙 = by voice): <b>"+esc(LOG[0]||"nothing yet. Click anything.")+"</b>";
}

function topbar(){
  $("#offline").hidden=S.online;
  if(!D())return;
  const n=D().orchestrations.reduce((t,o)=>t+humanAsks(o).filter(a=>a.blocking).length+o.members.filter(m=>m.state==="blocked"&&!humanAsks(o).some(a=>a.blocking&&a.from===m.address)).length,0)
    +D().sessions.filter(s=>s.state==="blocked").length;
  $("#needs").textContent=n+" need"+(n===1?"s":"")+" you";$("#needs").hidden=!n;
  const a=D().awake;
  let html=a.awake?`Mac awake until ${clock(a.until)} · ${esc(a.leases[0].address)}: ${esc(a.leases[0].reason)}${a.leases.length>1?` +${a.leases.length-1}`:""} <button data-cmd="awake.sleep">let it sleep</button>`
    :a.wakes.length?`Next wake ${clock(a.wakes[0].at)} · ${esc(a.wakes[0].reason)}`:"Mac may sleep";
  if(a.problem)html+=` <span title="${esc(a.problem)}">⚠</span>`;
  if($("#awake")._html!==html){$("#awake").innerHTML=html;$("#awake")._html=html}
  const lid=$("#lid");lid.setAttribute("aria-pressed",String(!!a.lid_mode));
  lid.textContent=a.lid_mode?"Lid can close":"Lid mode off";
}

// ----- Commands ---------------------------------------------------------------------------

// Typed arguments. `choices` names the kind of thing an argument picks (orch, member, session, ask, shell,
// project); the server fills in the live choices for GET /api/commands. voice:false keeps a command that is hard
// to undo off voice: one misheard utterance must not run it.
const arg=(name,type,description,more)=>({name,type,description,...more});
const ORCH=arg("orch","string","The orchestration, by id",{choices:"orch"});
const SESSION=arg("session","string","The session, by id",{choices:"session"});
const SHELL=arg("window","string","The shell window",{choices:"shell"});

const COMMANDS={
 "dashboard.show":{title:"Back to the cockpit",run(){S.view="wall";S.max=false}},
 "orch.open":{title:"Open an orchestration",args:[ORCH],run(a){const o=byId(a.orch);if(!o)return"no orchestration "+a.orch;
   S.view="orch";S.orch=o.id;S.max=false;const b=o.members.find(m=>m.state==="blocked");S.focus=(b||o.members.find(m=>m.address===o.lead)||o.members[0]).address}},
 "window.focus":{title:"Focus an agent's window",args:[ORCH,arg("member","string","The agent, by address",{choices:"member"})],run(a){S.view="orch";S.orch=a.orch;S.focus=a.member}},
 "window.maximize":{title:"Maximize the focused window",run(){S.max=true}},
 "window.restore":{title:"Restore the focused window",run(){S.max=false}},
 "window.reattach":{title:"Reattach the focused window",run(){if(T.term){termMsg(null);connectTerm()}}},
 "session.open":{title:"Open a session's window",args:[SESSION],run(a){S.view="session";S.session=a.session;S.window=null;S.max=true}},
 "shell.open":{title:"Open a shell",args:[arg("cwd","string","The folder to start in; empty means home",{optional:true})],async run(a){const r=await act("shell.open",{cwd:a.cwd||""});if(!r)return"failed";S.view="session";S.window=r.window;S.session=null;S.max=true;refresh()}},
 "shell.show":{title:"Show a shell",args:[SHELL],run(a){S.view="session";S.window=a.window;S.session=null;S.max=true}},
 "window.close":{title:"Close a shell",voice:false,args:[SHELL],async run(a){await act("window.close",a);S.view="wall";S.window=null}},
 "ask.answer":{title:"Answer a question",args:[arg("ask","integer","The question",{choices:"ask"}),arg("text","string","The answer: one of its choices, or free text")],async run(a){const r=await act("ask.answer",a);return r?"answered; message "+r.message:"failed"}},
 "ask.dismiss":{title:"Dismiss a question: close it without an answer; the agent goes on with its own judgment",voice:false,args:[arg("ask","integer","The question",{choices:"ask"})],async run(a){const r=await act("ask.dismiss",a);return r?"dismissed; message "+r.message:"failed"}},
 "needs.next":{title:"Go to the next thing that needs you",run(){
   for(const o of D().orchestrations){const m=o.members.find(x=>x.state==="blocked")||o.members.find(x=>humanAsks(o).some(q=>q.blocking&&q.from===x.address));
     if(m){S.view="orch";S.orch=o.id;S.focus=m.address;S.max=false;return}}
   const s=D().sessions.find(x=>x.state==="blocked");if(s)return COMMANDS["session.open"].run({session:s.session})}},
 "orch.new":{title:"New orchestration",run(){S.dlg=true;S.pal=false}},
 "orch.start":{title:"Start an orchestration",voice:false,args:[arg("title","string","A short title"),
   arg("description","string","What it is for"),arg("lead","string","The lead's project",{choices:"project"}),
   arg("members","array","The other projects",{choices:"project"}),arg("maxWait","string","How long an agent waits for an answer, like 30m",{optional:true}),
   arg("permissionMode","string","Permission mode for the agents",{enum:MODES.map(m=>m[0]),optional:true})],async run(a){
   toast("Starting the lead in "+a.lead+"…");const r=await act("orch.start",a);if(!r)return"failed";
   S.dlg=false;S.view="orch";S.orch=r.orch;S.focus=r.lead;S.max=false}},
 "orch.wake":{title:"Wake an orchestration's stopped and paused agents",args:[ORCH],async run(a){await act("orch.wake",a)}},
 "orch.closeout":{title:"Close out a finished orchestration",voice:false,args:[ORCH],async run(a){await act("orch.closeout",a)}},
 "session.resume":{title:"Resume a stopped session",args:[SESSION],async run(a){const r=await act("session.resume",a);if(r)toast("Resuming… it opens here in a few seconds.")}},
 "session.bring":{title:"Bring a session open in another app here",args:[SESSION],async run(a){const r=await act("session.bring",a);if(r)toast(r.note||"End it where it is open; it continues here once it has ended.")}},
 "orch.done":{title:"Mark an orchestration done (moves it to Finished; stops nothing)",args:[ORCH,arg("summary","string","A note for Finished",{optional:true})],async run(a){const r=await act("orch.done",a);if(r)toast("Marked done. Reopen is on its row under Finished.")}},
 "orch.reopen":{title:"Reopen a finished orchestration",args:[ORCH],async run(a){await act("orch.reopen",a)}},
 "orch.go":{title:"Start a received orchestration (its agents do the work they planned)",args:[ORCH],async run(a){const r=await act("orch.go",a);if(r)toast("Started. "+(r.notes||[]).join("; "))}},
 "member.done":{title:"Mark an agent in an orchestration done",args:[ORCH,arg("member","string","The agent, by address",{choices:"member"})],async run(a){await act("member.done",a)}},
 "member.stop":{title:"Stop an agent in an orchestration and keep it stopped (nothing wakes it until it is resumed)",args:[ORCH,arg("member","string","The agent, by address",{choices:"member"})],async run(a){await act("member.stop",a)}},
 "session.stop":{title:"Stop one or more sessions (a loose one moves to Closed, where Resume brings it back)",args:[arg("sessions","array","The sessions, by id",{choices:"session"})],async run(a){const r=await act("session.stop",a);if(r)toast(`Stopped ${r.stopped.length}. Resume is under Closed.`)}},
 "session.done":{title:"Done with one or more loose sessions: stop them and move them to Closed",args:[arg("sessions","array","The sessions, by id",{choices:"session"})],async run(a){const r=await act("session.done",a);if(r)toast(`Closed ${r.stopped.length}. Resume is under Closed.`)}},
 "session.reopen":{title:"Resume a closed session",args:[arg("session","string","The closed session, by id",{choices:"closed"})],async run(a){const r=await act("session.reopen",a);if(r)toast("Resuming… it shows on the wall in a few seconds.")}},
 "session.track":{title:"Track a loose session as a one-agent orchestration",args:[SESSION],async run(a){const r=await act("session.track",a);if(r){S.view="orch";S.orch=r.orch;S.focus=r.lead;S.max=false}}},
 "closed.toggle":{title:"Show or hide closed sessions",run(){S.closed=!S.closed}},
 "finished.toggle":{title:"Show or hide finished orchestrations",voice:false,run(){S.finished=!S.finished}},
 "session.show":{title:"Show a session in the app it is open in",args:[SESSION],async run(a){await act("session.show",a)}},
 "session.bring.cancel":{title:"Stop waiting to bring a session here",args:[SESSION],async run(a){await act("session.bring.cancel",a)}},
 "member.seat":{title:"Put a session into an orchestration, or in place of one of its agents (that agent's session is stopped)",voice:false,
   args:[ORCH,SESSION,arg("replace","string","The agent it takes over from, by address",{choices:"member",optional:true})],
   async run(a){const r=await act("member.seat",{orch:a.orch,session:a.session,replace:a.replace||""});if(r)toast(r.notes.join(". "))}},
 "lid.toggle":{title:"Turn lid mode on or off",async run(){return COMMANDS["lid.set"].run({on:!D().awake.lid_mode})}},
 "lid.set":{title:"Lid mode on (asks for your fingerprint) or off",args:[arg("on","boolean","On (true) or off (false)")],async run(a){
   if(a.on)toast("Approve lid mode with your fingerprint on the Mac…");
   const r=await act("lid.set",{on:!!a.on});if(r)toast(a.on?"Lid mode on: the lid can close while agents hold the Mac awake.":"Lid mode off.")}},
 "awake.sleep":{title:"Let the Mac sleep (drop every hold and timed wake)",async run(){const r=await act("awake.sleep",{});if(r)toast(r.released.length?"Released: "+r.released.join(", "):"Nothing was holding the Mac awake.")}},
 "palette.open":{title:"Open the command list",run(){S.pal=true;S.dlg=false}},
 "overlay.close":{title:"Close",run(){S.pal=false;S.dlg=false}},
};
window.hq={commands:COMMANDS,run,state:()=>S.data,schema};   // for WebMCP; voice.js adds the mic commands

function schema(){            // what GET /api/commands serves (the server adds live choices)
  return Object.entries(COMMANDS).map(([name,c])=>({name,title:c.title,voice:c.voice!==false,args:c.args||[]}));
}

async function run(name,a={},via){
  const c=COMMANDS[name];if(!c)return;
  let res;
  try{res=await c.run(a)}catch(e){res="failed: "+e.message}
  if(!/^(palette|overlay)\./.test(name))LOG.unshift((via==="voice"?"🎙 ":"")+name+" "+JSON.stringify(a)+" → "+(res||"ok"));
  window.hq.onRun?.(name,a,via);       // voice learns from what the person does right after a voice command
  render();
  if(name==="palette.open")$("#pal-input")?.focus();
  if(name==="orch.new")$("#new-title")?.focus();
  if(name==="window.focus"||name==="session.open"||name==="shell.show")T.term?.focus();
}

function entries(){
  if(!D())return[];
  const e=[["Back to the cockpit","dashboard.show",{}],["New orchestration","orch.new",{}],["Go to the next thing that needs you","needs.next",{}]];
  D().orchestrations.forEach(o=>e.push(["Open "+o.title,"orch.open",{orch:o.id}]));
  if(S.view==="orch"){const o=byId(S.orch);if(o){o.members.forEach(m=>e.push(["Focus "+label(o,m),"window.focus",{orch:o.id,member:m.address}]));e.push(["Wake "+o.title,"orch.wake",{orch:o.id}])}}
  if(S.view!=="wall")e.push(["Maximize the focused window","window.maximize",{}],["Restore the focused window","window.restore",{}]);
  looseSessions().filter(s=>s.kind==="background").forEach(s=>{const n=s.name||s.session.slice(0,8);e.push(["Open session "+n,"session.open",{session:s.session}],["Stop session "+n,"session.stop",{sessions:[s.session]}],["Track session "+n,"session.track",{session:s.session}])});
  looseSessions().filter(s=>s.kind!=="background").forEach(s=>e.push([`Show in ${hostOf(s)}: `+(s.name||s.session.slice(0,8)),"session.show",{session:s.session}]));
  (D().closed||[]).forEach(c=>e.push(["Resume closed session "+(c.name||c.session.slice(0,8)),"session.reopen",{session:c.session}]));
  D().orchestrations.forEach(o=>e.push(["Mark "+o.title+" done","orch.done",{orch:o.id}]));
  D().finished.forEach(o=>e.push(["Reopen "+o.title,"orch.reopen",{orch:o.id}]));
  D().projects.filter(p=>p.path).forEach(p=>e.push(["Open a shell in "+p.repo,"shell.open",{cwd:p.path}]));
  e.push([D().awake.lid_mode?"Turn lid mode off":"Turn lid mode on","lid.set",{on:!D().awake.lid_mode}],["Let the Mac sleep","awake.sleep",{}],[window.hq.voice&&window.hq.voice.on?"Turn the mic off":"Turn the mic on","mic.toggle",{}]);
  return e;
}
const palList=q=>entries().filter(([l,c])=>(l+" "+c).toLowerCase().includes(q.toLowerCase())).map(([l,c,a])=>`<button data-cmd="${c}" data-args="${A(a)}" data-close="1"><span>${esc(l)}</span><code>${c} ${esc(JSON.stringify(a))}</code></button>`).join("")||`<p class="desc">No command matches.</p>`;
const palette=()=>`<div class="sheet" role="dialog" aria-label="Commands"><input class="field" id="pal-input" placeholder="Type a command. Later, say it." autocomplete="off"><div class="pal-list" id="pal-list">${palList("")}</div></div>`;
function dialog(){
  const ps=D().projects.filter(p=>p.path);
  return `<form class="sheet form" id="new-form" role="dialog" aria-label="New orchestration"><h2>New orchestration</h2>
  <label>Title<input class="field" id="new-title" required placeholder="Add New button"></label>
  <label>Description<textarea id="new-desc" rows="2" required placeholder="What gets built, in a sentence"></textarea></label>
  <label>Lead project (a new session starts there and runs the orchestration)<select id="new-lead">${ps.map(p=>`<option>${esc(p.repo)}</option>`).join("")}</select></label>
  <div class="checks"><span class="desc">Members (the lead briefs and launches each, in its own worktree)</span>${ps.map(p=>`<label style="${pc(p.repo)}"><input type="checkbox" value="${esc(p.repo)}"> ${esc(p.repo)}</label>`).join("")}</div>
  <label>Harness<select id="new-harness"><option value="claude">Claude Code</option><option disabled>Codex (later)</option><option disabled>Cursor (later)</option></select></label>
  <label>Permission mode for the lead<select id="new-mode">${MODES.map(([v,l])=>`<option value="${v}">${l}</option>`).join("")}</select></label>
  <label>Max wait for a reply<select id="new-wait"><option>1h</option><option>30m</option><option>2h</option></select></label>
  <div class="actions"><button type="button" class="btn" data-cmd="overlay.close">Cancel</button><button class="btn primary">Start</button></div></form>`;
}
function overlay(){
  const o=$("#overlay"),want=S.pal?"pal":S.dlg?"dlg":"";
  if(o._want!==want){o.innerHTML=S.pal?palette():S.dlg?dialog():"";o._want=want}
  o.hidden=!want;
}

// ----- Input --------------------------------------------------------------------------------

document.addEventListener("click",e=>{
  if(e.target.id==="overlay")return run("overlay.close");
  const el=e.target.closest("[data-cmd]");if(!el)return;
  e.preventDefault();
  if(el.dataset.close)S.pal=false;
  run(el.dataset.cmd,JSON.parse(el.dataset.args||"{}"));
});
document.addEventListener("submit",e=>{
  e.preventDefault();const f=e.target;
  if(f.dataset.ask){const i=f.querySelector("input"),v=i.value.trim();if(v){i.value="";run("ask.answer",{ask:+f.dataset.ask,text:v})}}
  else if(f.id==="new-form")run("orch.start",{title:$("#new-title").value.trim(),description:$("#new-desc").value.trim(),lead:$("#new-lead").value,
    members:[...f.querySelectorAll("input[type=checkbox]:checked")].map(c=>c.value),maxWait:$("#new-wait").value,
    permissionMode:$("#new-mode").value,harness:$("#new-harness").value});
});
// Drag a session card onto an orchestration to add it, or onto one of its agents to replace that agent.
document.addEventListener("dragstart",e=>{const t=e.target.closest&&e.target.closest("[data-session]");if(t){e.dataTransfer.setData("text/hq-session",t.dataset.session);e.dataTransfer.effectAllowed="move"}});
const dropAt=e=>{const c=e.target.closest&&e.target.closest("[data-orch]");return c?{card:c,member:e.target.closest("[data-member]")}:null};
const unmark=()=>document.querySelectorAll(".drop").forEach(x=>x.classList.remove("drop"));
document.addEventListener("dragover",e=>{const d=dropAt(e);if(!d||!e.dataTransfer.types.includes("text/hq-session"))return;e.preventDefault();unmark();(d.member||d.card).classList.add("drop")});
document.addEventListener("dragleave",e=>{if(!e.relatedTarget||!e.currentTarget.contains(e.relatedTarget))unmark()});
document.addEventListener("dragend",unmark);
document.addEventListener("drop",e=>{const d=dropAt(e),sid=e.dataTransfer.getData("text/hq-session");unmark();if(!d||!sid)return;e.preventDefault();
  run("member.seat",{orch:d.card.dataset.orch,session:sid,replace:d.member?d.member.dataset.member:""})});
document.addEventListener("input",e=>{if(e.target.id==="pal-input")$("#pal-list").innerHTML=palList(e.target.value)});
document.addEventListener("keydown",e=>{
  const mod=e.metaKey;
  if(mod&&(e.key==="k"||e.key==="K")){e.preventDefault();e.stopPropagation();run(S.pal?"overlay.close":"palette.open")}
  else if(mod&&e.key==="["){e.preventDefault();e.stopPropagation();run(S.pal||S.dlg?"overlay.close":S.max&&S.view==="orch"?"window.restore":"dashboard.show")}
  else if(mod&&/^[1-9]$/.test(e.key)&&S.view==="orch"){const o=byId(S.orch),m=o&&o.members[+e.key-1];if(m){e.preventDefault();e.stopPropagation();run("window.focus",{orch:o.id,member:m.address})}}
  else if(e.key==="Escape"&&(S.pal||S.dlg)){e.preventDefault();run("overlay.close")}
  else if(e.key==="Enter"&&e.target.id==="pal-input"){const b=$("#pal-list button");if(b)b.click()}
},true);

render();
connectState();
