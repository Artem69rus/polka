# -*- coding: utf-8 -*-
"""
Полка: скриншот / маркетплейс / YouTube / Instagram -> черновик -> полка.
"""
import asyncio
import base64
import hashlib
import hmac
import html
import io
import json
import logging
import os
import re
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from urllib.parse import parse_qsl, quote_plus, urlencode, urljoin, urlparse, urlunparse

import httpx

try:
    import asyncpg
except ImportError:  # pragma: no cover
    asyncpg = None

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps
import pytesseract

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
log = logging.getLogger('polka')
logging.getLogger('httpx').setLevel(logging.WARNING)
logging.getLogger('httpcore').setLevel(logging.WARNING)


def env(name, default=''):
    return (os.environ.get(name) or default).strip()


BOT_TOKEN = env('BOT_TOKEN')
OWNER_CHAT_ID = env('OWNER_CHAT_ID')
TMDB_API_KEY = env('TMDB_API_KEY')
SITE_PASSWORD = env('SITE_PASSWORD')
DATABASE_URL = env('DATABASE_URL')
SITE_URL = (env('SITE_URL') or env('RENDER_EXTERNAL_URL')).rstrip('/')
BOT_USERNAME = env('BOT_USERNAME').lstrip('@')
ADMIN_USERNAME = (env('ADMIN_USERNAME') or 'admin').lower()
GEMINI_API_KEY = env('GEMINI_API_KEY')
GEMINI_MODEL = env('GEMINI_MODEL') or 'gemini-2.5-flash'
COOKIE_SECURE = bool(env('RENDER_EXTERNAL_URL')) or env('COOKIE_SECURE') == '1'

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, 'static')
TMDB_BASE = 'https://api.themoviedb.org/3'
TMDB_IMG = 'https://image.tmdb.org/t/p/w500'
SESSION_COOKIE = 'polka_session'
SESSION_DAYS = 30

DEFAULT_RESULT = {
    'kind': 'movie',
    'title': 'Без названия',
    'subtitle': '',
    'overview': '',
    'poster_url': None,
    'cover': None,
    'shot': None,
    'fallback': None,
    'source_label': '',
    'source_url': None,
    'facts': [],
    'conf': 0,
    'rating': None,
    'price': None,
    'buy_links': [],
    'watch_links': [],
}


def _safe_external_url(url):
    u = (url or '').strip()
    return u if u.startswith(('https://', 'http://')) else None


def hash_password(password):
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, 150000)
    return f'pbkdf2$150000${salt.hex()}${dk.hex()}'


def verify_password(password, stored):
    try:
        algo, iters, salt_hex, hash_hex = str(stored).split('$')
        if algo != 'pbkdf2':
            return False
        dk = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), bytes.fromhex(salt_hex), int(iters))
        return hmac.compare_digest(dk.hex(), hash_hex)
    except Exception:  # noqa: B902
        return False


def _token_hash(token):
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def client_ip(request):
    fwd = request.headers.get('x-forwarded-for') or ''
    ip = fwd.split(',')[0].strip() if fwd else (request.client.host if request.client else '')
    return ip[:64]


DB = {'pool': None}

SCHEMA_SQL = """
create table if not exists users (
    id bigserial primary key,
    username text not null unique,
    pass_hash text not null,
    is_admin boolean not null default false,
    tg_chat_id bigint unique,
    link_code text,
    created_at timestamptz not null default now(),
    last_login_at timestamptz
);
create table if not exists sessions (
    token_hash text primary key,
    user_id bigint not null references users(id) on delete cascade,
    created_at timestamptz not null default now(),
    expires_at timestamptz not null,
    ip text,
    user_agent text
);
create table if not exists logs (
    id bigserial primary key,
    user_id bigint,
    username text,
    action text not null,
    detail text,
    ip text,
    created_at timestamptz not null default now()
);
create table if not exists shelves (
    id bigserial primary key,
    user_id bigint,
    name text not null,
    position int not null default 0,
    created_at timestamptz not null default now()
);
create table if not exists items (
    id bigserial primary key,
    user_id bigint,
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
    watch_links jsonb not null default '[]'::jsonb,
    created_at timestamptz not null default now()
);
create index if not exists items_active_idx on items(status, created_at desc);
"""

_MIGRATIONS = (
    'alter table items add column if not exists shelf_id bigint',
    'alter table items add column if not exists price text',
    "alter table items add column if not exists buy_links jsonb not null default '[]'::jsonb",
    "alter table items add column if not exists watch_links jsonb not null default '[]'::jsonb",
    'alter table items add column if not exists user_id bigint',
    'alter table shelves add column if not exists user_id bigint',
    'create index if not exists items_shelf_idx on items(shelf_id)',
    'create index if not exists items_user_idx on items(user_id)',
    'create index if not exists shelves_user_idx on shelves(user_id)',
)


def _clean_dsn(dsn):
    u = urlparse(dsn)
    q = dict(parse_qsl(u.query))
    q.pop('sslmode', None)
    clean = urlunparse((u.scheme, u.netloc, u.path, u.params, urlencode(q), u.fragment))
    need_ssl = 'neon.tech' in clean or 'sslmode=require' in dsn
    return clean, ('require' if need_ssl else None)


async def db_connect():
    if asyncpg is None:
        raise RuntimeError('Не установлен asyncpg')
    if not DATABASE_URL:
        raise RuntimeError('DATABASE_URL не задан')
    dsn, ssl = _clean_dsn(DATABASE_URL)
    DB['pool'] = await asyncpg.create_pool(
        dsn=dsn,
        ssl=ssl,
        min_size=1,
        max_size=4,
        command_timeout=40,
        max_inactive_connection_lifetime=60,
    )
    async with DB['pool'].acquire() as con:
        await con.execute(SCHEMA_SQL)
        for stmt in _MIGRATIONS:
            await con.execute(stmt)
        admin = await con.fetchrow('select id from users where is_admin order by id limit 1')
        if not admin:
            first_password = SITE_PASSWORD or 'admin'
            admin_id = await con.fetchval(
                'insert into users (username, pass_hash, is_admin) values($1, $2, true) returning id',
                ADMIN_USERNAME,
                hash_password(first_password),
            )
            log.info('Создан администратор «%s»', ADMIN_USERNAME)
        else:
            admin_id = admin['id']
        await con.execute('update shelves set user_id=$1 where user_id is null', admin_id)
        await con.execute('update items set user_id=$1 where user_id is null', admin_id)
        cnt = await con.fetchval('select count(*) from shelves where user_id=$1', admin_id)
        if not cnt:
            await con.execute(
                "insert into shelves(user_id, name, position) values ($1, 'Посмотреть', 0), ($1, 'Купить', 1)",
                admin_id,
            )
        if OWNER_CHAT_ID:
            try:
                owner_chat = int(OWNER_CHAT_ID)
                taken = await con.fetchval('select id from users where tg_chat_id=$1', owner_chat)
                if not taken:
                    await con.execute(
                        'update users set tg_chat_id=$1 where id=$2 and tg_chat_id is null',
                        owner_chat,
                        admin_id,
                    )
            except Exception:  # noqa: B902
                pass
        await con.execute('delete from sessions where expires_at < now()')
    log.info('База данных готова')


_DB_ERRORS = (OSError, ConnectionError, asyncio.TimeoutError)
if asyncpg is not None:
    _DB_ERRORS = _DB_ERRORS + (asyncpg.PostgresError, asyncpg.InterfaceError)


async def with_db(fn, *args, **kwargs):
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


async def db_user_by_username(username):
    return await with_db(lambda con: con.fetchrow('select * from users where username=$1', username))


async def db_user_by_chat(chat_id):
    return await with_db(
        lambda con: con.fetchrow('select id, username, is_admin from users where tg_chat_id=$1', chat_id)
    )


async def db_create_user(username, pass_hash):
    async def op(con):
        row = await con.fetchrow(
            'insert into users (username, pass_hash, is_admin) values($1, $2, false) returning id, username',
            username,
            pass_hash,
        )
        await con.execute(
            "insert into shelves(user_id, name, position) values ($1, 'Посмотреть', 0), ($1, 'Купить', 1)",
            row['id'],
        )
        return row

    return await with_db(op)


async def db_set_link_code(user_id, code):
    await with_db(lambda con: con.execute('update users set link_code=$2 where id=$1', user_id, code))


async def db_link_user_by_code(code, chat_id):
    async def op(con):
        user = await con.fetchrow('select id, username from users where link_code=$1', code)
        if not user:
            return None
        await con.execute('update users set tg_chat_id=null where tg_chat_id=$1', chat_id)
        await con.execute(
            'update users set tg_chat_id=$1, link_code=null where id=$2',
            chat_id,
            user['id'],
        )
        return user

    return await with_db(op)


async def db_session_create(user_id, token_hash, expires, ip, ua):
    await with_db(
        lambda con: con.execute(
            """insert into sessions(token_hash, user_id, expires_at, ip, user_agent)
               values($1, $2, $3, $4, $5)""",
            token_hash,
            user_id,
            expires,
            ip,
            ua,
        )
    )


async def db_session_get(token_hash):
    return await with_db(
        lambda con: con.fetchrow(
            """select u.id, u.username, u.is_admin, u.tg_chat_id
               from sessions s
               join users u on u.id = s.user_id
               where s.token_hash=$1 and s.expires_at > now()""",
            token_hash,
        )
    )


async def db_session_delete(token_hash):
    await with_db(lambda con: con.execute('delete from sessions where token_hash=$1', token_hash))


async def db_touch_login(user_id):
    await with_db(lambda con: con.execute('update users set last_login_at=now() where id=$1', user_id))


async def db_log(user_id, username, action, detail='', ip=''):
    try:
        await with_db(
            lambda con: con.execute(
                'insert into logs(user_id, username, action, detail, ip) values($1, $2, $3, $4, $5)',
                user_id,
                username,
                action,
                (detail or '')[:500],
                (ip or '')[:64],
            )
        )
    except Exception as e:  # noqa: B902
        log.warning('log failed: %s', e)


async def db_admin_users():
    return await with_db(
        lambda con: con.fetch(
            """select u.id, u.username, u.is_admin, u.created_at, u.last_login_at,
                      (u.tg_chat_id is not null) as tg_linked,
                      (select count(*) from items i where i.user_id = u.id and i.status='active') as item_count
               from users u
               order by u.id"""
        )
    )


async def db_admin_logs(limit):
    return await with_db(
        lambda con: con.fetch(
            'select created_at, username, action, detail, ip from logs order by id desc limit $1',
            limit,
        )
    )


