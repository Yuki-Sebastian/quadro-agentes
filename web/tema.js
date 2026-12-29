'use strict';
// Cor e modo ficam neste navegador. Carrega antes do CSS para a página já abrir na cor certa.
window.tema = (() => {
  const VALORES = { paleta: ['verde', 'azul', 'lilas', 'rosa'], modo: ['auto', 'claro', 'escuro'] };
  const raiz = document.documentElement.dataset;
  const chave = k => 'quadro.' + k;
  function aplicar(k, v) { raiz[k] = VALORES[k].includes(v) ? v : VALORES[k][0]; }
  function ler() {
    for (const k of Object.keys(VALORES)) {
      let v = null;
      try { v = localStorage.getItem(chave(k)); } catch { /* sem armazenamento: usa o padrão */ }
      aplicar(k, v);
    }
  }
  ler();
  window.addEventListener('storage', ler); // outra aba trocou
  return {
    atual: k => raiz[k],
    trocar(k, v) {
      aplicar(k, v);
      try { localStorage.setItem(chave(k), raiz[k]); } catch { /* vale só até fechar a aba */ }
    },
  };
})();
