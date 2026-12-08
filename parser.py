import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlencode

import pandas as pd
import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
DEFAULT_SETTINGS = dict(min_year=2018, max_year=2024, min_price=0, max_price=3500000)
PROJECT_COLUMNS = ['source', 'listing_id', 'url', 'observed_at', 'brand', 'model', 'model_key',
    'title', 'year', 'price_rub', 'mileage_km', 'engine_l', 'power_hp', 'fuel',
    'transmission', 'drive', 'body', 'color', 'steering', 'owners', 'condition',
    'pts', 'customs', 'city', 'publication_date_text', 'views', 'accident_claim', 'tax_text']

FIELDS = [
    'source', 'listing_id', 'url', 'observed_at', 'record_kind', 'title',
    'brand', 'model', 'generation', 'trim', 'year', 'price_rub',
    'price_basis', 'price_date', 'mileage_km', 'engine_text',
    'engine_l', 'power_hp', 'fuel', 'transmission', 'drive', 'body',
    'color', 'steering', 'owners', 'condition', 'pts', 'customs',
    'region', 'city', 'seller_type', 'publication_date',
    'publication_date_text', 'views', 'status', 'accident_claim',
    'accident_evidence', 'accident_report', 'accident_report_evidence',
    'country_of_import', 'country_evidence', 'purchase_date',
    'purchase_price_foreign', 'purchase_currency', 'photo_count',
    'details_fetched', 'error', 'attributes_json',
]

def text(node):
    return re.sub(r'\s+', ' ', node.get_text(' ', strip=True)).strip() if node else ''

def number(value):
    match = re.search(r'\d[\d\s\u00a0,]*', str(value or ''))
    return int(re.sub(r'\D', '', match.group())) if match else None

def decimal(value):
    match = re.search(r'\d+(?:[.,]\d+)?', str(value or ''))
    return float(match.group().replace(',', '.')) if match else None

def engine_parts(value):
    value = value.lower()
    volume = re.search(r'(\d+(?:[.,]\d+)?)\s*л(?!\s*\.)\b', value)
    power = re.search(r'(\d+)\s*л\.\s*с\.', value)
    fuel = next((f for f in ['гибрид', 'электро', 'дизель', 'бензин', 'газ'] if f in value), None)
    return {
        'engine_l': decimal(volume.group(1)) if volume else None,
        'power_hp': int(power.group(1)) if power else None,
        'fuel': fuel,
    }

def accident_claim(description):
    sentences = re.split(r'[.!?;\n]+', description or '')
    negative, positive = [], []
    for sentence in sentences:
        sentence = re.sub(r'\s+', ' ', sentence).strip()
        low = sentence.lower()
        if not re.search(r'дтп|авари', low):
            continue
        if re.search(r'примем\s+ваш|принимаем\s+ваш|покупаем\s+авто|выкуп\s+авто|в\s+любом\s+состоянии', low):
            continue
        if re.search(r'без\s+дтп|не\s+(?:был[ао]?\s+в\s+|участвовал[ао]?\s+в\s+)?дтп|дтп\s+не\s+(?:было|участвовал)|без\s+авар|не\s+участвовал[ао]?\s+в\s+авари', low):
            negative.append(sentence)
        elif re.search(r'(?:был[ао]?|после|участвовал[ао]?|попал[ао]?)\s+(?:в\s+)?дтп|дтп\s*[:\-]?\s*[1-9]|после\s+авари', low):
            positive.append(sentence)
    status = 'conflicting_claims' if positive and negative else 'seller_reports_accident' if positive else 'seller_claims_no_accidents' if negative else 'unknown'
    evidence = ' | '.join(dict.fromkeys(positive + negative))[:800]
    evidence = re.sub(r'(?<!\d)(?:\+7|8)[\s(\d)\-]{9,18}\d', '[телефон удалён]', evidence)
    return status, evidence

