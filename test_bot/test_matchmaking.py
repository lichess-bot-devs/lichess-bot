"""Tests for the matchmaking module."""
import json
import time
from pathlib import Path
from unittest.mock import Mock
import pytest
import lib.matchmaking as matchmaking_module
from lib.matchmaking import (
    MIN_BOT_CHALLENGE_SECONDS,
    NOBOT_BLOCK_TTL,
    OPPONENT_CAP_RETRY_DELAY,
    OPPONENT_DAILY_CAP_DEFAULT_TTL,
    Matchmaking,
    estimated_game_duration,
    game_category,
)
from lib.config import Configuration
from lib.lichess_types import CONFIG_DICT_TYPE, EventType, FilterType, UserProfileType
from lib.timer import Timer, days, minutes, seconds


@pytest.fixture(autouse=True)
def isolated_matchmaking_state_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate matchmaking state files to a temporary directory for every test."""
    monkeypatch.setattr(matchmaking_module, "daily_challenges_file_name", str(tmp_path / "daily_challenge_times.txt"))
    monkeypatch.setattr(matchmaking_module, "matchmaking_blocklist_file_name", str(tmp_path / "matchmaking_blocklist.json"))


def make_matchmaking(
    matchmaking_cfg: CONFIG_DICT_TYPE,
    username: str = "testbot",
) -> tuple[Matchmaking, Mock]:
    """Build a Matchmaking instance with a mocked Lichess client for use in tests."""
    mock_li = Mock()
    base_cfg = {
        "allow_matchmaking": False,
        "block_list": [],
        "online_block_list": [],
        "challenge_timeout": 30,
        "challenge_filter": FilterType.COARSE,
    }
    config = Configuration({"challenge": {"variants": ["standard"]}, "matchmaking": {**base_cfg, **matchmaking_cfg}})
    user_profile: UserProfileType = {"id": username.lower(), "username": username, "perfs": {}}
    return Matchmaking(mock_li, config, user_profile), mock_li


def make_declined_event(
    challenger_name: str,
    dest_name: str,
    decline_reason_key: str,
    decline_reason: str,
) -> EventType:
    """Build a minimal Lichess challengeDeclined event."""
    return {
        "type": "challengeDeclined",
        "challenge": {
            "id": "chal1234",
            "rated": True,
            "variant": {"key": "standard"},
            "perf": {"name": "Blitz"},
            "speed": "blitz",
            "timeControl": {"limit": 180, "increment": 2},
            "challenger": {"name": challenger_name, "id": challenger_name.lower()},
            "destUser": {"name": dest_name, "id": dest_name.lower()},
            "color": "white",
            "declineReason": decline_reason,
            "declineReasonKey": decline_reason_key,
        },
    }


def test_estimated_game_duration() -> None:
    """Test that estimated_game_duration matches Lichess's formula (limit + 40 * increment)."""
    assert estimated_game_duration(60, 1) == 100
    assert estimated_game_duration(0, 0) == 0
    assert estimated_game_duration(600, 5) == 800


def test_game_category_ultra_bullet() -> None:
    """A clock whose estimated duration is below the minimum must be classified as ultraBullet."""
    assert game_category("standard", 0, 0, 0) == "ultraBullet"
    assert game_category("standard", 15, 0, 0) == "ultraBullet"
    assert game_category("standard", MIN_BOT_CHALLENGE_SECONDS - 1, 0, 0) == "ultraBullet"


def test_game_category_bullet() -> None:
    """Test bullet classification just above the ultraBullet boundary and with config values."""
    assert game_category("standard", MIN_BOT_CHALLENGE_SECONDS, 0, 0) == "bullet"
    assert game_category("standard", 60, 1, 0) == "bullet"


def test_game_category_blitz_rapid_classical() -> None:
    """Test blitz, rapid, and classical classification."""
    assert game_category("standard", 180, 1, 0) == "blitz"
    assert game_category("standard", 600, 5, 0) == "rapid"
    assert game_category("standard", 1800, 20, 0) == "classical"


