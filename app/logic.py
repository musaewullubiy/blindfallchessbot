import random
import chess
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

FILES = "abcdefgh"
RANKS = "12345678"

RU_PIECE_NAME = {"N": "Конь", "B": "Слон", "R": "Ладья", "Q": "Ферзь", "K": "Король"}

def random_square() -> str:
    return random.choice(FILES) + random.choice(RANKS)

def square_color(sq: str) -> str:
    f = FILES.index(sq[0]); r = RANKS.index(sq[1])
    return "black" if (f + r) % 2 == 0 else "white"

def keyboard_8x8_colored(callback_prefix: str, with_stop: bool = True) -> InlineKeyboardMarkup:
    """8×8 из ⚪/⚫; координата зашита в callback_data. Внизу — ⛔ Остановить."""
    rows = []
    for r in reversed(RANKS):
        row = []
        for f in FILES:
            sq = f + r
            label = "⚪" if square_color(sq) == "white" else "⚫"
            row.append(InlineKeyboardButton(text=label, callback_data=f"{callback_prefix}:{sq}"))
        rows.append(row)
    if with_stop:
        rows.append([InlineKeyboardButton(text="⛔ Остановить", callback_data="stop")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def yesno_color_kb(sq: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="⬜ Белая", callback_data=f"color:{sq}:white"),
            InlineKeyboardButton(text="⬛ Чёрная", callback_data=f"color:{sq}:black"),
        ],
        [InlineKeyboardButton(text="⛔ Остановить", callback_data="stop")]
    ])

def piece_random_and_moves():
    piece = random.choice(["N", "B", "R", "Q", "K"])
    sq = random_square()
    board = chess.Board.empty()
    piece_map = {"N": chess.KNIGHT, "B": chess.BISHOP, "R": chess.ROOK, "Q": chess.QUEEN, "K": chess.KING}
    board.set_piece_at(chess.SQUARE_NAMES.index(sq), chess.Piece(piece_map[piece], chess.WHITE))
    board.turn = chess.WHITE
    moves = []
    for mv in board.legal_moves:
        if chess.square_name(mv.from_square) == sq:
            moves.append(chess.square_name(mv.to_square))
    return piece, sq, sorted(moves)

def san_or_uci_to_move(board: chess.Board, text: str):
    text = text.strip()
    try:
        return board.parse_san(text)
    except Exception:
        pass
    try:
        return chess.Move.from_uci(text)
    except Exception:
        return None

def elo_update(r_a: int, r_b: int, score_a: float, k: int = 32):
    """score_a: 1.0 win, 0.5 draw, 0.0 loss"""
    ea = 1.0 / (1.0 + 10 ** ((r_b - r_a) / 400))
    new_a = round(r_a + k * (score_a - ea))
    new_b = round(r_b + k * ((1 - score_a) - (1 - ea)))
    return new_a, new_b
