# -*- coding: utf-8 -*-
"""
Telegram-бот «Полка» (aiogram 3, long polling).
"""
import asyncio
import html
import io
import json
import logging
import re
import time
from urllib.parse import urlparse

import httpx
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

import app as core

log = logging.getLogger('polka.bot')
bot = Bot(token=core.BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

KIND_LABEL = {
    'movie': 'Фильм',
    'series': 'Сериал',
    'game': 'Игра',
    'product': 'Товар',
    'video': 'Видео',
}
EMPTY_KB = InlineKeyboardMarkup(inline_keyboard=[])
BTN_MEDIA = 'Фильм / Сериал'
BTN_SHOP = 'Товар по ссылке'
BTN_YT = 'YouTube'
BTN_IG = 'Instagram'
BTN_CANCEL = 'Отмена'
TTL_SEC = 600.0
FLOW = {}
CHAT_LOCKS = {}

URL_RE = re.compile(r'https?://[^\s<>"]+', re.IGNORECASE)


def _extract_url(text):
    if hasattr(core, 'extract_first_url'):
        try:
            u = core.extract_first_url(text)
            if u:
                return u.strip().rstrip('.,);!?]')
        except Exception:  # noqa: B902
            pass
    m = URL_RE.search(text or '')
    return m.group(0).rstrip('.,);!?]') if m else ''


def _is_instagram_url(url):
    if not url:
        return False
    if hasattr(core, 'is_instagram_url'):
        try:
            if core.is_instagram_url(url):
                return True
        except Exception:  # noqa: B902
            pass
    try:
        host = (urlparse(url).netloc or '').lower()
        host = host.split(':', 1)[0]
        return host in {'instagram.com', 'www.instagram.com', 'm.instagram.com', 'instagr.am', 'www.instagr.am'}
    except Exception:  # noqa: B902
        return 'instagram.com' in (url or '').lower()


def _parse_instagram_fallback(url):
    if hasattr(core, 'extract_instagram_info'):
        try:
            info = core.extract_instagram_info(url)
            if isinstance(info, dict):
                return info
        except Exception:  # noqa: B902
            pass
    parsed = urlparse(url)
    parts = [p for p in (parsed.path or '').split('/') if p]
    kind = 'post'
    shortcode = ''
    username = ''
    if len(parts) >= 2 and parts[0] in {'reel', 'reels', 'p', 'tv'}:
        kind = 'reel' if parts[0].startswith('reel') else parts[0]
        shortcode = parts[1]
    elif len(parts) >= 2 and parts[0] == 'stories':
        kind = 'story'
        username = parts[1]
        shortcode = parts[2] if len(parts) >= 3 else ''
    elif len(parts) >= 1:
        kind = 'profile'
        username = parts[0]
    canonical = f'https://www.instagram.com{parsed.path}' if parsed.path else url
    return {
        'kind': kind,
        'shortcode': shortcode,
        'username': username,
        'canonical_url': canonical,
    }


def _chat_lock(chat_id):
    lock = CHAT_LOCKS.get(chat_id)
    if lock is None:
        lock = asyncio.Lock()
        CHAT_LOCKS[chat_id] = lock
    return lock


def _main_kb():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_MEDIA), KeyboardButton(text=BTN_SHOP)],
            [KeyboardButton(text=BTN_YT), KeyboardButton(text=BTN_IG)],
            [KeyboardButton(text=BTN_CANCEL)],
        ],
        resize_keyboard=True,
        input_field_placeholder='Скриншот, ссылка на товар, YouTube или Instagram...',
    )


def _cancel_kb():
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=BTN_CANCEL)]],
        resize_keyboard=True,
        input_field_placeholder='Напиши комментарий или нажми Отмена...',
    )


async def _restore_main_kb(chat_id, text=None):
    try:
        msg = await bot.send_message(
            chat_id=chat_id,
            text=text or 'Выбери режим внизу.',
            reply_markup=_main_kb(),
        )
        if text is None:
            try:
                await bot.delete_message(chat_id=chat_id, message_id=msg.message_id)
            except Exception:  # noqa: B902
                pass
    except Exception as e:  # noqa: B902
        log.warning('restore main kb failed chat=%s: %s', chat_id, e)


def _link_hint():
    if core.SITE_URL:
        return f'Аккаунт не привязан. Откройте {core.SITE_URL}, войдите и нажмите «Подключить Telegram».'
    return 'Аккаунт не привязан. Войдите на сайт и нажмите «Подключить Telegram».'


def _kind_label(kind):
    return KIND_LABEL.get(kind, 'Вещь')


def _safe_links(val):
    if isinstance(val, list):
        return val
    if isinstance(val, str):
        try:
            parsed = json.loads(val)
            return parsed if isinstance(parsed, list) else []
        except Exception:  # noqa: B902
            return []
    return []


def _strip_html_tags(text):
    return re.sub(r'<[^>]+>', '', text or '')


