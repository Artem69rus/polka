# -*- coding: utf-8 -*-
"""
Telegram-бот «Полка» (aiogram 3, long polling).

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


def _owner_ok(chat_id):
    return bool(core.OWNER_CHAT_ID) and str(chat_id) == str(core.OWNER_CHAT_ID)


def _kind_label(kind):
    return KIND_LABEL.get(kind, 'Вещь')


def _caption_text(item):
    lines = ['<b>%s</b>' % html.escape(str(item.get('title') or 'Без названия'))]
    if item.get('subtitle'):
        lines.append(html.escape(str(item['subtitle'])))
    lines.append('%s · совпадение %d%%' % (_kind_label(item.get('kind')), int(item.get('conf') or 0)))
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


@dp.message(Command('start', 'help'))
async def cmd_start(message: Message):
    if not _owner_ok(message.chat.id):
        await _deny(message)
        return
    text = (
        '📚 <b>Полка</b>\n\n'
        'Пришли скриншот — кадр из фильма, обложку сериала или товар.\n'
        'В подписи к фото можно уточнить: «это фильм Дюна» или «кроссовки, купить».\n\n'
        'Я найду оригинальную обложку, а если не найду — аккуратно обрежу скриншот и поставлю его.\n'
        'Потом выбери полку кнопкой под карточкой.'
    )
    await message.answer(text, reply_markup=_site_kb())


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

    status = await message.answer('Смотрю скриншот…')
    try:
        buf = io.BytesIO()
        await bot.download(file, destination=buf)
        data = buf.getvalue()
        if len(data) > 15 * 1024 * 1024:
            raise ValueError('файл больше 15 МБ')

        result = await core.recognize_image(data, message.caption or '')
        item = dict(result)
        item['chat_id'] = message.chat.id
        item_id = await core.db_create_item(item)

        preview = await core.get_poster_bytes(result)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text='✅ Посмотреть', callback_data='confirm:%d:watch' % item_id),
             InlineKeyboardButton(text='🛒 Купить', callback_data='confirm:%d:buy' % item_id)],
            [InlineKeyboardButton(text='✖️ Удалить', callback_data='delete:%d' % item_id)],
        ])
        await message.answer_photo(
            BufferedInputFile(preview or result['fallback'], filename='cover.jpg'),
            caption=_caption_text(result),
            reply_markup=kb,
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


@dp.callback_query(F.data.startswith('confirm:'))
async def cb_confirm(cq: CallbackQuery):
    chat_id = cq.message.chat.id if cq.message else (cq.from_user.id if cq.from_user else 0)
    if not _owner_ok(chat_id):
        await cq.answer('Нет доступа', show_alert=True)
        return
    try:
        _, sid, shelf = cq.data.split(':')
        item_id = int(sid)
        if shelf not in ('watch', 'buy'):
            raise ValueError('shelf')
        row = await core.db_activate(item_id, shelf)
        if not row:
            await cq.answer('Карточка уже удалена')
            return
        label = 'Посмотреть' if shelf == 'watch' else 'Купить'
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


@dp.message(F.text)
async def on_text(message: Message):
    if not _owner_ok(message.chat.id):
        await _deny(message)
        return
    await message.answer('Пришли скриншот картинкой — можно с подписью, что это и на какую полку.')


@dp.message()
async def on_other(message: Message):
    if not _owner_ok(message.chat.id):
        await _deny(message)
        return
    await message.answer('Я понимаю скриншоты-картинки. Пришли фото с подписью.')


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
