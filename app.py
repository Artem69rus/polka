# -*- coding: utf-8 -*-
"""
Полка — скриншот → карточка → полка.

Один backend-файл:
  * база (Neon / Postgres через asyncpg);
  * распознавание скриншота: OCR (Tesseract) + подпись, поиск на TMDB,
    поиск картинки товара через ddgs (DuckDuckGo/Bing);
  * аккуратная обрезка скриншота и генерация fallback-обложки;
  * REST API и раздача сайта из ./static.

Telegram-бот живёт в bot.py и запускается отсюда же (long polling),
чтобы на бесплатном хостинге хватало одного сервиса.
"""
import asyncio
import html
import io
import json
import logging
import os
import re
import secrets
from contextlib import asynccontextmanager
from difflib import SequenceMatcher
from urllib.parse import parse_qsl, quote_plus, urlencode, urlparse, urlunparse

import httpx

try:  # локально без asyncpg модуль всё равно импортируется (для тестов)
    import asyncpg
except ImportError:  # pragma: no cover
    asyncpg = None

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from PIL import Image, ImageDraw, ImageFilter, ImageOps
import pytesseract

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
log = logging.getLogger('polka')


# --------------------------------------------------------------------------
# Конфигурация (переменные окружения)
# --------------------------------------------------------------------------
def env(name, default=''):
    return (os.environ.get(name) or default).strip()


BOT_TOKEN = env('BOT_TOKEN')
OWNER_CHAT_ID = env('OWNER_CHAT_ID')
TMDB_API_KEY = env('TMDB_API_KEY')
SITE_PASSWORD = env('SITE_PASSWORD')
DATABASE_URL = env('DATABASE_URL')
SITE_URL = (env('SITE_URL') or env('RENDER_EXTERNAL_URL')).rstrip('/')
BOT_USERNAME = env('BOT_USERNAME')

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, 'static')

TMDB_BASE = 'https://api.themoviedb.org/3'
TMDB_IMG = 'https://image.tmdb.org/t/p/w500'


# --------------------------------------------------------------------------
# База данных
# --------------------------------------------------------------------------
DB = {'pool': None}

SCHEMA_SQL = """
create table if not exists shelves (
    id bigserial primary key,
    name text not null,
    position int not null default 0,
    created_at timestamptz not null default now()
);
create table if not exists items (
    id bigserial primary key,
    chat_id bigint,
    status text not null default 'pending',
    kind text not null default 'movie',
    shelf text not null default 'watch',
    shelf_id bigint,
    title text not null,
    subtitle text not null default '',
    overview text not null default '',
    poster_url text,
    cover bytea,
    shot bytea,
    fallback bytea,
    source_label text not null default '',
    source_url text,
    facts jsonb not null default '[]'::jsonb,
    conf int not null default 0,
    rating text,
    price text,
    buy_links jsonb not null default '[]'::jsonb,
    created_at timestamptz not null default now()
);
create index if not exists items_active_idx on items(status, created_at desc);
"""

_MIGRATIONS = (
    'alter table items add column if not exists shelf_id bigint',
    'alter table items add column if not exists price text',
    "alter table items add column if not exists buy_links jsonb not null default '[]'::jsonb",
    'create index if not exists items_shelf_idx on items(shelf_id)',
)


def _clean_dsn(dsn):
    u = urlparse(dsn)
    q = dict(parse_qsl(u.query))
    sslmode = q.pop('sslmode', '')
    clean = urlunparse((u.scheme, u.netloc, u.path, u.params, urlencode(q), u.fragment))
    need_ssl = sslmode in ('require', 'verify-ca', 'verify-full') or 'neon.tech' in clean
    return clean, ('require' if need_ssl else None)


async def db_connect():
    if asyncpg is None:
        raise RuntimeError('Не установлен asyncpg')
    if not DATABASE_URL:
        raise RuntimeError('DATABASE_URL не задан')
    dsn, ssl = _clean_dsn(DATABASE_URL)
    DB['pool'] = await asyncpg.create_pool(
        dsn=dsn, ssl=ssl, min_size=1, max_size=3, command_timeout=40,
        max_inactive_connection_lifetime=60,
    )
    async with DB['pool'].acquire() as con:
        await con.execute(SCHEMA_SQL)
        for stmt in _MIGRATIONS:
            await con.execute(stmt)
        shelves_count = await con.fetchval('select count(*) from shelves')
        if not shelves_count:
            await con.execute("insert into shelves(name, position) values ('Посмотреть', 0), ('Купить', 1)")
        await con.execute(
            """update items set shelf_id = coalesce(
                   (select id from shelves where name = case when items.shelf = 'buy' then 'Купить' else 'Посмотреть' end order by id limit 1),
                   (select id from shelves order by position, id limit 1)
               ) where shelf_id is null"""
        )
    log.info('База данных готова')


_DB_ERRORS = (OSError, ConnectionError, asyncio.TimeoutError)
if asyncpg is not None:
    _DB_ERRORS = _DB_ERRORS + (asyncpg.PostgresError, asyncpg.InterfaceError)


