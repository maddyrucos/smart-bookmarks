'use strict';
const byId = id => document.getElementById(id);
let token = '';
let session = 0;
let offset = 0;
const limit = 30;
const msg = s => byId('message').textContent = s;
async function api(path, method = 'GET', body = undefined) {
  if (!token) throw new Error('Connect with an account token first.');
  const requestSession = session;
  const response = await fetch('/api' + path, {
    method, headers: {Authorization:'Bearer '+token, 'Content-Type':'application/json'},
    body: body === undefined ? undefined : JSON.stringify(body)
  });
  if (requestSession !== session) throw new Error('Account changed; request ignored.');
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw new Error(typeof data.detail === 'string' ? data.detail : 'Request failed ('+response.status+')');
  }
  const data = response.status === 204 ? null : await response.json();
  if (requestSession !== session) throw new Error('Account changed; request ignored.');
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
function action(text, parent, fn) {
  const button = element('button', text, parent);
  button.onclick = async () => {
    button.disabled = true;
    try { await fn(); } catch (e) { msg(e.message); } finally { button.disabled = false; }
  };
  return button;
}
async function refresh() {
  const data = await api('/bookmarks?limit='+limit+'&offset='+offset);
  const list = byId('bookmarks'); list.replaceChildren();
  byId('page').textContent = data.items.length ? (offset + 1)+'–'+(offset+data.items.length) : 'No bookmarks on this page';
  byId('prev').disabled = offset === 0;
  byId('next').disabled = data.items.length < limit;
  for (const b of data.items) {
    const li = element('li', '', list);
    link(b.title || b.url, b.url, li);
    const state = element('span', ' • '+b.status+(b.error ? ': '+b.error : ''), li);
    state.className = 'muted';
    const tags = element('div','',li);
    for (const t of b.tags) element('span', t.name+' ('+t.source+')', tags).className = 'pill';
    const controls = element('div','',li);
    controls.className='actions';
    action('Fetch / refresh', controls, async () => { msg('Fetching…'); await api('/bookmarks/'+b.id+'/ingest','POST'); await refresh(); msg('Fetch finished.'); });
    action('Edit manual tags', controls, async () => {
      const current=b.tags.filter(t=>t.source==='manual').map(t=>t.name).join(', ');
      const raw=window.prompt('Manual tags, separated with commas',current);
      if (raw===null) return;
      await api('/bookmarks/'+b.id+'/tags','PUT',{tags:raw.split(',').map(s=>s.trim()).filter(Boolean)});
      await refresh();
    });
    action('Delete',controls,async () => {
      if (!window.confirm('Delete this bookmark and its saved text?')) return;
      await api('/bookmarks/'+b.id,'DELETE'); await refresh();
    });
  }
}
function bind(id, fn) {
  const button = byId(id);
  button.onclick = async () => {
    button.disabled=true;
    try { await fn(); } catch (e) { msg(e.message); } finally { button.disabled=false; }
  };
}
function clearPrivateView(){byId('bookmarks').replaceChildren();byId('sources').replaceChildren();byId('answer').textContent='';byId('mode').textContent='';byId('page').textContent='';byId('question').value='';byId('url').value='';byId('title').value='';byId('file').value='';}
bind('connect',async()=>{session++;clearPrivateView();token=byId('token').value; byId('token').value=''; offset=0; await refresh(); msg('Connected.');});
bind('disconnect',async()=>{session++;token='';byId('token').value='';clearPrivateView();msg('Disconnected.');});
bind('refresh',refresh);
bind('prev',async()=>{offset=Math.max(0,offset-limit);await refresh();});
bind('next',async()=>{offset+=limit;await refresh();});
bind('add',async()=>{await api('/bookmarks','POST',{url:byId('url').value,title:byId('title').value});byId('url').value='';byId('title').value='';offset=0;await refresh();msg('Bookmark saved.');});
bind('import',async()=>{const f=byId('file').files[0];if(!f)throw new Error('Select your browser HTML export.');if(f.size>2*1024*1024)throw new Error('File exceeds 2 MiB.');const r=await api('/import','POST',{html:await f.text()});offset=0;await refresh();msg('Imported '+r.created+'; existing '+r.existing+'; invalid '+r.invalid+'.');});
bind('ask',async()=>{
  msg('Searching saved content…'); byId('answer').textContent=''; byId('sources').replaceChildren();
  const r=await api('/ask','POST',{question:byId('question').value});
  byId('mode').textContent='Mode: '+r.mode;byId('answer').textContent=r.answer;
  for(const s of r.sources){const li=element('li','',byId('sources'));li.value=s.id;link(s.title||s.url,s.url,li);element('p',s.excerpt,li).className='muted';}
  msg('Search complete.');
});
