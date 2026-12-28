// Browser tests for the cart and checkout. Orders only ever go to the mock replies below.
// Needs Node 20+ and Playwright with Chromium:  node --test tests/checkout.test.js
// If Playwright is installed outside this folder, set NODE_PATH to its node_modules.
const { test, before, after, beforeEach, afterEach } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const { chromium } = require('playwright');

const ROOT = path.join(__dirname, '..');
const TYPES = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml' };
const SAVED = { status: 200, json: { ok: true, number: 'CC-1001', total_cents: 1000 } };
const BAD_GATEWAY = { status: 502, contentType: 'text/html', body: '<h1>502 Bad Gateway</h1>' };

let server, base, browser, context, page, orders, reply;

before(async () => {
  server = http.createServer((req, res) => {
    const name = req.url === '/' ? 'index.html' : path.basename(req.url);
    const file = path.join(ROOT, name);
    if (!TYPES[path.extname(name)] || !fs.existsSync(file)) { res.writeHead(404).end(); return; }
    res.writeHead(200, { 'Content-Type': TYPES[path.extname(name)] }).end(fs.readFileSync(file));
  });
  await new Promise((done) => server.listen(0, '127.0.0.1', done));
  base = `http://127.0.0.1:${server.address().port}/`;
  browser = await chromium.launch();
});

after(async () => {
  if (browser) await browser.close();
  server.close();
});

beforeEach(async () => {
  context = await browser.newContext();
  context.setDefaultTimeout(3000);
  orders = [];
  reply = (route) => route.fulfill(SAVED);
  // Nothing leaves this computer, and orders get whatever `reply` says.
  await context.route((url) => !url.href.startsWith(base), (route) => route.abort());
  await context.route('**/api/orders', (route) => {
    orders.push(route.request().postDataJSON());
    return reply(route);
  });
  page = await context.newPage();
  await page.goto(base);
});

afterEach(() => context.close());

const store = (name) => page.evaluate((n) => localStorage.getItem(n), name);
const submit = () => page.click('#send-order');
const openCart = () => page.click('#cart-button');

async function addLoaf() {
  if (!(await page.isVisible('#cat-breads'))) await page.click('[data-cat="breads"]');
  await page.click('[data-id="artisan-loaf"] .add');
}

async function fillForm() {
  await page.fill('[name="name"]', 'Test Customer');
  await page.fill('[name="email"]', 'customer@example.com');
  await page.click('#cal-next');
  await page.locator('.cal-day:not(:disabled)').first().click();
}

async function readyToOrder() {
  await addLoaf();
  await openCart();
  await fillForm();
}

// Holds the reply until the returned function is called.
function holdReply(answer = SAVED) {
  let release;
  const held = new Promise((done) => { release = done; });
  reply = async (route) => { await held; await route.fulfill(answer); };
  return release;
}

async function sendError() {
  await page.waitForSelector('#send-error:visible');
  return page.textContent('#send-error');
}

// ---- One key per order ----
test('a retry after a refresh sends the same order key', async () => {
  reply = (route) => route.abort();
  await readyToOrder();
  await submit();
  await sendError();
  await page.reload();
  await openCart();
  await fillForm();
  await submit();
  await sendError();
  assert.equal(orders.length, 2);
  assert.equal(orders[1].order_key, orders[0].order_key);
});

test('the key is already saved while the order is on its way', async () => {
  const release = holdReply();
  await readyToOrder();
  const sent = page.waitForRequest('**/api/orders');
  await submit();
  await sent;
  const saved = await store('cozy-crumb-pending');
  release();
  assert.ok(saved && saved.includes(orders[0].order_key));
});

test('no customer details are kept in the browser', async () => {
  reply = (route) => route.abort();
  await readyToOrder();
  await submit();
  await sendError();
  const all = await page.evaluate(() => JSON.stringify([{ ...localStorage }, { ...sessionStorage }]));
  assert.doesNotMatch(all, /Test Customer|customer@example\.com/);
});

