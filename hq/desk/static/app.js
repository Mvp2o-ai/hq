"use strict";
// CLI Cockpit. State comes from the desk server (pushed every 2 s); the page never invents it.
// Every action is a named command in COMMANDS: clicks, keys and the palette all call run(), and
// voice (Needle) will call the same list. Only the focused window is a live terminal.

const STATE_LABEL={working:"Working",blocked:"Needs you",idle:"Idle",paused:"Paused",done:"Stood down",stopped:"Stopped",unknown:"Unknown"};
// The harnesses hq lists, from the server ({name, title, default, launch}): what each is called, and which can start
// a new agent here.
const harnesses=()=>(S.data&&S.data.harnesses)||[];
const harnessTitle=n=>(harnesses().find(h=>h.name===n)||{}).title||n||"";
function modelPicker(id,lead,provider,model){
  let custom=false;
  const options=harnesses().flatMap(h=>{
    const current=h.launch&&(provider?h.name===provider:h.default);
    const preferred=lead?h.lead_model:null;
    const suggestions=h.suggested_models;
    const option=(value,label,m,selected,other=false)=>`<option value="${esc(value)}" data-provider="${esc(h.name)}" data-model="${esc(m)}"${other?" data-other":""}${selected?" selected":""}${h.launch?"":" disabled"}>${esc(h.title)} · ${esc(label)}${h.launch?"":" (not installed)"}</option>`;
    const list=[];
    if(!lead||preferred)list.push(option(`${h.name}/default`,preferred?`${preferred} (default)`:"Provider setting",preferred,current&&(!model||model===preferred)));
    for(const m of suggestions)if(m!==preferred)list.push(option(`${h.name}/model/${m}`,m,m,current&&model===m));
    const useOther=current&&!!model&&model!==preferred&&!suggestions.includes(model);
    custom=custom||useOther;
    list.push(option(`${h.name}/other`,"Other model…",null,useOther,true));
    return list;
  });
  return `<label>${lead?"Lead":"Worker"} model<select required id="${id}" data-model-picker><option value="">Choose provider and model</option>${options.join("")}</select></label>
    <label ${custom?"":"hidden"}>Model ID<input class="field" id="${id}-custom" value="${esc(custom?model:"")}" ${custom?"required":""}></label>`;
}
function workerTag(name,label){
  const choices=ACTIONS["member.launch"].args.find(a=>a.name===name).enum;
  return `<label>${label}<select id="${name}"><option value="">Unspecified</option>${choices.map(v=>`<option>${esc(v)}</option>`).join("")}</select></label>`;
}
function selection(id){
  const select=$(id);
  const choice=select.selectedOptions[0]?.dataset;
  return {harness:choice?.provider,model:choice?.other!==undefined?$(id+"-custom").value:choice?.model||undefined};
}
const HEALTH={"active":["active","Active"],"needs you":["needs","Needs you"],"paused":["paused","Paused"],"stalled":["stalled","Stalled"],"finished":["done","Finished"],"received":["received","Received"]};
const NEUTRAL={bg:"#1b2331",fg:"#e8edf4",cursor:"#e8edf4"};
const MODES=[["","The harness's own setting"],["manual","Ask before edits"],["acceptEdits","Accept edits"],["auto","Auto"],["bypassPermissions","Bypass permissions"],["plan","Plan"]];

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