def _safe_caption(lines, limit=1024):
    out = []
    cur_len = 0
    for ln in lines:
        s = (ln or '').strip()
        if not s:
            continue
        add_len = len(s) + (1 if out else 0)
        if cur_len + add_len > limit:
            break
        out.append(s)
        cur_len += add_len
    text = '\n'.join(out)
    if text.count('<b>') > text.count('</b>'):
        text = text.replace('<b>', '').replace('</b>', '')
    if re.search(r'<a\b[^>]*>', text) and text.count('</a>') < len(re.findall(r'<a\b[^>]*>', text)):
        text = re.sub(r'<a\b[^>]*>[^<]*$', '', text)
    return text[:limit]


def _caption_text(item, draft=True):
    data = dict(item) if item is not None else {}
    title_raw = str(core._strip_prompt_prefixes(data.get('title') or '') or 'Без названия')
    title = html.escape(title_raw)
    lines = [f'<b>{title}</b>']
    if data.get('subtitle'):
        lines.append(html.escape(str(data['subtitle'])[:140]))
    lines.append(f"{_kind_label(data.get('kind'))} · совпадение {int(data.get('conf') or 0)}%")
    if data.get('price'):
        lines.append(f"Цена: {html.escape(str(data['price']))}")
    if data.get('source_label'):
        lines.append(f"Источник: {html.escape(str(data['source_label']))}")
    overview = (data.get('overview') or '').strip()
    if overview:
        lines.append(html.escape(overview[:190]))
    buy_links = _safe_links(data.get('buy_links'))
    watch_links = _safe_links(data.get('watch_links'))
    kind = data.get('kind')
    if kind == 'game' and buy_links:
        first = buy_links[0]
        if isinstance(first, dict) and first.get('url'):
            lines.append(
                f'Купить: <a href="{html.escape(str(first["url"]))}">'
                f'{html.escape(str(first.get("label") or "Ссылка"))}</a>'
            )
    elif kind == 'product':
        first_buy = buy_links[0] if (buy_links and isinstance(buy_links[0], dict)) else {}
        buy_url = first_buy.get('url') or data.get('source_url') or ''
        lbl = html.escape(str(first_buy.get('label') or data.get('source_label') or 'Ссылка'))
        if buy_url:
            lines.append(f'Купить: <a href="{html.escape(str(buy_url))}">{lbl}</a>')
    elif kind in ('movie', 'series'):
        links = watch_links or core.build_watch_links(title_raw)
        if links:
            parts = [
                f'<a href="{html.escape(str(x["url"]))}">{html.escape(str(x.get("label") or "Ссылка"))}</a>'
                for x in links[:6] if isinstance(x, dict) and x.get('url')
            ]
            if parts:
                lines.append('Смотреть: ' + ' · '.join(parts))
    elif kind == 'video':
        first_watch = watch_links[0] if (watch_links and isinstance(watch_links[0], dict)) else {}
        watch_url = first_watch.get('url') or data.get('source_url') or ''
        lbl = html.escape(str(first_watch.get('label') or data.get('source_label') or 'Ссылка'))
        if watch_url:
            lines.append(f'Смотреть: <a href="{html.escape(str(watch_url))}">{lbl}</a>')
    lines.append('Черновик готов. Подтвердить, отредактировать или отменить?' if draft else 'Куда положить?')
    return _safe_caption(lines, limit=1024)


def _site_kb():
    if core.SITE_URL:
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text='Открыть мои полки', url=core.SITE_URL)],
        ])
    return None


def _draft_kb(item_id):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text='Подтвердить', callback_data=f'approve:{item_id}')],
        [
            InlineKeyboardButton(text='Фильм', callback_data=f'setkind:{item_id}:movie'),
            InlineKeyboardButton(text='Сериал', callback_data=f'setkind:{item_id}:series'),
            InlineKeyboardButton(text='Игра', callback_data=f'setkind:{item_id}:game'),
            InlineKeyboardButton(text='Товар', callback_data=f'setkind:{item_id}:product'),
            InlineKeyboardButton(text='Видео', callback_data=f'setkind:{item_id}:video'),
        ],
        [
            InlineKeyboardButton(text='Редактировать', callback_data=f'edit:{item_id}'),
            InlineKeyboardButton(text='Отменить', callback_data=f'delete:{item_id}'),
        ],
    ])


def _shelf_kb(item_id, shelves):
    rows = []
    cur = []
    for s in shelves[:8]:
        cur.append(InlineKeyboardButton(
            callback_data=f"confirm:{item_id}:{int(s['id'])}",
            text=str(s['name'])[:28],
        ))
        if len(cur) == 2:
            rows.append(cur)
            cur = []
    if cur:
        rows.append(cur)
    rows.append([InlineKeyboardButton(text='Удалить', callback_data=f'delete:{item_id}')])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _prune_flow():
    now = time.monotonic()
    expired = [k for k, v in FLOW.items() if now > v.get('expires_at', 0)]
    for k in expired:
        FLOW.pop(k, None)


def _get_flow(chat_id):
    _prune_flow()
    return FLOW.get(chat_id)


def _set_flow(chat_id, **kwargs):
    FLOW[chat_id] = {**kwargs, 'expires_at': time.monotonic() + TTL_SEC}


