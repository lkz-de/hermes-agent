"""Seal a random 30% of the calls before anyone computes how they turned out.

What this protects against: accidents and quiet peeking. Sealed calls are encrypted to
the separate scorer's public key, so this process cannot reopen what it sealed.
What it does not protect against: a person who holds the scorer's key, or who still has
the original call log. Move the log out of reach after sealing.

Encryption is a standard sealed box: one-time X25519 key, HKDF, ChaCha20-Poly1305. The
Python standard library has no public-key encryption, hence the `cryptography` package.
"""
import argparse, json, math, random, secrets
from collections import Counter
from dataclasses import fields
from pathlib import Path
from cryptography.hazmat.primitives import hashes, serialization as ser
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from . import ledger
from .engine import Call
from .prices import data_dir

SHARE = 0.30
NEAR_MS = 10 * 60_000        # similar levels this close together: one call
NEAR_TOL = 0.005
REPEAT_MS = 24 * 3_600_000   # exactly the same levels this close together: one call
MAGIC = b"callscorer-seal-1\n"
FIELDS = {f.name for f in fields(Call)}


class SealError(ValueError):
    pass


# --- calls in and out -------------------------------------------------------

def check_call(d):
    """One plain dict -> Call. Only fields a call has when it is posted are accepted, so an
    outcome under any name is refused."""
    if not isinstance(d, dict):
        raise SealError("each call must be an object")
    extra, missing = set(d) - FIELDS, {"id", "source", "posted_at", "side"} - set(d)
    if extra:
        raise SealError(f"call {d.get('id')!r} has fields a new call cannot have (an outcome?): {sorted(extra)}")
    if missing:
        raise SealError(f"call {d.get('id')!r} lacks {sorted(missing)}")
    c = Call(**d)

    def price(x):
        if x is None or (isinstance(x, float) and math.isnan(x)):
            return math.nan
        if isinstance(x, bool) or not isinstance(x, (int, float)) or not 0 < x < math.inf:
            raise SealError(f"call {c.id!r}: {x!r} is not a price")
        return float(x)

    def whole(x, low):
        return type(x) is int and x >= low

    if not all(isinstance(x, str) and x.strip() for x in (c.id, c.source, c.symbol)):
        raise SealError(f"call {c.id!r}: id, source and symbol must be text")
    if not whole(c.side, -1) or c.side not in (1, -1):
        raise SealError(f"call {c.id!r}: side must be 1 or -1")
    if not whole(c.posted_at, 10**12):
        raise SealError(f"call {c.id!r}: posted_at must be whole milliseconds, UTC")
    if not whole(c.max_hold_min, 1) or not whole(c.entry_valid_min, 1) or type(c.made_up) is not bool:
        raise SealError(f"call {c.id!r}: bad max_hold_min, entry_valid_min or made_up")
    if not isinstance(c.targets, list) or any(x is None for x in c.targets):
        raise SealError(f"call {c.id!r}: targets must be a list of prices")
    c.entry, c.stop, c.targets = price(c.entry), price(c.stop), [price(t) for t in c.targets]
    if not isinstance(c.target_pct, list) or any(x is None for x in c.target_pct):
        raise SealError(f"call {c.id!r}: target_pct must be a list of percentages")
    c.stop_pct, c.target_pct = price(c.stop_pct), [price(t) for t in c.target_pct]
    if any(math.isnan(t) for t in c.targets):
        raise SealError(f"call {c.id!r}: targets must be a list of prices")
    return c


def plain(c):
    """Call -> dict that is valid JSON (no NaN)."""
    return {k: None if isinstance(v, float) and math.isnan(v) else v for k, v in c.dict().items()}


def read_calls(path):
    calls = [check_call(d) for d in json.loads(Path(path).read_text(encoding="utf-8"))]
    if len({c.id for c in calls}) != len(calls):
        raise SealError("two calls share an id")
    return calls


# --- keeping copies together ------------------------------------------------

def _levels(c):
    return [c.entry, c.stop, c.stop_pct, *c.targets, *c.target_pct]


def _same_bet(a, b):
    """a and b: same symbol and side, b not earlier than a."""
    gap = b.posted_at - a.posted_at
    if gap <= NEAR_MS and all(math.isnan(x) or math.isnan(y) or abs(x / y - 1) <= NEAR_TOL
                              for x, y in zip(_levels(a), _levels(b))):
        return True  # a level missing from one copy does not make it a different call
    return (gap <= REPEAT_MS and not all(map(math.isnan, _levels(a)))
            and str(_levels(a)) == str(_levels(b)))


def groups(calls):
    """Lists of indexes that must land on the same side, whatever source posted them."""
    parent = list(range(len(calls)))

    def root(i):
        while parent[i] != i:
            parent[i] = i = parent[parent[i]]
        return i

    kinds = {}
    for i in sorted(range(len(calls)), key=lambda i: calls[i].posted_at):
        kinds.setdefault((calls[i].symbol, calls[i].side), []).append(i)
    for ids in kinds.values():
        for n, i in enumerate(ids):
            for j in ids[n + 1:]:
                if calls[j].posted_at - calls[i].posted_at > REPEAT_MS:
                    break
                if root(i) != root(j) and _same_bet(calls[i], calls[j]):
                    parent[root(j)] = root(i)
    out = {}
    for i in range(len(calls)):
        out.setdefault(root(i), []).append(i)
    return list(out.values())