test('changing the cart starts a new order key', async () => {
  reply = (route) => route.abort();
  await readyToOrder();
  await submit();
  await sendError();
  await page.click('[data-act="plus"]');
  assert.equal(await store('cozy-crumb-pending'), null);
  await submit();
  await page.waitForFunction(() => !document.getElementById('send-order').matches(':disabled'));
  assert.notEqual(orders[1].order_key, orders[0].order_key);
});

test('a finished order clears its key and the cart', async () => {
  await readyToOrder();
  await submit();
  await page.waitForSelector('#order-thanks:visible');
  assert.equal(await store('cozy-crumb-pending'), null);
  assert.equal(await store('cozy-crumb-cart'), '[]');
});

// ---- Locked while sending ----
test('the form and cart lines are locked while the order is sending', async () => {
  const release = holdReply();
  await readyToOrder();
  await submit();
  const open = await page.locator('#order-form :is(input, textarea, button), #cart-lines button')
    .evaluateAll((els) => els.filter((el) => !el.matches(':disabled')).map((el) => el.name || el.id || el.textContent));
  release();
  assert.deepEqual(open, []);
});

test('closing the cart while sending can\'t change the cart or send twice', async () => {
  const release = holdReply();
  await readyToOrder();
  await submit();
  await page.click('#cart-close');
  await addLoaf();
  assert.equal(await page.textContent('#cart-count'), '1');
  await openCart();
  assert.ok(await page.isDisabled('[data-act="plus"]'));
  await page.evaluate(() => document.getElementById('order-form').requestSubmit());
  release();
  await page.waitForSelector('#order-thanks:visible');
  assert.equal(orders.length, 1);
});

test('a customer who closed the cart still hears the order is in', async () => {
  const release = holdReply();
  await readyToOrder();
  await submit();
  await page.click('#cart-close');
  release();
  await page.waitForFunction(() => /order is in/.test(document.getElementById('toast-text').textContent));
  await page.click('#toast-view');
  assert.ok(await page.isVisible('#order-thanks'));
});

test('everything unlocks after a problem, with the details still filled in', async () => {
  reply = (route) => route.fulfill(BAD_GATEWAY);
  await readyToOrder();
  await submit();
  await sendError();
  assert.ok(await page.isEnabled('[name="name"]'));
  assert.ok(await page.isEnabled('[data-act="plus"]'));
  assert.equal(await page.inputValue('[name="name"]'), 'Test Customer');
  reply = (route) => route.fulfill(SAVED);
  await submit();
  await page.waitForSelector('#order-thanks:visible');
  assert.equal(orders[1].order_key, orders[0].order_key);
});