async def _pick_preview(result, fallback_bytes=None):
    if result.get('source_label') == 'ваш скриншот':
        return result.get('shot') or fallback_bytes or result.get('fallback')
    preview = await core.get_poster_bytes(result)
    return preview or fallback_bytes or result.get('fallback')


def _short_err(exc):
    msg = str(exc or 'Ошибка').replace('\n', ' ').strip()
    return msg[:160] if msg else 'Ошибка'


async def ai_describe_instagram_url(url, hint_title='', current_title='', current_overview=''):
    if not core.GEMINI_API_KEY:
        return None
    info = _parse_instagram_fallback(url)
    prompt = (
        'Пользователь сохраняет ссылку из Instagram в приложение «Полка», но Instagram закрыл доступ с сервера и вернул пустую страницу.\n'
        'Сформируй краткое, аккуратное описание и при необходимости уточнённое название на русском языке (1-2 предложения), '
        'не выдумывая несуществующих фактов.\n'
        'Верни ТОЛЬКО JSON-объект без markdown: {"title":"...","overview":"..."}\n'
        f'URL: {info.get("canonical_url") or url}\n'
        f'Тип: {info.get("kind") or "post"}\n'
        f'Аккаунт: {info.get("username") or "(не указан)"}\n'
        f'Подсказка пользователя: {(hint_title or "").strip() or "(пусто)"}\n'
        f'Текущий заголовок: {(current_title or "").strip() or "(пусто)"}\n'
        f'Текущее описание: {(current_overview or "").strip() or "(пусто)"}'
    )
    api_url = f'https://generativelanguage.googleapis.com/v1beta/models/{core.GEMINI_MODEL}:generateContent'
    payload = {
        'contents': [{'role': 'user', 'parts': [{'text': prompt}]}],
        'generationConfig': {'temperature': 0.25, 'responseMimeType': 'application/json'},
    }
    try:
        async with httpx.AsyncClient(timeout=25) as http:
            r = await http.post(api_url, params={'key': core.GEMINI_API_KEY}, json=payload)
            if r.status_code != 200:
                log.warning('gemini ig fallback %s: %s', r.status_code, r.text[:250])
                return None
            data = r.json()
            parts = (((data.get('candidates') or [{}])[0].get('content') or {}).get('parts') or [])
            raw_text = ''.join(p.get('text') or '' for p in parts)
            obj = json.loads(core._strip_json(raw_text))
            title = re.sub(r'\s+', ' ', str(obj.get('title') or '')).strip()[:120]
            overview = re.sub(r'\s+', ' ', str(obj.get('overview') or '')).strip()[:600]
            if not title and not overview:
                return None
            return {'title': title, 'overview': overview}
    except Exception as e:  # noqa: B902
        log.warning('gemini ig fallback failed: %s', e)
        return None


async def _send_or_edit_card(message, chat_id, preview_bytes, cap_html, kb, edit_msg_id=None):
    plain_cap = _strip_html_tags(cap_html)[:1024]
    if edit_msg_id:
        try:
            await bot.edit_message_media(
                chat_id=chat_id,
                message_id=edit_msg_id,
                media=InputMediaPhoto(media=BufferedInputFile(preview_bytes, filename='cover.jpg'), caption=cap_html),
                reply_markup=kb,
            )
            return edit_msg_id
        except Exception:  # noqa: B902
            try:
                await bot.edit_message_media(
                    chat_id=chat_id,
                    message_id=edit_msg_id,
                    media=InputMediaPhoto(
                        media=BufferedInputFile(preview_bytes, filename='cover.jpg'),
                        caption=plain_cap,
                        parse_mode=None,
                    ),
                    reply_markup=kb,
                )
                return edit_msg_id
            except Exception:  # noqa: B902
                pass
    try:
        sent = await message.answer_photo(
            BufferedInputFile(preview_bytes, filename='cover.jpg'),
            reply_markup=kb,
            caption=cap_html,
        )
        return sent.message_id
    except Exception:  # noqa: B902
        sent = await message.answer_photo(
            BufferedInputFile(preview_bytes, filename='cover.jpg'),
            caption=plain_cap,
            parse_mode=None,
            reply_markup=kb,
        )
        return sent.message_id


@dp.message(Command('start', 'help'))
async def cmd_start(message: Message):
    parts = (message.text or '').split(maxsplit=1)
    payload = parts[1].strip() if len(parts) > 1 else ''
    if payload:
        user = await core.db_link_user_by_code(payload, message.chat.id)
        if user:
            uname = html.escape(user['username'])
            await message.answer(
                f'Telegram привязан к аккаунту «{uname}». Выбирай режим внизу или присылай скриншот / ссылку.',
                reply_markup=_main_kb(),
            )
            await core.db_log(user['id'], user['username'], 'bot_linked', '', '')
            return
        await message.answer('Код не найден или устарел. Откройте сайт и нажмите «Подключить Telegram» ещё раз.')
        return
    user = await core.db_user_by_chat(message.chat.id)
    if not user:
        await message.answer(_link_hint())
        return
    FLOW.pop(message.chat.id, None)
    await message.answer(
        '<b>Полка</b>\n\n'
        '• <b>Фильм / Сериал</b> — скриншот + подсказка -> черновик.\n'
        '• <b>Товар по ссылке</b> — ссылка на Ozon / WB / Я.Маркет -> черновик.\n'
        '• <b>YouTube</b> — ссылка на видео или Shorts -> название, описание и превью.\n'
        '• <b>Instagram</b> — ссылка на пост, Reels, Stories или профиль -> черновик.',
        reply_markup=_main_kb(),
    )