def split(calls, rng):
    """Indexes to seal: about SHARE of every source, whole groups only."""
    left = {s: round(SHARE * n) for s, n in Counter(c.source for c in calls).items()}
    sealed, gs = set(), groups(calls)
    rng.shuffle(gs)
    for g in gs:
        n = Counter(calls[i].source for i in g)
        # take the group if that brings the sources nearer to their share
        if sum(abs(left[s] - k) - abs(left[s]) for s, k in n.items()) < 0:
            sealed.update(g)
            for s, k in n.items():
                left[s] -= k
    return sealed, gs


# --- encryption -------------------------------------------------------------

def _box_key(shared, eph, pub):
    return HKDF(hashes.SHA256(), 32, None, MAGIC + eph + pub).derive(shared)


def raw(pub):
    return pub.public_bytes(ser.Encoding.Raw, ser.PublicFormat.Raw)


def encrypt(data, pub):
    e = X25519PrivateKey.generate()
    eph = raw(e.public_key())
    k = _box_key(e.exchange(pub), eph, raw(pub))
    return MAGIC + eph + ChaCha20Poly1305(k).encrypt(bytes(12), data, MAGIC)  # key used once, so a fixed nonce is safe


def decrypt(blob, key):
    n = len(MAGIC)
    if blob[:n] != MAGIC:
        raise SealError("not a sealed file")
    eph = blob[n:n + 32]
    k = _box_key(key.exchange(X25519PublicKey.from_public_bytes(eph)), eph, raw(key.public_key()))
    return ChaCha20Poly1305(k).decrypt(bytes(12), blob[n + 32:], MAGIC)


# --- the one-time act -------------------------------------------------------

def _mark(symbol, side, minute):
    return ledger.digest([symbol, side, minute])[:24]


def seal(calls, public_key, out, registry=None):
    """Write open.json, sealed.bin, manifest.json into the new folder `out`. Returns the manifest.

    The registry remembers every call ever offered (by symbol, side and minute), so the
    same calls, also renamed, reordered or slightly edited, cannot be drawn a second time.
    """
    calls = [check_call(plain(c)) for c in calls]
    if not calls or len({c.id for c in calls}) != len(calls):
        raise SealError("no calls, or two calls share an id")
    out, registry = Path(out), Path(registry or data_dir() / "seal-registry.jsonl")
    seed = secrets.token_bytes(32)
    chosen, gs = split(calls, random.Random(seed))
    order = sorted(range(len(calls)), key=lambda i: (calls[i].posted_at, calls[i].id))
    open_b = json.dumps([plain(calls[i]) for i in order if i not in chosen], indent=1, allow_nan=False).encode()
    # The seed stays inside: with it anyone could repeat the draw.
    sealed_b = encrypt(ledger.canon({"seed": seed.hex(), "calls": [plain(calls[i]) for i in order if i in chosen]}),
                       public_key)
    marks = sorted({_mark(c.symbol, c.side, c.posted_at // 60_000) for c in calls})
    near = NEAR_MS // 60_000

    def unseen(recs):
        old = {m for r in recs for m in r["body"]["marks"]}
        hit = [c.id for c in calls if any(_mark(c.symbol, c.side, c.posted_at // 60_000 + d) in old
                                          for d in range(-near, near + 1))]
        if hit:
            raise SealError(f"{len(hit)} calls were already drawn once, or match one that was: {hit[:5]}. "
                            "Drawing twice would leak sealed calls. Pass only new calls.")

    out.mkdir(parents=True)  # an existing folder is refused
    try:
        rec = ledger.append(registry, {"open_sha256": ledger.digest(open_b), "sealed_sha256": ledger.digest(sealed_b),
                                       "marks": marks}, unseen)
    except Exception:
        out.rmdir()
        raise
    found, hid = Counter(c.source for c in calls), Counter(calls[i].source for i in chosen)
    man = {"created_ms": rec["at"], "share": SHARE,
           "sources": {s: {"found": n, "open": n - hid[s], "sealed": hid[s]} for s, n in sorted(found.items())},
           "groups": len(gs), "largest_group": max(map(len, gs)),
           "scorer_public_key": raw(public_key).hex(), "open_sha256": ledger.digest(open_b),
           "sealed_sha256": ledger.digest(sealed_b), "registry_head": rec["hash"]}
    for name, data in (("open.json", open_b), ("sealed.bin", sealed_b),
                       ("manifest.json", json.dumps(man, indent=1).encode())):
        (out / name).write_bytes(data)
    return man


def main(argv=None):
    p = argparse.ArgumentParser(prog="callscorer.seal", description="Seal a random 30% of the calls, once.")
    p.add_argument("calls", help="JSON list of extracted calls, without outcomes")
    p.add_argument("--public-key", required=True, help="public.key made by `callscorer.final_scorer init`")
    p.add_argument("--out", required=True, help="new folder for open.json, sealed.bin, manifest.json")
    a = p.parse_args(argv)
    pub = X25519PublicKey.from_public_bytes(bytes.fromhex(Path(a.public_key).read_text().strip()))
    print(json.dumps(seal(read_calls(a.calls), pub, a.out), indent=1))
    print("Now move the original call log out of reach: anyone who has it can work out what was sealed.")


if __name__ == "__main__":
    main()
