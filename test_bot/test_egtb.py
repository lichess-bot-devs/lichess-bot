"""Test functions dedicated to local endgame tablebases."""

import contextlib
from collections.abc import Iterator
from unittest.mock import Mock

import chess
import chess.syzygy
import pytest

from lib import engine_wrapper, model
from lib.config import Configuration


@pytest.mark.parametrize(("wdl_error", "expected_wdl"), [(None, -2), (KeyError, -3)])
def test_syzygy_without_dtz_files(monkeypatch: pytest.MonkeyPatch, wdl_error: type[KeyError] | None,
                                  expected_wdl: int) -> None:
    """Test that missing syzygy files leave the board alone, so moves are for the bot and not for its opponent."""
    tablebase = Mock()
    tablebase.probe_dtz.side_effect = KeyError
    tablebase.probe_wdl.side_effect = wdl_error
    tablebase.probe_wdl.return_value = 2

    @contextlib.contextmanager
    def open_tablebase(_: str) -> Iterator[Mock]:
        yield tablebase

    monkeypatch.setattr(chess.syzygy, "open_tablebase", open_tablebase)
    fen = "8/6k1/3K4/7p/8/8/7p/1R6 b - - 1 74"
    board = chess.Board(fen)
    config = Configuration({"enabled": True, "paths": ["syzygy"], "max_pieces": 5, "move_quality": "suggest"})

    moves, wdl = engine_wrapper.get_syzygy(board, Mock(spec=model.Game, id="game"), config)

    assert board.fen() == fen
    assert moves == (None if wdl_error else list(board.legal_moves))
    assert wdl == expected_wdl
