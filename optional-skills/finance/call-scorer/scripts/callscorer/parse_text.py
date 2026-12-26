"""Turn the text of ONE message into trading-call pieces. Pure rules: no prices, no database,
no other message, no clock, no language model. The same text always gives the same result.

Conventions, fixed in advance:
- Entry range or ladder is ONE call, entered at the end that is WORSE for the follower (long:
  highest price, short: lowest price). A stop range uses the end further away (bigger loss).
- "now / market / jetzt / sofort" = market entry, even when a current price is printed next to it.
  Any other printed entry price = limit order at that price.
- "Long above X", "Short on a break of X", "buy stop X" = stop entry (entry_type "stop").
- No entry price but a stop or target = market entry.
- A stop is only used when the text states one. Nothing is invented.
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import math
import re

nan = math.nan
I = re.IGNORECASE

# ---------------------------------------------------------------- coins
COINS = {"BTC": "BTC", "XBT": "BTC", "BITCOIN": "BTC", "ETH": "ETH", "ETHEREUM": "ETH", "ETHER": "ETH",
         "SOLANA": "SOL", "RIPPLE": "XRP", "DOGECOIN": "DOGE", "CARDANO": "ADA"}
COINS.update({c: c for c in ("SOL XRP DOGE ADA BNB AVAX LINK DOT LTC BCH MATIC POL TRX SUI APT ARB OP ATOM NEAR "
                             "INJ PEPE SHIB TON UNI AAVE FIL ETC HBAR ICP XLM XMR KAS TIA SEI WIF BONK FET RNDR "
                             "RENDER TAO HYPE JUP ENA ONDO LDO MKR CRV").split()})
_AMBIG = {"LINK", "DOT", "OP", "NEAR", "TON", "POL", "UNI", "ETC", "CRV", "HYPE", "SOL", "RENDER", "ONDO", "ICP", "ETHER"}
_coin_words = "|".join(sorted(COINS, key=len, reverse=True))
COIN_RE = re.compile(
    rf"(?<![A-Za-z0-9])[$#]?(?:(?P<w>{_coin_words})(?:\s?[/\-_]?\s?(?:USDT|USDC|USD|EUR|PERP)(?:\.P|[-_]?PERP)?)?"
    rf"|(?P<pair>[A-Za-z]{{2,10}})[/\-_]?(?:USDT|USDC|USD|PERP)(?:\.P|[-_]?PERP)?"
    rf"|(?<=[$#])(?P<tag>[A-Z]{{2,8}}))(?![A-Za-z0-9])", I)
_NOT_COIN = {"TP", "SL", "LONG", "SHORT", "BUY", "SELL", "ENTRY", "STOP", "TARGET", "SIGNAL", "CRYPTO", "TRADING",
             "SETUP", "SCALP", "SWING", "USDT", "USD", "USDC", "EUR", "IN", "AT", "PER", "K"}


def find_coins(text):
    """[(position, coin)] in order."""
    out = []
    for m in COIN_RE.finditer(text):
        raw = m.group("w") or m.group("pair") or m.group("tag")
        up = raw.upper()
        if up in _NOT_COIN or (m.group("tag") and raw != up):
            continue
        if m.group("w") and up in _AMBIG and raw != up:      # "link", "near": ordinary words
            continue
        out.append((m.start(), COINS.get(up, up)))
    return out


# ---------------------------------------------------------------- numbers
BIG = {"BTC", "ETH", "BCH", "MKR", "BNB"}   # coins where 1.234 / 1,234 means one thousand and something
NUM = re.compile(
    r"(?<![\w.,])[$€]?\s?(?P<n>\d{1,3}(?:[.,'’\u00a0\u202f]\d{3})+(?:[.,]\d{1,2})?(?!\d)|\d+(?:[.,]\d+)?)"
    r"\s?(?P<u>k|tsd\.?|%|prozent|percent)?(?!\w)(?![.,]\d)", I)


def parse_number(s, k=False, coin="BTC"):
    """Read 97.500 / 97,500 / 97500.5 / 97'500 / 97,5k. -> (value, unsure)"""
    s = re.sub(r"['’\u00a0\u202f\s]", "", s)
    seps = [c for c in s if c in ".,"]
    unsure = False
    if len(set(seps)) == 2:                      # both used: the last one is the decimal mark
        dec = seps[-1]
        s = s.replace("," if dec == "." else ".", "").replace(dec, ".")
    elif len(seps) > 1:
        head, _, tail = s.rpartition(seps[0])
        s = head.replace(seps[0], "") + (tail if len(tail) == 3 else "." + tail)
    elif seps:
        a, b = s.split(seps[0])
        if len(b) == 3 and a.lstrip("0") and len(a) <= 3 and not k and coin in BIG:
            s = a + b
        else:
            unsure = len(b) == 3 and a.lstrip("0") != "" and not k and seps[0] == ","
            s = a + "." + b
    v = float(s)
    if k:
        v *= 1000
    elif coin == "BTC" and 10 <= v < 1000:       # "long 97.5 sl 95": thousands left out
        v *= 1000
    elif coin == "ETH" and v < 20:
        v *= 1000
    if coin == "BTC" and v < 5000:
        unsure = True
    return round(v, 10), unsure


_UNIT_MIN = [(r"m|min|mins|minutes?|minuten?", 1), (r"h|hr|hrs|hours?|std\.?|stunden?", 60),
             (r"d|days?|tage?n?", 1440), (r"w|wk|weeks?|wochen?", 10080), (r"months?|monate?n?", 43200)]
_UNIT = "|".join(u for u, _ in _UNIT_MIN)


def _minutes(num, unit):
    for u, f in _UNIT_MIN:
        if re.fullmatch(u, unit, I):
            return int(float(num.replace(",", ".")) * f)


_DUR = rf"(\d+(?:[.,]\d+)?)\s?(?:(?:[-–]|to|bis)\s?(\d+(?:[.,]\d+)?)\s?)?-?({_UNIT})(?!\w)"
HOLD_RE = re.compile(rf"(?:\bhold(?:ing)?(?:\s(?:time|period))?|haltedauer|\bhalten|haltezeit|zeithorizont|\bhorizont?|"
                     rf"exit after|time\s?-?stop|zeit-?stop|max(?:imal|\.)?\s(?:hold|haltedauer|dauer))(?:max\.|ca\.|min\.|[^\d\n.;]){{0,20}}{_DUR}", I)
VALID_RE = re.compile(rf"(?:\bvalid|gültig|gueltig|\bgilt|not filled (?:with)?in|nicht gefüllt (?:in|innerhalb)|"
                      rf"(?:order|limit) (?:good )?for)(?:max\.|ca\.|min\.|[^\d\n.;]){{0,20}}{_DUR}", I)


def _duration(rx, text):
    m = rx.search(text)
    return _minutes(m.group(2) or m.group(1), m.group(3)) if m else 0


