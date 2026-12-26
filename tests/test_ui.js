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
  return {id,disabled:false,value:"",textContent:"",files:[],children:[],
    appendChild(child) {this.children.push(child);},
    replaceChildren() {this.children=[];}};
}
function harness() {
  const nodes = new Map(), calls = [];
  const get = id => {
    if (!nodes.has(id)) nodes.set(id,node(id));
    return nodes.get(id);
  };
  const ctx = vm.createContext({document:{getElementById:get,createElement:()=>node()},
    URL, window:{confirm:()=>true,prompt:()=>null}, fetch:async (url,options)=>{
      calls.push({url,...options});
      return {ok:true,status:200,json:async()=>url==="/api/import" ?
        {created:1,existing:0,invalid:0} : url==="/api/ask" ?
        {mode:"ai",answer:"reply",sources:[]} : {items:[]}};
    }});
  vm.runInContext(fs.readFileSync(path.join(__dirname,"../smart_bookmarks/static/app.js"),"utf8"),ctx);
  return {get,calls};
}

(async()=>{
  const {get,calls}=harness();
  get("token").value="A";
  await get("connect").onclick();
  const read=deferred();
  get("file").files=[{size:16,text:()=>read.promise}];
  const pending=get("import").onclick();
  get("token").value="B";
  await get("connect").onclick();
  read.resolve("A_PRIVATE_EXPORT");
  await pending;
  assert.equal(calls.filter(c=>c.url==="/api/import").length,0,"old private file must never be posted after switch");
  assert.equal(get("message").textContent,"Connected.","stale operation must not overwrite current account status");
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
  console.log("UI account-switch regression tests passed.");
})().catch(err=>{console.error(err);process.exitCode=1;});
