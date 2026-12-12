"""Challenge other bots."""
import random
import logging
import datetime
import contextlib
import json
import math
import os
import re
import tempfile
import time
from lib import model
from lib.timer import Timer, seconds, minutes, hours, days, years, sec_str
from collections import defaultdict
from collections.abc import Sequence
from lib.lichess import Lichess
from lib.config import Configuration
from typing import Optional, TypedDict, Union
from lib.lichess_types import ChallengeType, UserProfileType, PerfType, EventType, FilterType
MULTIPROCESSING_LIST_TYPE = Sequence[model.Challenge]
DAILY_TIMERS_TYPE = list[Timer]


class ExpiringBlockEntry(TypedDict):
    """Persisted time-bounded matchmaking blocklist entry."""

    expires_at: float
    reason: str


EXPIRING_BLOCKLIST_TYPE = dict[str, ExpiringBlockEntry]

logger = logging.getLogger(__name__)

daily_challenges_file_name = "daily_challenge_times.txt"
matchmaking_blocklist_file_name = "matchmaking_blocklist.json"
timestamp_format = "%Y-%m-%d %H:%M:%S\n"

BOT_VS_BOT_DAY_KEY = "bot.vsBot.day"
OPPONENT_CAP_RETRY_DELAY = seconds(5)
OPPONENT_DAILY_CAP_DEFAULT_TTL = hours(6)
NOBOT_BLOCK_TTL = hours(24)


def read_daily_challenges() -> DAILY_TIMERS_TYPE:
    """Read the challenges we have created in the past 24 hours from a text file."""
    timers: DAILY_TIMERS_TYPE = []
    try:
        with open(daily_challenges_file_name) as file:
            for line in file:
                timers.append(Timer(days(1), datetime.datetime.strptime(line, timestamp_format)))
    except FileNotFoundError:
        pass

    return [timer for timer in timers if not timer.is_expired()]


def write_daily_challenges(daily_challenges: DAILY_TIMERS_TYPE) -> None:
    """Write the challenges we have created in the past 24 hours to a text file."""
    with open(daily_challenges_file_name, "w") as file:
        file.writelines(timer.starting_timestamp(timestamp_format) for timer in daily_challenges)


def _parse_valid_expires_at(value: object, now: float) -> Optional[float]:
    """Return a valid future expiration timestamp as a float, or None if invalid or expired."""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > now:
        return float(value)
    return None


def _parse_expiring_block_entries(raw_data: object, now: float) -> tuple[EXPIRING_BLOCKLIST_TYPE, bool]:
    """Validate raw JSON blocklist data into non-expired entries and report whether anything was pruned."""
    if not isinstance(raw_data, dict):
        logger.warning(f"Ignoring invalid matchmaking blocklist format in {matchmaking_blocklist_file_name}.")
        return {}, False

    entries: EXPIRING_BLOCKLIST_TYPE = {}
    pruned = False
    for username, raw_entry in raw_data.items():
        if not isinstance(username, str) or not username.strip() or not isinstance(raw_entry, dict):
            pruned = True
            continue
        expires_at = _parse_valid_expires_at(raw_entry.get("expires_at"), now)
        if expires_at is None:
            pruned = True
            continue
        raw_reason = raw_entry.get("reason", "")
        reason = raw_reason if isinstance(raw_reason, str) else ""
        key = username.lower()
        existing = entries.get(key)
        if existing is None or expires_at > existing["expires_at"]:
            entries[key] = {"expires_at": expires_at, "reason": reason}
        if key != username or existing is not None:
            pruned = True
    return entries, pruned


def read_expiring_block_list() -> EXPIRING_BLOCKLIST_TYPE:
    """Read non-expired blocklist entries from disk and prune expired entries."""
    try:
        with open(matchmaking_blocklist_file_name, encoding="utf-8") as file:
            raw_data = json.load(file)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, TypeError) as e:
        logger.warning(f"Could not read matchmaking blocklist from {matchmaking_blocklist_file_name}: {e}")
        return {}

    entries, pruned = _parse_expiring_block_entries(raw_data, time.time())
    if pruned:
        write_expiring_block_list(entries)
    return entries