IDX = r"(?:\s?#?[1-9](?!\d|[.,]\d|\s?%|\s?k\b|/\d))?"
_TF = r"(?:m|min|mins|minutes?|minuten?|h|hr|hrs|hours?|std|stunden?|d|days?|tage?n?|w|weeks?|wochen?|monate?n?|months?|uhr|j|years?|jahre?n?|s|sec|sek\w*)"
MASKS = [re.compile(r, I) for r in (
    r"https?://\S+", r"<[@#:][^>\s]*>", r"\b\d{12,}\b",
    r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:[.,]\d+)?Z?)?",
    r"\b(?:0?[1-9]|[12]\d|3[01])\.(?:0?[1-9]|1[0-2])\.(?:20\d\d|\d\d(?!\d))?(?!\d)",
    r"\b(?:0?[1-9]|1[0-2])/(?:0?[1-9]|[12]\d|3[01])/(?:20\d\d|2\d)\b",
    r"\b\d{1,2}:\d{2}(?::\d{2})?(?:\s?(?:am|pm))?\b",
    r"\b(?:jan|feb|mar|mär|apr|may|mai|jun|jul|aug|sep|oct|okt|nov|dec|dez)\w*\.?\s\d{1,2}(?:,?\s20\d\d)?\b(?![.,]\d|\s?k)",
    r"\b20[2-3]\d\b(?![.,]\d|\s?(?:\$|usd|k\b))",
    r"\b(?:leverage|lev\.?|hebel(?:faktor)?|cross|isolated|isoliert)\b[\s:=-]{0,3}(?:cross|isolated|isoliert|max\.?|von)?[\s:=]{0,2}\d{1,3}(?![\d.,]*\d|\s?k)\s?(?:x|er|fach)?\b",
    r"(?<![\w.,])\d{1,3}(?:[.,]\d)?\s?(?:x?\s?[-–/]\s?\d{1,3}\s?)?[x×](?!\w)", r"(?<!\w)[x×]\s?\d{1,3}(?![\w.,]*\d)(?!\w)",
    r"\b\d{1,3}\s?-?(?:er[\s-]hebel|fach\w*)\b",
    rf"\b\d{{1,3}}\s?-\s?\d{{1,3}}\s?{_TF}\b", rf"(?<![\w.,])\d{{1,3}}(?:[.,]\d)?[\s-]?{_TF}\b",
    r"\b(?:ema|sma|ma|wma|rsi|atr|adx|vwap|bb|stoch\w*)[\s(_-]{0,2}\d{1,3}\b\)?(?!\s?k\b)(?![.,]\d)",
    r"\b(?:r\s?[:/]\s?r|crv|rr|risk[\s/-]reward|chance[\s-]risiko\w*)\b[\s:=~]*\d+(?:[.,]\d+)?(?:\s?[:/]\s?\d+(?:[.,]\d+)?)?r?\b",
    r"\b1\s?:\s?\d(?:[.,]\d+)?\b", r"(?<![\w.,])\d(?:[.,]\d+)?\s?R\b",
    r"(?<![\w.,/])\d{1,3}\s?/\s?(?:10|100)\b(?!\s?k|[.,/]\d)",
    r"(?:#|\bnr\.?\s?|\bno\.\s?|\bsignal\s|\btrade\s|\bsetup\s|\bcall\s|\bidee\s)#?\d{1,4}\b(?!\s?k|\s?[-–/]\s?\d)(?![.,]\d)",
    r"(?<![\w.,])\d{1,2}(?:[.,]\d+)?\s?(?:btc|bitcoin|eth|sol|contracts?|kontrakte?|coins?|lots?)\b",
    r"\b\d+(?:[.,]\d+)?\s?(?:mio|mrd|mn|bn|million\w*|billion\w*|milliard\w*|sats?|bps|b)\b\.?",
    r"\b\d+(?:st|nd|rd|th)\b",
)]
_ENUM = re.compile(r"(?m)^(\s*[-•*]?\s*)(\d{1,2}[.)]|[1-9]\ufe0f?\u20e3|\(\d{1,2}\))(?=\s)")


def mask(text):
    """Blank out every number that is certainly not a price. Length and positions stay the same."""
    t = re.sub(r"[*`\"“”„|_]", " ", text)
    t = _ENUM.sub(lambda m: m.group(1) + " " * len(m.group(2)), t)
    for r in MASKS:
        t = r.sub(lambda m: " " * len(m.group()), t)
    return t


# ---------------------------------------------------------------- direction words
LONG_W = re.compile(
    r"(?<![\w/])(?<!as )(?<!so )(?<!too )(?<!how )(?<!very )(?<!before )(?:go(?:ing)?\slong|"
    r"long(?:en|e|ing|-?einstieg|-?setup|-?signal|-?position|-?entry|-?trade|-?idee|-?call)?"
    r"(?![\s-]?(?:term|time|run|way|lived|standing|as\b|before|ago|liquid|squeeze|ratio|side|wick|lasting|awaited|frist))|"
    r"buy(?!\s(?:side|volume|pressure|delta|imbalance|liquidity|interest|orders|walls?|the rumou?r))|"
    r"(?:buying(?=\s(?:btc|bitcoin|spot|here)\b)|(?:scooping|scoop|loading|load|picking|pick)\sup)|accumulat(?:e|ing)|akkumulier(?:e|en)|bid(?=\s\W?\d)|bidding(?=\s\w*\s?\W?\d)|(?:enter|entering|opening|open|adding|add|loading)\slongs|kaufen|kaufe|kauf(?:signal|order)?|einkaufen|nachkaufen)(?!\w)", I)
SHORT_W = re.compile(
    r"(?<![\w/])(?:go(?:ing)?\sshort|short(?:en|e|ing|-?einstieg|-?setup|-?signal|-?position|-?entry|-?trade|-?idee|-?call)?"
    r"(?![\s-]?(?:term|time|squeeze|liquid|covering|lived|frist|ratio|interest|while))|"
    r"(?:enter|entering|opening|open|adding|add|loading)\sshorts|sell(?![\s-]?off)(?!\s(?:side|volume|pressure|delta|imbalance|liquidity|interest|orders|walls?|the news))|verkaufen|verkaufe|verkauf(?:ssignal|sorder)?|leerverkauf(?:en)?)(?!\w)", I)
WEAK_W = re.compile(
    r"(?<!\w)(?:longs|shorts|longed|shorted|buys|sells|bought|sold|(?:buying|selling)|sell[\s-]?off|kauft|gekauft|verkauft|"
    r"buyers|sellers|bullish|bearish|bullisch|bärisch|short squeeze|long squeeze)(?!\w)", I)
SELL_ONLY = re.compile(r"sell|verkauf", I)
BUY_ONLY = re.compile(r"buy|kauf|scoop|load|pick|accum|akku|bid", I)
BOTTOM_W = re.compile(r"\b(?:bottom(?:s|ing|ed)?(?:\s?(?:zone|range|area|prognosis|forecast|target))?|boden(?:bildung|prognose|zone|bereich)?|"
                      r"tiefpunkt|tiefs?t?(?:stand)?|zyklustief|cycle\slow|talsohle)(?!\w)", I)