async def with_db(fn, *args, **kwargs):
    """Вызов fn(conn, ...) с повтором: Neon засыпает и будит соединение."""
    last = None
    for attempt in range(3):
        try:
            async with DB['pool'].acquire() as con:
                return await fn(con, *args, **kwargs)
        except _DB_ERRORS as e:  # noqa: B902
            last = e
            log.warning('db retry %s: %s', attempt + 1, e)
            await asyncio.sleep(0.6 * (attempt + 1))
    raise last


async def db_create_item(d):
    row = await with_db(
        lambda con: con.fetchrow(
            """insert into items(chat_id, status, kind, shelf_id, title, subtitle, overview,
                                 poster_url, cover, shot, fallback, source_label, source_url,
                                 facts, conf, rating, price, buy_links)
               values($1, 'pending', $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12,
                      $13::jsonb, $14, $15, $16, $17::jsonb)
               returning id""",
            d.get('chat_id'), d['kind'], d.get('shelf_id'), d['title'], d.get('subtitle') or '',
            d.get('overview') or '', d.get('poster_url'), d.get('cover'), d.get('shot'),
            d.get('fallback'), d.get('source_label') or '', d.get('source_url'),
            json.dumps(d.get('facts') or [], ensure_ascii=False), int(d.get('conf') or 0),
            d.get('rating'), d.get('price'), json.dumps(d.get('buy_links') or [], ensure_ascii=False),
        )
    )
    return row['id']


async def db_activate(item_id, shelf_id):
    return await with_db(
        lambda con: con.fetchrow(
            """update items i set status='active', shelf_id=$2
               from shelves s where i.id=$1 and s.id=$2
               returning i.id, i.title, i.kind, s.name as shelf_name""",
            item_id, shelf_id,
        )
    )


async def db_delete(item_id):
    await with_db(lambda con: con.execute('delete from items where id=$1', item_id))


async def db_get(item_id):
    return await with_db(lambda con: con.fetchrow('select * from items where id=$1', item_id))


async def db_list_active():
    return await with_db(
        lambda con: con.fetch(
            """select i.id, i.kind, i.shelf_id, s.name as shelf_name, i.title, i.subtitle,
                      i.overview, i.poster_url, i.source_label, i.source_url, i.facts,
                      i.conf, i.rating, i.price, i.buy_links, i.created_at,
                      (i.cover is not null) as has_cover,
                      (i.shot is not null) as has_shot
               from items i
               left join shelves s on s.id = i.shelf_id
               where i.status='active'
               order by i.created_at desc
               limit 500"""
        )
    )


async def db_list_shelves():
    return await with_db(
        lambda con: con.fetch(
            """select s.id, s.name, s.position,
                      (select count(*) from items i
                        where i.shelf_id = s.id and i.status='active') as item_count
               from shelves s
               order by s.position, s.id"""
        )
    )


async def db_shelf_get(sid):
    return await with_db(lambda con: con.fetchrow('select id, name from shelves where id=$1', sid))


async def db_shelf_by_name(name):
    return await with_db(
        lambda con: con.fetchrow('select id, name from shelves where lower(name)=lower($1) limit 1', name)
    )


async def db_add_shelf(name):
    return await with_db(
        lambda con: con.fetchrow(
            """insert into shelves(name, position)
               values($1, coalesce((select max(position)+1 from shelves), 0))
               returning id, name, position""",
            name,
        )
    )


async def db_rename_shelf(sid, name):
    return await with_db(
        lambda con: con.fetchrow('update shelves set name=$2 where id=$1 returning id, name, position', sid, name)
    )


async def db_delete_shelf(sid):
    async def op(con):
        target = await con.fetchrow(
            'select id, name from shelves where id<>$1 order by position, id limit 1', sid
        )
        if target:
            moved = await con.fetchval(
                'with u as (update items set shelf_id=$2 where shelf_id=$1 returning 1) select count(*) from u',
                sid, target['id'],
            )
        else:
            moved = await con.fetchval(
                'with u as (update items set shelf_id=null where shelf_id=$1 returning 1) select count(*) from u',
                sid,
            )
        await con.execute('delete from shelves where id=$1', sid)
        return moved, (target['name'] if target else None)

    return await with_db(op)


async def db_cleanup():
    try:
        await with_db(
            lambda con: con.execute(
                "delete from items where status='pending' and created_at < now() - interval '2 days'"
            )
        )
    except Exception as e:  # noqa: B902
        log.warning('cleanup failed: %s', e)


# --------------------------------------------------------------------------
# Картинки: загрузка, OCR, обрезка, fallback
# --------------------------------------------------------------------------
try:
    LANCZOS = Image.Resampling.LANCZOS
except AttributeError:  # старый Pillow
    LANCZOS = Image.LANCZOS

