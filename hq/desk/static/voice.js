"use strict";
// Cockpit CLI voice, the page's half. The mic runs here: raw audio streams to the server for Deepgram, or Chrome's
// speech recognizer turns it into text here when Deepgram is not set up. /ws/voice segments
// what was said and answers with dictation for the focused window or commands from Needle, which run through
// the same run() as clicks. Loaded after app.js and screen.js (uses S, T, send, run, render, toast, COMMANDS,
// claudeBox).

const V={on:false,ws:null,rec:null,audio:null,settings:null,mode:"dictate",words:"",interim:"",held:"",said:"",status:"",
  offer:null,typed:{},lastView:""};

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
  if(m.type==="settings"){V.settings=m.settings;if(V.on&&!V.rec&&!V.audio)startCapture()}
  else if(m.type==="interim"){V.interim=m.text}
  else if(m.type==="dictate"){
    const box=liveTerm()&&promptBox();
    if(box){typeInto(m.text,box);V.status=""}
    else{V.held=(V.held?V.held+" ":"")+m.text;          // the wall, or a menu: words wait in the strip for Sam
      V.status=liveTerm()?MENU+": words wait here.":""}
  }
  else if(m.type==="submit")COMMANDS["prompt.submit"].run({});
  else if(m.type==="mode"){V.mode=m.mode;V.words=m.words;V.interim=m.interim||""}
  else if(m.type==="note")V.status=m.text;
  else if(m.type==="resolving"){V.mode="resolving";V.said=m.said;V.status=""}
  else if(m.type==="nomatch"){                  // nothing is lost: the words wait in the strip, to type or drop
    V.mode="dictate";V.offer=null;V.status="No cockpit command matched"+(m.notes&&m.notes.length?" · "+m.notes.join("; "):"");
    V.held=(V.held?V.held+" ":"")+"Hey cockpit, "+m.said}
  else if(m.type==="calls"){
    V.mode="dictate";
    if(m.act)runVoice(m.commands,m.said,m.confidence,m.ms);
    else{V.offer=m;V.status=""}
  }
  strip();
}

async function runVoice(cmds,said,conf,ms){
  V.offer=null;
  for(const [name,args] of cmds){
    if(COMMANDS[name]&&COMMANDS[name].voice===false){V.status=`Not by voice: ${name}. Use a click or the palette.`;strip();return}
    await run(name,args,"voice");
    voiceSend({type:"ran",name,args});
  }
  V.status=`Ran: ${cmds.map(([n,a])=>n+(Object.keys(a).length?" "+Object.values(a).join(" "):"")).join(" · ")}`+
    (said?` ← “${said}”`:"")+(conf!=null?` · ${Math.round(conf*100)}%`:"")+(ms?` · ${ms} ms`:"");
  strip();
}

function strip(){
  const el=$("#voice");if(!el)return;
  el.hidden=!V.on;
  const btn=$("#mic");if(btn){btn.textContent=V.on?"Mic on":"Mic off";btn.setAttribute("aria-pressed",String(V.on))}
  if(!V.on)return;
  const chip=V.mode==="command"?`<span class="vchip cmd">Cockpit…</span>`
    :V.mode==="resolving"?`<span class="vchip cmd">Resolving “${esc(V.said)}”</span>`
    :`<span class="vchip">${!where()?"Listening · words wait here":promptBox()?"Dictating → "+esc(where()):"Menu open in "+esc(where())+" · words wait here"}</span>`;
  const words=V.mode==="command"?`<span class="vw">${esc(V.words)}</span> <span class="vi">${esc(V.interim)}</span>`:`<span class="vi">${esc(V.interim)}</span>`;
  const offer=V.offer?`<span class="voffer">Did you mean: ${esc(V.offer.commands.map(([n,a])=>n+" "+Object.values(a).join(" ")).join(" · "))}`+
    `${V.offer.confidence!=null?" ("+Math.round(V.offer.confidence*100)+"%)":""} <button data-cmd="voice.accept">Run</button> <button data-cmd="voice.dismiss">No</button></span>`:"";
  const held=V.held?`<span class="vheld">Held: “${esc(V.held)}” <button data-cmd="prompt.paste">Type it here</button> <button data-cmd="voice.drop">Drop</button></span>`:"";
  el.innerHTML=`<div class="wrap vrow">${chip}${words}${offer}${held}<span class="spacer"></span><span class="vstatus">${esc(V.status)}</span><span class="vprov">${esc(provName())}</span></div>`;
}

