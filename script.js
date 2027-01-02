// The Cozy Crumb: menu categories, cart, and checkout (orders go to the order backend in app/).
// Everything runs in the visitor's browser; nothing is charged online.
(function () {
  // The order backend on this same website (app/ in this folder): saves the order and emails it to Ashley.
  var ORDER_URL = '/api/orders';

  // Prices are kept in cents so $12.50 adds up exactly.
  function toCents(text) { return Math.round(parseFloat(String(text).replace('$', '')) * 100); }
  function money(cents) {
    var dollars = Math.floor(cents / 100), rest = cents % 100;
    return '$' + dollars + (rest ? '.' + String(rest).padStart(2, '0') : '');
  }
  // The current price of an item (and size) on this page, or null if it's no longer on the menu.
  function menuPrice(id, size) {
    var item = document.querySelector('.item[data-id="' + id + '"]');
    if (!item) return null;
    var sizes = item.querySelectorAll('.sizes input');
    if (sizes.length) {
      for (var i = 0; i < sizes.length; i++) if (sizes[i].value === size) return toCents(sizes[i].dataset.price);
      return null;
    }
    return item.dataset.price ? toCents(item.dataset.price) : null;
  }
  var STORE_KEY = 'cozy-crumb-cart';
  var PENDING_KEY = 'cozy-crumb-pending'; // the order key for this cart, so a retry after a refresh reuses it
  var MAX_QTY = 50;                       // most of one item per order (same limit in app/cozy/main.py)
  var ORDER_EMAIL = 'orders@ashleylates.com';

  document.getElementById('year') && (document.getElementById('year').textContent = new Date().getFullYear());

  // ---- Categories: tap one to show its items ----
  var buttons = document.querySelectorAll('.category');
  buttons.forEach(function (btn) {
    btn.addEventListener('click', function () {
      var target = document.getElementById(btn.getAttribute('aria-controls'));
      var opening = btn.getAttribute('aria-expanded') !== 'true';
      buttons.forEach(function (b) {
        b.setAttribute('aria-expanded', 'false');
        document.getElementById(b.getAttribute('aria-controls')).hidden = true;
      });
      if (opening) {
        btn.setAttribute('aria-expanded', 'true');
        target.hidden = false;
        target.scrollIntoView({ behavior: 'smooth', block: 'start' });
      }
    });
  });

  // ---- Cookie sizes update the shown price ----
  document.querySelectorAll('.sizes input').forEach(function (input) {
    input.addEventListener('change', function () {
      var item = input.closest('.item');
      item.querySelector('.price').textContent = money(toCents(input.dataset.price));
    });
  });

  // ---- Cart ----
  var cart = load();
  var pending = null;  // { key, items }: made once per checkout, and sent again if the customer has to retry
  var sending = false; // true while an order is on its way, when the cart and form can't change
  function load() {
    var saved;
    try { saved = JSON.parse(localStorage.getItem(STORE_KEY)); } catch (e) {}
    if (!Array.isArray(saved)) return [];
    // Prices saved earlier may be out of date: use today's prices from the menu on this page,
    // and drop anything that's no longer on it. Older carts could also hold more than MAX_QTY.
    return saved.map(function (l) {
      if (!l) return null;
      var id = l.id || String(l.key).split('|')[0];
      var cents = menuPrice(id, l.size || '');
      var qty = Math.min(Math.floor(Number(l.qty)), MAX_QTY);
      if (cents === null || !(qty >= 1)) return null;
      return { key: l.key, id: id, name: l.name, size: l.size || '', cents: cents, qty: qty };
    }).filter(Boolean);
  }
  function save() {
    pending = null; // the cart changed, so this is a new order
    try {
      localStorage.removeItem(PENDING_KEY);
      localStorage.setItem(STORE_KEY, JSON.stringify(cart));
    } catch (e) {}
  }
  // The key for ordering exactly this cart. Customer details are never saved with it.
  function checkoutKey() {
    var items = JSON.stringify(cart.map(function (l) { return [l.id, l.size, l.qty]; }));
    try { pending = JSON.parse(localStorage.getItem(PENDING_KEY)) || pending; } catch (e) {}
    if (!pending || !pending.key || pending.items !== items) pending = { key: newOrderKey(), items: items };
    try { localStorage.setItem(PENDING_KEY, JSON.stringify(pending)); } catch (e) {}
    return pending.key;
  }
  function newOrderKey() {
    if (window.crypto && crypto.randomUUID) return crypto.randomUUID();
    var a = new Uint8Array(16);
    (window.crypto || window.msCrypto).getRandomValues(a);
    return Array.prototype.map.call(a, function (b) { return ('0' + b.toString(16)).slice(-2); }).join('');
  }

  document.querySelectorAll('.item .add').forEach(function (btn) {
    btn.addEventListener('click', function () {
      if (sending) { showToast('Your order is being sent. One moment, please!'); return; }
      var item = btn.closest('.item');
      var size = item.querySelector('.sizes input:checked');
      var cents = toCents(size ? size.dataset.price : item.dataset.price);
      var key = item.dataset.id + (size ? '|' + size.value : '');
      var line = cart.find(function (l) { return l.key === key; });
      if (line && line.qty >= MAX_QTY) {
        showToast('You can order up to ' + MAX_QTY + ' of one item here. For more, email ' + ORDER_EMAIL + '.');
        return;
      }
      if (line) { line.qty += 1; }
      else { cart.push({ key: key, id: item.dataset.id, name: item.dataset.name, size: size ? size.value : '', cents: cents, qty: 1 }); }
      save(); render();
      bumpCart();
      showToast((size ? size.value + ' ' : '') + item.querySelector('h4').textContent + ' added to your cart!');
      btn.textContent = 'Added ✓';
      btn.classList.add('added');
      setTimeout(function () { btn.textContent = 'Add to cart'; btn.classList.remove('added'); }, 1400);
    });
  });

  var dialog = document.getElementById('cart');
  var linesEl = document.getElementById('cart-lines');
  var countEl = document.getElementById('cart-count');
  var totalEl = document.getElementById('cart-total');
  var emptyEl = document.getElementById('cart-empty');
  var totalRow = document.getElementById('cart-total-row');
  var form = document.getElementById('order-form');

  var cartButton = document.getElementById('cart-button');
  var toast = document.getElementById('toast');
  var toastTimer;
  function bumpCart() {
    cartButton.classList.remove('bump');
    void cartButton.offsetWidth; // restart the animation
    cartButton.classList.add('bump');
  }
  function showToast(msg) {
    document.getElementById('toast-text').textContent = msg;
    toast.hidden = false;
    toast.classList.remove('show'); void toast.offsetWidth; toast.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { toast.hidden = true; }, 3500);
  }
  document.getElementById('toast-view').addEventListener('click', function () { toast.hidden = true; openCart(); });

  function total() { return cart.reduce(function (t, l) { return t + l.cents * l.qty; }, 0); }

  function render() {
    var count = cart.reduce(function (t, l) { return t + l.qty; }, 0);
    countEl.textContent = count;
    linesEl.innerHTML = '';
    cart.forEach(function (l, i) {
      var li = document.createElement('li');
      li.innerHTML =
        '<div class="line-name"><strong></strong><span class="line-size"></span></div>' +
        '<div class="line-qty">' +
        '<button type="button" data-act="minus" aria-label="One less">−</button>' +
        '<span class="qty"></span>' +
        '<button type="button" data-act="plus" aria-label="One more">+</button>' +
        '</div>' +
        '<span class="line-price"></span>' +
        '<button type="button" class="line-remove" data-act="remove">Remove</button>';
      li.querySelector('strong').textContent = l.name;
      li.querySelector('.line-size').textContent = l.size;
      li.querySelector('.qty').textContent = l.qty;
      li.querySelector('.line-price').textContent = money(l.cents * l.qty);
      li.querySelectorAll('button').forEach(function (b) {
        b.disabled = sending || (b.dataset.act === 'plus' && l.qty >= MAX_QTY);
        b.addEventListener('click', function () {
          var act = b.dataset.act;
          if (act === 'plus') l.qty += 1;
          if (act === 'minus') l.qty -= 1;
          if (act === 'remove' || l.qty < 1) cart.splice(i, 1);
          save(); render();
        });
      });
      linesEl.appendChild(li);
    });
    totalEl.textContent = money(total());
    var empty = cart.length === 0;
    if (!empty) { document.getElementById('order-thanks').hidden = true; }
    emptyEl.hidden = !empty || !document.getElementById('order-thanks').hidden;
    totalRow.hidden = empty;
    form.hidden = empty;
  }

  function openCart() {
    render();
    updateAddress(); // some browsers bring back the delivery choice after a refresh
    if (dialog.showModal) dialog.showModal(); else dialog.setAttribute('open', '');
  }
  document.getElementById('cart-button').addEventListener('click', openCart);
  document.getElementById('cart-close').addEventListener('click', function () { dialog.close ? dialog.close() : dialog.removeAttribute('open'); });
  dialog.addEventListener('click', function (e) { if (e.target === dialog && dialog.close) dialog.close(); });

  // Show the address box only for delivery
  var addressField = document.getElementById('address-field');
  function updateAddress() {
    var delivery = form.querySelector('input[name="method"]:checked').value === 'Local delivery';
    addressField.hidden = !delivery;
    addressField.querySelector('textarea').required = delivery;
  }
  form.querySelectorAll('input[name="method"]').forEach(function (r) { r.addEventListener('change', updateAddress); });

  // ---- Calendar: pick a day; blocked days and the lead time are greyed out ----
  var LEAD_DAYS = 2;            // earliest day = today + 2 (1–2 day lead time)
  var MONTHS_AHEAD = 6;         // how far ahead customers can book
  var blocked = window.BLOCKED_DAYS || [];
  var dayInput = document.getElementById('order-day');
  var calGrid = document.getElementById('cal-grid');
  var calTitle = document.getElementById('cal-title');
  var calPicked = document.getElementById('cal-picked');
  var calError = document.getElementById('cal-error');
  var MONTH_NAMES = ['January','February','March','April','May','June','July','August','September','October','November','December'];
  var DAY_NAMES = ['Sunday','Monday','Tuesday','Wednesday','Thursday','Friday','Saturday'];
  function ymd(d) { return d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0'); }
  function pretty(d) { return DAY_NAMES[d.getDay()] + ', ' + MONTH_NAMES[d.getMonth()] + ' ' + d.getDate(); }
  var today = new Date(); today.setHours(0, 0, 0, 0);
  var earliest = new Date(today); earliest.setDate(earliest.getDate() + LEAD_DAYS);
  var firstMonth = new Date(today.getFullYear(), today.getMonth(), 1);
  var lastMonth = new Date(today.getFullYear(), today.getMonth() + MONTHS_AHEAD, 1);
  var viewMonth = new Date(earliest.getFullYear(), earliest.getMonth(), 1);
  var picked = null;

  function drawCalendar() {
    calTitle.textContent = MONTH_NAMES[viewMonth.getMonth()] + ' ' + viewMonth.getFullYear();
    document.getElementById('cal-prev').disabled = viewMonth <= firstMonth;
    document.getElementById('cal-next').disabled = viewMonth >= lastMonth;
    calGrid.innerHTML = '';
    ['S','M','T','W','T','F','S'].forEach(function (n) {
      var h = document.createElement('span'); h.className = 'cal-dow'; h.textContent = n; h.setAttribute('aria-hidden', 'true');
      calGrid.appendChild(h);
    });
    var start = viewMonth.getDay();
    for (var i = 0; i < start; i++) { calGrid.appendChild(document.createElement('span')); }
    var daysInMonth = new Date(viewMonth.getFullYear(), viewMonth.getMonth() + 1, 0).getDate();
    for (var dnum = 1; dnum <= daysInMonth; dnum++) {
      var date = new Date(viewMonth.getFullYear(), viewMonth.getMonth(), dnum);
      var key = ymd(date);
      var b = document.createElement('button');
      b.type = 'button';
      b.className = 'cal-day';
      b.textContent = dnum;
      var isBlocked = blocked.indexOf(key) !== -1;
      var tooSoon = date < earliest;
      if (isBlocked || tooSoon) {
        b.disabled = true;
        b.classList.add(isBlocked ? 'off' : 'past');
        b.setAttribute('aria-label', pretty(date) + (isBlocked ? ', not available' : ', too soon'));
        if (isBlocked) b.title = 'Not available';
      } else {
        b.setAttribute('aria-label', pretty(date));
        if (picked === key) { b.classList.add('selected'); b.setAttribute('aria-pressed', 'true'); }
        b.addEventListener('click', (function (k, dt) {
          return function () {
            picked = k; dayInput.value = pretty(dt);
            calPicked.textContent = 'You picked: ' + pretty(dt);
            calPicked.classList.add('chosen');
            calError.hidden = true;
            drawCalendar();
          };
        })(key, date));
      }
      calGrid.appendChild(b);
    }
  }
  document.getElementById('cal-prev').addEventListener('click', function () { viewMonth.setMonth(viewMonth.getMonth() - 1); drawCalendar(); });
  document.getElementById('cal-next').addEventListener('click', function () { viewMonth.setMonth(viewMonth.getMonth() + 1); drawCalendar(); });
  function resetCalendar() {
    picked = null; dayInput.value = '';
    calPicked.textContent = 'Tap an open day to choose it.'; calPicked.classList.remove('chosen');
    viewMonth = new Date(earliest.getFullYear(), earliest.getMonth(), 1);
    drawCalendar();
  }
  drawCalendar();

  var sendBtn = document.getElementById('send-order');
  var sendError = document.getElementById('send-error');

  function setSending(on) {
    sending = on;
    document.getElementById('order-fields').disabled = on;
    sendBtn.textContent = on ? 'Sending your order...' : 'Place my order';
    render();
  }

  // Without a clear answer the order may still have been saved, so never say that it failed.
  function unclear(why) {
    return why + ', so I\'m not sure your order came through. Please tap Place my order again without changing ' +
      'anything, and it won\'t be placed twice. If that doesn\'t work, email me at ' + ORDER_EMAIL + '.';
  }

  function finish(number) {
    document.getElementById('thanks-number').textContent = number ? ' (order ' + number + ')' : '';
    document.getElementById('order-thanks').hidden = false;
    cart = []; save();
    form.reset(); updateAddress(); resetCalendar();
    render();
    linesEl.innerHTML = '';
    setTimeout(function () { dialog.scrollTop = 0; }, 50);
    if (!dialog.open) showToast('Thank you! Your order is in.');
  }

  form.addEventListener('submit', function (e) {
    e.preventDefault();
    if (sending) return;
    if (!dayInput.value) {
      calError.hidden = false;
      calError.scrollIntoView({ behavior: 'smooth', block: 'center' });
      return;
    }
    var f = new FormData(form);
    var order = {
      order_key: checkoutKey(),
      name: f.get('name'), email: f.get('email'), phone: f.get('phone'),
      method: f.get('method'), address: f.get('method') === 'Local delivery' ? f.get('address') : '',
      pay: f.get('pay'), date: picked, notes: f.get('notes'), trap: f.get('cc_hp_extra') || '',
      // Only what was picked, and the total the customer sees. The website works out the prices
      // itself from the menu, and refuses the order if its total is different.
      items: cart.map(function (l) { return { id: l.id, size: l.size || '', qty: l.qty }; }),
      total_cents: total()
    };
    sendError.hidden = true;
    setSending(true);
    fetch(ORDER_URL, { method: 'POST', body: JSON.stringify(order), headers: { 'Content-Type': 'application/json' } })
      .then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (res) {
          if (!r.ok || !res.ok) {
            var err = new Error('order not confirmed');
            err.forCustomer = (typeof res.error === 'string' && res.error) || unclear('Something went wrong on my end');
            throw err;
          }
          return res;
        });
      })
      .then(function (res) {
        setSending(false);
        finish(res.number);
      }, function (err) {
        setSending(false);
        sendError.hidden = false;
        sendError.textContent = err.forCustomer || unclear('I couldn\'t get an answer over your connection');
        sendError.scrollIntoView({ behavior: 'smooth', block: 'center' });
        if (!dialog.open) showToast('Please check your order. There\'s a note in your cart.');
      });
  });

  // Once the thank-you has been seen, the next visit to the cart starts fresh
  dialog.addEventListener('close', function () {
    if (cart.length === 0) {
      document.getElementById('order-thanks').hidden = true;
      render();
    }
  });

  document.getElementById('back-to-menu').addEventListener('click', function () {
    if (dialog.close) dialog.close(); else dialog.removeAttribute('open');
    document.getElementById('order-thanks').hidden = true;
    render();
    document.getElementById('menu').scrollIntoView({ behavior: 'smooth' });
  });

  // ---- Backup for when the email app doesn't open ----
  var giftLink = document.getElementById('gifting-email');
  if (giftLink) giftLink.addEventListener('click', function () {
    document.getElementById('gift-backup').hidden = false;
  });
  var reviewLink = document.getElementById('review-email');
  if (reviewLink) reviewLink.addEventListener('click', function () {
    document.getElementById('review-backup').hidden = false;
  });

  function copyText(text, statusEl) {
    function done() { statusEl.textContent = 'Copied! Now paste it into an email or text.'; }
    function fallback() {
      var ta = document.createElement('textarea');
      ta.value = text; ta.setAttribute('readonly', ''); ta.style.position = 'fixed'; ta.style.opacity = '0';
      document.body.appendChild(ta); ta.select();
      try { document.execCommand('copy'); done(); } catch (e) { statusEl.textContent = 'Please select the text and copy it.'; }
      document.body.removeChild(ta);
    }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(done, fallback);
    } else { fallback(); }
  }
  document.querySelectorAll('.copy-button').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var box = btn.closest('.email-backup');
      var text = btn.dataset.copyText || document.getElementById(btn.dataset.copyFrom).value;
      copyText(text, box.querySelector('.copy-status'));
    });
  });

  render();
})();