def write_expiring_block_list(entries: EXPIRING_BLOCKLIST_TYPE) -> None:
    """Persist non-expired blocklist entries to disk atomically."""
    now = time.time()
    active_entries: EXPIRING_BLOCKLIST_TYPE = {
        username.lower(): entry
        for username, entry in entries.items()
        if entry["expires_at"] > now
    }
    directory = os.path.dirname(matchmaking_blocklist_file_name) or "."
    tmp_path: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            dir=directory,
            prefix=".matchmaking_blocklist.",
            suffix=".tmp",
            delete=False,
            encoding="utf-8",
        ) as tmp_file:
            tmp_path = tmp_file.name
            json.dump(active_entries, tmp_file, indent=2, sort_keys=True)
        os.replace(tmp_path, matchmaking_blocklist_file_name)
    except OSError as e:
        logger.warning(f"Could not write matchmaking blocklist to {matchmaking_blocklist_file_name}: {e}")
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)


class Matchmaking:
    """Challenge other bots."""

    def __init__(self, li: Lichess, config: Configuration, user_profile: UserProfileType) -> None:
        """Initialize values needed for matchmaking."""
        self.li = li
        self.variants = list(filter(lambda variant: variant != "fromPosition", config.challenge.variants))
        self.matchmaking_cfg = config.matchmaking
        self.user_profile = user_profile
        self.last_challenge_created_delay = Timer(seconds(25))  # Challenges expire after 20 seconds.
        self.last_game_ended_delay = Timer(minutes(self.matchmaking_cfg.challenge_timeout))
        self.last_user_profile_update_time = Timer(minutes(5))

        # Maximum time between challenges, even if there are active games
        self.max_wait_time = minutes(10) if self.matchmaking_cfg.allow_during_games else years(10)
        self.challenge_id = ""
        self.daily_challenges = read_daily_challenges()
        self.min_wait_time = self._calculate_min_wait_time()  # Wait before new challenge to avoid api rate limits.
        self.next_challenge_delay = Timer(self.min_wait_time)
        self.expiring_block_list = read_expiring_block_list()

        # (opponent name, game aspect) --> other bot is likely to accept challenge
        # game aspect is the one the challenged bot objects to and is one of:
        #   - game speed (bullet, blitz, etc.)
        #   - variant (standard, horde, etc.)
        #   - casual/rated
        #   - empty string (if no other reason is given or self.filter_type is COARSE)
        self.challenge_type_acceptable: defaultdict[tuple[str, str], bool] = defaultdict(lambda: True)
        self.challenge_filter = self.matchmaking_cfg.challenge_filter

        for name in self.matchmaking_cfg.block_list:
            self.add_to_block_list(name)

    def should_create_challenge(self) -> bool:
        """Whether we should create a challenge."""
        matchmaking_enabled = self.matchmaking_cfg.allow_matchmaking
        time_has_passed = self.last_game_ended_delay.is_expired()
        challenge_expired = self.last_challenge_created_delay.is_expired() and self.challenge_id
        min_wait_time_passed = self.next_challenge_delay.is_expired()
        if challenge_expired:
            self.li.cancel(self.challenge_id)
            logger.info(f"Challenge id {self.challenge_id} cancelled.")
            self.discard_challenge(self.challenge_id)
            self.show_earliest_challenge_time()
        return bool(matchmaking_enabled and (time_has_passed or challenge_expired) and min_wait_time_passed)

    def _calculate_min_wait_time(self) -> datetime.timedelta:
        """Calculate minimum wait time between challenges based on recent daily challenges."""
        return seconds(60) * ((len(self.daily_challenges) // 50) + 1)

    def _record_challenge_attempt(self) -> None:
        """Record a challenge attempt in daily challenge tracking and start cooldown timers."""
        self.update_daily_challenge_record()
        self.last_challenge_created_delay.reset()
        self.next_challenge_delay = Timer(self.min_wait_time)

    def _parse_ratelimit_seconds(self, response: ChallengeType) -> Optional[datetime.timedelta]:
        """Extract a valid positive ratelimit.seconds duration from a Lichess challenge error response."""
        ratelimit = response.get("ratelimit")
        if not isinstance(ratelimit, dict):
            return None
        raw_seconds = ratelimit.get("seconds")
        if (isinstance(raw_seconds, (int, float))
                and not isinstance(raw_seconds, bool)
                and math.isfinite(raw_seconds)
                and raw_seconds > 0):
            return seconds(float(raw_seconds))
        return None

    def _is_own_bot_daily_limit(self, error_message: str) -> bool:
        """Check whether a bot.vsBot.day error message refers to our own bot rather than the opponent."""
        if not error_message:
            return False
        if re.match(r"^\s*you\b", error_message, re.IGNORECASE):
            return True
        our_username = self.username()
        if not our_username:
            return False
        pattern = rf"(?<![A-Za-z0-9_-]){re.escape(our_username)}(?![A-Za-z0-9_-])"
        return bool(re.search(pattern, error_message, re.IGNORECASE))

    def _handle_bot_vs_bot_day_limit(self, username: str, response: ChallengeType) -> None:
        """Handle a Lichess HTTP 400 bot.vsBot.day response for either our own bot or the opponent."""
        raw_error = response.get("error")
        error_message = raw_error if isinstance(raw_error, str) else ""
        ratelimit_duration = self._parse_ratelimit_seconds(response)

        if self._is_own_bot_daily_limit(error_message):
            backoff_delay = (
                max(OPPONENT_CAP_RETRY_DELAY, ratelimit_duration)
                if ratelimit_duration is not None
                else self.min_wait_time
            )
            self.next_challenge_delay = Timer(backoff_delay)
            logger.warning(f"Own bot hit Lichess daily bot game limit ({error_message}); "
                           f"backing off for {sec_str(backoff_delay)} seconds.")
            self.show_earliest_challenge_time()
            return

        block_ttl = ratelimit_duration if ratelimit_duration is not None else OPPONENT_DAILY_CAP_DEFAULT_TTL
        self.add_to_expiring_block_list(username, block_ttl, reason=BOT_VS_BOT_DAY_KEY)
        self.next_challenge_delay = Timer(OPPONENT_CAP_RETRY_DELAY)
        logger.warning(f"{username} hit Lichess daily bot game limit ({error_message}); "
                       f"blocking for {sec_str(block_ttl)} seconds and retrying another bot in "
                       f"{sec_str(OPPONENT_CAP_RETRY_DELAY)} seconds.")
        self.show_earliest_challenge_time()

    def create_challenge(self, username: str, base_time: int, increment: int, days: int, variant: str,
                         mode: str) -> str:
        """Create a challenge."""
        params: dict[str, Union[str, int, bool]] = {"rated": mode == "rated", "variant": variant}

        if days:
            params["days"] = days
        elif base_time or increment:
            params["clock.limit"] = base_time
            params["clock.increment"] = increment
        else:
            logger.error("At least one of challenge_days, challenge_initial_time, or challenge_increment "
                         "must be greater than zero in the matchmaking section of your config file.")
            return ""

        try:
            response = self.li.challenge(username, params)
            challenge_id = response.get("id", "")
            if challenge_id:
                self._record_challenge_attempt()
                return challenge_id

            ratelimit = response.get("ratelimit")
            if isinstance(ratelimit, dict) and ratelimit.get("key") == BOT_VS_BOT_DAY_KEY:
                self._handle_bot_vs_bot_day_limit(username, response)
                return ""

            self._record_challenge_attempt()
            logger.error(response)
            self.add_to_block_list(username)
            self.show_earliest_challenge_time()
            return ""
        except Exception as e:
            self._record_challenge_attempt()
            logger.warning("Could not create challenge")
            logger.debug(e, exc_info=e)
            self.show_earliest_challenge_time()
            return ""

    def update_daily_challenge_record(self) -> None:
        """
        Record timestamp of latest challenge and update minimum wait time.

        As the number of challenges in a day increase, the minimum wait time between challenges increases.
        0   -  49 challenges --> 1 minute
        50  -  99 challenges --> 2 minutes
        100 - 149 challenges --> 3 minutes
        etc.
        """
        self.daily_challenges = [timer for timer in self.daily_challenges if not timer.is_expired()]
        self.daily_challenges.append(Timer(days(1)))
        self.min_wait_time = self._calculate_min_wait_time()
        write_daily_challenges(self.daily_challenges)

    def perf(self) -> dict[str, PerfType]:
        """Get the bot's rating in every variant. Bullet, blitz, rapid etc. are considered different variants."""
        user_perf: dict[str, PerfType] = self.user_profile["perfs"]
        return user_perf

    def username(self) -> str:
        """Our username."""
        username: str = self.user_profile["username"]
        return username

    def update_user_profile(self) -> None:
        """Update our user profile data, to get our latest rating."""
        if self.last_user_profile_update_time.is_expired():
            self.last_user_profile_update_time.reset()
            with contextlib.suppress(Exception):
                self.user_profile = self.li.get_profile()

    def get_weights(self, online_bots: list[UserProfileType], rating_preference: str, min_rating: int, max_rating: int,
                    game_type: str) -> list[int]:
        """Get the weight for each bot. A higher weights means the bot is more likely to get challenged."""
        def rating(bot: UserProfileType) -> int:
            perfs: dict[str, PerfType] = bot.get("perfs", {})
            perf: PerfType = perfs.get(game_type, {})
            return perf.get("rating", 0)

        if rating_preference == "high":
            # A bot with max_rating rating will be twice as likely to get picked than a bot with min_rating rating.
            reduce_ratings_by = min(min_rating - (max_rating - min_rating), min_rating - 1)
            weights = [rating(bot) - reduce_ratings_by for bot in online_bots]
        elif rating_preference == "low":
            # A bot with min_rating rating will be twice as likely to get picked than a bot with max_rating rating.
            reduce_ratings_by = max(max_rating - (min_rating - max_rating), max_rating + 1)
            weights = [reduce_ratings_by - rating(bot) for bot in online_bots]
        else:
            weights = [1] * len(online_bots)
        return weights

    def avoid_ultra_bullet_clock(self, match_config: Configuration, base_time: int,
                                 increment: int) -> tuple[int, int, bool]:
        """
        Re-roll a timed clock that falls in the ultraBullet range.

        Lichess's challenge API rejects a challenge from a bot account with "Invalid speed" if the
        clock's estimated duration falls in the ultraBullet range, since bots cannot create those
        challenges. Since base_time and increment are drawn independently, re-roll until a valid pairing
        is found instead of sending a request that is guaranteed to be rejected.

        :param match_config: The matchmaking configuration to draw replacement values from.
        :param base_time: The currently chosen base time, in seconds.
        :param increment: The currently chosen increment, in seconds.
        :return: The (possibly re-rolled) base time and increment, and whether they are now valid.
        """
        attempts = 0
        while estimated_game_duration(base_time, increment) < MIN_BOT_CHALLENGE_SECONDS and attempts < 20:
            base_time = random.choice(match_config.challenge_initial_time)
            increment = random.choice(match_config.challenge_increment)
            attempts += 1

        clock_is_valid = estimated_game_duration(base_time, increment) >= MIN_BOT_CHALLENGE_SECONDS
        if not clock_is_valid:
            logger.warning("The matchmaking challenge_initial_time/challenge_increment configuration only "
                            f"produces ultraBullet-speed clocks (estimated duration below {MIN_BOT_CHALLENGE_SECONDS} "
                            "seconds), which Lichess does not allow bots to challenge with. Skipping this "
                            "matchmaking attempt.")
        return base_time, increment, clock_is_valid

    def choose_opponent(self) -> tuple[Optional[str], int, int, int, str, str]:
        """Choose an opponent."""
        override_choice = random.choice(self.matchmaking_cfg.overrides.keys() + [None])
        logger.info(f"Using the {override_choice or 'default'} matchmaking configuration.")
        override = {} if override_choice is None else self.matchmaking_cfg.overrides.lookup(override_choice)
        match_config = self.matchmaking_cfg | override

        variant = self.get_random_config_value(match_config, "challenge_variant", self.variants)
        mode = self.get_random_config_value(match_config, "challenge_mode", ["casual", "rated"])
        rating_preference = match_config.rating_preference

        base_time = random.choice(match_config.challenge_initial_time)
        increment = random.choice(match_config.challenge_increment)
        days = random.choice(match_config.challenge_days)

        play_correspondence = [bool(days), not bool(base_time or increment)]
        if random.choice(play_correspondence):
            base_time = 0
            increment = 0
        else:
            days = 0

        if not days:
            base_time, increment, clock_is_valid = self.avoid_ultra_bullet_clock(match_config, base_time, increment)
            if not clock_is_valid:
                return None, base_time, increment, days, variant, mode

        game_type = game_category(variant, base_time, increment, days)

        min_rating = match_config.opponent_min_rating
        max_rating = match_config.opponent_max_rating
        rating_diff = match_config.opponent_rating_difference
        bot_rating = self.perf().get(game_type, {}).get("rating", 0)
        if rating_diff is not None and bot_rating > 0:
            min_rating = bot_rating - rating_diff
            max_rating = bot_rating + rating_diff
        logger.info(f"Seeking {game_type} game with opponent rating in [{min_rating}, {max_rating}] ...")

        def is_suitable_opponent(bot: UserProfileType) -> bool:
            perf = bot.get("perfs", {}).get(game_type, {})
            return (bot["username"] != self.username()
                    and not self.in_block_list(bot["username"])
                    and perf.get("games", 0) > 0
                    and min_rating <= perf.get("rating", 0) <= max_rating)

        online_bots = self.li.get_online_bots()
        online_bots = list(filter(is_suitable_opponent, online_bots))

        def ready_for_challenge(bot: UserProfileType) -> bool:
            aspects = [variant, game_type, mode] if self.challenge_filter == FilterType.FINE else []
            return all(self.should_accept_challenge(bot["username"], aspect) for aspect in aspects)

        ready_bots = list(filter(ready_for_challenge, online_bots))
        online_bots = ready_bots or online_bots
        bot_username = None
        weights = self.get_weights(online_bots, rating_preference, min_rating, max_rating, game_type)

        try:
            bot = random.choices(online_bots, weights=weights)[0]
            bot_profile = self.li.get_public_data(bot["username"])
            if bot_profile.get("blocking"):
                self.add_to_block_list(bot["username"])
            else:
                bot_username = bot["username"]
        except Exception:
            if online_bots:
                logger.exception("Error:")
            else:
                logger.error("No suitable bots found to challenge.")

        return bot_username, base_time, increment, days, variant, mode

    def get_random_config_value(self, config: Configuration, parameter: str, choices: list[str]) -> str:
        """Choose a random value from `choices` if the parameter value in the config is `random`."""
        value: str = config.lookup(parameter)
        return value if value != "random" else random.choice(choices)

    def challenge(self, active_games: set[str], challenge_queue: MULTIPROCESSING_LIST_TYPE, max_games: int) -> None:
        """
        Challenge an opponent.

        :param active_games: The games that the bot is playing.
        :param challenge_queue: The queue containing the challenges.
        :param max_games: The maximum allowed number of simultaneous games.
        """
        max_games_for_matchmaking = max_games if self.matchmaking_cfg.allow_during_games else min(1, max_games)
        game_count = len(active_games) + len(challenge_queue)
        if (game_count >= max_games_for_matchmaking
                or (game_count > 0 and self.last_challenge_created_delay.time_since_reset() < self.max_wait_time)
                or not self.should_create_challenge()):
            return

        logger.info("Challenging a random bot")
        self.update_user_profile()
        bot_username, base_time, increment, days, variant, mode = self.choose_opponent()
        logger.info(f"Will challenge {bot_username} for a {variant} game.")
        challenge_id = self.create_challenge(bot_username, base_time, increment, days, variant, mode) if bot_username else ""
        logger.info(f"Challenge id is {challenge_id if challenge_id else 'None'}.")
        self.challenge_id = challenge_id

    def discard_challenge(self, challenge_id: str) -> None:
        """
        Clear the ID of the most recent challenge if it is no longer needed.

        :param challenge_id: The ID of the challenge that is expired, accepted, or declined.
        """
        if self.challenge_id == challenge_id:
            self.challenge_id = ""

    def game_done(self) -> None:
        """Reset the timer for when the last game ended, and prints the earliest that the next challenge will be created."""
        self.last_game_ended_delay.reset()
        self.show_earliest_challenge_time()

    def show_earliest_challenge_time(self) -> None:
        """Show the earliest that the next challenge will be created."""
        if self.matchmaking_cfg.allow_matchmaking:
            postgame_timeout = self.last_game_ended_delay.time_until_expiration()
            time_to_next_challenge = self.next_challenge_delay.time_until_expiration()
            time_left = max(postgame_timeout, time_to_next_challenge)
            earliest_challenge_time = datetime.datetime.now() + time_left
            challenges = "challenge" + ("" if len(self.daily_challenges) == 1 else "s")
            logger.info(f"Next challenge will be created after {earliest_challenge_time.strftime('%X')} "
                        f"({len(self.daily_challenges)} {challenges} in last 24 hours)")

    def add_to_block_list(self, username: str) -> None:
        """Add a bot to the blocklist."""
        self.add_challenge_filter(username, "")

    def add_to_expiring_block_list(self, username: str, ttl: datetime.timedelta, reason: str = "") -> None:
        """Add a bot to the persisted expiring blocklist for the given duration."""
        ttl_seconds = ttl.total_seconds()
        if not username or ttl_seconds <= 0:
            return
        now = time.time()
        self.expiring_block_list = {
            name: entry for name, entry in self.expiring_block_list.items() if entry["expires_at"] > now
        }
        key = username.lower()
        expires_at = now + ttl_seconds
        existing = self.expiring_block_list.get(key)
        if existing is None or expires_at > existing["expires_at"]:
            self.expiring_block_list[key] = {"expires_at": expires_at, "reason": reason}
        write_expiring_block_list(self.expiring_block_list)

    def _is_in_expiring_block_list(self, username: str) -> bool:
        """Check whether a bot currently has a non-expired entry in the expiring blocklist."""
        key = username.lower()
        entry = self.expiring_block_list.get(key)
        if entry is None:
            return False
        if entry["expires_at"] <= time.time():
            del self.expiring_block_list[key]
            write_expiring_block_list(self.expiring_block_list)
            return False
        return True

    def in_block_list(self, username: str) -> bool:
        """Check if an opponent is in the block list to prevent future challenges."""
        return not self.should_accept_challenge(username, "")

    def add_challenge_filter(self, username: str, game_aspect: str) -> None:
        """
        Prevent creating another challenge when an opponent has decline a challenge.

        :param username: The name of the opponent.
        :param game_aspect: The aspect of a game (time control, chess variant, etc.)
        that caused the opponent to decline a challenge. If the parameter is empty,
        that is equivalent to adding the opponent to the block list.
        """
        self.challenge_type_acceptable[(username, game_aspect)] = False

    def should_accept_challenge(self, username: str, game_aspect: str) -> bool:
        """
        Whether a bot is likely to accept a challenge to a game.

        :param username: The name of the opponent.
        :param game_aspect: A category of the challenge type (time control, chess variant, etc.) to test for acceptance.
        If game_aspect is empty, this is equivalent to checking if the opponent is in the block list.
        """
        if not game_aspect and self._is_in_expiring_block_list(username):
            return False
        return self.challenge_type_acceptable[(username, game_aspect)]

    def accepted_challenge(self, event: EventType) -> None:
        """
        Set the challenge id to an empty string, if the challenge was accepted.

        Otherwise, we would attempt to cancel the challenge later.
        """
        self.discard_challenge(event["game"]["id"])

    def declined_challenge(self, event: EventType) -> None:
        """
        Handle a challenge that was declined by the opponent.

        Depends on whether `FilterType` is `NONE`, `COARSE`, or `FINE`.
        """
        challenge = model.Challenge(event["challenge"], self.user_profile)
        opponent = challenge.challenge_target
        reason = event["challenge"].get("declineReason", "")
        logger.info(f"{opponent} declined {challenge}: {reason}")
        self.discard_challenge(challenge.id)
        if not challenge.from_self or self.challenge_filter == FilterType.NONE:
            return

        reason_key = event["challenge"].get("declineReasonKey", "").lower()
        if reason_key == "nobot" or "not accepting challenges from bots" in reason.lower():
            self.add_to_expiring_block_list(opponent.name, NOBOT_BLOCK_TTL, reason="nobot")
            logger.info(f"Will not challenge {opponent} to another game for {sec_str(NOBOT_BLOCK_TTL)} seconds (nobot).")
            self.show_earliest_challenge_time()
            return

        mode = "rated" if challenge.rated else "casual"
        decline_details: dict[str, str] = {"generic": "",
                                           "later": "",
                                           "nobot": "",
                                           "toofast": challenge.speed,
                                           "tooslow": challenge.speed,
                                           "timecontrol": challenge.speed,
                                           "rated": mode,
                                           "casual": mode,
                                           "standard": challenge.variant,
                                           "variant": challenge.variant}

        if reason_key not in decline_details:
            logger.warning(f"Unknown decline reason received: {reason_key}")
        game_problem = decline_details.get(reason_key, "") if self.challenge_filter == FilterType.FINE else ""
        self.add_challenge_filter(opponent.name, game_problem)
        logger.info(f"Will not challenge {opponent} to another {game_problem}".strip() + " game.")

        self.show_earliest_challenge_time()


MIN_BOT_CHALLENGE_SECONDS = 30
"""Lichess classifies a clock whose estimated duration is below this as "ultraBullet". A bot account is
not allowed to create ultraBullet challenges via the challenge API, which Lichess rejects with a 400
"Invalid speed" error."""


def estimated_game_duration(base_time: int, increment: int) -> int:
    """
    Estimate a timed game's duration in seconds, the way Lichess does for speed classification.

    :param base_time: The base time in seconds.
    :param increment: The increment in seconds.
    :return: The estimated game duration in seconds.
    """
    return base_time + increment * 40


def game_category(variant: str, base_time: int, increment: int, days: int) -> str:
    """
    Get the game type (e.g. bullet, atomic, classical). Lichess has one rating for every variant regardless of time control.

    :param variant: The game's variant.
    :param base_time: The base time in seconds.
    :param increment: The increment in seconds.
    :param days: If the game is correspondence, we have some days to play the move.
    :return: The game category.
    """
    if variant != "standard":
        return variant
    if days:
        return "correspondence"

    game_duration = estimated_game_duration(base_time, increment)
    speed_thresholds = ((MIN_BOT_CHALLENGE_SECONDS, "ultraBullet"), (179, "bullet"), (479, "blitz"), (1499, "rapid"))
    for threshold, speed in speed_thresholds:
        if game_duration < threshold:
            return speed
    return "classical"
