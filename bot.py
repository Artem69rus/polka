# -*- coding: utf-8 -*-
"""
Telegram-бот «Полка» (aiogram 3, long polling).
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

PENDING = {}


def _link_hint():
    if core.SITE_URL:
        return f'Аккаунт не привязан. Откройте {core.SITE_URL}, войдите и нажмите «Подключить Telegram».'
    return 'Аккаунт не привязан. Войдите на сайт и нажмите «Подключить Telegram».'


def _kind_label(kind):
    return KIND_LABEL.get(kind, 'Вещь')


def _caption_text(item):
    title = html.escape(str(item.get('title') or 'Без названия'))
    lines = [f'<b>{title}</b>']
    if item.get('subtitle'):
        lines.append(html.escape(str(item['subtitle'])))
    lines.append(f"{_kind_label(item.get('kind'))} · совпадение {int(item.get('conf') or 0)}%")
    if item.get('price'):
        lines.append(f"Цена: {html.escape(str(item['price']))}")
    if item.get('source_label'):
        lines.append(f"Обложка: {html.escape(str(item['source_label']))}")
    buy_links = item.get('buy_links') or []
    kind = item.get('kind')
    if kind == 'game' and buy_links:
        first = buy_links[0]
        if first.get('url'):
            lbl = html.escape(str(first.get('label') or 'Ссылка'))
            url = html.escape(str(first['url']))
            lines.append(f'Купить: <a href="{url}">{lbl}</a>')
    elif kind == 'product':
        buy_url = (buy_links[0].get('url') if buy_links else '') or item.get('source_url') or ''
        lbl = html.escape(str((buy_links[0].get('label') if buy_links else '') or item.get('source_label') or 'Ozon'))
        if buy_url:
            lines.append(f'Купить: <a href="{html.escape(str(buy_url))}">{lbl}</a>')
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
            callback_data=f"confirm:{item_id}:{int(s['id'])}",
        ))
        if len(cur) == 2:
            rows.append(cur)
            cur = []
    if cur:
        rows.append(cur)
    rows.append([InlineKeyboardButton(text='✖️ Удалить', callback_data=f'delete:{item_id}')])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _pick_preview(result):
    if result.get('source_label') == 'ваш скриншот':
        return result.get('shot') or result.get('fallback')
    preview = await core.get_poster_bytes(result)
    return preview or result.get('shot') or result.get('fallback')


@dp.message(Command('start', 'help'))
async def cmd_start(message: Message):
    parts = (message.text or '').split(maxsplit=1)
    payload = parts[1].strip() if len(parts) > 1 else ''
    if payload:
        user = await core.db_link_user_by_code(payload, message.chat.id)
        if user:
            uname = html.escape(user['username'])
            await message.answer(
                f'✅ Telegram привязан к аккаунту «{uname}». Теперь присылай скриншоты или ссылки на товары.',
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

        preview = await _pick_preview(result)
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
        err = html.escape(str(e)[:200])
        try:
            await status.edit_text(f'Не получилось обработать скриншот: {err}\nПопробуйте ещё раз.')
        except Exception:  # noqa: B902
            await message.answer('Не получилось обработать скриншот. Попробуйте ещё раз.')


async def _process_market_url(message, url, user, hint_title=''):
    status = await message.answer('Собираю карточку товара по ссылке…')
    try:
        result = await core.recognize_marketplace_url(url, hint_title=hint_title)
        shelves = await core.db_list_shelves(user['id'])
        item = dict(result)
        item['chat_id'] = message.chat.id
        item['user_id'] = user['id']
        item['shelf_id'] = int(shelves[0]['id']) if shelves else None
        item_id = await core.db_create_item(item)
        await core.db_log(user['id'], user['username'], 'market_url', str(result.get('title') or url))

        preview = await _pick_preview(result)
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
        err = html.escape(str(e)[:200])
        try:
            await status.edit_text(f'Не получилось обработать ссылку: {err}')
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
        hint_title = text.replace(url, '').strip(' \n\r\t-—|')
        hint_title = ' '.join(hint_title.split())[:140]
        await _process_market_url(message, url, user, hint_title=hint_title)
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
        add = f'\n\n✓ На полке «{label}»'
        if add.strip() not in cap:
            cap = (cap + add)[:1024]
        kb = InlineKeyboardMarkup(inline_keyboard=[])
        if core.SITE_URL:
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text='Открыть полки ↗', url=core.SITE_URL)]
            ])
        if cq.message and hasattr(cq.message, 'edit_caption'):
            await cq.message.edit_caption(caption=cap, reply_markup=kb)
        await core.db_log(user['id'], user['username'], 'item_added', f"{row['title'] or ''} → {label}", '')
        await cq.answer(f'Добавлено на полку «{label}»')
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
