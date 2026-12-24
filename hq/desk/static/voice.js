"use strict";
// Cockpit CLI voice, the page's half. The mic runs here: raw audio streams to the server for Deepgram, or Chrome's
// speech recognizer turns it into text here when Deepgram is not set up. /ws/voice segments
// what was said and answers with dictation for the focused window or commands from Needle, which run through
// the same run() as clicks. Loaded after app.js and screen.js (uses S, T, send, run, render, toast, COMMANDS,
// claudeBox).

const V={on:false,ws:null,rec:null,audio:null,settings:null,mode:"dictate",words:"",interim:"",held:"",said:"",status:"",
  offer:null,typed:{},lastView:"",pop:false,popErr:"",lag:null,ringKey:"",ringAt:0,actx:null};

const liveTerm=()=>!!(T.term&&T.ws&&T.ws.readyState===1&&S.view!=="wall"&&T.wid);
const isShell=()=>!!T.wid&&!T.wid.startsWith("claude:");
const where=()=>{if(!liveTerm())return"";if(isShell())return"shell";
  const o=S.view==="orch"&&byId(S.orch),m=o&&o.members.find(x=>x.address===S.focus);return m?label(o,m)+" · "+o.id:"this session"};

// A Claude window's input box as it is on screen now: {text}, or null while Claude shows a menu, a question or
// a panel (where typed words are hotkeys and Enter picks an option). Shells always take words.
function promptBox(){
  if(isShell())return{text:""};
  const t=T.term,b=t.buffer.active,lines=[];
  for(let i=0;i<t.rows;i++){const l=b.getLine(b.baseY+i);lines.push(l?l.translateToString(true):"")}
  const box=claudeBox(lines);
  if(box&&box.text){const c=b.getLine(b.baseY+box.row).getCell(2);if(c&&c.isDim())box.text=""}   // the placeholder
  return box;
}
const MENU="Claude is showing a menu or a question";

function voiceSend(m){if(V.ws&&V.ws.readyState===1)V.ws.send(JSON.stringify(m))}
function voiceView(){                       // called from render(): Needle resolves against what is on screen
  const v=JSON.stringify({view:S.view,orch:S.orch,focus:S.focus,session:S.session,window:S.window,max:S.max});
  if(v!==V.lastView){V.lastView=v;voiceSend({type:"view",...JSON.parse(v)})}
}

function typeInto(text,box){                // plain keys, never bracketed paste (Claude folds pastes into a chip)
  const sp=V.typed[T.wid]||box.text?" ":"";
  send({t:"in",d:sp+text});V.typed[T.wid]=true;
}

function onVoice(m){
  if(m.type==="settings"){
    const was=V.settings&&JSON.stringify([V.settings.provider,V.settings.deepgram]);
    const saved=V.pop&&was!=null;V.settings=m.settings;V.popErr="";
    if(V.on&&was!==JSON.stringify([m.settings.provider,m.settings.deepgram])){stopCapture();startCapture()}   // provider switched in place
    else if(V.on&&!V.rec&&!V.audio)startCapture();
    if(saved){V.pop=false;toast("Voice settings saved.")}
    if(V.pop)voiceSend({type:"learn.status"});
    popover()}
  else if(m.type==="settings.error"){V.popErr=m.text;popover()}
  else if(m.type==="learn"){V.learn=m;const el=$("#vlearn");if(el)el.innerHTML=learnStatus();
    clearTimeout(V.learnPoll);                  // follow a running round while the settings are open
    if(V.pop&&["starting","labelling","training","gating"].includes((m.round||{}).phase))V.learnPoll=setTimeout(()=>voiceSend({type:"learn.status"}),15000)}
  else if(m.type==="lag"){V.lag=m.ms}
  else if(m.type==="interim"){V.interim=m.text}
  else if(m.type==="dictate"){
    const box=liveTerm()&&promptBox();
    if(box){typeInto(m.text,box);V.status=""}
    else{V.held=(V.held?V.held+" ":"")+m.text;          // the wall, or a menu: words wait in the strip for the person
      V.status=liveTerm()?MENU+": words wait here.":""}
  }
  else if(m.type==="submit")COMMANDS["prompt.submit"].run({});
  else if(m.type==="wrong")COMMANDS["voice.wrong"].run(m.meant?{meant:m.meant}:{});   // the fixed phrase: never a command itself
  else if(m.type==="mode"){V.mode=m.mode;V.words=m.words;V.interim=m.interim||""}
  else if(m.type==="note")V.status=m.text;
  else if(m.type==="resolving"){V.mode="resolving";V.said=m.said;V.status=m.via?`Asking ${who(m.via)}…`:""}
  else if(m.type==="nomatch"){                  // nothing is lost: the words wait in the strip, to type or drop
    V.mode="dictate";V.offer=null;V.status="No cockpit command matched"+(m.notes&&m.notes.length?" · "+m.notes.join("; "):"");
    V.held=(V.held?V.held+" ":"")+"Hey cockpit, "+m.said;sound("miss");watch(m.id)}
  else if(m.type==="calls"){
    V.mode="dictate";
    if(m.act)runVoice(m.commands,m.said,m.confidence,m.ms,m.id,m.by,"ran");
    else{V.offer=m;V.status=(m.notes||[]).join("; ")}
  }
  strip();
}

