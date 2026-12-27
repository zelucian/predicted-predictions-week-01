"""Offline unit tests for the Steady Harbor Forecasts strategy rules.

Run: python3 -m unittest test_bot -v   (no network, no keys)
"""

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import bot

RACE_END = datetime(2027, 1, 2, 23, 47, tzinfo=timezone.utc)


def view(question="Will the harbour lights stay on?",
         yes=0.85, spread=0.01, volume=100_000.0,
         ends=None, day_move=0.0):
    return {
        "question": question,
        "slug": "will-the-harbour-lights-stay-on",
        "tokens": ["111", "222"],
        "yes_price": yes,
        "no_price": round(1 - yes, 4),
        "spread": spread,
        "volume": volume,
        "ends": ends or (RACE_END + timedelta(days=30)),
        "yes_day_move": day_move,
    }


class FavouriteBandTests(unittest.TestCase):
    def test_mid_band_favourite_is_core(self):
        v = view(yes=0.85)
        side, price = bot.favourite(v)
        self.assertEqual(side, "yes")
        self.assertEqual(bot.classify(v, side, price, RACE_END), "core")

    def test_no_side_favourite_is_core(self):
        v = view(yes=0.15)
        side, price = bot.favourite(v)
        self.assertEqual(side, "no")
        self.assertAlmostEqual(price, 0.85)
        self.assertEqual(bot.classify(v, side, price, RACE_END), "core")

    def test_wider_band_is_ballast_not_core(self):
        for yes in (0.65, 0.69, 0.93, 0.95):
            v = view(yes=yes)
            side, price = bot.favourite(v)
            self.assertEqual(
                bot.classify(v, side, price, RACE_END), "ballast", yes)

    def test_coin_flip_and_near_certain_rejected(self):
        for yes in (0.55, 0.62, 0.96, 0.99):
            v = view(yes=yes)
            side, price = bot.favourite(v)
            self.assertIsNone(bot.classify(v, side, price, RACE_END), yes)

    def test_wide_spread_and_thin_volume_rejected(self):
        v = view(spread=0.03)
        self.assertIsNone(bot.classify(v, "yes", 0.85, RACE_END))
        v = view(volume=5_000.0)
        self.assertIsNone(bot.classify(v, "yes", 0.85, RACE_END))

    def test_end_inside_window_rejected_at_both_tiers(self):
        v = view(ends=RACE_END - timedelta(days=2))
        self.assertIsNone(bot.classify(v, "yes", 0.85, RACE_END))
        v = view(ends=RACE_END + timedelta(hours=12))
        self.assertIsNone(bot.classify(v, "yes", 0.85, RACE_END))

    def test_far_end_is_ballast_then_rejected(self):
        v = view(ends=RACE_END + timedelta(days=400))
        self.assertEqual(bot.classify(v, "yes", 0.85, RACE_END), "ballast")
        v = view(ends=RACE_END + timedelta(days=900))
        self.assertIsNone(bot.classify(v, "yes", 0.85, RACE_END))

    def test_falling_favourite_rejected_both_sides(self):
        v = view(yes=0.85, day_move=-0.08)
        self.assertIsNone(bot.classify(v, "yes", 0.85, RACE_END))
        v = view(yes=0.15, day_move=0.08)  # NO side fell 0.08 today
        self.assertIsNone(bot.classify(v, "no", 0.85, RACE_END))
        v = view(yes=0.15, day_move=-0.08)  # NO side rose; fine
        self.assertEqual(bot.classify(v, "no", 0.85, RACE_END), "core")


class PickingTests(unittest.TestCase):
    def universe_for(self, questions):
        return {bot.normalise(q): {"question": q,
                                   "yes": f"S{i}_YES.POLYMARKET",
                                   "no": f"S{i}_NO.POLYMARKET"}
                for i, q in enumerate(questions)}

    def test_theme_cap_blocks_third_same_story(self):
        questions = [
            "Will Cuba leader resign this year?",
            "Will Cuba economy grow this year?",
            "Will Cuba tourism recover this year?",
            "Will Norway taxes fall this year?",
        ]
        views = [view(question=q, volume=100_000 - i)
                 for i, q in enumerate(questions)]
        picks = bot.pick_candidates(views, self.universe_for(questions),
                                    held={}, cooldown={},
                                    race_end=RACE_END, now=0.0)
        picked = [p["question"] for p in picks]
        self.assertEqual(len([q for q in picked if "Cuba" in q]), 2)
        self.assertIn(questions[3], picked)

    def test_held_and_cooldown_symbols_skipped(self):
        questions = ["Will Norway taxes fall this year?"]
        universe = self.universe_for(questions)
        views = [view(question=questions[0])]
        held = {"S0_YES.POLYMARKET": {"question": questions[0]}}
        self.assertEqual(bot.pick_candidates(
            views, universe, held, {}, RACE_END, 0.0), [])
        cooldown = {"S0_YES.POLYMARKET": 100.0}
        self.assertEqual(bot.pick_candidates(
            views, universe, {}, cooldown, RACE_END, 50.0), [])
        self.assertEqual(len(bot.pick_candidates(
            views, universe, {}, cooldown, RACE_END, 150.0)), 1)

    def test_unmatched_question_skipped_when_universe_known(self):
        views = [view(question="Will Atlantis surface this year?")]
        universe = self.universe_for(["Will Norway taxes fall this year?"])
        self.assertEqual(bot.pick_candidates(
            views, universe, {}, {}, RACE_END, 0.0), [])

    def test_slug_derived_symbol_when_universe_unknown(self):
        views = [view()]
        picks = bot.pick_candidates(views, {}, {}, {}, RACE_END, 0.0)
        self.assertEqual(len(picks), 1)
        self.assertEqual(picks[0]["symbol"],
                         "WILL_THE_HARBOUR_LIGHTS_STAY_ON_YES.POLYMARKET")
        blacklisted = bot.pick_candidates(
            views, {}, {}, {}, RACE_END, 0.0,
            blacklist=[picks[0]["symbol"]])
        self.assertEqual(blacklisted, [])


