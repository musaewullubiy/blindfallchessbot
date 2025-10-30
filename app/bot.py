import asyncio
import logging
import os
import re
import tempfile
from datetime import datetime
from io import BytesIO

import chess
import chess.pgn
import chess.svg
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, Filter
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    FSInputFile,
)

from .db import Base, SessionLocal, engine
from .models import Match, Move, Rating, Stats, User
from .logic import (
    RU_PIECE_NAME,
    keyboard_8x8_colored,
    piece_random_and_moves,
    random_square,
    san_or_uci_to_move,
    square_color,
    yesno_color_kb,
)

# ----------------- LOGGING -----------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("bot")

# ----------------- BOT -----------------
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is not set")

bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

Base.metadata.create_all(bind=engine)

# ----------------- STATE (in-memory) -----------------
state_mode: dict[int, str] = {}                      # user_id -> "g1"|"g2"|"g3"
g2_target: dict[int, str] = {}
g3_task: dict[int, tuple[str, str, list[str]]] = {}
last_game_msg: dict[int, tuple[int, int]] = {}
active_matches: dict[int, int] = {}                  # telegram_id -> match_id
draw_offers: dict[int, int] = {}                     # match_id -> offerer_tg_id
queue: set[int] = set()                              # matchmaking queue

# feature flags
SEND_FINAL_BOARD = True
SEND_GAME_GIF = False        # включи True, если хочешь GIF (медленнее)

# ----------------- HELPERS -----------------
def ensure_user(s, tg_id: int, username: str | None, full_name: str | None):
    u = s.query(User).filter_by(telegram_id=tg_id).one_or_none()
    if not u:
        u = User(telegram_id=tg_id, username=username, display_name=full_name)
        s.add(u); s.commit()
        log.info(f"created user tg={tg_id}")
    r = s.query(Rating).filter_by(user_id=u.id).one_or_none()
    if not r:
        r = Rating(user_id=u.id, value=1500); s.add(r); s.commit()
        log.info(f"created rating for user_id={u.id}")
    st = s.query(Stats).filter_by(user_id=u.id).one_or_none()
    if not st:
        st = Stats(user_id=u.id); s.add(st); s.commit()
        log.info(f"created stats for user_id={u.id}")
    return u

def pretty_rules() -> str:
    return (
        "📜 <b>Правила</b>\n"
        "• Ходы в <b>SAN</b> (<code>e4</code>, <code>Nf3</code>, <code>Bxe6+</code>, <code>O-O</code>) "
        "или <b>UCI</b> (<code>e2e4</code>, <code>g8f6</code>).\n"
        "• Доска не показывается; я валидирую ходы и объявляю результат.\n\n"
        "🕹️ <b>Мини-игры</b>\n"
        "• 🎯 Угадай цвет — ⬜/⬛; после ответа сразу новый вопрос.\n"
        "• 🧭 Найди клетку — доска из ⚪/⚫, нажми правильную.\n"
        "• ♟ Ходы фигуры — пришли все клетки (через пробел).\n\n"
        "🤝 <b>Матч 1×1</b>\n"
        "• <code>/play</code> — старт • <code>/cancel</code> — отмена ожидания\n"
        "• <code>/resign</code> — сдача • <code>/draw</code> — предложить ничью\n"
    )

async def safe_cb_answer(cb: CallbackQuery, text: str | None = None, show_alert: bool = False):
    try:
        await cb.answer(text=text, show_alert=show_alert)
    except TelegramBadRequest:
        pass

async def edit_or_send(uid: int, chat_id: int, text: str, reply_markup=None):
    cm = last_game_msg.get(uid)
    if cm and cm[0] == chat_id:
        try:
            await bot.edit_message_text(chat_id=chat_id, message_id=cm[1], text=text, reply_markup=reply_markup)
            return
        except TelegramBadRequest:
            pass
    m = await bot.send_message(chat_id, text, reply_markup=reply_markup)
    last_game_msg[uid] = (m.chat.id, m.message_id)

def load_board(fen: str) -> chess.Board:
    return chess.Board() if fen == "startpos" else chess.Board(fen)

