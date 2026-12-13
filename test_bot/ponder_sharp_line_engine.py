"""A minimal UCI engine used to test that a cancelled ponder search's stray output doesn't leak into the next search."""
assert input() == "uci"


def send_command(command: str) -> None:
    """Send UCI commands to lichess-bot without output buffering."""
    print(command, flush=True)  # noqa: T201 (print() found)


send_command("id name PonderSharpLineTestEngine")
send_command("id author lichess-bot tests")
send_command("option name Ponder type check default false")
send_command("uciok")

real_search_count = 0

while True:
    command, *rest = input().split()
    if command == "quit":
        break
    elif command == "isready":
        send_command("readyok")
    elif command == "go":
        if "ponder" in rest:
            # Wait for the "stop" (cancelled, prediction missed) or "ponderhit" (prediction confirmed) that ends
            # the ponder search, simulating a stray info string the engine emits while winding down.
            if input().strip() == "stop":
                send_command("info string Sharp line chosen: g1f3 (eval: -37) -> b8c6 | Alternatives: d2d4 (-37)")
            send_command("bestmove e7e5")
        elif real_search_count == 0:
            real_search_count = 1
            send_command("bestmove e2e4 ponder e7e5")
        else:
            real_search_count += 1
            send_command("bestmove g1f3")