def parse_fjwl_catalog(html, script, metadata):
    start = re.search(r'\b(?:let|var|const)\s+arrCars\s*=\s*', script)
    if not start:
        raise ValueError('Не найдена публичная переменная каталога arrCars.')
    cars, _ = json.JSONDecoder().raw_decode(script[start.end():])
    rows = []
    for item in cars:
        row = dict.fromkeys(FIELDS)
        url = urljoin('https://fromjapan-vl.ru/', item['href'])
        row.update(source='fjwl', listing_id=urlsplit(url).path, url=url,
                   observed_at=metadata['observed_at'], record_kind='importer_purchase_example',
                   title=item.get('title'), year=number(item.get('year')),
                   price_rub=number(item.get('price')), price_basis='importer_catalog_price_vladivostok_historical',
                   status='purchase_example', accident_claim='unknown', accident_report='not_available', details_fetched=False)
        rows.append(row)
    return rows

def parse_fjwl_detail(row, html, metadata):
    row = dict(row)
    soup = BeautifulSoup(html, 'html.parser')
    table = soup.select_one('.car__table')
    if not table:
        raise ValueError('Не найдена таблица карточки импортёра.')
    raw = text(table)
    attributes = {}
    for p in table.select('.car__spec p'):
        if ':' in text(p):
            key, value = text(p).split(':', 1)
            attributes[key.strip()] = value.strip()
    row['engine_l'] = number(attributes.get('Объем')) / 1000 if number(attributes.get('Объем')) else None
    row['mileage_km'] = number(attributes.get('Пробег'))
    row['year'] = number(attributes.get('Год')) or row['year']
    row['engine_text'] = attributes.get('Объем')
    if match := re.search(r'Дата покупки:\s*(\d{2}\.\d{2}\.\d{4})', raw):
        row['purchase_date'] = datetime.strptime(match.group(1), '%d.%m.%Y').date().isoformat()
        row['price_date'] = row['purchase_date']
    page_price = number(text(soup.select_one('#price_rub')))
    if page_price:
        row['price_rub'] = page_price
    if match := re.search(r'Цена покупки[^:]*:\s*([\d,\s]+)\s*(¥|₩|CNY|JPY|KRW)', raw):
        row['purchase_price_foreign'] = number(match.group(1))
        row['purchase_currency'] = {'¥': 'JPY', '₩': 'KRW'}.get(match.group(2), match.group(2))
    # Маркеры URL помечаем как предположение; знак ¥ и шаблон заголовка не доказывают страну.
    path = urlsplit(row['url']).path
    row['country_of_import'] = 'Китай' if '_China_' in path else 'Корея' if '_KR_' in path else None
    row['country_evidence'] = 'URL marker; unverified' if row['country_of_import'] else None
    row['photo_count'] = len(soup.select('a.colorbox'))
    row['details_fetched'] = True
    row['observed_at'] = metadata['observed_at']
    row['attributes_json'] = json.dumps(attributes, ensure_ascii=False)
    return row

def in_scope(row, min_year=2018, max_year=2024, max_price=3500000, min_price=0):
    return row.get('year') is not None and min_year <= row['year'] <= max_year and row.get('price_rub') is not None and 0 < row['price_rub'] <= max_price and row['price_rub'] >= min_price

def key(value):
    value = value.upper().strip()
    for wrong, right in {
        'VOLKS WAGEN': 'VOLKSWAGEN', 'VOLKSWAGNEN': 'VOLKSWAGEN',
        'HUYNDAI': 'HYUNDAI', 'HYUNDAY': 'HYUNDAI', 'HYUNNDAY': 'HYUNDAI',
        'SSANG YONG': 'SSANGYONG', 'SSANG YOND': 'SSANGYONG',
        'MERCEDES BENZ': 'MERCEDES-BENZ', 'STEP WAGON': 'STEPWGN',
        'STEPWAGON': 'STEPWGN', 'LEVROG': 'LEVORG', 'COLRAY': 'COOLRAY',
        'COOPEN': 'COPEN', 'GOLF VARIAT': 'GOLF VARIANT',
    }.items():
        value = value.replace(wrong, right)
    value = re.sub(r'\b(?:4WD|2WD|HYBRID|HV|PHEV|TURBO|CUSTOM)\b', '', value)
    value = re.sub(r'\s+', ' ', value).strip()
    if value.startswith('BMW '):
        value = re.sub(r'^BMW ([1-8])\d{2}[A-Z]*(?:\s+.*)?$', r'BMW \1 SERIES', value)
    if value.startswith('MERCEDES-BENZ '):
        value = re.sub(r'^(MERCEDES-BENZ) ([ABCE])\s*\d+[A-Z]*$', r'\1 \2 CLASS', value)
        value = re.sub(r'^(MERCEDES-BENZ) (CLA|GLA|GLB)\s*\d+[A-Z]*$', r'\1 \2 CLASS', value)
    replacements = {
        'TOYOTA FIELDER': 'TOYOTA COROLLA FIELDER',
        'TOYOTA FILDER': 'TOYOTA COROLLA FIELDER',
        'TOYOTA COROLLA FILDER': 'TOYOTA COROLLA FIELDER',
        'TOYOTA AXIO': 'TOYOTA COROLLA AXIO',
        'MINI COOPER': 'MINI HATCH',
    }
    value = replacements.get(value, value)
    return re.sub(r'[^A-ZА-ЯЁ0-9]', '', value)