UI_TOP_RE = re.compile(r'^(\d{1,2}[:.]\d{2}|\d{1,3}\s?%|[A-Za-zА-Яа-яЁё]{2,3}\s?\d{1,2}[:.]\d{2})$', re.I)
TIME_SLASH_RE = re.compile(r'\d{1,2}:\d{2}\s*/\s*\d{1,2}:\d{2}')
BOTTOM_KW = (
    'коммент', 'поделиться', 'нравится', 'подписаться', 'подписки', 'просмотр',
    'рекоменд', 'сохранить', 'пожаловаться', 'отзыв', 'доставка', 'характеристик',
    'описание', 'в корзину', 'добавить в корзину', 'купить сейчас',
)
SIDE_KW = ('нравится', 'поделиться', 'коммент', 'сохранить')


def load_image(data):
    im = Image.open(io.BytesIO(data))
    im.load()
    im = ImageOps.exif_transpose(im)
    if im.mode in ('RGBA', 'LA') or (im.mode == 'P' and 'transparency' in im.info):
        rgba = im.convert('RGBA')
        bg = Image.new('RGB', rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[-1])
        im = bg
    elif im.mode != 'RGB':
        im = im.convert('RGB')
    if max(im.size) > 2600:
        im.thumbnail((2600, 2600), LANCZOS)
    return im


def ocr_image(im):
    """Возвращает (tokens, lines) в координатах исходной картинки."""
    w, h = im.size
    scale = 1.0
    src = im
    if max(w, h) > 1800:
        scale = 1800.0 / max(w, h)
        src = im.resize((int(w * scale), int(h * scale)), LANCZOS)
    elif max(w, h) < 1200:
        scale = min(2.0, 1200.0 / max(w, h))
        src = im.resize((int(w * scale), int(h * scale)), LANCZOS)
    try:
        d = pytesseract.image_to_data(src, lang='rus+eng', config='--psm 3', output_type=pytesseract.Output.DICT)
    except Exception as e:  # noqa: B902
        log.warning('ocr failed: %s', e)
        return [], []
    tokens = []
    line_map = {}
    n = len(d.get('text', []))
    for i in range(n):
        txt = (d['text'][i] or '').strip()
        try:
            conf = float(d['conf'][i])
        except Exception:  # noqa: B902
            conf = -1.0
        if not txt or conf < 40:
            continue
        x = d['left'][i] / scale
        y = d['top'][i] / scale
        ww = d['width'][i] / scale
        hh = d['height'][i] / scale
        tokens.append({'text': txt, 'conf': conf, 'x': x, 'y': y, 'w': ww, 'h': hh})
        key = (d['block_num'][i], d['par_num'][i], d['line_num'][i])
        ln = line_map.setdefault(key, {'texts': [], 'x': x, 'y': y})
        ln['texts'].append(txt)
        ln['x'] = min(ln['x'], x)
        ln['y'] = min(ln['y'], y)
    lines = [
        {'text': ' '.join(v['texts']), 'x': v['x'], 'y': v['y']}
        for v in line_map.values()
    ]
    lines.sort(key=lambda v: (v['y'], v['x']))
    return tokens, lines


def trim_borders(im):
    """Срезает однотонные поля (чёрные полосы плеера, белые рамки)."""
    g = im.convert('L')
    w, h = g.size
    sw, sh = min(w, 200), min(h, 200)
    small = g.resize((sw, sh), Image.BILINEAR)
    px = small.load()

    def uniform(coords):
        vals = [px[x, y] for x, y in coords]
        if not vals:
            return False
        mn, mx = min(vals), max(vals)
        avg = sum(vals) / len(vals)
        return (mx - mn) < 14 and (avg < 50 or avg > 205)

    top, bottom, left, right = 0, sh - 1, 0, sw - 1
    while top < int(sh * 0.28) and uniform([(x, top) for x in range(0, sw, 3)]):
        top += 1
    while bottom > int(sh * 0.72) and uniform([(x, bottom) for x in range(0, sw, 3)]):
        bottom -= 1
    while left < int(sw * 0.28) and uniform([(left, y) for y in range(0, sh, 3)]):
        left += 1
    while right > int(sw * 0.72) and uniform([(right, y) for y in range(0, sh, 3)]):
        right -= 1
    if top == 0 and bottom == sh - 1 and left == 0 and right == sw - 1:
        return im
    sx, sy = w / sw, h / sh
    box = (int(left * sx), int(top * sy), int((right + 1) * sx), int((bottom + 1) * sy))
    if box[2] - box[0] < w * 0.35 or box[3] - box[1] < h * 0.35:
        return im
    return im.crop(box)


def clean_screenshot(im, tokens):
    """Эвристически убирает статус-бар, нижние панели и кнопки YouTube/маркетов."""
    w, h = im.size
    left, top, right, bottom = 0, 0, w, h
    top_cut = None
    bottom_cut = None
    for t in tokens:
        s = t['text'].strip().lower()
        x0 = t['x'] / w
        y0 = t['y'] / h
        y1 = (t['y'] + t['h']) / h
        if y1 < 0.09 and (UI_TOP_RE.match(s) or re.search(r'\b\d{1,3}\s?%', s)):
            top_cut = max(top_cut or 0.0, y1)
        if y0 > 0.70 and any(k in s for k in BOTTOM_KW):
            bottom_cut = min(bottom_cut if bottom_cut is not None else 1.0, y0)
        if y0 > 0.80 and TIME_SLASH_RE.search(s):
            bottom_cut = min(bottom_cut if bottom_cut is not None else 1.0, y0)
        if x0 > 0.86 and any(k in s for k in SIDE_KW):
            nx = int((x0 - 0.015) * w)
            if nx > w * 0.6:
                right = min(right, nx)
    if top_cut is not None:
        top = min(int(h * 0.14), int(top_cut * h) + int(h * 0.012))
    if bottom_cut is not None:
        b = int(bottom_cut * h) - int(h * 0.012)
        if b - top > int(h * 0.5):
            bottom = b
    if bottom - top < h * 0.5:
        bottom = h
    return trim_borders(im.crop((left, top, right, bottom)))


