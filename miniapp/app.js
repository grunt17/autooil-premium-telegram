const app = window.Telegram?.WebApp;
const labels = { engine: 'Моторное масло', atf: 'Масло для АКПП', mtf: 'Масло для МКПП' };
const verifiedImages = {
  1: 'product-1.jpg', 2: 'product-2.png', 3: 'product-3.png',
  4: 'product-4.jpg', 5: 'product-5.jpg', 6: 'product-6.jpg',
  7: 'product-7.png', 9: 'product-9.jpg', 10: 'product-10.png',
  11: 'product-11.jpg',
};
const currency = new Intl.NumberFormat('ru-RU', { style: 'currency', currency: 'RUB', maximumFractionDigits: 0 });
const get = id => document.getElementById(id);
const products = get('products');
const status = get('catalog-status');
const details = get('details');
const request = get('request');
const form = get('request-form');
const tabs = [...document.querySelectorAll('[data-category]')];
let items = [];
let category = 'engine';
let selection = null;
let requestType = 'selection';
let ready = false;

app?.ready();
app?.expand();
if (app?.isVersionAtLeast('6.1')) {
  app.setHeaderColor('#111414');
  app.setBackgroundColor('#111414');
  app.BackButton.onClick(() => (request.open ? request : details).close());
}

function node(tag, className, value) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (value !== undefined) element.textContent = value;
  return element;
}

function photo(item) {
  const box = node('span', 'photo');
  const filename = verifiedImages[item.id];
  if (!filename) {
    box.classList.add('photo-pending');
    box.textContent = 'Фото упаковки уточняется';
    return box;
  }
  const image = node('img');
  image.src = `/app/images/${filename}`;
  image.alt = `${item.name}, ${volume(item)}`;
  image.loading = 'lazy';
  image.decoding = 'async';
  image.addEventListener('error', () => {
    box.classList.add('photo-pending');
    box.textContent = 'Фото временно недоступно';
  }, { once: true });
  box.replaceChildren(image);
  return box;
}

function volume(item) {
  return [item.viscosity, item.volume ? `${item.volume} л` : ''].filter(Boolean).join(' · ');
}

function availability(item) {
  return item.stock > 0 ? `В наличии · ${item.stock} шт.` : 'Под заказ — уточнить';
}

function card(item) {
  const button = node('button', 'card');
  button.type = 'button';
  const itemInfo = node('span', 'card-info');
  itemInfo.append(node('span', 'card-name', item.name), node('span', 'meta', volume(item)),
    node('span', 'price', currency.format(item.price)),
    node('span', `availability${item.stock > 0 ? ' available' : ''}`, availability(item)));
  button.append(photo(item), itemInfo);
  button.addEventListener('click', () => {
    selection = item;
    get('details-title').textContent = item.name;
    const body = [photo(item), node('p', 'meta', volume(item)),
      node('p', 'price', currency.format(item.price)), node('p', 'availability', availability(item))];
    if (item.spec) body.push(node('p', '', item.spec));
    get('product-details').replaceChildren(...body);
    show(details);
  });
  return button;
}

function render() {
  if (!ready) return;
  const terms = get('query').value.toLocaleLowerCase('ru').trim().split(/\s+/).filter(Boolean);
  const matches = items.filter(item => item.category === category && terms.every(term =>
    [item.name, item.brand, item.viscosity, item.spec].join(' ').toLocaleLowerCase('ru').includes(term)));
  get('count').textContent = matches.length ? `Найдено: ${matches.length}` : '';
  status.hidden = Boolean(matches.length);
  status.textContent = terms.length ? 'Ничего не нашли. Попробуйте другое название или вязкость.' : 'В этой категории пока нет товаров.';
  products.replaceChildren(...matches.map(card));
}

async function load() {
  status.hidden = false;
  status.textContent = 'Загружаем каталог…';
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 15000);
  try {
    const response = await fetch('/app/catalog', { signal: controller.signal });
    if (!response.ok) throw new Error('Catalog unavailable');
    const catalog = await response.json();
    items = catalog.products;
    ready = true;
    render();
  } catch {
    const retry = node('button', 'subtle', 'Повторить');
    retry.type = 'button';
    retry.addEventListener('click', load);
    status.replaceChildren(node('p', '', 'Каталог временно недоступен.'), retry);
  } finally {
    clearTimeout(timeout);
  }
}

function show(dialog) {
  if (dialog.open) return;
  dialog.showModal();
  if (app?.isVersionAtLeast('6.1')) app.BackButton.show();
}

function openRequest(type, item = null) {
  requestType = type;
  selection = item;
  form.reset();
  if (details.open) details.close();
  get('request-title').textContent = { selection: 'Подбор масла', question: 'Оставить заявку', product: 'Заявка по товару' }[type];
  get('vehicle-fields').hidden = type !== 'selection';
  form.elements.vehicle.required = type === 'selection';
  form.elements.note.required = type === 'question';
  get('note-label').textContent = type === 'question' ? 'Ваш вопрос' : 'Комментарий';
  get('request-category').value = category;
  const product = get('request-product');
  product.hidden = !item;
  product.textContent = item ? `${item.name} · ${volume(item)}` : '';
  show(request);
}

for (const tab of tabs) {
  tab.addEventListener('click', () => {
    category = tab.dataset.category;
    for (const other of tabs) other.setAttribute('aria-pressed', String(other === tab));
    render();
  });
}
get('query').addEventListener('input', render);
for (const button of document.querySelectorAll('[data-request]')) {
  button.addEventListener('click', () => openRequest(button.dataset.request));
}
get('ask-product').addEventListener('click', () => openRequest('product', selection));
for (const dialog of [details, request]) {
  dialog.querySelector('[data-close]').addEventListener('click', () => dialog.close());
  dialog.addEventListener('click', event => { if (event.target === dialog) dialog.close(); });
  dialog.addEventListener('close', () => {
    if (!request.open && !details.open && app?.isVersionAtLeast('6.1')) app.BackButton.hide();
  });
}

form.addEventListener('submit', event => {
  event.preventDefault();
  const data = Object.fromEntries([...new FormData(form)].map(([key, value]) => [key, value.trim()]));
  const field = requestType === 'selection' ? form.elements.vehicle : form.elements.note;
  if (field.required && !field.value.trim()) {
    field.value = '';
    field.reportValidity();
    return;
  }
  const text = ['Здравствуйте! Пишу из мини-приложения AutoOil Premium.'];
  if (requestType === 'selection') {
    text.push('Нужен подбор масла.', labels[data.category], `Автомобиль: ${data.vehicle}`);
    if (data.year) text.push(`Год выпуска: ${data.year}`);
    if (data.power) text.push(`Двигатель или коробка: ${data.power}`);
  } else if (selection) {
    text.push(`Хочу уточнить по товару: ${selection.name} (${volume(selection)}).`);
  }
  if (data.note) text.push(data.note);
  const contact = new URL('https://wa.me/79950093945');
  contact.searchParams.set('text', text.join('\n'));
  if (app?.initData && app.isVersionAtLeast('6.1')) app.openLink(contact.href);
  else window.open(contact.href, '_blank', 'noopener,noreferrer');
});

load();