def model_key_from_url(url):
    parts = urlsplit(url).path.strip('/').split('/')
    brand, model = parts[3:5]
    if brand == 'bmw':
        model = re.sub(r'^([1-8])er$', r'\1 series', model)
    model = model.replace('_klasse', ' class').replace('_', ' ')
    return key(brand + ' ' + model)

def parse_export(payload, settings=None):
    settings = settings or DEFAULT_SETTINGS
    result = []
    details = {x['url']: x for x in payload.get('details', [])}
    for values in payload['rows']:
        item = dict(zip(payload['columns'], values))
        row = dict.fromkeys(FIELDS)
        row.update({name: item.get(name) for name in ['url', 'title', 'color', 'engine_text', 'body', 'drive', 'transmission', 'trim', 'city']})
        parts = urlsplit(row['url']).path.strip('/').split('/')
        row.update(source='autoru', listing_id=parts[-1], brand=parts[3], model=parts[4],
                   year=number(item['year']), price_rub=number(item['price_text']),
                   mileage_km=number(item['mileage_text']), region=payload.get('region'),
                   observed_at=item.get('listing_observed_at') or payload['observed_at'], record_kind='russian_listing',
                   price_basis='asking_price_before_visible_conditional_discounts',
                   status='active', accident_claim='unknown', accident_report='not_available', details_fetched=False)
        row.update(engine_parts(row['engine_text'] or ''))
        if row['url'] in details:
            detail = details[row['url']]
            attributes = detail['attributes']
            for label, field in {'Владельцы': 'owners', 'Руль': 'steering', 'Состояние': 'condition', 'ПТС': 'pts', 'Таможня': 'customs', 'Коробка': 'transmission'}.items():
                row[field] = attributes.get(label)
            row['publication_date_text'] = detail.get('publication_date_text')
            row['observed_at'] = detail.get('observed_at', row['observed_at'])
            row['error'] = detail.get('error')
            row['views'] = number(detail.get('views'))
            if attributes.get('Двигатель'):
                row['engine_text'] = attributes['Двигатель']
                row.update(engine_parts(row['engine_text']))
            if attributes.get('Год выпуска'):
                row['year'] = number(attributes['Год выпуска'])
            if attributes.get('Пробег'):
                row['mileage_km'] = number(attributes['Пробег'])
            if detail.get('price_text'):
                row['price_rub'] = number(detail['price_text'])
            evidence = detail.get('accident_report_evidence')
            if evidence:
                row['accident_report_evidence'] = evidence
                row['accident_report'] = 'platform_reports_no_accidents' if 'Не было ДТП' in evidence else 'platform_reports_accident'
            row['accident_claim'], row['accident_evidence'] = accident_claim('\n'.join(detail.get('accident_sentences', [])))
            row['attributes_json'] = json.dumps(attributes, ensure_ascii=False)
            row['details_fetched'] = bool(attributes) and not bool(row['error'])
        if in_scope(row, settings['min_year'], settings['max_year'], settings['max_price'], settings['min_price']):
            result.append(row)
    return result