async def db_create_item(d):
    row = await with_db(
        lambda con: con.fetchrow(
            """insert into items(user_id, chat_id, status, kind, shelf_id, title, subtitle, overview,
                               poster_url, cover, shot, fallback, source_label, source_url,
                               facts, conf, rating, price, buy_links, watch_links)
               values($1, $2, 'pending', $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13,
                      $14::jsonb, $15, $16, $17, $18::jsonb, $19::jsonb)
               returning id""",
            d.get('user_id'),
            d.get('chat_id'),
            d['kind'],
            d.get('shelf_id'),
            d['title'],
            d.get('subtitle') or '',
            d.get('overview') or '',
            d.get('poster_url'),
            d.get('cover'),
            d.get('shot'),
            d.get('fallback'),
            d.get('source_label') or '',
            d.get('source_url'),
            json.dumps(d.get('facts') or [], ensure_ascii=False),
            int(d.get('conf') or 0),
            d.get('rating'),
            d.get('price'),
            json.dumps(d.get('buy_links') or [], ensure_ascii=False),
            json.dumps(d.get('watch_links') or [], ensure_ascii=False),
        )
    )
    return row['id']


async def db_activate(item_id, shelf_id, user_id):
    return await with_db(
        lambda con: con.fetchrow(
            """update items i set status='active', shelf_id=$2
               from shelves s
               where i.id=$1 and i.user_id=$3 and s.id=$2 and s.user_id=$3
               returning i.id, i.title, i.kind, s.name as shelf_name""",
            item_id,
            shelf_id,
            user_id,
        )
    )


async def db_delete(item_id, user_id):
    await with_db(lambda con: con.execute('delete from items where id=$1 and user_id=$2', item_id, user_id))


async def db_get(item_id):
    return await with_db(lambda con: con.fetchrow('select * from items where id=$1', item_id))


async def db_list_active(user_id):
    return await with_db(
        lambda con: con.fetch(
            """select i.id, i.kind, i.shelf_id, s.name as shelf_name, i.title, i.subtitle,
                      i.overview, i.poster_url, i.source_label, i.source_url, i.facts,
                      i.buy_links, i.watch_links, i.conf, i.rating, i.price, i.created_at,
                      (i.cover is not null) as has_cover,
                      (i.shot is not null) as has_shot
               from items i
               left join shelves s on s.id = i.shelf_id
               where i.status='active' and i.user_id=$1
               order by i.created_at desc
               limit 500""",
            user_id,
        )
    )


async def db_update_item(item_id, user_id, shelf_id, title, subtitle, overview, price, kind):
    return await with_db(
        lambda con: con.fetchrow(
            """update items set
                   shelf_id = coalesce($2, shelf_id),
                   title = coalesce($3, title),
                   subtitle = coalesce($4, subtitle),
                   overview = coalesce($5, overview),
                   price = coalesce($6, price),
                   kind = coalesce($7, kind),
                   status = 'active'
               where id=$1 and user_id=$8
               returning id, kind, title""",
            item_id,
            shelf_id,
            title,
            subtitle,
            overview,
            price,
            kind,
            user_id,
        )
    )


async def db_set_links(item_id, field, links):
    if field not in ('buy_links', 'watch_links'):
        return
    await with_db(
        lambda con: con.execute(
            f'update items set {field}=$2::jsonb where id=$1',
            item_id,
            json.dumps(links or [], ensure_ascii=False),
        )
    )


async def db_replace_item_recognition(item_id, user_id, result):
    links_watch = result.get('watch_links') or []
    links_buy = result.get('buy_links') or []
    facts = result.get('facts') or []
    return await with_db(
        lambda con: con.fetchrow(
            """update items set
                   kind = $3,
                   title = $4,
                   subtitle = $5,
                   overview = $6,
                   poster_url = $7,
                   cover = coalesce($8, cover),
                   fallback = coalesce($9, fallback),
                   source_label = $10,
                   source_url = $11,
                   facts = $12::jsonb,
                   conf = $13,
                   rating = $14,
                   price = $15,
                   buy_links = $16::jsonb,
                   watch_links = $17::jsonb
               where id=$1 and user_id=$2
               returning id, title, kind""",
            item_id,
            user_id,
            result.get('kind') or 'movie',
            (result.get('title') or 'Без названия')[:200],
            (result.get('subtitle') or '')[:300],
            (result.get('overview') or '')[:3000],
            result.get('poster_url'),
            result.get('cover'),
            result.get('fallback'),
            result.get('source_label') or '',
            result.get('source_url'),
            json.dumps(facts, ensure_ascii=False),
            int(result.get('conf') or 0),
            result.get('rating'),
            result.get('price'),
            json.dumps(links_buy, ensure_ascii=False),
            json.dumps(links_watch, ensure_ascii=False),
        )
    )


async def db_list_shelves(user_id):
    return await with_db(
        lambda con: con.fetch(
            """select s.id, s.name, s.position,
                      (select count(*) from items i
                       where i.shelf_id = s.id and i.user_id=$1 and i.status='active') as item_count
               from shelves s
               where s.user_id=$1
               order by s.position, s.id""",
            user_id,
        )
    )


async def db_shelf_get(sid, user_id):
    return await with_db(
        lambda con: con.fetchrow('select id, name from shelves where id=$1 and user_id=$2', sid, user_id)
    )


async def db_shelf_by_name(name, user_id):
    return await with_db(
        lambda con: con.fetchrow(
            'select id, name from shelves where lower(name)=lower($1) and user_id=$2 limit 1',
            name,
            user_id,
        )
    )


async def db_add_shelf(user_id, name):
    return await with_db(
        lambda con: con.fetchrow(
            """insert into shelves(user_id, name, position)
               values($1, $2, coalesce((select max(position)+1 from shelves where user_id=$1), 0))
               returning id, name, position""",
            user_id,
            name,
        )
    )


async def db_rename_shelf(sid, user_id, name):
    return await with_db(
        lambda con: con.fetchrow(
            'update shelves set name=$3 where id=$1 and user_id=$2 returning id, name, position',
            sid,
            user_id,
            name,
        )
    )


async def db_delete_shelf(sid, user_id):
    async def op(con):
        target = await con.fetchrow(
            'select id, name from shelves where user_id=$2 and id<>$1 order by position, id limit 1',
            sid,
            user_id,
        )
        if target:
            moved = await con.fetchval(
                """with u as (update items set shelf_id=$2
                   where shelf_id=$1 and user_id=$3 returning 1)
                   select count(*) from u""",
                sid,
                target['id'],
                user_id,
            )
        else:
            moved = await con.fetchval(
                """with u as (update items set shelf_id=null
                   where shelf_id=$1 and user_id=$2 returning 1)
                   select count(*) from u""",
                sid,
                user_id,
            )
        await con.execute('delete from shelves where id=$1 and user_id=$2', sid, user_id)
        return moved, (target['name'] if target else None)

    return await with_db(op)


async def db_update_password(user_id, pass_hash):
    await with_db(lambda con: con.execute('update users set pass_hash=$2 where id=$1', user_id, pass_hash))


async def db_update_username(user_id, username):
    await with_db(lambda con: con.execute('update users set username=$2 where id=$1', user_id, username))


async def db_revoke_user_sessions(user_id):
    await with_db(lambda con: con.execute('delete from sessions where user_id=$1', user_id))


async def db_delete_user(user_id):
    async def op(con):
        await con.execute('delete from sessions where user_id=$1', user_id)
        await con.execute('delete from items where user_id=$1', user_id)
        await con.execute('delete from shelves where user_id=$1', user_id)
        await con.execute('delete from users where id=$1', user_id)

    return await with_db(op)


async def db_cleanup():
    try:
        await with_db(
            lambda con: con.execute("delete from items where status='pending' and created_at < now() - interval '2 days'")
        )
    except Exception as e:  # noqa: B902
        log.warning('cleanup failed: %s', e)


try:
    LANCZOS = Image.Resampling.LANCZOS
except AttributeError:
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
        d = pytesseract.image_to_data(
            src,
            lang='rus+eng',
            config='--psm 3',
            output_type=pytesseract.Output.DICT,
        )
    except Exception as e:  # noqa: B902
        log.warning('ocr failed: %s', e)
        return [], []
    tokens = []
    line_map = {}
    for i in range(len(d.get('text', []))):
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
    lines = [{'text': ' '.join(v['texts']), 'x': v['x'], 'y': v['y']} for v in line_map.values()]
    lines.sort(key=lambda v: (v['y'], v['x']))
    return tokens, lines


def trim_borders(im):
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


def _load_font(size):
    for path in (
        '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
        '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
        '/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf',
        'C:/Windows/Fonts/arial.ttf',
    ):
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:  # noqa: B902
                pass
    return ImageFont.load_default()


def make_text_fallback(title, subtitle='товар', size=(600, 900)):
    W, H = size
    im = Image.new('RGB', (W, H), (28, 22, 16))
    d = ImageDraw.Draw(im)
    d.rectangle([28, 28, W - 28, H - 28], outline=(120, 90, 52), width=2)
    font_title = _load_font(30)
    font_sub = _load_font(22)
    txt = (title or 'Товар').strip()
    words = txt.split()
    lines = []
    cur = ''
    for wd in words:
        cand = (cur + ' ' + wd).strip()
        if len(cand) <= 24:
            cur = cand
        else:
            if cur:
                lines.append(cur)
            cur = wd[:24]
    if cur:
        lines.append(cur)
    lines = lines[:4]
    y = H // 2 - 60
    for ln in lines:
        d.text((64, y), ln, fill=(245, 225, 190), font=font_title)
        y += 40
    d.text((64, y + 16), (subtitle or '')[:48], fill=(180, 145, 95), font=font_sub)
    buf = io.BytesIO()
    im.save(buf, 'JPEG', quality=84, optimize=True)
    return buf.getvalue()


