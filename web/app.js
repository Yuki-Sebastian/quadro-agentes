'use strict';
// Todo texto vindo do banco entra na página por textContent (função h), nunca como HTML.
const $ = (s, r = document) => r.querySelector(s);
const PRIORIDADE = { baixa: 'Baixa', media: 'Média', alta: 'Alta', urgente: 'Urgente' };
const est = { csrf: null, rev: null, cards: [], colunas: [], conectado: false, board: 1, quadros: [], pais: [], card: null, aberto: null, arrastando: null, logado: false };

function h(tag, props = {}, ...filhos) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k === 'class') e.className = v;
    else if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
    else if (k in e) e[k] = v;
    else e.setAttribute(k, v);
  }
  e.append(...filhos.flat().filter(f => f != null && f !== false));
  return e;
}

function icone(nome) { // desenho fixo do index.html
  const NS = 'http://www.w3.org/2000/svg', s = document.createElementNS(NS, 'svg'), u = document.createElementNS(NS, 'use');
  s.setAttribute('class', 'ic');
  s.setAttribute('aria-hidden', 'true');
  u.setAttribute('href', '#ic-' + nome);
  s.append(u);
  return s;
}

async function api(metodo, caminho, dados) {
  let r;
  try {
    r = await fetch('/api' + caminho, {
      method: metodo,
      headers: { ...(dados ? { 'Content-Type': 'application/json' } : {}), ...(est.csrf ? { 'X-CSRF-Token': est.csrf } : {}) },
      body: dados ? JSON.stringify(dados) : undefined,
    });
  } catch {
    throw Object.assign(new Error('Sem contato com o quadro. Confira se ele está ligado.'), { rede: true });
  }
  const corpo = await r.json().catch(() => ({}));
  if (r.status === 401 && est.logado) { location.reload(); }
  if (!r.ok) throw new Error(corpo.error || `Erro ${r.status}.`);
  return corpo;
}

let tempoRecado;
function recado(texto) {
  const r = $('#recado');
  // Um diálogo aberto cobre a página inteira: o recado precisa estar dentro dele.
  ([...document.querySelectorAll('dialog[open]')].pop() || document.body).append(r);
  r.textContent = texto;
  clearTimeout(tempoRecado);
  tempoRecado = setTimeout(() => { r.textContent = ''; }, 5000);
}
const tentar = fn => async (...a) => { try { return await fn(...a); } catch (e) { recado(e.message); } };

// Envio de formulário: trava o botão e mostra o erro ao lado do que a pessoa digitou.
function aoEnviar(form, fn) {
  form.addEventListener('submit', async ev => {
    ev.preventDefault();
    const erro = $('.erro', form), botao = $('button:not([type=button])', form);
    if (erro) erro.hidden = true;
    botao.disabled = true;
    try { await fn(Object.fromEntries(new FormData(form)), form); }
    catch (e) { if (erro) { erro.textContent = e.message; erro.hidden = false; } else recado(e.message); }
    finally { botao.disabled = false; }
  });
}

