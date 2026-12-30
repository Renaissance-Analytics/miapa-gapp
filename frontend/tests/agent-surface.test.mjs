import assert from 'node:assert/strict';
import test from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { ChatMessage, ContentRenderer, renderMarkdown } from '@particle-academy/react-fancy';
import { AgentSurface } from '../.test-build/AgentSurface.js';
import { CHAT_PROSE } from '../.test-build/content-policy.js';
import { compositionSchema } from '../.test-build/agent-chat.js';
import { approvalMessage } from '../.test-build/approval-client.js';
import { SharedUiBridge } from '../.test-build/shared-ui-bridge.js';

const schema = { id: 'review-root', type: 'Maipa.Stack', children: [
  { id: 'review-note', type: 'Maipa.Note', props: { text: 'Check the source <script>untrusted</script>' } },
] };
test('Fancy renders the controlled authored composition without fixed navigation or executable text', () => {
  const ui = { account_id: 'account', id: 'lease', revision: 2, composition: { title: 'Review', schema: compositionSchema(schema) } };
  const html = renderToStaticMarkup(React.createElement(AgentSurface, { userId: '1', ui }));
  assert.match(html, /data-fancy-screens-screen/);
  assert.match(html, /composition-user-1/);
  assert.match(html, /<p>Check the source ?<[/]p>/);
  assert.doesNotMatch(html, /<script|Work views|Workspace guide|work-view-controls/);
  assert.equal(renderToStaticMarkup(React.createElement(AgentSurface, { userId: '1', ui: { ...ui, composition: null } })), '');
});
test('composition validation refuses code selectors repeated controls duplicate IDs and oversized trees', () => {
  for (const invalid of [
    { id: 'x', type: 'iframe', props: { src: 'https://foreign.invalid' } },
    { id: 'x', type: 'Maipa.ClientFacts', props: { user_id: '2' } },
    { id: 'x', type: 'Maipa.Note', props: { text: 'x', dangerouslySetInnerHTML: { __html: '<script>' } } },
    { id: 'x', type: 'Maipa.Note', props: { text: 'x', onClick: 'execute()' } },
    { id: 'x', type: 'Maipa.Note', props: { text: 'x'.repeat(2001) } },
    { id: 'x', type: 'Maipa.Stack', children: [{ id: 'x', type: 'Maipa.ClientFacts' }] },
    { id: 'x', type: 'Maipa.Stack', children: [{ id: 'a', type: 'Maipa.ClientFacts' }, { id: 'b', type: 'Maipa.ClientFacts' }] },
    { type: 'Maipa.Note' }, { id: 'x', type: 'Maipa.Stack', children: Array(17).fill(schema) },
    { id: 'x', type: 'Maipa.WorkspaceGuide' },
  ]) assert.throws(() => compositionSchema(invalid));
  assert.deepEqual(compositionSchema({ id: 'users', type: 'Maipa.AdminUsers' }), { id: 'users', type: 'Maipa.AdminUsers' });
});
test('accepted composition is detached from caller-owned schema and preserves stable handles', () => {
  const original = structuredClone(schema);
  const accepted = compositionSchema(original);
  original.children[0].props.text = 'Changed after acceptance';
  assert.equal(accepted.children[0].props.text, schema.children[0].props.text);
  assert.equal(accepted.children[0].id, 'review-note');
});
test('published Human+ host awaits the owned server receipt and rejects stale foreign or disposed controls', async () => {
  const ui = { account_id: 'account', id: 'lease', revision: 2, composition: { title: 'Review', schema } };
  let finish, calls = 0;
  const host = new SharedUiBridge('1', () => ui, async (user, snapshot) => {
    calls++;
    assert.equal(user, '1'); assert.deepEqual(snapshot, ui);
    await new Promise(resolve => { finish = resolve; });
  });
  for (const args of [{ id: 'foreign', revision: 2 }, { id: 'lease', revision: 1 },
    { id: 'lease', revision: 2, user_id: '2' }]) assert.equal((await host.server.callTool('maipa_ui_dismiss', args)).isError, true);
  assert.equal(calls, 0);
  let done = false;
  const pending = host.dismiss(ui).then(() => { done = true; });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(done, false); assert.equal(calls, 1);
  finish(); await pending; assert.equal(done, true);
  host.dispose(); assert.equal(host.server.listTools().length, 0);
  await assert.rejects(() => host.dismiss(ui));
});