def test_game_category_correspondence_and_variant() -> None:
    """Correspondence and non-standard variants should not be affected by the ultraBullet check."""
    assert game_category("standard", 0, 0, 1) == "correspondence"
    assert game_category("standard", 1, 0, 1) == "correspondence"
    assert game_category("horde", 1, 0, 0) == "horde"


def test_avoid_ultra_bullet_clock_leaves_valid_clock_unchanged() -> None:
    """A clock that is already at or above the minimum should be returned as-is."""
    matchmaking, _mock_li = make_matchmaking({"challenge_initial_time": [60], "challenge_increment": [1]})
    match_config = Configuration({"challenge_initial_time": [60], "challenge_increment": [1]})

    base_time, increment, clock_is_valid = matchmaking.avoid_ultra_bullet_clock(match_config, 60, 1)

    assert (base_time, increment, clock_is_valid) == (60, 1, True)


def test_avoid_ultra_bullet_clock_rerolls_to_a_valid_combination() -> None:
    """An ultraBullet clock should be re-rolled using the configured lists until a valid pairing is found."""
    matchmaking, _mock_li = make_matchmaking({"challenge_initial_time": [60], "challenge_increment": [1]})
    match_config = Configuration({"challenge_initial_time": [60], "challenge_increment": [1]})

    base_time, increment, clock_is_valid = matchmaking.avoid_ultra_bullet_clock(match_config, 0, 0)

    assert clock_is_valid
    assert estimated_game_duration(base_time, increment) >= MIN_BOT_CHALLENGE_SECONDS
    assert (base_time, increment) == (60, 1)


def test_avoid_ultra_bullet_clock_gives_up_when_no_valid_combination_exists() -> None:
    """When every configured combination is ultraBullet, the clock should be reported as invalid."""
    matchmaking, _mock_li = make_matchmaking({"challenge_initial_time": [5], "challenge_increment": [0]})
    match_config = Configuration({"challenge_initial_time": [5], "challenge_increment": [0]})

    base_time, increment, clock_is_valid = matchmaking.avoid_ultra_bullet_clock(match_config, 5, 0)

    assert not clock_is_valid
    assert (base_time, increment) == (5, 0)


def test_choose_opponent_skips_matchmaking_when_only_ultra_bullet_is_configured() -> None:
    """choose_opponent must not try to challenge with a clock Lichess will reject as ultraBullet."""
    matchmaking, mock_li = make_matchmaking({
        "challenge_initial_time": [5],
        "challenge_increment": [0],
        "challenge_days": [None],
        "challenge_variant": "standard",
        "challenge_mode": "casual",
        "overrides": {},
    })

    bot_username, _base_time, _increment, num_days, variant, mode = matchmaking.choose_opponent()

    assert bot_username is None
    assert num_days == 0
    assert variant == "standard"
    assert mode == "casual"
    mock_li.get_online_bots.assert_not_called()