def to_jpeg_bytes(im, max_side=1600, quality=84):
    out = im.copy()
    out.thumbnail((max_side, max_side), LANCZOS)
    buf = io.BytesIO()
    out.save(buf, 'JPEG', quality=quality, optimize=True)
    return buf.getvalue()


def make_fallback(clean, size=(600, 900)):
    """Красивая обложка 2:3 из скриншота: размытый фон + сам кадр по центру."""
    W, H = size
    bg = ImageOps.fit(clean, (W, H), method=LANCZOS, centering=(0.5, 0.35))
    bg = bg.filter(ImageFilter.GaussianBlur(16))
    bg = Image.blend(bg, Image.new('RGB', (W, H), (14, 11, 8)), 0.5)
    fg = ImageOps.contain(clean, (W - 64, H - 96), LANCZOS)
    x = (W - fg.width) // 2
    y = (H - fg.height) // 2
    d = ImageDraw.Draw(bg)
    d.rectangle([x - 7, y - 7, x + fg.width + 7, y + fg.height + 7], fill=(42, 32, 22))
    d.rectangle([x - 8, y - 8, x + fg.width + 8, y + fg.height + 8], outline=(96, 73, 43), width=1)
    bg.paste(fg, (x, y))
    return bg


# --------------------------------------------------------------------------
# Разбор подписи и OCR-текста
# --------------------------------------------------------------------------
STOPWORDS = {
    'это', 'этот', 'эта', 'эти', 'добавь', 'добавить', 'на', 'полку', 'полка', 'в', 'во',
    'фильмы', 'фильм', 'кино', 'сериал', 'сериалы', 'товары', 'товар', 'покупки', 'покупку',
    'купить', 'куплю', 'пожалуйста', 'мне', 'хочу', 'посмотреть', 'смотреть', 'сохрани',
    'сохранить', 'запомни', 'найди', 'покажи', 'его', 'её', 'ее', 'она', 'он', 'вот',
    'кажется', 'похоже', 'из', 'с', 'под', 'раздел', 'закинь', 'скинь', 'плиз', 'будь',
    'добр', 'можно', 'давай', 'положи', 'положить', 'этот', 'эту', 'это', 'мой', 'мою',
}


def parse_caption(caption):
    """Возвращает {'shelf','kind','query'} из подписи к скриншоту."""
    raw = (caption or '').strip()
    low = raw.lower().replace('ё', 'е')
    shelf = None
    kind = None
    if re.search(r'(куп|заказ|покуп|товар|шоп|магазин|корзин)', low):
        shelf, kind = 'buy', 'product'
    if re.search(r'(фильм|кино|сериал|посмотр|смотреть|сезон|серию|киношк)', low):
        shelf = shelf or 'watch'
        if 'сериал' in low:
            kind = kind or 'series'
        elif 'фильм' in low or 'кино' in low:
            kind = kind or 'movie'
        else:
            kind = kind or 'auto'
    words = re.findall(r"[A-Za-zА-Яа-яЁё0-9][A-Za-zА-Яа-яЁё0-9\-\.']*", raw)
    kept = []
    for wd in words:
        lw = wd.lower().replace('ё', 'е')
        if lw in STOPWORDS:
            continue
        kept.append(wd)
    query = ' '.join(kept).strip(' .,!-—')
    query = re.sub(r'\s+', ' ', query)[:120]
    return {'shelf': shelf, 'kind': kind, 'query': query}


def best_ocr_query(lines, w, h):
    """Самый «информативный» текст со скриншота — если подписи нет.

    Берём самую длинную осмысленную строку и, если рядом (сверху/снизу) есть
    ещё одна строка в пределах заголовка, склеиваем их: «ДЮНА» + «Часть вторая».
    """
    cands = []
    for ln in lines:
        t = ln['text'].strip()
        if len(t) < 3:
            continue
        low = t.lower().replace('ё', 'е')
        if any(k in low for k in BOTTOM_KW):
            continue
        if any(k in low for k in ('подписаться', 'рекоменд', 'главная', 'shorts', 'ютуб', 'youtube', 'поиск', 'войти')):
            continue
        if re.search(r'^\d{1,2}:\d{2}', low) and len(low) < 20:
            continue
        words = [
            wd for wd in re.findall(r"[A-Za-zА-Яа-яЁё0-9][A-Za-zА-Яа-яЁё0-9\-\.']+", t)
            if wd.lower().replace('ё', 'е') not in STOPWORDS
        ]
        if not words:
            continue
        txt = ' '.join(words)
        score = len(txt) + (8 if ln['y'] / h < 0.75 else 0)
        cands.append({'score': score, 'text': txt, 'y': ln['y']})
    if not cands:
        return ''
    cands.sort(key=lambda c: c['score'], reverse=True)
    best = cands[0]
    group = [best]
    for c in cands[1:]:
        if c['text'] == best['text']:
            continue
        if abs(c['y'] - best['y']) < h * 0.12 and c['y'] / h < 0.78:
            group.append(c)
        if len(group) >= 2:
            break
    group.sort(key=lambda c: c['y'])
    return ' '.join(c['text'] for c in group)[:80]


