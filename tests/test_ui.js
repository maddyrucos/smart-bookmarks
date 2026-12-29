"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");

function deferred() {
  let resolve;
  const promise = new Promise(r => {resolve=r;});
  return {promise,resolve};
}
function node(id="") {
  return {id,disabled:false,value:"",textContent:"",files:[],children:[],open:false,parentNode:null,
    appendChild(child) {
      if (child.parentNode) child.parentNode.children=child.parentNode.children.filter(c=>c!==child);
      this.children.push(child); child.parentNode=this;
    },
    showModal() {this.open=true;},
    close() {this.open=false; this.onclose?.();},
    focus() {}, setAttribute(name,value) {this[name]=value;},
    replaceChildren() {this.children.forEach(c=>c.parentNode=null);this.children=[];}};
}
function harness(respond = null) {
  const nodes = new Map(), calls = [];
  const get = id => {
    if (!nodes.has(id)) nodes.set(id,node(id));
    return nodes.get(id);
  };
  const media={matches:false,addEventListener(name,fn){this.change=fn;}};
  get("knowledge-slot").appendChild(get("knowledge"));
  const ctx = vm.createContext({document:{getElementById:get,createElement:()=>node()},
    URL, window:{confirm:()=>true,prompt:()=>null,matchMedia:()=>media}, fetch:async (url,options)=>{
      calls.push({url,...options});
      if (respond) { const result=await respond(url,options); if (result) return result; }
      return {ok:true,status:200,json:async()=>url==="/api/import" ?
        {created:1,existing:0,invalid:0} : url==="/api/ask" ?
        {mode:"ai",answer:"reply",sources:[]} : {items:[]}};
    }});
  vm.runInContext(fs.readFileSync(path.join(__dirname,"../smart_bookmarks/static/app.js"),"utf8"),ctx);
  return {get,calls,media};
}

(async()=>{
  const {get,calls,media}=harness();
  assert.equal(get("knowledge-launcher").disabled,true);
  media.matches=true;
  get("knowledge-launcher").onclick();
  assert.equal(get("knowledge-dialog").open,false);
  get("token").value="A";
  await get("connect").onclick();
  assert.equal(get("knowledge-launcher").disabled,false);
  get("knowledge-launcher").onclick();
  assert.equal(get("knowledge").parentNode,get("knowledge-dialog"));
  assert.equal(get("knowledge-dialog").open,true);
  assert.equal(get("knowledge-launcher")["aria-expanded"],"true");
  get("question").value="Same-session question";
  get("knowledge-close").onclick();
  assert.equal(get("knowledge").parentNode,get("knowledge-slot"));
  assert.equal(get("knowledge-launcher")["aria-expanded"],"false");
  assert.equal(get("question").value,"Same-session question");
  get("knowledge-launcher").onclick();
  media.matches=false;media.change();
  assert.equal(get("knowledge-dialog").open,false);
  assert.equal(get("knowledge").parentNode,get("knowledge-slot"));
  const read=deferred();
  get("file").files=[{size:16,text:()=>read.promise}];
  const pending=get("import").onclick();
  get("token").value="B";
  await get("connect").onclick();
  read.resolve("A_PRIVATE_EXPORT");
  await pending;
  assert.equal(calls.filter(c=>c.url==="/api/import").length,0,"old private file must never be posted after switch");
  assert.equal(get("message").textContent,"","stale operation must not overwrite current account message");
  assert.equal(get("session-state").textContent,"Connected");
  get("file").files=[{size:16,text:async()=>"B_PUBLIC_FILE"}];
  await get("import").onclick();
  const imports=calls.filter(c=>c.url==="/api/import");
  assert.equal(imports.length,1);
  assert.equal(imports[0].headers.Authorization,"Bearer B");
  assert.deepEqual(JSON.parse(imports[0].body),{html:"B_PUBLIC_FILE"});
  // Disconnect/reconnect to the same token also invalidates the old session.
  const read2=deferred();
  get("file").files=[{size:16,text:()=>read2.promise}];
  const pending2=get("import").onclick();
  get("disconnect").onclick();
  get("token").value="B";
  await get("connect").onclick();
  read2.resolve("PREVIOUS_SESSION");
  await pending2;
  assert.equal(calls.filter(c=>c.url==="/api/import").length,1);
  // Invalid login leaves all private controls disabled.
  const rejected=harness(async()=>({ok:false,status:401,json:async()=>({detail:"Invalid token"})}));
  rejected.get("token").value="bad";
  await rejected.get("connect").onclick();
  assert.equal(rejected.get("session-state").textContent,"Not connected");
  assert.equal(rejected.get("ask").disabled,true);
  await rejected.get("add").onclick();
  assert.equal(rejected.calls.length,1);

  // Local filters only affect the current page; provenance stays explicit.
  const fixture=[
    {id:"1",url:"https://example.com/one",title:"Test one",status:"ready",tags:[{name:"python",source:"ai"}]},
    {id:"2",url:"https://example.com/two",title:"Test two",status:"pending",tags:[{name:"reading",source:"manual"}]}
  ];
  const waiting=deferred();
  const ui=harness(async(url,options)=>{
    if (url==="/api/ask") return waiting.promise;
    if (url.startsWith("/api/bookmarks?")) return {ok:true,status:200,json:async()=>({items:options.headers.Authorization==="Bearer A"?fixture:[]})};
  });
  const u=ui.get;
  u("token").value="A";await u("connect").onclick();
  assert.equal(u("bookmarks").children.length,2);
  assert.equal(u("bookmarks").children[0].children[1].children[2].children[0].title,"AI tag");
  u("filter").value="python";u("filter").oninput();
  assert.equal(u("bookmarks").children.length,1);
  assert.equal(u("page").textContent,"1 of 2 on this page · 1–2");
  assert.equal(ui.calls.length,1);
  u("status-filter").value="pending";u("status-filter").oninput();
  assert.equal(u("bookmarks").children.length,0);
  assert.equal(u("empty").textContent,"No matches on this page.");
  ui.media.matches=true;
  u("knowledge-launcher").onclick();
  assert.equal(u("knowledge-dialog").open,true);
  u("question").value="Python concurrency";
  const oldAnswer=u("ask").onclick();
  assert.equal(u("search").disabled,true);
  await u("search").onclick();
  assert.equal(ui.calls.filter(c=>c.url==="/api/search").length,0);
  u("disconnect").onclick();
  assert.equal(u("knowledge-dialog").open,false);
  assert.equal(u("knowledge-launcher").disabled,true);
  assert.equal(u("knowledge").parentNode,u("knowledge-slot"));
  u("token").value="B";await u("connect").onclick();
  waiting.resolve({ok:true,status:200,json:async()=>({mode:"ai",answer:"PRIVATE_ANSWER",sources:[]})});
  await oldAnswer;
  assert.equal(u("answer").textContent,"");
  assert.equal(u("mode").textContent,"");
  assert.equal(u("filter").value,"");
  assert.equal(u("status-filter").value,"");
  assert.equal(u("question").value,"");
  assert.equal(u("ask").disabled,false);
  console.log("UI account-switch, filter, login, mobile sheet and stale-answer regression tests passed.");
})().catch(err=>{console.error(err);process.exitCode=1;});
