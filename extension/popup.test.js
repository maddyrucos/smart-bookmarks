"use strict";
const assert = require("node:assert/strict");
const {backendConfig,flattenBookmarks,batchExports} = require("./popup");
assert.deepEqual(backendConfig("http://127.0.0.1:8000"),{origin:"http://127.0.0.1:8000",permission:"http://127.0.0.1/*"});
assert.equal(backendConfig("https://bookmarks.example.org").origin,"https://bookmarks.example.org");
for(const url of ["http://evil.example","https://user:pass@example.org","https://example.org/path","https://example.org/?secret=1"])
  assert.throws(()=>backendConfig(url));
const {results,skipped} = flattenBookmarks([{children:[{url:"https://example.org/?q=a&b=x",title:'<x>"'}, {url:"javascript:alert(1)"}, {children:[{url:"https://example.net"}]}]}]);
assert.equal(results.length,2);
assert.equal(skipped,1);
assert.ok(batchExports(results)[0].includes("q=a&amp;b=x"));
assert.ok(batchExports(results)[0].includes("&lt;x&gt;&quot;"));
assert.equal(batchExports(Array(201).fill(results[0])).length,3);
console.log("Extension helper tests passed.");