// Session ids agents write in text ("claude attach 62ab5ab9", "(ffb9bd32)", a full id) link to that session: its
// agent in the orchestration the text belongs to, else in any orchestration it is in, else its own window. An id
// no session has (a commit, say) stays text.
const SID=/\b[0-9a-f]{8}(?:-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})?\b/g;
function sessionAt(id,orch){
  if(!D())return null;
  for(const o of [byId(orch),...D().orchestrations,...D().finished].filter(Boolean)){
    const m=o.members.find(x=>x.session&&x.session.startsWith(id));if(m)return{orch:o.id,member:m.address};
  }
  const s=(D().sessions||[]).filter(x=>x.session.startsWith(id));
  return s.length===1?{session:s[0].session}:null;
}
const goto=t=>[t.session?"session.open":"window.focus",t];
function linked(text,orch){
  text=String(text??"");let out="",at=0;
  for(const x of text.matchAll(SID)){
    const t=sessionAt(x[0],orch);if(!t)continue;
    const [cmd,args]=goto(t);
    out+=esc(text.slice(at,x.index))+`<a class="sidlink" href="#session/${x[0]}" data-cmd="${cmd}" data-args="${A(args)}" title="Open this session">${x[0]}</a>`;
    at=x.index+x[0].length;
  }
  return out+esc(text.slice(at));
}
// A page opened at #session/<id> (a link opened in a new tab) goes to that session once state is in.
function followHash(){
  const h=/^#session\/([0-9a-f-]{8,36})$/.exec(location.hash),t=h&&sessionAt(h[1]);if(!t)return;
  history.replaceState(null,"",location.pathname+location.search);run(...goto(t));
}
addEventListener("hashchange",followHash);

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
    S.build=m.state.build;S.data=m.state;showNotes();render();reattachWhenRunning();followHash()};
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
  T.term.registerLinkProvider(termLinks);
  T.term.attachCustomKeyEventHandler(e=>!ourShortcut(e));
  T.term.onData(d=>send({t:"in",d}));
  T.term.onResize(({cols,rows})=>send({t:"resize",cols,rows}));
  T.obs=new ResizeObserver(()=>fitTerm());T.obs.observe($("#slot"));
  T.waiting=false;connectTerm();
  T.term.focus();
}
// Session ids in a window's text (Claude writes "claude attach 62ab5ab9") link like the page's own (linked).
const termLinks={provideLinks(y,cb){
  const line=T.term.buffer.active.getLine(y-1),text=line?line.translateToString(true):"",orch=S.view==="orch"?S.orch:null;
  cb([...text.matchAll(SID)].map(x=>[x,sessionAt(x[0],orch)]).filter(([,t])=>t).map(([x,t])=>({text:x[0],
    range:{start:{x:x.index+1,y},end:{x:x.index+x[0].length,y}},activate:()=>run(...goto(t))})))}};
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
    // A Claude window ends when its session stops (a restart, or someone stopped it). It reattaches when the
    // session list shows the session running again (reattachWhenRunning, on every state push).
    const agent=wid.startsWith("agent:");
    if(agent&&(m.t==="exit"||m.t==="error")){T.waiting=true;termMsg("The session is not running; this window reattaches when it runs again.","Reattach");return}
    if(m.t==="exit")termMsg("This window's program has ended.","Reopen");
    else if(m.t==="error")termMsg(m.text);
  };
  ws.onclose=()=>{if(T.ws===ws&&T.wid===wid)setTimeout(()=>{if(T.ws===ws&&T.wid===wid)connectTerm()},2000)};
}
function sessionRunning(sid){
  const d=D();if(!d)return false;
  const m=[...(d.orchestrations||[]),...(d.finished||[])].flatMap(o=>o.members).find(x=>x.session===sid);
  const live=m?m.live:(d.sessions||[]).find(s=>s.session===sid);
  return !!live&&live.process!=="";      // a stopped session has no process; null: its harness does not say
}
function reattachWhenRunning(){
  if(T.term&&T.waiting&&T.wid.startsWith("agent:")&&sessionRunning(T.wid.slice(6))){T.waiting=false;termMsg(null);connectTerm()}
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
  return (m&&o.members.length>1?`<b>${esc(label(o,m))} ${m.progress}%:</b> `:"")+linked(o.note,o.id)};
const own=m=>m.done?"":m.progress!=null?` · ${m.progress}%`:"";
const healthPill=o=>{const h=HEALTH[o.health]||["active",o.health];return `<span class="health" data-h="${h[0]}">${h[1]}${o.health==="stalled"?" · quiet "+ago(o.quiet_seconds).replace(" ago",""):""}</span>`};
const chip=(o,m,cur)=>`<button class="chip" style="${pc(m.project)}" data-state="${m.state}" data-member="${esc(m.address)}" ${cur?'aria-current="true"':""} data-cmd="window.focus" data-args="${A({orch:o.id,member:m.address})}"><span class="dot"></span>${esc(label(o,m))}<span class="st">${STATE_LABEL[m.state]||m.state}${own(m)}</span></button>`;
const askBox=(a,o)=>`<div class="ask ${a.blocking?"blocking":""}"><span class="who">${a.blocking?"Blocked on you":"Question"} · ${esc(a.from)}</span><p>${linked(a.question,o&&o.id)}</p>
  ${a.choices.length?`<div class="choices">${a.choices.map(c=>`<button class="btn" data-cmd="ask.answer" data-args="${A({ask:a.id,text:c})}">${esc(c)}</button>`).join("")}</div>`:""}
  <form data-ask="${a.id}"><input class="field" placeholder="Type an answer" aria-label="Answer"><button class="btn">Answer</button>${dismissBtn(a)}</form></div>`;