STOPWORDS = {
    'это', 'этот', 'эта', 'эти', 'добавь', 'добавить', 'на', 'полку', 'полка', 'в', 'во',
    'фильмы', 'фильм', 'кино', 'сериал', 'сериалы', 'товары', 'товар', 'покупки', 'покупку',
    'купить', 'куплю', 'пожалуйста', 'мне', 'хочу', 'посмотреть', 'смотреть', 'сохрани',
    'сохранить', 'запомни', 'найди', 'покажи', 'его', 'её', 'ее', 'она', 'он', 'вот',
    'кажется', 'похоже', 'из', 'с', 'под', 'раздел', 'закинь', 'скинь', 'плиз', 'будь',
    'добр', 'можно', 'давай', 'положи', 'положить', 'мой', 'мою',
}
GENRE_ONLY_WORDS = {
    'аниме', 'anime', 'дорама', 'dorama', 'мультфильм', 'мультик', 'мульт',
    'фильм', 'кино', 'сериал', 'сериалы', 'игра', 'игры', 'товар', 'товары',
    'комедия', 'боевик', 'триллер', 'ужасы', 'хоррор', 'драма', 'фантастика',
    'фэнтези', 'детектив', 'мелодрама', 'документалка', 'документальный',
    'shorts', 'ova', 'ona', 'покупка', 'купить', 'посмотреть',
}
_PROMPT_PREFIX_RE = re.compile(
    r'^(?:(?:фильм\s+или\s+сериал|товар)\s*\.\s*)?(?:подсказка|уточнение)\s+пользователя\s*:\s*',
    re.I,
)


def _strip_prompt_prefixes(text):
    t = (text or '').strip()
    while True:
        nt = _PROMPT_PREFIX_RE.sub('', t).strip()
        if nt == t:
            break
        t = nt
    return t


def _is_genre_only_query(query):
    words = [w.lower().replace('ё', 'e') for w in re.findall(r'[A-Za-zА-Яа-яЁё0-9]+', query or '')]
    return bool(words) and all(w in GENRE_ONLY_WORDS for w in words)


def _looks_like_comment_noise(text):
    t = (text or '').strip()
    if not t or '@' in t:
        return True
    if len(t.split()) > 6:
        return True
    low = t.lower().replace('ё', 'e')
    return any(k in low for k in ('мелочиться', 'соседи', 'коммент', 'подпис', 'рекоменд', 'отличие', 'лучших'))


def _title_matches(expected, candidate):
    a = re.sub(r'\W+', '', (expected or '').lower().replace('ё', 'e')).strip()
    b = re.sub(r'\W+', '', (candidate or '').lower().replace('ё', 'e')).strip()
    if not a or not b:
        return True
    if a in b or b in a:
        return True
    return SequenceMatcher(None, a, b).ratio() >= 0.42


def parse_caption(caption):
    raw = _strip_prompt_prefixes(caption or '')
    low = raw.lower().replace('ё', 'e')
    shelf = None
    kind = None
    if re.search(r'(куп|заказ|покуп|товар|шоп|магазин|корзин)', low):
        shelf, kind = 'buy', 'product'
    if re.search(r'(фильм|кино|сериал|посмотр|смотреть|сезон|серию|киношк|аниме|anime|мульт)', low):
        shelf = shelf or 'watch'
        if 'сериал' in low:
            kind = kind or 'series'
        elif any(w in low for w in ('фильм', 'кино', 'аниме', 'anime', 'мульт')):
            kind = kind or 'movie'
        else:
            kind = kind or 'auto'
    else:
        kind = kind or 'auto'
    words = re.findall(r"[A-Za-zА-Яа-яЁё0-9][A-Za-zА-Яа-яЁё0-9\-']*", raw)
    kept = [wd for wd in words if wd.lower().replace('ё', 'e') not in STOPWORDS]
    query = re.sub(r'\s+', ' ', ' '.join(kept).strip('.,-'))[:120]
    return {'shelf': shelf, 'kind': kind, 'query': query}


