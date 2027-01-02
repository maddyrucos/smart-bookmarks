'use strict';
const byId = id => document.getElementById(id);
let activeSession = Object.freeze({token:''});
let connected = false;
let offset = 0;
let pageItems = [];
let refreshSequence = 0;
let queryBusy = false;
const limit = 30;
const msg = s => byId('message').textContent = s;
const privateControls = ['refresh','add','import','ask','search','filter','status-filter','url','title','file','question','knowledge-launcher'];
// Move the one existing panel instead of keeping a second copy of private
// drafts/results. The native modal provides focus containment and Escape.
const mobileLayout = window.matchMedia('(max-width: 720px)');
const knowledgeDialog = byId('knowledge-dialog');
const knowledgePanel = byId('knowledge');
const knowledgeSlot = byId('knowledge-slot');
const launcher = byId('knowledge-launcher');
function returnKnowledgePanel() {
  if (knowledgePanel.parentNode === knowledgeDialog) knowledgeSlot.appendChild(knowledgePanel);
  launcher.setAttribute('aria-expanded','false');
}
function closeKnowledgePanel() {
  if (knowledgeDialog.open) knowledgeDialog.close();
  returnKnowledgePanel();
}
launcher.onclick = () => {
  if (!connected || !mobileLayout.matches || knowledgeDialog.open) return;
  knowledgeDialog.appendChild(knowledgePanel);
  knowledgeDialog.showModal();
  launcher.setAttribute('aria-expanded','true');
  byId('question').focus({preventScroll:true});
};
byId('knowledge-close').onclick = closeKnowledgePanel;
knowledgeDialog.onclose = () => {
  if (knowledgeDialog.open) return;
  returnKnowledgePanel();
  if (connected && mobileLayout.matches) launcher.focus({preventScroll:true});
};
knowledgeDialog.onclick = event => {
  if (event.target !== knowledgeDialog || !knowledgeDialog.open) return;
  const r = knowledgeDialog.getBoundingClientRect();
  if (event.clientX < r.left || event.clientX > r.right || event.clientY < r.top || event.clientY > r.bottom)
    closeKnowledgePanel();
};
mobileLayout.addEventListener('change', () => {
  if (!mobileLayout.matches && knowledgeDialog.open) {
    closeKnowledgePanel();
    if (connected) byId('question').focus({preventScroll:true});
  }
});