# ---------------------------------------------------------------- field labels
_ARROW = r"→|->|=>|➡\ufe0f?"
LABELS = [(k, re.compile(r, I)) for k, r in [
    ("trigger", r"\b(?:(?:buy|sell)[\s-]stop(?:[\s-](?:limit|order))?(?![\s-]?loss)|stop[\s-](?:buy|sell|entry)(?:[\s-](?:order|limit))?|stop-limit|trigger(?:preis|price)?|auslöser)(?!\w)"),
    ("hard", r"\b(?:no|without|ohne|kein(?:en)?|mental)\s(?:hard\s|fixed\s|festen\s)?(?:stop\s?-?\s?loss|stopp?|sl)\b"),
    ("target", r"\b(?:hold(?:ing)?|halten|halte)\s(?:to|till|until|bis)\b|\blooking\sfor(?=\s\W?\d)"),
    ("stop", r"\b(?:(?:i['’]m\s|we['’]re\s)?(?:out|(?:will\s)?cut(?:ting)?(?:\sit)?|bail(?:ing)?|exit|raus)\s(?:if|on|under|below|above|over|unter|über|wenn)\b(?:\s(?:we|it|price|btc|er|es|wir)\b)?(?:\s(?:lose[sn]?|loss|break\w*|below|above|under|over|closes?|unter|über)\b)*|(?:will\s)?cut\sat|risk(?:ing)?\s(?:to|down to|up to)(?=\s\W?\d)|stopp?(?:kurs|marke|preis))(?!\w)"),
    ("target", r"\b(?:aim(?:ing)?\s(?:for|at)|ey(?:e|ing|eing)|upside|tak(?:e|ing)\sprofits?\s(?:around|near|at|bei|um))\b"),
    ("stop", r"\b(?:stop\s?-?\s?loss(?:es)?|stops?|stopp|sl|s/l|invalid\w*|ungültig\w*|absicherung|verlustbegrenzung|protection)" + IDX + r"(?![a-zäöü])"),
    ("target", r"\b(?:t/?ps?|targets?|take[\s-]?profits?|(?:kurs|gewinn|preis)?ziele?n?|gewinnmitnahmen?|pt|exit(?=\s?(?:targets?|:)))(?:-?zone)?" + IDX + r"(?![a-zäöü])"),
    ("target", r"\b(?:t[1-9]|richtung|towards?|aim(?:ing)?\s(?:for|at)|heading\sto|up\sto|down\sto|bis\sauf|läuft\s(?:bis|auf)|expect\w*|erwarte\w*)(?!\w)"),
    ("target", _ARROW),
    ("entry", r"\b(?:entr(?:y|ies)|einstiege?s?|(?:buy|sell|entry|kauf|einstiegs|verkaufs)[\s-]?(?:zone|bereich|area|range|preis)|limits?|zone|bereich|ladder|leiter|re-?entry|📍)(?:[\s-]?(?:zone|price|area|range|order|preis|limit|bereich|point))?" + IDX + r"(?![a-zäöü])"),
    ("add", r"\b(?:dca|nachkauf\w*|add(?:ing)?(?:\smore)?\sat|2nd entry|second entry|zweiter einstieg)" + IDX + r"(?!\w)"),
    ("target", r"🎯(?=\s*[$€~]?\d)"),
    ("stop", r"(?:🛑|⛔|❌)(?=\s*[$€~]?\d)"),
    ("entry", r"\b(?:in\s(?:at|@)|avg\.?|average|filled\sat)(?=\s\W?\d)"), ("target", r"\b(?:out\sat(?=\s\W?\d)|out(?=\s?[:=]\s?\W?\d)|exit\s(?:near|at|around)(?=\s\W?\d))"), ("entry", r"\bin(?=\s?[:=]\s?[$€]?\d)"),
    ("entry", r"(?<![\w/])e(?=\s?[:=]\s?[$€]?\d)"), ("stop", r"(?<![\w/])s(?=\s?[:=]\s?[$€]?\d)"), ("target", r"(?<![\w/:])t(?=\s?[:=]\s?[$€]?\d)"),
    ("price", r"\b(?:price|kurs|preis|current(?:ly)?|aktuell\w*|spot|mark|last|trading\sat|trades\sat|steht\sbei|notiert\w*)\b"),
    ("hard", r"\b(?:risk\w*|risiko\w*|rsi|macd|cvd|oi|open\sinterest|funding|vol(?:ume|umen)?|score|konfidenz|confidence|conf|strength|stärke|prob\w*|wahrscheinlichkeit\w*|chance|size|größe|positionsgr\w*|margin|pnl|roi|balance|kapital|capital|account|konto|atr|adx|spread|volatil\w*|change|veränderung|fear|greed|dominan\w*|profit|gewinn|loss|fee\w*|gebühr\w*|quality|qualität|rating|id)\b"),
    ("soft", r"\b(?:leverage|hebel|supports?|resistances?|widerst\w*|unterst\w*|ema|sma|vwap|fib\w*|high|low|hoch|tief|liq\w*|ath|poc|range|level|marke|break\w*|ausbruch|pivot|hold(?:s|ing)?|hält|halten|cme|gap|above|below|over|under|über|unter|ober\w*|darüber|darunter|then|danach|alternativ\w*|scenario|szenario|avoid)\b"),
]]
MARKET_RE = re.compile(r"\b(?:market(?!['’]s|\s?(?:cap|structure|maker|open|close|is|looks|sentiment|update|overview|analysis|conditions?|price\s?action))|markt(?!\s?(?:ist|struktur|lage|sieht))|cmp|current price|aktueller kurs|aktuelle[nm] (?:kurs|preis)|now|jetzt|sofort|instant(?:ly)?|right here|hier rein|at spot|immediately|marktpreis|bestens)\b", I)
LIMIT_W = re.compile(r"\blimits?\b", I)
_SENT = re.compile(r"[.!?](?=\s+\D|\s*$)|\n|;")
_GLUE = re.compile(r"^(?:[\s,/&|;+()\[\]<>~≈$€@:=\-–—•✅🎯📍\ufe0f\u20e3]|\d{1,2}\s*[.)]|→|->|\b(?:und|and|then|dann|bis|to|or|oder|sowie|bei|at|ca\.?|usdt?|usd|dollar|eur|final|partial)\b)*$", I)
_RANGE = re.compile(r"^[\s$€]*(?:-|–|—|bis|to|~|und|and|/)[\s$€]*$", I)
_UP = r"\b(?:above|over|über|oberhalb|break\w*|ausbruch\w*|durchbruch|bricht|reclaim\w*|bruch)\b"
_DOWN = r"\b(?:below|under|unter|unterhalb|break\w*|bruch|bricht|durchbruch|loss of|los(?:e|es|ing))\b"


@dataclass
class Fields:
    entries: list = field(default_factory=list)
    stops: list = field(default_factory=list)
    targets: list = field(default_factory=list)
    stop_pct: list = field(default_factory=list)
    target_pct: list = field(default_factory=list)
    ref: list = field(default_factory=list)
    bottoms: list = field(default_factory=list)
    trigger: bool = False
    flags: list = field(default_factory=list)

    def any(self):
        return bool(self.entries or self.stops or self.targets or self.stop_pct or self.target_pct)


def _plain(s):
    return float(s.replace(",", ".")) if len(re.findall("[.,]", s)) < 2 else nan


def _tokens(t, coin):
    """Numbers in masked text, with k spread over 96-97k and '97 500' joined."""
    raw = []
    for m in NUM.finditer(t):
        u = (m.group("u") or "").lower()
        raw.append(dict(a=m.start(), b=m.end(), s=m.group("n"), k=u.startswith(("k", "t")), pct=u in ("%", "prozent", "percent")))
    i = 0
    while coin == "BTC" and i + 1 < len(raw):    # 97 500
        x, y = raw[i], raw[i + 1]
        if (re.fullmatch(r"\d{2,3}", x["s"]) and re.fullmatch(r"\d{3}", y["s"]) and y["a"] - x["b"] <= 1 and not t[x["b"]:y["a"]].strip()
                and not (x["k"] or y["k"] or x["pct"] or y["pct"]) and not .5 < (float(y["s"]) or 1) / float(x["s"]) < 2):
            raw[i:i + 2] = [dict(a=x["a"], b=y["b"], s=x["s"] + y["s"], k=False, pct=False)]
        i += 1
    for x, y in reversed(list(zip(raw, raw[1:]))):
        if _RANGE.match(t[x["b"]:y["a"]]) and not x["pct"]:
            v = _plain(x["s"])
            if y["k"] and v < 1000 and not (coin in BIG and re.search(r"[.,]\d{3}$", x["s"])):
                x["k"] = True
            if y["pct"] and v < 50:
                x["pct"] = True
    for x in raw:
        x["v"], x["unsure"] = (_plain(x["s"]), False) if x["pct"] else parse_number(x["s"], x["k"], coin)
    return raw


