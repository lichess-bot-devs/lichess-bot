"""Test that draw offers are limited by `offer_draw_interval`."""
from types import SimpleNamespace
from typing import cast
import chess
import chess.engine
from lib.config import Configuration
from lib.engine_wrapper import EngineWrapper
from lib.model import Game


def make_wrapper(interval: int) -> EngineWrapper:
    """Make an engine wrapper whose only configuration is the draw offer interval."""
    return EngineWrapper({}, Configuration({"offer_draw_interval": interval}))


def make_game(opponent_offered_draw: bool) -> Game:
    """Make a stand-in game with the bot as white and an optional pending draw offer from black."""
    return cast(Game, SimpleNamespace(opponent_color="black", state={"bdraw": opponent_offered_draw}))


def offers_sent(wrapper: EngineWrapper, moves: int, opponent_offers_on: set[int] | None = None) -> list[int]:
    """Play `moves` bot moves that each want to offer a draw, and return the move numbers that sent an offer."""
    board = chess.Board()
    sent = []
    for move_number in range(1, moves + 1):
        result = chess.engine.PlayResult(chess.Move.null(), None, draw_offered=True)
        game = make_game(move_number in (opponent_offers_on or set()))
        wrapper.limit_draw_offers(result, board, game)
        if result.draw_offered:
            sent.append(move_number)
        board.push(chess.Move.null())
        board.push(chess.Move.null())
    return sent


def test_interval_one_offers_every_move() -> None:
    """The default interval of 1 keeps the previous behavior."""
    assert offers_sent(make_wrapper(1), 6) == [1, 2, 3, 4, 5, 6]


def test_interval_spaces_offers() -> None:
    """An interval of 3 sends one offer every three moves."""
    assert offers_sent(make_wrapper(3), 10) == [1, 4, 7, 10]


def test_opponent_offer_is_always_accepted() -> None:
    """A draw offered by the opponent is accepted even between scheduled offers."""
    assert offers_sent(make_wrapper(3), 7, opponent_offers_on={2}) == [1, 2, 4, 7]


def test_no_offer_is_never_added() -> None:
    """Limiting offers never turns a move without a draw offer into one with an offer."""
    wrapper = make_wrapper(3)
    result = chess.engine.PlayResult(chess.Move.null(), None, draw_offered=False)
    wrapper.limit_draw_offers(result, chess.Board(), make_game(False))
    assert not result.draw_offered