const quando = iso => new Date(iso).toLocaleString('pt-BR', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' });
const dia = d => d.split('-').reverse().slice(0, d.slice(0, 4) === hoje().slice(0, 4) ? 2 : 3).join('/');
const nomeColuna = id => (est.colunas.find(c => c.id === id) || {}).name || id;
// Só chama atenção o prazo vencido ou a até 3 dias.
function prazo(due, feito) {
  const n = Math.round((Date.parse(due) - Date.parse(hoje())) / 864e5);
  if (feito || n > 3) return h('span', { class: 'prazo' }, 'Prazo ' + dia(due));
  return h('span', { class: 'prazo ' + (n < 0 ? 'vencido' : 'perto') }, n < 0 ? 'Venceu em ' + dia(due) : ['Vence hoje', 'Vence amanhã'][n] || `Vence em ${n} dias`);
}
function hoje() { const d = new Date(); return new Date(d - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10); }

// ------------------------------------------------------------ acesso
async function iniciar() {
  let s;
  try { s = await api('GET', '/status'); } catch { setTimeout(iniciar, 3000); return; }
  est.csrf = s.csrf;
  if (s.logged_in) return entrar();
  const setup = !s.configured, f = $('#form-acesso');
  f.dataset.setup = setup ? '1' : '';
  $('#acesso-titulo').textContent = setup ? 'Primeiro acesso' : 'Entrar no quadro';
  $('#acesso-texto').textContent = setup ? 'Digite o código mostrado no terminal onde o quadro foi ligado e crie uma senha com 10 caracteres ou mais.' : 'Use a senha que você criou no primeiro acesso.';
  $('#acesso-botao').textContent = setup ? 'Criar senha e entrar' : 'Entrar';
  document.querySelectorAll('.so-setup').forEach(e => { e.hidden = !setup; });
  f.elements.password.autocomplete = setup ? 'new-password' : 'current-password';
  $('#acesso').hidden = false;
  f.elements[setup ? 'code' : 'password'].focus();
}
aoEnviar($('#form-acesso'), async (d, f) => {
  const r = f.dataset.setup ? await api('POST', '/setup', d) : await api('POST', '/login', { password: d.password });
  est.csrf = r.csrf;
  f.reset();
  entrar();
});
function entrar() {
  est.logado = true;
  $('#acesso').hidden = true;
  $('#app').hidden = false;
  rota();
  ciclo();
}

// ------------------------------------------------------------ cores (tema.js guarda e aplica)
$('#cores').addEventListener('change', ev => window.tema?.trocar(ev.target.name, ev.target.value));
$('#cores').addEventListener('beforetoggle', () => {
  const r = $('#btn-cores').getBoundingClientRect(), s = $('#cores').style;
  s.top = r.bottom + 8 + 'px';
  const largura = Math.min(284, innerWidth - 32); // igual ao app.css; não deixa sair da tela em nenhum lado
  s.right = Math.max(16, Math.min(innerWidth - r.right, innerWidth - 16 - largura)) + 'px';
  for (const k of ['paleta', 'modo']) { const o = $(`#cores [name=${k}][value="${window.tema?.atual(k)}"]`); if (o) o.checked = true; }
});

// ------------------------------------------------------------ atualização
let cicloEm;
async function ciclo() {
  clearTimeout(cicloEm);
  if (!document.hidden) await atualizar();
  clearTimeout(cicloEm);
  cicloEm = setTimeout(ciclo, 2000);
}
document.addEventListener('visibilitychange', () => { if (!document.hidden && est.logado) ciclo(); });

async function atualizar() {
  const pedido = est.board;
  try {
    const b = await api('GET', `/board?board=${pedido}` + (est.rev ? '&rev=' + est.rev : ''));
    $('#sem-rede').hidden = true;
    if (!b.changed || est.arrastando || pedido !== est.board) return;
    Object.assign(est, { rev: b.rev, quadros: b.boards, pais: b.parents, cards: b.cards, colunas: b.columns, conectado: b.connected });
    $('#link-config').classList.toggle('problema', b.delivery_problem);
    $('#falha-aviso').hidden = !b.delivery_problem;
    $('#link-config').title = b.delivery_problem ? 'Um aviso aos agentes não chegou' : '';
    desenhar();
    if (est.aberto) await recarregarCard();
    if (!$('#tela-config').hidden) await desenharEntregas();
  } catch (e) {
    if (e.rede) $('#sem-rede').hidden = false;
    else if (!est.rev && est.board !== 1) { recado(e.message); location.hash = '#quadro/1'; }
  }
}

// ------------------------------------------------------------ quadro
const semAcento = t => t.normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
function visivel(c) {
  const resp = $('#filtro-resp').value, texto = semAcento($('#busca').value.trim());
  if (resp === '-' && c.assignee) return false;
  if (resp.startsWith('=') && c.assignee !== resp.slice(1)) return false;
  const pai = $('#filtro-pai').value;
  if (pai && String(c.parent_card_id || '-') !== pai) return false;
  return !texto || semAcento([`#${c.id}`, c.title, c.description, c.assignee, c.parent_title || '', ...c.labels].join(' ')).includes(texto);
}

function desenharFiltro() {
  const s = $('#filtro-resp'), atual = s.value;
  const nomes = [...new Set(est.cards.map(c => c.assignee).filter(Boolean))].sort((a, b) => a.localeCompare(b));
  if (atual.startsWith('=') && !nomes.includes(atual.slice(1))) nomes.push(atual.slice(1));
  s.replaceChildren(new Option('Todos os responsáveis', ''), new Option('Sem responsável', '-'), ...nomes.map(n => new Option(n, '=' + n)));
  s.value = atual;
  $('#nomes').replaceChildren(...nomes.map(n => h('option', { value: n })));
}

const opcoesPai = () => {
  const pais = new Map(est.pais.map(p => [p.id, p.title]));
  est.cards.forEach(c => { if (c.parent_card_id && !pais.has(c.parent_card_id)) pais.set(c.parent_card_id, c.parent_title); });
  return [...pais].map(([id, titulo]) => new Option(titulo, id));
};
function desenharAbas() {
  $('#abas').replaceChildren(...est.quadros.filter(b => !b.archived || b.id === est.board).map(b => {
    const a = h('a', { href: '#quadro/' + b.id, 'data-foco': 'q' + b.id }, b.name + (b.archived ? ' (arquivado)' : ''),
      b.waiting_count ? h('span', { class: 'espera', title: 'Aguardando você' }, b.waiting_count, h('span', { class: 'oculto' }, ' aguardando você')) : null);
    if (b.id === est.board) a.setAttribute('aria-current', 'page');
    return a;
  }));
  const f = $('#filtro-pai'), atual = f.value;
  f.hidden = est.board === 1;
  f.replaceChildren(new Option('Todos os cards principais', ''), new Option('Sem card principal', '-'), ...opcoesPai());
  f.value = atual;
  if (f.selectedIndex < 0) f.value = '';
  const ativos = [f, $('#filtro-resp')].filter(x => x.value).length;
  $('#btn-filtros').textContent = ativos ? `Filtros (${ativos})` : 'Filtros';
}

function desenhar() {
  desenharFiltro();
  desenharAbas();
  const quadro = $('#quadro'), foco = document.activeElement?.dataset?.foco;
  if (!quadro.children.length) {
    for (const c of est.colunas) {
      const lista = h('div', { class: 'cards' });
      const col = h('section', { class: 'coluna', id: 'col-' + c.id, 'aria-label': c.name }, h('h2', {}, c.name, h('span')), lista);
      prepararAlvo(col, lista, c.id);
      quadro.append(col);
      $('#atalhos').append(h('button', { type: 'button', id: 'ir-' + c.id, onclick: () => quadro.scrollTo({ left: col.offsetLeft - quadro.offsetLeft - 12, behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth' }) }));
      $('#form-card').elements.column.append(new Option(c.name, c.id));
    }
  }
  for (const c of est.colunas) {
    const todos = est.cards.filter(x => x.column === c.id), cards = todos.filter(visivel);
    const col = $('#col-' + c.id), chama = c.id === 'aguardando' && todos.length > 0;
    $('h2 span', col).textContent = cards.length === todos.length ? todos.length : `${cards.length} de ${todos.length}`;
    $('#ir-' + c.id).textContent = `${c.name} ${todos.length}`;
    col.classList.toggle('chama', chama);
    $('#ir-' + c.id).classList.toggle('chama', chama);
    $('.cards', col).replaceChildren(...(cards.length ? cards.map(desenharCard)
      : [h('p', { class: 'vazia' }, todos.length ? 'Nada com este filtro.'
        : c.id === 'a_fazer' && !est.conectado ? 'Os agentes ainda não recebem avisos: nenhum webhook está configurado.' : VAZIAS[c.id])]));
  }
  if (foco) $(`[data-foco="${foco}"]`)?.focus();
}
const VAZIAS = {
  ideias: 'Anote aqui o que ainda não é para fazer.',
  a_fazer: 'Mova um card para cá para avisar os agentes.',
  fazendo: 'O que os agentes pegaram aparece aqui.',
  revisao: 'Trabalho pronto, em conferência.',
  aguardando: 'Nada espera por você.',
  feito: 'Os cards terminados ficam aqui.',
};

function selosDaLista(c) {
  if (!c.items_total) return [];
  const pronto = c.items_done === c.items_total;
  return [h('span', { class: 'selo' + (pronto ? ' pronto' : ''), title: 'Itens feitos' }, `${c.items_done}/${c.items_total}` + (pronto ? ' · Tudo pronto' : '')),
    c.items_waiting ? h('span', { class: 'selo ambar' }, `${c.items_waiting} aguardando você`) : null].filter(Boolean);
}
function desenharCard(c) {
  const [conta, espera] = selosDaLista(c), selos = [];
  if (c.due) selos.push(prazo(c.due, c.column === 'feito'));
  if (c.priority !== 'media') selos.push(h('span', { class: 'selo ' + c.priority }, c.priority === 'urgente' ? 'Urgente' : 'Prioridade ' + PRIORIDADE[c.priority].toLowerCase()));
  c.labels.slice(0, 3).forEach(l => selos.push(h('span', { class: 'selo' }, l)));
  if (c.labels.length > 3) selos.push(h('span', { class: 'selo', title: c.labels.slice(3).join(', ') }, `+${c.labels.length - 3}`));
  const e = h('article', { class: 'card' + (c.items_total && c.items_done === c.items_total && c.column !== 'feito' ? ' pronto' : ''), draggable: true, 'data-id': c.id, onclick: () => abrirCard(c.id) },
    h('button', { type: 'button', class: 'titulo', 'data-foco': 't' + c.id, title: c.title.length > 110 ? c.title : '' }, h('span', {}, c.title)),
    c.parent_card_id ? h('div', { class: 'de' }, h('button', { type: 'button', class: 'link', 'data-foco': 'p' + c.id, title: 'Abrir o card principal', onclick: ev => { ev.stopPropagation(); abrirCard(c.parent_card_id); } }, 'de ' + c.parent_title)) : null,
    selos.length ? h('div', { class: 'selos' }, selos) : null,
    espera || null,
    conta ? h('div', { class: 'andamento' }, h('progress', { max: 1, value: c.items_done / c.items_total, 'aria-hidden': 'true' }), conta) : null,
    h('div', { class: 'pe' }, h('span', {}, '#' + c.id),
      c.comment_count ? h('span', { class: 'falas-n', title: 'Comentários' }, icone('fala'), c.comment_count, h('span', { class: 'oculto' }, c.comment_count === 1 ? ' comentário' : ' comentários')) : null,
      c.assignee ? h('span', { class: 'quem', title: 'Responsável' }, c.assignee) : null,
      h('button', { type: 'button', 'data-foco': 'm' + c.id, 'aria-label': `Mover para: ${c.title}`, onclick: ev => { ev.stopPropagation(); abrirMover(c); } }, 'Mover', icone('mover'))));
  e.addEventListener('dragstart', ev => {
    est.arrastando = c.id;
    ev.dataTransfer.setData('text/plain', String(c.id));
    ev.dataTransfer.effectAllowed = 'move';
    e.classList.add('arrastado');
  });
  e.addEventListener('dragend', () => { est.arrastando = null; e.classList.remove('arrastado'); limparAlvos(); });
  return e;
}
function limparAlvos() { document.querySelectorAll('.alvo,.antes').forEach(x => x.classList.remove('alvo', 'antes')); }
function prepararAlvo(col, lista, coluna) {
  const seguinte = y => [...lista.querySelectorAll('.card')].find(k => {
    const r = k.getBoundingClientRect();
    return Number(k.dataset.id) !== est.arrastando && y < r.top + r.height / 2;
  });
  col.addEventListener('dragover', ev => {
    if (!est.arrastando) return;
    ev.preventDefault();
    limparAlvos();
    col.classList.add('alvo');
    seguinte(ev.clientY)?.classList.add('antes');
  });
  col.addEventListener('dragleave', ev => { if (!col.contains(ev.relatedTarget)) limparAlvos(); });
  col.addEventListener('drop', ev => {
    if (!est.arrastando) return;
    ev.preventDefault();
    const id = est.arrastando, antes = seguinte(ev.clientY);
    est.arrastando = null;
    limparAlvos();
    // 0 não é número de card: quer dizer "no fim", também dentro da mesma coluna.
    mover(id, est.cards.find(c => c.id === id)?.column, coluna, antes ? Number(antes.dataset.id) : 0);
  });
}

// Só diz que o aviso chegou depois que o destino aceitou.
const SEM_WEBHOOK = 'Os agentes não foram avisados: nenhum webhook está configurado. Abra Configurações.';
let vezAviso = 0;
async function esperarEntrega(id) {
  for (let i = 0; i < 20; i++) {
    await new Promise(r => setTimeout(r, 1000));
    const e = (await api('GET', '/deliveries')).deliveries.find(x => x.id === id);
    if (e && (e.status !== 'pending' || e.error)) return e;
  }
  return null;
}
async function acompanharAviso(entrega, antes = '') {
  if (!entrega) return;
  const vez = ++vezAviso;
  if (entrega.status === 'failed') return recado(antes + SEM_WEBHOOK);
  recado(antes + 'Aviso na fila.');
  const e = await esperarEntrega(entrega.id);
  if (vez !== vezAviso) return; // já há um aviso mais novo na tela
  if (!e) recado('O aviso continua na fila. Veja Configurações.');
  else if (e.status === 'delivered') recado('Aviso entregue: o destino aceitou.');
  else recado(`O aviso ainda não chegou. ${e.error}` + (e.status === 'pending' ? ' O quadro vai tentar de novo.' : ' Veja Configurações.'));
}
const acompanhar = tentar(acompanharAviso);
const mover = tentar(async (id, era, coluna, antes) => {
  const c = await api('POST', `/cards/${id}/move`, { column: coluna, before_id: antes });
  await atualizar();
  const frase = `Card movido para ${nomeColuna(coluna)}.`;
  if (c.delivery) acompanhar(c.delivery, frase + ' ');
  else if (era !== coluna) recado(frase);
});
function abrirMover(c) {
  const d = $('#dlg-mover');
  $('#mover-opcoes').replaceChildren(...est.colunas.map(k => h('button', {
    type: 'button', disabled: k.id === c.column, onclick: () => { d.close(); mover(c.id, c.column, k.id); },
  }, k.name + (k.id === c.column ? ' (está aqui)' : k.id === 'a_fazer' && est.conectado ? ' (avisa os agentes)' : ''))));
  d.showModal();
}

// ------------------------------------------------------------ card aberto
const formCard = $('#form-card'), dlgCard = $('#dlg-card');
let original = null;
const camposDoForm = () => {
  const d = Object.fromEntries(new FormData(formCard));
  const { parent, ...resto } = d;
  return { ...resto, title: d.title.replace(/\s*\n\s*/g, ' '), labels: d.labels.split(',').map(x => x.trim()).filter(Boolean),
    ...($('#campo-pai').hidden ? {} : { parent_card_id: parent ? Number(parent) : null }) };
};
function prepararPai(board, escolhido, titulo) {
  const s = formCard.elements.parent;
  $('#campo-pai').hidden = board === 1;
  s.replaceChildren(new Option('Nenhum', ''), ...(board === est.board ? opcoesPai() : []));
  if (escolhido && ![...s.options].some(o => o.value === String(escolhido))) s.append(new Option(titulo, escolhido));
  s.value = escolhido || '';
}
function preencher(c) {
  prepararPai(c.board_id, c.parent_card_id, c.parent_title);
  for (const k of ['title', 'description', 'priority', 'due', 'assignee']) formCard.elements[k].value = c[k];
  formCard.elements.labels.value = c.labels.join(', ');
  original = camposDoForm();
}
const mudancas = () => Object.fromEntries(Object.entries(camposDoForm()).filter(([k, v]) => k !== 'column' && JSON.stringify(v) !== JSON.stringify(original[k])));

function abrirNovo() {
  est.aberto = null;
  formCard.reset();
  const pai = Number($('#filtro-pai').value) || null;
  prepararPai(est.board, est.board === 1 ? null : pai);
  $('#card-origem').hidden = true;
  formCard.elements.priority.value = 'media';
  original = camposDoForm();
  dlgCard.classList.add('novo');
  $('.erro', formCard).hidden = true;
  $('#campo-coluna').hidden = false;
  $('#card-cabeca').textContent = 'Novo card';
  $('#card-salvar').textContent = 'Criar card';
  $('#card-salvar').className = 'principal';
  dlgCard.showModal();
  formCard.elements.title.focus();
}
// No celular o card aberto mostra uma parte por vez; no computador o CSS mostra tudo.
function mostrarParte(parte) {
  dlgCard.dataset.parte = parte;
  document.querySelectorAll('#partes button').forEach(b => b.setAttribute('aria-pressed', b.dataset.parte === parte));
  if (parte === 'conversa') $('#conversa').scrollTop = $('#conversa').scrollHeight;
  else $('#card-lado').scrollTop = 0;
}
$('#partes').addEventListener('click', ev => { const b = ev.target.closest('button'); if (b) mostrarParte(b.dataset.parte); });
formCard.elements.title.addEventListener('keydown', ev => { if (ev.key === 'Enter' && !ev.isComposing) { ev.preventDefault(); formCard.requestSubmit(); } });
$('#btn-filtros').addEventListener('click', ev => ev.currentTarget.setAttribute('aria-expanded', $('#filtros').classList.toggle('abertos')));

const abrirCard = tentar(async id => {
  if (dlgCard.open && !podeFechar()) return;
  const c = await api('GET', '/cards/' + id);
  est.aberto = id;
  dlgCard.classList.remove('novo');
  $('#campo-coluna').hidden = true;
  $('#card-salvar').textContent = 'Salvar card';
  $('#card-salvar').className = '';
  $('#form-comentario').reset();
  dlgCard.querySelectorAll('.erro').forEach(e => { e.hidden = true; });
  $('#conversa').dataset.versao = '';
  $('#form-item').reset();
  preencher(c);
  mostrarCard(c);
  if (!dlgCard.open) dlgCard.showModal();
  mostrarParte(c.column === 'aguardando' ? 'conversa' : 'detalhes');
  $('#card-lado').scrollTop = 0;
  $('#conversa').scrollTop = $('#conversa').scrollHeight;
});
async function recarregarCard() {
  const id = est.aberto, c = await api('GET', '/cards/' + id);
  if (est.aberto !== id) return;
  if (!Object.keys(mudancas()).length) preencher(c); // não apaga o que a pessoa está digitando
  mostrarCard(c);
}
function comLinks(texto) {
  return texto.split(/(https?:\/\/[^\s<>"']*[^\s<>"'.,;:!?)\]])/).map((p, i) => i % 2 ? h('a', { href: p, target: '_blank', rel: 'noopener noreferrer' }, p) : p);
}
function mostrarLista(c) {
  const total = c.items_total, ligado = c.linked_board_id;
  $('#lista-conta').textContent = total ? `${c.items_done}/${total}` : '';
  $('#parte-lista').textContent = $('#lista-conta').textContent;
  $('#lista-barra').hidden = !total;
  $('#lista-barra').value = total ? c.items_done / total : 0;
  $('#lista-estado').replaceChildren(...selosDaLista(c).slice(c.items_done === total ? 0 : 1));
  $('#lista-estado').hidden = !$('#lista-estado').childElementCount;
  const foco = document.activeElement?.dataset?.foco;
  $('#itens').replaceChildren(...c.items.map(x => {
    const marca = h('input', { type: 'checkbox', checked: x.done, id: 'item-' + x.id, 'data-foco': 'i' + x.id, 'aria-label': x.title,
      onchange: tentar(async ev => {
        const caixa = ev.currentTarget;
        try { await api('PATCH', `/cards/${c.id}/items/${x.id}`, { done: caixa.checked }); }
        catch (e) { caixa.checked = !caixa.checked; throw e; }
        await atualizar();
      }) });
    if (x.card_id) return h('li', {}, marca, h('span', {}, h('button', { type: 'button', class: 'link' + (x.done ? ' feito' : ''), 'data-foco': 'c' + x.id, onclick: () => abrirCard(x.card_id) }, x.title)),
      x.due ? prazo(x.due, x.done) : null,
      h('span', { class: 'selo' + (x.column === 'aguardando' ? ' ambar' : ''), title: x.assignee ? 'Responsável: ' + x.assignee : '' }, nomeColuna(x.column)));
    return h('li', {}, marca, h('label', { htmlFor: marca.id, class: x.done ? 'feito' : '' }, x.title),
      h('button', { type: 'button', class: 'tirar', 'aria-label': 'Apagar item: ' + x.title, onclick: tentar(async () => {
        if (!confirm(`Apagar o item "${x.title}"?`)) return;
        await api('DELETE', `/cards/${c.id}/items/${x.id}`);
        await atualizar();
      }) }, icone('fechar')));
  }));
  if (foco) $(`#dlg-card [data-foco="${foco}"]`)?.focus();

  const subs = est.quadros.filter(b => b.id !== 1 && !b.archived), f = $('#form-ligar');
  f.hidden = c.board_id !== 1 || !!ligado || !subs.length;
  const s = f.elements.board, atual = s.value;
  s.replaceChildren(new Option('Escolha um quadro', ''), ...subs.map(b => new Option(b.name, b.id)));
  s.value = subs.some(b => String(b.id) === atual) ? atual : '';
  $('#ligado').hidden = !ligado;
  if (ligado) $('#ligado').replaceChildren(
    h('button', { type: 'button', onclick: () => { if (!podeFechar()) return; est.irPara = c.id; dlgCard.close(); location.hash = '#quadro/' + ligado; } }, 'Ver no quadro ' + c.linked_board_name),
    ...(total ? [] : [h('button', { type: 'button', class: 'discreto', onclick: tentar(async () => { await api('POST', `/cards/${c.id}/link`, { board_id: null }); await atualizar(); }) }, 'Desligar do quadro')]));
}
function mostrarCard(c) {
  est.card = c;
  $('#card-cabeca').textContent = `Card #${c.id} em ${nomeColuna(c.column)}` + (c.board_id === 1 ? '' : `, quadro ${c.board_name}`);
  $('#card-cabeca').classList.toggle('chama', c.column === 'aguardando');
  $('#parte-conversa').textContent = c.comments.length || '';
  const origem = $('#card-origem');
  origem.hidden = !c.parent_card_id;
  origem.replaceChildren('Item do card ', h('button', { type: 'button', class: 'link', onclick: () => abrirCard(c.parent_card_id) }, c.parent_title || ''));
  mostrarLista(c);
  $('#card-dica').textContent = est.conectado ? (c.column === 'a_fazer' ? 'Avisa os agentes para começar este card.' : 'Move o card para A fazer e avisa os agentes.')
    : 'Nenhum webhook está configurado: os agentes não serão avisados.';
  $('#comentario-dica').textContent = est.conectado ? 'Seu comentário avisa os agentes.' : 'Nenhum webhook está configurado: seu comentário não avisa os agentes.';
  const por = c.description_by;
  $('#descricao-por').hidden = !(por.edited && por.kind === 'agent');
  $('#descricao-por').textContent = `Editada por último por um agente: ${por.author}, ${quando(por.created_at)}`;
  const lista = $('#conversa'), noFim = lista.scrollHeight - lista.scrollTop - lista.clientHeight < 40;
  const versao = `${c.id}:${c.comments.length}`;
  if (lista.dataset.versao !== versao) {
    lista.dataset.versao = versao;
    lista.replaceChildren(...(c.comments.length ? c.comments.map(m => h('li', { class: 'fala ' + m.kind },
      h('header', {}, h('span', { class: 'papel-de' }, m.kind === 'agent' ? 'Agente' : 'Você'), h('b', {}, m.author), h('time', { dateTime: m.created_at }, quando(m.created_at))),
      h('p', {}, comLinks(m.text)))) : [h('li', { class: 'suave' }, 'Nenhuma mensagem ainda. Escreva abaixo para falar com os agentes.')]));
    if (noFim) lista.scrollTop = lista.scrollHeight;
  }
  $('#historico').replaceChildren(...c.history.map(x => h('li', {}, `${quando(x.created_at)}: ${x.kind === 'agent' ? 'Agente ' : ''}${x.author} ${ACOES[x.action](x)}`)).reverse());
}
const ACOES = {
  ligado: x => x.detail ? `ligou o card ao quadro ${x.detail}` : 'desligou o card do sub-quadro',
  criado: x => `criou o card em ${nomeColuna(x.to_col)}`,
  movido: x => `moveu de ${nomeColuna(x.from_col)} para ${nomeColuna(x.to_col)}`,
  enviado: () => 'mandou para os agentes de novo',
  responsavel: x => x.detail ? `definiu ${x.detail} como responsável` : 'tirou o responsável',
  arquivado: () => 'arquivou o card',
  restaurado: () => 'restaurou o card',
  titulo: x => `mudou o título: ${x.detail}`,
  descricao: () => 'mudou a descrição',
  prazo: x => `mudou o prazo: ${x.detail}`,
  prioridade: x => `mudou a prioridade: ${x.detail}`,
  etiquetas: x => `mudou as etiquetas: ${x.detail}`,
};

aoEnviar(formCard, async () => {
  if (est.aberto) {
    const m = mudancas();
    if (!Object.keys(m).length) return recado('Nada mudou neste card.');
    const c = await api('PATCH', '/cards/' + est.aberto, m);
    preencher(c);
    recado('Card salvo.');
  } else {
    const d = camposDoForm();
    await api('POST', '/cards', { ...d, board_id: est.board });
    original = d;
    dlgCard.close();
    recado(d.column === 'a_fazer' ? 'Card criado. Abra o card e use Mandar para os agentes quando quiser começar.' : 'Card criado.');
  }
  await atualizar();
});
aoEnviar($('#form-comentario'), async (d, f) => {
  const c = await api('POST', `/cards/${est.aberto}/comments`, { text: d.text });
  f.reset();
  await atualizar();
  $('#conversa').scrollTop = $('#conversa').scrollHeight;
  acompanhar(c.delivery, 'Comentário salvo. ');
});
async function acrescentar(titulos) {
  await api('POST', `/cards/${est.aberto}/items`, { titles: titulos });
  $('#form-item').reset();
  await atualizar();
}
aoEnviar($('#form-item'), d => acrescentar([d.title]));
$('#form-item').elements.title.addEventListener('paste', tentar(async ev => {
  const linhas = ev.clipboardData.getData('text').split(/\r?\n/).map(x => x.trim()).filter(Boolean);
  if (linhas.length < 2) return;
  ev.preventDefault();
  if (confirm(`Acrescentar ${linhas.length} itens, um por linha?`)) await acrescentar(linhas);
}));
aoEnviar($('#form-ligar'), async d => {
  const c = await api('POST', `/cards/${est.aberto}/link`, { board_id: Number(d.board) });
  await atualizar();
  recado(`Card ligado ao quadro ${c.linked_board_name}.`);
});
$('#comentario').addEventListener('keydown', ev => { if (ev.key === 'Enter' && (ev.ctrlKey || ev.metaKey)) { ev.preventDefault(); ev.target.form.requestSubmit(); } });
$('#card-mandar').addEventListener('click', tentar(async ev => {
  const b = ev.currentTarget;
  b.disabled = true;
  try {
    const m = mudancas(); // os agentes precisam ler a versão que está na tela
    if (Object.keys(m).length) preencher(await api('PATCH', '/cards/' + est.aberto, m));
    const c = await api('POST', `/cards/${est.aberto}/send`);
    await atualizar();
    acompanhar(c.delivery);
  } finally { b.disabled = false; }
}));
$('#card-mover').addEventListener('click', () => { if (est.card) abrirMover(est.card); });
$('#card-arquivar').addEventListener('click', tentar(async () => {
  if (!podeFechar()) return;
  await api('POST', `/cards/${est.aberto}/archive`);
  original = camposDoForm();
  $('#comentario').value = '';
  dlgCard.close();
  await atualizar();
  recado('Card arquivado. Ele fica em Gerenciar quadros, Cards arquivados.');
}));

function podeFechar() {
  const sujo = Object.keys(mudancas()).length || (est.aberto && $('#comentario').value.trim());
  return !sujo || confirm('Há texto que você ainda não salvou. Descartar?');
}
dlgCard.addEventListener('close', () => { est.aberto = null; });
dlgCard.addEventListener('cancel', ev => { if (ev.target === dlgCard && !podeFechar()) ev.preventDefault(); });
document.querySelectorAll('[data-fechar]').forEach(b => b.addEventListener('click', () => {
  const d = b.closest('dialog');
  if (d !== dlgCard || podeFechar()) d.close();
}));
$('#btn-novo').addEventListener('click', abrirNovo);
$('#busca').addEventListener('input', desenhar);
$('#filtro-resp').addEventListener('change', desenhar);
$('#filtro-pai').addEventListener('change', desenhar);

function desenharQuadros() {
  const mudar = (b, d) => tentar(async () => {
    await api('PATCH', '/boards/' + b.id, d);
    if (d.archived && est.board === b.id) location.hash = '#quadro/1';
    await atualizar();
    desenharQuadros();
  });
  $('#lista-quadros').replaceChildren(...est.quadros.map(b => h('li', {},
    h('div', {}, b.name, h('p', { class: 'suave dica' }, (b.card_count === 1 ? '1 card' : `${b.card_count} cards`) + (b.archived ? ', arquivado' : ''))),
    ...(b.id === 1 ? [] : [
      h('button', { type: 'button', onclick: () => { const nome = prompt('Novo nome do quadro', b.name); if (nome && nome.trim() !== b.name) mudar(b, { name: nome })(); } }, 'Renomear'),
      h('button', { type: 'button', onclick: mudar(b, { archived: !b.archived }) }, b.archived ? 'Restaurar' : 'Arquivar')]))));
}
$('#btn-quadros').addEventListener('click', () => { desenharQuadros(); $('#dlg-quadros').showModal(); });
aoEnviar($('#form-quadro'), async (d, f) => {
  const b = await api('POST', '/boards', d);
  f.reset();
  $('#dlg-quadros').close();
  location.hash = '#quadro/' + b.id;
});

async function desenharArquivados() {
  const { cards } = await api('GET', `/cards?archived=1&board=${est.board}`);
  $('#arquivados').replaceChildren(...(cards.length ? cards.map(c => h('li', {}, h('div', {}, `#${c.id} ${c.title}`),
    h('button', { type: 'button', onclick: tentar(async () => { await api('POST', `/cards/${c.id}/restore`); await desenharArquivados(); await atualizar(); recado(`Card restaurado em ${nomeColuna(c.column)}.`); }) }, 'Restaurar')))
    : [h('li', { class: 'suave' }, 'Nenhum card arquivado.')]));
}
$('#btn-arquivados').addEventListener('click', tentar(async () => { await desenharArquivados(); $('#dlg-quadros').close(); $('#dlg-arquivados').showModal(); }));

// ------------------------------------------------------------ configurações
const TIPOS = { 'card.ready': 'Card enviado', 'comment.created': 'Comentário', 'test.ping': 'Teste' };
const ESTADOS = { delivered: 'Entregue', failed: 'Falhou', pending: 'Na fila' };
const rota = tentar(async () => {
  const config = location.hash === '#config';
  const board = config ? est.board : Number((location.hash.match(/^#quadro\/(\d{1,15})$/) || [])[1] || 1);
  if (board !== est.board) {
    Object.assign(est, { board, rev: null });
    $('#filtro-pai').value = '';
    $('#quadro').scrollLeft = 0;
    await atualizar();
    if (est.irPara) { $('#filtro-pai').value = est.irPara; desenhar(); }
  }
  est.irPara = null;
  $('#tela-config').hidden = !config;
  $('#tela-quadro').hidden = config;
  $('#filtros').hidden = config;
  $('#btn-novo').hidden = config;
  $('#link-config').textContent = config ? 'Voltar ao quadro' : 'Configurações';
  $('#link-config').href = config ? '#quadro/' + est.board : '#config';
  $('#token-novo').hidden = true;
  $('#token-valor').value = '';
  if (!config) return;
  mostrarAjustes(await api('GET', '/settings'));
  await Promise.all([desenharEntregas(), desenharTokens()]);
});
window.addEventListener('hashchange', rota);

function mostrarAjustes(a) {
  const f = $('#form-conexao').elements;
  f.webhook_url.value = a.webhook_url;
  f.webhook_secret.value = '';
  f.webhook_secret.placeholder = a.webhook_secret_saved ? 'Segredo salvo' : '';
  $('#sem-webhook').hidden = !!(a.webhook_url && a.webhook_secret_saved);
  $('#dica-segredo').textContent = a.webhook_secret_saved ? 'Por segurança, o segredo salvo não aparece. Deixe vazio para manter o atual.' : 'Depois de salvo, o segredo não aparece mais aqui.';
  $('#form-nome').elements.user_name.value = a.user_name;
}
async function desenharEntregas() {
  const { deliveries } = await api('GET', '/deliveries');
  $('#entregas').replaceChildren(...(deliveries.length ? deliveries.map(e => h('li', {},
    h('div', {}, h('span', { class: 'estado ' + e.status }, ESTADOS[e.status]), ` · ${TIPOS[e.type]}${e.card_id ? ` #${e.card_id}` : ''} · ${quando(e.created_at)}`,
      e.http_status === 200 && e.status === 'delivered' ? ' · o destino já tinha recebido' : '',
      e.error ? h('p', { class: 'suave dica' }, e.error, e.status === 'pending' ? ` Tentativa ${e.attempts}. Próxima às ${new Date(e.next_at * 1000).toLocaleTimeString('pt-BR')}.` : '') : null),
    e.status === 'failed' ? h('button', { type: 'button', onclick: tentar(async () => { await api('POST', `/deliveries/${e.id}/resend`); await desenharEntregas(); }) }, 'Reenviar') : null))
    : [h('li', { class: 'suave' }, 'Nenhum aviso enviado ainda.')]));
}
async function desenharTokens() {
  const { tokens } = await api('GET', '/tokens');
  $('#tokens').replaceChildren(...tokens.map(t => h('li', {},
    h('div', {}, h('b', {}, t.name), h('p', { class: 'suave dica' }, t.last_used ? `Último uso: ${quando(t.last_used * 1000)}` : 'Nunca usado')),
    h('button', { type: 'button', onclick: tentar(async () => { if (confirm(`Revogar o token de ${t.name}? O agente perde o acesso na hora.`)) { await api('DELETE', '/tokens/' + t.id); await desenharTokens(); } }) }, 'Revogar'))));
}
aoEnviar($('#form-conexao'), async d => { mostrarAjustes(await api('PUT', '/settings', d)); recado('Conexão salva.'); });
$('#btn-testar').addEventListener('click', tentar(async () => {
  const f = $('#form-conexao').elements;
  if (f.webhook_secret.value || f.webhook_url.value !== (await api('GET', '/settings')).webhook_url) return recado('Salve a conexão antes de testar.');
  const { id } = await api('POST', '/settings/test');
  recado('Teste enviado. Aguardando resposta…');
  const e = await esperarEntrega(id);
  await desenharEntregas();
  recado(!e ? 'Ainda sem resposta. Veja a lista de entregas.' : e.status === 'delivered' ? 'Conexão funcionando.' : e.error);
}));
aoEnviar($('#form-token'), async (d, f) => {
  const { token } = await api('POST', '/tokens', d);
  f.reset();
  $('#token-valor').value = token;
  $('#token-novo').hidden = false;
  $('#token-valor').select();
  await desenharTokens();
});
aoEnviar($('#form-nome'), async d => { await api('PUT', '/settings', d); recado('Nome salvo.'); });
aoEnviar($('#form-senha'), async (d, f) => { est.csrf = (await api('POST', '/password', { ...d, revoke_tokens: !!d.revoke_tokens })).csrf; f.reset(); await desenharTokens(); recado(d.revoke_tokens ? 'Senha trocada e tokens revogados.' : 'Senha trocada.'); });
$('#btn-sair').addEventListener('click', tentar(async () => { await api('POST', '/logout'); location.hash = ''; location.reload(); }));

iniciar();