def best_ocr_query(lines, w, h):
    cands = []
    for ln in lines:
        t = ln['text'].strip()
        if len(t) < 3:
            continue
        low = t.lower().replace('ё', 'e')
        if any(k in low for k in BOTTOM_KW):
            continue
        if any(k in low for k in ('подписаться', 'рекоменд', 'главная', 'shorts', 'ютуб', 'youtube', 'поиск', 'войти')):
            continue
        if re.search(r'^\d{1,2}:\d{2}', low) and len(low) < 20:
            continue
        if ln['y'] / h > 0.62 or _looks_like_comment_noise(t):
            continue
        words = [
            wd for wd in re.findall(r"[A-Za-zА-Яа-яЁё0-9][A-Za-zА-Яа-яЁё0-9\-']+", t)
            if wd.lower().replace('ё', 'e') not in STOPWORDS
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


URL_RE = re.compile(r'https?://[^\s<>"\']+', re.I)
BAD_TITLE_RE = re.compile(
    r'(доступ ограничен|captcha|robot|антибот|ozon\.ru|wildberries|яндекс\s*маркет|страница не найдена|404)',
    re.I,
)


def extract_first_url(text):
    m = URL_RE.search(text or '')
    if not m:
        return ''
    return m.group(0).rstrip('.,);!?]')


def is_marketplace_url(url):
    try:
        host = (urlparse(url).netloc or '').lower()
        path = (urlparse(url).path or '').lower()
        if any(d in host for d in ('ozon.ru', 'wildberries.ru', 'wb.ru', 'market.yandex.ru')):
            return True
        if 'yandex.ru' in host and '/products' in path:
            return True
    except Exception:  # noqa: B902
        pass
    return False


def extract_youtube_id(url):
    try:
        u = urlparse(url or '')
        host = (u.netloc or '').lower().replace('www.', '')
        path = (u.path or '').strip('/')
        if host == 'youtu.be' and path:
            vid = path.split('/')[0]
            return vid if re.fullmatch(r'[A-Za-z0-9_-]{6,20}', vid) else ''
        if host in ('youtube.com', 'm.youtube.com', 'music.youtube.com'):
            qs = dict(parse_qsl(u.query))
            if qs.get('v') and re.fullmatch(r'[A-Za-z0-9_-]{6,20}', qs['v']):
                return qs['v']
            for prefix in ('shorts/', 'embed/', 'live/', 'v/'):
                if path.startswith(prefix):
                    vid = path[len(prefix):].split('/')[0]
                    return vid if re.fullmatch(r'[A-Za-z0-9_-]{6,20}', vid) else ''
    except Exception:  # noqa: B902
        pass
    return ''


def is_youtube_url(url):
    return bool(extract_youtube_id(url))


def extract_instagram_info(url):
    try:
        u = urlparse(url or '')
        host = (u.netloc or '').lower().replace('www.', '').replace('m.', '')
        if host not in ('instagram.com', 'instagr.am'):
            return None
        path = (u.path or '').strip('/')
        parts = [p for p in path.split('/') if p]
        kind = 'post'
        shortcode = ''
        if len(parts) >= 2 and parts[0] in ('p', 'reel', 'reels', 'tv'):
            kind = 'reel' if parts[0].startswith('reel') else ('tv' if parts[0] == 'tv' else 'post')
            shortcode = parts[1]
        elif len(parts) >= 3 and parts[0] == 'share' and parts[1] in ('p', 'reel', 'reels'):
            kind = 'reel' if parts[1].startswith('reel') else 'post'
            shortcode = parts[2]
        elif len(parts) == 1 and parts[0] not in ('explore', 'accounts', 'direct', 'stories'):
            kind = 'profile'
            shortcode = parts[0]
        canonical = f'https://www.instagram.com/{path}/' if path else 'https://www.instagram.com/'
        return {'kind': kind, 'shortcode': shortcode, 'canonical_url': canonical}
    except Exception:  # noqa: B902
        return None


def is_instagram_url(url):
    return bool(extract_instagram_info(url))


def _clean_youtube_title(raw):
    t = re.sub(r'\s+', ' ', html.unescape(raw or '')).strip()
    t = re.sub(r'\s*[-–|]\s*YouTube$', '', t, flags=re.I).strip()
    return t[:140]


def _clean_instagram_title(raw):
    t = re.sub(r'\s+', ' ', html.unescape(raw or '')).strip()
    t = re.sub(r'\s*[|\-–]\s*Instagram.*$', '', t, flags=re.I).strip()
    return t[:140]


def _extract_json_ld_video_desc(body):
    for m in re.finditer(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', body, re.I | re.S):
        raw = html.unescape(m.group(1) or '').strip()
        if not raw:
            continue
        dm = re.search(r'"description"\s*:\s*"((?:\\.|[^"\\])*)"', raw)
        if dm:
            try:
                return json.loads('"' + dm.group(1) + '"').strip()
            except Exception:  # noqa: B902
                return re.sub(r'\s+', ' ', dm.group(1)).strip()
    return ''


def _extract_meta(html_text, names):
    for name in names:
        pattern = rf'<meta[^>]+(?:property|name)=["\']{re.escape(name)}["\'][^>]+content=["\']([^"\']+)["\']'
        m = re.search(pattern, html_text, re.I)
        if m:
            return html.unescape(m.group(1)).strip()
    return ''


async def recognize_youtube_url(url, hint_title=''):
    vid = extract_youtube_id(url)
    is_short = '/shorts/' in (url or '').lower()
    canonical_url = f'https://www.youtube.com/shorts/{vid}' if (is_short and vid) else (
        f'https://www.youtube.com/watch?v={vid}' if vid else url
    )
    title = ''
    author = ''
    description = ''
    thumb_urls = []
    if vid:
        thumb_urls = [
            f'https://i.ytimg.com/vi/{vid}/maxresdefault.jpg',
            f'https://i.ytimg.com/vi/{vid}/sddefault.jpg',
            f'https://i.ytimg.com/vi/{vid}/hqdefault.jpg',
        ]
    timeout = httpx.Timeout(12.0, connect=6.0)
    async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as http:
        try:
            oembed = await http.get(
                'https://www.youtube.com/oembed',
                params={'url': canonical_url, 'format': 'json'},
            )
            if oembed.status_code == 200:
                od = oembed.json()
                title = _clean_youtube_title(od.get('title') or '')
                author = (od.get('author_name') or '').strip()
                if od.get('thumbnail_url'):
                    thumb_urls.insert(0, od['thumbnail_url'])
        except Exception as e:  # noqa: B902
            log.info('youtube oembed failed: %s', e)
        try:
            r = await http.get(
                canonical_url,
                headers={
                    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
                    'Accept-Language': 'ru-RU,ru;q=0.9,en;q=0.8',
                },
            )
            if r.status_code == 200 and r.text:
                body = r.text[:400000]
                if not title:
                    og_t = _extract_meta(body, ('og:title', 'twitter:title'))
                    m_t = re.search(r'<title[^>]*>(.*?)</title>', body, re.I | re.S)
                    title = _clean_youtube_title(og_t or (m_t.group(1) if m_t else ''))
                description = (
                    _extract_json_ld_video_desc(body)
                    or _extract_meta(body, ('og:description', 'description'))
                )
                description = re.sub(r'\s+', ' ', description or '').strip()[:900]
                og_img = _extract_meta(body, ('og:image', 'twitter:image'))
                if og_img:
                    thumb_urls.append(og_img)
        except Exception as e:  # noqa: B902
            log.info('youtube page fetch failed: %s', e)
        cover = None
        for tu in thumb_urls:
            if not tu or not str(tu).startswith('http'):
                continue
            try:
                ir = await http.get(tu, headers={'User-Agent': 'Mozilla/5.0', 'Accept': 'image/*'}, timeout=8)
                if ir.status_code == 200 and 2500 <= len(ir.content) <= 8 * 1024 * 1024:
                    im = load_image(ir.content)
                    if min(im.size) >= 120:
                        im.thumbnail((1080, 1080), LANCZOS)
                        buf = io.BytesIO()
                        im.save(buf, 'JPEG', quality=85, optimize=True)
                        cover = buf.getvalue()
                        break
            except Exception:  # noqa: B902
                continue
    clean_hint = re.sub(r'\s+', ' ', _strip_prompt_prefixes(hint_title or '')).strip()[:140]
    final_title = (clean_hint or title or ('YouTube Shorts' if is_short else 'YouTube видео'))[:120]
    if clean_hint and title and clean_hint.lower() != title.lower():
        description = f'Оригинал: {title}. ' + description if description else f'Оригинал: {title}'
    fmt_label = 'YouTube Shorts' if is_short else 'YouTube'
    facts = [['Источник', fmt_label]]
    if author:
        facts.append(['Канал', author[:100]])
    fallback = cover or make_text_fallback(final_title, subtitle=fmt_label)
    out = dict(DEFAULT_RESULT)
    out.update({
        'kind': 'video',
        'title': final_title,
        'subtitle': f'{fmt_label} · {author}' if author else fmt_label,
        'overview': description[:900],
        'poster_url': None,
        'cover': cover,
        'shot': cover,
        'fallback': fallback,
        'source_label': 'YouTube',
        'source_url': canonical_url,
        'facts': facts,
        'conf': 92 if (title or cover) else 65,
        'rating': None,
        'price': None,
        'buy_links': [],
        'watch_links': [{'label': 'YouTube', 'url': canonical_url}],
        'query': final_title,
    })
    return out


async def recognize_instagram_url(url, hint_title=''):
    info = extract_instagram_info(url) or {'kind': 'post', 'shortcode': '', 'canonical_url': url}
    canonical_url = info['canonical_url']
    ig_kind = info['kind']
    shortcode = info['shortcode']
    title = ''
    author = ''
    description = ''
    thumb_urls = []
    timeout = httpx.Timeout(12.0, connect=6.0)
    async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as http:
        try:
            oe = await http.get(
                'https://api.instagram.com/oembed/',
                params={'url': canonical_url},
                headers={'User-Agent': 'Mozilla/5.0'},
            )
            if oe.status_code == 200:
                od = oe.json()
                title = _clean_instagram_title(od.get('title') or '')
                author = (od.get('author_name') or '').strip().lstrip('@')
                if od.get('thumbnail_url'):
                    thumb_urls.append(od['thumbnail_url'])
        except Exception as e:  # noqa: B902
            log.info('instagram oembed failed: %s', e)
        for ua in (
            'TelegramBot (like TwitterBot)',
            'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1',
        ):
            try:
                r = await http.get(
                    canonical_url,
                    headers={
                        'User-Agent': ua,
                        'Accept': 'text/html,application/xhtml+xml,*/*',
                        'Accept-Language': 'ru-RU,ru;q=0.9,en;q=0.8',
                    },
                )
                if r.status_code == 200 and r.text:
                    body = r.text[:350000]
                    og_t = _extract_meta(body, ('og:title', 'twitter:title'))
                    if og_t and not title:
                        title = _clean_instagram_title(og_t)
                    og_d = _extract_meta(body, ('og:description', 'description'))
                    if og_d and not description:
                        description = re.sub(r'\s+', ' ', og_d).strip()[:900]
                    og_img = _extract_meta(body, ('og:image', 'twitter:image'))
                    if og_img:
                        thumb_urls.append(urljoin(str(r.url), og_img))
                    if not author:
                        am = re.search(r'@([A-Za-z0-9._]{2,32})', (og_t or '') + ' ' + (og_d or ''))
                        if am:
                            author = am.group(1)
                    if title or thumb_urls:
                        break
            except Exception as e:  # noqa: B902
                log.info('instagram page fetch failed: %s', e)
        cover = None
        for tu in thumb_urls:
            if not tu or not str(tu).startswith('http'):
                continue
            try:
                ir = await http.get(
                    tu,
                    headers={
                        'User-Agent': 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15',
                        'Referer': 'https://www.instagram.com/',
                        'Accept': 'image/*',
                    },
                    timeout=8,
                )
                if ir.status_code == 200 and 2500 <= len(ir.content) <= 8 * 1024 * 1024:
                    im = load_image(ir.content)
                    if min(im.size) >= 120:
                        im.thumbnail((1080, 1080), LANCZOS)
                        buf = io.BytesIO()
                        im.save(buf, 'JPEG', quality=85, optimize=True)
                        cover = buf.getvalue()
                        break
            except Exception:  # noqa: B902
                continue
    kind_labels = {'reel': 'Instagram Reels', 'tv': 'Instagram TV', 'profile': 'Instagram профиль', 'post': 'Instagram'}
    fmt_label = kind_labels.get(ig_kind, 'Instagram')
    clean_hint = re.sub(r'\s+', ' ', _strip_prompt_prefixes(hint_title or '')).strip()[:140]
    default_title = f'{fmt_label} {shortcode}'.strip() if shortcode else fmt_label
    final_title = (clean_hint or title or default_title)[:120]
    if clean_hint and title and clean_hint.lower() != title.lower():
        description = f'Оригинал: {title}. ' + description if description else f'Оригинал: {title}'
    if not description:
        description = f'Ссылка: {canonical_url}'
    facts = [['Источник', fmt_label]]
    if author:
        facts.append(['Аккаунт', f'@{author[:90]}'])
    fallback = cover or make_text_fallback(final_title, subtitle=fmt_label)
    out = dict(DEFAULT_RESULT)
    out.update({
        'kind': 'video',
        'title': final_title,
        'subtitle': f'{fmt_label} · @{author}' if author else fmt_label,
        'overview': description[:900],
        'poster_url': None,
        'cover': cover,
        'shot': cover,
        'fallback': fallback,
        'source_label': 'Instagram',
        'source_url': _safe_external_url(canonical_url),
        'facts': facts,
        'conf': 90 if (title or cover) else 62,
        'rating': None,
        'price': None,
        'buy_links': [],
        'watch_links': [{'label': 'Instagram', 'url': canonical_url}],
        'query': final_title,
    })
    return out


def _clean_market_title(raw, source_label):
    t = re.sub(r'\s+', ' ', html.unescape(raw or '')).strip()
    t = re.sub(
        r'\s*[-–/|]\s*(купить на ozon|ozon|wildberries|wb|яндекс\s*маркет|интернет-магазин).*$',
        '',
        t,
        flags=re.I,
    ).strip()
    if not t or len(t) < 3 or BAD_TITLE_RE.search(t):
        return ''
    return t[:140]


def _wb_basket_num(nm_id):
    vol = nm_id // 100000
    ranges = (
        (143, 1), (287, 2), (431, 3), (719, 4), (1007, 5), (1061, 6), (1115, 7),
        (1169, 8), (1313, 9), (1601, 10), (1655, 11), (1919, 12), (2045, 13),
        (2189, 14), (2405, 15), (2621, 16), (2837, 17), (3053, 18), (3269, 19),
        (3485, 20), (3701, 21), (3917, 22), (4133, 23), (4349, 24), (4565, 25),
        (4877, 26), (5189, 27), (5501, 28), (5813, 29), (6125, 30),
    )
    for max_vol, basket in ranges:
        if vol <= max_vol:
            return basket
    return 31


def _extract_wb_nm_id(*urls):
    for u in urls:
        m = re.search(r'/catalog/(\d+)/', u or '')
        if m:
            return int(m.group(1))
    return None


def _wb_basket_hosts(nm_id):
    b = _wb_basket_num(nm_id)
    hosts = [f'basket-{b:02d}.wbbasket.ru']
    for extra in (b + 1, b - 1, b + 2, b + 3):
        if 1 <= extra <= 40:
            h = f'basket-{extra:02d}.wbbasket.ru'
            if h not in hosts:
                hosts.append(h)
    return hosts


def _wb_image_candidates(*urls):
    nm = _extract_wb_nm_id(*urls)
    if not nm:
        return []
    vol = nm // 100000
    part = nm // 1000
    out = []
    for h in _wb_basket_hosts(nm):
        out.append(f'https://{h}/vol{vol}/part{part}/{nm}/images/big/1.webp')
        out.append(f'https://{h}/vol{vol}/part{part}/{nm}/images/big/1.jpg')
    return out


async def _download_product_cover(http, img_url, referer=''):
    if not img_url or not str(img_url).startswith('http'):
        return None
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
        'Accept': 'image/avif,image/webp,image/apng,image/*,*/*;q=0.8',
    }
    if referer:
        headers['Referer'] = referer
    try:
        ir = await http.get(img_url, headers=headers, timeout=8)
        if ir.status_code == 200 and 2500 <= len(ir.content) <= 8 * 1024 * 1024:
            im = load_image(ir.content)
            if min(im.size) >= 180:
                im.thumbnail((900, 900), LANCZOS)
                buf = io.BytesIO()
                im.save(buf, 'JPEG', quality=85, optimize=True)
                return buf.getvalue()
    except Exception:  # noqa: B902
        return None
    return None


async def _fetch_wb_card_json(http, nm_id):
    vol = nm_id // 100000
    part = nm_id // 1000
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
        'Accept': 'application/json',
    }
    for h in _wb_basket_hosts(nm_id):
        url = f'https://{h}/vol{vol}/part{part}/{nm_id}/info/ru/card.json'
        try:
            r = await http.get(url, headers=headers, timeout=6)
            if r.status_code == 200:
                return h, r.json()
        except Exception:  # noqa: B902
            continue
    return None, None


PRICE_RE = re.compile(
    r'(\d{1,3}(?:[\u00a0\u202f]\d{3})+|\d{2,8})\s*(?:₽|руб(?:\.|\s|лей|ля)?|p\.)(?!\s*/\s*мес)',
    re.I,
)


