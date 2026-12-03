import sys
import os

file_path = r'D:\AI\tools\llm_router\ui\index.html'
new_content = r'''async function refreshStatus() {
  const s = await getJ('/gateway/status');
  const c = $('st-chip'); c.textContent = 'статус: ' + (s.program || '?') + ' def=' + (s.default || '?');
  c.className = 'chip ok';
  const box = $('providers'); box.innerHTML = '';
  (s.providers || []).forEach(p => {
    const d = document.createElement('div'); d.className = 'pcard';
    const ht = health[p.name] || {};
    const running = p.running;
    const colorClass = running ? 'on' : 'off';
    const btnText = running ? 'Остановить' : 'Запустить';
    const btnAction = running ? 'server_stop' : 'server_start';
    
    d.innerHTML = `
      <div class="top">
        <span class="dot ${colorClass}"></span>
        <b style="flex:1">${esc(p.name)}</b>
        <button class="btn-control" data-provider="${p.name}" data-action="${btnAction}">${btnText}</button>
      </div>
      <div class="meta">${esc(p.type || '')} · ${esc(p.base || 'cloud')}</div>
      <div class="meta">${ht.latency_ms !== undefined ? ('латентность ' + ht.latency_ms + ' мс · ключ ' + (ht.key_ok ? 'ok' : 'нет')) : '—'}</div>
    `;
    box.appendChild(d);
  });
  box.querySelectorAll('.btn-control').forEach(btn => {
    btn.onclick = async (e) => {
      const target = e.target;
      const provider = target.dataset.provider;
      const action = target.dataset.action;
      target.classList.add('busy');
      await cmdWait({cmd: 'server_control', provider, action, apply: true}, $('memmsg'), target, (res) => res.ok ? (action + ' OK') : (res.error || 'ошибка'));
    };
  });
  provNames = (s.providers || []).map(p => p.name);
  fillSelect('rprov', provNames, s.default); fillSelect('cprov', provNames, s.default);
}
async function refreshHealth(){health=(await cmd({cmd:'health_check'})).health||{};}
async function refreshModels() {
  const r = await cmd({cmd: 'models_list'});
  const s = await getJ('/gateway/status');
  const loaded = s.loaded_models || [];
  const box = $('models'); box.innerHTML = '';
  (r.models || []).forEach(m => {
    const row = document.createElement('div'); row.className = 'mrow';
    const isLoaded = loaded.includes(m.name || m);
    
    const span = document.createElement('span');
    span.innerHTML = esc(m.name || m) + ' <span class="meta">' + esc(m.provider || '') + '</span>' + (isLoaded ? '<span class="badge-in-mem">В памяти</span>' : '');
    row.appendChild(span);
    
    const b = document.createElement('button');
    if (isLoaded) {
      b.textContent = 'Выгрузить';
      b.onclick = async () => {
        b.classList.add('busy');
        const provider = m.provider || String(m.name || '').split(':')[0];
        await cmdWait({cmd: 'model_unload', model: m.name || m, provider, apply: true}, $('memmsg'), b, (res) => res.ok ? 'Выгружено' : (res.error || 'ошибка'));
      };
    } else {
      b.textContent = 'Загрузить';
      b.onclick = async () => {
        b.classList.add('busy');
        await cmdWait({cmd: 'model_switch', provider: m.provider || String(m.name || '').split(':')[0], model: m.name || m, apply: true}, $('memmsg'), b, fmtSwitch);
      };
    }
    row.appendChild(b);
    box.appendChild(row);
  });
}'''

with open(file_path, 'r', encoding='utf-8') as f:
    content = f.read()

# Using a simple pattern to replace the function block
# This is safer than exact match when dealing with whitespace/newlines
import re
pattern = r'async function refreshStatus\(\)\{.*?async function refreshModels\(\)\{\}.*?\}'
# The pattern above is too simple and might fail on nested braces.
# Let's find the start and end.

start_marker = 'async function refreshStatus()'
end_marker = 'async function refreshModels()'

# Find start
start_idx = content.find(start_marker)
if start_idx == -1:
    print("Error: start_marker not found")
    sys.exit(1)

# Find end of refreshModels
# It ends with '});' at the end of the loop.
# Let's search for the next occurrences of 'async function refreshRoutes' to find the end.
end_marker_next = 'async function refreshRoutes()'
end_idx = content.find(end_marker_next, start_idx)
if end_idx == -1:
    print("Error: end_marker not found")
    sys.exit(1)

new_content = content[:start_idx] + new_content + content[end_idx:]

with open(file_path, 'w', encoding='utf-8') as f:
    f.write(new_content)

print("Replacement successful")