def save_board(board: chess.Board) -> str:
    return board.fen()

def get_active_match_for_tg(s, tg_id: int) -> Match | None:
    match_id = active_matches.get(tg_id)
    if not match_id:
        u = s.query(User).filter_by(telegram_id=tg_id).one_or_none()
        if not u:
            return None
        m = s.query(Match).filter(Match.status == "PLAYING").filter(
            (Match.white_user_id == u.id) | (Match.black_user_id == u.id)
        ).one_or_none()
        if m:
            active_matches[tg_id] = m.id
        return m
    return s.get(Match, match_id)

def menu_kb():
    row = lambda *btns: [*btns]
    return InlineKeyboardMarkup(inline_keyboard=[
        row(InlineKeyboardButton(text="🎯 Угадай цвет", callback_data="menu:g1"),
            InlineKeyboardButton(text="🧭 Найди клетку", callback_data="menu:g2")),
        row(InlineKeyboardButton(text="♟ Ходы фигуры", callback_data="menu:g3"),
            InlineKeyboardButton(text="🤝 Игра вдвоём", callback_data="menu:play")),
        row(InlineKeyboardButton(text="👤 Профиль", callback_data="menu:profile")),
    ])

def stop_btn():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⛔ Остановить", callback_data="stop")]
    ])

# ---------- Rendering (board/gif) ----------
def render_board_png(board: chess.Board) -> bytes | None:
    """SVG->PNG через CairoSVG; если не вышло — вернём None (fallback: SVG)."""
    try:
        svg = chess.svg.board(board=board, coordinates=True, size=640, lastmove=board.move_stack[-1] if board.move_stack else None)
        from cairosvg import svg2png
        png_bytes = svg2png(bytestring=svg.encode("utf-8"))
        return png_bytes
    except Exception as e:
        log.warning(f"render_board_png fallback to SVG: {e}")
        return None

def render_board_svg(board: chess.Board) -> bytes:
    svg = chess.svg.board(board=board, coordinates=True, size=640, lastmove=board.move_stack[-1] if board.move_stack else None)
    return svg.encode("utf-8")

async def send_final_visuals(white_tg: int, black_tg: int, board: chess.Board, title: str):
    # PNG если можем, иначе SVG-документ
    png = render_board_png(board)
    if png:
        with tempfile.NamedTemporaryFile(delete=False, suffix=".png") as f:
            f.write(png)
            path = f.name
        photo = FSInputFile(path, filename="final.png")
        await bot.send_photo(white_tg, photo=photo, caption=title)
        await bot.send_photo(black_tg, photo=photo, caption=title)
        try: os.remove(path)
        except: pass
    else:
        svg = render_board_svg(board)
        with tempfile.NamedTemporaryFile(delete=False, suffix=".svg") as f:
            f.write(svg)
            path = f.name
        doc = FSInputFile(path, filename="final.svg")
        await bot.send_document(white_tg, document=doc, caption=title)
        await bot.send_document(black_tg, document=doc, caption=title)
        try: os.remove(path)
        except: pass

# (опционально) простой GIF: каждые 1-2 хода кадр
def try_send_gif(white_tg: int, black_tg: int, moves_san: list[str]):
    if not SEND_GAME_GIF: 
        return
    try:
        import imageio.v2 as imageio
        from cairosvg import svg2png
        frames = []
        board = chess.Board()
        for i, san in enumerate(moves_san, 1):
            board.push_san(san)
            if i == len(moves_san) or i % 2 == 0:
                svg = chess.svg.board(board=board, coordinates=True, size=512, lastmove=board.move_stack[-1])
                png = svg2png(bytestring=svg.encode("utf-8"))
                frames.append(imageio.imread(BytesIO(png)))
            if len(frames) > 120:  # ограничим размер
                break
        if not frames:
            return
        with tempfile.NamedTemporaryFile(delete=False, suffix=".gif") as f:
            imageio.mimsave(f.name, frames, duration=0.7)
            path = f.name
        doc = FSInputFile(path, filename="game.gif")
        caption = "🎞️ Вся партия (анимация)"
        asyncio.create_task(bot.send_document(white_tg, document=doc, caption=caption))
        asyncio.create_task(bot.send_document(black_tg, document=doc, caption=caption))
    except Exception as e:
        log.warning(f"GIF generation failed: {e}")