@dp.message(Command('cancel'))
async def cmd_cancel(message: Message):
    FLOW.pop(message.chat.id, None)
    await message.answer('Действие отменено.', reply_markup=_main_kb())


@dp.message(Command('shelves'))
async def cmd_shelves(message: Message):
    user = await core.db_user_by_chat(message.chat.id)
    if not user:
        await message.answer(_link_hint())
        return
    shelves = await core.db_list_shelves(user['id'])
    if not shelves:
        await message.answer('Полок пока нет. Создайте их на сайте.', reply_markup=_main_kb())
        return
    lines = ['<b>Ваши полки:</b>']
    for s in shelves:
        lines.append(f"• {html.escape(str(s['name']))} — {int(s.get('item_count') or 0)}")
    await message.answer('\n'.join(lines), reply_markup=_site_kb() or _main_kb())


async def _create_draft_from_photo(message, file_id, hint, user, mode='media', existing_item_id=None, edit_msg_id=None):
    status = await message.answer('Собираю черновик карточки...')
    try:
        buf = io.BytesIO()
        await bot.download(file_id, destination=buf)
        data = buf.getvalue()
        if len(data) > 15 * 1024 * 1024:
            raise ValueError('файл больше 15 МБ')
        caption = core._strip_prompt_prefixes(hint or '')
        result = await core.recognize_image(data, caption)
        if mode == 'media' and result.get('kind') == 'product':
            result['kind'] = 'movie'
            result['buy_links'] = []
            if not result.get('watch_links'):
                result['watch_links'] = core.build_watch_links(result.get('title') or caption)
        elif mode == 'product':
            result['kind'] = 'product'
            result['watch_links'] = []
        shelves = await core.db_list_shelves(user['id'])
        default_shelf_id = int(shelves[0]['id']) if shelves else None
        if existing_item_id:
            await core.db_replace_item_recognition(existing_item_id, user['id'], result)
            item_id = existing_item_id
        else:
            item = dict(result)
            item['chat_id'] = message.chat.id
            item['user_id'] = user['id']
            item['shelf_id'] = default_shelf_id
            item_id = await core.db_create_item(item)
        await core.db_log(user['id'], user['username'], 'draft_recognition', str(result.get('title') or ''), '')
        preview = await _pick_preview(result, fallback_bytes=data)
        cap = _caption_text(result, draft=True)
        kb = _draft_kb(item_id)
        sent_msg_id = await _send_or_edit_card(message, message.chat.id, preview, cap, kb, edit_msg_id=edit_msg_id)
        _set_flow(
            message.chat.id,
            step='review',
            item_id=item_id,
            file_id=file_id,
            mode=mode,
            card_message_id=sent_msg_id,
        )
        try:
            await status.delete()
        except Exception:  # noqa: B902
            pass
    except Exception as e:  # noqa: B902
        log.exception('draft photo failed')
        err = html.escape(str(e)[:200])
        try:
            await status.edit_text(f'Не получилось собрать черновик: {err}')
        except Exception:  # noqa: B902
            await message.answer('Не получилось собрать черновик.', reply_markup=_main_kb())


async def _create_draft_from_url(message, url, hint_title, user):
    status = await message.answer('Загружаю товар по ссылке...')
    try:
        result = await core.recognize_marketplace_url(url, hint_title=hint_title)
        shelves = await core.db_list_shelves(user['id'])
        item = dict(result)
        item['chat_id'] = message.chat.id
        item['user_id'] = user['id']
        item['shelf_id'] = int(shelves[0]['id']) if shelves else None
        item_id = await core.db_create_item(item)
        await core.db_log(user['id'], user['username'], 'draft_market_url', str(result.get('title') or url), '')
        preview = await _pick_preview(result)
        sent_msg_id = await _send_or_edit_card(
            message,
            message.chat.id,
            preview or result['fallback'],
            _caption_text(result, draft=True),
            _draft_kb(item_id),
        )
        _set_flow(
            message.chat.id,
            step='review',
            item_id=item_id,
            file_id=None,
            url=url,
            mode='product',
            card_message_id=sent_msg_id,
        )
        try:
            await status.delete()
        except Exception:  # noqa: B902
            pass
    except Exception as e:  # noqa: B902
        log.exception('draft url failed')
        err = html.escape(str(e)[:200])
        try:
            await status.edit_text(f'Не получилось обработать ссылку: {err}')
        except Exception:  # noqa: B902
            await message.answer('Не получилось обработать ссылку.', reply_markup=_main_kb())


