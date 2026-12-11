#!/bin/zsh
# Claude Code runs this when it stops to wait for you (permission prompt or waiting for input).
# It does not ring straight away: see hook() in facetime.py. You are called only if you still
# haven't responded 30 minutes later (GOFFY_CALL_AFTER), at most once per 30 minutes
# (GOFFY_CALL_COOLDOWN). What it decided, and why, is logged in call.log.
DIR="${0:A:h}"
exec "$DIR/.venv/bin/python" "$DIR/facetime.py" hook >> "$DIR/call.log" 2>&1
