// The cockpit as an MCP Apps host (2026-01-26): each message in the right rail is hq's message view
// (ui://hq/message, hq/apps/message.html), rendered as msg_send's tool result. The view runs in the spec's
// sandbox proxy, served by the desk's second port at the other loopback name: another origin, no key, no
// page, no API. The host answers the view only what it needs: initialize, size, display mode, reading its
// resources, opening a web link. Nothing reaches the person's sessions or actions.
"use strict";
const HOST=(()=>{
  const VIEW="ui://hq/message",MAX_INLINE=260,PROTOCOL="2026-01-26";
  const STYLE={"--color-background-primary":"#141a24","--color-text-primary":"#e8edf4",
    "--font-sans":'"IBM Plex Sans",system-ui,sans-serif'};
  const views=new Map();          // seq -> {seq, box, frame, mode, ready, next, pending}
  let resource=null;               // the view's HTML and _meta, read once per page
  const sandboxOrigin=()=>`http://${location.hostname==="localhost"?"127.0.0.1":"localhost"}:${window.HQ_SANDBOX_PORT}`;

  async function readResource(uri){
    const r=await fetch("/api/resource",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({uri})});
    const d=await r.json();
    if(!d.ok)throw d.error||{code:-32603,message:"read failed"};
    return d.result;
  }
  async function viewResource(){
    if(!resource)resource=readResource(VIEW).then(r=>r.contents[0]).catch(e=>{resource=null;throw e});
    return resource;
  }

  // ----- Mounting: a message's view starts when its row scrolls into sight -----
  const seen=new IntersectionObserver(entries=>{for(const e of entries)if(e.isIntersecting){seen.unobserve(e.target);mount(e.target)}},{rootMargin:"200px"});
  function watch(box,seq){box.dataset.seq=seq;seen.observe(box)}
  async function mount(box){
    const seq=+box.dataset.seq;
    for(const [s,v] of views)if(!v.box.isConnected)views.delete(s);      // rows a re-render removed
    if(views.has(seq)||!box.isConnected)return;
    let res,call;
    try{[res,call]=await Promise.all([viewResource(),fetch("/api/message?seq="+seq).then(r=>r.json())])}
    catch(e){box.textContent="Could not show this message.";return}
    if(!call.ok){box.textContent=call.error||"Could not show this message.";return}
    const csp=(res._meta&&res._meta.ui&&res._meta.ui.csp)||{};
    const frame=document.createElement("iframe");
    frame.setAttribute("sandbox","allow-scripts allow-same-origin allow-forms");
    frame.title="Message "+seq;
    frame.style.height="90px";
    frame.src=`${sandboxOrigin()}/sandbox?csp=${encodeURIComponent(JSON.stringify(csp))}`;
    const v={seq,box,frame,mode:"inline",ready:false,next:1,pending:new Map(),html:res.text,csp,call};
    views.set(seq,v);
    box.replaceChildren(frame);
    const close=document.createElement("button");close.className="mview-close";close.textContent="✕ Close";close.hidden=true;
    close.onclick=()=>setMode(v,"inline");
    box.appendChild(close);v.close=close;
  }
  function unmount(seq){
    const v=views.get(seq);if(!v)return;
    views.delete(seq);
    if(v.ready)request(v,"ui/resource-teardown",{reason:"the message left the rail"}).catch(()=>{});
  }

  // ----- JSON-RPC with one view -----
  const post=(v,m)=>v.frame.contentWindow&&v.frame.contentWindow.postMessage({jsonrpc:"2.0",...m},sandboxOrigin());
  function request(v,method,params){const id="h"+(v.next++);post(v,{id,method,params});
    return new Promise((ok,bad)=>{v.pending.set(id,{ok,bad});setTimeout(()=>{if(v.pending.delete(id))bad(new Error("timeout"))},3000)})}
  const reply=(v,id,result)=>post(v,{id,result});
  const fail=(v,id,code,message,data)=>post(v,{id,error:{code,message,...(data?{data}:{})}});

  function context(v){
    const w=v.box.clientWidth||340;
    return {theme:"dark",styles:{variables:STYLE},displayMode:v.mode,availableDisplayModes:["inline","fullscreen"],
      containerDimensions:v.mode==="fullscreen"?{width:innerWidth,height:innerHeight}:{width:w,maxHeight:MAX_INLINE},
      platform:"desktop",locale:navigator.language,timeZone:Intl.DateTimeFormat().resolvedOptions().timeZone,
      userAgent:"hq-cockpit",toolInfo:{tool:{name:"msg_send",_meta:{ui:{resourceUri:VIEW}}}}};
  }
  function setMode(v,mode){
    if(mode!=="inline"&&mode!=="fullscreen")return v.mode;
    if(mode==="fullscreen")for(const o of views.values())if(o!==v&&o.mode==="fullscreen")setMode(o,"inline");   // one at a time
    v.mode=mode;
    v.box.classList.toggle("full",mode==="fullscreen");
    v.close.hidden=mode!=="fullscreen";
    if(mode==="inline")v.frame.style.height=(v.height||90)+"px";
    else v.frame.style.height="";
    if(v.ready)post(v,{method:"ui/notifications/host-context-changed",params:{displayMode:mode,containerDimensions:context(v).containerDimensions}});
    return mode;
  }

  async function onRequest(v,m){
    const p=m.params||{};
    switch(m.method){
      case "ui/initialize":
        return reply(v,m.id,{protocolVersion:PROTOCOL,hostInfo:{name:"hq-cockpit",version:"1"},
          hostCapabilities:{openLinks:{},serverResources:{},logging:{},sandbox:{csp:v.csp}},hostContext:context(v)});
      case "ui/request-display-mode":
        return reply(v,m.id,{mode:setMode(v,p.mode)});
      case "resources/read":
        try{return reply(v,m.id,await readResource(String(p.uri||"")))}
        catch(e){return fail(v,m.id,e.code||-32603,e.message||"read failed",e.data)}
      case "ui/open-link":
        if(!/^https?:\/\//i.test(String(p.url||"")))return fail(v,m.id,-32000,"Invalid URL");
        window.open(p.url,"_blank","noopener,noreferrer");
        return reply(v,m.id,{});
      case "ping":return reply(v,m.id,{});
      default:return fail(v,m.id,-32601,"the cockpit does not offer "+m.method);
    }
  }
  function onNotification(v,m){
    const p=m.params||{};
    if(m.method==="ui/notifications/sandbox-proxy-ready")
      post(v,{method:"ui/notifications/sandbox-resource-ready",params:{html:v.html,csp:v.csp}});
    else if(m.method==="ui/notifications/initialized"){
      v.ready=true;
      post(v,{method:"ui/notifications/tool-input",params:{arguments:v.call.input}});
      post(v,{method:"ui/notifications/tool-result",params:v.call.result});
    }else if(m.method==="ui/notifications/size-changed"&&typeof p.height==="number"){
      v.height=Math.max(40,Math.min(MAX_INLINE,Math.ceil(p.height)));
      if(v.mode==="inline")v.frame.style.height=v.height+"px";
    }
  }
  window.addEventListener("message",e=>{
    if(e.origin!==sandboxOrigin())return;
    const v=[...views.values()].find(x=>x.frame.contentWindow===e.source);if(!v)return;
    const m=e.data;if(!m||m.jsonrpc!=="2.0")return;
    if(m.method&&m.id!=null)onRequest(v,m);
    else if(m.method)onNotification(v,m);
    else if(m.id!=null){const p=v.pending.get(m.id);if(p){v.pending.delete(m.id);m.error?p.bad(m.error):p.ok(m.result)}}
  });
  document.addEventListener("keydown",e=>{
    if(e.key!=="Escape")return;
    for(const v of views.values())if(v.mode==="fullscreen"){setMode(v,"inline");e.preventDefault()}
  });
  return {watch,unmount,views};
})();