// Learning (voice/training/README.md): each voice command has an id; what happened to it goes back as its outcome: ran,
// picked or dismissed from "Did you mean", or wrong ("that was wrong", or the strip's "wrong?"). What the person does by
// hand in the next minute is kept as raw context ("followed"); a round's judge reads it, no rule here decides it.
const who=n=>({needle:"Needle",claude:"Haiku",cursor:"Cursor",codex:"Codex"})[n]||n;
const FOLLOW_WINDOW=60000;
function outcome(id,what,command,meant){if(id)voiceSend({type:"outcome",id,what,command:command||null,meant:meant||null,
  after:V.last&&V.last.id===id?Date.now()-V.last.at:null})}
function watch(id){V.last=id?{id,at:Date.now(),said:V.said}:null}
window.hq.onRun=(name,args,via)=>{
  if(via==="voice"||!V.last||/^(palette|overlay|voice|mic|closed)\./.test(name))return;
  if(Date.now()-V.last.at<FOLLOW_WINDOW)outcome(V.last.id,"followed",[name,args]);
};

async function runVoice(cmds,said,conf,ms,id,by,what){
  V.offer=null;
  const wid=liveTerm()&&!isShell()?T.wid:null,from=wid&&where(),box=wid&&promptBox();
  for(const [name,args] of cmds){
    if(COMMANDS[name]&&COMMANDS[name].voice===false){V.status=`Not by voice: ${name}. Use a click or the palette.`;strip();return}
    const res=await run(name,args,"voice");
    voiceSend({type:"ran",id,name,args,result:res==null?null:String(res)});
  }
  outcome(id,what);watch(id);
  V.status=`Ran: ${cmds.map(([n,a])=>n+(Object.keys(a).length?" "+Object.values(a).join(" "):"")).join(" · ")}`+
    (said?` ← “${said}”`:"")+(by&&by!=="needle"?` · by ${who(by)}`:"")+(conf!=null?` · ${Math.round(conf*100)}%`:"")+(ms?` · ${ms} ms`:"");
  if(box&&box.text&&T.wid!==wid){              // the words stay in that prompt; say so, so they aren't forgotten
    const n=box.text.split(/\s+/).length;V.status+=` · left ${n} word${n===1?"":"s"} unsent in ${from}`}
  sound("ran");strip();
}

