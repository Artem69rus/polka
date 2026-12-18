# -*- coding: utf-8 -*-
"""
Telegram-бот «Полка» (aiogram 3, long polling).

Каждый Telegram-чат привязывается к аккаунту сайта (код из «Подключить Telegram»).
Сценарий: сначала описание (текстом или подписью), потом карточка —
либо сразу ссылка на маркетплейс → карточка товара и выбор полки.
"""
import html
import io
import logging

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

import app as core

log = logging.getLogger('polka.bot')

bot = Bot(token=core.BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

KIND_LABEL = {'movie': 'Фильм', 'series': 'Сериал', 'game': 'Игра', 'product': 'Товар'}
EMPTY_KB = InlineKeyboardMarkup(inline_keyboard=[])

# что ждём от пользователя: {'type': 'photo', 'file_id': ...} или {'type': 'desc', 'text': ...}
PENDING = {}


def _link_hint():
    if core.SITE_URL:
        return (
            'Аккаунт не привязан. Откройте %s, войдите и нажмите «Подключить Telegram».'
            % core.SITE_URL
        )
    return 'Аккаунт не привязан. Войдите на сайт и нажмите «Подключить Telegram».'


def _kind_label(kind):
    return KIND_LABEL.get(kind, 'Вещь')


def _caption_text(item):
    lines = ['<b>%s</b>' % html.escape(str(item.get('title') or 'Без названия'))]
    if item.get('subtitle'):
        lines.append(html.escape(str(item['subtitle'])))
    lines.append('%s · совпадение %d%%' % (_kind_label(item.get('kind')), int(item.get('conf') or 0)))
    if item.get('price'):
        lines.append('Цена: %s' % html.escape(str(item['price'])))
    if item.get('source_label'):
        lines.append('Обложка: %s' % html.escape(str(item['source_label'])))
    buy_links = item.get('buy_links') or []
    if item.get('kind') in ('game', 'product') and buy_links:
        shop_parts = []
        for lk in buy_links[:3]:
            if lk.get('url'):
                shop_parts.append('<a href="%s">%s</a>' % (
                    html.escape(str(lk['url'])),
                    html.escape(str(lk.get('label') or 'Магазин')),
                ))
        if shop_parts:
            lines.append('Купить: ' + ' · '.join(shop_parts))
    lines.append('Куда положить?')
    return '\n'.join(lines)[:1024]


def _site_kb():
    if core.SITE_URL:
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text='Открыть мои полки ↗', url=core.SITE_URL)]
        ])
    return None


