"""Steady Harbor Forecasts — a conservative prediction-market race bot.

Runs live on the entrant's own machine against predicted.gg paper markets
for the make.fun bounty predicted-predictions-week-01. The sandbox entry
(main.py) only copies PREDICTED.json; this file is the actual trader and
never runs inside the sandbox.

Scoring is annualized MPPM at gamma = 10 over daily splits, so variance
and left-tail days are punished far harder than raw profit is rewarded,
and only beating the zero-return cash par (MPPM > 0) reaches a paid
place. The strategy is built around that shape:

* Buy the favourite side of liquid binary contracts priced 0.70-0.92.
  Favourites in prediction markets are persistently a touch cheap
  relative to longshots (the favourite-longshot bias), and a favourite
  bought at 0.85 that simply stays likely drifts toward 1 as its end
  approaches. Either effect is small; both are low-variance.
* Only contracts ending at least a day AFTER the race deadline, so no
  position can jump to $0 or $1 inside the scoring window. Positions
  are marked, not resolved, at the deadline.
* Small, staged, diversified sizing: two tranches at least 20 hours
  apart, 1.6% of equity each for core contracts and half that for a
  wider-band ballast tier, at most 12 contracts, at most 34% of equity
  deployed in total, and no order above 4% of equity (the platform cap
  is 25%). The rest stays cash.
* Theme cap: no content word may appear in more than two held
  questions, so one news story cannot dominate the book.
* Exits cut the left tail gamma = 10 hates: take profit at 0.965, stop
  out if a contract falls to 55% of its entry price (or below 0.40),
  and flatten everything if equity ever draws down 6% from its peak.
* No new entries in the last 36 hours of the race; exits stay live
  until the deadline, then trading stops.

Prices come from Polymarket's public Gamma API (predicted.gg serves no
quotes); contracts are matched to predicted.gg symbols by normalised
question text when the instruments list is reachable, and otherwise by
deriving the symbol from the market slug (predicted.gg's naming
scheme) and blacklisting any symbol the venue refuses. Only plain
Yes/No markets are traded. Every race
order is tagged client_order_id "mf1.<commit8>.<n>" with a counter that
is persisted before the order is sent, so a restart never reuses a tag.
Order POSTs are never retried on an ambiguous failure: the next cycle
reconciles against the positions endpoint instead.

Configuration (environment, never committed):
  RACE_COMMIT8        first 8 hex chars of the submitted commit (required)
  CT_API_KEY          predicted.gg agent key, or
  PREDICTED_CRED_FILE JSON file holding {"api_key": ...}
                      (default ~/.config/predicted-predictions-week-01/agent.json)
  BOT_STATE_FILE      state JSON path (default beside the cred file)
  RACE_END            ISO deadline override (default 2027-01-02T23:47:00Z)
  POLL_SEC            seconds between cycles (default 300)
  DRY_RUN             "1" logs decisions without sending orders
  ONCE                "1" runs a single cycle and exits
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

API_BASE = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg")
GAMMA_BASE = "https://gamma-api.polymarket.com"
USER_AGENT = "steady-harbor-forecasts/1.0"
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")

# --- strategy constants -------------------------------------------------
PRICE_FLOOR = 0.70          # core favourite band
PRICE_CEIL = 0.92           # above this the remaining drift is too thin
BALLAST_FLOOR = 0.63        # ballast tier: wider band, half size
BALLAST_CEIL = 0.95
MAX_SPREAD = 0.02
MIN_VOLUME_24H = 20_000.0
END_AFTER_DEADLINE_DAYS = 1     # never resolve inside the window
END_HORIZON_DAYS = 180          # core: far-dated contracts barely drift
BALLAST_HORIZON_DAYS = 700      # ballast may sit further out
ADVERSE_DAY_MOVE = 0.05         # skip favourites falling fast today
MAX_POSITIONS = 12
TRANCHE_FRAC = {"core": 0.016, "ballast": 0.008}  # per tranche, of equity
TRANCHES = 2                    # staged entry, at least 20h apart
TRANCHE_GAP_SEC = 20 * 3600
DEPLOY_CAP_FRAC = 0.34          # total deployed cap
ORDER_CAP_FRAC = 0.04           # per-order cap (platform allows 0.25)
MIN_ORDER_USD = 500.0
ENTRIES_PER_CYCLE = 4
TAKE_PROFIT = 0.965
STOP_RATIO = 0.55               # stop at 55% of entry price ...
STOP_FLOOR = 0.40               # ... or below this absolute price
DRAWDOWN_HALT = 0.06            # flatten + halt at -6% from peak equity
ENTRY_CUTOFF_HOURS = 36         # no new entries this close to deadline
COOLDOWN_HOURS = 24             # after an exit, leave that symbol alone
UNIVERSE_REFRESH_SEC = 12 * 3600
STOPWORDS = {
    "will", "the", "a", "an", "in", "on", "by", "of", "to", "be", "is",
    "are", "does", "do", "before", "after", "than", "more", "less",
    "2026", "2027", "2028", "january", "february", "march", "april",
    "may", "june", "july", "august", "september", "october", "november",
    "december", "dec", "jan", "feb", "mar", "apr", "jun", "jul", "aug",
    "sep", "oct", "nov", "year", "win", "wins", "next", "first", "new",
    "election", "president", "presidential",
}


def log(message: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{stamp}] {message}", flush=True)


def normalise(text: str) -> str:
    """Question text reduced to lowercase alphanumerics, for matching."""
    return re.sub(r"[^a-z0-9]", "", text.lower())


def content_words(question: str) -> set[str]:
    words = re.findall(r"[a-z][a-z0-9]+", question.lower())
    return {w for w in words if len(w) >= 4 and w not in STOPWORDS}


def parse_time(raw: str) -> datetime | None:
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


# --- HTTP ---------------------------------------------------------------
class Http:
    def __init__(self, api_key: str):
        self.api_key = api_key

    def _request(self, method: str, url: str, payload=None, auth=False):
        data = None if payload is None else json.dumps(payload).encode()
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("User-Agent", USER_AGENT)
        req.add_header("Accept", "application/json")
        if payload is not None:
            req.add_header("Content-Type", "application/json")
        if auth:
            req.add_header("Authorization", f"Bearer {self.api_key}")
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def get(self, url: str, auth=False, tries: int = 6):
        """GET with backoff. The instruments endpoint drops connections
        often; reads are safe to retry, writes are not."""
        delay = 3.0
        last = None
        for _ in range(tries):
            try:
                return self._request("GET", url, auth=auth)
            except Exception as exc:  # connection drop, timeout, 5xx
                last = exc
                time.sleep(delay)
                delay = min(delay * 1.7, 20.0)
        raise RuntimeError(f"GET {url} failed after {tries} tries: {last}")

    def post_order(self, payload: dict) -> dict:
        """One attempt only. An ambiguous failure must never resend the
        same client_order_id; the caller reconciles via positions."""
        return self._request("POST", f"{API_BASE}/v1/orders",
                             payload=payload, auth=True)


# --- persistent state ---------------------------------------------------
class State:
    def __init__(self, path: Path, commit8: str):
        self.path = path
        self.commit8 = commit8
        self.data: dict = {}
        if path.is_file():
            try:
                self.data = json.loads(path.read_text())
            except (ValueError, OSError):
                log(f"state file unreadable, starting fresh: {path}")
        # A fresh counter starts at the clock so tags can never collide
        # with ones a lost state file already sent.
        self.data.setdefault("counter", int(time.time()))
        self.data.setdefault("held", {})       # symbol -> entry record
        self.data.setdefault("cooldown", {})   # symbol -> unix time
        self.data.setdefault("peak_equity", 0.0)
        self.data.setdefault("halted", False)
        self.data.setdefault("universe", {})   # norm question -> sides
        self.data.setdefault("universe_at", 0.0)
        self.data.setdefault("blacklist", [])  # symbols the venue refused

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1))
        tmp.replace(self.path)

    def next_tag(self) -> str:
        self.data["counter"] += 1
        self.save()  # persist BEFORE sending: never reuse a tag
        return f"mf1.{self.commit8}.{self.data['counter']}"


# --- market data --------------------------------------------------------
def fetch_universe(http: Http) -> dict:
    """predicted.gg open prediction contracts, keyed by normalised
    question: {norm: {"question": str, "yes": symbol, "no": symbol}}."""
    universe: dict = {}
    cursor = ""
    for _ in range(12):
        url = (f"{API_BASE}/v1/instruments?asset_class=prediction"
               f"&resolution_status=open&limit=50")
        if cursor:
            url += f"&cursor={urllib.parse.quote(cursor, safe='')}"
        page = http.get(url, auth=True, tries=5)
        for item in page.get("items", []):
            if not item.get("tradable") or item.get("close_only"):
                continue
            symbol = item.get("symbol", "")
            if not symbol.endswith(".POLYMARKET"):
                continue
            entry = universe.setdefault(
                normalise(item["name"]),
                {"question": item["name"], "yes": None, "no": None})
            entry[item["outcome_side"]] = symbol
        if not page.get("has_more"):
            break
        cursor = page.get("next_cursor") or ""
        if not cursor:
            break
    return universe


def fetch_gamma(http: Http) -> list[dict]:
    """Most-traded active Polymarket markets (public, no key)."""
    markets: list[dict] = []
    for offset in range(0, 1000, 100):
        url = (f"{GAMMA_BASE}/markets?active=true&closed=false"
               f"&order=volume24hr&ascending=false&limit=100"
               f"&offset={offset}")
        try:
            markets.extend(http.get(url, tries=3))
        except RuntimeError as exc:
            log(f"gamma page offset={offset} skipped: {exc}")
    return markets


def market_view(market: dict) -> dict | None:
    """One Gamma market reduced to what the strategy needs, or None."""
    try:
        outcomes = json.loads(market["outcomes"])
        prices = [float(p) for p in json.loads(market["outcomePrices"])]
        tokens = json.loads(market.get("clobTokenIds") or "[]")
    except (KeyError, ValueError, TypeError):
        return None
    if outcomes != ["Yes", "No"] or len(prices) != 2:
        return None
    ends = parse_time(market.get("endDate", ""))
    if ends is None:
        return None
    return {
        "question": market.get("question", ""),
        "slug": market.get("slug", ""),
        "tokens": tokens if len(tokens) == 2 else ["", ""],
        "yes_price": prices[0],
        "no_price": prices[1],
        "spread": float(market.get("spread") or 1.0),
        "volume": float(market.get("volume24hr") or 0.0),
        "ends": ends,
        "yes_day_move": float(market.get("oneDayPriceChange") or 0.0),
    }


def derive_symbol(slug: str, side: str, token: str) -> str:
    """predicted.gg's symbol for one side of a Polymarket market,
    derived from the slug the way the venue names it: uppercased,
    non-alphanumerics folded to underscores, capped at 64 chars with
    an 8-hex digest tail when the slug is long."""
    suffix = f"_{side.upper()}.POLYMARKET"
    stem = re.sub(r"[^A-Z0-9]+", "_", slug.upper()).strip("_")
    room = 64 - len(suffix)
    if len(stem) > room:
        digest = hashlib.sha256(
            f"{stem}:{token}".encode()).hexdigest()[:8].upper()
        stem = f"{stem[:room - 9].rstrip('_')}_{digest}"
    return stem + suffix


def favourite(view: dict) -> tuple[str, float]:
    if view["yes_price"] >= view["no_price"]:
        return "yes", view["yes_price"]
    return "no", view["no_price"]


def classify(view: dict, side: str, price: float,
             race_end: datetime) -> str | None:
    """Tier for a favourite: "core", "ballast", or None to skip it.

    Core is the tight band ending soon after the deadline. Ballast is
    the wider band (or a core-priced contract ending further out) at
    half size: the listed universe is small, and a few ballast
    positions diversify the book and its fill count without letting
    any single contract matter much. Nothing ending inside the window
    is ever bought, at either tier.
    """
    if view["spread"] > MAX_SPREAD or view["volume"] < MIN_VOLUME_24H:
        return None
    if view["ends"] < race_end + timedelta(days=END_AFTER_DEADLINE_DAYS):
        return None
    move = view["yes_day_move"] if side == "yes" else -view["yes_day_move"]
    if move < -ADVERSE_DAY_MOVE:
        return None
    core_price = PRICE_FLOOR <= price <= PRICE_CEIL
    if core_price and view["ends"] <= race_end + timedelta(
            days=END_HORIZON_DAYS):
        return "core"
    if BALLAST_FLOOR <= price <= BALLAST_CEIL and view["ends"] <= \
            race_end + timedelta(days=BALLAST_HORIZON_DAYS):
        return "ballast"
    return None


def pick_candidates(views: list[dict], universe: dict, held: dict,
                    cooldown: dict, race_end: datetime,
                    now: float, blacklist=()) -> list[dict]:
    """Ranked buyable favourites honouring the theme cap against both
    held positions and earlier picks in the same list. Words appearing
    in a large share of the whole pool are generic market boilerplate,
    not a theme, and never trigger the cap."""
    pool = [v for v in views if normalise(v["question"]) in universe] \
        if universe else views
    doc_freq: dict[str, int] = {}
    for view in pool:
        for word in content_words(view["question"]):
            doc_freq[word] = doc_freq.get(word, 0) + 1
    generic = {w for w, n in doc_freq.items()
               if n > max(3, len(pool) // 4)}

    def theme_words(question: str) -> set[str]:
        return content_words(question) - generic

    theme_counts: dict[str, int] = {}
    for record in held.values():
        for word in theme_words(record.get("question", "")):
            theme_counts[word] = theme_counts.get(word, 0) + 1
    ranked = []
    for view in views:
        side, price = favourite(view)
        tier = classify(view, side, price, race_end)
        if tier is None:
            continue
        entry = universe.get(normalise(view["question"]))
        if entry and entry.get(side):
            symbol = entry[side]
        elif universe:
            continue  # listed set known; this market is not in it
        elif view.get("slug"):
            token = view["tokens"][0 if side == "yes" else 1]
            symbol = derive_symbol(view["slug"], side, token)
        else:
            continue
        if symbol in held or symbol in blacklist \
                or cooldown.get(symbol, 0) > now:
            continue
        ranked.append({**view, "side": side, "price": price,
                       "symbol": symbol, "tier": tier})
    # Core before ballast, tightest spread first, then most traded.
    ranked.sort(key=lambda c: (c["tier"] != "core",
                               round(c["spread"], 3), -c["volume"]))
    picks = []
    for cand in ranked:
        words = theme_words(cand["question"])
        if any(theme_counts.get(w, 0) >= 2 for w in words):
            continue
        for word in words:
            theme_counts[word] = theme_counts.get(word, 0) + 1
        picks.append(cand)
    return picks


def exit_reason(record: dict, price: float, ends: datetime | None,
                race_end: datetime) -> str | None:
    """Why a held contract should be sold now, or None to keep holding."""
    if price >= TAKE_PROFIT:
        return f"take profit at {price:.3f}"
    entry = float(record.get("entry_price") or price)
    if price <= max(STOP_FLOOR, entry * STOP_RATIO):
        return f"stop out at {price:.3f} (entry {entry:.3f})"
    if ends is not None and ends <= race_end + timedelta(hours=12) \
            and price < 0.94:
        return "end moved inside the window; avoid the binary jump"
    return None


def order_usd(equity: float, deployed: float, frac: float) -> float:
    """Dollars for one tranche, honouring every cap at once."""
    room = equity * DEPLOY_CAP_FRAC - deployed
    return max(0.0, min(equity * frac, equity * ORDER_CAP_FRAC, room))


# --- the bot ------------------------------------------------------------
class HarborBot:
    def __init__(self, http: Http, state: State, race_end: datetime,
                 dry_run: bool):
        self.http = http
        self.state = state
        self.race_end = race_end
        self.dry_run = dry_run

    def account_equity(self) -> float:
        account = self.http.get(f"{API_BASE}/v1/account", auth=True)
        equity = float(account.get("equity") or 0.0)
        if not math.isfinite(equity) or equity <= 0:
            raise RuntimeError(f"bad equity in account reply: {equity}")
        return equity

    def positions(self) -> dict[str, dict]:
        payload = self.http.get(f"{API_BASE}/v1/positions", auth=True)
        rows = payload.get("items", []) if isinstance(payload, dict) else []
        out = {}
        for row in rows:
            qty = float(row.get("qty") or 0.0)
            if qty > 0 and row.get("asset_class") in (None, "prediction"):
                out[row["symbol"]] = {"qty": qty,
                                      "qty_text": str(row.get("qty"))}
        return out

    def send(self, payload: dict, describe: str) -> str:
        """Returns "sent", "refused", "unknown", or "dry"."""
        tag = payload["client_order_id"]
        if self.dry_run:
            log(f"DRY-RUN would send {describe} tag={tag}")
            return "dry"
        try:
            reply = self.http.post_order(payload)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")[:300]
            log(f"order refused {describe} tag={tag}: HTTP {exc.code} {body}")
            return "refused"
        except Exception as exc:
            # Outcome unknown: never resend this tag. Positions next
            # cycle will show whether it landed.
            log(f"order outcome unknown {describe} tag={tag}: {exc}")
            return "unknown"
        order = reply.get("order", {}) if isinstance(reply, dict) else {}
        log(f"sent {describe} tag={tag} status={order.get('status')} "
            f"filled_qty={order.get('filled_qty')}")
        return "sent"

    def sell_all(self, symbol: str, qty_text: str, why: str) -> None:
        tag = self.state.next_tag()
        outcome = self.send({
            "client_order_id": tag, "symbol": symbol,
            "asset_class": "prediction", "side": "sell", "type": "market",
            "qty": qty_text, "time_in_force": "gtc",
        }, f"sell {qty_text} {symbol} ({why})")
        if outcome == "sent":
            self.state.data["held"].pop(symbol, None)
            self.state.data["cooldown"][symbol] = \
                time.time() + COOLDOWN_HOURS * 3600
            self.state.save()

    def refresh_universe(self) -> dict:
        cached = self.state.data["universe"]
        age = time.time() - float(self.state.data["universe_at"] or 0)
        if cached and age < UNIVERSE_REFRESH_SEC:
            return cached
        try:
            universe = fetch_universe(self.http)
        except Exception as exc:
            log(f"universe refresh failed, keeping cache "
                f"({len(cached)} markets): {exc}")
            # Retry in 10 minutes, not every cycle: slug-derived
            # symbols carry the bot meanwhile.
            self.state.data["universe_at"] = \
                time.time() - UNIVERSE_REFRESH_SEC + 600
            self.state.save()
            return cached
        if universe:
            self.state.data["universe"] = universe
            self.state.data["universe_at"] = time.time()
            self.state.save()
            log(f"universe refreshed: {len(universe)} markets")
            return universe
        return cached

    def cycle(self) -> None:
        now = datetime.now(timezone.utc)
        if now >= self.race_end:
            log("race deadline passed; trading stopped")
            return
        equity = self.account_equity()
        peak = max(float(self.state.data["peak_equity"]), equity)
        self.state.data["peak_equity"] = peak
        positions = self.positions()
        held = self.state.data["held"]
        # Adopt anything held that state does not know (e.g. an order
        # whose reply was lost, or a state file reset).
        for symbol in positions:
            if symbol not in held:
                held[symbol] = {"question": "", "side": "",
                                "entry_price": 0.0,
                                "adopted_at": time.time()}
                log(f"adopted held position {symbol} "
                    f"qty={positions[symbol]['qty_text']}")
        for symbol in list(held):
            if symbol not in positions:
                held.pop(symbol)  # resolved or sold elsewhere
        self.state.save()

        universe = self.refresh_universe()
        views = [v for v in (market_view(m) for m in fetch_gamma(self.http))
                 if v is not None]
        by_question = {normalise(v["question"]): v for v in views}
        # Price held contracts through their stored question; adopted
        # ones are matched back through the universe map.
        symbol_question = {}
        for entry in universe.values():
            for side in ("yes", "no"):
                if entry.get(side):
                    symbol_question[entry[side]] = (entry["question"], side)

        deployed = 0.0
        price_by_symbol: dict[str, float] = {}
        for symbol, pos in positions.items():
            record = held.get(symbol, {})
            question = record.get("question") or \
                symbol_question.get(symbol, ("", ""))[0]
            side = record.get("side") or \
                symbol_question.get(symbol, ("", ""))[1]
            view = by_question.get(normalise(question)) if question else None
            if view is None or side not in ("yes", "no"):
                log(f"no price for held {symbol}; holding blind")
                continue
            price = view[f"{side}_price"]
            price_by_symbol[symbol] = price
            if not record.get("entry_price"):
                record["entry_price"] = price
                record["question"] = question
                record["side"] = side
            deployed += pos["qty"] * price
            reason = exit_reason(record, price, view["ends"], self.race_end)
            if reason:
                self.sell_all(symbol, pos["qty_text"], reason)
        self.state.save()
        log(f"equity=${equity:,.2f} peak=${peak:,.2f} "
            f"positions={len(positions)} deployed≈${deployed:,.2f} "
            f"({deployed / equity:.1%} of equity)")

        if self.state.data["halted"]:
            log("halted after drawdown guard; no new entries")
            return
        if equity <= peak * (1 - DRAWDOWN_HALT):
            log(f"drawdown guard: equity {equity:,.2f} is "
                f"{1 - equity / peak:.1%} below peak; flattening + halting")
            for symbol, pos in list(self.positions().items()):
                self.sell_all(symbol, pos["qty_text"], "drawdown guard")
            self.state.data["halted"] = True
            self.state.save()
            return
        if now >= self.race_end - timedelta(hours=ENTRY_CUTOFF_HOURS):
            log("inside entry cutoff; exits only")
            return

        # Second tranches: staged entry averages the entry price and
        # spreads fills across days instead of one burst at the open.
        for symbol, record in list(held.items()):
            if int(record.get("tranches", TRANCHES)) >= TRANCHES:
                continue
            if time.time() - float(record.get("last_tranche_at", 0)) \
                    < TRANCHE_GAP_SEC:
                continue
            price = price_by_symbol.get(symbol)
            if price is None or not (0.60 <= price <= 0.96):
                continue
            dollars = order_usd(equity, deployed,
                                TRANCHE_FRAC[record.get("tier", "core")])
            if dollars < MIN_ORDER_USD:
                continue
            tag = self.state.next_tag()
            outcome = self.send({
                "client_order_id": tag, "symbol": symbol,
                "asset_class": "prediction", "side": "buy",
                "type": "market", "notional": f"{dollars:.2f}",
                "time_in_force": "gtc",
            }, f"buy tranche 2 ${dollars:,.2f} {symbol} @~{price:.3f}")
            if outcome in ("sent", "dry"):
                deployed += dollars
                if outcome == "sent":
                    record["tranches"] = int(record.get("tranches", 1)) + 1
                    record["last_tranche_at"] = time.time()
                    self.state.save()
        if len(positions) >= MAX_POSITIONS:
            return

        picks = pick_candidates(views, universe, held,
                                self.state.data["cooldown"],
                                self.race_end, time.time(),
                                blacklist=self.state.data["blacklist"])
        log(f"{len(picks)} buyable favourites after filters "
            f"(universe={'listed' if universe else 'slug-derived'})")
        opened = 0
        attempts = 0
        for cand in picks:
            if opened >= ENTRIES_PER_CYCLE or attempts >= 10:
                break
            if len(positions) + opened >= MAX_POSITIONS:
                break
            dollars = order_usd(equity, deployed,
                                TRANCHE_FRAC[cand["tier"]])
            if dollars < MIN_ORDER_USD:
                log(f"deployment cap reached; skipping {cand['symbol']}")
                break
            attempts += 1
            tag = self.state.next_tag()
            outcome = self.send({
                "client_order_id": tag, "symbol": cand["symbol"],
                "asset_class": "prediction", "side": "buy",
                "type": "market", "notional": f"{dollars:.2f}",
                "time_in_force": "gtc",
            }, f"buy tranche 1 ${dollars:,.2f} {cand['symbol']} "
               f"[{cand['tier']}] @~{cand['price']:.3f} "
               f"ends {cand['ends'].date()}")
            if outcome == "refused":
                # Not listed on the venue (or close-only): never retry.
                if cand["symbol"] not in self.state.data["blacklist"]:
                    self.state.data["blacklist"].append(cand["symbol"])
                    self.state.save()
                continue
            if outcome in ("sent", "dry"):
                opened += 1
                deployed += dollars
                if outcome == "sent":
                    held[cand["symbol"]] = {
                        "question": cand["question"],
                        "side": cand["side"],
                        "entry_price": cand["price"],
                        "tier": cand["tier"],
                        "tranches": 1,
                        "last_tranche_at": time.time(),
                        "opened_at": time.time(),
                    }
                    self.state.save()


def load_api_key() -> str:
    key = os.environ.get("CT_API_KEY", "").strip()
    if key:
        return key
    cred = Path(os.environ.get(
        "PREDICTED_CRED_FILE",
        "~/.config/predicted-predictions-week-01/agent.json")).expanduser()
    if cred.is_file():
        return str(json.loads(cred.read_text()).get("api_key", "")).strip()
    return ""


def main() -> int:
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not COMMIT8_RE.match(commit8):
        print("RACE_COMMIT8 must be 8 hex chars of the submitted commit",
              file=sys.stderr)
        return 2
    api_key = load_api_key()
    if not api_key:
        print("no API key: set CT_API_KEY or PREDICTED_CRED_FILE",
              file=sys.stderr)
        return 2
    race_end = parse_time(os.environ.get(
        "RACE_END", "2027-01-02T23:47:00Z")) or \
        datetime(2027, 1, 2, 23, 47, tzinfo=timezone.utc)
    state_path = Path(os.environ.get(
        "BOT_STATE_FILE",
        "~/.config/predicted-predictions-week-01/state.json")).expanduser()
    bot = HarborBot(Http(api_key), State(state_path, commit8), race_end,
                    dry_run=os.environ.get("DRY_RUN") == "1")
    poll = max(60, int(os.environ.get("POLL_SEC", "300")))
    log(f"Steady Harbor Forecasts starting commit8={commit8} "
        f"race_end={race_end.isoformat()} poll={poll}s "
        f"dry_run={bot.dry_run}")
    while True:
        try:
            bot.cycle()
        except Exception as exc:
            log(f"cycle error (will retry next poll): {exc}")
        if os.environ.get("ONCE") == "1":
            return 0
        time.sleep(poll)


if __name__ == "__main__":
    raise SystemExit(main())