function strip(){
  const el=$("#voice");if(!el)return;
  el.hidden=!V.on;
  const btn=$("#mic");if(btn){btn.textContent=V.on?"Mic on":"Mic off";btn.setAttribute("aria-pressed",String(V.on))}
  if(!V.on)return;
  const key=V.mode==="command"?V.words+"|"+V.interim:"";
  if(key!==V.ringKey){V.ringKey=key;V.ringAt=performance.now()}   // a new word restarts the pause
  const pause=(V.settings&&V.settings.command_pause)||3;
  const ring=`<svg class="vring" viewBox="0 0 20 20" aria-hidden="true" style="--d:${pause}s;animation-delay:-${Math.round(performance.now()-V.ringAt)}ms"><circle cx="10" cy="10" r="8"/></svg>`;
  const chip=V.mode==="command"?`<span class="vchip cmd">${ring}Cockpit…</span>`
    :V.mode==="resolving"?`<span class="vchip cmd">Resolving “${esc(V.said)}”</span>`
    :`<span class="vchip">${!where()?"Listening · words wait here":promptBox()?"Dictating → "+esc(where()):"Menu open in "+esc(where())+" · words wait here"}</span>`;
  const words=V.mode==="command"?`<span class="vw">${esc(V.words)}</span> <span class="vi">${esc(V.interim)}</span>`:`<span class="vi">${esc(V.interim)}</span>`;
  const offer=V.offer?`<span class="voffer">Did you mean: ${esc(V.offer.commands.map(([n,a])=>n+" "+Object.values(a).join(" ")).join(" · "))}`+
    `${V.offer.confidence!=null?" ("+Math.round(V.offer.confidence*100)+"%)":""} <button data-cmd="voice.accept">Run</button> <button data-cmd="voice.dismiss">No</button></span>`:"";
  const held=V.held?`<span class="vheld">Held: “${esc(V.held)}” <button data-cmd="prompt.paste">Type it here</button> <button data-cmd="voice.drop">Drop</button></span>`:"";
  el.innerHTML=`<div class="wrap vrow">${chip}${words}${offer}${held}<span class="spacer"></span><span class="vstatus">${esc(V.status)}</span>${V.last&&V.wrongId!==V.last.id&&/^Ran:/.test(V.status)?` <button class="vwrong" data-cmd="voice.wrong" title="Mark the last voice command wrong, so voice learns">wrong?</button>`:""}<span class="vprov">${esc(provName())}</span></div>`;
}

const useDeepgram=()=>!!(V.settings&&V.settings.provider==="deepgram"&&V.settings.deepgram&&V.settings.deepgram.key);
const provName=()=>V.audio?"Deepgram "+(V.settings.deepgram.model||"")+(V.lag!=null?` · ${V.lag} ms behind`:""):V.rec?"Chrome speech":"";
function startCapture(){V.lag=null;(useDeepgram()?startAudio():Promise.resolve(startRec())).then(()=>strip())}
function stopCapture(){
  if(V.rec){const r=V.rec;V.rec=null;try{r.stop()}catch(_){}}
  stopAudio();
}

// ----- Raw mic audio for Deepgram: 16 kHz mono PCM16 in ~100 ms frames ------------------------------

const WORKLET=`class Pcm extends AudioWorkletProcessor{constructor(){super();this.b=new Int16Array(1600);this.n=0}
 process(ins){const c=ins[0]&&ins[0][0];if(!c)return true;
  for(let i=0;i<c.length;i++){const v=Math.max(-1,Math.min(1,c[i]));this.b[this.n++]=v<0?v*0x8000:v*0x7fff;
   if(this.n===this.b.length){this.port.postMessage(this.b.buffer.slice(0));this.n=0}}
  return true}}
registerProcessor("pcm",Pcm)`;

async function startAudio(){
  try{
    const stream=await navigator.mediaDevices.getUserMedia({audio:{channelCount:1,echoCancellation:true,noiseSuppression:true}});
    const ctx=new AudioContext({sampleRate:16000});
    await ctx.audioWorklet.addModule(URL.createObjectURL(new Blob([WORKLET],{type:"text/javascript"})));
    const node=new AudioWorkletNode(ctx,"pcm");
    node.port.onmessage=e=>{if(V.ws&&V.ws.readyState===1)V.ws.send(e.data)};
    ctx.createMediaStreamSource(stream).connect(node);
    V.audio={stream,ctx,node};
  }catch(e){toast("The mic did not start: "+e.message,true);micOff()}
}
function stopAudio(){
  if(!V.audio)return;
  const a=V.audio;V.audio=null;
  a.stream.getTracks().forEach(t=>t.stop());a.node.disconnect();a.ctx.close();
}

// ----- Chrome's speech recognizer (when Deepgram is not set up) ------------------------------------