const dismissBtn=a=>`<button type="button" class="btn later" data-cmd="ask.dismiss" data-args="${A({ask:a.id})}" title="Close it without an answer; the agent is told to go on with its own judgment">Dismiss</button>`;
// On a wall card a question is one short row, so a long one never stretches the card; Answer opens the
// orchestration, where the whole question and its choices are.
const ASKS_ON_CARD=2;
const askRow=(o,a)=>`<div class="askrow ${a.blocking?"blocking":""}"><span class="who">${a.blocking?"Blocked on you":"Question"} · ${esc(a.from.split("/")[0])}</span><p title="${esc(a.question)}">${linked(a.question,o.id)}</p>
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
  if(live&&live.kind==="background"&&live.attachable===false){
    const last=lastLines(m);
    return {title:harnessTitle(m.harness)+" · "+(STATE_LABEL[m.state]||m.state),
      text:[live.name,last||"Waiting for the next reply."].filter(Boolean).join("\n"),
      ...(live.failed&&live.process===""?{cmd:["session.resume","Resume and check mail"],
        args:{session:m.session,cwd:m.cwd,harness:m.harness,prompt:"Recover from the previous failed turn. Check unread HQ mail and the worktree before continuing."}}:{})};
  }
  if(live&&live.process==="")return{title:"Session unloaded",text:"Resume the original conversation or continue in a new session.",
    cmd:["session.resume","Resume"],args:{session:m.session,cwd:m.cwd,harness:m.harness}};
  if(live&&(live.attachable||live.kind==="background"))return{wid:"agent:"+m.session};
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
const winbar=(name,sub,state,closeCmd,single,extra)=>`<div class="tb"><strong>${esc(name)}</strong><span>${esc(sub)}</span>${state?`<span class="state" data-state="${state}"><span class="dot"></span>${STATE_LABEL[state]||esc(state)}</span>`:""}<span class="spacer"></span>
  ${extra||""}${closeCmd?`<button data-cmd="${closeCmd[0]}" data-args="${A(closeCmd[1])}">${esc(closeCmd[2])}</button>`:""}${single?"":`<button data-cmd="${S.max?"window.restore":"window.maximize"}">${S.max?"Restore":"Maximize"}</button>`}</div>`;

// How full a member's context is (tokens at its latest turn, from its transcript), and a fresh session that
// catches up from this one's transcript and takes its seat.
const kTokens=n=>n>=1e6?(n/1e6).toFixed(1).replace(/\.0$/,"")+"M":Math.round(n/1e3)+"k";
const contextBar=(o,m)=>`${m.live&&m.live.context!=null?`<span class="ctx" title="Tokens in this session's context at its latest turn">Context ${kTokens(m.live.context)}</span>`:""}<button data-cmd="member.transfer" data-args="${A({orch:o.id,member:m.address})}" title="Choose a provider and continue from this conversation">Continue in new session</button>`;

function lastLines(m){
  if(m.live?.kind!=="background")return "";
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
     <div class="side"><div class="side" data-part="side"></div><div><h3 class="sec">Timeline</h3><div class="tl" data-part="tl"></div></div></div></div></div>`,
   parts:{
    hero:`<div><button class="home" data-cmd="dashboard.show">← Cockpit</button><h2>${esc(o.title)}</h2><p>${esc(o.description)}</p>
      <p class="meta">${esc(o.id)} · led by ${esc(lead?label(o,lead):o.lead)} · max wait ${dur(o.max_wait)} · ${esc((HEALTH[o.health]||[0,o.health])[1])}${["stalled","paused"].includes(o.health)?` · <button class="back" style="margin:0" data-cmd="orch.wake" data-args="${A({orch:o.id})}">Wake it</button>`:""}${o.health==="received"?` · <button class="back" style="margin:0" data-cmd="orch.go" data-args="${A({orch:o.id})}">▶ Start</button>`:""}${o.health!=="finished"?` · <button class="back" style="margin:0" data-cmd="orch.done" data-args="${A({orch:o.id})}" title="Moves it to Finished; stops nothing">Mark done</button>`:` · <button class="back" style="margin:0" data-cmd="orch.reopen" data-args="${A({orch:o.id})}">Reopen</button>`}</p></div>
      <div class="inset">${meter(o)}<p class="note">${noteOf(o)} <small>· last activity ${ago(o.quiet_seconds)}</small></p></div>`,
    tabs:o.members.map(x=>chip(o,x,x===m)).join("")+
      (o.health==="finished"?"":`<button class="btn" data-cmd="member.new" data-args="${A({orch:o.id})}">+ Worker</button>`)+`<kbd>⌘1–9 switch</kbd><kbd>⌘[ back</kbd>`,
    winbar:winbar(label(o,m),`${m.role} · ${harnessTitle(m.harness)}${m.progress!=null?" · "+m.progress+"%":""}${m.status?" · "+m.status:""}`,m.state,
      m.done||o.health==="finished"||m.address===o.lead?null:["member.stop",{orch:o.id,member:m.address},"Stop"],false,
      (o.health==="finished"||m.address===o.lead?"":`<button data-cmd="member.remove" data-args="${A({orch:o.id,member:m.address})}" title="Take this agent out of the orchestration: its session is stopped and it leaves the list; the timeline keeps its work">Remove</button>`)+
      (m.session&&!m.done&&o.health!=="finished"?contextBar(o,m):"")),
    winbody:w.wid?`<div class="term-slot" id="slot"></div>`:panel(w),
    side:`${asks.length?`<div><h3 class="sec">Questions for you</h3><div class="rows">${asks.map(a=>askBox(a,o)).join("")}</div></div>`:""}
     <div><h3 class="sec">Agents</h3><div class="rows">${others.map(x=>`<button class="mcard" style="${pc(x.project)}" data-cmd="window.focus" data-args="${A({orch:o.id,member:x.address})}"><span class="top"><strong>${esc(label(o,x))}</strong><span class="state" data-state="${x.state}"><span class="dot"></span>${STATE_LABEL[x.state]||x.state}</span></span><span>${x.progress!=null?`<b>${x.progress}%</b> · `:""}${esc(x.paused?"Paused: "+x.paused.reason:x.done?x.done.summary:x.status||"")}</span><span class="last">${esc(lastLines(x))}</span></button>`).join("")||`<p class="desc">One agent in this orchestration.</p>`}</div></div>`,
    tl:el=>timeline(el,o.timeline,o.id)}};
}