async def recognize_marketplace_url(url, hint_title=''):
    source_label = 'Маркетплейс'
    try:
        host = (urlparse(url).netloc or '').lower().replace('www.', '')
        if 'ozon' in host:
            source_label = 'Ozon'
        elif 'wildberries' in host or 'wb.ru' in host:
            source_label = 'Wildberries'
        elif 'market.yandex' in host or 'yandex' in host:
            source_label = 'Я.Маркет'
    except Exception:  # noqa: B902
        pass
    title = ''
    image_url = ''
    price = None
    resolved_url = url
    cover = None
    timeout = httpx.Timeout(12.0, connect=6.0)
    async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as http:
        try:
            r = await http.get(
                url,
                headers={
                    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
                    'Accept': 'text/html,application/xhtml+xml,*/*',
                    'Accept-Language': 'ru-RU,ru;q=0.9',
                },
            )
            resolved_url = str(r.url)
            if r.status_code == 200 and r.text:
                body = r.text[:250000]
                meta_title = _extract_meta(body, ('og:title', 'twitter:title'))
                m_title = re.search(r'<title[^>]*>(.*?)</title>', body, re.I | re.S)
                title = _clean_market_title(meta_title or (m_title.group(1) if m_title else ''), source_label)
                img_cand = _extract_meta(body, ('og:image', 'twitter:image'))
                if img_cand:
                    image_url = urljoin(resolved_url, img_cand)
                m_price = PRICE_RE.search(html.unescape(body))
                if m_price:
                    n = int(re.sub(r'\D', '', m_price.group(1)))
                    if 50 <= n <= 500000:
                        price = format(n, ',').replace(',', ' ') + ' ₽'
        except Exception as e:  # noqa: B902
            log.info('market url fetch failed: %s', e)
        is_wb = source_label == 'Wildberries' or 'wildberries.ru' in resolved_url or 'wb.ru' in resolved_url
        wb_nm_id = _extract_wb_nm_id(resolved_url, url) if is_wb else None
        if wb_nm_id and (not title or not cover):
            wb_host, wb_card = await _fetch_wb_card_json(http, wb_nm_id)
            if isinstance(wb_card, dict):
                imt_name = _clean_market_title(wb_card.get('imt_name') or '', source_label)
                if imt_name and not title:
                    title = imt_name
                if wb_host and not cover:
                    vol = wb_nm_id // 100000
                    part = wb_nm_id // 1000
                    for ext in ('webp', 'jpg'):
                        cand = f'https://{wb_host}/vol{vol}/part{part}/{wb_nm_id}/images/big/1.{ext}'
                        cover = await _download_product_cover(http, cand, referer=resolved_url)
                        if cover:
                            image_url = cand
                            break
        if not cover and image_url:
            cover = await _download_product_cover(http, image_url, referer=resolved_url)
        if not cover:
            try:
                mr = await http.get(
                    url,
                    headers={'User-Agent': 'TelegramBot (like TwitterBot)', 'Accept': 'text/html,*/*'},
                    timeout=10,
                )
                resolved_url = str(mr.url)
                if mr.status_code == 200 and mr.text:
                    img2 = _extract_meta(mr.text[:250000], ('og:image', 'twitter:image'))
                    if img2:
                        img2 = urljoin(resolved_url, img2)
                        cover = await _download_product_cover(http, img2, referer=resolved_url)
                        if cover:
                            image_url = img2
            except Exception as e:  # noqa: B902
                log.info('market tgbot preview fetch failed: %s', e)
        if not cover and wb_nm_id:
            for cand in _wb_image_candidates(resolved_url, url):
                cover = await _download_product_cover(http, cand, referer=resolved_url)
                if cover:
                    image_url = cand
                    break
    clean_hint = _clean_market_title(_strip_prompt_prefixes(hint_title), source_label) if hint_title else ''
    if clean_hint and (not title or title.startswith('Товар ')):
        title = clean_hint
    if not title:
        title = f'Товар {source_label}'
    fallback = cover or make_text_fallback(title, subtitle=source_label)
    out = dict(DEFAULT_RESULT)
    out.update({
        'kind': 'product',
        'title': title[:120],
        'subtitle': f'товар · {source_label}' if cover else f'{source_label} не отдал фото',
        'overview': f'Ссылка: {url}' if cover else f'Площадка закрыла доступ с сервера. Ссылка: {url}',
        'poster_url': None,
        'cover': cover,
        'shot': cover,
        'fallback': fallback,
        'source_label': source_label,
        'source_url': _safe_external_url(url),
        'facts': [['Источник', source_label]],
        'conf': 88 if cover else 65,
        'rating': None,
        'price': price,
        'buy_links': [{'label': source_label, 'url': url}],
        'watch_links': [],
        'query': title,
    })
    return out


def _strip_json(text):
    text = (text or '').strip()
    if text.startswith('```'):
        text = re.sub(r'^```[a-zA-Z]*\s*', '', text)
        text = re.sub(r'\s*```$', '', text)
    start = text.find('{')
    end = text.rfind('}')
    if start >= 0 and end > start:
        text = text[start:end + 1]
    return text


async def ai_recognize(image_bytes, caption):
    if not GEMINI_API_KEY:
        return None
    clean_cap = _strip_prompt_prefixes(caption or '')
    try:
        im = load_image(image_bytes)
        im.thumbnail((1280, 1280), LANCZOS)
        buf = io.BytesIO()
        im.save(buf, 'JPEG', quality=82, optimize=True)
        b64 = base64.b64encode(buf.getvalue()).decode('ascii')
    except Exception as e:  # noqa: B902
        log.warning('ai image prep failed: %s', e)
        return None
    prompt = (
        'Ты помощник приложения «Полка»: пользователь складывает скриншоты того, что хочет посмотреть, пройти или купить.\n'
        'Определи, что изображено на скриншоте. Учитывай подпись пользователя, если она есть.\n'
        'Верни ТОЛЬКО JSON-объект без пояснений и без markdown:\n'
        '{"kind":"movie|series|game|product|unknown","title":"точное название","query":"поисковый запрос",'
        '"description":"1-2 предложения о фильме/сериале/игре или о товаре","confidence":0-100}\n'
        'Правила: kind=movie — фильм, kind=series — сериал, kind=game — видеоигра (для игр только покупка, без «смотреть»), kind=product — товар.\n'
        'Важно: игнорируй комментарии, ники (@...) и подписи зрителей под видео; если подпись — только жанр/категория, бери название строго со скриншота.\n'
        'Подпись пользователя: ' + (clean_cap or '(пусто)')
    )
    url = f'[https://generativelanguage.googleapis.com/v1beta/models/](https://generativelanguage.googleapis.com/v1beta/models/){GEMINI_MODEL}:generateContent'
    payload = {
        'contents': [{
            'role': 'user',
            'parts': [
                {'text': prompt},
                {'inline_data': {'mime_type': 'image/jpeg', 'data': b64}},
            ],
        }],
        'generationConfig': {'temperature': 0.15, 'responseMimeType': 'application/json'},
    }
    try:
        async with httpx.AsyncClient(timeout=45) as http:
            r = await http.post(url, params={'key': GEMINI_API_KEY}, json=payload)
            if r.status_code != 200:
                log.warning('gemini %s: %s', r.status_code, r.text[:300])
                return None
            data = r.json()
            parts = (((data.get('candidates') or [{}])[0].get('content') or {}).get('parts') or [])
            text = ''.join(p.get('text') or '' for p in parts)
            obj = json.loads(_strip_json(text))
            kind = obj.get('kind')
            if kind not in ('movie', 'series', 'game', 'product', 'unknown'):
                kind = 'unknown'
            try:
                conf = int(obj.get('confidence') or 0)
            except Exception:  # noqa: B902
                conf = 0
            return {
                'kind': kind,
                'title': _strip_prompt_prefixes(str(obj.get('title') or ''))[:200],
                'query': _strip_prompt_prefixes(str(obj.get('query') or ''))[:200],
                'description': str(obj.get('description') or '')[:1000],
                'confidence': max(0, min(100, conf)),
            }
    except Exception as e:  # noqa: B902
        log.warning('gemini failed: %s', e)
        return None


async def _tmdb_get(http, path, params):
    p = dict(params)
    p['api_key'] = TMDB_API_KEY
    try:
        r = await http.get(TMDB_BASE + path, params=p)
        if r.status_code != 200:
            return None
        return r.json()
    except Exception as e:  # noqa: B902
        log.warning('tmdb %s failed: %s', path, e)
        return None


def build_watch_links(title):
    q = (title or '').strip()
    if not q:
        return []
    enc = quote_plus(q)
    return [
        {'label': 'Кинопоиск', 'url': '[https://www.kinopoisk.ru/index.php?kp_query=](https://www.kinopoisk.ru/index.php?kp_query=)' + enc},
        {'label': 'VK Видео', 'url': '[https://vkvideo.ru/?q=](https://vkvideo.ru/?q=)' + enc},
        {'label': 'Okko', 'url': '[https://okko.tv/search?query=](https://okko.tv/search?query=)' + enc},
        {'label': 'Wink', 'url': '[https://wink.ru/search?query=](https://wink.ru/search?query=)' + enc},
        {'label': 'Иви', 'url': '[https://www.ivi.ru/search/?q=](https://www.ivi.ru/search/?q=)' + enc},
        {'label': 'ZONA', 'url': '[https://zona.plus/search/](https://zona.plus/search/)' + enc},
    ]


async def _tmdb_details(http, mtype, tid, query):
    d = await _tmdb_get(http, f'/{mtype}/{tid}', {'language': 'ru-RU', 'append_to_response': 'credits'})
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
            sub.append(f'{runtime // 60} ч {runtime % 60:02d} мин')
        director = next(
            (c.get('name') or '' for c in ((d.get('credits') or {}).get('crew') or []) if c.get('job') == 'Director'),
            '',
        )
        if director:
            facts.append(['Режиссёр', director])
        kind, page = 'movie', 'movie'
    else:
        seasons = d.get('number_of_seasons') or 0
        if seasons:
            sub.append(f'сезонов: {seasons}')
            facts.append(['Сезоны', str(seasons)])
        kind, page = 'series', 'tv'
    if genres:
        sub.append(genres[0].lower())
        facts.append(['Жанры', ', '.join(genres)])
    if vote:
        facts.append(['Рейтинг', f'★ {vote:.1f}'])
    ratio = SequenceMatcher(None, query.lower(), title.lower()).ratio() if query else 0.45
    conf = int(max(55, min(96, 58 + 34 * ratio + (8 if poster_path else 0))))
    return {
        'kind': kind,
        'title': title,
        'subtitle': ' · '.join(sub),
        'overview': overview,
        'poster_url': poster_url,
        'cover': None,
        'source_label': 'TMDB',
        'source_url': f'[https://www.themoviedb.org/](https://www.themoviedb.org/){page}/{tid}',
        'facts': facts,
        'conf': conf,
        'rating': f'{vote:.1f}' if vote else None,
        'price': None,
        'buy_links': [],
        'watch_links': build_watch_links(title),
    }