# --------------------------------------------------------------------------
# Поиск фильмов (TMDB) и товаров (ddgs)
# --------------------------------------------------------------------------
async def _tmdb_get(http, path, params):
    p = dict(params)
    p['api_key'] = TMDB_API_KEY
    try:
        r = await http.get(TMDB_BASE + path, params=p)
        if r.status_code != 200:
            log.info('tmdb %s -> %s', path, r.status_code)
            return None
        return r.json()
    except Exception as e:  # noqa: B902
        log.warning('tmdb %s failed: %s', path, e)
        return None


async def _tmdb_details(http, mtype, tid, query):
    """mtype: 'movie' | 'tv'."""
    d = await _tmdb_get(http, '/%s/%s' % (mtype, tid), {'language': 'ru-RU', 'append_to_response': 'credits'})
    if not d:
        return None
    title = d.get('title') or d.get('name') or query
    date = d.get('release_date') or d.get('first_air_date') or ''
    year = date[:4] if date else ''
    overview = (d.get('overview') or '').strip()
    poster_path = d.get('poster_path')
    poster_url = (TMDB_IMG + poster_path) if poster_path else None
    vote = d.get('vote_average') or 0
    genres = [g.get('name') for g in (d.get('genres') or []) if g.get('name')][:3]
    facts = []
    sub = []
    if year:
        facts.append(['Год', year])
        sub.append(year)
    if mtype == 'movie':
        runtime = d.get('runtime') or 0
        if runtime:
            sub.append('%d ч %02d мин' % (runtime // 60, runtime % 60))
        director = ''
        for c in ((d.get('credits') or {}).get('crew') or []):
            if c.get('job') == 'Director':
                director = c.get('name') or ''
                break
        if director:
            facts.append(['Режиссёр', director])
        kind = 'movie'
        page = 'movie'
    else:
        seasons = d.get('number_of_seasons') or 0
        if seasons:
            sub.append('сезонов: %d' % seasons)
            facts.append(['Сезоны', str(seasons)])
        kind = 'series'
        page = 'tv'
    if genres:
        sub.append(genres[0].lower())
        facts.append(['Жанры', ', '.join(genres)])
    if vote:
        facts.append(['Рейтинг', '★ %.1f' % vote])
    ratio = 0.45
    if query:
        ratio = SequenceMatcher(None, query.lower(), title.lower()).ratio()
    conf = int(max(55, min(96, 58 + 34 * ratio + (8 if poster_path else 0))))
    return {
        'kind': kind,
        'shelf': 'watch',
        'title': title,
        'subtitle': ' · '.join(sub),
        'overview': overview,
        'poster_url': poster_url,
        'cover': None,
        'source_label': 'TMDB',
        'source_url': 'https://www.themoviedb.org/%s/%s' % (page, tid),
        'facts': facts,
        'conf': conf,
        'rating': ('%.1f' % vote) if vote else None,
    }


async def tmdb_search(http, query, kind_pref=None):
    if not TMDB_API_KEY or not query:
        return None
    if kind_pref in ('movie', 'series'):
        tp = 'movie' if kind_pref == 'movie' else 'tv'
        data = await _tmdb_get(
            http, '/search/' + tp,
            {'query': query, 'language': 'ru-RU', 'include_adult': 'false', 'page': 1},
        )
        res = (data or {}).get('results') or []
        if res:
            out = await _tmdb_details(http, tp, res[0]['id'], query)
            if out:
                return out
    data = await _tmdb_get(
        http, '/search/multi',
        {'query': query, 'language': 'ru-RU', 'include_adult': 'false', 'page': 1},
    )
    res = [x for x in ((data or {}).get('results') or []) if x.get('media_type') in ('movie', 'tv')]
    if not res:
        return None
    return await _tmdb_details(http, res[0]['media_type'], res[0]['id'], query)


def _ddg_images_sync(query):
    try:
        try:
            from ddgs import DDGS
        except ImportError:
            from duckduckgo_search import DDGS
        with DDGS() as ddgs:
            return list(ddgs.images(query=query, region='ru-ru', safesearch='moderate', max_results=8))
    except Exception as e:  # noqa: B902
        log.warning('ddg images failed: %s', e)
        return []


PRICE_RE = re.compile(
    r'(\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d{2,8})\s*(?:₽|руб(?:\.|\s|лей|ля)?|р\.)(?!\s*/\s*мес)',
    re.I,
)


def build_market_links(query):
    q = (query or '').strip()
    if not q:
        return []
    enc = quote_plus(q)
    return [
        {'label': 'Ozon', 'url': 'https://www.ozon.ru/search/?text=' + enc},
        {'label': 'Wildberries', 'url': 'https://www.wildberries.ru/catalog/0/search.aspx?search=' + enc},
        {'label': 'Я.Маркет', 'url': 'https://market.yandex.ru/search?text=' + enc},
    ]


def _ddg_text_sync(query):
    try:
        try:
            from ddgs import DDGS
        except ImportError:
            from duckduckgo_search import DDGS
        with DDGS() as ddgs:
            return list(ddgs.text(query=query, region='ru-ru', safesearch='moderate', max_results=5))
    except Exception as e:  # noqa: B902
        log.warning('ddg text failed: %s', e)
        return []


async def estimate_price(query):
    """Приблизительная цена: медиана чисел с «₽» из сниппетов веб-поиска."""
    if not query:
        return None
    results = await asyncio.to_thread(_ddg_text_sync, '%s цена' % query)
    vals = []
    for r in results[:5]:
        txt = '%s %s' % (r.get('title') or '', r.get('body') or '')
        for m in PRICE_RE.finditer(txt):
            n = int(re.sub(r'\D', '', m.group(1)))
            if 100 <= n <= 300000:
                vals.append(n)
    if not vals:
        return None
    vals.sort()
    mid = vals[len(vals) // 2]
    return '≈ ' + format(mid, ',').replace(',', ' ') + ' ₽'


async def product_search(http, query, prefer_query_title=True):
    if not query:
        return None
    results = await asyncio.to_thread(_ddg_images_sync, query)
    for r in results[:6]:
        url = r.get('image')
        if not url or not str(url).startswith('http'):
            continue
        try:
            rr = await http.get(
                url, headers={'User-Agent': 'Mozilla/5.0', 'Accept': 'image/*'},
                timeout=10,
            )
            if rr.status_code != 200:
                continue
            ct = (rr.headers.get('content-type') or '').lower()
            clean_url = str(url).split('?')[0].lower()
            if 'image' not in ct and not clean_url.endswith(('.jpg', '.jpeg', '.png', '.webp')):
                continue
            if len(rr.content) < 2500 or len(rr.content) > 8 * 1024 * 1024:
                continue
            im = Image.open(io.BytesIO(rr.content))
            im.load()
            if min(im.size) < 220:
                continue
            if im.mode != 'RGB':
                im = im.convert('RGB')
            im.thumbnail((900, 900), LANCZOS)
            buf = io.BytesIO()
            im.save(buf, 'JPEG', quality=85, optimize=True)
            title = query if prefer_query_title else ((r.get('title') or query) or '')
            title = re.sub(r'\s+', ' ', title).strip()[:90]
            netloc = ''
            try:
                netloc = urlparse(r.get('url') or '').netloc.lower().replace('www.', '')
            except Exception:  # noqa: B902
                pass
            facts = [['Найдено', 'по запросу «%s»' % query]]
            if netloc:
                facts.append(['Источник', netloc])
            return {
                'kind': 'product',
                'shelf': 'buy',
                'title': title,
                'subtitle': 'товар · обложка найдена в сети',
                'overview': '',
                'poster_url': None,
                'cover': buf.getvalue(),
                'source_label': 'веб-поиск',
                'source_url': r.get('url') or url,
                'facts': facts,
                'conf': 82 if r.get('title') else 74,
                'rating': None,
                'price': None,
                'buy_links': build_market_links(query),
            }
        except Exception as e:  # noqa: B902
            log.info('product candidate failed: %s', e)
            continue
    return None


# --------------------------------------------------------------------------
# Главная функция распознавания
# --------------------------------------------------------------------------
DEFAULT_RESULT = {
    'kind': 'movie', 'title': 'Без названия', 'subtitle': '',
    'overview': '', 'poster_url': None, 'cover': None, 'source_label': '',
    'source_url': None, 'facts': [], 'conf': 0, 'rating': None,
    'price': None, 'buy_links': [],
}


async def recognize_image(data, caption):
    im = load_image(data)
    tokens, lines = await asyncio.to_thread(ocr_image, im)
    cleaned = await asyncio.to_thread(clean_screenshot, im, tokens)
    shot = await asyncio.to_thread(to_jpeg_bytes, cleaned, 1600, 84)
    fb_img = await asyncio.to_thread(make_fallback, cleaned)
    fb_buf = io.BytesIO()
    fb_img.save(fb_buf, 'JPEG', quality=82, optimize=True)
    fallback = fb_buf.getvalue()

    parsed = parse_caption(caption or '')
    ocr_text = best_ocr_query(lines, im.width, im.height)
    query = parsed['query'] or ocr_text
    kind_pref = parsed['kind']
    log.info('recognize: caption=%r query=%r kind=%r ocr=%r', caption, query, kind_pref, ocr_text[:80])

    result = None
    timeout = httpx.Timeout(15.0, connect=8.0)
    async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as http:
        if kind_pref == 'product':
            result = await product_search(http, query, prefer_query_title=bool(parsed['query']))
        elif kind_pref in ('movie', 'series'):
            result = await tmdb_search(http, query, kind_pref)
        elif kind_pref == 'auto':
            result = await tmdb_search(http, query, None)
        else:
            if query:
                result = await tmdb_search(http, query, None)
                if not result:
                    result = await product_search(http, query, prefer_query_title=bool(parsed['query']))

    if not result:
        if kind_pref in ('movie', 'series', 'product'):
            kind = kind_pref
        elif parsed['shelf'] == 'buy':
            kind = 'product'
        else:
            kind = 'movie'
        result = {
            'kind': kind,
            'title': (query or ('Товар' if kind == 'product' else 'Без названия'))[:80],
            'subtitle': 'в сети не нашлось — оставлю ваш скриншот',
            'overview': '',
            'poster_url': None,
            'cover': None,
            'source_label': 'ваш скриншот',
            'source_url': None,
            'facts': [['Источник', 'ваш скриншот']],
            'conf': 40,
            'rating': None,
            'price': None,
            'buy_links': [],
        }

    out = dict(DEFAULT_RESULT)
    out.update(result)
    if out.get('kind') == 'product' and query:
        if not out.get('buy_links'):
            out['buy_links'] = build_market_links(query)
        if not out.get('price'):
            try:
                out['price'] = await estimate_price(query)
            except Exception as e:  # noqa: B902
                log.info('price estimate failed: %s', e)
    out['shot'] = shot
    out['fallback'] = fallback
    out['query'] = query
    return out


async def get_poster_bytes(result):
    """Байты картинки для отправки в Telegram: cover → постер TMDB → fallback."""
    if result.get('cover'):
        return result['cover']
    url = result.get('poster_url')
    if url:
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=15) as http:
                r = await http.get(url, headers={'User-Agent': 'Mozilla/5.0'})
                if r.status_code == 200 and len(r.content) > 3000:
                    im = Image.open(io.BytesIO(r.content))
                    im.load()
                    im = im.convert('RGB')
                    im.thumbnail((900, 900), LANCZOS)
                    buf = io.BytesIO()
                    im.save(buf, 'JPEG', quality=85)
                    return buf.getvalue()
        except Exception as e:  # noqa: B902
            log.warning('poster download failed: %s', e)
    return result.get('fallback')


# --------------------------------------------------------------------------
# FastAPI: API + статика, и запуск бота
# --------------------------------------------------------------------------
bot_task = None


@asynccontextmanager
async def lifespan(app):
    global bot_task
    await db_connect()
    await db_cleanup()
    if BOT_TOKEN:
        try:
            import bot as bot_module
            bot_task = asyncio.create_task(bot_module.start_polling(), name='bot-polling')
            log.info('Telegram-бот запущен (long polling)')
        except Exception as e:  # noqa: B902
            log.exception('Не удалось запустить бота: %s', e)
    else:
        log.warning('BOT_TOKEN не задан — бот выключен, работает только сайт')
    yield
    if bot_task:
        bot_task.cancel()
        try:
            await bot_task
        except BaseException:  # noqa: B902
            pass
        try:
            import bot as bot_module
            await bot_module.bot.session.close()
        except Exception:  # noqa: B902
            pass
    if DB['pool']:
        try:
            await DB['pool'].close()
        except Exception:  # noqa: B902
            pass


app = FastAPI(title='Полка', lifespan=lifespan)


class ShelfPatch(BaseModel):
    shelf_id: int | None = None


class ShelfName(BaseModel):
    name: str


def check_auth(
    x_site_key: str = Header(default=None, alias='X-Site-Key'),
    key: str = Query(default=None),
):
    if not SITE_PASSWORD:
        raise HTTPException(status_code=503, detail='SITE_PASSWORD не настроен')
    got = x_site_key or key or ''
    if not got or not secrets.compare_digest(str(got), SITE_PASSWORD):
        raise HTTPException(status_code=401, detail='Неверный пароль')


def _row_facts(row):
    facts = row['facts']
    if isinstance(facts, str):
        try:
            return json.loads(facts)
        except Exception:  # noqa: B902
            return []
    return facts or []


def _row_links(row):
    links = row['buy_links']
    if isinstance(links, str):
        try:
            return json.loads(links)
        except Exception:  # noqa: B902
            return []
    return links or []


def _clean_shelf_name(raw):
    name = re.sub(r'\s+', ' ', (raw or '').strip())
    if not name:
        raise HTTPException(status_code=400, detail='Введите название полки')
    if len(name) > 40:
        raise HTTPException(status_code=400, detail='Название — до 40 символов')
    return name


@app.get('/api/items')
async def api_items(_: None = Depends(check_auth)):
    rows = await db_list_active()
    items = []
    for r in rows:
        has_cover = bool(r['has_cover'])
        poster = r['poster_url'] or ('/api/cover/%d' % r['id'] if has_cover else '/api/fallback/%d' % r['id'])
        items.append({
            'id': r['id'],
            'kind': r['kind'],
            'shelf_id': r['shelf_id'],
            'shelf_name': r['shelf_name'] or '',
            'title': r['title'],
            'subtitle': r['subtitle'] or '',
            'overview': r['overview'] or '',
            'poster': poster,
            'fallback': '/api/fallback/%d' % r['id'],
            'source_label': r['source_label'] or '',
            'source_url': r['source_url'],
            'facts': _row_facts(r),
            'conf': r['conf'] or 0,
            'rating': r['rating'],
            'price': r['price'],
            'buy_links': _row_links(r),
            'created_at': r['created_at'].isoformat() if r['created_at'] else '',
            'has_shot': bool(r['has_shot']),
        })
    return {'items': items}


@app.get('/api/cover/{item_id}')
async def api_cover(item_id: int, _: None = Depends(check_auth)):
    row = await db_get(item_id)
    if not row or not row['cover']:
        raise HTTPException(status_code=404, detail='Нет обложки')
    return Response(content=bytes(row['cover']), media_type='image/jpeg',
                    headers={'Cache-Control': 'private, max-age=3600'})


@app.get('/api/fallback/{item_id}')
async def api_fallback(item_id: int, _: None = Depends(check_auth)):
    row = await db_get(item_id)
    if not row or not row['fallback']:
        raise HTTPException(status_code=404, detail='Нет картинки')
    return Response(content=bytes(row['fallback']), media_type='image/jpeg',
                    headers={'Cache-Control': 'private, max-age=3600'})


@app.get('/api/shot/{item_id}')
async def api_shot(item_id: int, _: None = Depends(check_auth)):
    row = await db_get(item_id)
    if not row or not row['shot']:
        raise HTTPException(status_code=404, detail='Нет скриншота')
    return Response(content=bytes(row['shot']), media_type='image/jpeg',
                    headers={'Cache-Control': 'private, max-age=3600'})


@app.patch('/api/items/{item_id}')
async def api_patch(item_id: int, body: ShelfPatch, _: None = Depends(check_auth)):
    if body.shelf_id is None:
        raise HTTPException(status_code=400, detail='Нужно указать shelf_id')
    shelf = await db_shelf_get(body.shelf_id)
    if not shelf:
        raise HTTPException(status_code=404, detail='Полка не найдена')
    row = await with_db(
        lambda con: con.fetchrow(
            "update items set shelf_id=$2, status='active' where id=$1 returning id",
            item_id, body.shelf_id,
        )
    )
    if not row:
        raise HTTPException(status_code=404, detail='Карточка не найдена')
    return {'ok': True}


@app.delete('/api/items/{item_id}')
async def api_delete(item_id: int, _: None = Depends(check_auth)):
    await db_delete(item_id)
    return {'ok': True}


@app.get('/api/shelves')
async def api_shelves(_: None = Depends(check_auth)):
    rows = await db_list_shelves()
    return {'shelves': [
        {'id': r['id'], 'name': r['name'], 'position': r['position'], 'count': int(r['item_count'] or 0)}
        for r in rows
    ]}


@app.post('/api/shelves')
async def api_shelf_add(body: ShelfName, _: None = Depends(check_auth)):
    name = _clean_shelf_name(body.name)
    if await db_shelf_by_name(name):
        raise HTTPException(status_code=409, detail='Полка с таким названием уже есть')
    row = await db_add_shelf(name)
    return {'shelf': {'id': row['id'], 'name': row['name'], 'position': row['position'], 'count': 0}}


@app.patch('/api/shelves/{sid}')
async def api_shelf_rename(sid: int, body: ShelfName, _: None = Depends(check_auth)):
    name = _clean_shelf_name(body.name)
    if not await db_shelf_get(sid):
        raise HTTPException(status_code=404, detail='Полка не найдена')
    dup = await db_shelf_by_name(name)
    if dup and int(dup['id']) != sid:
        raise HTTPException(status_code=409, detail='Полка с таким названием уже есть')
    row = await db_rename_shelf(sid, name)
    return {'shelf': {'id': row['id'], 'name': row['name']}}


@app.delete('/api/shelves/{sid}')
async def api_shelf_delete(sid: int, _: None = Depends(check_auth)):
    if not await db_shelf_get(sid):
        raise HTTPException(status_code=404, detail='Полка не найдена')
    moved, moved_to = await db_delete_shelf(sid)
    return {'ok': True, 'moved': int(moved or 0), 'moved_to': moved_to or ''}


@app.get('/api/config')
async def api_config(_: None = Depends(check_auth)):
    return {'bot_username': BOT_USERNAME or '', 'site_url': SITE_URL or ''}


@app.get('/healthz')
async def healthz():
    return JSONResponse({'ok': True})


@app.get('/')
async def index():
    return FileResponse(os.path.join(STATIC_DIR, 'index.html'), headers={'Cache-Control': 'no-cache'})


if os.path.isdir(STATIC_DIR):
    app.mount('/static', StaticFiles(directory=STATIC_DIR), name='static')