async def _create_draft_from_youtube(message, url, hint_title, user, existing_item_id=None, edit_msg_id=None):
    status = await message.answer('Загружаю видео с YouTube...')
    try:
        result = await core.recognize_youtube_url(url, hint_title=hint_title)
        shelves = await core.db_list_shelves(user['id'])
        default_shelf_id = int(shelves[0]['id']) if shelves else None
        if existing_item_id:
            await core.db_replace_item_recognition(existing_item_id, user['id'], result)
            item_id = existing_item_id
        else:
            item = dict(result)
            item['chat_id'] = message.chat.id
            item['user_id'] = user['id']
            item['shelf_id'] = default_shelf_id
            item_id = await core.db_create_item(item)
        await core.db_log(user['id'], user['username'], 'draft_youtube_url', str(result.get('title') or url), '')
        preview = await _pick_preview(result)
        cap = _caption_text(result, draft=True)
        kb = _draft_kb(item_id)
        sent_msg_id = await _send_or_edit_card(
            message,
            message.chat.id,
            preview or result['fallback'],
            cap,
            kb,
            edit_msg_id=edit_msg_id,
        )
        _set_flow(
            message.chat.id,
            step='review',
            item_id=item_id,
            file_id=None,
            url=url,
            mode='video',
            card_message_id=sent_msg_id,
        )
        try:
            await status.delete()
        except Exception:  # noqa: B902
            pass
    except Exception as e:  # noqa: B902
        log.exception('draft youtube failed')
        err = html.escape(str(e)[:200])
        try:
            await status.edit_text(f'Не получилось обработать ссылку YouTube: {err}')
        except Exception:  # noqa: B902
            await message.answer('Не получилось обработать ссылку YouTube.', reply_markup=_main_kb())


async def _create_draft_from_instagram(message, url, hint_title, user, existing_item_id=None, edit_msg_id=None):
    status = await message.answer('Загружаю ссылку из Instagram...')
    try:
        if hasattr(core, 'recognize_instagram_url'):
            result = await core.recognize_instagram_url(url, hint_title=hint_title)
        else:
            info = _parse_instagram_fallback(url)
            title = (hint_title or '').strip() or info.get('username') or info.get('shortcode') or 'Instagram'
            result = {
                'kind': 'video',
                'title': title,
                'subtitle': f"Instagram · {info.get('kind') or 'post'}",
                'conf': 50,
                'source_url': url,
                'source_label': 'Instagram',
                'watch_links': [{'label': 'Instagram', 'url': url}],
                'overview': f'Ссылка: {url}',
                'fallback': core.make_text_fallback(title, subtitle='Instagram'),
            }
        raw_ov = (result.get('overview') or '').strip()
        is_empty_page = (not result.get('cover')) and (raw_ov.startswith('Ссылка:') or not raw_ov)
        if is_empty_page and core.GEMINI_API_KEY:
            try:
                await status.edit_text('Instagram закрыл страницу — уточняю описание через ИИ...')
            except Exception:  # noqa: B902
                pass
            ai_info = await ai_describe_instagram_url(
                url,
                hint_title=hint_title,
                current_title=result.get('title') or '',
                current_overview=raw_ov,
            )
            if ai_info:
                if ai_info.get('title') and not (hint_title or '').strip():
                    result['title'] = ai_info['title']
                if ai_info.get('overview'):
                    result['overview'] = ai_info['overview']
                result['source_label'] = 'Instagram + ИИ'
                result['facts'] = list(result.get('facts') or []) + [['Описание', 'ИИ']]
                result['fallback'] = core.make_text_fallback(
                    result.get('title') or 'Instagram',
                    subtitle=result.get('subtitle') or 'Instagram',
                )

        shelves = await core.db_list_shelves(user['id'])
        default_shelf_id = int(shelves[0]['id']) if shelves else None
        if existing_item_id:
            await core.db_replace_item_recognition(existing_item_id, user['id'], result)
            item_id = existing_item_id
        else:
            item = dict(result)
            item['chat_id'] = message.chat.id
            item['user_id'] = user['id']
            item['shelf_id'] = default_shelf_id
            item_id = await core.db_create_item(item)
        await core.db_log(user['id'], user['username'], 'draft_instagram_url', str(result.get('title') or url), '')
        preview = await _pick_preview(result)
        cap = _caption_text(result, draft=True)
        kb = _draft_kb(item_id)
        sent_msg_id = await _send_or_edit_card(
            message,
            message.chat.id,
            preview or result['fallback'],
            cap,
            kb,
            edit_msg_id=edit_msg_id,
        )
        _set_flow(
            message.chat.id,
            step='review',
            item_id=item_id,
            file_id=None,
            url=url,
            mode='instagram',
            card_message_id=sent_msg_id,
        )
        try:
            await status.delete()
        except Exception:  # noqa: B902
            pass
    except Exception as e:  # noqa: B902
        log.exception('draft instagram failed')
        err = html.escape(str(e)[:200])
        try:
            await status.edit_text(f'Не получилось обработать ссылку Instagram: {err}')
        except Exception:  # noqa: B902
            await message.answer('Не получилось обработать ссылку Instagram.', reply_markup=_main_kb())