async def tmdb_search(http, query, kind_pref=None):
    if not TMDB_API_KEY or not query:
        return None
    if kind_pref in ('movie', 'series'):
        tp = 'movie' if kind_pref == 'movie' else 'tv'
        data = await _tmdb_get(
            http,
            f'/search/{tp}',
            {'query': query, 'language': 'ru-RU', 'include_adult': 'false', 'page': 1},
        )
        res = (data or {}).get('results') or []
        if res:
            out = await _tmdb_details(http, tp, res[0]['id'], query)
            if out:
                return out
    data = await _tmdb_get(
        http,
        '/search/multi',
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
            return list(ddgs.images(query=query, region='ru-ru', safesearch='moderate', max_results=6))
    except Exception as e:  # noqa: B902
        log.warning('ddg images failed: %s', e)
        return []


def build_market_links(query):
    q = (query or '').strip()
    if not q:
        return []
    enc = quote_plus(q)
    return [
        {'label': 'Ozon', 'url': '[https://www.ozon.ru/search/?text=](https://www.ozon.ru/search/?text=)' + enc},
        {'label': 'Wildberries', 'url': '[https://www.wildberries.ru/catalog/0/search.aspx?search=](https://www.wildberries.ru/catalog/0/search.aspx?search=)' + enc},
        {'label': 'Я.Маркет', 'url': '[https://market.yandex.ru/search?text=](https://market.yandex.ru/search?text=)' + enc},
    ]


def build_game_buy_links(query):
    q = (query or '').strip()
    if not q:
        return []
    enc = quote_plus(q)
    return [
        {'label': 'Steam', 'url': '[https://store.steampowered.com/search/?term=](https://store.steampowered.com/search/?term=)' + enc},
        {'label': 'Ozon', 'url': '[https://www.ozon.ru/search/?text=](https://www.ozon.ru/search/?text=)' + enc},
        {'label': 'Wildberries', 'url': '[https://www.wildberries.ru/catalog/0/search.aspx?search=](https://www.wildberries.ru/catalog/0/search.aspx?search=)' + enc},
        {'label': 'Я.Маркет', 'url': '[https://market.yandex.ru/search?text=](https://market.yandex.ru/search?text=)' + enc},
    ]


async def game_search(http, query):
    if not query or _looks_like_comment_noise(query):
        return None
    results = await asyncio.to_thread(_ddg_images_sync, f'{query} game cover art')
    for r in results[:6]:
        url = r.get('image')
        if not url or not str(url).startswith('http'):
            continue
        try:
            rr = await http.get(url, headers={'User-Agent': 'Mozilla/5.0', 'Accept': 'image/*'}, timeout=10)
            if rr.status_code != 200 or len(rr.content) < 4000 or len(rr.content) > 8 * 1024 * 1024:
                continue
            im = load_image(rr.content)
            if min(im.size) < 300:
                continue
            im.thumbnail((900, 900), LANCZOS)
            buf = io.BytesIO()
            im.save(buf, 'JPEG', quality=85, optimize=True)
            return {
                'kind': 'game',
                'title': re.sub(r'\s+', ' ', query).strip()[:120],
                'subtitle': 'игра · обложка',
                'overview': '',
                'poster_url': None,
                'cover': buf.getvalue(),
                'source_label': 'веб-поиск',
                'source_url': _safe_external_url(r.get('url') or url),
                'facts': [['Источник', 'обложка игры']],
                'conf': 80,
                'rating': None,
                'price': None,
                'buy_links': build_game_buy_links(query),
                'watch_links': [],
            }
        except Exception:  # noqa: B902
            continue
    return None


async def product_search(http, query, prefer_query_title=True):
    if not query or _looks_like_comment_noise(query):
        return None
    results = await asyncio.to_thread(_ddg_images_sync, query)
    for r in results[:6]:
        url = r.get('image')
        if not url or not str(url).startswith('http'):
            continue
        try:
            rr = await http.get(url, headers={'User-Agent': 'Mozilla/5.0', 'Accept': 'image/*'}, timeout=10)
            if rr.status_code != 200 or len(rr.content) < 2500 or len(rr.content) > 8 * 1024 * 1024:
                continue
            im = load_image(rr.content)
            if min(im.size) < 220:
                continue
            im.thumbnail((900, 900), LANCZOS)
            buf = io.BytesIO()
            im.save(buf, 'JPEG', quality=85, optimize=True)
            title = query if prefer_query_title else (r.get('title') or query)
            title = re.sub(r'\s+', ' ', title).strip()[:90]
            return {
                'kind': 'product',
                'title': title,
                'subtitle': 'товар · обложка найдена в сети',
                'overview': '',
                'poster_url': None,
                'cover': buf.getvalue(),
                'source_label': 'веб-поиск',
                'source_url': _safe_external_url(r.get('url') or url),
                'facts': [['Найдено', f'по запросу «{query}»']],
                'conf': 82 if r.get('title') else 74,
                'rating': None,
                'price': None,
                'buy_links': build_market_links(query),
                'watch_links': [],
            }
        except Exception:  # noqa: B902
            continue
    return None


_RECOG_CACHE = {}
_RECOG_CACHE_TTL = 7200.0


def _cache_get(key):
    entry = _RECOG_CACHE.get(key)
    if not entry:
        return None
    ts, val = entry
    if (asyncio.get_running_loop().time() - ts) > _RECOG_CACHE_TTL:
        _RECOG_CACHE.pop(key, None)
        return None
    return dict(val)


def _cache_set(key, val):
    if len(_RECOG_CACHE) > 256:
        oldest = next(iter(_RECOG_CACHE))
        _RECOG_CACHE.pop(oldest, None)
    _RECOG_CACHE[key] = (asyncio.get_running_loop().time(), dict(val))


def _ai_media_result(kind, title, description, conf):
    clean_title = (_strip_prompt_prefixes(title) or 'Без названия')[:120]
    return {
        'kind': kind,
        'title': clean_title,
        'subtitle': 'определено ИИ',
        'overview': (description or '').strip(),
        'poster_url': None,
        'cover': None,
        'source_label': 'ИИ',
        'source_url': None,
        'facts': [['Источник', 'ИИ']],
        'conf': int(max(65, min(95, conf or 80))),
        'rating': None,
        'price': None,
        'buy_links': [],
        'watch_links': build_watch_links(clean_title),
    }


def _minimal_result(kind, title, description, conf):
    return {
        'kind': kind,
        'title': (_strip_prompt_prefixes(title) or ('Товар' if kind == 'product' else 'Без названия'))[:120],
        'subtitle': '',
        'overview': description or '',
        'poster_url': None,
        'cover': None,
        'source_label': 'ваш скриншот',
        'source_url': None,
        'facts': [['Источник', 'ваш скриншот']],
        'conf': int(max(30, min(92, conf or 55))),
        'rating': None,
        'price': None,
        'buy_links': [],
        'watch_links': [],
    }


async def recognize_image(data, caption):
    clean_caption = _strip_prompt_prefixes(caption or '')
    cache_key = hashlib.sha256(data).hexdigest() + '||' + clean_caption.lower()
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    im = load_image(data)
    (tokens, lines), ai = await asyncio.gather(
        asyncio.to_thread(ocr_image, im),
        ai_recognize(data, clean_caption),
    )
    cleaned = await asyncio.to_thread(clean_screenshot, im, tokens)
    shot = await asyncio.to_thread(to_jpeg_bytes, cleaned, 1600, 84)
    fb_img = await asyncio.to_thread(make_fallback, cleaned)
    fb_buf = io.BytesIO()
    fb_img.save(fb_buf, 'JPEG', quality=82, optimize=True)
    fallback = fb_buf.getvalue()

    parsed = parse_caption(clean_caption)
    ocr_text = best_ocr_query(lines, im.width, im.height)
    caption_query = '' if _is_genre_only_query(parsed['query']) else parsed['query']
    safe_ocr = '' if _looks_like_comment_noise(ocr_text) else ocr_text

    ai_kind = (ai.get('kind') if ai else None) or None
    ai_title = _strip_prompt_prefixes((ai.get('title') if ai else '') or '')
    ai_query = _strip_prompt_prefixes((ai.get('query') if ai else '') or '')
    ai_desc = ((ai.get('description') if ai else '') or '').strip()
    if _is_genre_only_query(ai_title):
        ai_title = ''
    if _is_genre_only_query(ai_query):
        ai_query = ''
    if clean_caption and not _is_genre_only_query(clean_caption):
        parsed_hint = parse_caption(clean_caption)
        if parsed_hint['query'] and not ai_title:
            ai_title = parsed_hint['query']

    primary_query = ai_query or ai_title or safe_ocr or caption_query
    query = primary_query
    result = None
    timeout = httpx.Timeout(15.0, connect=8.0)
    async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as http:
        if ai_kind in ('movie', 'series'):
            if primary_query:
                candidate = await tmdb_search(http, primary_query, ai_kind)
                if candidate and _title_matches(ai_title or safe_ocr, candidate.get('title')):
                    result = candidate
            if not result and (ai_title or ai_desc or primary_query):
                result = _ai_media_result(
                    ai_kind,
                    ai_title or primary_query,
                    ai_desc,
                    (ai.get('confidence') if ai else 0) or 80,
                )
        elif ai_kind == 'game':
            if primary_query:
                result = await game_search(http, primary_query)
            if not result:
                title_game = (ai_title or safe_ocr or caption_query or 'Игра')[:120]
                result = _minimal_result('game', title_game, ai_desc, 50)
                result['buy_links'] = build_game_buy_links(title_game)
        elif ai_kind == 'product':
            if primary_query:
                result = await product_search(http, primary_query, prefer_query_title=True)
            if not result:
                result = _minimal_result(
                    'product',
                    ai_title or safe_ocr or caption_query or 'Товар',
                    ai_desc,
                    50,
                )
            elif ai_title:
                result['title'] = ai_title[:90]
        else:
            kind_pref = parsed['kind']
            if kind_pref == 'product' and primary_query:
                result = await product_search(http, primary_query, prefer_query_title=True)
            elif kind_pref in ('movie', 'series') and primary_query:
                candidate = await tmdb_search(http, primary_query, kind_pref)
                if candidate and _title_matches(ai_title or safe_ocr, candidate.get('title')):
                    result = candidate
            elif primary_query:
                candidate = await tmdb_search(http, primary_query, None)
                if candidate and _title_matches(ai_title or safe_ocr, candidate.get('title')):
                    result = candidate
            if not result and (kind_pref == 'auto' or parsed['shelf'] == 'buy') and primary_query:
                result = await product_search(http, primary_query, prefer_query_title=True)
            if not result:
                kind = kind_pref if kind_pref in ('movie', 'series', 'game', 'product') else (
                    'product' if parsed['shelf'] == 'buy' else 'movie'
                )
                fallback_title = ai_title or safe_ocr or caption_query or 'Без названия'
                if kind in ('movie', 'series') and ai_desc:
                    result = _ai_media_result(kind, fallback_title, ai_desc, (ai.get('confidence') if ai else 0) or 70)
                else:
                    result = _minimal_result(kind, fallback_title, ai_desc, 40)
                    result['subtitle'] = 'в сети не нашлось — оставлю ваш скриншот'

    out = dict(DEFAULT_RESULT)
    out.update(result)
    out['source_url'] = _safe_external_url(out.get('source_url'))
    if ai_desc and not out.get('overview'):
        out['overview'] = ai_desc
    if out.get('kind') == 'product' and query:
        if _is_genre_only_query(clean_caption) or re.search(
            r'(аниме|anime|фильм|кино|сериал|синкай)',
            (clean_caption + ' ' + query).lower(),
        ):
            out['kind'] = 'movie'
            out['buy_links'] = []
            out['watch_links'] = build_watch_links(out.get('title') or query)
        elif not out.get('buy_links'):
            out['buy_links'] = build_market_links(query)
    elif out.get('kind') == 'game':
        out['watch_links'] = []
        if not out.get('buy_links'):
            out['buy_links'] = build_game_buy_links(out.get('title') or query)
    elif out.get('kind') in ('movie', 'series') and not out.get('watch_links'):
        out['watch_links'] = build_watch_links(out.get('title') or query)

    out['shot'] = shot
    out['fallback'] = fallback
    out['query'] = query
    _cache_set(cache_key, out)
    return out


async def get_poster_bytes(result):
    if result.get('source_label') == 'ваш скриншот':
        return result.get('shot') or result.get('fallback')
    if result.get('cover'):
        return result['cover']
    url = result.get('poster_url')
    if url:
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=15) as http:
                r = await http.get(url, headers={'User-Agent': 'Mozilla/5.0'})
                if r.status_code == 200 and len(r.content) > 3000:
                    im = load_image(r.content)
                    im.thumbnail((900, 900), LANCZOS)
                    buf = io.BytesIO()
                    im.save(buf, 'JPEG', quality=85)
                    return buf.getvalue()
        except Exception as e:  # noqa: B902
            log.warning('poster download failed: %s', e)
    return result.get('fallback')