class DeriveSymbolTests(unittest.TestCase):
    def test_short_slug(self):
        self.assertEqual(
            bot.derive_symbol("us-strike-on-cuba-by-december-31",
                              "no", "123"),
            "US_STRIKE_ON_CUBA_BY_DECEMBER_31_NO.POLYMARKET")

    def test_long_slug_capped_with_digest(self):
        slug = ("will-john-mcentee-win-the-2028-republican-"
                "presidential-nomination")
        symbol = bot.derive_symbol(slug, "no", "999")
        self.assertLessEqual(len(symbol), 64)
        self.assertTrue(symbol.endswith("_NO.POLYMARKET"))
        self.assertRegex(symbol, r"_[0-9A-F]{8}_NO\.POLYMARKET$")


class SizingTests(unittest.TestCase):
    def test_tranche_frac_on_fresh_book(self):
        self.assertAlmostEqual(
            bot.order_usd(100_000, 0.0, bot.TRANCHE_FRAC["core"]), 1_600.0)
        self.assertAlmostEqual(
            bot.order_usd(100_000, 0.0, bot.TRANCHE_FRAC["ballast"]), 800.0)

    def test_deployment_cap_binds(self):
        # 33% already deployed: only 1% of equity of room left.
        self.assertAlmostEqual(
            bot.order_usd(100_000, 33_000.0, 0.016), 1_000.0)
        self.assertEqual(bot.order_usd(100_000, 34_000.0, 0.016), 0.0)
        self.assertEqual(bot.order_usd(100_000, 40_000.0, 0.016), 0.0)

    def test_order_never_above_platform_cap(self):
        for equity in (1_000.0, 100_000.0, 5_000_000.0):
            self.assertLessEqual(bot.order_usd(equity, 0.0, 0.016),
                                 equity * 0.25)


class ExitTests(unittest.TestCase):
    def test_take_profit(self):
        record = {"entry_price": 0.85}
        self.assertIsNotNone(
            bot.exit_reason(record, 0.97, None, RACE_END))
        self.assertIsNone(bot.exit_reason(record, 0.90, None, RACE_END))

    def test_stop_out(self):
        record = {"entry_price": 0.85}
        self.assertIsNotNone(
            bot.exit_reason(record, 0.46, None, RACE_END))  # < 0.85*0.55
        self.assertIsNone(bot.exit_reason(record, 0.60, None, RACE_END))
        record = {"entry_price": 0.72}
        self.assertIsNotNone(
            bot.exit_reason(record, 0.39, None, RACE_END))  # below floor

    def test_end_moved_inside_window(self):
        record = {"entry_price": 0.85}
        ends = RACE_END + timedelta(hours=6)
        self.assertIsNotNone(bot.exit_reason(record, 0.88, ends, RACE_END))
        self.assertIsNone(bot.exit_reason(record, 0.96, ends, RACE_END))


class StateTests(unittest.TestCase):
    def test_tags_monotonic_across_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            first = bot.State(path, "abcd1234")
            tag1 = first.next_tag()
            tag2 = first.next_tag()
            restarted = bot.State(path, "abcd1234")
            tag3 = restarted.next_tag()
            numbers = [int(t.rsplit(".", 1)[1])
                       for t in (tag1, tag2, tag3)]
            self.assertEqual(numbers, sorted(numbers))
            self.assertEqual(len(set(numbers)), 3)
            for tag in (tag1, tag2, tag3):
                self.assertRegex(tag, r"^mf1\.abcd1234\.\d+$")


class MatchingTests(unittest.TestCase):
    def test_normalise_ignores_punctuation_and_case(self):
        self.assertEqual(
            bot.normalise("Will Jean-Luc Mélenchon win?"),
            bot.normalise("will jean luc m lenchon win".replace(" ", "")))

    def test_market_view_rejects_non_yes_no(self):
        market = {"question": "Bengals vs. Colts?",
                  "outcomes": '["Bengals", "Colts"]',
                  "outcomePrices": '["0.6", "0.4"]',
                  "endDate": "2027-02-01T00:00:00Z"}
        self.assertIsNone(bot.market_view(market))

    def test_market_view_parses_yes_no(self):
        market = {"question": "Will it rain?",
                  "outcomes": '["Yes", "No"]',
                  "outcomePrices": '["0.85", "0.15"]',
                  "spread": 0.01, "volume24hr": 50_000,
                  "endDate": "2027-02-01T00:00:00Z",
                  "oneDayPriceChange": 0.02}
        parsed = bot.market_view(market)
        self.assertAlmostEqual(parsed["yes_price"], 0.85)
        self.assertAlmostEqual(parsed["no_price"], 0.15)


if __name__ == "__main__":
    unittest.main()