@dp.message(F.photo | F.document)
async def on_media(message: Message):
    user = await core.db_user_by_chat(message.chat.id)
    if not user:
        await message.answer(_link_hint())
        return
    if message.document and not (message.document.mime_type or '').startswith('image/'):
        await message.answer('Нужна картинка-скриншот (jpg/png/webp).')
        return
    file = message.photo[-1] if message.photo else message.document
    if file is None:
        return
    st = _get_flow(message.chat.id)
    mode = st.get('mode', 'media') if st else 'media'
    if mode in ('video', 'instagram'):
        mode = 'media'
    caption = (message.caption or '').strip()
    if caption:
        lock = _chat_lock(message.chat.id)
        if lock.locked():
            await message.answer('Уже разбираю предыдущий скриншот, подожди пару секунд.')
            return
        async with lock:
            await _create_draft_from_photo(message, file.file_id, caption, user, mode=mode)
        return
    _set_flow(
        message.chat.id,
        step='wait_hint',
        item_id=None,
        file_id=file.file_id,
        mode=mode,
        card_message_id=None,
    )
    await message.answer(
        'Скриншот подгрузил. Напиши короткий комментарий (например: <code>Болтун</code>) '
        'или отправь <code>-</code>, чтобы определить без подсказки.',
        reply_markup=_cancel_kb(),
    )


@dp.message(F.text)
async def on_text(message: Message):
    user = await core.db_user_by_chat(message.chat.id)
    if not user:
        await message.answer(_link_hint())
        return
    text = (message.text or '').strip()
    if text == BTN_CANCEL:
        FLOW.pop(message.chat.id, None)
        await message.answer('Отменено.', reply_markup=_main_kb())
        return
    if text == BTN_MEDIA:
        _set_flow(message.chat.id, step='idle', mode='media')
        await message.answer('Режим: <b>Фильм / Сериал</b>. Пришли скриншот.', reply_markup=_main_kb())
        return
    if text == BTN_SHOP:
        _set_flow(message.chat.id, step='wait_url', mode='product')
        await message.answer('Режим: <b>Товар по ссылке</b>. Кинь ссылку на Ozon, WB или Я.Маркет.', reply_markup=_main_kb())
        return
    if text == BTN_YT:
        _set_flow(message.chat.id, step='wait_yt_url', mode='video')
        await message.answer('Режим: <b>YouTube</b>. Кинь ссылку на видео или Shorts.', reply_markup=_main_kb())
        return
    if text == BTN_IG:
        _set_flow(message.chat.id, step='wait_ig_url', mode='instagram')
        await message.answer('Режим: <b>Instagram</b>. Кинь ссылку на пост, Reels, Stories или профиль.', reply_markup=_main_kb())
        return
    if text.startswith('/'):
        await message.answer('Используй кнопки внизу или /start, /cancel.', reply_markup=_main_kb())
        return

    st = _get_flow(message.chat.id)
    url = _extract_url(text)

    if url and core.is_youtube_url(url):
        hint_title = ' '.join(text.replace(url, '').split())[:140]
        if hint_title:
            await _create_draft_from_youtube(message, url, hint_title, user)
        else:
            _set_flow(message.chat.id, step='wait_yt_caption', url=url, mode='video')
            await message.answer(
                'Ссылка на YouTube принята. Напиши подпись/название для полки '
                '(например: <code>Рецепт пасты</code>) '
                'или отправь <code>-</code>, чтобы взять название с видео.',
                reply_markup=_cancel_kb(),
            )
        return

    if url and _is_instagram_url(url):
        hint_title = ' '.join(text.replace(url, '').split())[:140]
        if hint_title:
            await _create_draft_from_instagram(message, url, hint_title, user)
        else:
            _set_flow(message.chat.id, step='wait_ig_caption', url=url, mode='instagram')
            await message.answer(
                'Ссылка из Instagram принята. Напиши подпись/название для полки '
                'или отправь <code>-</code>, чтобы взять данные со страницы.',
                reply_markup=_cancel_kb(),
            )
        return

    if st and st.get('step') == 'wait_ig_url' and url:
        hint_title = ' '.join(text.replace(url, '').split())[:140]
        await _create_draft_from_instagram(message, url, hint_title, user)
        return

    if url and core.is_marketplace_url(url):
        hint_title = ' '.join(text.replace(url, '').split())[:140]
        await _create_draft_from_url(message, url, hint_title, user)
        return

    if st and st.get('step') == 'wait_yt_caption' and st.get('url'):
        hint = '' if text == '-' else text
        await _create_draft_from_youtube(message, st['url'], hint, user)
        return
    if st and st.get('step') == 'wait_ig_caption' and st.get('url'):
        hint = '' if text == '-' else text
        await _create_draft_from_instagram(message, st['url'], hint, user)
        return
    if st and st.get('step') == 'wait_hint' and st.get('file_id'):
        hint = '' if text == '-' else text
        await _create_draft_from_photo(message, st['file_id'], hint, user, mode=st.get('mode', 'media'))
        return
    if st and st.get('step') == 'wait_edit' and st.get('item_id'):
        row = await core.db_get(st['item_id'])
        if not row or row['user_id'] != user['id']:
            FLOW.pop(message.chat.id, None)
            await message.answer('Черновик не найден.', reply_markup=_main_kb())
            return
        src_url = row['source_url'] or ''
        if row['kind'] == 'video' and _is_instagram_url(src_url):
            await _create_draft_from_instagram(
                message,
                src_url,
                text,
                user,
                existing_item_id=row['id'],
                edit_msg_id=st.get('card_message_id'),
            )
            await message.answer('Правки применил:', reply_markup=_main_kb())
            return
        if row['kind'] == 'video' and src_url:
            await _create_draft_from_youtube(
                message,
                src_url,
                text,
                user,
                existing_item_id=row['id'],
                edit_msg_id=st.get('card_message_id'),
            )
            await message.answer('Правки применил:', reply_markup=_main_kb())
            return
        raw_shot = row['shot'] or row['fallback']
        if raw_shot:
            status = await message.answer('Пересобираю черновик с учётом правки...')
            hint = core._strip_prompt_prefixes(text)
            result = await core.recognize_image(bytes(raw_shot), hint)
            if st.get('mode') == 'media' and result.get('kind') == 'product':
                result['kind'] = 'movie'
                result['buy_links'] = []
                if not result.get('watch_links'):
                    result['watch_links'] = core.build_watch_links(result.get('title') or hint)
            await core.db_replace_item_recognition(row['id'], user['id'], result)
            preview = await _pick_preview(result, fallback_bytes=bytes(raw_shot))
            cap = _caption_text(result, draft=True)
            kb = _draft_kb(row['id'])
            card_id = await _send_or_edit_card(
                message,
                message.chat.id,
                preview,
                cap,
                kb,
                edit_msg_id=st.get('card_message_id'),
            )
            _set_flow(
                message.chat.id,
                step='review',
                item_id=row['id'],
                mode=st.get('mode', 'media'),
                card_message_id=card_id,
            )
            try:
                await status.delete()
            except Exception:  # noqa: B902
                pass
            await message.answer('Правки применил:', reply_markup=_main_kb())
            return
    await message.answer(
        'Выбери режим внизу или пришли скриншот / ссылку на товар, YouTube или Instagram.',
        reply_markup=_main_kb(),
    )


