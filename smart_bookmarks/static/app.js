'use strict';
const byId = id => document.getElementById(id);
let activeSession = Object.freeze({token:''});
let offset = 0;
const limit = 30;
const msg = s => byId('message').textContent = s;
function assertCurrent(context) {
  if (context !== activeSession) throw new Error('Account changed; request ignored.');
}
async function api(context, path, method = 'GET', body = undefined) {
  // The caller captures its account before ANY asynchronous work (including
  // reading a private file). Never select credentials from mutable UI state.
  assertCurrent(context);
  if (!context.token) throw new Error('Connect with an account token first.');
  const response = await fetch('/api' + path, {
    method, headers: {Authorization:'Bearer '+context.token, 'Content-Type':'application/json'},
    body: body === undefined ? undefined : JSON.stringify(body)
  });
  assertCurrent(context);
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    assertCurrent(context);
    throw new Error(typeof data.detail === 'string' ? data.detail : 'Request failed ('+response.status+')');
  }
  const data = response.status === 204 ? null : await response.json();
  assertCurrent(context);
  return data;
}
function element(tag, text, parent) {
  const node = document.createElement(tag);
  node.textContent = text;
  if (parent) parent.appendChild(node);
  return node;
}
function link(text, address, parent) {
  const url = new URL(address);
  if (!['http:', 'https:'].includes(url.protocol)) return element('span', text, parent);
  const a = element('a', text, parent);
  a.href = url.href; a.target = '_blank'; a.rel = 'noopener noreferrer';
  return a;
}
async function runAction(button, context, fn) {
  if (context !== activeSession) return;
  const pagination = ['prev','next'].includes(button.id);
  if (!pagination) button.disabled = true;
  try { await fn(context); }
  catch (e) { if (context === activeSession) msg(e.message); }
  finally { if (context === activeSession && !pagination) button.disabled = false; }
}
function action(text, parent, context, fn) {
  const button = element('button', text, parent);
  button.onclick = () => runAction(button, context, fn);
  return button;
}
async function refresh(context) {
  const requestedOffset = offset;
  const data = await api(context, '/bookmarks?limit='+limit+'&offset='+requestedOffset);
  assertCurrent(context);
  if (offset !== requestedOffset) return; // A newer page navigation won.
  const list = byId('bookmarks'); list.replaceChildren();
  byId('page').textContent = data.items.length ? (requestedOffset + 1)+'–'+(requestedOffset+data.items.length) : 'No bookmarks on this page';
  byId('prev').disabled = requestedOffset === 0;
  byId('next').disabled = data.items.length < limit;
  for (const b of data.items) {
    const li = element('li', '', list);
    link(b.title || b.url, b.url, li);
    const state = element('span', ' • '+b.status+(b.error ? ': '+b.error : '')+(b.semantic_limited?' • semantic budget reached':''), li);
    state.className = 'muted';
    const tags = element('div','',li);
    for (const t of b.tags) element('span', t.name+' ('+t.source+')', tags).className = 'pill';
    const controls = element('div','',li);
    controls.className='actions';
    action('Fetch / refresh', controls, context, async ctx => {
      msg('Scheduling fetch…'); await api(ctx, '/bookmarks/'+b.id+'/ingest','POST');
      await refresh(ctx); assertCurrent(ctx); msg('Fetch queued. Run the worker and refresh to see results.');
    });
    action('Edit manual tags', controls, context, async ctx => {
      const current=b.tags.filter(t=>t.source==='manual').map(t=>t.name).join(', ');
      const raw=window.prompt('Manual tags, separated with commas',current);
      if (raw===null) return;
      await api(ctx, '/bookmarks/'+b.id+'/tags','PUT',{tags:raw.split(',').map(s=>s.trim()).filter(Boolean)});
      await refresh(ctx);
    });
    action('Delete',controls,context,async ctx => {
      if (!window.confirm('Delete this bookmark and its saved text?')) return;
      await api(ctx, '/bookmarks/'+b.id,'DELETE'); await refresh(ctx);
    });
  }
}
function bind(id, fn) {
  const button = byId(id);
  button.onclick = () => runAction(button, activeSession, fn);
}
function clearPrivateView(){
  byId('bookmarks').replaceChildren();byId('sources').replaceChildren();byId('answer').textContent='';byId('mode').textContent='';byId('page').textContent='';
  byId('question').value='';byId('url').value='';byId('title').value='';byId('file').value='';
  for (const id of ['refresh','add','import','ask','search']) byId(id).disabled=false;
  for (const id of ['prev','next']) byId(id).disabled=true;
}
function switchAccount(token) {
  activeSession = Object.freeze({token});
  offset=0;
  clearPrivateView();
  byId('token').value='';
  return activeSession;
}
byId('connect').onclick=async()=>{
  const context=switchAccount(byId('token').value);
  msg('Connecting…');
  try { await refresh(context); assertCurrent(context); msg('Connected.'); }
  catch(e) { if(context===activeSession) msg(e.message); }
};
byId('disconnect').onclick=()=>{switchAccount('');msg('Disconnected.');};
bind('refresh',refresh);
bind('prev',async ctx=>{offset=Math.max(0,offset-limit);await refresh(ctx);});
bind('next',async ctx=>{offset+=limit;await refresh(ctx);});
bind('add',async ctx=>{
  await api(ctx,'/bookmarks','POST',{url:byId('url').value,title:byId('title').value});
  assertCurrent(ctx);byId('url').value='';byId('title').value='';offset=0;
  await refresh(ctx);assertCurrent(ctx);msg('Bookmark saved.');
});
bind('import',async ctx=>{
  const f=byId('file').files[0];
  if(!f)throw new Error('Select your browser HTML export.');
  if(f.size>2*1024*1024)throw new Error('File exceeds 2 MiB.');
  const html=await f.text();
  assertCurrent(ctx);
  const r=await api(ctx,'/import','POST',{html});
  assertCurrent(ctx);offset=0;
  await refresh(ctx);assertCurrent(ctx);
  msg('Imported '+r.created+'; existing '+r.existing+'; invalid '+r.invalid+'.');
});
function retrievalNote(r) {
  const state=r.retrieval?.semantic;
  const lexical=r.retrieval?.lexical;
  const semanticNote=state && state !== 'used' && state !== 'disabled' ? ' • Semantic search: '+state.replaceAll('_',' ') : '';
  return semanticNote+(lexical && lexical !== 'used'?' • Lexical search: '+lexical.replaceAll('_',' '):'');
}
bind('search',async ctx=>{
  msg('Searching bookmarks…'); byId('answer').textContent=''; byId('sources').replaceChildren();
  const r=await api(ctx,'/search','POST',{q:byId('question').value});
  assertCurrent(ctx);
  byId('mode').textContent='Bookmark matches'+retrievalNote(r);
  byId('answer').textContent=r.items.length?'':'No matching bookmarks.';
  const displayed=new Set();
  for(const s of r.items){
    if(displayed.has(s.id))continue;
    displayed.add(s.id);
    const li=element('li','',byId('sources')); link(s.title||s.url,s.url,li);
    element('p',s.body||'Bookmark metadata only; no saved page text.',li).className='muted';
  }
  msg('Search complete.');
});
bind('ask',async ctx=>{
  msg('Searching saved content…'); byId('answer').textContent=''; byId('sources').replaceChildren();
  const r=await api(ctx,'/ask','POST',{question:byId('question').value});
  assertCurrent(ctx);
  byId('mode').textContent='Mode: '+r.mode+retrievalNote(r)+(r.mode==='ai'?' • Verify claims against excerpts.':'');byId('answer').textContent=r.answer;
  for(const s of r.sources){const li=element('li','',byId('sources'));li.value=s.id;link(s.title||s.url,s.url,li);element('p',s.excerpt,li).className='muted';}
  msg('Search complete.');
});