bot_task = None
keepalive_task = None


async def _keepalive_loop():
    target = (SITE_URL or '').rstrip('/') + '/healthz'
    if not target.startswith('http'):
        return
    await asyncio.sleep(60)
    while True:
        try:
            async with httpx.AsyncClient(timeout=10) as http:
                await http.get(target)
        except Exception:  # noqa: B902
            pass
        await asyncio.sleep(600)


@asynccontextmanager
async def lifespan(app):
    global bot_task, keepalive_task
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
    keepalive_task = asyncio.create_task(_keepalive_loop(), name='render-keepalive')
    yield
    if keepalive_task:
        keepalive_task.cancel()
        try:
            await keepalive_task
        except BaseException:  # noqa: B902
            pass
    if bot_task:
        bot_task.cancel()
        try:
            await bot_task
        except BaseException:  # noqa: B902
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


class Credentials(BaseModel):
    username: str
    password: str


class ShelfName(BaseModel):
    name: str


class ItemPatch(BaseModel):
    shelf_id: int | None = None
    title: str | None = None
    subtitle: str | None = None
    overview: str | None = None
    price: str | None = None
    kind: str | None = None


USER_RE = re.compile(r'^[A-Za-z0-9_-]{3,24}$')


class UsernameChange(BaseModel):
    username: str


class PasswordChange(BaseModel):
    current_password: str
    new_password: str


class AccountDelete(BaseModel):
    password: str


async def current_user(request: Request):
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        raise HTTPException(status_code=401, detail='Не авторизован')
    row = await db_session_get(_token_hash(token))
    if not row:
        raise HTTPException(status_code=401, detail='Сессия истекла')
    return {
        'id': row['id'],
        'username': row['username'],
        'is_admin': row['is_admin'],
        'tg_chat_id': row['tg_chat_id'],
    }


async def admin_user(user: dict = Depends(current_user)):
    if not user.get('is_admin'):
        raise HTTPException(status_code=403, detail='Только для администратора')
    return user


def _set_session_cookie(response, token):
    response.set_cookie(
        key=SESSION_COOKIE,
        value=token,
        max_age=SESSION_DAYS * 86400,
        httponly=True,
        samesite='lax',
        secure=COOKIE_SECURE,
        path='/',
    )


def _user_payload(row):
    return {
        'id': row['id'],
        'username': row['username'],
        'is_admin': row['is_admin'],
        'tg_chat_id': row['tg_chat_id'],
    }


def _row_json(row, field):
    val = row[field]
    if isinstance(val, str):
        try:
            return json.loads(val)
        except Exception:  # noqa: B902
            return []
    return val or []


def _clean_shelf_name(raw):
    name = re.sub(r'\s+', ' ', (raw or '').strip())
    if not name:
        raise HTTPException(status_code=400, detail='Введите название полки')
    if len(name) > 40:
        raise HTTPException(status_code=400, detail='Название — до 40 символов')
    return name


def _video_watch_links(row, raw_links):
    src = _safe_external_url(row['source_url'])
    filtered = [
        x for x in raw_links
        if isinstance(x, dict) and any(k in str(x.get('label') or '').lower() for k in ('youtube', 'instagram'))
    ]
    if filtered:
        return filtered
    if src and (is_youtube_url(src) or is_instagram_url(src)):
        label = 'Instagram' if is_instagram_url(src) else 'YouTube'
        return [{'label': label, 'url': src}]
    return []


@app.post('/api/register')
async def api_register(body: Credentials, request: Request, response: Response):
    username = re.sub(r'\s+', '', body.username or '').lower()
    if not re.fullmatch(r'[a-z0-9_.-]{3,24}', username):
        raise HTTPException(status_code=400, detail='Логин: 3-24 символа, латиница, цифры, .-_')
    password = body.password or ''
    if len(password) < 6 or len(password) > 128:
        raise HTTPException(status_code=400, detail='Пароль: от 6 до 128 символов')
    if await db_user_by_username(username):
        raise HTTPException(status_code=409, detail='Такой логин уже занят')
    row = await db_create_user(username, hash_password(password))
    ip = client_ip(request)
    token = secrets.token_urlsafe(32)
    await db_session_create(
        row['id'],
        _token_hash(token),
        datetime.now(timezone.utc) + timedelta(days=SESSION_DAYS),
        ip,
        (request.headers.get('user-agent') or '')[:300],
    )
    _set_session_cookie(response, token)
    await db_log(row['id'], username, 'register', '', ip)
    return {'user': {'id': row['id'], 'username': username, 'is_admin': False, 'tg_chat_id': None}, 'bot_username': BOT_USERNAME or ''}


@app.post('/api/login')
async def api_login(body: Credentials, request: Request, response: Response):
    username = (body.username or '').strip().lower()
    ip = client_ip(request)
    row = await db_user_by_username(username)
    if not row or not verify_password(body.password or '', row['pass_hash']):
        await db_log(row['id'] if row else None, username, 'login_failed', '', ip)
        raise HTTPException(status_code=401, detail='Неверный логин или пароль')
    token = secrets.token_urlsafe(32)
    await db_session_create(
        row['id'],
        _token_hash(token),
        datetime.now(timezone.utc) + timedelta(days=SESSION_DAYS),
        ip,
        (request.headers.get('user-agent') or '')[:300],
    )
    _set_session_cookie(response, token)
    await db_touch_login(row['id'])
    await db_log(row['id'], row['username'], 'login', '', ip)
    return {'user': _user_payload(row), 'bot_username': BOT_USERNAME or ''}


@app.post('/api/logout')
async def api_logout(request: Request, response: Response, user: dict = Depends(current_user)):
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        await db_session_delete(_token_hash(token))
    response.delete_cookie(SESSION_COOKIE, path='/')
    await db_log(user['id'], user['username'], 'logout', '', client_ip(request))
    return {'ok': True}


@app.patch('/api/account/username')
async def api_change_username(body: UsernameChange, request: Request, user: dict = Depends(current_user)):
    name = (body.username or '').strip()
    if not USER_RE.match(name):
        raise HTTPException(status_code=400, detail='Логин: латиница, цифры, _ или -, 3-24 символа')
    existing = await db_user_by_username(name)
    if existing and existing['id'] != user['id']:
        raise HTTPException(status_code=409, detail='Логин уже занят')
    await db_update_username(user['id'], name)
    await db_log(user['id'], name, 'username_changed', '', client_ip(request))
    updated = dict(user)
    updated['username'] = name
    return {'ok': True, 'user': updated}


@app.post('/api/account/password')
async def api_change_password(body: PasswordChange, request: Request, user: dict = Depends(current_user)):
    row = await db_user_by_username(user['username'])
    if not row or not verify_password(body.current_password or '', row['pass_hash']):
        raise HTTPException(status_code=400, detail='Неверный текущий пароль')
    new_pw = body.new_password or ''
    if len(new_pw) < 6 or len(new_pw) > 128:
        raise HTTPException(status_code=400, detail='Новый пароль: от 6 до 128 символов')
    await db_update_password(user['id'], hash_password(new_pw))
    await db_log(user['id'], user['username'], 'password_changed', '', client_ip(request))
    return {'ok': True}