@dp.callback_query(F.data.startswith('approve:'))
async def cb_approve(cq: CallbackQuery):
    chat_id = cq.message.chat.id if cq.message else (cq.from_user.id if cq.from_user else 0)
    user = await core.db_user_by_chat(chat_id)
    if not user:
        await cq.answer('Аккаунт не привязан', show_alert=True)
        return
    try:
        item_id = int(cq.data.split(':')[1])
        row = await core.db_get(item_id)
        if not row or row['user_id'] != user['id']:
            await cq.answer('Карточка не найдена', show_alert=True)
            return
        shelves = await core.db_list_shelves(user['id'])
        if not shelves:
            await cq.answer('Сначала создайте полку на сайте', show_alert=True)
            return
        cap = _caption_text(row, draft=False)
        kb = _shelf_kb(item_id, shelves)
        edited = False
        if cq.message and hasattr(cq.message, 'edit_caption'):
            try:
                await cq.message.edit_caption(caption=cap, reply_markup=kb)
                edited = True
            except Exception as e:  # noqa: B902
                log.warning('approve edit_caption fallback item=%s: %s', item_id, e)
        if not edited and cq.message:
            await cq.message.reply(cap, reply_markup=kb)
        await cq.answer('Выбери полку')
    except Exception as e:  # noqa: B902
        log.exception('approve failed item=%s user=%s', cq.data, user['id'])
        await cq.answer(f'Ошибка: {_short_err(e)}', show_alert=True)


@dp.callback_query(F.data.startswith('edit:'))
async def cb_edit(cq: CallbackQuery):
    chat_id = cq.message.chat.id if cq.message else (cq.from_user.id if cq.from_user else 0)
    user = await core.db_user_by_chat(chat_id)
    if not user:
        await cq.answer('Аккаунт не привязан', show_alert=True)
        return
    try:
        item_id = int(cq.data.split(':')[1])
        row = await core.db_get(item_id)
        if not row or row['user_id'] != user['id']:
            await cq.answer('Карточка не найдена', show_alert=True)
            return
        st = _get_flow(chat_id) or {}
        _set_flow(
            chat_id,
            step='wait_edit',
            item_id=item_id,
            mode=st.get('mode', 'media'),
            card_message_id=cq.message.message_id if cq.message else None,
        )
        await cq.answer('Напиши правку следующим сообщением')
        if cq.message:
            prompt = (
                'Напиши новое название или подпись для ссылки (описание уточнится).'
                if row['kind'] == 'video'
                else 'Напиши название, тип или комментарий для пересборки (например: <code>сериал Болтун</code>).'
            )
            await cq.message.reply(prompt, reply_markup=_cancel_kb())
    except Exception as e:  # noqa: B902
        log.exception('edit callback failed')
        await cq.answer(f'Ошибка: {_short_err(e)}', show_alert=True)