PAGE_READER = r"""
function extractAutoRuPage(settings = {}) {
  if (location.hostname !== 'auto.ru') throw new Error('Откройте страницу Авто.ру');
  const columns = ['url', 'title', 'year', 'price_text', 'mileage_text', 'color',
    'engine_text', 'body', 'drive', 'transmission', 'trim', 'city', 'listing_observed_at'];
  const rows = Array.from(document.querySelectorAll('a[href*="/cars/used/sale/"]'))
    .filter(a => a.parentElement?.className === 'ListingItemTitle')
    .map(a => {
      let card = a;
      while (card.parentElement && !String(card.className).includes('ListingItemUniversal__snippet')) {
        card = card.parentElement;
      }
      const lines = card.innerText.split('\n').map(s => s.replace(/\s+/g, ' ').trim()).filter(Boolean);
      const yearIndex = lines.findIndex(s => /^20\d{2}$/.test(s));
      const trimIndex = lines.indexOf('Комплектация');
      if (yearIndex < 5) throw new Error('Изменилась структура карточки: проверьте поля');
      return [a.href, a.innerText.trim(), lines[yearIndex],
        lines.find(s => /^[\d ]+ ₽$/.test(s)), lines[yearIndex + 1],
        lines[yearIndex - 5], lines[yearIndex - 4], lines[yearIndex - 3],
        lines[yearIndex - 2], lines[yearIndex - 1],
        trimIndex >= 0 ? lines[trimIndex + 1] : null,
        lines.at(-1)?.split(',')[0], new Date().toISOString()];
    });
  const attributes = Object.fromEntries(Array.from(document.querySelectorAll('li[class*="CardInfoSummary"]'))
    .map(element => {
      const lines = element.innerText.split('\n').map(s => s.trim()).filter(Boolean);
      return [lines[0], lines.slice(1).join(' ')];
    }).filter(([name]) => name !== 'Госномер'));
  const buttons = Array.from(document.querySelectorAll('button')).filter(e => e.getClientRects().length).map(e => e.innerText.trim());
  const region = settings.region_name
    ? buttons.find(value => value === settings.region_name)
    : buttons.find(value => value.includes('федеральный округ'));
  if (settings.region_name && !region) throw new Error('Проверьте выбранный регион в браузере');
  const header = (document.querySelector('h1')?.parentElement?.parentElement?.innerText || '').replace(/\u00a0/g, ' ');
  const commentTitle = Array.from(document.querySelectorAll('h2,h3,h4')).find(e => e.innerText === 'Комментарий продавца');
  const description = commentTitle?.parentElement?.parentElement?.innerText || '';
  const sentences = description.split(/[.!?;\n]+/).filter(s => /дтп|авари/i.test(s)).map(s => s.trim()).slice(0, 20);
  const report = Array.from(document.querySelectorAll('div,span'))
    .filter(e => e.getClientRects().length && e.childElementCount === 0 && /^(Не было ДТП|Было ДТП|\d+ ДТП)$/.test(e.innerText.trim()))
    .map(e => e.parentElement.innerText).find(value => /официальн|баз[ае]|источни/i.test(value));
  return {
    observed_at: new Date().toISOString(),
    url: location.href,
    region: region || null,
    collection_method: 'own_parser_on_browser_dom',
    columns, rows,
    details: document.querySelector('h1') && Object.keys(attributes).length
      ? [{url: location.href, attributes, observed_at: new Date().toISOString(),
        publication_date_text: header.match(/\b\d{1,2} (?:января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря)(?: \d{4})?/)?.[0] || null,
        views: header.match(/([\d ]+) \(\d+ сегодня\)/)?.[1]?.trim() || null,
        price_text: header.match(/[\d ]+ ₽/)?.[0]?.trim() || null,
        accident_sentences: sentences, accident_report_evidence: report || null}] : [],
    next: Array.from(document.querySelectorAll('a[href]')).find(e => e.innerText.includes('Следующая'))?.href || null,
  };
}

// В консоли браузера: copy(JSON.stringify(extractAutoRuPage(), null, 2))
// Сохраните результат в JSON. Это чтение текущей страницы, без обхода CAPTCHA.

"""
IMPORT_COLUMNS = ['source', 'listing_id', 'url', 'observed_at', 'title', 'model_key', 'year', 'price_rub', 'mileage_km', 'engine_l', 'country_of_import', 'country_status', 'purchase_date']