const useDeepgram=()=>!!(V.settings&&V.settings.provider==="deepgram"&&V.settings.deepgram&&V.settings.deepgram.key);
const provName=()=>V.audio?"Deepgram "+(V.settings.deepgram.model||""):V.rec?"Chrome speech":"";
function startCapture(){(useDeepgram()?startAudio():Promise.resolve(startRec())).then(()=>strip())}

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

function micOn(){
  if(V.on)return;
  const ws=new WebSocket((location.protocol==="https:"?"wss://":"ws://")+location.host+"/ws/voice");
  V.ws=ws;V.lastView="";
  ws.onopen=()=>voiceView();
  ws.onmessage=e=>onVoice(JSON.parse(e.data));
  ws.onclose=()=>{if(V.ws===ws&&V.on){V.status="Voice server disconnected; reconnecting…";strip();V.on=false;setTimeout(micOn,1500)}};
  V.on=true;                                 // capture starts when the server's settings arrive
  strip();
}
function micOff(){
  V.on=false;
  if(V.rec){const r=V.rec;V.rec=null;try{r.stop()}catch(_){}}
  stopAudio();
  if(V.ws){const w=V.ws;V.ws=null;w.close()}
  V.mode="dictate";V.interim="";V.offer=null;strip();
}

// ----- Commands voice adds (they also work from clicks, keys and the palette) --------------------------

function scrollTerm(a){
  const n=a.count||1,t=T.term;
  if(t.buffer.active.type==="alternate"){            // a full-screen program has no scrollback: send its keys
    const key=a.direction==="up"||a.direction==="top"?"\x1b[5~":"\x1b[6~";
    send({t:"in",d:key.repeat(a.direction==="top"||a.direction==="bottom"?20:n)});return;
  }
  if(a.direction==="top")t.scrollToTop();
  else if(a.direction==="bottom")t.scrollToBottom();
  else{const k=a.direction==="up"?-n:n;a.amount==="lines"?t.scrollLines(k):t.scrollPages(k)}
}
function scrollPage(a){
  const n=a.count||1,step=a.amount==="lines"?40:Math.round(innerHeight*.85);
  if(a.direction==="top")scrollTo({top:0,behavior:"smooth"});
  else if(a.direction==="bottom")scrollTo({top:document.body.scrollHeight,behavior:"smooth"});
  else scrollBy({top:(a.direction==="up"?-1:1)*n*step,behavior:"smooth"});
}

Object.assign(COMMANDS,{
 "mic.on":{title:"Turn the mic on",run(){micOn()}},
 "mic.off":{title:"Turn the mic off",run(){micOff()}},
 "mic.toggle":{title:"Turn the mic on or off",run(){V.on?micOff():micOn()}},
 "view.scroll":{title:"Scroll the focused terminal, or the page",args:[arg("direction","string","Which way",{enum:["up","down","top","bottom"]}),
   arg("amount","string","Pages or lines",{enum:["pages","lines"],optional:true}),arg("count","integer","How many; 1 if left out",{optional:true})],run(a){
   if(!["up","down","top","bottom"].includes(a.direction))return"no direction";
   liveTerm()?scrollTerm(a):scrollPage(a)}},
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
 "voice.accept":{title:"Run what voice offered",run(){const o=V.offer;if(o)runVoice(o.commands,o.said,o.confidence,o.ms)}},
 "voice.dismiss":{title:"Dismiss what voice offered",run(){V.offer=null;V.status="Dismissed.";strip()}},
 "voice.drop":{title:"Drop the words held in the strip",run(){V.held="";strip()}},
});
window.hq.voice=V;