// The rail's timeline, row by row: a message row holds its MCP Apps view (apphost.js), so rows already shown are
// never rebuilt, only new ones added and gone ones removed.
function timeline(el,rows,orch){
  if(!rows.length){if(!el._empty){el.innerHTML=`<p class="desc">Nothing yet.</p>`;el._empty=true}return}
  if(el._empty){el.innerHTML="";el._empty=false}
  const want=rows.slice().reverse(),keep=new Set(want.map(r=>String(r.seq)));
  for(const row of [...el.children]){
    if(keep.has(row.dataset.seq))continue;
    if(row.dataset.view)HOST.unmount(+row.dataset.seq);
    row.remove();
  }
  const have=new Map([...el.children].map(r=>[r.dataset.seq,r]));
  let prev=null;
  for(const r of want){
    let row=have.get(String(r.seq));
    if(!row){
      row=document.createElement("div");row.className="row";row.dataset.seq=r.seq;
      row.innerHTML=`<span class="t">${clock(r.ts)}</span><span class="k" data-k="${r.kind}">${esc(r.kind)}</span>`
        +(r.view?"":`<span>${linked(r.text,orch)}<br><span class="route">${esc(r.from||"")}${r.to?" → "+esc(r.to):""}</span></span>`);   // the view shows its own route
      if(r.view){row.dataset.view="1";const box=document.createElement("div");box.className="mview";box.textContent=r.text;row.appendChild(box);HOST.watch(box,r.seq)}
      prev?prev.after(row):el.prepend(row);
    }
    prev=row;
  }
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
    w=s.kind==="background"?windowOf({...s,live:s}):{title:"Open in "+hostOf(s),text:`Bring it here: ${endIn(hostOf(s))}, and it continues here.`,cmd:["session.bring","Bring here"],args:{session:s.session,cwd:s.cwd,harness:s.harness},show:s.session,host:hostOf(s)};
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
    if(el&&typeof html==="function"){html(el);continue}       // a part that keeps its own elements (the timeline)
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

// The person's actions come from hq/actions.py, in the page as HQ_ACTIONS: their titles and arguments are written
// once there (read from the CLI where it has the command). An entry here says only what the page does around the call.
const ACTIONS=Object.fromEntries((window.HQ_ACTIONS||[]).map(a=>[a.name,a]));
const server=(name,{before,after,args:shape}={})=>{const s=ACTIONS[name]||{title:name,voice:false,args:[]};
  return{title:s.title,voice:s.voice,args:s.args,async run(a={}){if(before)before(a);const r=await act(name,shape?shape(a):a);return after?after(r,a):undefined}}};
const COMMANDS={
 "dashboard.show":{title:"Back to the cockpit",run(){S.view="wall";S.max=false}},
 "orch.open":{title:"Open an orchestration",args:[ORCH],run(a){const o=byId(a.orch);if(!o)return"no orchestration "+a.orch;
   S.view="orch";S.orch=o.id;S.max=false;const b=o.members.find(m=>m.state==="blocked");S.focus=(b||o.members.find(m=>m.address===o.lead)||o.members[0]).address}},
 "window.focus":{title:"Focus an agent's window",args:[ORCH,arg("member","string","The agent, by address",{choices:"member"})],run(a){S.view="orch";S.orch=a.orch;S.focus=a.member}},
 "window.maximize":{title:"Maximize the focused window",run(){S.max=true}},
 "window.restore":{title:"Restore the focused window",run(){S.max=false}},
 "window.reattach":{title:"Reattach the focused window",run(){if(T.term){T.waiting=false;termMsg(null);connectTerm()}}},
 "session.open":{title:"Open a session's window",args:[SESSION],run(a){S.view="session";S.session=a.session;S.window=null;S.max=true}},
 "shell.open":{title:"Open a shell",args:[arg("cwd","string","The folder to start in; empty means home",{optional:true})],async run(a){const r=await act("shell.open",{cwd:a.cwd||""});if(!r)return"failed";S.view="session";S.window=r.window;S.session=null;S.max=true;refresh()}},
 "shell.show":{title:"Show a shell",args:[SHELL],run(a){S.view="session";S.window=a.window;S.session=null;S.max=true}},
 "window.close":{title:"Close a shell",voice:false,args:[SHELL],async run(a){await act("window.close",a);S.view="wall";S.window=null}},
 "ask.answer":server("ask.answer",{after:r=>r?"answered; message "+r.message:"failed"}),
 "ask.dismiss":server("ask.dismiss",{after:r=>r?"dismissed; message "+r.message:"failed"}),
 "needs.next":{title:"Go to the next thing that needs you",run(){
   for(const o of D().orchestrations){const m=o.members.find(x=>x.state==="blocked")||o.members.find(x=>humanAsks(o).some(q=>q.blocking&&q.from===x.address));
     if(m){S.view="orch";S.orch=o.id;S.focus=m.address;S.max=false;return}}
   const s=D().sessions.find(x=>x.state==="blocked");if(s)return COMMANDS["session.open"].run({session:s.session})}},
 "orch.new":{title:"New orchestration",run(){S.dlg=true;S.pal=false}},
 "orch.start":server("orch.start",{before:a=>toast("Starting the lead in "+a.lead+"…"),after(r){if(!r)return"failed";S.dlg=false;S.view="orch";S.orch=r.orch;S.focus=r.lead;S.max=false}}),
 "orch.wake":server("orch.wake"),
 "orch.closeout":server("orch.closeout"),
 "session.resume":server("session.resume",{after(r){if(r)toast("Session resumed.")}}),
 "session.bring":server("session.bring",{after(r){if(r)toast(r.note||"End it where it is open; it continues here once it has ended.")}}),
 "orch.done":server("orch.done",{after(r){if(r)toast("Marked done. Reopen is on its row under Finished.")}}),
 "orch.reopen":server("orch.reopen"),
 "orch.go":server("orch.go",{after(r){if(r)toast("Started. "+(r.notes||[]).join("; "))}}),
 "leads.message":server("leads.message",{after(r){if(r)toast((r.sent.length?"Sent to "+r.sent.join(", ")+". ":"")+(r.notes||[]).join(". "))}}),
 "member.done":server("member.done"),
 "member.new":{title:"Add worker",voice:false,args:[ORCH],run(a){S.pal=false;S.dlg={add:a.orch}}},
 "member.launch":server("member.launch",{after(r){if(r){S.dlg=false;S.focus=r.member}}}),
 "member.transfer":{title:"Choose a provider for a fresh session",voice:false,args:[ORCH,arg("member","string","Agent address",{choices:"member"})],
   run(a){const m=byId(a.orch)?.members.find(x=>x.address===a.member);if(!m?.session)return "No session to transfer";
     S.pal=false;S.dlg={orch:a.orch,member:m.address,session:m.session,provider:m.harness,model:m.model,lead:m.address===byId(a.orch).lead,cwd:m.cwd,interactive:m.live?.kind==="interactive"}}},
 "member.continue":server("member.continue",{after(r,a){
   if(S.dlg&&S.dlg.session===a.session){if(r)S.dlg=false;else {S.dlg.busy=false;$("#overlay")._want=null}}
   if(r)toast((r.notes||[]).join(". "))}}),
 "member.stop":server("member.stop",{after(r){if(r)toast((r.notes||[]).join(". "))}}),
 "member.remove":server("member.remove",{after(r){if(r)toast((r.notes||[]).join(". "))}}),
 "session.stop":server("session.stop",{after(r){if(r)toast(`Stopped ${r.stopped.length}. Resume is under Closed.`)}}),
 "session.done":server("session.done",{after(r){if(r)toast(`Closed ${r.stopped.length}. Resume is under Closed.`)}}),
 "session.reopen":server("session.reopen",{after(r){if(r)toast("Resuming… it shows on the wall in a few seconds.")}}),
 "session.track":server("session.track",{after(r){if(r){S.view="orch";S.orch=r.orch;S.focus=r.lead;S.max=false}}}),
 "closed.toggle":{title:"Show or hide closed sessions",run(){S.closed=!S.closed}},
 "finished.toggle":{title:"Show or hide finished orchestrations",voice:false,run(){S.finished=!S.finished}},
 "session.show":server("session.show"),
 "session.bring.cancel":server("session.bring.cancel"),
 "member.seat":server("member.seat",{args:a=>({orch:a.orch,session:a.session,replace:a.replace||""}),after(r){if(r)toast(r.notes.join(". "))}}),
 "lid.toggle":{title:"Turn lid mode on or off",async run(){return COMMANDS["lid.set"].run({on:!D().awake.lid_mode})}},
 "lid.set":server("lid.set",{args:a=>({on:!!a.on}),before(a){if(a.on)toast("Approve lid mode with your fingerprint on the Mac…")},after(r,a){if(r)toast(a.on?"Lid mode on: the lid can close while agents hold the Mac awake.":"Lid mode off.")}}),
 "awake.sleep":server("awake.sleep",{args:()=>({}),after(r){if(r)toast(r.released.length?"Released: "+r.released.join(", "):"Nothing was holding the Mac awake.")}}),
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
  if(name==="member.transfer")$("#transfer-provider")?.focus();
  if(name==="orch.new")$("#new-title")?.focus();
  if(name==="window.focus"||name==="session.open"||name==="shell.show")T.term?.focus();
  return res;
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
function transferDialog(d){
  const source=harnessTitle(d.provider);
  return `<form class="sheet form" id="transfer-form" role="dialog" aria-label="Continue in new session">
    <h2>Continue in new session</h2>
    <div class="source"><strong>${esc(source)}</strong><code>${esc(d.session)}</code><code>${esc(d.cwd||"")}</code></div>
    ${modelPicker("transfer-provider",d.lead,d.destination||d.provider,d.model)}
    <p class="desc">The new agent will read this thread’s transcript and keep the same folder, address and progress.
    ${d.interactive?"The original terminal stays open and gives up this address.":"HQ stops the previous session after the new one starts."}</p>
    <div class="actions"><button type="button" class="btn" data-cmd="overlay.close">Cancel</button>
    <button class="btn primary" ${d.busy?"disabled":""}>${d.busy?"Starting…":"Continue"}</button></div></form>`;
}
function dialog(){
  if(S.dlg?.session)return transferDialog(S.dlg);
  const ps=D().projects.filter(p=>p.path);
  if(S.dlg?.add)return `<form class="sheet form" id="worker-form" role="dialog" aria-label="Launch worker">
    <h2>Launch worker</h2>
    <label>Project<select id="worker-project" required>${ps.map(p=>`<option>${esc(p.repo)}</option>`).join("")}</select></label>
    <label>Short name (required for a second agent in the project)<input class="field" id="worker-name"></label>
    ${modelPicker("worker-model",false)}
    ${workerTag("task_type","Task type")}${workerTag("rationale","Why this model")}
    <label>Brief<textarea id="worker-brief" required rows="4"></textarea></label>
    <div class="actions"><button type="button" class="btn" data-cmd="overlay.close">Cancel</button>
    <button class="btn primary">Launch in worktree</button></div></form>`;
  return `<form class="sheet form" id="new-form" role="dialog" aria-label="New orchestration"><h2>New orchestration</h2>
  <label>Title<input class="field" id="new-title" required placeholder="Add New button"></label>
  <label>Description<textarea id="new-desc" rows="2" required placeholder="What gets built, in a sentence"></textarea></label>
  <label>Lead project (a new session starts there and runs the orchestration)<select id="new-lead">${ps.map(p=>`<option>${esc(p.repo)}</option>`).join("")}</select></label>
  <div class="checks"><span class="desc">Members (the lead briefs and launches each, in its own worktree)</span>${ps.map(p=>`<label style="${pc(p.repo)}"><input type="checkbox" value="${esc(p.repo)}"> ${esc(p.repo)}</label>`).join("")}</div>
  ${modelPicker("new-harness",true)}
  <label>Permission mode for the lead<select id="new-mode">${MODES.map(([v,l])=>`<option value="${v}">${l}</option>`).join("")}</select></label>
  <label>Max wait for a reply<select id="new-wait"><option>1h</option><option>30m</option><option>2h</option></select></label>
  <div class="actions"><button type="button" class="btn" data-cmd="overlay.close">Cancel</button><button class="btn primary">Start</button></div></form>`;
}
function updateModeChoices(){
  const modes=harnesses().find(h=>h.name===selection("#new-harness").harness)?.modes;
  const select=$("#new-mode");
  for(const option of select.options)option.disabled=!!(option.value&&modes?.length&&!modes.includes(option.value));
  if(select.selectedOptions[0]?.disabled)select.value="";
}
document.addEventListener("change",e=>{
  const select=e.target;
  if(!select.hasAttribute("data-model-picker"))return;
  const input=$(`#${select.id}-custom`);
  input.required=select.selectedOptions[0]?.hasAttribute("data-other")||false;
  input.parentElement.hidden=!input.required;
  if(select.id==="new-harness")updateModeChoices();
});
function overlay(){
  const o=$("#overlay"),want=S.pal?"pal":S.dlg?.session?S.dlg.session+":"+!!S.dlg.busy:S.dlg?.add|| (S.dlg?"dlg":"");
  if(o._want!==want){o.innerHTML=S.pal?palette():S.dlg?dialog():"";o._want=want;if($("#new-harness"))updateModeChoices()}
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
  else if(f.id==="transfer-form"&&S.dlg?.session&&!S.dlg.busy){
    const d=S.dlg,{harness,model}=selection("#transfer-provider");
    if(!harness)return;
    d.busy=true;d.destination=harness;d.model=model;f.querySelector(".primary").disabled=true;f.querySelector(".primary").textContent="Starting…";
    run("member.continue",{orch:d.orch,member:d.member,session:d.session,harness,model});
  }
  else if(f.id==="worker-form")run("member.launch",{orch:S.dlg.add,project:$("#worker-project").value,
    task_type:$("#task_type").value||undefined,rationale:$("#rationale").value||undefined,
    name:$("#worker-name").value.trim(),brief:$("#worker-brief").value.trim(),...selection("#worker-model")});
  else if(f.id==="new-form")run("orch.start",{title:$("#new-title").value.trim(),description:$("#new-desc").value.trim(),lead:$("#new-lead").value,
    members:[...f.querySelectorAll("input[type=checkbox]:checked")].map(c=>c.value),maxWait:$("#new-wait").value,
    permissionMode:$("#new-mode").value,...selection("#new-harness")});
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