function startRec(){
  const R=window.SpeechRecognition||window.webkitSpeechRecognition;
  if(!R){toast("This browser has no speech recognizer. Use Chrome.",true);return false}
  const rec=new R();rec.continuous=true;rec.interimResults=true;rec.lang="en-US";
  rec.onresult=e=>{
    let interim="";
    for(let i=e.resultIndex;i<e.results.length;i++){
      const r=e.results[i];
      if(r.isFinal)voiceSend({type:"transcript",text:r[0].transcript,final:true});
      else interim+=r[0].transcript;
    }
    V.interim=interim;
    if(interim)voiceSend({type:"transcript",text:interim,final:false});
    strip();
  };
  rec.onerror=e=>{if(e.error==="not-allowed"){toast("Chrome blocked the mic for this page.",true);micOff()}};
  rec.onend=()=>{if(V.on&&V.rec===rec)try{rec.start()}catch(_){}};   // Chrome stops after a while; keep it going
  rec.start();V.rec=rec;return true;
}

function voiceSocket(){                      // the mic and the settings popover share one socket
  if(V.ws)return;
  const ws=new WebSocket((location.protocol==="https:"?"wss://":"ws://")+location.host+"/ws/voice");
  V.ws=ws;V.lastView="";
  ws.onopen=()=>voiceView();
  ws.onmessage=e=>onVoice(JSON.parse(e.data));
  ws.onclose=()=>{if(V.ws!==ws)return;V.ws=null;stopCapture();
    if(V.on){V.status="Voice server disconnected; reconnecting…";strip();setTimeout(voiceSocket,1500)}};
}
function micOn(){
  if(V.on)return;
  V.on=true;
  if(V.ws&&V.settings)startCapture();else voiceSocket();   // otherwise capture starts when the settings arrive
  strip();
}
function micOff(){
  V.on=false;stopCapture();
  if(V.ws&&!V.pop){const w=V.ws;V.ws=null;w.close()}
  V.mode="dictate";V.interim="";V.offer=null;strip();
}

// ----- Sounds (off unless the setting is on) ---------------------------------------------------------

function sound(kind){
  if(!V.settings||!V.settings.sounds)return;
  try{
    const c=V.actx||(V.actx=new AudioContext()),o=c.createOscillator(),g=c.createGain(),t=c.currentTime;
    o.frequency.value=kind==="ran"?1320:220;o.type=kind==="ran"?"sine":"triangle";
    const len=kind==="ran"?.05:.22;
    g.gain.setValueAtTime(.08,t);g.gain.exponentialRampToValueAtTime(.0001,t+len);
    o.connect(g).connect(c.destination);o.start(t);o.stop(t+len);
  }catch(_){}
}

// ----- Settings popover ------------------------------------------------------------------------------

