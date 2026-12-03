'use strict';
const panelFetch = (() => {
  const slot = 'fund-eval-session';
  const ticket = new URLSearchParams(location.hash.slice(1)).get('launch');
  if (ticket) history.replaceState(history.state, '', location.pathname + location.search);
  let session;
  async function authorize() {
    if (!ticket) return sessionStorage.getItem(slot) || '';
    sessionStorage.removeItem(slot);
    const response = await fetch('/api/session/exchange', {
      method: 'POST', headers: {Authorization: 'Bearer ' + ticket}, redirect: 'error',
    });
    if (!response.ok) throw Error('打开凭证已失效，请从 DSH 重新打开评测工作台。');
    const {session: token} = await response.json();
    sessionStorage.setItem(slot, token);
    return token;
  }
  return async (path, options = {}) => {
    const url = new URL(path, location.href);
    if (url.origin !== location.origin || !url.pathname.startsWith('/api/')) throw Error('无效的工作台请求');
    const headers = new Headers(options.headers);
    headers.set('Authorization', 'Bearer ' + await (session ??= authorize()));
    return fetch(url, {...options, headers, redirect: 'error'});
  };
})();
