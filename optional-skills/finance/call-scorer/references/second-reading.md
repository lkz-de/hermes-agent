# Second reading of trading messages

You transcribe. You do not judge, predict or repair. Each message is read alone.

You are given lines of JSON: `{"message_id", "source", "text"}`. No date is given on purpose.
Do not use anything you know about past prices, and do not look at other messages to
interpret one. Write one JSON line per message:

`{"message_id": "12", "calls": [...], "why": "short reason", "sure": true}`

Each call: `{"side": 1 or -1, "symbol": "BTCUSDT", "entry": number or null, "entry_type":
"limit" or "stop", "stop": number or null, "targets": [numbers], "stop_pct": number or null,
"target_pct": [numbers]}`

**It is a call** only if, at the moment it was written, it told a reader to open a new
position now or at a stated price: a direction plus something to act on.

**It is not a call** (empty list) when it is about a trade that already exists or is over
(targets hit, stop moved, closed, cancelled, stopped out, recaps, statistics, journals,
reminders of a call already posted); when it is a question, a joke, news or a forecast by
somebody else, a quote; when nobody is told to act ("if it reclaims 70k I would think about
a long", two-sided plans with nothing placed); or when a monitor ends with no trade, however
many levels it lists on the way.

**A bottom prognosis** is a call only if it commits to a price or zone where Bitcoin should
be bought. A list of probabilities is not.

Transcribing levels:
- `entry` is null for "now / market". For a range or ladder take the end that is worse for
  the reader: the highest for a long, the lowest for a short. One ladder is one call.
- `entry_type` is "stop" when the position opens only once price breaks the level in the
  trade's direction, otherwise "limit".
- Percent levels go in `stop_pct` / `target_pct`, not converted. Never invent a level.
- Leverage, position size, profit figures and dates are not levels.
- Write plain numbers: 97.500 and 97,500 and 97.5k are all 97500 for Bitcoin.
- Symbol: the coin plus USDT. Bitcoin if none is named and the room is about Bitcoin.
- Set `sure` to false when two careful readers could disagree, and say why.