const list=v=>(v||[]).join(", ");
const unlist=v=>v.split(",").map(x=>x.trim()).filter(Boolean);
function popover(){
  const el=$("#vpop");if(!el)return;
  el.hidden=!V.pop;if(!V.pop)return;
  const s=V.settings;
  if(!s){el.innerHTML=`<p class="vmuted">Loading…</p>`;return}
  const f=s.followups||{},by=w=>Object.keys(f).filter(k=>f[k]===w),ph=s.phrases||{},said=w=>Object.keys(ph).filter(k=>ph[k]===w);
  const num=(k,label,step,hint)=>`<label>${label}<input class="field" type="number" name="${k}" step="${step}" value="${s[k]}"><small>${hint}</small></label>`;
  const pct=(k,label,hint)=>`<label>${label}<input class="field" type="number" name="${k}" min="0" max="100" step="1" value="${Math.round(s[k]*100)}"><small>${hint}</small></label>`;
  el.innerHTML=`<form id="vform">
   <h3>Voice settings</h3>
   <fieldset><legend>Speech to text</legend>
    <label class="vinline"><input type="radio" name="provider" value="deepgram" ${s.provider==="deepgram"?"checked":""}> Deepgram</label>
    <label class="vinline"><input type="radio" name="provider" value="webspeech" ${s.provider==="webspeech"?"checked":""}> Chrome speech</label>
    <label>Deepgram model<select class="field" name="dgmodel">${["nova-3","nova-2"].map(m=>`<option ${s.deepgram.model===m?"selected":""}>${m}</option>`).join("")}</select></label>
    <label>Deepgram key <small>${s.deepgram.key?"Set. Paste a new one to replace it.":"Not set."}</small>
     <input class="field" type="password" name="dgkey" autocomplete="off" placeholder="${s.deepgram.key?"••••••••":"Paste a key"}"></label>
    ${s.deepgram.key?`<label class="vinline"><input type="checkbox" name="dgclear"> Remove the saved key</label>`:""}
   </fieldset>
   <fieldset><legend>Phrases <small>comma-separated spellings</small></legend>
    <label>Cockpit command trigger<input class="field" name="trigger" value="${esc(list(s.trigger))}"></label>
    <label>Submit phrase<input class="field" name="submit" value="${esc(s.submit)}"></label>
    <label>Repeat the last scroll<input class="field" name="again" value="${esc(list(by("again")))}"></label>
    <label>Scroll a little more<input class="field" name="more" value="${esc(list(by("more")))}"></label>
    <label>The last command was wrong <small>(“…, I meant …” keeps what you meant)</small><input class="field" name="wrong" value="${esc(list(said("wrong")))}"></label>
    <label>Message every lead <small>(the words after it are the message)</small><input class="field" name="message_all" value="${esc(list(said("message_all")))}"></label>
   </fieldset>
   <fieldset><legend>Timing <small>seconds</small></legend>
    ${num("command_pause","Command pause",".5","A command runs this long after the last word")}
    ${num("message_pause","Message pause",".5","A message to every lead goes this long after the last word")}
    ${num("trigger_lapse","Trigger lapse","1","Back to dictation if nothing follows the trigger")}
    ${num("submit_wait","Submit wait",".1","The submit phrase counts if nothing follows it")}
    ${num("followup_window","Follow-up window","1","How long “again” repeats a scroll")}
   </fieldset>
   <fieldset><legend>Confidence <small>percent</small></legend>
    ${pct("threshold","Moving around","Below this, it asks first")}
    ${pct("threshold_effects","Commands with effects","Submit, answer, wake, lid, sleep")}
   </fieldset>
   <fieldset><legend>Learning</legend>
    <label class="vinline"><input type="checkbox" name="fallback" ${s.fallback!=="off"?"checked":""}> Ask Haiku when Needle is unsure <small>(claude -p on your login, about 5 s)</small></label>
    <p class="vmuted">Every command and what you did next is kept in ~/.hq/voice.jsonl, on this Mac. Training a round on them is up to you.</p>
    <label>Cactus key <small>${s.cactus&&s.cactus.key?"Set. Paste a new one to replace it.":"Not set: a round trains on the Cactus platform with it."}</small>
     <input class="field" type="password" name="cactuskey" autocomplete="off" placeholder="${s.cactus&&s.cactus.key?"••••••••":"Paste a key"}"></label>
    <div id="vlearn">${learnStatus()}</div>
   </fieldset>
   <label class="vinline"><input type="checkbox" name="sounds" ${s.sounds?"checked":""}> A tick when a command runs, a low tone when none matched</label>
   ${V.popErr?`<p class="verr" role="alert">${esc(V.popErr)}</p>`:""}
   <div class="vactions"><button type="button" class="btn" data-cmd="voice.settings.close">Cancel</button><button class="btn primary">Save</button></div>
  </form>`;
  $("#vform").onsubmit=e=>{e.preventDefault();saveSettings(new FormData(e.target))};
}
// The learning loop's status and its two actions. A round spends one Cactus platform run, so only this click starts one.
function learnStatus(){
  const l=V.learn;if(!l)return `<p class="vmuted">Loading learning status…</p>`;
  const r=l.round||{},w=l.week||{},busy=["starting","labelling","training","gating"].includes(r.phase);
  const last=r.phase==="done"?(r.promoted?`Round ${r.round}: promoted (${r.why}).`:`Round ${r.round}: kept the old model (${r.why}).`)
    :r.phase==="failed"?`Round ${r.round} failed: ${r.error}`:busy?`Round ${r.round||""}: ${r.phase}…`:"";
  return `<p class="vmuted">${l.labelled} commands labelled · ${l.misses_since} misses since the last round${l.due?" · <b>a round is due</b>":""}<br>
   This week: ${w.commands||0} commands, Needle alone on ${w.needle_alone||0}, Haiku asked on ${w.asked_reasoner||0}, marked wrong ${w.wrong||0}<br>
   Model: ${esc((l.model.model||"").split("/").pop())}${last?"<br>"+esc(last):""}${l.error?`<br><span class="verr">${esc(l.error)}</span>`:""}</p>
   <div class="vactions" style="justify-content:flex-start"><button type="button" class="btn" data-cmd="learn.start" ${busy?"disabled":""} title="Trains on the Cactus platform: spends one run of your plan">Train a round now</button>
   ${l.versions?`<button type="button" class="btn" data-cmd="learn.revert" title="Go back to the model before this one">Revert model</button>`:""}</div>`;
}