# ----------------- CUSTOM FILTERS -----------------
class IsInPieceGame(Filter):
    async def __call__(self, message: Message) -> bool:
        return state_mode.get(message.from_user.id) == "g3"

# ----------------- PROFILE SENDER -----------------
async def show_profile(chat_id: int, tg_id: int, username: str | None, full_name: str | None):
    with SessionLocal() as s:
        u = ensure_user(s, tg_id, username, full_name)
        st = s.query(Stats).filter_by(user_id=u.id).one()
        r = s.query(Rating).filter_by(user_id=u.id).one()
        s.refresh(u); s.refresh(st); s.refresh(r)

        text = (
            "👤 <b>Профиль</b>\n"
            f"ID: <code>{u.telegram_id}</code>\n"
            f"Имя: <b>{u.display_name or '-'}</b> (@{u.username or '-'})\n"
            "━━━━━━━━━━━━━━━━\n"
            f"🏆 <b>Рейтинг</b>: <code>{r.value:.1f}</code>\n"
            f"🎮 <b>Партии</b>: {st.games_played}  •  W:{st.wins}  D:{st.draws}  L:{st.losses}\n"
            f"🎯 Цвет: {st.color_ok}/{st.color_total}  •  🧭 Клетка: {st.find_ok}/{st.find_total}  •  ♟ Ходы: {st.piece_ok}/{st.piece_total}"
        )
    await bot.send_message(chat_id, text, reply_markup=menu_kb())

# ----------------- COMMANDS -----------------
@dp.message(Command("start"))
async def start(message: Message):
    log.info(f"/start from tg={message.from_user.id}")
    with SessionLocal() as s:
        ensure_user(s, message.from_user.id, message.from_user.username, message.from_user.full_name)
    await message.answer(
        "♟️ <b>Blindfold Chess Bot</b>\n"
        "Добро пожаловать! Тренируйся вслепую, играй мини-игры и соревнуйся.\n\n" + pretty_rules(),
        reply_markup=menu_kb()
    )

@dp.message(Command("profile"))
async def profile_cmd(message: Message):
    log.info(f"/profile from tg={message.from_user.id}")
    await show_profile(
        chat_id=message.chat.id,
        tg_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.full_name,
    )

@dp.callback_query(F.data == "menu:profile")
async def menu_profile(cb: CallbackQuery):
    await safe_cb_answer(cb)
    await show_profile(
        chat_id=cb.message.chat.id,
        tg_id=cb.from_user.id,
        username=cb.from_user.username,
        full_name=cb.from_user.full_name,
    )

@dp.message(Command("debug"))
async def debug(message: Message):
    with SessionLocal() as s:
        m = get_active_match_for_tg(s, message.from_user.id)
        if m:
            board = load_board(m.fen)
            u_me = s.query(User).filter_by(telegram_id=message.from_user.id).one()
            is_white = (u_me.id == m.white_user_id)
            txt = (f"🛠 <b>DEBUG</b>\n"
                   f"queue={list(queue)}\n"
                   f"active_matches={active_matches}\n"
                   f"draw_offers={draw_offers}\n"
                   f"match_id={m.id}, status={m.status}, result={m.result}\n"
                   f"turn_white={board.turn}, you_are_white={is_white}\n"
                   f"FEN={m.fen}\n")
        else:
            txt = (f"🛠 <b>DEBUG</b>\nqueue={list(queue)}\nactive_matches={active_matches}\n"
                   f"draw_offers={draw_offers}\nmatch=None")
    await message.answer(txt)