def test_opponent_bot_vs_bot_day_skips_daily_accounting_and_uses_short_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Opponent bot.vsBot.day 400 should not increment daily_challenges, escalate wait time, or burn min_wait_time."""
    now = 1_700_000_000.0
    monkeypatch.setattr(time, "time", lambda: now)

    matchmaking, mock_li = make_matchmaking({"allow_matchmaking": True})
    matchmaking.daily_challenges = [Timer(days(1)) for _ in range(100)]
    matchmaking.min_wait_time = minutes(3)
    matchmaking.last_game_ended_delay = Timer(seconds(0))

    mock_li.challenge.return_value = {
        "error": "Bot5551 played 100 games against other bots today, please wait until tomorrow",
        "ratelimit": {"key": "bot.vsBot.day", "seconds": 40680},
    }

    challenge_id = matchmaking.create_challenge("Bot5551", 180, 2, 0, "standard", "rated")

    assert challenge_id == ""
    assert len(matchmaking.daily_challenges) == 100
    assert matchmaking.min_wait_time == minutes(3)
    assert matchmaking.next_challenge_delay.duration == OPPONENT_CAP_RETRY_DELAY
    assert matchmaking.in_block_list("Bot5551")
    assert matchmaking.in_block_list("bot5551")
    assert matchmaking.expiring_block_list["bot5551"]["expires_at"] == pytest.approx(now + 40680)
    assert matchmaking.expiring_block_list["bot5551"]["reason"] == "bot.vsBot.day"


def test_opponent_bot_vs_bot_day_missing_seconds_uses_fallback_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When Lichess omits ratelimit.seconds for an opponent cap, a sensible fallback TTL should be applied."""
    now = 1_700_000_000.0
    monkeypatch.setattr(time, "time", lambda: now)

    matchmaking, mock_li = make_matchmaking({"allow_matchmaking": True})
    mock_li.challenge.return_value = {
        "error": "Bot5551 played 100 games against other bots today",
        "ratelimit": {"key": "bot.vsBot.day"},
    }

    challenge_id = matchmaking.create_challenge("Bot5551", 180, 2, 0, "standard", "rated")

    assert challenge_id == ""
    assert len(matchmaking.daily_challenges) == 0
    assert matchmaking.in_block_list("Bot5551")
    assert matchmaking.expiring_block_list["bot5551"]["expires_at"] == pytest.approx(
        now + OPPONENT_DAILY_CAP_DEFAULT_TTL.total_seconds()
    )


def test_opponent_bot_vs_bot_day_prefix_username_not_treated_as_own_bot() -> None:
    """An opponent whose username starts with our username must not be misclassified as our own bot."""
    matchmaking, mock_li = make_matchmaking({"allow_matchmaking": True}, username="Bot55")
    mock_li.challenge.return_value = {
        "error": "Bot5551 played 100 games against other bots today",
        "ratelimit": {"key": "bot.vsBot.day", "seconds": 3600},
    }

    challenge_id = matchmaking.create_challenge("Bot5551", 180, 2, 0, "standard", "rated")

    assert challenge_id == ""
    assert matchmaking.in_block_list("Bot5551")
    assert matchmaking.next_challenge_delay.duration == OPPONENT_CAP_RETRY_DELAY


def test_own_bot_vs_bot_day_backs_off_without_blocking_opponent() -> None:
    """Own-bot bot.vsBot.day 400 mentioning our username must back off safely and not block the opponent."""
    matchmaking, mock_li = make_matchmaking({"allow_matchmaking": True}, username="SharpBot")
    matchmaking.last_game_ended_delay = Timer(seconds(0))
    mock_li.challenge.return_value = {
        "error": "SharpBot played 100 games against other bots today, please wait until tomorrow",
        "ratelimit": {"key": "bot.vsBot.day", "seconds": 3600},
    }

    challenge_id = matchmaking.create_challenge("GoodOpponent", 180, 2, 0, "standard", "rated")

    assert challenge_id == ""
    assert not matchmaking.in_block_list("GoodOpponent")
    assert len(matchmaking.daily_challenges) == 0
    assert matchmaking.next_challenge_delay.duration == seconds(3600)
    assert not matchmaking.should_create_challenge()