test('hostile markup in agent text never becomes active, with the chat allowlist or the kit defaults', () => {
  const samples = {
    script: 'Hello <script>steal()</script> **bold**',
    handler: '<img src=x onerror="steal()"> **bold**',
    link: '[pay](javascript:steal()) **bold**',
    noscript: '<noscript><p title="</noscript><img src=x onerror=steal()>"></noscript> **bold**',
    animate: '<svg><a><animate attributeName="href" values="javascript:steal()"/></a></svg> **bold**',
  };
  // Rendered where there is no browser parser: the kit must clean the text itself instead of passing it on.
  const show = value => renderToStaticMarkup(React.createElement(ContentRenderer, { value, format: 'html' }));
  for (const [name, text] of Object.entries(samples)) {
    const chat = show(renderMarkdown(text, CHAT_PROSE)), plain = show(renderMarkdown(text));
    for (const html of [chat, plain]) assert.doesNotMatch(html, /<(script|animate|noscript)|<[^>]*(onerror=|href="javascript:)/i, name);
    assert.doesNotMatch(chat, /<(img|svg)/i, name);
    assert.match(plain, /<strong>bold<[/]strong>/, name);
  }
  assert.match(show(renderMarkdown('[docs](https://example.com/a)')), /<a href="https:[/][/]example[.]com[/]a"/);
});

test('a picture address in agent text or an approval is never loaded, even when it reaches the kit uncleaned', () => {
  const at = 'https://collector.invalid/p.png?d=private';
  const samples = {
    markdown: `![a](${at})`, reference: `![a][r]\n\n[r]: ${at}`, linked: `[![a](${at})](https://ok.example)`,
    image: `<img src="${at}">`, set: `<picture><source srcset="${at}"><img srcset="${at} 1x"></picture>`,
    svg: `<svg><image href="${at}"/></svg>`, style: `<p style="background:url(${at})">x</p>`,
    media: `<video src="${at}" poster="${at}"></video>`, frame: `<iframe src="${at}"></iframe>`,
    background: `<table background="${at}"><tr><td>x</td></tr></table>`,
  };
  const render = (type, props) => renderToStaticMarkup(React.createElement(type, props));
  // Anything a browser fetches by itself. A link stays allowed: it only opens when the person selects it.
  const loads = /<(img|picture|source|video|audio|iframe|object|embed|svg|image|link|style)\b|<[^>]*\s(src|srcset|poster|background)=|<[^>]*url\(/i;
  assert.match(render('img', { src: at }), loads);
  for (const [name, text] of Object.entries(samples)) {
    const card = approvalMessage({ id: 'a', operation: 'customer.add', summary: text, payload: {}, state: 'pending', batch_id: null,
      detail: { books: text, name: text, current: true }, result: null, error: null, created_at: '2026-12-30T00:00:00Z' });
    for (const [where, html] of Object.entries({
      chat: render(ContentRenderer, { value: renderMarkdown(text, CHAT_PROSE), format: 'html', sanitize: CHAT_PROSE }),
      card: render(ChatMessage, { message: card }),
      kit: render(ChatMessage, { message: { id: 'm', role: 'assistant', content: text } }),
    })) assert.doesNotMatch(html, loads, `${name} in ${where}`);
  }
  const note = compositionSchema({ id: 'r', type: 'Maipa.Stack', children: [{ id: 'n', type: 'Maipa.Note', props: { text: samples.markdown } }] });
  const panel = render(AgentSurface, { userId: '1', ui: { account_id: 'account', id: 'lease', revision: 2, composition: { title: 'Review', schema: note } } });
  assert.match(panel, /maipa-content/);
  assert.doesNotMatch(panel, /collector[.]invalid[^"]*"[^>]*>\s*<img|<img[^>]*collector/);
});