def _shelf_kb(item_id, shelves):
    rows = []
    cur = []
    for s in shelves[:8]:
        cur.append(InlineKeyboardButton(
            text='📌 ' + str(s['name'])[:28],
            callback_data='confirm:%d:%d' % (item_id, int(s['id'])),
        ))
        if len(cur) == 2:
            rows.append(cur)
            cur = []
    if cur:
        rows.append(cur)
    rows.append([InlineKeyboardButton(text='✖️ Удалить', callback_data='delete:%d' % item_id)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@dp.message(Command('start', 'help'))
async def cmd_start(message: Message):
    parts = (message.text or '').split(maxsplit=1)
    payload = parts[1].strip() if len(parts) > 1 else ''
    if payload:
        user = await core.db_link_user_by_code(payload, message.chat.id)
        if user:
            await message.answer(
                '✅ Telegram привязан к аккаунту «%s». Теперь присылай скриншоты или ссылки на товары.'
                % html.escape(user['username']),
                reply_markup=_site_kb(),
            )
            await core.db_log(user['id'], user['username'], 'bot_linked', '', '')
            return
        await message.answer('Код не найден или устарел. Откройте сайт и нажмите «Подключить Telegram» ещё раз.')
        return

    PENDING.pop(message.chat.id, None)
    user = await core.db_user_by_chat(message.chat.id)
    if not user:
        await message.answer(_link_hint())
        return
    text = (
        '📚 <b>Полка</b>\n\n'
        'Пришли скриншот — кадр из фильма, обложку сериала, игру или товар.\n'
        'Или кинь ссылку на Ozon, Wildberries или Яндекс Маркет — сразу создам карточку товара.\n\n'
        'Потом выбери полку кнопкой под карточкой.'
    )
    await message.answer(text, reply_markup=_site_kb())


@dp.message(Command('cancel'))
async def cmd_cancel(message: Message):
    user = await core.db_user_by_chat(message.chat.id)
    if not user:
        await message.answer(_link_hint())
        return
    PENDING.pop(message.chat.id, None)
    await message.answer('Отменил ожидание. Пришли скриншот, описание или ссылку на товар.')


async def _process_media(message, file_id, caption, user):
    status = await message.answer('Смотрю скриншот…')
    try:
        buf = io.BytesIO()
        await bot.download(file_id, destination=buf)
        data = buf.getvalue()
        if len(data) > 15 * 1024 * 1024:
            raise ValueError('файл больше 15 МБ')

        result = await core.recognize_image(data, caption)
        shelves = await core.db_list_shelves(user['id'])
        item = dict(result)
        item['chat_id'] = message.chat.id
        item['user_id'] = user['id']
        item['shelf_id'] = int(shelves[0]['id']) if shelves else None
        item_id = await core.db_create_item(item)
        await core.db_log(user['id'], user['username'], 'recognition', str(result.get('title') or ''))

        preview = await core.get_poster_bytes(result)
        await message.answer_photo(
            BufferedInputFile(preview or result['fallback'], filename='cover.jpg'),
            caption=_caption_text(result),
            reply_markup=_shelf_kb(item_id, shelves),
        )
        try:
            await status.delete()
        except Exception:  # noqa: B902
            pass
    except Exception as e:  # noqa: B902
        log.exception('Не удалось обработать скриншот')
        try:
            await status.edit_text('Не получилось обработать скриншот: %s\nПопробуйте ещё раз.' % html.escape(str(e)[:200]))
        except Exception:  # noqa: B902
            await message.answer('Не получилось обработать скриншот. Попробуйте ещё раз.')


async def _process_market_url(message, url, user):
    status = await message.answer('Собираю карточку товара по ссылке…')
    try:
        result = await core.recognize_marketplace_url(url)
        shelves = await core.db_list_shelves(user['id'])
        item = dict(result)
        item['chat_id'] = message.chat.id
        item['user_id'] = user['id']
        item['shelf_id'] = int(shelves[0]['id']) if shelves else None
        item_id = await core.db_create_item(item)
        await core.db_log(user['id'], user['username'], 'market_url', str(result.get('title') or url))

        preview = await core.get_poster_bytes(result)
        await message.answer_photo(
            BufferedInputFile(preview or result['fallback'], filename='cover.jpg'),
            caption=_caption_text(result),
            reply_markup=_shelf_kb(item_id, shelves),
        )
        try:
            await status.delete()
        except Exception:  # noqa: B902
            pass
    except Exception as e:  # noqa: B902
        log.exception('Не удалось обработать ссылку маркетплейса')
        try:
            await status.edit_text('Не получилось обработать ссылку: %s' % html.escape(str(e)[:200]))
        except Exception:  # noqa: B902
            await message.answer('Не получилось обработать ссылку.')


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

    caption = (message.caption or '').strip()
    if caption:
        PENDING.pop(message.chat.id, None)
        await _process_media(message, file.file_id, caption, user)
        return

    state = PENDING.get(message.chat.id)
    if state and state.get('type') == 'desc':
        PENDING.pop(message.chat.id, None)
        await _process_media(message, file.file_id, state['text'], user)
        return

    PENDING[message.chat.id] = {'type': 'photo', 'file_id': file.file_id}
    await message.answer(
        'Опиши, что на скриншоте и что с ним сделать: например «кошелёк, купить» или «это фильм Дюна».\n'
        'Пришли описание одним сообщением. Передумал — /cancel.'
    )


@dp.message(F.text)
async def on_text(message: Message):
    user = await core.db_user_by_chat(message.chat.id)
    if not user:
        await message.answer(_link_hint())
        return
    text = (message.text or '').strip()
    if text.startswith('/'):
        await message.answer('Команды: /start — начать заново, /cancel — отменить ожидание.')
        return

    url = core.extract_first_url(text)
    if url and core.is_marketplace_url(url):
        PENDING.pop(message.chat.id, None)
        await _process_market_url(message, url, user)
        return

    state = PENDING.get(message.chat.id)
    if state and state.get('type') == 'photo':
        PENDING.pop(message.chat.id, None)
        await _process_media(message, state['file_id'], text, user)
        return
    PENDING[message.chat.id] = {'type': 'desc', 'text': text}
    await message.answer('Описание принял. Теперь пришли скриншот. Передумал — /cancel.')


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
            await cq.answer('Полка не найдена')
            return
        label = row['shelf_name']
        cap = (getattr(cq.message, 'caption', None) or '') if cq.message else ''
        add = '\n\n✓ На полке «%s»' % label
        if add.strip() not in cap:
            cap = (cap + add)[:1024]
        kb = InlineKeyboardMarkup(inline_keyboard=[])
        if core.SITE_URL:
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text='Открыть полки ↗', url=core.SITE_URL)]
            ])
        if cq.message and hasattr(cq.message, 'edit_caption'):
            await cq.message.edit_caption(caption=cap, reply_markup=kb)
        await core.db_log(user['id'], user['username'], 'item_added',
                          '%s → %s' % (row['title'] or '', label), '')
        await cq.answer('Добавлено на полку «%s»' % label)
    except Exception:  # noqa: B902
        log.exception('confirm failed')
        await cq.answer('Ошибка, попробуйте ещё раз', show_alert=True)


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
            await cq.answer('Карточка не найдена')
            return
        await core.db_delete(item_id, user['id'])
        await core.db_log(user['id'], user['username'], 'item_deleted', str(row['title'] or ''), '')
        if cq.message:
            try:
                cap = ((getattr(cq.message, 'caption', None) or '') + '\n\n✖️ Удалено')[:1024]
                await cq.message.edit_caption(caption=cap, reply_markup=EMPTY_KB)
            except Exception:  # noqa: B902
                try:
                    await cq.message.delete()
                except Exception:  # noqa: B902
                    pass
        await cq.answer('Удалено')
    except Exception:  # noqa: B902
        log.exception('delete failed')
        await cq.answer('Ошибка', show_alert=True)


@dp.message()
async def on_other(message: Message):
    user = await core.db_user_by_chat(message.chat.id)
    if not user:
        await message.answer(_link_hint())
        return
    await message.answer('Я понимаю скриншоты-картинки и ссылки на маркетплейсы. Пришли фото или ссылку.')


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