# ----------------- STOP (only mini-игры) -----------------
@dp.callback_query(F.data == "stop")
async def stop_game(cb: CallbackQuery):
    log.info(f"STOP mini-game tg={cb.from_user.id}")
    await safe_cb_answer(cb, "Остановлено")
    uid = cb.from_user.id
    state_mode.pop(uid, None)
    g2_target.pop(uid, None)
    g3_task.pop(uid, None)
    last_game_msg.pop(uid, None)
    try:
        await cb.message.edit_text("⛔ Мини-игра остановлена. Выбери режим:", reply_markup=menu_kb())
    except TelegramBadRequest:
        await cb.message.answer("⛔ Мини-игра остановлена.", reply_markup=menu_kb())

# ----------------- GAME 1: guess color -----------------
@dp.callback_query(F.data == "menu:g1")
async def g1_start(cb: CallbackQuery):
    await safe_cb_answer(cb)
    uid, chat = cb.from_user.id, cb.message.chat.id
    state_mode[uid] = "g1"
    sq = random_square()
    text = "🎯 <b>Угадай цвет клетки</b>\n" + f"Клетка: <b>{sq}</b>\nКакого она цвета?"
    await edit_or_send(uid, chat, text, reply_markup=yesno_color_kb(sq))
    log.info(f"g1_start tg={uid} sq={sq}")

@dp.callback_query(F.data.startswith("color:"))
async def g1_answer(cb: CallbackQuery):
    await safe_cb_answer(cb)
    uid, chat = cb.from_user.id, cb.message.chat.id
    if state_mode.get(uid) != "g1": return
    _, sq, guess = cb.data.split(":")
    real = square_color(sq)
    ok = (guess == real)
    with SessionLocal() as s:
        u = ensure_user(s, uid, cb.from_user.username, cb.from_user.full_name)
        st = s.query(Stats).filter_by(user_id=u.id).one()
        st.color_total += 1; st.color_ok += int(ok); st.updated_at = datetime.utcnow(); s.commit()
        s.refresh(st)
        stats_line = f"📈 Статистика: {st.color_ok}/{st.color_total}"
    verdict = "✅ Правильно!" if ok else "❌ Неверно."
    next_sq = random_square()
    text = (f"{verdict} <i>{sq}</i> — {'белая' if real=='white' else 'чёрная'}.\n"
            f"{stats_line}\n\n<b>Следующая:</b> <b>{next_sq}</b>\nКакого она цвета?")
    try:
        await cb.message.edit_text(text, reply_markup=yesno_color_kb(next_sq))
        last_game_msg[uid] = (chat, cb.message.message_id)
    except TelegramBadRequest:
        await edit_or_send(uid, chat, text, reply_markup=yesno_color_kb(next_sq))
    log.info(f"g1_answer tg={uid} sq={sq} ok={ok}")

# ----------------- GAME 2: find square -----------------
@dp.callback_query(F.data == "menu:g2")
async def g2_start(cb: CallbackQuery):
    await safe_cb_answer(cb)
    uid, chat = cb.from_user.id, cb.message.chat.id
    state_mode[uid] = "g2"
    target = random_square()
    g2_target[uid] = target
    text = f"🧭 <b>Найди клетку</b>\nИщи: <b>{target}</b>\nНажми правильный цвет на доске."
    await edit_or_send(uid, chat, text, reply_markup=keyboard_8x8_colored("pick", with_stop=True))
    log.info(f"g2_start tg={uid} target={target}")

@dp.callback_query(F.data.startswith("pick:"))
async def g2_pick(cb: CallbackQuery):
    await safe_cb_answer(cb)
    uid, chat = cb.from_user.id, cb.message.chat.id
    if state_mode.get(uid) != "g2": return
    _, picked = cb.data.split(":")
    target = g2_target.get(uid)
    ok = (picked == target)
    with SessionLocal() as s:
        u = ensure_user(s, uid, cb.from_user.username, cb.from_user.full_name)
        st = s.query(Stats).filter_by(user_id=u.id).one()
        st.find_total += 1; st.find_ok += int(ok); st.updated_at = datetime.utcnow(); s.commit()
        s.refresh(st)
        stats_line = f"📈 Статистика: {st.find_ok}/{st.find_total}"
    verdict = "✅ Верно!" if ok else f"❌ Неверно. Правильно: <b>{target}</b>"
    target = random_square()
    g2_target[uid] = target
    text = f"{verdict}\n{stats_line}\n\n🧭 Ищи: <b>{target}</b>"
    try:
        await cb.message.edit_text(text, reply_markup=keyboard_8x8_colored("pick", with_stop=True))
        last_game_msg[uid] = (chat, cb.message.message_id)
    except TelegramBadRequest:
        await edit_or_send(uid, chat, text, reply_markup=keyboard_8x8_colored("pick", with_stop=True))
    log.info(f"g2_pick tg={uid} picked={picked} ok={ok}")