function saveSettings(d){
  const n=k=>Number(d.get(k)),followups={};
  for(const p of unlist(d.get("again")))followups[p]="again";
  for(const p of unlist(d.get("more")))followups[p]="more";
  const deepgram={model:d.get("dgmodel")};
  if(d.get("dgclear"))deepgram.key=null;else if(d.get("dgkey"))deepgram.key=d.get("dgkey");
  const phrases={};
  for(const w of ["wrong","message_all"])for(const p of unlist(d.get(w)))phrases[p]=w;
  voiceSend({type:"settings.set",settings:{provider:d.get("provider"),deepgram,trigger:unlist(d.get("trigger")),
    ...(d.get("cactuskey")?{cactus:{key:d.get("cactuskey")}}:{}),phrases,message_pause:n("message_pause"),
    submit:d.get("submit"),followups,command_pause:n("command_pause"),trigger_lapse:n("trigger_lapse"),
    submit_wait:n("submit_wait"),followup_window:n("followup_window"),threshold:n("threshold")/100,
    threshold_effects:n("threshold_effects")/100,sounds:!!d.get("sounds"),
    fallback:d.get("fallback")?(V.settings.fallback!=="off"?V.settings.fallback:"claude"):"off"}});
}

// ----- Commands voice adds (they also work from clicks, keys and the palette) --------------------------

// Each says what moved (the command log and voice.jsonl keep it): a scroll that runs but moves nothing is visible.
function scrollTerm(a){
  const n=a.count||1,t=T.term,b=t.buffer.active;
  if(b.type==="alternate"){            // a full-screen program (Claude's window) has no scrollback: send its keys
    const up=a.direction==="up";
    if(a.amount==="lines"&&t.modes.mouseTrackingMode!=="none"&&(up||a.direction==="down")){   // a wheel tick, not a page
      const el=t.element.querySelector(".xterm-screen")||t.element,r=el.getBoundingClientRect();
      for(let i=0;i<n;i++)el.dispatchEvent(new WheelEvent("wheel",{deltaY:up?-100:100,clientX:r.left+r.width/2,
        clientY:r.top+r.height/2,bubbles:true,cancelable:true}));   // xterm encodes it the way the program asked
      return`full-screen program: ${n} wheel ${up?"up":"down"}`;
    }
    const key=a.direction==="up"||a.direction==="top"?"\x1b[5~":"\x1b[6~",k=a.direction==="top"||a.direction==="bottom"?20:n;
    send({t:"in",d:key.repeat(k)});return`full-screen program: sent ${k} ${key==="\x1b[5~"?"PageUp":"PageDown"}`;
  }
  const y=b.viewportY;
  if(a.direction==="top")t.scrollToTop();
  else if(a.direction==="bottom")t.scrollToBottom();
  else{const k=a.direction==="up"?-n:n;a.amount==="lines"?t.scrollLines(k):t.scrollPages(k)}
  return`terminal line ${y} → ${t.buffer.active.viewportY} of ${b.baseY}`;
}
function scrollPage(a){
  const n=a.count||1,step=a.amount==="lines"?40:Math.round(innerHeight*.85),y=Math.round(scrollY),
    max=document.documentElement.scrollHeight-innerHeight,to=a.direction==="top"?0:a.direction==="bottom"?max
      :Math.max(0,Math.min(max,y+(a.direction==="up"?-1:1)*n*step));
  scrollTo({top:to,behavior:"smooth"});
  return`page ${y} → ${to} of ${max}`;
}