@app.post('/api/account/sessions/revoke')
async def api_revoke_sessions(request: Request, response: Response, user: dict = Depends(current_user)):
    await db_revoke_user_sessions(user['id'])
    await db_log(user['id'], user['username'], 'sessions_revoked', '', client_ip(request))
    response.delete_cookie(SESSION_COOKIE, path='/')
    return {'ok': True}


@app.delete('/api/account')
async def api_delete_account(body: AccountDelete, request: Request, response: Response, user: dict = Depends(current_user)):
    row = await db_user_by_username(user['username'])
    if not row or not verify_password(body.password or '', row['pass_hash']):
        raise HTTPException(status_code=400, detail='Неверный пароль')
    await db_log(user['id'], user['username'], 'account_deleted', '', client_ip(request))
    await db_delete_user(user['id'])
    response.delete_cookie(SESSION_COOKIE, path='/')
    return {'ok': True}


@app.get('/api/me')
async def api_me(response: Response, user: dict = Depends(current_user)):
    response.headers['Cache-Control'] = 'no-store'
    return {'user': user, 'bot_username': BOT_USERNAME or ''}


@app.post('/api/telegram/link')
async def api_tg_link(user: dict = Depends(current_user)):
    if not BOT_USERNAME:
        raise HTTPException(status_code=503, detail='Бот ещё не запустился, попробуйте чуть позже')
    code = secrets.token_urlsafe(9)
    await db_set_link_code(user['id'], code)
    return {'url': f'[https://t.me/](https://t.me/){BOT_USERNAME}?start={code}'}


@app.get('/api/items')
async def api_items(user: dict = Depends(current_user)):
    rows = await db_list_active(user['id'])
    items = []
    for r in rows:
        has_cover = bool(r['has_cover'])
        poster = r['poster_url'] or (f'/api/cover/{r["id"]}' if has_cover else f'/api/fallback/{r["id"]}')
        watch_links = list(_row_json(r, 'watch_links'))
        if r['kind'] in ('movie', 'series'):
            defaults = build_watch_links(r['title'])
            existing_labels = {str(x.get('label') or '').lower() for x in watch_links if isinstance(x, dict)}
            for d in defaults:
                if d['label'].lower() not in existing_labels:
                    watch_links.append(d)
        elif r['kind'] == 'video':
            watch_links = _video_watch_links(r, watch_links)
        items.append({
            'id': r['id'],
            'kind': r['kind'],
            'shelf_id': r['shelf_id'],
            'shelf_name': r['shelf_name'] or '',
            'title': r['title'],
            'subtitle': r['subtitle'] or '',
            'overview': r['overview'] or '',
            'poster': poster,
            'fallback': f'/api/fallback/{r["id"]}',
            'source_label': r['source_label'] or '',
            'source_url': _safe_external_url(r['source_url']),
            'facts': _row_json(r, 'facts'),
            'conf': r['conf'] or 0,
            'rating': r['rating'],
            'price': r['price'],
            'buy_links': _row_json(r, 'buy_links'),
            'watch_links': watch_links,
            'created_at': r['created_at'].isoformat() if r['created_at'] else '',
            'has_shot': bool(r['has_shot']),
        })
    return {'items': items}


@app.get('/api/cover/{item_id}')
async def api_cover(item_id: int, user: dict = Depends(current_user)):
    row = await db_get(item_id)
    if not row or row['user_id'] != user['id'] or not row['cover']:
        raise HTTPException(status_code=404, detail='Нет обложки')
    return Response(content=bytes(row['cover']), media_type='image/jpeg', headers={'Cache-Control': 'private, max-age=3600'})


@app.get('/api/fallback/{item_id}')
async def api_fallback(item_id: int, user: dict = Depends(current_user)):
    row = await db_get(item_id)
    if not row or row['user_id'] != user['id'] or not row['fallback']:
        raise HTTPException(status_code=404, detail='Нет картинки')
    return Response(content=bytes(row['fallback']), media_type='image/jpeg', headers={'Cache-Control': 'private, max-age=3600'})


@app.get('/api/shot/{item_id}')
async def api_shot(item_id: int, user: dict = Depends(current_user)):
    row = await db_get(item_id)
    if not row or row['user_id'] != user['id'] or not row['shot']:
        raise HTTPException(status_code=404, detail='Нет скриншота')
    return Response(content=bytes(row['shot']), media_type='image/jpeg', headers={'Cache-Control': 'private, max-age=3600'})


@app.patch('/api/items/{item_id}')
async def api_patch(item_id: int, body: ItemPatch, request: Request, user: dict = Depends(current_user)):
    row = await db_get(item_id)
    if not row or row['user_id'] != user['id']:
        raise HTTPException(status_code=404, detail='Карточка не найдена')
    shelf_id = body.shelf_id
    if shelf_id is not None and not await db_shelf_get(shelf_id, user['id']):
        raise HTTPException(status_code=404, detail='Полка не найдена')
    kind = body.kind
    if kind is not None and kind not in ('movie', 'series', 'game', 'product', 'video'):
        raise HTTPException(status_code=400, detail='Неверный тип карточки')
    title = None if body.title is None else (body.title.strip()[:200] or None)
    subtitle = None if body.subtitle is None else body.subtitle.strip()[:300]
    overview = None if body.overview is None else body.overview.strip()[:3000]
    price = None if body.price is None else body.price.strip()[:40]
    updated = await db_update_item(item_id, user['id'], shelf_id, title, subtitle, overview, price, kind)
    if not updated:
        raise HTTPException(status_code=404, detail='Карточка не найдена')
    if title is not None or kind is not None:
        if updated['kind'] in ('movie', 'series'):
            await db_set_links(item_id, 'watch_links', build_watch_links(updated['title']))
        elif updated['kind'] == 'video':
            await db_set_links(item_id, 'watch_links', _video_watch_links(row, _row_json(row, 'watch_links')))
        elif updated['kind'] == 'game':
            await db_set_links(item_id, 'watch_links', [])
            await db_set_links(item_id, 'buy_links', build_game_buy_links(updated['title']))
        elif updated['kind'] == 'product' and not _row_json(row, 'buy_links'):
            await db_set_links(item_id, 'buy_links', build_market_links(updated['title']))
    changed = [
        name for name, val in (
            ('полка', shelf_id), ('название', title), ('подзаголовок', subtitle),
            ('описание', overview), ('цена', price), ('тип', kind),
        ) if val is not None
    ]
    await db_log(user['id'], user['username'], 'item_edited', f"{row['title'] or ''}: {', '.join(changed) or 'без изменений'}", client_ip(request))
    return {'ok': True}


@app.delete('/api/items/{item_id}')
async def api_delete(item_id: int, request: Request, user: dict = Depends(current_user)):
    row = await db_get(item_id)
    if not row or row['user_id'] != user['id']:
        raise HTTPException(status_code=404, detail='Карточка не найдена')
    await db_delete(item_id, user['id'])
    await db_log(user['id'], user['username'], 'item_deleted', row['title'] or '', client_ip(request))
    return {'ok': True}


@app.get('/api/shelves')
async def api_shelves(user: dict = Depends(current_user)):
    rows = await db_list_shelves(user['id'])
    return {
        'shelves': [
            {'id': r['id'], 'name': r['name'], 'position': r['position'], 'count': int(r['item_count'] or 0)}
            for r in rows
        ]
    }


@app.post('/api/shelves')
async def api_shelf_add(body: ShelfName, request: Request, user: dict = Depends(current_user)):
    name = _clean_shelf_name(body.name)
    if await db_shelf_by_name(name, user['id']):
        raise HTTPException(status_code=409, detail='Полка с таким названием уже есть')
    row = await db_add_shelf(user['id'], name)
    await db_log(user['id'], user['username'], 'shelf_added', name, client_ip(request))
    return {'shelf': {'id': row['id'], 'name': row['name'], 'position': row['position'], 'count': 0}}


@app.patch('/api/shelves/{sid}')
async def api_shelf_rename(sid: int, body: ShelfName, request: Request, user: dict = Depends(current_user)):
    name = _clean_shelf_name(body.name)
    old = await db_shelf_get(sid, user['id'])
    if not old:
        raise HTTPException(status_code=404, detail='Полка не найдена')
    dup = await db_shelf_by_name(name, user['id'])
    if dup and int(dup['id']) != sid:
        raise HTTPException(status_code=409, detail='Полка с таким названием уже есть')
    row = await db_rename_shelf(sid, user['id'], name)
    await db_log(user['id'], user['username'], 'shelf_renamed', f"{old['name']} -> {name}", client_ip(request))
    return {'shelf': {'id': row['id'], 'name': row['name']}}


@app.delete('/api/shelves/{sid}')
async def api_shelf_delete(sid: int, request: Request, user: dict = Depends(current_user)):
    old = await db_shelf_get(sid, user['id'])
    if not old:
        raise HTTPException(status_code=404, detail='Полка не найдена')
    moved, moved_to = await db_delete_shelf(sid, user['id'])
    await db_log(user['id'], user['username'], 'shelf_deleted', f"{old['name']} (карточек: {int(moved or 0)})", client_ip(request))
    return {'ok': True, 'moved': int(moved or 0), 'moved_to': moved_to or ''}


@app.get('/api/admin/users')
async def api_admin_users(admin: dict = Depends(admin_user)):
    rows = await db_admin_users()
    return {
        'users': [
            {
                'id': r['id'],
                'username': r['username'],
                'is_admin': r['is_admin'],
                'created_at': r['created_at'].isoformat() if r['created_at'] else '',
                'last_login_at': r['last_login_at'].isoformat() if r['last_login_at'] else '',
                'tg_linked': bool(r['tg_linked']),
                'item_count': int(r['item_count'] or 0),
            }
            for r in rows
        ]
    }


@app.get('/api/admin/logs')
async def api_admin_logs(admin: dict = Depends(admin_user), limit: int = Query(default=200, ge=1, le=500)):
    rows = await db_admin_logs(limit)
    return {
        'logs': [
            {
                'created_at': r['created_at'].isoformat() if r['created_at'] else '',
                'username': r['username'] or '',
                'action': r['action'],
                'detail': r['detail'] or '',
                'ip': r['ip'] or '',
            }
            for r in rows
        ]
    }


@app.get('/healthz')
async def healthz():
    return JSONResponse({'ok': True})


@app.get('/')
async def index():
    return FileResponse(os.path.join(STATIC_DIR, 'index.html'), headers={'Cache-Control': 'no-cache'})


if os.path.isdir(STATIC_DIR):
    app.mount('/static', StaticFiles(directory=STATIC_DIR), name='static')