# ----------------- GAME 3: piece moves -----------------
@dp.callback_query(F.data == "menu:g3")
async def g3_start(cb: CallbackQuery):
    await safe_cb_answer(cb)
    uid, chat = cb.from_user.id, cb.message.chat.id
    state_mode[uid] = "g3"
    piece, sq, moves = piece_random_and_moves()
    g3_task[uid] = (piece, sq, moves)
    example = " ".join(moves[:min(3, len(moves))]) or "e4 f5 g6"
    text = (f"♟ <b>Ходы фигуры</b>\n"
            f"Фигура: <b>{RU_PIECE_NAME[piece]}</b> на <b>{sq}</b>\n"
            f"Пришли <b>все</b> клетки (через пробел). Пример: <code>{example}</code>")
    await edit_or_send(uid, chat, text, reply_markup=stop_btn())
    log.info(f"g3_start tg={uid} piece={piece} sq={sq}")

@dp.message(IsInPieceGame(), F.text)
async def g3_answer(message: Message):
    uid, chat = message.from_user.id, message.chat.id
    text = (message.text or "").strip()
    try:
        task = g3_task.get(uid)
        if not task:
            return
        piece, sq, _ = task
        parts = re.split(r"[,\s]+", text)
        user_moves = sorted({p.lower() for p in parts if re.fullmatch(r"[a-h][1-8]", p)})

        piece_map = {"N": chess.KNIGHT, "B": chess.BISHOP, "R": chess.ROOK, "Q": chess.QUEEN, "K": chess.KING}
        board = chess.Board.empty()
        board.set_piece_at(chess.SQUARE_NAMES.index(sq), chess.Piece(piece_map[piece], chess.WHITE))
        board.turn = chess.WHITE
        true = sorted({chess.square_name(m.to_square) for m in board.legal_moves if chess.square_name(m.from_square) == sq})

        ok = (user_moves == true)
        with SessionLocal() as s:
            u = ensure_user(s, uid, message.from_user.username, message.from_user.full_name)
            st = s.query(Stats).filter_by(user_id=u.id).one()
            st.piece_total += 1; st.piece_ok += int(ok); st.updated_at = datetime.utcnow(); s.commit()
            s.refresh(st)
            stats_line = f"📈 Статистика: {st.piece_ok}/{st.piece_total}"

        verdict = "✅ Верно!" if ok else f"❌ Неверно. Нужно: <code>{' '.join(true)}</code>"
        piece, sq, moves = piece_random_and_moves()
        g3_task[uid] = (piece, sq, moves)
        example = " ".join(moves[:min(3, len(moves))]) or "e4 f5 g6"
        text_out = (f"{verdict}\n{stats_line}\n\n"
                    f"♟ Фигура: <b>{RU_PIECE_NAME[piece]}</b> на <b>{sq}</b>\n"
                    f"Пришли все её ходы. Пример: <code>{example}</code>")
        await edit_or_send(uid, chat, text_out, reply_markup=stop_btn())
        log.info(f"g3_answer tg={uid} ok={ok}")
    except Exception as e:
        log.exception(f"g3_answer error tg={uid}: {e}")
        await message.answer("Ошибка обработки ответа в мини-игре. Попробуй ещё раз.")