function assertCurrent(context) {
  if (context !== activeSession) throw new Error('Account changed; request ignored.');
}
async function api(context, path, method = 'GET', body = undefined) {
  // Capture the account before any asynchronous work, including file reads.
  assertCurrent(context);
  if (!context.token) throw new Error('Connect with an account token first.');
  const response = await fetch('/api' + path, {
    method, headers: {Authorization:'Bearer '+context.token, 'Content-Type':'application/json'},
    body: body === undefined ? undefined : JSON.stringify(body),
    redirect: 'error', cache: 'no-store'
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
function webUrl(address) {
  try {
    const url = new URL(address);
    if (['http:', 'https:'].includes(url.protocol) && !url.username && !url.password) return url;
  } catch { /* Invalid legacy URL: show text, not a clickable link. */ }
  return null;
}
function link(text, address, parent) {
  const url = webUrl(address);
  if (!url) return element('span', text, parent);
  const a = element('a', text, parent);
  a.href = url.href; a.target = '_blank'; a.rel = 'noopener noreferrer';
  return a;
}
async function runAction(button, context, fn) {
  if (context !== activeSession || !connected || button.disabled) return;
  const pagination = ['prev','next'].includes(button.id);
  if (!pagination) button.disabled = true;
  try { await fn(context); }
  catch (e) { if (context === activeSession) msg(e.message); }
  finally { if (context === activeSession && !pagination) button.disabled = false; }
}
function action(text, parent, context, fn) {
  const button = element('button', text, parent);
  button.type = 'button';
  button.onclick = () => runAction(button, context, fn);
  return button;
}
function renderPage(context) {
  assertCurrent(context);
  const query = byId('filter').value.trim().toLowerCase();
  const status = byId('status-filter').value;
  const items = pageItems.filter(b => (!status || b.status === status) &&
    (!query || [b.title, b.url, ...b.tags.map(t => t.name)].some(v => (v || '').toLowerCase().includes(query))));
  const list = byId('bookmarks'); list.replaceChildren();
  const filtered = !!(query || status);
  const range = pageItems.length ? (offset + 1)+'–'+(offset+pageItems.length) : '0 bookmarks';
  byId('page').textContent = filtered ? items.length+' of '+pageItems.length+' on this page · '+range : range;
  byId('prev').disabled = offset === 0;
  byId('next').disabled = pageItems.length < limit;
  byId('empty').hidden = items.length > 0;
  byId('empty').textContent = filtered ? 'No matches on this page.' : 'No bookmarks here yet.';
  const states = {ready:'Ready',pending:'Pending',fetching:'Fetching',failed:'Failed'};
  for (const b of items) {
    const li = element('li', '', list); li.className = 'bookmark';
    const url = webUrl(b.url);
    const domain = url ? url.hostname : 'Invalid URL';
    const icon = element('span', domain.replace(/^www\./, '').slice(0, 1).toUpperCase() || '•', li);
    icon.className = 'site-icon'; icon.setAttribute('aria-hidden', 'true');
    const body = element('div', '', li);
    const heading = element('div', '', body); heading.className = 'bookmark-head';
    link(b.title || b.url, b.url, heading).className = 'bookmark-title';
    const badge = element('span', states[b.status] || 'Unknown', heading);
    badge.className = 'pill status ' + (Object.hasOwn(states, b.status) ? b.status : '');
    element('div', domain, body).className = 'domain';
    if (b.error) element('p', b.error, body).className = 'notice';
    if (b.semantic_limited) element('p', 'Semantic index limited', body).className = 'notice';
    if (b.tags.length) {
      const tags = element('div','',body); tags.className = 'tags';
      for (const t of b.tags) {
        const tag = element('span', t.name, tags);
        const source = ['manual','ai','heuristic'].includes(t.source) ? t.source : 'unknown';
        tag.className = 'pill tag '+source;
        tag.title = source === 'ai' ? 'AI tag' : source === 'heuristic' ? 'Heuristic tag' : source === 'manual' ? 'Manual tag' : 'Tag';
        tag.setAttribute('aria-label', t.name+' ('+tag.title+')');
        if (source !== 'unknown') element('small', source === 'ai' ? 'AI' : source === 'manual' ? 'Manual' : 'Heuristic', tag);
      }
    }
    const controls = element('div','',body); controls.className='actions';
    action('Fetch / refresh', controls, context, async ctx => {
      msg('Scheduling fetch…'); await api(ctx, '/bookmarks/'+b.id+'/ingest','POST');
      await refresh(ctx); assertCurrent(ctx); msg('Fetch queued.');
    });
    action('Edit tags', controls, context, async ctx => {
      const current=b.tags.filter(t=>t.source==='manual').map(t=>t.name).join(', ');
      const raw=window.prompt('Manual tags, separated with commas',current);
      if (raw===null) return;
      await api(ctx, '/bookmarks/'+b.id+'/tags','PUT',{tags:raw.split(',').map(s=>s.trim()).filter(Boolean)});
      await refresh(ctx); assertCurrent(ctx); msg('Tags saved.');
    });
    action('Delete',controls,context,async ctx => {
      if (!window.confirm('Delete this bookmark and its saved text?')) return;
      await api(ctx, '/bookmarks/'+b.id,'DELETE'); await refresh(ctx);
      assertCurrent(ctx); msg('Bookmark deleted.');
    }).className = 'danger';
  }
}
async function refresh(context, requestedOffset=offset) {
  const sequence = ++refreshSequence;
  const data = await api(context, '/bookmarks?limit='+limit+'&offset='+requestedOffset);
  assertCurrent(context);
  if (sequence !== refreshSequence) return; // A newer refresh/navigation won.
  // Empty page after deletion: return to the first page in one request.
  if (!data.items.length && requestedOffset > 0) return refresh(context, 0);
  pageItems = data.items;
  offset = requestedOffset;
  renderPage(context);
}
function bind(id, fn) {
  const button = byId(id);
  button.onclick = () => runAction(button, activeSession, fn);
}
function setConnectionUI(state) {
  connected = state === 'connected';
  byId('session-state').textContent = connected ? 'Connected' : state === 'connecting' ? 'Connecting…' : 'Not connected';
  byId('session-dot').className = connected ? 'dot connected' : 'dot';
  byId('account').className = connected ? 'account connected' : 'account';
  byId('connect-fields').hidden = connected;
  byId('connect').disabled = state === 'connecting';
  byId('token').disabled = state === 'connecting';
  // A pending login can be cancelled by disconnecting.
  byId('disconnect').hidden = state === 'disconnected';
  for (const id of privateControls) byId(id).disabled = !connected;
  if (!connected) for (const id of ['prev','next']) byId(id).disabled = true;
}
function clearPrivateView(){
  byId('bookmarks').replaceChildren();byId('sources').replaceChildren();byId('answer').textContent='';byId('mode').textContent='';byId('page').textContent='';
  for (const id of ['question','url','title','file','filter','status-filter']) byId(id).value='';
  byId('empty').hidden=false;byId('empty').textContent='Connect to view your bookmarks.';
}
function switchAccount(token) {
  closeKnowledgePanel();
  activeSession = Object.freeze({token});
  offset=0; pageItems=[]; ++refreshSequence; queryBusy=false;
  clearPrivateView();
  byId('token').value='';
  setConnectionUI(token ? 'connecting' : 'disconnected');
  return activeSession;
}
byId('connect').onclick=async()=>{
  const token=byId('token').value.trim();
  if (!token) { msg('Enter an account token.'); return; }
  const context=switchAccount(token);
  msg('Connecting…');
  try {
    await refresh(context); assertCurrent(context);
    setConnectionUI('connected'); msg('');
  } catch(e) {
    if(context===activeSession) { switchAccount(''); msg(e.message); }
  }
};
byId('disconnect').onclick=()=>{switchAccount('');msg('Disconnected.'); byId('token').focus();};
byId('token').onkeydown=event=>{if(event.key==='Enter'&&!byId('connect').disabled) byId('connect').onclick();};
for (const id of ['filter','status-filter']) byId(id).oninput=()=>{if(connected) renderPage(activeSession);};
bind('refresh',ctx=>refresh(ctx));
bind('prev',ctx=>refresh(ctx,Math.max(0,offset-limit)));
bind('next',ctx=>refresh(ctx,offset+limit));
bind('add',async ctx=>{
  const url=byId('url').value, title=byId('title').value;
  if (!url.trim()) throw new Error('Enter a bookmark URL.');
  await api(ctx,'/bookmarks','POST',{url,title});
  assertCurrent(ctx);
  if (byId('url').value===url) byId('url').value='';
  if (byId('title').value===title) byId('title').value='';
  await refresh(ctx,0);assertCurrent(ctx);msg('Bookmark saved.');
});
bind('import',async ctx=>{
  const f=byId('file').files[0];
  if(!f)throw new Error('Select your browser HTML export.');
  if(f.size>2*1024*1024)throw new Error('File exceeds 2 MiB.');
  const html=await f.text();
  assertCurrent(ctx);
  const r=await api(ctx,'/import','POST',{html});
  assertCurrent(ctx);
  if (byId('file').files[0]===f) byId('file').value='';
  await refresh(ctx,0);assertCurrent(ctx);
  msg('Imported '+r.created+' · Existing '+r.existing+' · Invalid '+r.invalid);
});
function retrievalNote(r) {
  const state=r.retrieval?.semantic;
  const lexical=r.retrieval?.lexical;
  const semanticNote=state && state !== 'used' && state !== 'disabled' ? ' • Semantic search: '+state.replaceAll('_',' ') : '';
  return semanticNote+(lexical && lexical !== 'used'?' • Lexical search: '+lexical.replaceAll('_',' '):'');
}
async function query(context, ask) {
  if (!connected || queryBusy || context !== activeSession) return;
  const question=byId('question').value.trim();
  if (question.length < (ask ? 2 : 1)) { msg(ask ? 'Enter a question.' : 'Enter a search term.'); return; }
  queryBusy=true;
  byId('ask').disabled=true; byId('search').disabled=true;
  byId('mode').textContent=ask ? 'Searching saved content…' : 'Searching bookmarks…';
  byId('answer').textContent=''; byId('sources').replaceChildren();
  try {
    const r=await api(context,ask ? '/ask' : '/search','POST',ask ? {question} : {q:question});
    assertCurrent(context);
    if (ask) {
      byId('mode').textContent='Mode: '+r.mode+retrievalNote(r)+(r.mode==='ai'?' • Verify claims against excerpts.':'');
      byId('answer').textContent=r.answer;
      for(const s of r.sources){
        const li=element('li','',byId('sources'));li.value=s.id;
        link(s.title||s.url,s.url,li);element('p',s.excerpt,li).className='muted';
      }
    } else {
      byId('mode').textContent='Bookmark matches'+retrievalNote(r);
      byId('answer').textContent=r.items.length?'':'No matching bookmarks.';
      const displayed=new Set();
      for(const s of r.items){
        if(displayed.has(s.id))continue;
        displayed.add(s.id);
        const li=element('li','',byId('sources')); link(s.title||s.url,s.url,li);
        element('p',s.body||'Bookmark metadata only; no saved page text.',li).className='muted';
      }
    }
  } catch(e) {
    if(context===activeSession) byId('mode').textContent=e.message;
  } finally {
    if(context===activeSession) {
      queryBusy=false; byId('search').disabled=false; byId('ask').disabled=false;
    }
  }
}
byId('search').onclick=()=>query(activeSession,false);
byId('ask').onclick=()=>query(activeSession,true);
clearPrivateView();
setConnectionUI('disconnected');