def read_fields(text, side, coin="BTC", bottom=False):
    t = mask(text)
    ev = [(x["a"], 1, "num", x) for x in _tokens(t, coin)]
    used = []
    for kind, r in LABELS:
        for m in r.finditer(t):
            if not any(a < m.end() and m.start() < b for a, b in used):
                used.append((m.start(), m.end()))
                ev.append((m.start(), 0, kind, m.end()))
    ev += [(m.start(), 0, "dir", m.end()) for r in (LONG_W, SHORT_W) for m in r.finditer(t)]
    if bottom:
        ev += [(m.start(), -1, "bottom", m.end()) for m in BOTTOM_W.finditer(t)]
    ev.sort(key=lambda e: (e[0], e[1]))
    f = Fields()
    cur, end, got = None, 0, 0           # current field, where its text ended, numbers read for it
    explicit = False                     # an entry number after an 'entry' label beats one after 'long'
    for pos, _, kind, x in ev:
        if kind != "num":
            waiting = cur and not got and "\n" not in t[end:pos]
            word = t[pos:x].strip()
            if kind == "bottom" and cur == "entry" and waiting:
                continue
            if kind == "soft" and cur and not got:            # "stop below support 95k"
                continue
            if kind == "soft":
                cur, end, got = None, x, 0
                continue
            if kind == "dir" and waiting and cur in ("entry", "stop", "target", "trigger"):   # "Entry long 97k"
                continue
            if kind == "price" and waiting and (cur in ("stop", "target") or cur == "dir" and re.match(
                    r"\s(?:dips?|drops?|falls?|pulls?|comes?|goes|retests?|ris\w+|bounces?|breaks?|fällt|steigt|kommt|geht|zurück|bricht)\b", t[x:], I)):
                continue
            if kind == "target" and re.fullmatch(_ARROW, word) and cur in (None, "target", "stop", "hard", "price"):
                continue                                     # arrow inside a target list
            if kind == "entry" and waiting and cur == "trigger":
                continue
            if kind == "stop" and cur == "trigger" and waiting:
                continue
            cur, end, got = kind, x, 0
            continue
        if cur in (None, "hard"):
            continue
        gap = t[end:x["a"]]
        if got:
            if not _GLUE.match(gap):
                cur = None
                continue
        else:
            nl = gap.rfind("\n")
            if (len(gap) > 70 or gap.count("\n") > 2 or (nl >= 0 and gap[nl:].strip(" \t\n-•>:$~≈@🎯✅📍"))
                    or re.search(r"[.!?]\s+\S", re.sub(r"\b(?:ca|approx|max|min|nr|bzw)\.", "", gap, flags=I))):
                cur = None
                continue
        end, v = x["b"], x["v"]
        if x["pct"]:
            if cur == "stop":
                f.stop_pct.append(v)
            elif cur == "target":
                f.target_pct.append(v)
            continue
        if not v or v != v or (coin == "BTC" and v < 100):   # no bitcoin price
            continue
        if x["unsure"]:
            f.flags.append(f"number '{x['s']}' could be read two ways or is unusual for {coin}")
        if cur in ("dir", "entry", "trigger", "add"):
            if cur == "dir" and not got and len(gap) > 45:
                cur = None
                continue
            if cur == "entry" and not explicit:
                explicit, f.entries, f.trigger = True, [], False
            elif cur == "dir" and explicit:
                cur = None
                continue
            if cur == "trigger" or (not got and re.search(_UP if side > 0 else _DOWN, gap, I)):
                f.trigger = True
            f.entries.append((v, x["a"], x["b"]))
        elif cur == "stop":
            f.stops.append(v)
        elif cur == "target":
            f.targets.append(v)
        elif cur == "price":
            f.ref.append(v)
        elif cur == "bottom":
            f.bottoms.append(v)
        got += 1
    # "from 97k to 103k": the far number is a target, not the end of a range
    if len(f.entries) == 2 and not f.targets:
        (a, _, ab), (b, ba, _) = f.entries
        if re.search(r"to|bis", t[ab:ba], I) and side * (b - a) > 0 and abs(b / a - 1) > .03:
            f.entries, f.targets = [f.entries[0]], [b]
            f.flags.append("'X to Y' read as entry and target")
    f.entries = [e[0] for e in f.entries]
    # a level wildly different from the others is a misread number, not a price
    base = f.entries or f.stops or f.targets or f.bottoms
    if base:
        r = sorted(base)[len(base) // 2]
        for name in ("entries", "stops", "targets", "ref", "bottoms"):
            keep = [v for v in getattr(f, name) if 1 / 4 < v / r < 4]
            if len(keep) != len(getattr(f, name)):
                f.flags.append("a number far away from the other levels was ignored")
                setattr(f, name, keep)
    return f


# ---------------------------------------------------------------- what kind of statement is it
def rx(s):
    return re.compile(s, I | re.S)


_AFTER_TP = rx(r"(?:(?<=\n)|(?<=[.;,!(])|^)[\s•*-]*(?:(?:after|once|when|if|as soon as|nach|sobald|wenn|bei(?:m)?|ab)\s(?:(?!\b(?:long|short|buy|sell|kauf\w*|verkauf\w*|sl|stop\w*|entry)\b)(?:[^.\n;!]|\.(?=\d))){0,40}?(?:\btp|target|ziel|\bt1|\b1r|profit|gewinn|im plus)(?:[^.\n;!]|\.(?=\d))*"
               r"|(?:(?:move|raise|trail|ziehe?n?|setze?n?)\s)?(?:the\s|den\s)?(?:stop\w*|sl)\b[^.\n;!,\d]{0,40}?\b(?:after|once|when|nach|sobald|bei|ab)\s(?:[^.\n;!]|\.(?=\d)){0,20}?(?:tp|target|ziel|t1|1r)(?:[^.\n;!]|\.(?=\d))*"
               r"|(?:move|raise|trail|ziehe?n?|setze?n?)\s(?:[^.\n;!]|\.(?=\d)){0,30}?\b(?:be|breakeven|break-even|entry|einstand|einstieg)\s(?:after|once|when|nach|sobald|bei|ab)\s(?:[^.\n;!]|\.(?=\d))*)")
_ST = r"(?:stops?|stop[\s-]?loss|sl|stopp)"
UPDATE = [
    ("stop_moved", rx(rf"\b(?:mov(?:e|ed|ing)|rais(?:e|ed|ing)|trail(?:ed|ing)?|adjust(?:ed|ing)?|lower(?:ed|ing)?|bring|zieh\w*|verschieb\w*|verschoben|pass\w*)\b(?:[^.\n]|\.(?=\d)){{0,30}}\b{_ST}\b(?!\s*:)")),
    ("stop_moved", rx(rf"\b{_ST}\b[^.\n\d]{{0,25}}\b(?:nachziehen|nachgezogen|nachziehn|moved|raised|verschoben|angepasst|trailed)\b")),
    ("stop_moved", rx(rf"\b{_ST}\b[^.\n\d]{{0,20}}(?:\b(?:to|auf|at|now|jetzt)\b|:|=|→|->)\s*(?:the\s|den\s)?(?:entry|be\b|b/e|break[\s-]?even|einstand|einstieg|plus)")),
    ("stop_moved", rx(rf"\b(?:new|neuer|neuen)\s{_ST}\b")),
    ("target_hit", rx(r"\b(?:tps?|targets?|ziele?|take[\s-]?profits?)\s?#?\d?\b(?:[^.\n?]|\.(?=\d)){0,25}(?:\b(?:hit|erreicht|done|reached|getroffen|smashed|filled|gefüllt|abgeholt|mitgenommen|secured|achieved|geholt)\b|✅|✔)")),
    ("target_hit", rx(r"\b(?:hit|reached|erreicht\w*|smashed)\s(?:(?:our|the|das|unser|all|both|alle|beide)\s)?(?:first\s|erste[sn]?\s|second\s|final\s)?(?:tp|target|ziel)")),
    ("stopped", rx(rf"\bstopped[\s-]?out\b|\bausgestoppt\b|\bgot stopped\b|\b{_ST}\b[^.\n\d]{{0,12}}\b(?:hit|getroffen|ausgelöst|triggered|gerissen|erreicht)\b")),
    ("closed", rx(r"\bclos(?:e|ing)\b(?!\s(?:above|below|over|under))(?:[^.\n]|\.(?=\d)){0,25}\b(?:long|short|position\w*|trade|half|all|rest|now|early)\b")),
    ("closed", rx(r"(?<!candle )(?<!kerze )(?<!\dh )(?<!daily )(?<!day )(?<!week )\bclosed\b(?!\s*(?:above|below|over|under|near|back|green|red|candle|the (?:day|week)|its|at the))")),
    ("closed", rx(r"(?<!kerze )(?<!\dh )\bgeschlossen\b(?!\s*(?:über|unter))|\bschließ\w*\b(?!\s(?:über|unter))(?:[^.\n]|\.(?=\d)){0,25}\b(?:long|short|position\w*|trade|hälfte|rest|alles)\b|\b(?:long|short|position|trade)\b(?:[^.\n]|\.(?=\d)){0,15}\bschließen\b|\bglattgestellt\b|\bausgestiegen\b|\bexited\b|\bexit(?:ing)?\s(?:now|here|long|short|the|all)|\braus aus\b")),
    ("cancelled", rx(r"\bcancel(?:led|ed|ling)?\b(?!\s?(?:if|wenn))|\bstorniert?\w*|\bgestrichen\b|\bsetup (?:invalidated|ungültig|invalid|tot)\b|\binvalidated\b|\bnicht mehr gültig\b|\bno longer valid\b")),
    ("partial", rx(r"\b(?:tak(?:e|en|ing)|took|secure|book(?:ed|ing)?)\s(?:some\s|first\s)?(?:partials?|half|profits?(?!\s?\d?\s?(?::|at|@|around|near|bei|um|\W{0,6}\d)))\b|\b(?:sell|sold|verkauf\w*|close)\s(?:die\s|the\s)?(?:half|hälfte|some|part|\d{1,3}\s?%)|\b\d{1,3}\s?%\s(?:off|raus|verkauf\w*)\b|\bteilgewinn\w*|\bteilverkauf\w*|\bhälfte (?:raus|verkauft|mitgenommen|geschlossen)|\bgewinne? (?:mitgenommen|mitnehmen|gesichert)")),
    ("still_open", rx(r"\bstill\s(?:open|valid|in|holding|long|short|running|active)\b|\b(?:trade|position|setup|long|short|call)\b(?:[^.\n]|\.(?=\d)){0,12}\b(?:läuft|noch offen|weiterhin offen|weiter offen|bleibt offen|remains|is running|still running)\b|\b(?:halten wir|holding (?:our|the|my))\b|\b(?:already|bereits|schon|immer noch|noch|remain|staying|weiterhin|bleibe\w*)\s(?:im\s|in\s)?(?:long|short)\b")),
]
_PASTDAY = r"(?:yesterday|gestern\w*|vorgestern\w*|last (?:week|month|night|friday|monday)|letzte[nr]? (?:woche|nacht|monat)|heute früh|this morning)"
HEAD_RECAP = rx(rf"\b{_PASTDAY}(?:'s|s)?\s(?:calls|trades|signals|signale|setups)|\b(?:recap|rückblick|bilanz|wochenbilanz|results|ergebnisse|closed trades|abgeschlossene|performance|track record|past (?:trades|calls))\b")
RECAP = rx(r"\b(?:(?:is\s)?(?:now|already|jetzt|schon)\sup\s\+?\d|got filled|wurde gefüllt|should['’]?ve|should have|(?:bot|he|she|it|they|we|i)\swent\s(?:long|short)|and (?:lost|won|made)|(?:that|the|our|my|der|die|dieser|unser)\s(?:\w+\s)?(?:long|short|call|trade|setup)\s(?:printed|worked|paid|played out|nailed|hat funktioniert|hat geklappt|lief|ging auf)|recap|rückblick|track record|trefferquote|win ?rate|hit rate|bilanz|wochenbilanz|results?\s*(?::|of|this|last|for)|ergebnis(?:se)?\b|abgeschlossene|closed trades|past (?:trades|calls|signals)|vergangene|longed|shorted|gekauft|bought|"
           r"(?:was|were|been|war|waren|gewesen) (?:a |our |my |unser |in |im |ein )?(?:long|short)|had (?:a|an|our|the) (?:long|short|call)|hatte\w*\b.{0,30}\b(?:long|short|einstieg|call)|(?:i|we|he|she|they|er|sie|wir|bitbull) (?:called|said|entered|opened|sagte|empfahl|hatten?)|"
           rf"{_PASTDAY}(?:'s)?\b[^.\n]{{0,45}}\b(?:long|short|call\w*|trade\w*|setup|signal\w*|entry|empfohlen|einstieg)|"
           rf"(?:long|short|call|trade|signal|setup)\b[^.\n]{{0,25}}\b(?:from|von|of)?\s?{_PASTDAY}|"
           r"since entry|seit einstieg|in profit|im gewinn|im minus|in drawdown|made \+?\d|profit\s*:?\s*\+?\d+(?:[.,]\d+)?\s?%|pnl|gewinn\s*:?\s*\+?\d+(?:[.,]\d+)?\s?%|war ein (?:guter|voller)|would have|hätte(?:n|st)?\b.{0,40}\b(?:gebracht|gemacht))\b|(?<!\w)[+]\s?\d+(?:[.,]\d+)?\s?%(?=\s*(?:✅|profit|gewinn|roi|pnl|gain|plus|$|\n))(?!\s*\n?\s*sl)|(?<!\w)[+-]\d+(?:[.,]\d+)?\s?R\b")
NO_TRADE = rx(r"\bno\s(?:clear\s|valid\s|new\s|more\s)?(?:trades?|signals?|setups?|entry|longs?|shorts?|buy|sell|position)\b|\bkein(?:e|en|er)?\s(?:klare[sn]?\s|neue[nrs]?\s|gültige[sr]?\s)?(?:trades?|signale?|setups?|einstiege?|longs?|shorts?|kauf\w*|verkauf\w*|position)\b|"
              r"\bnicht\s(?:kaufen|verkaufen|long|short|shorten|longen|einsteigen)\b|\b(?:don['’]?t|do not|never|wouldn['’]?t|would not|not (?:a|going|yet|gonna))\s?(?:to\s)?(?:go\s)?(?:buy|sell|long|short)\b|\b(?:avoid|vermeide\w*)\b[^.\n]{0,15}\b(?:long|short|buy|sell)\w*|\bnot (?:long|short)\b|\bweder\b|\bneither\b|"
              r"\bstay(?:ing)?\s(?:flat|out|away)\b|\babwarten\b|\bseitenlinie\b|\bsidelines?\b|\b(?:signal|action|aktion|decision|entscheidung|recommendation|empfehlung|side|direction|richtung|status)\W{0,6}(?:none|null|neutral|flat|hold|wait|warten|no|kein\w*|halten|skip)\b|\btoo late to (?:long|short|buy|sell)\b|\bzu spät\b")
NO_SIGNAL = rx(r"\bneither\b|\bweder\b|\bno\s(?:clear\s|valid\s|new\s)?(?:trades?|signals?|setups?)\b|\bkein(?:e|en)?\s(?:klare[sn]?\s|neue[ns]?\s|gültige[sr]?\s)?(?:trades?|signale?|setups?|einstiege?)\b|\bsignal\W{0,6}(?:none|null|neutral|flat|hold|wait|warten|kein\w*)\b")
HYPO_HARD = rx(r"\b(?:if|falls|would|wouldn['’]t|i['’]d|we['’]d|würde\w*|wäre\w*|hätte\w*|imagine|angenommen|stell dir vor|suppose|hypothetic\w*|hypothetisch\w*|theoretical\w*|theoretisch\w*|example|e\.g|z\.\s?b|beispiel\w*|backtest\w*|simulat\w*|template|vorlage|unless|should (?:price|we|btc|it)|sollte\w*|only|nur|erst|wenn|when|once|sobald|had (?:i|we|you)|im falle)\b")
_COND = rx(r"\b(?:if|falls|wenn|when|once|sobald|sollte|should|im falle|only|nur|erst|unless)\b")
HYPO_SOFT = rx(r"\b(?:could|might|may|maybe|perhaps|vielleicht|eventuell|evtl|könnte\w*|möglich\w*|potential\w*|possible|possibly|potenziell\w*|thinking (?:about|of)|considering|überlege\w*|watching|watch for|looking (?:for|to)(?!\s\W?\d|\s(?:exit|sell|take))|look for|waiting|wait for|warte\w*|beobachte\w*|scenario|szenario|tempted|plan to|planning|denke\w*|ready to|bereit|later|später)\b")
RETRACE_L = rx(r"\b(?:drops?|dips?|pull(?:s)?\s?back|retests?|rücksetzer|rücklauf|retrac\w*|falls (?=back|to)|fällt|zurück\w*|comes? (?:back )?(?:down )?to)\b")
RETRACE_S = rx(r"\b(?:ris\w+|bounces?|rall(?:y|ies)|pumps?|anstieg|retests?|steigt|erholung|retrac\w*|rücklauf|comes? (?:back )?(?:up )?to)\b")
NEWS = rx(r"\b(?:etfs?|whales?|wale|liquidat\w*|liquidier\w*|blackrock|microstrategy|strategy (?:buys|bought|kauft)|saylor|inflows?|outflows?|zuflüsse|abflüsse|sec|fed|cpi|fomc|according to|laut|breaking|news|report(?:s|ed)?|analysts?|analysten?|el salvador|open interest|funding rate|short squeeze|long[/ ]short|sentiment|headline)\b")
POSITION = rx(r"\b(?:i['’]?m|i am|we['’]?re|we are|bin|sind|he is|currently)\s(?:(?!going|gehe|gehen)\w+\s){0,2}?(?:long|short)\b")
QUESTION_START = rx(r"^\W*(?:should|shall|would|could|can|do|does|did|is|are|what|when|where|why|how|who|any(?:one|body)?|soll(?:te|en)?|kann|könnte|was|wann|wo|warum|wie|wer|ist|sind|hat|haben|lohnt|macht|meinst|denkst|glaubst)\b")
_DIRLINE = r"(?:long|short|buy|sell|kaufen|verkaufen|kauf|verkauf)"
HEADLINE = re.compile(rf"(?im)^[^\w\n$#]*(?:(?:new|neues?r?|btc|bitcoin|scalp|swing|trade)\s)*(?:signal|alert|call|trade|aktion|action|side|direction|richtung|empfehlung)?[\s:\-–=]*(?:[$#]?[a-z]{{2,8}}(?:[/-]?usdt?)?[\s:\-–]+)?(?:go\s)?{_DIRLINE}(?:[\s:\-–]+[$#]?(?:{_coin_words})(?:[/-]?usdt?)?)?[^\w\n]*(?:now|jetzt|market|signal|call|sofort|entry|trade|here|hier)?[^\w\n]*$")


@dataclass
class Piece:
    text: str
    kind: str                 # "call" or the reason code of the reject
    reason: str = ""
    side: int = 0
    coin: str = ""            # "" = the text names none
    entry: float = nan
    entry_type: str = "limit"
    stop: float = nan
    targets: list = field(default_factory=list)
    stop_pct: float = nan
    target_pct: list = field(default_factory=list)
    ref: float = nan          # current price printed in the text
    hold: int = 0
    valid: int = 0
    market: bool = False
    prognosis: bool = False
    trading: bool = True      # False: a stray word only; ignored in chats that are no signal source
    event: str = ""
    event_value: float = nan
    flags: list = field(default_factory=list)

    @property
    def levels(self):
        return [v for v in [self.entry, self.stop, *self.targets] if v == v]


def _sentence_around(t, a):
    s = max((m.end() for m in _SENT.finditer(t, 0, a)), default=0)
    m = _SENT.search(t, a)
    return t[s:m.end() if m else len(t)]


def _tables(text):
    """Markdown table rows -> 'Side: LONG ; Entry: 97,200 ...' so labels sit next to their values."""
    lines, out, i = text.split("\n"), [], 0
    cells = lambda s: [c.strip() for c in s.strip().strip("|").split("|")]
    while i < len(lines):
        if lines[i].count("|") >= 3 and i + 1 < len(lines) and re.fullmatch(r"[\s|:\-]*-[\s|:\-]*", lines[i + 1]):
            head, j = cells(lines[i]), i + 2
            if len(head) > 2:
                while j < len(lines) and lines[j].count("|") >= 2:
                    out.append(" ; ".join(f"{h}: {c}" for h, c in zip(head, cells(lines[j]))))
                    j += 1
                i = j
                continue
        out.append(lines[i])
        i += 1
    return "\n".join(out)


def normalize(text):
    text = _tables(text.replace("\r\n", "\n").replace("\r", "\n"))
    text = re.sub(r"[\u200b-\u200d\u2060\ufeff]", "", text)
    text = re.sub(r"\*\*|__|~~|(?<!\w)\*(?=\w)|(?<=\w)\*(?!\w)", "", text)
    text = re.sub(r"(?<=[a-z])_(?=[a-z])", " ", text, flags=I)          # stop_loss
    text = re.sub(r"\b(sl|entry|stop|long|short|buy|sell|einstieg)(?=\d)", r"\1 ", text, flags=I)
    text = re.sub(r"\be\.\s?g\.|\bz\.\s?b\.", "example", text, flags=I)                 # its dots are no sentence end
    # "71,500 entry, 72,200 stop": the label stands behind its number
    text = re.sub(r"((?:^|[,;|\n(]|\b(?:long|short|here|btc|at|@)[,.:]?|[\"“”„'])\s*)([$€]?(?:\d{2,3} \d{3}|\d[\d.,]*\d|\d{2,3})\s?k?)\s(entry|einstieg|stop|stopp|stop[\s-]?loss|sl|targets?|tp|ziel)(?=\s*(?:[,;|\n)\"“”']|\.(?:\s|$)|$|and\b|und\b))",
                  lambda m: f"{m[1]}{m[3]} {re.sub(' ', '', m[2]) if re.match(r'[$€]?[0-9]+ [0-9]{3}', m[2]) else m[2]}", text, flags=I)
    text = re.sub(r"([$€]?\d[\d.,]*\d\s?k?)\s?\((sl|stop|stop[\s-]?loss|tp\s?\d?|targets?\s?\d?|ziel\s?\d?|entry|einstieg)\)", r"\2: \1", text, flags=I)   # 69,900 (SL)
    text = re.sub(r"(?<![\d.,])(\d{4,}(?:\.\d+)?),(?=\d{4})", r"\1, ", text)       # [71200,72000]
    return re.sub(r"\b(tp|ziel|target)(?=\d{2})", r"\1 ", text, flags=I)


def _dirs(t):
    ds = sorted([(m.start(), m.end(), 1, m.group()) for m in LONG_W.finditer(t)] +
                [(m.start(), m.end(), -1, m.group()) for m in SHORT_W.finditer(t)])
    return [d for d in ds if not re.search(r"long\s?(?:/|or|oder|und|and|\|)\s?short|short\s?(?:/|or|oder|und|and|\|)\s?long",
                                           t[max(0, d[0] - 9):d[1] + 9], I)]


def _split(t):
    """Text pieces, one per direction statement. Every character belongs to exactly one piece."""
    ds = _dirs(t)
    cuts = []
    for p, d in zip(ds, ds[1:]):
        line = t.rfind("\n", 0, d[0]) + 1
        if line > p[1]:
            s, probe = line, line
            for _ in range(3):              # "2) ETH/USDT" on a line above the direction
                up = t.rfind("\n", 0, max(probe - 1, 0)) + 1
                if up <= p[1]:
                    break
                above = t[up:probe]
                if not above.strip():
                    probe = up
                    continue
                if find_coins(above) and not NUM.search(mask(above)) and len(above) < 60:
                    s = up
                break
        else:
            seg = t[p[1]:d[0]]
            b = [m.end() for m in re.finditer(r"[.!?;](?=\s)|\boder\b|\bor\b|\||\balternativ\w*", seg, I)]
            m = re.search(rf"(?:[$#]?(?:{_coin_words})(?:[/-]?usdt?)?)\W{{0,4}}$", seg, I)
            s = p[1] + b[-1] if b else p[1] + m.start() if m else d[0]
        cuts.append(s)
    b = [0, *cuts, len(t)]
    return [(t[x:y], (*d, d[0] - x)) for x, y, d in zip(b, b[1:], ds)]


_CANDLE = rx(r"\b(?:kerze|candle|daily|weekly|tages\w*|wochen\w*|\d{1,2}\s?[hm])\b(?:[^.\n]|\.(?=\d)){0,50}\b(?:closed|geschlossen|schloss)\b")


def _first_update(t):
    t = _CANDLE.sub(" ", _AFTER_TP.sub(" ", t))
    return next((ev for ev, r in UPDATE if r.search(t)), "")


def _level_value(t, coin):
    xs = [x for x in _tokens(mask(t), coin or "BTC") if not x["pct"] and x["v"] == x["v"]]
    return xs[0]["v"] if xs else nan


def classify(core, whole, d, head, coin, default_coin, msg_no_trade=False):
    """One piece -> Piece. core: the statement itself, whole: with trailing remarks, head: the message's
    first line (only its start when the statement is in that same line)."""
    c = coin or default_coin or "BTC"
    side = d[2] if d else 0
    f = read_fields(core, side or 1, c)
    p = Piece(whole.strip(), "", side=side, coin=coin, flags=list(dict.fromkeys(f.flags)))
    if not side and f.entries and (f.stops or f.targets):
        e = f.entries[0]
        votes = {1 if v < e else -1 for v in f.stops} | {1 if v > e else -1 for v in f.targets}
        if len(votes) == 1:
            side = p.side = votes.pop()
            p.flags.append("direction not written, worked out from the levels")
    dir_sent = _sentence_around(core, d[4] if d else 0)
    cond = _AFTER_TP.sub(" ", dir_sent)
    # "now" only counts next to the direction or the entry, not in "price now 71,300" or "the market is choppy"
    near = [dir_sent] + [x for x in re.split(r"(?<=[.!?;])\s|\n", core) if re.match(r"\W*(?:enter|entry|einstieg|einsteigen|type|order|typ|buy|sell|now|jetzt|market|cmp)\b", x, I)]
    now = any(MARKET_RE.search(re.sub(r"\b(?:price|kurs|preis|trading|steht|btc)\W+(?:(?:is|ist|at|bei)\W+)?(?:now|jetzt)\b", " ", x, flags=I)) for x in near) and not re.search(r"(?:not|nicht|kein\w*|don['’]?t|never)\W+(?:\w+\W+){0,3}(?:market|jetzt|now)\b", core, I)
    # "if BTC breaks 98k: long, SL 97k": the trigger price stands before the direction
    if side and not f.entries and not now and d and (f.stops or f.targets):
        before = core[:d[4]]
        m = list(re.finditer(_UP if side > 0 else _DOWN, before, I))
        v = _level_value(before[m[0].start():], c) if m else nan
        if v == v:
            f.entries, f.trigger = [v], True
    # "short 71,480 / 71,620 / 71,200" without labels: entry, stop, target by their position
    if side and len(f.entries) == 3 and not (f.stops or f.targets):
        e, a, b = f.entries
        if (a - e) * (b - e) < 0:
            f.entries, f.stops, f.targets = [e], [a if side * (a - e) < 0 else b], [b if side * (b - e) > 0 else a]
            p.flags.append("three numbers without labels read as entry, stop and target")
    lvl = bool(f.stops or f.targets or f.stop_pct or f.target_pct)
    full = bool(side) and lvl and bool(f.entries or f.stops or f.stop_pct)
    complete = bool(side) and bool(f.entries or now) and bool(f.stops or f.stop_pct) and bool(f.targets or f.target_pct)

    def no(kind, reason, *flags):
        p.kind, p.reason, p.flags = kind, reason, list(flags)
        return p

    ev = _first_update(whole)
    past = RECAP.search(_AFTER_TP.sub(" ", whole))
    head_recap = HEAD_RECAP.search(head)
    if ev:
        old = past or head_recap
        q = no("recap" if old else "update", "looks back at a trade that is already over, not a new call" if old else
               "update to a trade that was already posted, not a new call",
               *(["reads like an update but also contains a full set of levels"] if complete and not old else []))
        q.event = ev
        if ev == "stop_moved":
            q.event_value = _level_value(re.split(r"\b(?:stop\w*|sl)\b", whole, maxsplit=1, flags=I)[-1], c)
        return q
    if past or head_recap:
        return no("recap", "looks back at a past trade, not a new call",
                  *(["has a full set of levels but past-tense wording"] if complete and not head_recap else []))
    if NO_TRADE.search(cond) or ((msg_no_trade or NO_TRADE.search(whole)) and not (full and not (msg_no_trade and _COND.search(cond)))):
        return no("no_trade", "says not to trade, or that there is no signal")
    if side and (dir_sent.rstrip().endswith("?") or (QUESTION_START.search(dir_sent) and "?" in whole and not full)):
        return no("question", "a question, not a call", *(["a question that contains full levels"] if complete else []))
    if not side:
        if f.any():
            return no("no_direction", "mentions price levels but no long or short", *(["levels without a direction"] if f.entries and lvl else []))
        if NEWS.search(whole):
            return no("news", "news or market commentary, not a call")
        return no("no_direction", "trading words but no long or short instruction")
    hh = re.search(r"\b(?:example|beispiel|hypothetic\w*|hypothetisch\w*|backtest\w*|template|vorlage|simulat\w*)\b", head, I)
    hard = hh or HYPO_HARD.search(cond)
    if hard:
        retrace = (RETRACE_L if side > 0 else RETRACE_S).search(cond) and f.entries and lvl
        plain_condition = not hh and all(_COND.fullmatch(m.group()) for m in HYPO_HARD.finditer(cond))
        if plain_condition and retrace:
            f.trigger = False
            p.flags.append("'if price comes back to X' read as a limit order")
        elif plain_condition and f.trigger and complete:
            p.flags.append("'if price breaks X' read as a stop entry")
        else:
            return no("hypothetical", f"only holds under a condition or as an example ('{hard.group().strip()}'), not a call",
                      *(["conditional wording with a full set of levels"] if complete else []))
    if HYPO_SOFT.search(cond):
        w = HYPO_SOFT.search(cond).group().strip()
        if not complete:
            return no("hypothetical", f"only an idea or a possibility ('{w}'), not a call", *(["tentative wording with levels"] if full else []))
        p.flags.append(f"tentative wording ('{w}')")
    if NEWS.search(whole) and not full:
        return no("news", "news or market commentary, not a call")
    if NEWS.search(dir_sent) and not complete:
        p.flags.append("news wording")
    if POSITION.search(cond):
        if not (f.stops or f.stop_pct or f.targets):
            return no("position", "says someone holds a position, without stop or target; not an instruction")
        p.flags.append("worded as an open position")
    headline = HEADLINE.search(core)
    if not f.entries and not lvl:
        if not now and not headline:
            return no("no_entry", "names a direction but no entry, stop, target or 'now'",
                      *(["short statement, may be a call"] if len(core) < 60 and find_coins(core) else []))
        if not (now or re.search(r"\b(?:signal|alert|call|trade)\b", core, I) or find_coins(core)):
            return no("no_entry", "a single direction word without anything to act on", "bare direction word")
        if now and len(cond) > 90 and not headline:
            return no("no_entry", "commentary with a direction word, no level given", "'now' in a longer text without levels")
        p.flags.append("no level at all in the text")

    p.kind = "call"
    explicit_limit = LIMIT_W.search(core)
    if now and not ((explicit_limit or f.trigger) and f.entries):
        p.market = True
        if f.entries:
            p.ref = f.entries[0]
    elif f.entries:
        p.entry = max(f.entries) if side > 0 else min(f.entries)
        p.entry_type = "stop" if f.trigger else "limit"
        if len(set(f.entries)) > 1:
            p.flags.append("entry range or ladder: the end that is worse for the follower was used")
    else:
        p.market = True
        if explicit_limit:
            p.flags.append("mentions a limit order but no readable entry price")
    if p.ref != p.ref and f.ref:
        p.ref = f.ref[0]
    if f.stops:
        p.stop = min(f.stops) if side > 0 else max(f.stops)
        if len(set(f.stops)) > 1:
            p.flags.append("several stops: the furthest was used")
    p.targets = sorted(set(f.targets), reverse=side < 0)
    base = p.entry if p.entry == p.entry else p.ref
    if re.search(r"(?<!\w)(?:x\s?\d{1,3}|\d{1,3}\s?[x×])(?!\w)|hebel|leverage", core, I) and (
            (not f.stops and max([0, *f.stop_pct]) >= 10) or (not f.targets and max([0, *f.target_pct]) >= 15)):
        p.flags.append("large percentage together with leverage: may mean percent of margin, not of price")
    if not f.stops and f.stop_pct:
        p.stop_pct = max(f.stop_pct)
        if base == base:
            p.stop = round(base * (1 - side * p.stop_pct / 100), 8)
    if not p.targets and f.target_pct:
        p.target_pct = sorted(set(v for v in f.target_pct if v > 0))
        if base == base:
            p.targets = [round(base * (1 + side * v / 100), 8) for v in p.target_pct]
    if (p.stop_pct == p.stop_pct or p.target_pct) and p.market:
        p.flags.append("percent levels at a market entry" + (": worked out from the price printed in the text" if base == base else
                                                            ": need the fill price, see resolve_percent"))
    if base == base:
        bad = (p.stop == p.stop and side * (base - p.stop) <= 0) or any(side * (t - base) <= 0 for t in p.targets)
    else:
        bad = p.stop == p.stop and any(side * (t - p.stop) <= 0 for t in p.targets)
    if bad:
        p.flags.append("stop or target is on the wrong side: misread or a typo in the message")
    if len({x for _, x in find_coins(core)}) > 1:
        p.flags.append("several coins in one call text")
    known = f.entries + f.stops + f.targets + f.ref
    if known:
        mid = sorted(known)[len(known) // 2]
        left = [x["s"] for x in _tokens(mask(core), c) if not x["pct"] and x["v"] == x["v"] and x["v"] not in known and abs(x["v"] / mid - 1) < .25]
        if left:
            p.flags.append("a price in the text was not used: " + ", ".join(repr(x) for x in left[:4]))
    p.hold = _duration(HOLD_RE, core)
    p.valid = _duration(VALID_RE, core)
    return p


# ---------------------------------------------------------------- bottom prognosis
_MON = {"jan": 1, "feb": 2, "mar": 3, "mär": 3, "maerz": 3, "apr": 4, "may": 5, "mai": 5, "jun": 6, "jul": 7, "aug": 8,
        "sep": 9, "oct": 10, "okt": 10, "nov": 11, "dec": 12, "dez": 12}
_MONTH_RE = r"\b(jan|feb|mar|mär|maerz|apr|may|mai|jun|jul|aug|sep|oct|okt|nov|dec|dez)(?:uary|ruary|ch|il|e|y|ust|tember|ober|ember|uar|ruar|z|i)?\.?(?!\w)"


def horizon_end(text, posted_ms):
    """End of the period the text names ('by October', 'Q4', 'in 3 weeks'), as ms UTC, or None.
    Without a year the first such date after the message is meant."""
    p = datetime.fromtimestamp(posted_ms / 1000, timezone.utc)

    def month_end(y, m):
        return datetime(y + (m == 12), m % 12 + 1, 1, tzinfo=timezone.utc)

    ends = []

    def day(y, m, d, fixed):
        try:
            e = datetime(int(y), int(m), int(d), tzinfo=timezone.utc) + timedelta(days=1)
            ends.append(e if fixed or e > p else e.replace(year=e.year + 1))
        except ValueError:
            pass
    for m in re.finditer(r"\b(20\d\d)-(\d\d)-(\d\d)\b", text):
        day(m[1], m[2], m[3], True)
    for m in re.finditer(r"\b(?:bis|by|until|zum|am)\s(?:zum\s)?(\d{1,2})\.(\d{1,2})\.(20\d\d)?", text, I):
        day(m[3] or p.year, m[2], m[1], bool(m[3]))
    for m in re.finditer(rf"(?:\b(mid|mitte|anfang|early|beginning of|ende|end of|late)[\s-])?{_MONTH_RE}(?:\s(20\d\d))?(?!\s?\d)", text, I):
        mo = _MON[m[2].lower()]
        if m[2].lower() in ("may", "mar") and not m[2][0].isupper():
            continue
        y = int(m[3]) if m[3] else p.year + (month_end(p.year, mo) <= p)
        part = (m[1] or "").lower()
        ends.append(datetime(y, mo, 11 if part in ("anfang", "early", "beginning of") else 21, tzinfo=timezone.utc)
                    if part in ("mid", "mitte", "anfang", "early", "beginning of") else month_end(y, mo))
    for m in re.finditer(r"\bQ([1-4])(?:[\s/]?(20\d\d))?\b", text, I):
        mo = int(m[1]) * 3
        ends.append(month_end(int(m[2]) if m[2] else p.year + (month_end(p.year, mo) <= p), mo))
    if re.search(r"\b(?:year[\s-]?end|end of (?:the )?year|jahresende|ende des jahres)\b", text, I):
        ends.append(datetime(p.year + 1, 1, 1, tzinfo=timezone.utc))
    for m in re.finditer(rf"\b(?:in|within|innerhalb(?: von)?|next|nächsten|kommenden)\s(?:den\s|the\s|next\s|nächsten\s)*{_DUR}", text, I):
        ends.append(p + timedelta(minutes=_minutes(m[2] or m[1], m[3])))
    ends = [e for e in ends if e > p]
    return int(max(ends).timestamp() * 1000) if ends else None


def prognosis(text, coin, posted_ms):
    """'Bottom at 58-60k by October' -> limit buy at the upper end, valid until the named date."""
    c = coin or "BTC"
    f = read_fields(text, 1, c, bottom=True)
    zone = f.bottoms or f.entries
    first = BOTTOM_W.search(text)
    if not zone and first:                     # "58-60k is the bottom"
        t = mask(text)
        m = BOTTOM_W.search(t)
        xs = [x for x in _tokens(t[:m.start()], c) if not x["pct"]]
        if xs and re.fullmatch(r"[^\d.\n]{0,40}", t[xs[-1]["b"]:m.start()]):
            zone = [xs[-1]["v"]]
            if len(xs) > 1 and _RANGE.match(t[xs[-2]["b"]:xs[-1]["a"]]):
                zone.append(xs[-2]["v"])
    p = Piece(text.strip(), "call", side=1, coin=coin, prognosis=True)
    sent = _sentence_around(text, first.start() if first else 0)

    def no(kind, reason, *flags):
        p.kind, p.reason, p.flags = kind, reason, list(flags)
        return p

    if not zone:
        return no("no_price", "talks about a bottom but gives no price")
    if sent.rstrip().endswith("?"):
        return no("question", "a question, not a prognosis")
    if re.search(r"\b(?:recap|rückblick|yesterday|gestern|last week|letzte woche|was wrong|lag falsch|erreicht|hit|we called|prognos\w+ (?:war|was)|damals|202[0-5]|previous (?:cycle|bottom)|letzte[rn]? (?:zyklus|boden))\b", text, I):
        return no("recap", "looks back at an earlier bottom or prognosis", "bottom text with past-tense wording")
    if re.search(r"\b(?:no bottom|kein boden|not (?:the|a) bottom|noch kein|nicht der boden|no sign)\b", sent, I):
        return no("no_trade", "says the bottom is not there")
    if re.search(r"\b(?:if|falls|wenn|sollte|would|unless|example|beispiel|hypothetic\w*)\b", sent, I):
        return no("hypothetical", "the bottom is only named under a condition", "conditional bottom prognosis")
    if re.search(r"\b(?:triple|double|doppel\w*|local|bottom of)\s?(?:bottom|boden)?\b", sent, I):
        p.flags.append("may describe a chart pattern")
    p.flags += f.flags
    p.entry = max(zone)
    if len(set(zone)) > 1:
        p.flags.append("bottom range: the upper end (worse for the follower) was used")
        if max(zone) / min(zone) > 1.35:
            p.flags.append("very wide bottom range")
    if f.stops and min(f.stops) < min(zone):
        p.stop = min(f.stops)
    p.targets = sorted(v for v in set(f.targets) if v > p.entry)
    end = horizon_end(text, posted_ms)
    if end:
        p.valid = min(max(int((end - posted_ms) // 60000), 1440), 365 * 1440)
    else:
        p.flags.append("no date in the prognosis: fixed 90-day rule used")
    return p


# ---------------------------------------------------------------- whole message
def _merge(raw):
    """Join pieces that describe one call: repeated direction words, ladders, 'buy X, sell Y'."""
    noise = lambda x: _first_update(x) or RECAP.search(x) or NO_TRADE.search(x)
    out = []
    for r in raw:
        q = out[-1] if out else None
        if q and not (q["coin"] and r["coin"] and q["coin"] != r["coin"]):
            w1, w2 = q["d"][3], r["d"][3]
            fq = read_fields(q["core"], q["d"][2], q["coin"] or "BTC")
            fr = read_fields(r["core"], r["d"][2], r["coin"] or q["coin"] or "BTC")
            if q["d"][2] != r["d"][2]:
                exit_leg = len(fr.entries) == 1 and not fr.stops and not fr.targets and fq.entries and not fq.targets and (
                    SELL_ONLY.search(w2) and q["d"][2] > 0 and fr.entries[0] > max(fq.entries) or
                    SELL_ONLY.search(w1) and BUY_ONLY.search(w2) and fr.entries[0] < min(fq.entries))
                exit_leg = exit_leg or (len(fr.entries) == 1 and fr.stops and SELL_ONLY.search(w2) and BUY_ONLY.search(w1) and fq.entries
                                        and not fq.targets and max(fr.stops) < min(fq.entries) < fr.entries[0])
                if exit_leg:
                    q["core"] = q["whole"] = q["core"] + r["core"].replace(w2, "target", 1)
                    continue
            elif not ((fq.stops and fr.stops) or (fq.targets and fr.targets) or (fq.stop_pct and fr.stop_pct)):
                if not fr.any():
                    if not noise(r["core"]) or not fq.any() or "\n" not in r["core"][:3]:
                        q["whole"] += r["whole"]
                        if not noise(r["core"]) and MARKET_RE.search(r["core"]) and not fq.entries:
                            q["core"] += r["core"]
                        continue
                elif not (noise(q["core"]) and not noise(r["core"])) and bool(HYPO_HARD.search(q["core"])) <= bool(HYPO_HARD.search(r["core"])) \
                        and not (HYPO_HARD.search(r["core"]) and fq.any()):
                    q["core"] += r["core"]
                    q["whole"] += r["whole"]
                    q["coin"] = q["coin"] or r["coin"]
                    continue
        out.append(dict(r))
    return out


def parse_message(text, posted_ms, default_coin="BTC", bottom_source=False):
    """All candidates of one message body. [] = nothing about trading in it."""
    t = normalize(text)
    head = next((ln for ln in t.split("\n") if ln.strip()), "")
    has_bottom = BOTTOM_W.search(t) and (bottom_source or re.search(r"\bbottom|\bboden|tiefpunkt|zyklustief|cycle low|talsohle", t, I))
    msg_coins = list(dict.fromkeys(x for _, x in find_coins(t)))
    only = msg_coins[0] if len(msg_coins) == 1 else ""
    pieces = []
    raw = []
    for txt, d in _split(t):
        cs = find_coins(txt)
        raw.append(dict(core=txt, whole=txt, d=d, coin=cs[0][1] if cs else ""))
    for r in _merge(raw):
        hc = find_coins(head)
        pieces.append(classify(r["core"], r["whole"], r["d"], head[:40] if head in r["core"] else head,
                               r["coin"] or only or (hc[0][1] if hc else ""), default_coin,
                               bool(NO_SIGNAL.search(t))))
    if has_bottom and not any(p.kind == "call" for p in pieces):
        q = prognosis(t, only or ("BTC" if "BTC" in msg_coins or not msg_coins else msg_coins[0]), posted_ms)
        if q.kind == "call":
            pieces = [x for x in pieces if x.kind in ("update", "recap", "question")] + [q]
        elif not pieces:
            pieces = [q]
    if not pieces:
        f = read_fields(t, 1, only or default_coin or "BTC")
        weak = WEAK_W.search(t)
        if f.any() or _first_update(t) or weak:
            p = classify(t, t, None, "", only, default_coin)
            if p.kind == "no_direction" and weak and not f.any():
                p.kind, p.reason = "news", "news or market commentary, not a call"
            if f.any() or p.event or (msg_coins or NUM.search(mask(t))):
                pieces.append(p)
    labels = re.search(r"\b(?:sl|tp\d?|stop[\s-]?loss|take[\s-]?profit|entry|einstieg|kursziel)\b", t, I)
    for p in pieces:
        p.trading = bool(msg_coins or labels or has_bottom) and bool(re.search(r"\d", t) or p.kind == "call")
    return pieces