def model_key(url, title):
    return key('Toyota Yaris L') if re.match(r'^Toyota\s+Yaris\s+L\b', title, re.I) else model_key_from_url(url)


def project_rows(payload, settings=None):
    rows = parse_export(payload, settings)
    for row in rows:
        row['model_key'] = model_key(row['url'], row['title'])
        row['tax_text'] = json.loads(row.get('attributes_json') or '{}').get('Налог')
    return pd.DataFrame(rows).reindex(columns=PROJECT_COLUMNS)


def save_json(path, value):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
    temporary.replace(path)


def collect_autoru(args):
    for directory in [ROOT / 'архив' / '.browser-deps', ROOT / '.browser-deps']:
        if directory.exists(): sys.path.insert(0, str(directory))
    for directory in [ROOT / 'архив' / '.browser-binaries', ROOT / '.browser-binaries']:
        if directory.exists(): os.environ.setdefault('PLAYWRIGHT_BROWSERS_PATH', str(directory))
    from playwright.sync_api import sync_playwright, TimeoutError as BrowserTimeout
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    path = output / 'autoru_snapshot.json'
    filters = {name: getattr(args, name) for name in ['min_year', 'max_year', 'min_price', 'max_price']}
    packet = dict(observed_at=datetime.now(timezone.utc).isoformat(), region=args.region_name,
                  filters=filters, columns=[], rows=[], details=[], page_log=[])
    if path.exists() and not args.refresh:
        packet = json.loads(path.read_text(encoding='utf-8-sig'))
        if packet.get('filters') != filters or packet['region'] != args.region_name:
            raise ValueError('Для других условий укажите новую папку через --output.')
    targets = set(pd.read_csv(ROOT / 'data' / 'models.csv')['model_key'])
    seen = {row[0] for row in packet['rows']}
    limit = 20 if args.test else args.limit
    profile = ROOT / '.cache' / 'browser_profile'
    old_profile = ROOT / 'архив' / 'data' / 'browser_profile'
    if old_profile.exists(): profile = old_profile
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch_persistent_context(str(profile), headless=False)
        page = browser.pages[0] if browser.pages else browser.new_page()
        url = 'https://auto.ru/cars/used/?' + urlencode(dict(year_from=args.min_year, year_to=args.max_year,
                                                          price_from=args.min_price, price_to=args.max_price))
        page.goto(url, wait_until='domcontentloaded')
        if not args.non_interactive:
            input('Выберите регион ' + args.region_name + ' в браузере. Затем нажмите Enter здесь. ')

        def read(url):
            if page.url != url:
                response = page.goto(url, wait_until='domcontentloaded')
                if response and response.status in [403, 429]:
                    raise RuntimeError('Сайт ограничил доступ. Сбор остановлен.')
            if 'captcha' in page.url.lower() or 'Вы не робот' in page.title():
                save_json(path, packet)
                if args.non_interactive: raise RuntimeError('Проверку доступа нужно пройти человеку.')
                input('Пройдите проверку в браузере, затем нажмите Enter. ')
            try: page.locator('.ListingItemTitle a, li[class*="CardInfoSummary"]').first.wait_for(state='visible', timeout=6000)
            except BrowserTimeout: pass
            result = page.evaluate('settings => {' + PAGE_READER + '\nreturn extractAutoRuPage(settings);}', {'region_name': args.region_name})
            time.sleep(args.delay)
            return result

        read(page.url)
        links = page.locator('a[href]').evaluate_all('(links) => links.map(a => a.href)')
        starts = []
        for brand in args.brands:
            found = next((link for link in links if '/cars/' + brand + '/used/' in link), None)
            if found and found not in starts: starts.append(found)
        pages_read = 0
        for start in starts or [page.url]:
            url = start
            while url and len(packet['rows']) < limit:
                result = read(url)
                packet['columns'] = result['columns']
                for values in result['rows']:
                    row = dict(zip(result['columns'], values))
                    scope = dict(year=number(row['year']), price_rub=number(row['price_text']))
                    if values[0] not in seen and model_key_from_url(values[0]) in targets and in_scope(scope, **filters):
                        seen.add(values[0]); packet['rows'].append(values)
                packet['page_log'].append(dict(url=url, observed_at=result['observed_at']))
                save_json(path, packet)
                pages_read += 1
                print('Объявлений:', len(packet['rows']), flush=True)
                if not result['rows'] or (args.test and pages_read >= 2): break
                url = result['next']
            if len(packet['rows']) >= limit or (args.test and pages_read >= 2): break
        details = {row['url']: row for row in packet['details']}
        for values in (packet['rows'][:5] if args.test else packet['rows']):
            url = values[0]
            if url in details and details[url].get('attributes') and not details[url].get('error'): continue
            result = read(url)
            if not result['details']: raise RuntimeError('Не найдены характеристики. Прогресс сохранён.')
            details[url] = result['details'][0]
            packet['details'] = list(details.values())
            save_json(path, packet)
            print('Карточек:', len(details), flush=True)
        browser.close()
    project_rows(packet, filters).to_csv(output / 'cars.csv', index=False, encoding='utf-8-sig')
    print('Сохранено в', output)