# ----------------- MULTIPLAYER: queue -----------------
@dp.callback_query(F.data == "menu:play")
async def menu_play(cb: CallbackQuery):
    await safe_cb_answer(cb)
    class Dummy:
        def __init__(self, cb: CallbackQuery):
            self.from_user = cb.from_user
            self.message = cb.message
        async def answer(self, t):
            await cb.message.answer(t)
    await play_queue(Dummy(cb))

@dp.message(Command("play"))
async def play_queue(event: Message):
    uid = event.from_user.id
    log.info(f"/play from tg={uid}")
    for store in (state_mode, g2_target, g3_task, last_game_msg):
        store.pop(uid, None)
    with SessionLocal() as s:
        me = ensure_user(s, uid, getattr(event.from_user, "username", None), getattr(event.from_user, "full_name", None))
    if uid in queue:
        await event.answer("⏳ Ты уже в очереди. /cancel — отменить.")
        return
    other = next((x for x in queue if x != uid), None)
    if not other:
        queue.add(uid)
        await event.answer("🕹️ Ждём соперника… Напиши /cancel, чтобы отменить.")
        log.info(f"queued tg={uid}")
        return
    queue.remove(other)
    with SessionLocal() as s:
        opp = ensure_user(s, other, None, None)
        match = Match(
            white_user_id=me.id,
            black_user_id=opp.id,
            status="PLAYING",
            fen="startpos",
            turn_white=True,
            started_at=datetime.utcnow()
        )
        s.add(match); s.commit(); s.refresh(match)
        active_matches[uid] = match.id
        active_matches[other] = match.id
        me_name = me.display_name or me.username or str(me.telegram_id)
        op_name = opp.display_name or opp.username or str(opp.telegram_id)
    await bot.send_message(uid,   f"🤝 <b>Матч найден!</b>\nТы — <b>белые</b> против <b>{op_name}</b>.\n"
                                  f"Ходи первым (SAN/UCI). Команды: /resign, /draw")
    await bot.send_message(other, f"🤝 <b>Матч найден!</b>\nТы — <b>чёрные</b> против <b>{me_name}</b>.\n"
                                  f"Жди первый ход соперника. Команды: /resign, /draw")
    log.info(f"match started id={match.id} white_tg={uid} black_tg={other}")

@dp.message(Command("cancel"))
async def cancel_queue(message: Message):
    uid = message.from_user.id
    if uid in queue:
        queue.discard(uid)
        await message.answer("❎ Ожидание соперника отменено.", reply_markup=menu_kb())
        log.info(f"queue cancel tg={uid}")
    else:
        await message.answer("Ты не в очереди. Нажми /play, чтобы встать в очередь.", reply_markup=menu_kb())

# ----------------- MULTIPLAYER: moves + finish -----------------
def apply_result_and_ratings(s, m: Match, result: str):
    """Обновляет статистику и рейтинг по результату партии."""
    m.status = "FINISHED"; m.result = result; m.ended_at = datetime.utcnow()
    w = s.get(User, m.white_user_id); b = s.get(User, m.black_user_id)
    st_w = s.query(Stats).filter_by(user_id=w.id).one()
    st_b = s.query(Stats).filter_by(user_id=b.id).one()
    r_w = s.query(Rating).filter_by(user_id=w.id).one()
    r_b = s.query(Rating).filter_by(user_id=b.id).one()

    st_w.games_played += 1; st_b.games_played += 1
    if result == "1-0":
        st_w.wins += 1; st_b.losses += 1; score_w, score_b = 1, 0
    elif result == "0-1":
        st_b.wins += 1; st_w.losses += 1; score_w, score_b = 0, 1
    else:
        st_w.draws += 1; st_b.draws += 1; score_w = score_b = 0.5
    st_w.updated_at = st_b.updated_at = datetime.utcnow()

    K = 32
    expected_w = 1 / (1 + 10 ** ((r_b.value - r_w.value) / 400))
    expected_b = 1 - expected_w
    r_w.value += K * (score_w - expected_w)
    r_b.value += K * (score_b - expected_b)
    return w, b, st_w, st_b, r_w, r_b

