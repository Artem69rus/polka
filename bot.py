# -*- coding: utf-8 -*-
"""
Telegram-бот «Полка» (aiogram 3, long polling).

Сценарий: сначала описание (текстом или подписью), потом карточка.
Запускается из app.py в том же процессе/контейнере, что и сайт.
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

KIND_LABEL = {'movie': 'Фильм', 'series': 'Сериал', 'product': 'Товар'}
EMPTY_KB = InlineKeyboardMarkup(inline_keyboard=[])

# что ждём от пользователя: {'type': 'photo', 'file_id': ...} или {'type': 'desc', 'text': ...}
PENDING = {}


def _owner_ok(chat_id):
    return bool(core.OWNER_CHAT_ID) and str(chat_id) == str(core.OWNER_CHAT_ID)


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
    lines.append('Куда положить?')
    return '\n'.join(lines)[:1024]


async def _deny(message):
    text = (
        '🔒 Это приватный бот.\n'
        'Ваш chat_id: <code>%s</code>\n'
        'Владелец должен указать его в переменной OWNER_CHAT_ID на хостинге.'
    ) % message.chat.id
    await message.answer(text, reply_markup=None)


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
    if not _owner_ok(message.chat.id):
        await _deny(message)
        return
    PENDING.pop(message.chat.id, None)
    text = (
        '📚 <b>Полка</b>\n\n'
        'Пришли скриншот — кадр из фильма, обложку сериала или товар.\n'
        'Потом напиши, что это: «это фильм Дюна» или «кошелёк, купить» — так я не перепутаю.\n\n'
        'Я найду оригинальную обложку, а если не найду — аккуратно обрежу скриншот и поставлю его.\n'
        'Потом выбери полку кнопкой под карточкой.'
    )
    await message.answer(text, reply_markup=_site_kb())


@dp.message(Command('cancel'))
async def cmd_cancel(message: Message):
    if not _owner_ok(message.chat.id):
        await _deny(message)
        return
    PENDING.pop(message.chat.id, None)
    await message.answer('Отменил ожидание. Пришли скриншот и описание.')


async def _process_media(message, file_id, caption):
    status = await message.answer('Смотрю скриншот…')
    try:
        buf = io.BytesIO()
        await bot.download(file_id, destination=buf)
        data = buf.getvalue()
        if len(data) > 15 * 1024 * 1024:
            raise ValueError('файл больше 15 МБ')

        result = await core.recognize_image(data, caption)
        shelves = await core.db_list_shelves()
        item = dict(result)
        item['chat_id'] = message.chat.id
        item['shelf_id'] = int(shelves[0]['id']) if shelves else None
        item_id = await core.db_create_item(item)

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


@dp.message(F.photo | F.document)
async def on_media(message: Message):
    if not _owner_ok(message.chat.id):
        await _deny(message)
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
        await _process_media(message, file.file_id, caption)
        return

    state = PENDING.get(message.chat.id)
    if state and state.get('type') == 'desc':
        PENDING.pop(message.chat.id, None)
        await _process_media(message, file.file_id, state['text'])
        return

    PENDING[message.chat.id] = {'type': 'photo', 'file_id': file.file_id}
    await message.answer(
        'Опиши, что на скриншоте и что с ним сделать: например «кошелёк, купить» или «это фильм Дюна».\n'
        'Пришли описание одним сообщением. Передумал — /cancel.'
    )


@dp.message(F.text)
async def on_text(message: Message):
    if not _owner_ok(message.chat.id):
        await _deny(message)
        return
    text = (message.text or '').strip()
    if text.startswith('/'):
        await message.answer('Команды: /start — начать заново, /cancel — отменить ожидание.')
        return
    state = PENDING.get(message.chat.id)
    if state and state.get('type') == 'photo':
        PENDING.pop(message.chat.id, None)
        await _process_media(message, state['file_id'], text)
        return
    PENDING[message.chat.id] = {'type': 'desc', 'text': text}
    await message.answer('Описание принял. Теперь пришли скриншот. Передумал — /cancel.')


@dp.callback_query(F.data.startswith('confirm:'))
async def cb_confirm(cq: CallbackQuery):
    chat_id = cq.message.chat.id if cq.message else (cq.from_user.id if cq.from_user else 0)
    if not _owner_ok(chat_id):
        await cq.answer('Нет доступа', show_alert=True)
        return
    try:
        _, sid, shelf_ids = cq.data.split(':')
        item_id = int(sid)
        shelf_id = int(shelf_ids)
        row = await core.db_activate(item_id, shelf_id)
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
        await cq.answer('Добавлено на полку «%s»' % label)
    except Exception:  # noqa: B902
        log.exception('confirm failed')
        await cq.answer('Ошибка, попробуйте ещё раз', show_alert=True)


@dp.callback_query(F.data.startswith('delete:'))
async def cb_delete(cq: CallbackQuery):
    chat_id = cq.message.chat.id if cq.message else (cq.from_user.id if cq.from_user else 0)
    if not _owner_ok(chat_id):
        await cq.answer('Нет доступа', show_alert=True)
        return
    try:
        item_id = int(cq.data.split(':')[1])
        await core.db_delete(item_id)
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
    if not _owner_ok(message.chat.id):
        await _deny(message)
        return
    await message.answer('Я понимаю скриншоты-картинки. Пришли фото, затем описание текстом.')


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