def test_own_bot_vs_bot_day_you_message_backs_off_with_and_without_seconds() -> None:
    """Own-bot 'You played 100...' responses must back off using ratelimit.seconds or min_wait_time fallback."""
    matchmaking, mock_li = make_matchmaking({"allow_matchmaking": True}, username="SharpBot")
    matchmaking.last_game_ended_delay = Timer(seconds(0))

    mock_li.challenge.return_value = {
        "error": "You played 100 games against other bots today, please wait until tomorrow",
        "ratelimit": {"key": "bot.vsBot.day", "seconds": 7200},
    }
    assert matchmaking.create_challenge("OpponentA", 180, 2, 0, "standard", "rated") == ""
    assert not matchmaking.in_block_list("OpponentA")
    assert matchmaking.next_challenge_delay.duration == seconds(7200)
    assert not matchmaking.should_create_challenge()

    mock_li.challenge.return_value = {
        "error": "You played 100 games against other bots today",
        "ratelimit": {"key": "bot.vsBot.day"},
    }
    assert matchmaking.create_challenge("OpponentB", 180, 2, 0, "standard", "rated") == ""
    assert not matchmaking.in_block_list("OpponentB")
    assert matchmaking.next_challenge_delay.duration == matchmaking.min_wait_time
    assert not matchmaking.should_create_challenge()


def test_normal_challenge_increments_daily_challenges_and_enforces_min_wait_time() -> None:
    """Successful challenges must still increment daily_challenges, escalate min_wait_time, and enforce cooldown."""
    matchmaking, mock_li = make_matchmaking({"allow_matchmaking": True})
    matchmaking.daily_challenges = [Timer(days(1)) for _ in range(49)]
    matchmaking.min_wait_time = seconds(60)
    matchmaking.last_game_ended_delay = Timer(seconds(0))
    mock_li.challenge.return_value = {"id": "chal9999"}

    challenge_id = matchmaking.create_challenge("GoodBot", 180, 2, 0, "standard", "rated")

    assert challenge_id == "chal9999"
    assert len(matchmaking.daily_challenges) == 50
    assert matchmaking.min_wait_time == seconds(120)
    assert matchmaking.next_challenge_delay.duration == seconds(120)
    assert not matchmaking.should_create_challenge()


def test_other_challenge_errors_preserve_daily_accounting_and_blocklist() -> None:
    """Non-bot.vsBot.day API errors should still increment daily_challenges, block the opponent, and enforce min_wait_time."""
    matchmaking, mock_li = make_matchmaking({"allow_matchmaking": True})
    matchmaking.last_game_ended_delay = Timer(seconds(0))
    mock_li.challenge.return_value = {"error": "This user does not accept challenges"}

    challenge_id = matchmaking.create_challenge("ClosedBot", 180, 2, 0, "standard", "rated")

    assert challenge_id == ""
    assert len(matchmaking.daily_challenges) == 1
    assert matchmaking.in_block_list("ClosedBot")
    assert matchmaking.next_challenge_delay.duration == matchmaking.min_wait_time
    assert not matchmaking.should_create_challenge()


