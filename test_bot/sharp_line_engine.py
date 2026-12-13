"""A minimal UCI engine used to test the Sharp Margin "Sharp line chosen" info string handling."""
import sys

mode = "matching"
for arg in sys.argv[1:]:
    if arg.startswith("--mode="):
        mode = arg.split("=", 1)[1]

assert input() == "uci"


def send_command(command: str) -> None:
    """Send UCI commands to lichess-bot without output buffering."""
    print(command, flush=True)  # noqa: T201 (print() found)


send_command("id name SharpLineTestEngine")
send_command("id author lichess-bot tests")
send_command("uciok")

while True:
    command, *_ = input().split()
    if command == "quit":
        break
    elif command == "isready":
        send_command("readyok")
    elif command == "go":
        if mode in ("matching", "mismatched"):
            send_command("info string Sharp line chosen: e2e4 (eval: -37) -> e7e5 | Alternatives: g1f3 (-37)")
        if mode in ("matching", "mismatched", "alternatives_only"):
            send_command("info string Other sharp lines available: g1f3 -> e7e5")
        bestmove = "d2d4" if mode == "mismatched" else "e2e4"
        send_command(f"bestmove {bestmove}")