@dp.message(F.text & ~F.text.startswith("/"))
async def play_move(message: Message):
    uid = message.from_user.id
    text = (message.text or "").strip()
    log.info(f"move attempt tg={uid} text='{text}'")
    with SessionLocal() as s:
        m = get_active_match_for_tg(s, uid)
        if not m or m.status != "PLAYING":
            log.info(f"no active match for tg={uid}")
            return
        board = load_board(m.fen)
        me = s.query(User).filter_by(telegram_id=uid).one()
        is_white = (me.id == m.white_user_id)
        if board.turn != is_white:
            await message.answer("♟ Сейчас ход соперника.")
            log.info(f"wrong turn tg={uid}")
            return
        move = san_or_uci_to_move(board, text)
        if not move or move not in board.legal_moves:
            await message.answer("❌ Неверный/нелегальный ход. Примеры: <code>e4</code>, <code>Nf3</code>, <code>e2e4</code>")
            log.info(f"illegal move tg={uid} text='{text}'")
            return
        san_text = board.san(move); uci_text = move.uci()
        opp_id = m.black_user_id if is_white else m.white_user_id
        opp = s.get(User, opp_id)

        board.push(move)
        m.fen = save_board(board)
        m.turn_white = board.turn
        ply = len(board.move_stack)
        s.add(Move(match_id=m.id, ply=ply, san=san_text, uci=uci_text))

        if board.is_game_over():
            result = board.result()
            w, b, st_w, st_b, r_w, r_b = apply_result_and_ratings(s, m, result)
            # соберём все SAN для GIF
            moves_san = [mv.san for mv in s.query(Move).filter_by(match_id=m.id).order_by(Move.ply).all()]
            s.commit()
            active_matches.pop(w.telegram_id, None)
            active_matches.pop(b.telegram_id, None)
            draw_offers.pop(m.id, None)

            await message.answer(f"✅ Твой ход: <b>{san_text}</b>\n🏁 Игра завершена: <b>{result}</b>")
            await bot.send_message(opp.telegram_id, f"♟ Ход соперника: <b>{san_text}</b>\n🏁 Игра завершена: <b>{result}</b>")
            # визуализации
            if SEND_FINAL_BOARD:
                await send_final_visuals(w.telegram_id, b.telegram_id, board, title=f"🏁 Финальная позиция • {result}")
            try_send_gif(w.telegram_id, b.telegram_id, moves_san)
            log.info(f"game over id={m.id} result={result} new_ratings=({r_w.value:.1f}, {r_b.value:.1f})")
            return

        s.commit()
    await message.answer("✅ Ход принят.")
    if opp and opp.telegram_id:
        await bot.send_message(opp.telegram_id, f"♟ Ход соперника: <b>{san_text}</b>\nТвой ход.")
    log.info(f"move ok tg={uid} san={san_text}")

# ----------------- MULTIPLAYER: resign -----------------
@dp.message(Command("resign"))
async def resign(message: Message):
    uid = message.from_user.id
    with SessionLocal() as s:
        m = get_active_match_for_tg(s, uid)
        if not m or m.status != "PLAYING":
            await message.answer("У тебя нет активной партии.")
            return
        me = s.query(User).filter_by(telegram_id=uid).one()
        white = (me.id == m.white_user_id)
        opp = s.get(User, m.black_user_id if white else m.white_user_id)

        result = "0-1" if white else "1-0"
        w, b, *_ = apply_result_and_ratings(s, m, result)
        # SAN-ходов нет (сдача) — просто визуал финальной позиции
        board = load_board(m.fen)
        s.commit()
        active_matches.pop(uid, None)
        active_matches.pop(opp.telegram_id, None)
        draw_offers.pop(m.id, None)

    await message.answer(f"✋ Ты сдался. Результат: <b>{m.result}</b>")
    await bot.send_message(opp.telegram_id, "🏆 Соперник сдался. Победа!")
    if SEND_FINAL_BOARD:
        await send_final_visuals(w.telegram_id, b.telegram_id, board, title=f"🏁 Финальная позиция • {m.result}")
    log.info(f"resign match_id={m.id} loser_tg={uid}")