def test_persisted_blocklist_survives_restart_and_skips_blocked_bots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Persisted bot.vsBot.day and nobot entries must survive a fresh Matchmaking instance and filter opponents."""
    now = 1_700_000_000.0
    monkeypatch.setattr(time, "time", lambda: now)

    first_mm, first_li = make_matchmaking({"allow_matchmaking": True}, username="SharpBot")
    first_li.challenge.return_value = {
        "error": "CappedBot played 100 games against other bots today",
        "ratelimit": {"key": "bot.vsBot.day", "seconds": 3600},
    }
    first_mm.create_challenge("CappedBot", 180, 2, 0, "standard", "rated")

    first_mm.declined_challenge(
        make_declined_event("SharpBot", "NoBotKeyUser", "noBot", "Declined")
    )
    first_mm.declined_challenge(
        make_declined_event("SharpBot", "NoBotTextUser", "", "This user is not accepting challenges from bots.")
    )

    restarted_mm, restarted_li = make_matchmaking({
        "allow_matchmaking": True,
        "challenge_initial_time": [180],
        "challenge_increment": [2],
        "challenge_days": [None],
        "challenge_variant": "standard",
        "challenge_mode": "rated",
        "rating_preference": "none",
        "opponent_min_rating": 1000,
        "opponent_max_rating": 3000,
        "overrides": {},
    }, username="SharpBot")

    assert restarted_mm.in_block_list("CappedBot")
    assert restarted_mm.in_block_list("NoBotKeyUser")
    assert restarted_mm.in_block_list("NoBotTextUser")
    assert not restarted_mm.in_block_list("GoodBot")
    assert restarted_mm.expiring_block_list["nobotkeyuser"]["expires_at"] == pytest.approx(
        now + NOBOT_BLOCK_TTL.total_seconds()
    )

    def make_bot(name: str) -> UserProfileType:
        return {"username": name, "perfs": {"blitz": {"games": 50, "rating": 2000}}}

    restarted_li.get_online_bots.return_value = [
        make_bot("CappedBot"),
        make_bot("NoBotKeyUser"),
        make_bot("NoBotTextUser"),
        make_bot("GoodBot"),
    ]
    restarted_li.get_public_data.return_value = {"username": "GoodBot", "blocking": False}

    chosen_bot, *_ = restarted_mm.choose_opponent()
    assert chosen_bot == "GoodBot"


def test_persisted_blocklist_automatically_unblocks_and_prunes_expired_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Expired blocklist entries must be pruned on load and automatically unblocked once their TTL passes."""
    current_time = 1_700_000_000.0
    monkeypatch.setattr(time, "time", lambda: current_time)

    blocklist_path = Path(matchmaking_module.matchmaking_blocklist_file_name)
    blocklist_path.write_text(
        json.dumps({
            "ExpiredBot": {"expires_at": current_time - 10, "reason": "bot.vsBot.day"},
            "ActiveBot": {"expires_at": current_time + 600, "reason": "nobot"},
        }),
        encoding="utf-8",
    )

    matchmaking, _mock_li = make_matchmaking({"allow_matchmaking": True})

    assert not matchmaking.in_block_list("ExpiredBot")
    assert matchmaking.in_block_list("ActiveBot")

    persisted_after_load = json.loads(blocklist_path.read_text(encoding="utf-8"))
    assert "expiredbot" not in persisted_after_load
    assert "activebot" in persisted_after_load

    current_time += 601
    assert not matchmaking.in_block_list("ActiveBot")
    persisted_after_expiry = json.loads(blocklist_path.read_text(encoding="utf-8"))
    assert persisted_after_expiry == {}


def test_persisted_blocklist_tolerates_missing_and_corrupt_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing, corrupt, or partially malformed blocklist files must not crash Matchmaking initialization."""
    now = 1_700_000_000.0
    monkeypatch.setattr(time, "time", lambda: now)

    blocklist_path = Path(matchmaking_module.matchmaking_blocklist_file_name)
    assert not blocklist_path.exists()

    mm_missing, _ = make_matchmaking({})
    assert mm_missing.expiring_block_list == {}
    assert not blocklist_path.exists()

    blocklist_path.write_text("{not valid json", encoding="utf-8")
    mm_corrupt, _ = make_matchmaking({})
    assert mm_corrupt.expiring_block_list == {}

    blocklist_path.write_text("[]", encoding="utf-8")
    mm_wrong_root, _ = make_matchmaking({})
    assert mm_wrong_root.expiring_block_list == {}

    blocklist_path.write_text(
        json.dumps({
            "BadEntry": "not-a-dict",
            "BadTimestamp": {"expires_at": "soon", "reason": "nobot"},
            "BoolTimestamp": {"expires_at": True, "reason": "nobot"},
            "ValidBot": {"expires_at": now + 1200, "reason": "bot.vsBot.day"},
        }),
        encoding="utf-8",
    )
    mm_partial, _ = make_matchmaking({})
    assert mm_partial.in_block_list("ValidBot")
    assert not mm_partial.in_block_list("BadEntry")
    assert not mm_partial.in_block_list("BadTimestamp")
    assert not mm_partial.in_block_list("BoolTimestamp")
    persisted = json.loads(blocklist_path.read_text(encoding="utf-8"))
    assert list(persisted.keys()) == ["validbot"]