// ---- What the customer is told ----
const UNCLEAR = [
  ['no connection', (route) => route.abort(), /connection/],
  ['a server error page', (route) => route.fulfill(BAD_GATEWAY), /on my end/],
  ['an unreadable success', (route) => route.fulfill({ status: 200, body: 'oops' }), /on my end/],
];
for (const [name, answer, expected] of UNCLEAR) {
  test(`${name}: says it's unclear, how to retry, and who to email`, async () => {
    reply = answer;
    await readyToOrder();
    await submit();
    const text = await sendError();
    assert.match(text, expected);
    assert.match(text, /not sure/);
    assert.match(text, /orders@ashleylates\.com/);
    assert.doesNotMatch(text, /didn't go through/);
  });
}

for (const status of [400, 409, 503]) {
  test(`a ${status} with a message shows that message and keeps the key`, async () => {
    reply = (route) => route.fulfill({ status, json: { ok: false, error: 'A message from the backend.' } });
    await readyToOrder();
    await submit();
    assert.equal(await sendError(), 'A message from the backend.');
    await submit();
    await page.waitForFunction(() => !document.getElementById('send-order').matches(':disabled'));
    assert.equal(orders[1].order_key, orders[0].order_key);
  });
}

test('the thank-you doesn\'t guarantee an emailed copy', async () => {
  await readyToOrder();
  await submit();
  await page.waitForSelector('#order-thanks:visible');
  const text = await page.textContent('#thanks-sent');
  assert.match(text, /order CC-1001/);
  assert.doesNotMatch(text, /on its way/);
});

// ---- Limits (the backend's are in app/cozy/main.py) ----
test('fields stop at the lengths the backend accepts', async () => {
  const limits = await page.locator('#order-form [maxlength]')
    .evaluateAll((els) => Object.fromEntries(els.map((el) => [el.name, el.maxLength])));
  assert.deepEqual(limits, { name: 120, email: 200, phone: 40, address: 500, notes: 2000 });
});

test('one item stops at 50, from the cart and from the menu', async () => {
  await page.evaluate(() => localStorage.setItem('cozy-crumb-cart',
    JSON.stringify([{ key: 'artisan-loaf', id: 'artisan-loaf', name: 'Loaf', size: '', qty: 49 }])));
  await page.reload();
  await openCart();
  await page.click('[data-act="plus"]');
  assert.equal(await page.textContent('#cart-lines .qty'), '50');
  assert.ok(await page.isDisabled('[data-act="plus"]'));
  await page.click('#cart-close');
  await addLoaf();
  assert.equal(await page.textContent('#cart-count'), '50');
  assert.match(await page.textContent('#toast-text'), /50/);
});

test('old and damaged saved carts are tidied up', async () => {
  await page.evaluate(() => localStorage.setItem('cozy-crumb-cart', JSON.stringify([
    { key: 'artisan-loaf', name: 'Loaf', qty: 60 },
    { key: 'chunky-biscoff|Dozen', name: 'Biscoff', size: 'Dozen', qty: '2' },
    { key: 'pumpkin-bread', name: 'Pumpkin', qty: 0 },
    { key: 'banana-bundt', name: 'Bundt' },
    { key: 'gone', name: 'Gone', qty: 1 },
    null,
  ])));
  await page.reload();
  await openCart();
  await fillForm();
  await submit();
  await page.waitForSelector('#order-thanks:visible');
  assert.deepEqual(orders[0].items, [
    { id: 'artisan-loaf', size: '', qty: 50 },
    { id: 'chunky-biscoff', size: 'Dozen', qty: 2 },
  ]);
  assert.equal(orders[0].total_cents, 50 * 1000 + 2 * 2400);
});

test('a saved cart that isn\'t a list counts as empty', async () => {
  await page.evaluate(() => localStorage.setItem('cozy-crumb-cart', '{"qty":1}'));
  await page.reload();
  await addLoaf();
  assert.equal(await page.textContent('#cart-count'), '1');
});

// ---- Address ----
test('a pickup order works right after a delivery order', async () => {
  await readyToOrder();
  await page.check('[value="Local delivery"]');
  await page.fill('[name="address"]', '1 Test Street');
  await submit();
  await page.click('#back-to-menu');
  await readyToOrder();
  await submit();
  await page.waitForSelector('#order-thanks:visible');
  assert.equal(orders.length, 2);
  assert.equal(orders[1].address, '');
});

test('the address box shows if the browser restored the delivery choice', async () => {
  await addLoaf();
  await page.evaluate(() => { document.querySelector('[value="Local delivery"]').checked = true; });
  await openCart();
  assert.ok(await page.isVisible('[name="address"]'));
});

// ---- Markup ----
test('the cart has no leftover copy message', async () => {
  assert.equal(await page.locator('#cart .copy-status').count(), 0);
});

test('every opened div is closed, and no more', () => {
  const html = fs.readFileSync(path.join(ROOT, 'index.html'), 'utf8');
  assert.equal(html.match(/<div\b/g).length, html.match(/<\/div>/g).length);
});