def collect_imports(args):
    output = Path(args.output); output.mkdir(parents=True, exist_ok=True)
    session = requests.Session(); session.trust_env = False
    def get(url):
        time.sleep(args.delay)
        response = session.get(url, timeout=30)
        if response.status_code in [403, 429] or 'captcha' in response.url.lower():
            raise RuntimeError('Сайт ограничил доступ. Сбор остановлен.')
        response.raise_for_status()
        return response.text
    url = 'https://fromjapan-vl.ru/catalog.html'
    html = get(url); soup = BeautifulSoup(html, 'html.parser')
    script_url = next(urljoin(url, tag['src']) for tag in soup.select('script[src]') if 'cars.js' in tag['src'])
    metadata = {'observed_at': datetime.now(timezone.utc).isoformat()}
    rows = parse_fjwl_catalog(html, get(script_url), metadata)
    rows = [r for r in rows if in_scope(r, args.min_year, args.max_year, args.max_price, args.min_price)]
    result = []
    for row in rows[:5 if args.test else args.limit]:
        html = get(row['url']); item = parse_fjwl_detail(row, html, metadata)
        item['country_status'] = 'url_hint' if item['country_of_import'] else 'unknown'
        visible = BeautifulSoup(html, 'html.parser').get_text(' ', strip=True)
        if not item['country_of_import'] and re.search(r'Порт:\s*[A-Z]', visible) and re.search(r'Цена покупки в Японии:\s*[\d, ]+\s*¥', visible):
            item['country_of_import'] = 'Япония'; item['country_status'] = 'page_states_japan_with_port'
        item['model_key'] = key(item['title'])
        result.append(item)
        pd.DataFrame(result).reindex(columns=IMPORT_COLUMNS).to_csv(output / 'imports.csv', index=False, encoding='utf-8-sig')
        print('Примеров покупки:', len(result), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Наш сбор объявлений и примеров ввоза.')
    parser.add_argument('--source', choices=['autoru', 'imports'], default='autoru')
    parser.add_argument('--test', action='store_true')
    parser.add_argument('--refresh', action='store_true')
    parser.add_argument('--non-interactive', action='store_true')
    parser.add_argument('--output')
    parser.add_argument('--region-name', default='Приволжский федеральный округ')
    parser.add_argument('--min-year', type=int, default=2018)
    parser.add_argument('--max-year', type=int, default=2024)
    parser.add_argument('--min-price', type=int, default=0)
    parser.add_argument('--max-price', type=int, default=3500000)
    parser.add_argument('--limit', type=int, default=1000)
    parser.add_argument('--delay', type=float, default=1.0)
    parser.add_argument('--brands', nargs='+', default=['toyota','honda','volkswagen','mazda','nissan','subaru','audi','suzuki','daihatsu','changan','geely','haval','bmw','kia','hyundai'])
    args = parser.parse_args()
    if args.delay < .5 or args.limit < 1 or args.min_year > args.max_year or not 0 <= args.min_price <= args.max_price:
        parser.error('Проверьте годы, цены, количество и паузу (не меньше 0.5 секунды).')
    args.output = args.output or str(ROOT / '.cache' / 'test' if args.test else ROOT / 'data')
    collect_autoru(args) if args.source == 'autoru' else collect_imports(args)