# ----------------- MULTIPLAYER: draw via buttons -----------------
@dp.message(Command("draw"))
async def cmd_draw(message: Message):
    uid = message.from_user.id
    with SessionLocal() as s:
        m = get_active_match_for_tg(s, uid)
        if not m or m.status != "PLAYING":
            await message.answer("У тебя нет активной партии.")
            return
        draw_offers[m.id] = uid
        me = s.query(User).filter_by(telegram_id=uid).one()
        opp_id = m.black_user_id if me.id == m.white_user_id else m.white_user_id
        opp = s.get(User, opp_id)

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Принять ничью", callback_data=f"draw:accept:{m.id}")],
        [InlineKeyboardButton(text="❌ Отклонить", callback_data=f"draw:decline:{m.id}")]
    ])
    await message.answer("🤝 Предложение ничьей отправлено.")
    await bot.send_message(opp.telegram_id, "🤝 Соперник предлагает ничью.", reply_markup=kb)
    log.info(f"draw offer match_id={m.id} from_tg={uid}")

@dp.callback_query(F.data.startswith("draw:accept:"))
async def cb_draw_accept(cb: CallbackQuery):
    await safe_cb_answer(cb)
    _, _, mid = cb.data.split(":")
    mid = int(mid)
    with SessionLocal() as s:
        m = s.get(Match, mid)
        if not m or m.status != "PLAYING":
            # редактируем именно сообщение с кнопками
            try: await cb.message.edit_text("Партия уже завершена.")
            except: pass
            return
        offerer_tg = draw_offers.get(m.id)
        if offerer_tg is None:
            try: await cb.message.edit_text("Предложения ничьей уже нет.")
            except: pass
            return

        # оформить ничью
        w, b, *_ = apply_result_and_ratings(s, m, "1/2-1/2")
        board = load_board(m.fen)
        s.commit()
        active_matches.pop(w.telegram_id, None)
        active_matches.pop(b.telegram_id, None)
        draw_offers.pop(m.id, None)

    # ВАЖНО: чтобы у принимающего не было дубля — тут только редактируем его сообщение,
    # а отдельное сообщение отправляем ТОЛЬКО сопернику (и оффереру, если это он же? тут он не кликал)
    try:
        await cb.message.edit_text("🤝 Ничья согласована.")
    except TelegramBadRequest:
        pass

    # Сообщение второму игроку (который предлагал)
    other_tg = offerer_tg
    if other_tg and other_tg != cb.from_user.id:
        await bot.send_message(other_tg, "🤝 Ничья согласована.")

    # визуалки обоим
    if SEND_FINAL_BOARD:
        await send_final_visuals(w.telegram_id, b.telegram_id, board, title="🏁 Финальная позиция • 1/2-1/2")
    try_send_gif(w.telegram_id, b.telegram_id, [])

    log.info(f"draw accepted match_id={mid} by_tg={cb.from_user.id}")

@dp.callback_query(F.data.startswith("draw:decline:"))
async def cb_draw_decline(cb: CallbackQuery):
    await safe_cb_answer(cb)
    _, _, mid = cb.data.split(":")
    mid = int(mid)
    with SessionLocal() as s:
        m = s.get(Match, mid)
        if not m or m.status != "PLAYING":
            try: await cb.message.edit_text("Партия уже завершена.")
            except: pass
            return
        offerer_tg = draw_offers.pop(m.id, None)
        w = s.get(User, m.white_user_id); b = s.get(User, m.black_user_id)

    # редактируем сообщение у кликающего
    try:
        await cb.message.edit_text("❌ Ничья отклонена.")
    except TelegramBadRequest:
        pass
    # уведомим того, кто предлагал (если это другой человек)
    if offerer_tg and offerer_tg != cb.from_user.id:
        await bot.send_message(offerer_tg, "❌ Ничья отклонена.")
    log.info(f"draw declined match_id={mid} by_tg={cb.from_user.id}")

# ----------------- ENTRY -----------------
async def main():
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        log.info("Webhook deleted (if any). Starting polling…")
    except Exception as e:
        log.warning(f"delete_webhook failed: {e}")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())