@dp.callback_query(F.data.startswith('setkind:'))
async def cb_setkind(cq: CallbackQuery):
    chat_id = cq.message.chat.id if cq.message else (cq.from_user.id if cq.from_user else 0)
    user = await core.db_user_by_chat(chat_id)
    if not user:
        await cq.answer('Аккаунт не привязан', show_alert=True)
        return
    try:
        _, sid, kind = cq.data.split(':')
        item_id = int(sid)
        if kind not in KIND_LABEL:
            await cq.answer('Неверный тип', show_alert=True)
            return
        row = await core.db_get(item_id)
        if not row or row['user_id'] != user['id']:
            await cq.answer('Карточка не найдена', show_alert=True)
            return
        await core.db_update_item(item_id, user['id'], None, None, None, None, None, kind)
        updated = await core.db_get(item_id)
        cap = _caption_text(updated, draft=True)
        if cq.message and hasattr(cq.message, 'edit_caption'):
            try:
                await cq.message.edit_caption(caption=cap, reply_markup=_draft_kb(item_id))
            except Exception:  # noqa: B902
                pass
        await cq.answer(f'Тип: {KIND_LABEL[kind]}')
    except Exception as e:  # noqa: B902
        log.exception('setkind failed')
        await cq.answer(f'Ошибка: {_short_err(e)}', show_alert=True)


@dp.callback_query(F.data.startswith('confirm:'))
async def cb_confirm(cq: CallbackQuery):
    chat_id = cq.message.chat.id if cq.message else (cq.from_user.id if cq.from_user else 0)
    user = await core.db_user_by_chat(chat_id)
    if not user:
        await cq.answer('Аккаунт не привязан', show_alert=True)
        return
    try:
        _, sid, shelf_ids = cq.data.split(':')
        item_id = int(sid)
        shelf_id = int(shelf_ids)
        row = await core.db_activate(item_id, shelf_id, user['id'])
        if not row:
            await cq.answer('Полка не найдена', show_alert=True)
            return
        FLOW.pop(chat_id, None)
        label = row['shelf_name']
        cap = (getattr(cq.message, 'caption', None) or getattr(cq.message, 'text', None) or '') if cq.message else ''
        add = f'\n\nНа полке «{label}»'
        if add.strip() not in cap:
            cap = _safe_caption([cap, add], limit=1024)
        if cq.message and hasattr(cq.message, 'edit_caption') and getattr(cq.message, 'caption', None) is not None:
            try:
                await cq.message.edit_caption(caption=cap, reply_markup=_site_kb() or EMPTY_KB)
            except Exception:  # noqa: B902
                await cq.message.reply(f'На полке «{label}»', reply_markup=_site_kb() or EMPTY_KB)
        elif cq.message:
            await cq.message.edit_text(f'На полке «{label}»', reply_markup=_site_kb() or EMPTY_KB)
        await core.db_log(user['id'], user['username'], 'item_added', f"{row['title'] or ''} -> {label}", '')
        await cq.answer(f'Добавлено на полку «{label}»')
        if chat_id:
            await _restore_main_kb(chat_id, text=f'На полке «{label}». Выбери режим внизу.')
    except Exception as e:  # noqa: B902
        log.exception('confirm failed')
        await cq.answer(f'Ошибка: {_short_err(e)}', show_alert=True)


@dp.callback_query(F.data.startswith('delete:'))
async def cb_delete(cq: CallbackQuery):
    chat_id = cq.message.chat.id if cq.message else (cq.from_user.id if cq.from_user else 0)
    user = await core.db_user_by_chat(chat_id)
    if not user:
        await cq.answer('Аккаунт не привязан', show_alert=True)
        return
    try:
        item_id = int(cq.data.split(':')[1])
        row = await core.db_get(item_id)
        if not row or row['user_id'] != user['id']:
            await cq.answer('Карточка не найдена', show_alert=True)
            return
        await core.db_delete(item_id, user['id'])
        FLOW.pop(chat_id, None)
        await core.db_log(user['id'], user['username'], 'item_deleted', str(row['title'] or ''), '')
        if cq.message:
            try:
                base = getattr(cq.message, 'caption', None) or ''
                cap = _safe_caption([base, 'Отменено'], limit=1024)
                await cq.message.edit_caption(caption=cap, reply_markup=EMPTY_KB)
            except Exception:  # noqa: B902
                try:
                    await cq.message.delete()
                except Exception:  # noqa: B902
                    pass
        await cq.answer('Отменено')
        if chat_id:
            await _restore_main_kb(chat_id, text='Черновик отменён. Выбери режим внизу.')
    except Exception as e:  # noqa: B902
        log.exception('delete failed')
        await cq.answer(f'Ошибка: {_short_err(e)}', show_alert=True)


async def start_polling():
    try:
        await bot.delete_webhook(drop_pending_updates=False)
        me = await bot.get_me()
        if me.username:
            core.BOT_USERNAME = me.username
        log.info('Бот @%s на связи', core.BOT_USERNAME)
    except Exception as e:  # noqa: B902
        log.warning('Инициализация бота: %s', e)
    await dp.start_polling(bot, handle_signals=False)