Object.assign(COMMANDS,{
 "mic.on":{title:"Turn the mic on",run(){micOn()}},
 "mic.off":{title:"Turn the mic off",run(){micOff()}},
 "mic.toggle":{title:"Turn the mic on or off",run(){V.on?micOff():micOn()}},
 "view.scroll":{title:"Scroll the focused terminal, or the page",args:[arg("direction","string","Which way",{enum:["up","down","top","bottom"]}),
   arg("amount","string","Pages or lines",{enum:["pages","lines"],optional:true}),arg("count","integer","How many; 1 if left out",{optional:true})],run(a){
   if(!["up","down","top","bottom"].includes(a.direction))return"no direction";
   return liveTerm()?scrollTerm(a):scrollPage(a)}},
 "prompt.submit":{title:"Submit the focused window's prompt (Enter)",run(){
   if(!liveTerm()){V.status="No window to submit to.";strip();return"no window"}
   if(isShell()){V.status="Speech never runs a shell command: press Enter yourself.";strip();return"not in a shell"}
   if(!promptBox()){V.status=MENU+": answer it yourself.";strip();return"menu open"}
   send({t:"in",d:"\r"});V.typed[T.wid]=false}},
 "prompt.clear":{title:"Clear the focused window's prompt (Ctrl+U; Claude's Ctrl+Y brings it back)",run(){
   if(!liveTerm())return"no window";
   if(!promptBox()){V.status=MENU+": nothing cleared.";strip();return"menu open"}
   send({t:"in",d:"\x15".repeat(40)});V.typed[T.wid]=false}},       // one Ctrl+U clears one wrapped row
 "prompt.paste":{title:"Type the words held in the strip into the focused window",run(){
   if(!V.held)return"nothing held";if(!liveTerm())return"no window";
   const box=promptBox();if(!box){V.status=MENU+": answer it first.";strip();return"menu open"}
   typeInto(V.held,box);V.held="";V.status="";strip()}},
 "voice.accept":{title:"Run what voice offered",run(){const o=V.offer;if(o)runVoice(o.commands,o.said,o.confidence,o.ms,o.id,o.by,"picked")}},
 "learn.start":{title:"Train a Needle round now (spends one Cactus platform run)",voice:false,run(){voiceSend({type:"learn.start"})}},
 "learn.revert":{title:"Revert Needle to the previous model",voice:false,run(){voiceSend({type:"learn.revert"})}},
 "voice.wrong":{title:"The last voice command was wrong (records it so voice learns)",args:[{name:"meant",type:"string",description:"What you meant, in your words",optional:true}],run(a){
   if(!V.last){V.status="No voice command to mark wrong.";strip();return "nothing to mark"}
   outcome(V.last.id,"wrong",null,a.meant);V.wrongId=V.last.id;V.status=`Marked wrong: “${V.last.said||"the last command"}”. Thanks, voice learns from it.`;strip()}},
 "voice.dismiss":{title:"Dismiss what voice offered",run(){const o=V.offer;V.offer=null;V.status="Dismissed.";if(o){outcome(o.id,"dismissed");watch(o.id)}strip()}},
 "voice.drop":{title:"Drop the words held in the strip",run(){V.held="";strip()}},
 "voice.settings":{title:"Voice settings",run(){V.pop=!V.pop;V.popErr="";if(V.pop){voiceSocket();voiceSend({type:"learn.status"})}popover()}},
 "voice.settings.close":{title:"Close voice settings",run(){V.pop=false;popover();if(!V.on&&V.ws){const w=V.ws;V.ws=null;w.close()}}},
});
window.hq.voice=V;
document.addEventListener("keydown",e=>{if(e.key==="Escape"&&V.pop){e.preventDefault();run("voice.settings.close")}});
