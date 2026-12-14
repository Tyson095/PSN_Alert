"""Tests for the shared monitoring core.

Covers the four areas that matter for correctness in GitHub Actions:

* state persistence across separate processes,
* stock transitions (including the "unknown is never out of stock" rule),
* price-drop detection,
* duplicate-alert prevention.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from urllib.parse import unquote
from zoneinfo import ZoneInfo

import pytest
from bs4 import BeautifulSoup

from psn_gift_card_alert_bot import core

TZ = ZoneInfo("Asia/Kolkata")
T0 = "2026-11-08T09:00:00+05:30"
T1 = "2026-11-08T09:30:00+05:30"
T2 = "2026-11-08T10:00:00+05:30"


def product(**overrides):
    base = {
        "id": "rooter-psn-1000",
        "retailer": "Rooter",
        "denomination": 1000,
        "url": "https://shop.rooter.gg/product/playstation-gift-cards",
        "extractor": "rooter_rsc",
        "variant_pattern": r"Rs\.1000\b",
        "enabled": True,
    }
    base.update(overrides)
    return base


def observation(status=core.IN_STOCK, price=985.0, discount="", cashback="",
                ok=True, error="", note=""):
    return {
        "ok": ok, "status": status, "price": price, "discount": discount,
        "cashback": cashback, "error": error, "note": note,
    }


@pytest.fixture(autouse=True)
def _no_retry_sleep(monkeypatch):
    """Zero the retry backoff so failure tests never sleep for real."""
    monkeypatch.setattr(core, "FETCH_RETRY_BACKOFF", 0.0)


# =========================================================================== #
# 1. State persistence
# =========================================================================== #
class TestStatePersistence:
    def test_missing_state_file_returns_default(self, tmp_path):
        state = core.load_state(tmp_path / "absent.json")
        assert state["products"] == {}
        assert state["events"] == []
        # The chat id is configuration (TELEGRAM_CHAT_ID), never state.
        assert "chat_id" not in state
        assert state["last_daily_report_date"] == ""

    def test_round_trip_preserves_contents(self, tmp_path):
        path = tmp_path / "state.json"
        state = core.default_state()
        state["last_daily_report_date"] = "2026-11-08"
        state["products"]["rooter-psn-1000"] = {
            "status": core.IN_STOCK, "price": 985.0, "discount": "",
            "cashback": "", "last_error": "", "first_seen_at": T0,
            "last_changed_at": T0, "baseline": True, "note": "",
        }
        core.save_state(state, path)

        loaded = core.load_state(path)
        assert loaded["last_daily_report_date"] == "2026-11-08"
        entry = loaded["products"]["rooter-psn-1000"]
        assert entry["status"] == core.IN_STOCK
        assert entry["price"] == 985.0
        assert entry["baseline"] is True
        assert "chat_id" not in loaded

    def test_quiet_window_survives_round_trip(self, tmp_path):
        """A website's mute deadline must not be stripped on reload.

        load_state() keeps only keys present in default_state(); if the
        quiet window is missing there, every run erases the window the
        previous run opened and a flapping site messages every cycle.
        """
        path = tmp_path / "state.json"
        state = core.default_state()
        core.mark_website_alerted(state, "Rooter", T0, minutes=15)
        core.save_state(state, path)

        loaded = core.load_state(path)
        assert loaded["alert_quiet_until"]["Rooter"] == "2026-11-08T09:15:00+05:30"
        assert core.website_is_quiet(loaded, "Rooter",
                                     "2026-11-08T09:10:00+05:30") is True
        assert core.website_is_quiet(loaded, "Rooter",
                                     "2026-11-08T09:20:00+05:30") is False

    def test_corrupt_quiet_window_resets_to_empty(self, tmp_path):
        path = tmp_path / "state.json"
        path.write_text(json.dumps({"alert_quiet_until": "oops"}),
                        encoding="utf-8")
        state = core.load_state(path)
        assert state["alert_quiet_until"] == {}

    def test_state_is_written_as_valid_json(self, tmp_path):
        path = tmp_path / "state.json"
        core.save_state(core.default_state(), path)
        parsed = json.loads(path.read_text(encoding="utf-8"))
        assert isinstance(parsed, dict)
        # Sorted keys + trailing newline keeps git diffs stable and readable.
        assert path.read_text(encoding="utf-8").endswith("\n")

    def test_no_temporary_file_left_behind(self, tmp_path):
        path = tmp_path / "state.json"
        core.save_state(core.default_state(), path)
        assert not path.with_suffix(".json.tmp").exists()
        assert [p.name for p in tmp_path.iterdir()] == ["state.json"]

    def test_corrupt_state_file_falls_back_to_default(self, tmp_path):
        path = tmp_path / "state.json"
        path.write_text("{ this is not json", encoding="utf-8")
        state = core.load_state(path)
        assert state["products"] == {}
        assert state["events"] == []

    def test_non_object_state_file_falls_back_to_default(self, tmp_path):
        path = tmp_path / "state.json"
        path.write_text("[1, 2, 3]", encoding="utf-8")
        state = core.load_state(path)
        assert state["products"] == {}

    def test_unknown_top_level_keys_are_dropped(self, tmp_path):
        path = tmp_path / "state.json"
        path.write_text(json.dumps({
            "version": 1, "chat_id": "42", "products": {}, "events": [],
            "stale_junk": "should not survive",
        }), encoding="utf-8")
        state = core.load_state(path)
        # Legacy files carried the chat id; it is configuration, not state,
        # so it must not survive the load.
        assert "chat_id" not in state
        assert "stale_junk" not in state

    def test_event_history_is_bounded(self, tmp_path):
        path = tmp_path / "state.json"
        state = core.default_state()
        for i in range(core.MAX_EVENTS + 25):
            core.record_event(state, "p", "RESTOCK", f"msg {i}", T0)
        core.save_state(state, path)
        loaded = core.load_state(path)
        assert len(loaded["events"]) == core.MAX_EVENTS
        # The newest events survive, the oldest are dropped.
        assert loaded["events"][-1]["message"] == f"msg {core.MAX_EVENTS + 24}"

    def test_state_survives_multiple_processes(self, tmp_path):
        """Simulate separate GitHub Actions runs reading/writing the same file."""
        path = tmp_path / "state.json"
        for run in range(5):
            state = core.load_state(path)          # run N starts from disk
            entry = state["products"].setdefault("p", {"baseline": False})
            entry["status"] = core.IN_STOCK
            entry["baseline"] = True
            core.save_state(state, path)           # run N ends by writing disk
        final = core.load_state(path)
        assert final["products"]["p"]["status"] == core.IN_STOCK
        assert final["products"]["p"]["baseline"] is True


# =========================================================================== #
# 2. Stock transitions
# =========================================================================== #
class TestStockTransitions:
    def test_first_observation_establishes_baseline_without_alert(self):
        result = core.evaluate(product(), None, observation(status=core.IN_STOCK), T0)
        assert result.entry["status"] == core.IN_STOCK
        assert result.entry["baseline"] is True
        assert result.alerts == []          # no false alert on the very first run

    def test_first_observation_of_out_of_stock_is_silent(self):
        result = core.evaluate(product(), None, observation(status=core.OUT_OF_STOCK), T0)
        assert result.entry["status"] == core.OUT_OF_STOCK
        assert result.alerts == []

    def test_out_of_stock_then_in_stock_raises_restock(self):
        first = core.evaluate(product(), None, observation(status=core.OUT_OF_STOCK), T0)
        second = core.evaluate(product(), first.entry,
                               observation(status=core.IN_STOCK), T1)
        assert [a.type for a in second.alerts] == ["RESTOCK"]
        assert "BACK IN STOCK" in second.alerts[0].message
        assert second.entry["status"] == core.IN_STOCK

    def test_in_stock_stays_in_stock_without_alert(self):
        first = core.evaluate(product(), None, observation(status=core.IN_STOCK), T0)
        second = core.evaluate(product(), first.entry,
                               observation(status=core.IN_STOCK), T1)
        assert second.alerts == []

    def test_unknown_is_never_reported_as_out_of_stock(self):
        first = core.evaluate(product(), None, observation(status=core.IN_STOCK), T0)
        second = core.evaluate(product(), first.entry,
                               observation(status=core.UNKNOWN, price=None), T1)
        assert second.entry["status"] == core.UNKNOWN
        assert second.entry["status"] != core.OUT_OF_STOCK
        # Going unknown must not raise a restock alert either.
        assert second.alerts == []

    def test_unknown_baseline_then_in_stock_does_not_rest_alert(self):
        """No baseline -> no restock claim; the first known state is a baseline."""
        first = core.evaluate(product(), None, observation(status=core.UNKNOWN), T0)
        assert first.alerts == []
        second = core.evaluate(product(), first.entry,
                               observation(status=core.IN_STOCK), T1)
        assert second.alerts == []

    def test_failed_fetch_never_changes_status(self):
        first = core.evaluate(product(), None, observation(status=core.IN_STOCK, price=985), T0)
        second = core.evaluate(
            product(), first.entry,
            observation(ok=False, status=None, price=None,
                        error="HTTPError: 503 Service Unavailable"),
            T1,
        )
        assert second.entry["status"] == core.IN_STOCK      # unchanged
        assert second.entry["price"] == 985.0               # unchanged
        assert "503" in second.entry["last_error"]
        assert second.alerts == []

    def test_unknown_then_in_stock_is_not_claimed_as_restock(self):
        """UNKNOWN -> IN_STOCK is a discovery, not a witnessed restock."""
        first = core.evaluate(product(), None, observation(status=core.UNKNOWN), T0)
        second = core.evaluate(product(), first.entry,
                               observation(status=core.IN_STOCK), T1)
        assert second.entry["status"] == core.IN_STOCK
        assert second.alerts == []

    def test_out_of_stock_survives_an_unknown_gap_before_restock(self):
        """OUT_OF_STOCK -> UNKNOWN -> IN_STOCK must still alert."""
        state = core.evaluate(product(), None, observation(status=core.OUT_OF_STOCK), T0)
        state = core.evaluate(product(), state.entry,
                              observation(status=core.UNKNOWN), T1)
        assert state.entry["status"] == core.UNKNOWN
        state = core.evaluate(product(), state.entry,
                              observation(status=core.IN_STOCK), T2)
        assert [a.type for a in state.alerts] == ["RESTOCK"]

    def test_failed_fetch_then_in_stock_after_out_of_stock_still_alerts(self):
        state = core.evaluate(product(), None, observation(status=core.OUT_OF_STOCK), T0)
        state = core.evaluate(product(), state.entry,
                              observation(ok=False, error="timeout"), T1)
        assert state.entry["status"] == core.OUT_OF_STOCK
        state = core.evaluate(product(), state.entry,
                              observation(status=core.IN_STOCK), T2)
        assert [a.type for a in state.alerts] == ["RESTOCK"]

    def test_failed_fetch_while_out_of_stock_stays_out_of_stock(self):
        first = core.evaluate(product(), None, observation(status=core.OUT_OF_STOCK), T0)
        second = core.evaluate(product(), first.entry,
                               observation(ok=False, status=None, error="timeout"), T1)
        assert second.entry["status"] == core.OUT_OF_STOCK

    def test_error_then_recovery_does_not_spam(self):
        first = core.evaluate(product(), None, observation(status=core.OUT_OF_STOCK), T0)
        errored = core.evaluate(product(), first.entry,
                                observation(ok=False, error="boom"), T1)
        recovered = core.evaluate(product(), errored.entry,
                                  observation(status=core.OUT_OF_STOCK), T2)
        assert recovered.alerts == []
        assert recovered.entry["last_error"] == ""

    def test_missing_variant_yields_unknown_not_out_of_stock(self):
        first = core.evaluate(product(), None,
                              observation(status=core.UNKNOWN,
                                          note="denomination variant not found on page"), T0)
        assert first.entry["status"] == core.UNKNOWN
        assert first.entry["note"]

    def test_status_change_marks_last_changed_at(self):
        first = core.evaluate(product(), None, observation(status=core.OUT_OF_STOCK), T0)
        assert first.entry["last_changed_at"] == T0
        second = core.evaluate(product(), first.entry,
                               observation(status=core.IN_STOCK), T1)
        assert second.entry["last_changed_at"] == T1
        assert second.changed is True


# =========================================================================== #
# 3. Price drops
# =========================================================================== #
class TestPriceDrops:
    def test_price_drop_raises_alert(self):
        first = core.evaluate(product(), None, observation(price=1000.0), T0)
        second = core.evaluate(product(), first.entry, observation(price=985.0), T1)
        assert [a.type for a in second.alerts] == ["PRICE_DROP"]
        message = second.alerts[0].message
        assert "₹1,000.00" in message
        assert "₹985.00" in message

    def test_price_increase_is_silent(self):
        first = core.evaluate(product(), None, observation(price=985.0), T0)
        second = core.evaluate(product(), first.entry, observation(price=1000.0), T1)
        assert second.alerts == []

    def test_price_unchanged_is_silent(self):
        first = core.evaluate(product(), None, observation(price=985.0), T0)
        second = core.evaluate(product(), first.entry, observation(price=985.0), T1)
        assert second.alerts == []
        assert second.changed is False

    def test_price_appearing_after_unknown_is_silent(self):
        first = core.evaluate(product(), None, observation(status=core.UNKNOWN, price=None), T0)
        second = core.evaluate(product(), first.entry, observation(price=985.0), T1)
        assert [a.type for a in second.alerts] == []   # no old price to compare

    def test_price_is_not_rounded_before_comparison(self):
        first = core.evaluate(product(), None, observation(price=985.50), T0)
        second = core.evaluate(product(), first.entry, observation(price=985.49), T1)
        assert [a.type for a in second.alerts] == ["PRICE_DROP"]

    def test_repeated_runs_at_same_price_alert_once(self):
        state = core.evaluate(product(), None, observation(price=1000.0), T0)
        drops = 0
        for step, price in enumerate([990.0, 990.0, 990.0, 985.0, 985.0], start=1):
            state = core.evaluate(product(), state.entry, observation(price=price),
                                  f"2026-11-08T10:0{step}:00+05:30")
            drops += sum(1 for a in state.alerts if a.type == "PRICE_DROP")
        assert drops == 2      # one for 990, one for 985 - not five

    def test_price_drop_while_out_of_stock_is_silent(self):
        """A seller who cannot be paid still advertises a price.

        Rooter quotes ~1.5% under the live price from an always-OOS
        seller, so the moment stock runs out the observed price "drops"
        -- reporting that as a deal is a false notification. The price
        must still be tracked for the restock message.
        """
        first = core.evaluate(product(), None, observation(price=1000.0), T0)
        second = core.evaluate(product(), first.entry,
                               observation(status=core.OUT_OF_STOCK,
                                           price=985.0), T1)
        assert second.alerts == []
        assert second.entry["price"] == 985.0

    def test_restock_at_the_lower_price_reports_only_the_restock(self):
        first = core.evaluate(product(), None, observation(price=1000.0), T0)
        out = core.evaluate(product(), first.entry,
                            observation(status=core.OUT_OF_STOCK, price=985.0),
                            T1)
        back = core.evaluate(product(), out.entry, observation(price=985.0), T2)
        assert [a.type for a in back.alerts] == ["RESTOCK"]
        # The lower price is not lost: it rides along in the restock text.
        assert "₹985.00" in back.alerts[0].message


# =========================================================================== #
# 4. Duplicate-alert prevention
# =========================================================================== #
class TestDuplicatePrevention:
    def test_restock_alerts_only_once(self):
        state = core.evaluate(product(), None, observation(status=core.OUT_OF_STOCK), T0)
        repeats = 0
        for i in range(6):
            state = core.evaluate(product(), state.entry,
                                  observation(status=core.IN_STOCK), T1)
            repeats += len(state.alerts)
        assert repeats == 1

    def test_restock_then_out_then_in_alerts_twice(self):
        state = core.evaluate(product(), None, observation(status=core.OUT_OF_STOCK), T0)
        state = core.evaluate(product(), state.entry, observation(status=core.IN_STOCK), T1)
        state = core.evaluate(product(), state.entry, observation(status=core.OUT_OF_STOCK), T2)
        state = core.evaluate(product(), state.entry, observation(status=core.IN_STOCK), T2)
        assert [a.type for a in state.alerts] == ["RESTOCK"]

    def test_discount_change_alerts_once(self):
        state = core.evaluate(product(), None, observation(discount=""), T0)
        state = core.evaluate(product(), state.entry,
                              observation(discount="10% off"), T1)
        assert [a.type for a in state.alerts] == ["DISCOUNT"]
        state = core.evaluate(product(), state.entry,
                              observation(discount="10% off"), T2)
        assert state.alerts == []

    def test_new_discount_text_alerts_again(self):
        state = core.evaluate(product(), None, observation(discount="5% off"), T0)
        state = core.evaluate(product(), state.entry,
                              observation(discount="10% off"), T1)
        assert [a.type for a in state.alerts] == ["DISCOUNT"]

    def test_cashback_change_alerts_once(self):
        state = core.evaluate(product(), None, observation(cashback=""), T0)
        state = core.evaluate(product(), state.entry,
                              observation(cashback="Flat ₹50 back"), T1)
        assert [a.type for a in state.alerts] == ["CASHBACK"]
        state = core.evaluate(product(), state.entry,
                              observation(cashback="Flat ₹50 back"), T2)
        assert state.alerts == []

    def test_combined_scenario_produces_no_duplicates_over_many_runs(self):
        """A realistic sequence: each distinct event fires exactly once."""
        state = core.evaluate(product(), None, observation(status=core.IN_STOCK,
                                                           price=1000.0), T0)
        assert state.alerts == []

        fired: list[str] = []
        # Run 1: price drop. Run 2: restock cycle. Run 3: discount appears.
        # Runs 4-8: identical observations -> silence.
        sequence = [
            observation(status=core.IN_STOCK, price=985.0),
            observation(status=core.OUT_OF_STOCK, price=985.0),
            observation(status=core.IN_STOCK, price=985.0, discount="10% off"),
        ] + [observation(status=core.IN_STOCK, price=985.0, discount="10% off")] * 5

        for i, obs in enumerate(sequence, start=1):
            state = core.evaluate(product(), state.entry, obs, f"2026-11-08T11:{i:02d}:00+05:30")
            fired.extend(a.type for a in state.alerts)

        assert fired == ["PRICE_DROP", "RESTOCK", "DISCOUNT"]

    def test_alert_events_are_recorded_in_state(self):
        state = core.default_state()
        first = core.evaluate(product(), None, observation(status=core.OUT_OF_STOCK), T0)
        state["products"][product()["id"]] = first.entry
        second = core.evaluate(product(), first.entry,
                               observation(status=core.IN_STOCK), T1)
        state["products"][product()["id"]] = second.entry
        for alert in second.alerts:
            core.record_event(state, product()["id"], alert.type, alert.message, T1)
        assert [e["type"] for e in state["events"]] == ["RESTOCK"]


# =========================================================================== #
# 5. Rooter extractor
# =========================================================================== #
def make_rooter_html(variations):
    """Build HTML containing a Next.js flight payload, as Rooter really sends."""
    product_data = {
        "productData": {"name": "PlayStation Gift Cards India",
                        "baseVariations": variations},
    }
    inner = json.dumps(product_data)
    escaped = json.dumps(inner)[1:-1]          # escape for a JSON string literal
    return (
        "<!DOCTYPE html><html><head><title>x</title></head><body>"
        f'<script>self.__next_f.push([1,"{escaped}"])</script>'
        "</body></html>"
    )


def variation(name, out_of_stock, sell, pro=None):
    return {
        "id": "v-" + name,
        "name": name,
        "outOfStock": out_of_stock,
        "sellers": [
            {"priority": 1, "outOfStock": out_of_stock, "costPrice": 1000,
             "sellPrice": sell, "proSellPrice": pro if pro is not None else sell,
             "cashback": []},
        ],
    }


class TestRooterExtractor:
    def test_reads_denomination_and_price(self):
        html = make_rooter_html([variation("Rs.1000 Wallet Code", False, 985)])
        result = core.extract_rooter(html, product())
        assert result["ok"] is True
        assert result["status"] == core.IN_STOCK
        assert result["price"] == 985.0

    def test_out_of_stock_flag_is_honoured(self):
        html = make_rooter_html([variation("Rs.1000 Wallet Code", True, 985)])
        result = core.extract_rooter(html, product())
        assert result["status"] == core.OUT_OF_STOCK

    def test_matching_denomination_is_not_confused_by_prefix(self):
        """'Rs.1000' must not match a 'Rs.10000' variation."""
        html = make_rooter_html([
            variation("Rs.10000 Wallet Code", False, 9999),
            variation("Rs.1000 Wallet Code", False, 985),
        ])
        result = core.extract_rooter(html, product())
        assert result["price"] == 985.0

    def test_missing_denomination_is_unknown_not_out_of_stock(self):
        html = make_rooter_html([variation("Rs.2000 Wallet Code", False, 1970)])
        result = core.extract_rooter(html, product())
        assert result["status"] == core.UNKNOWN
        assert result["price"] is None
        assert "not found" in result["note"]

    def test_no_product_data_is_an_error_not_a_stock_reading(self):
        """A page without product data must raise, never imply a stock state."""
        with pytest.raises(core.ExtractionError):
            core.find_rooter_product_data("<html><body>nothing</body></html>")

        # observe() converts that exception into a failure observation.
        # (fetch is stubbed so no network call is made)
        result = core.observe(
            {"id": "x", "url": "https://example.invalid/p",
             "extractor": "rooter_rsc", "denomination": 1000},
            html="<html><body>nothing</body></html>",
        )
        assert result["ok"] is False
        assert result["status"] is None

    def test_prefers_in_stock_seller_price(self):
        html = make_rooter_html([{
            "name": "Rs.1000 Wallet Code",
            "outOfStock": False,
            "sellers": [
                {"priority": 1, "outOfStock": True, "sellPrice": 985},
                {"priority": 2, "outOfStock": False, "sellPrice": 1000},
            ],
        }])
        result = core.extract_rooter(html, product())
        assert result["price"] == 1000.0     # purchasable seller wins

    def test_rsc_payload_concatenates_multiple_pushes(self):
        html = (
            '<script>self.__next_f.push([1,"hello "])</script>'
            '<script>self.__next_f.push([0])</script>'
            '<script>self.__next_f.push([1,"world"])</script>'
        )
        assert core.rsc_payload(html) == "hello world"

    def test_extract_json_value_handles_braces_in_strings(self):
        text = '{"a": "}", "b": [1, {"c": "}"}]} trailing'
        value, end = core.extract_json_value(text, 0)
        assert json.loads(value)["b"][1]["c"] == "}"
        assert text[end:] == " trailing"


# =========================================================================== #
# 6. Generic HTML extractor
# =========================================================================== #
class TestHtmlExtractor:
    def test_selector_scoped_out_of_stock(self):
        page = ('<div class="buybox"><span id="avail">Out of Stock</span></div>'
                '<p>Other item In Stock</p>')
        result = core.extract_html(page, product(
            extractor="html_text",
            availability_selector="#avail",
            in_stock_patterns=["in stock"],
            out_of_stock_patterns=["out of stock"],
        ))
        assert result["status"] == core.OUT_OF_STOCK

    def test_missing_selector_returns_unknown_not_page_wide_match(self):
        """A selector that matches nothing must not fall back to the page text."""
        page = ('<div class="buybox">Out of Stock</div>'
                '<p>unrelated: out of stock</p>')
        result = core.extract_html(page, product(
            extractor="html_text",
            availability_selector="#does-not-exist",
            in_stock_patterns=["in stock"],
            out_of_stock_patterns=["out of stock"],
        ))
        assert result["status"] == core.UNKNOWN
        assert "matched nothing" in result["note"]

    def test_no_patterns_matched_is_unknown(self):
        result = core.extract_html("<p>some text</p>", product(
            extractor="html_text",
            availability_selector="p",
            in_stock_patterns=["buy now"],
            out_of_stock_patterns=["out of stock"],
        ))
        assert result["status"] == core.UNKNOWN

    def test_price_parsed_from_selector(self):
        page = '<span class="price">₹1,000.00</span><div>In Stock</div>'
        result = core.extract_html(page, product(
            extractor="html_text", availability_selector="div",
            price_selector=".price",
            in_stock_patterns=["in stock"], out_of_stock_patterns=["out"],
        ))
        assert result["price"] == 1000.0


class TestClassBasedAvailability:
    """WooCommerce-style stores signal stock in the class, not the text.

    e2z is the motivating case: an in-stock card says only
    "Delivery By: 09/11/2026 - 17/11/2026" while the class carries
    ``stock in-stock``. Text matching alone would read that as UNKNOWN and
    silently miss a restock.
    """

    @staticmethod
    def _page(cls: str, text: str) -> str:
        return (f'<p class="stock {cls}">{text}</p>'
                f'<span class="price">₹1,000.00</span>')

    @staticmethod
    def _product(**extra):
        base = {
            "extractor": "html_text",
            "availability_selector": "p.stock",
            "price_selector": ".price",
            "in_stock_classes": ["in-stock"],
            "out_of_stock_classes": ["out-of-stock"],
            "in_stock_patterns": ["order it now"],
            "out_of_stock_patterns": ["out of stock"],
        }
        base.update(extra)
        return product(**base)

    def test_in_stock_class_with_unrelated_text(self):
        """Delivery-date text must not hide a real in-stock signal."""
        page = self._page("in-stock", "Delivery By: 09/11/2026 - 17/11/2026")
        result = core.extract_html(page, self._product())
        assert result["status"] == core.IN_STOCK

    def test_out_of_stock_class_with_unrelated_text(self):
        """Free-form wording that matches no text pattern still reads out."""
        page = self._page(
            "out-of-stock",
            "Currently unavailable. Please check back later for stock updates.",
        )
        result = core.extract_html(page, self._product())
        assert result["status"] == core.OUT_OF_STOCK

    def test_class_wins_over_contradictory_text(self):
        page = self._page("in-stock", "Out of stock")
        result = core.extract_html(page, self._product())
        assert result["status"] == core.IN_STOCK

    def test_contradictory_classes_are_unknown_not_a_guess(self):
        """Both classes present: guessing could invent or hide a restock."""
        page = '<p class="stock in-stock out-of-stock">???</p>'
        result = core.extract_html(page, self._product())
        assert result["status"] == core.UNKNOWN

    def test_unconfigured_classes_fall_back_to_text_patterns(self):
        page = self._page("in-stock", "Out of stock")
        cfg = self._product(in_stock_classes=[], out_of_stock_classes=[])
        result = core.extract_html(page, cfg)
        assert result["status"] == core.OUT_OF_STOCK

    def test_no_class_match_falls_back_to_text_patterns(self):
        page = self._page("some-other-state", "Out of stock")
        result = core.extract_html(page, self._product())
        assert result["status"] == core.OUT_OF_STOCK

    def test_no_class_match_and_no_text_match_is_unknown(self):
        page = self._page("some-other-state", "Delivery By: 09/11 - 17/11")
        result = core.extract_html(page, self._product())
        assert result["status"] == core.UNKNOWN

    def test_missing_selector_still_short_circuits_to_unknown(self):
        """Class config must not weaken the missing-selector guard."""
        page = self._page("out-of-stock", "Out of stock")
        cfg = self._product(availability_selector="div.nope")
        result = core.extract_html(page, cfg)
        assert result["status"] == core.UNKNOWN
        assert "matched nothing" in result["note"]

    def test_no_element_and_no_class_config_is_none(self):
        assert core.status_from_classes(None, {}) is None
        assert core.status_from_classes(None, {"in_stock_classes": ["in-stock"]}) is None

    def test_element_without_class_config_is_none(self):
        soup = BeautifulSoup('<p class="stock in-stock">x</p>', "html.parser")
        el = soup.select_one("p")
        assert core.status_from_classes(el, {}) is None
        assert core.status_from_classes(
            el, {"in_stock_classes": [], "out_of_stock_classes": []}
        ) is None

    def test_class_match_is_case_insensitive(self):
        soup = BeautifulSoup('<p class="Stock In-Stock">x</p>', "html.parser")
        el = soup.select_one("p")
        cfg = {"in_stock_classes": ["IN-STOCK"], "out_of_stock_classes": []}
        assert core.status_from_classes(el, cfg) == core.IN_STOCK


# =========================================================================== #
# 6b. schema.org JSON-LD extractor
# =========================================================================== #
class TestJsonLdExtractor:
    """StanShop publishes per-denomination offers as JSON-LD.

    The availability vocabulary is fixed by schema.org, unlike the visible
    card wording, so it is the signal worth trusting.
    """

    @staticmethod
    def _page(offers: str) -> str:
        return f'<script type="application/ld+json">{{"@type":"Product","offers":{offers}}}</script>'

    @staticmethod
    def _run(html: str, denomination):
        return core.extract_jsonld(
            html, {"denomination": denomination, "extractor": "jsonld_offers"}
        )

    def test_bare_offer_in_stock(self):
        page = self._page('{"@type":"Offer","price":"1000",'
                          '"availability":"https://schema.org/InStock"}')
        result = self._run(page, 1000)
        assert result["status"] == core.IN_STOCK
        assert result["price"] == 1000.0

    def test_bare_offer_out_of_stock(self):
        page = self._page('{"@type":"Offer","price":"1000",'
                          '"availability":"https://schema.org/OutOfStock"}')
        assert self._run(page, 1000)["status"] == core.OUT_OF_STOCK

    def test_aggregate_offer_nested_list(self):
        page = self._page(
            '{"@type":"AggregateOffer","lowPrice":"1000","highPrice":"4000",'
            '"offers":[{"sku":"1","price":"1000",'
            '"availability":"https://schema.org/OutOfStock"},'
            '{"sku":"2","price":"2000",'
            '"availability":"https://schema.org/InStock"}]}'
        )
        assert self._run(page, 2000)["status"] == core.IN_STOCK
        assert self._run(page, 1000)["status"] == core.OUT_OF_STOCK

    def test_top_level_list_of_products(self):
        page = ('<script type="application/ld+json">[{"@type":"Product",'
                '"offers":[{"price":"3000",'
                '"availability":"https://schema.org/InStock"}]}]</script>')
        assert self._run(page, 3000)["status"] == core.IN_STOCK

    def test_missing_denomination_is_unknown_not_out_of_stock(self):
        """A value the store does not sell must not read as a stockout."""
        page = self._page('{"@type":"Offer","price":"1000",'
                          '"availability":"https://schema.org/InStock"}')
        result = self._run(page, 5000)
        assert result["status"] == core.UNKNOWN
        assert "not among published offers" in result["note"]

    def test_absent_availability_is_unknown(self):
        page = self._page('{"@type":"Offer","price":"1000"}')
        assert self._run(page, 1000)["status"] == core.UNKNOWN

    @pytest.mark.parametrize("value", ["PreOrder", "BackOrder", "Discontinued",
                                       "SoldOut", "https://example.org/Something"])
    def test_non_binary_availability_is_unknown(self, value):
        """Neither 'buy now' nor 'sold out' -- do not guess either way."""
        page = self._page(f'{{"@type":"Offer","price":"1000",'
                          f'"availability":"https://schema.org/{value}"}}'
                          if not value.startswith("http")
                          else f'{{"@type":"Offer","price":"1000",'
                               f'"availability":"{value}"}}')
        assert self._run(page, 1000)["status"] == core.UNKNOWN

    def test_no_json_ld_is_unknown(self):
        assert self._run("<html><body><p>nothing</p></body></html>",
                         1000)["status"] == core.UNKNOWN

    def test_malformed_json_ld_does_not_raise(self):
        page = '<script type="application/ld+json">{not json</script>'
        result = self._run(page, 1000)
        assert result["status"] == core.UNKNOWN
        assert result["ok"] is True

    def test_non_product_json_ld_is_ignored(self):
        page = ('<script type="application/ld+json">{"@type":"FAQPage",'
                '"mainEntity":[]}</script>')
        assert self._run(page, 1000)["status"] == core.UNKNOWN

    def test_string_price_that_is_not_numeric_is_unknown(self):
        page = self._page('{"@type":"Offer","price":"free",'
                          '"availability":"https://schema.org/InStock"}')
        assert self._run(page, 1000)["status"] == core.UNKNOWN

    def test_cashback_read_from_this_denomination_only(self):
        """Another value's offer must never be attributed to this one."""
        page = self._page(
            '{"@type":"AggregateOffer","offers":['
            '{"price":"1000","availability":"https://schema.org/InStock"},'
            '{"price":"2000","availability":"https://schema.org/InStock"}]}'
        ) + ('<a>Coupon Worth ₹1000 5 % cashback Get Upto 50 Coins</a>'
             '<a>Coupon Worth ₹2000 12 % cashback Get Upto 999 Coins</a>')
        result = self._run(page, 2000)
        assert result["cashback"] == "12% cashback"
        assert result["discount"] == "Get Upto 999 Coins"

    def test_cashback_absent_is_empty_string(self):
        page = self._page('{"@type":"Offer","price":"1000",'
                          '"availability":"https://schema.org/InStock"}')
        result = self._run(page, 1000)
        assert result["cashback"] == ""
        assert result["discount"] == ""

    def test_registered_as_an_extractor(self):
        assert "jsonld_offers" in core.EXTRACTORS
        assert core.EXTRACTORS["jsonld_offers"] is core.extract_jsonld

    def test_graph_document_shape_is_read(self):
        """WordPress SEO plugins nest Product inside "@graph".

        Reading only the top level finds no Product at all and reports
        "no offers", which on e2z would mean every product read UNKNOWN.
        """
        page = (
            '<script type="application/ld+json">{'
            '"@context":"https://schema.org",'
            '"@graph":['
            '{"@type":"BreadcrumbList"},'
            '{"@type":"Organization","name":"Shop"},'
            '{"@type":"Product","name":"PSN 2000",'
            '"offers":{"@type":"Offer","price":2000,'
            '"availability":"https://schema.org/InStock"}},'
            '{"@type":"WebSite"}'
            ']}</script>'
        )
        result = self._run(page, 2000)
        assert result["status"] == core.IN_STOCK
        assert result["price"] == 2000.0

    def test_graph_shape_out_of_stock(self):
        page = (
            '<script type="application/ld+json">{'
            '"@context":"https://schema.org",'
            '"@graph":[{"@type":"Product",'
            '"offers":{"@type":"Offer","price":1000,'
            '"availability":"https://schema.org/OutOfStock"}}]}</script>'
        )
        assert self._run(page, 1000)["status"] == core.OUT_OF_STOCK

    def test_graph_sibling_offers_are_not_mistaken_for_this_product(self):
        """A graph containing two Products must not cross-attribute."""
        page = (
            '<script type="application/ld+json">{'
            '"@context":"https://schema.org",'
            '"@graph":['
            '{"@type":"Product","offers":{"@type":"Offer","price":1000,'
            '"availability":"https://schema.org/InStock"}},'
            '{"@type":"Product","offers":{"@type":"Offer","price":5000,'
            '"availability":"https://schema.org/OutOfStock"}}'
            ']}</script>'
        )
        assert self._run(page, 1000)["status"] == core.IN_STOCK
        assert self._run(page, 5000)["status"] == core.OUT_OF_STOCK

    def test_deeply_nested_graph_still_found(self):
        page = (
            '<script type="application/ld+json">{'
            '"@context":"https://schema.org",'
            '"@graph":{"wrapper":{"deeper":[{"@type":"Product",'
            '"offers":{"@type":"Offer","price":3000,'
            '"availability":"https://schema.org/InStock"}}]}}}</script>'
        )
        assert self._run(page, 3000)["status"] == core.IN_STOCK

    def test_collect_products_does_not_recurse_into_offers_as_products(self):
        """Offer nodes carry @type Offer, not Product -- no double count."""
        page = (
            '<script type="application/ld+json">{'
            '"@type":"Product","offers":['
            '{"@type":"Offer","price":1000,'
            '"availability":"https://schema.org/InStock"},'
            '{"@type":"Offer","price":2000,'
            '"availability":"https://schema.org/OutOfStock"}]}</script>'
        )
        offers = core.iter_jsonld_offers(
            BeautifulSoup(page, "html.parser")
        )
        assert len(offers) == 2


# =========================================================================== #
# 7. observe() never raises
# =========================================================================== #
class TestObserveSafety:
    def test_unknown_extractor_is_a_failure_not_a_stock_reading(self):
        result = core.observe({"id": "x", "url": "http://example.invalid",
                               "extractor": "nope"})
        assert result["ok"] is False
        assert result["status"] is None
        assert "unknown extractor" in result["error"]

    def test_missing_url_is_a_failure(self):
        result = core.observe({"id": "x", "extractor": "html_text"})
        assert result["ok"] is False
        assert "no url" in result["error"]

    def test_network_failure_is_captured_not_raised(self, monkeypatch):
        def boom(*_args, **_kwargs):
            raise ConnectionError("refused")

        monkeypatch.setattr(core, "fetch_html", boom)
        result = core.observe({"id": "x", "url": "http://example.invalid",
                               "extractor": "html_text"})
        assert result["ok"] is False
        assert "ConnectionError" in result["error"]

    def test_http_error_status_does_not_become_out_of_stock(self, monkeypatch):
        def boom(*_args, **_kwargs):
            raise core.requests.HTTPError("503 Server Error")

        monkeypatch.setattr(core, "fetch_html", boom)
        result = core.observe({"id": "x", "url": "http://example.invalid",
                               "extractor": "html_text"})
        assert result["ok"] is False
        assert result["status"] is None


# =========================================================================== #
# 8. Daily report scheduling
# =========================================================================== #
class TestDailyReportDue:
    @staticmethod
    def _dt(hour, minute, date="2026-11-08"):
        return datetime(2026, 11, 8, hour, minute, tzinfo=TZ) if date == "2026-11-08" \
            else datetime.fromisoformat(f"{date}T{hour:02d}:{minute:02d}:00+05:30")

    def test_not_due_before_report_hour(self):
        from github_runner import report_due
        assert report_due(core.default_state(), self._dt(8, 59), 9) is False

    def test_due_at_report_hour(self):
        from github_runner import report_due
        assert report_due(core.default_state(), self._dt(9, 0), 9) is True

    def test_due_after_report_hour_if_not_sent(self):
        from github_runner import report_due
        assert report_due(core.default_state(), self._dt(14, 30), 9) is True

    def test_not_due_when_already_sent_today(self):
        from github_runner import report_due
        state = core.default_state()
        state["last_daily_report_date"] = "2026-11-08"
        assert report_due(state, self._dt(9, 30), 9) is False
        assert report_due(state, self._dt(23, 59), 9) is False

    def test_due_again_the_next_day(self):
        from github_runner import report_due
        state = core.default_state()
        state["last_daily_report_date"] = "2026-11-07"
        assert report_due(state, self._dt(9, 1, date="2026-11-08"), 9) is True


# =========================================================================== #
# 8b. Per-URL fetch caching within one cycle
# =========================================================================== #
class TestObserveCached:
    """Rooter's five variants and StanShop's four each live on one page.

    Caching keeps a cycle at one request per distinct URL, which is what makes
    a check every few minutes polite enough for the retailers.
    """
    A = "https://shop.example/psn"
    B = "https://shop.example/psn-other"

    @staticmethod
    def _product(url, pid="p1"):
        return product(
            id=pid, url=url, extractor="html_text",
            in_stock_patterns=["IN STOCK"],
            out_of_stock_patterns=["SOLD OUT"],
            in_stock_classes=[], out_of_stock_classes=[],
        )

    @staticmethod
    def _serve(monkeypatch, pages):
        """Serve canned pages and record every network request."""
        calls = []

        def fake(url, **_kwargs):
            calls.append(url)
            return pages[url]

        monkeypatch.setattr(core, "fetch_html", fake)
        return calls

    def test_first_read_of_a_url_does_fetch(self, monkeypatch):
        from github_runner import observe_cached
        calls = self._serve(monkeypatch, {self.A: "<p>SOLD OUT</p>"})
        obs, fetched = observe_cached(self._product(self.A), {})
        assert fetched is True
        assert calls == [self.A]
        assert obs["ok"] is True
        assert obs["status"] == core.OUT_OF_STOCK

    def test_shared_url_is_fetched_once_per_cycle(self, monkeypatch):
        from github_runner import observe_cached
        calls = self._serve(monkeypatch, {self.A: "<p>SOLD OUT</p>"})
        cache: dict = {}
        observe_cached(self._product(self.A, "p1"), cache)
        obs, fetched = observe_cached(self._product(self.A, "p2"), cache)
        assert calls == [self.A]
        assert fetched is False
        assert obs["status"] == core.OUT_OF_STOCK

    def test_cached_page_is_what_the_second_read_sees(self, monkeypatch):
        """Prove the cache serves content, not just that it skipped a request."""
        from github_runner import observe_cached
        self._serve(monkeypatch, {self.A: "<p>SOLD OUT</p>",
                                  self.B: "<p>IN STOCK</p>"})
        cache: dict = {}
        first, _ = observe_cached(self._product(self.A, "p1"), cache)
        second, _ = observe_cached(self._product(self.B, "p2"), cache)
        assert first["status"] == core.OUT_OF_STOCK
        assert second["status"] == core.IN_STOCK

    def test_distinct_urls_are_each_fetched(self, monkeypatch):
        from github_runner import observe_cached
        calls = self._serve(monkeypatch, {self.A: "<p>SOLD OUT</p>",
                                          self.B: "<p>IN STOCK</p>"})
        cache: dict = {}
        observe_cached(self._product(self.A, "p1"), cache)
        observe_cached(self._product(self.B, "p2"), cache)
        assert calls == [self.A, self.B]

    def test_product_without_url_never_fetches(self, monkeypatch):
        from github_runner import observe_cached
        calls = self._serve(monkeypatch, {})
        obs, fetched = observe_cached({"id": "x", "extractor": "html_text"}, {})
        assert calls == []
        assert fetched is False
        assert obs["ok"] is False
        assert "no url" in obs["error"]

    def test_failure_is_reported_as_failure_not_a_stock_state(self, monkeypatch):
        """A dead host must never read as out of stock or as unknown-but-quiet."""
        from github_runner import observe_cached

        def boom(_url, **_kwargs):
            raise ConnectionError("refused")

        monkeypatch.setattr(core, "fetch_html", boom)
        obs, fetched = observe_cached(self._product(self.A), {})
        assert fetched is True
        assert obs["ok"] is False
        assert obs["status"] is None
        assert "ConnectionError" in obs["error"]

    def test_failure_is_attempted_once_per_cycle_not_once_per_product(self, monkeypatch):
        """A hanging host costs a timeout per attempt; do not multiply it."""
        from github_runner import observe_cached
        attempts = []

        def boom(url, **_kwargs):
            attempts.append(url)
            raise ConnectionError("refused")

        monkeypatch.setattr(core, "fetch_html", boom)
        cache: dict = {}
        observe_cached(self._product(self.A, "p1"), cache)
        assert len(attempts) == 1
        obs, fetched = observe_cached(self._product(self.A, "p2"), cache)
        assert len(attempts) == 1
        assert fetched is False
        assert obs["ok"] is False
        assert "ConnectionError" in obs["error"]


# =========================================================================== #
# 9. Reporting and secret hygiene
# =========================================================================== #
class TestReportAndSecrets:
    def test_report_shows_unknown_without_claiming_out_of_stock(self):
        state = core.default_state()
        state["products"]["rooter-psn-1000"] = {"status": core.UNKNOWN, "baseline": True}
        text = core.build_report([product()], state, T0, "Daily report")
        assert "UNKNOWN" in text
        assert "OUT_OF_STOCK" not in text

    def test_report_lists_disabled_product_count(self):
        text = core.build_report([product(enabled=False)], core.default_state(), T0, "R")
        assert "No products enabled yet" in text

    def test_report_includes_offer_and_cashback(self):
        state = core.default_state()
        state["products"]["rooter-psn-1000"] = {
            "status": core.IN_STOCK, "price": 985.0,
            "discount": "Pro price ₹993.33", "cashback": "Flat ₹50 back",
            "baseline": True,
        }
        text = core.build_report([product()], state, T0, "R")
        assert "Pro price ₹993.33" in text
        assert "Flat ₹50 back" in text

    def test_scrub_removes_token_from_text(self, monkeypatch):
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:SECRET-ABC")
        scrubbed = core.scrub("failed url /bot123456:SECRET-ABC/sendMessage")
        assert "SECRET-ABC" not in scrubbed
        assert "***TOKEN***" in scrubbed

    def test_scrub_is_noop_without_token(self, monkeypatch):
        monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
        assert core.scrub("nothing to hide") == "nothing to hide"

    def test_token_comes_from_environment_only(self, monkeypatch):
        monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
        assert core.telegram_token() == ""
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "  abc  ")
        assert core.telegram_token() == "abc"


# =========================================================================== #
# 11. Telegram chat pairing
# =========================================================================== #
class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload
        self.content = json.dumps(payload).encode()

    def json(self):
        return self._payload


class _FakeSession:
    """Minimal stand-in for requests.Session used by claim_chat."""

    def __init__(self, payload):
        self._payload = payload
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append({"url": url, "params": params, "timeout": timeout})
        return _FakeResponse(self._payload)


def _update(text, chat_id=111, chat_type="private"):
    return {"message": {"text": text, "chat": {"id": chat_id, "type": chat_type}}}


class TestClaimChat:
    def test_no_updates_returns_empty(self):
        session = _FakeSession({"ok": True, "result": []})
        assert core.claim_chat("tok", session=session) == ""

    def test_plain_start_is_claimed(self):
        session = _FakeSession({"ok": True, "result": [_update("/start")]})
        assert core.claim_chat("tok", session=session) == "111"

    def test_start_with_bot_username_is_claimed(self):
        # Telegram sends "/start@BotName" when picked from the command menu.
        session = _FakeSession(
            {"ok": True, "result": [_update("/start@PSN_Alert_bot")]}
        )
        assert core.claim_chat("tok", session=session) == "111"

    def test_group_chat_is_ignored(self):
        session = _FakeSession(
            {"ok": True, "result": [_update("/start", chat_type="group")]}
        )
        assert core.claim_chat("tok", session=session) == ""

    def test_non_start_message_is_ignored(self):
        session = _FakeSession({"ok": True, "result": [_update("hello")]})
        assert core.claim_chat("tok", session=session) == ""

    def test_start_among_other_updates_still_claims(self):
        session = _FakeSession({
            "ok": True,
            "result": [_update("hello"), _update("/start", chat_id=999)],
        })
        assert core.claim_chat("tok", session=session) == "999"

    def test_conflict_returns_empty_without_raising(self):
        session = _FakeSession({"ok": False, "description": "409: Conflict"})
        assert core.claim_chat("tok", session=session) == ""

    def test_rejected_payload_returns_empty(self):
        session = _FakeSession({"ok": False, "description": "Unauthorized"})
        assert core.claim_chat("tok", session=session) == ""

    def test_empty_token_short_circuits(self):
        session = _FakeSession({"ok": True, "result": [_update("/start")]})
        assert core.claim_chat("", session=session) == ""
        assert session.calls == []

    def test_requests_allowed_updates_filtered_to_message(self):
        session = _FakeSession({"ok": True, "result": []})
        core.claim_chat("tok", session=session)
        params = session.calls[0]["params"]
        assert json.loads(params["allowed_updates"]) == ["message"]


# =========================================================================== #
# 12. Money parsing
# =========================================================================== #
class TestParseMoney:
    @pytest.mark.parametrize("text,expected", [
        ("₹1,000.00", 1000.0),
        ("Rs. 985", 985.0),
        ("INR 5000", 5000.0),
        ("1000 ₹", 1000.0),
        ("₹4,000", 4000.0),
        ("", None),
        (None, None),
        ("no money here", None),
    ])
    def test_values(self, text, expected):
        assert core.parse_money(text) == expected


# =========================================================================== #
# 13. Report totals -- every enabled product accounted for exactly once
# =========================================================================== #
COUNTS_RE = re.compile(
    r"In stock: (\d+) · Out of stock: (\d+) · Unknown: (\d+) · Not checked: (\d+)"
    r" · Total: (\d+)/(\d+) enabled"
)


def report_counts(text: str) -> dict[str, int]:
    """Parse the summary counts line out of a built report."""
    match = COUNTS_RE.search(text)
    assert match, f"counts line missing from report:\n{text}"
    in_s, out_s, unk_s, not_s, total_s, enabled_s = match.groups()
    return {
        "in_stock": int(in_s),
        "out_of_stock": int(out_s),
        "unknown": int(unk_s),
        "not_checked": int(not_s),
        "total": int(total_s),
        "enabled": int(enabled_s),
    }


class TestReportTotals:
    """The report must account for every enabled product exactly once.

    NOT_CHECKED used to be dropped silently, so the displayed totals did not
    reconcile with the enabled-product count. UNKNOWN and NOT_CHECKED must
    never be folded into OUT_OF_STOCK.
    """

    @staticmethod
    def _report(statuses):
        """Build a report where each status is one product (None = no entry)."""
        products = [product(id=f"p{i}") for i in range(len(statuses))]
        state = core.default_state()
        for i, status in enumerate(statuses):
            if status is not None:
                state["products"][f"p{i}"] = {"status": status, "baseline": True}
        return core.build_report(products, state, T0, "Daily report")

    @staticmethod
    def _assert_reconciles(counts: dict[str, int], enabled: int) -> None:
        buckets = ("in_stock", "out_of_stock", "unknown", "not_checked")
        assert sum(counts[k] for k in buckets) == enabled
        assert counts["total"] == enabled
        assert counts["enabled"] == enabled

    def test_all_products_checked(self):
        counts = report_counts(
            self._report([core.IN_STOCK, core.OUT_OF_STOCK, core.UNKNOWN])
        )
        assert counts["in_stock"] == 1
        assert counts["out_of_stock"] == 1
        assert counts["unknown"] == 1
        assert counts["not_checked"] == 0
        self._assert_reconciles(counts, 3)

    def test_some_products_not_checked(self):
        counts = report_counts(self._report([core.IN_STOCK, None, None]))
        assert counts["in_stock"] == 1
        assert counts["not_checked"] == 2
        # NOT_CHECKED must never be counted as OUT_OF_STOCK.
        assert counts["out_of_stock"] == 0
        self._assert_reconciles(counts, 3)

    def test_all_products_unknown(self):
        counts = report_counts(self._report([core.UNKNOWN, core.UNKNOWN]))
        assert counts["unknown"] == 2
        assert counts["out_of_stock"] == 0
        assert counts["not_checked"] == 0
        self._assert_reconciles(counts, 2)

    def test_mixed_statuses(self):
        counts = report_counts(
            self._report([core.IN_STOCK, core.OUT_OF_STOCK, core.UNKNOWN, None])
        )
        assert (
            counts["in_stock"],
            counts["out_of_stock"],
            counts["unknown"],
            counts["not_checked"],
        ) == (1, 1, 1, 1)
        self._assert_reconciles(counts, 4)

    def test_entry_without_status_counts_as_not_checked(self):
        """A state entry with no usable status is NOT_CHECKED, not OUT_OF_STOCK."""
        products = [product(id="p0"), product(id="p1"), product(id="p2")]
        state = core.default_state()
        state["products"]["p0"] = {"baseline": True}        # no status key
        state["products"]["p1"] = {"status": None}          # null status
        state["products"]["p2"] = {"status": core.IN_STOCK, "baseline": True}
        counts = report_counts(core.build_report(products, state, T0, "R"))
        assert counts["in_stock"] == 1
        assert counts["not_checked"] == 2
        assert counts["out_of_stock"] == 0
        self._assert_reconciles(counts, 3)

    def test_report_lines_show_not_checked_status(self):
        text = self._report([None])
        assert ": NOT_CHECKED" in text
        assert "OUT_OF_STOCK" not in text

    def test_no_enabled_products(self):
        text = core.build_report([], core.default_state(), T0, "Daily report")
        assert "No products enabled yet" in text
        assert "In stock:" not in text          # nothing to count, nothing shown

    def test_totals_reconcile_for_every_status_combination(self):
        """Parametrized sweep: the four buckets always sum to the enabled count."""
        combos = [
            [core.IN_STOCK],
            [core.OUT_OF_STOCK],
            [core.UNKNOWN],
            [None],
            [core.IN_STOCK, None],
            [core.OUT_OF_STOCK, core.UNKNOWN, None, None],
            [core.IN_STOCK, core.IN_STOCK, core.OUT_OF_STOCK,
             core.UNKNOWN, None, None],
        ]
        for statuses in combos:
            counts = report_counts(self._report(statuses))
            self._assert_reconciles(counts, len(statuses))


# =========================================================================== #
# 14. Telegram message splitting
# =========================================================================== #
class _SendResponse:
    """Stand-in for a Telegram sendMessage HTTP response."""

    status_code = 200

    def __init__(self, payload):
        self._payload = payload
        self.content = json.dumps(payload).encode()

    def json(self):
        return self._payload


class _FakeTelegram:
    """Records sendMessage calls; optionally fails specific call indexes."""

    def __init__(self, fail_on=None):
        self.calls = []
        self.fail_on = set(fail_on or [])

    def post(self, url, json=None, timeout=None):
        index = len(self.calls)
        self.calls.append({"url": url, "json": json, "timeout": timeout})
        if index in self.fail_on:
            return _SendResponse({"ok": False, "description": "boom"})
        return _SendResponse({"ok": True, "result": {}})


class TestMessageSplitting:
    """Long reports must be split and fully delivered, never truncated."""

    @staticmethod
    def _long_report(lines=400):
        return "\n".join(
            f"product {i:03d}: IN_STOCK · ₹985.00 · offer text" for i in range(lines)
        )

    def test_report_below_limit_is_single_part(self):
        text = "🎮 Daily report\nIn stock: 1\nline two"
        assert core.split_message(text) == [text]

    def test_report_under_split_limit_is_not_split(self):
        text = self._long_report(lines=10)
        assert core.utf16_length(text) <= core.TELEGRAM_SPLIT_LIMIT
        assert core.split_message(text) == [text]

    def test_report_exceeding_limit_is_fully_preserved(self):
        text = self._long_report(lines=400)
        assert core.utf16_length(text) > core.TELEGRAM_SPLIT_LIMIT
        parts = core.split_message(text)
        assert len(parts) > 1
        assert "".join(parts) == text            # nothing silently discarded
        for part in parts:
            assert core.utf16_length(part) <= core.TELEGRAM_SPLIT_LIMIT
            assert core.utf16_length(part) <= core.TELEGRAM_MESSAGE_LIMIT

    def test_multiple_split_messages_preserve_order_and_line_boundaries(self):
        text = "\n".join(f"line {i:05d} · status IN_STOCK" for i in range(800))
        parts = core.split_message(text)
        assert len(parts) > 2                    # more than one continuation
        assert "".join(parts) == text
        # Every boundary between parts falls immediately after a newline, so
        # no line (and no heading) is ever cut in half.
        consumed = 0
        for part in parts[:-1]:
            consumed += len(part)
            assert text[consumed - 1] == "\n"

    def test_headings_stay_with_their_content(self):
        lines = ["🎮 Daily report", "2026-11-08T09:00:00+05:30", ""]
        lines += [f"Retailer PSN ₹{d}: IN_STOCK" for d in range(1000, 1400)]
        text = "\n".join(lines)
        parts = core.split_message(text)
        # The heading starts part 1 and never appears anywhere else.
        assert parts[0].startswith("🎮 Daily report\n")
        assert all("🎮 Daily report" not in part for part in parts[1:])
        assert "".join(parts) == text

    def test_long_individual_line_is_split_not_dropped(self):
        text = "A" * 10000                      # one line, no whitespace at all
        parts = core.split_message(text)
        assert len(parts) > 1
        assert "".join(parts) == text
        for part in parts:
            assert core.utf16_length(part) <= core.TELEGRAM_SPLIT_LIMIT
            assert part                             # no empty parts

    def test_long_line_with_emoji_respects_utf16_limit(self):
        # Each emoji is one Python character but TWO UTF-16 code units -- the
        # unit Telegram counts. Python-len-only splitting would overshoot.
        text = "🎮x" * 3000
        parts = core.split_message(text)
        assert len(parts) > 1
        assert "".join(parts) == text
        for part in parts:
            assert core.utf16_length(part) <= core.TELEGRAM_SPLIT_LIMIT

    def test_special_characters_survive_splitting(self):
        unit = ("🎮 Daily report\n"
                "₹1,000.00 → ₹985.00 · <b>bold</b> · **strong** · 🟢 in stock\n")
        text = unit * 200                        # way over the limit
        parts = core.split_message(text)
        assert len(parts) > 1
        assert "".join(parts) == text
        for part in parts:
            assert core.utf16_length(part) <= core.TELEGRAM_SPLIT_LIMIT
        # The HTML tag is never broken across parts.
        for part in parts:
            assert part.count("<b>") == part.count("</b>")

    def test_cut_never_lands_inside_an_html_tag(self):
        tag = '<a href="https://example.com/very/long/path">link</a>'
        text = "y" * 30 + tag
        parts = core.split_message(text, limit=60)
        assert "".join(parts) == text
        assert any(tag in part for part in parts)
        for part in parts:
            # balanced angle brackets => no part starts or ends mid-tag
            assert part.count("<") == part.count(">")

    def test_cut_never_lands_inside_markdown_code_span(self):
        text = "a" * 40 + "`code snippet here`" + "b" * 40
        parts = core.split_message(text, limit=30)
        assert "".join(parts) == text
        for part in parts:
            assert part.count("`") % 2 == 0       # no half-open code span

    def test_cut_never_lands_inside_markdown_emphasis(self):
        text = "a" * 40 + "**important**" + "b" * 40
        parts = core.split_message(text, limit=50)
        assert "".join(parts) == text
        for part in parts:
            assert part.count("**") % 2 == 0      # no half-open bold run

    def test_empty_text_yields_no_parts(self):
        assert core.split_message("") == []

    def test_invalid_limit_raises(self):
        with pytest.raises(ValueError):
            core.split_message("x" * 10, limit=0)

    def test_send_message_short_text_single_post(self):
        session = _FakeTelegram()
        assert core.send_message("tok", "123", "hello", session=session) is True
        assert len(session.calls) == 1
        assert session.calls[0]["json"]["text"] == "hello"

    def test_send_message_delivers_every_part_in_order(self):
        text = self._long_report(lines=400)
        session = _FakeTelegram()
        assert core.send_message("tok", "123", text, session=session) is True
        assert len(session.calls) > 1             # actually split
        joined = "".join(call["json"]["text"] for call in session.calls)
        assert joined == text                     # full content, in order
        for call in session.calls:
            assert call["json"]["chat_id"] == "123"
            assert core.utf16_length(call["json"]["text"]) <= core.TELEGRAM_MESSAGE_LIMIT

    def test_part_failure_is_logged_and_overall_send_reports_failure(self, caplog):
        text = self._long_report(lines=400)
        parts = core.split_message(text)
        assert len(parts) >= 3
        session = _FakeTelegram(fail_on={1})      # second part fails
        with caplog.at_level(logging.ERROR, logger="psn-alert"):
            ok = core.send_message("tok", "123", text, session=session)
        assert ok is False                        # caller can retry
        assert len(session.calls) == len(parts)   # remaining parts still attempted
        messages = [record.getMessage() for record in caplog.records]
        assert any("part 2 of" in message for message in messages)

    def test_empty_message_is_not_sent(self):
        session = _FakeTelegram()
        assert core.send_message("tok", "123", "", session=session) is False
        assert session.calls == []


# =========================================================================== #
# 15. Chat id isolation -- configuration, never persisted state
# =========================================================================== #
class TestChatIdIsolation:
    """TELEGRAM_CHAT_ID is read from the environment and never persisted.

    The chat id must not appear in the committed state file or in logs; the
    state file keeps only product observations and report scheduling.
    """

    def test_chat_id_read_from_environment_only(self, monkeypatch):
        monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
        assert core.chat_id() == ""
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "  123456789  ")
        assert core.chat_id() == "123456789"

    def test_default_state_has_no_chat_id(self):
        assert "chat_id" not in core.default_state()

    def test_save_state_never_writes_chat_id(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "999888777")
        path = tmp_path / "state.json"
        state = core.default_state()
        state["chat_id"] = "555444333"          # even if a caller sets it
        state["products"]["p1"] = {"status": core.IN_STOCK, "baseline": True}
        core.record_event(state, "p1", "RESTOCK", "restock message", T0)
        core.save_state(state, path)

        raw = path.read_text(encoding="utf-8")
        assert "chat_id" not in raw
        assert "555444333" not in raw            # no chat id from any source
        assert "999888777" not in raw            # not even from the env value

        # Product observations and event history survive untouched.
        loaded = core.load_state(path)
        assert "chat_id" not in loaded
        assert loaded["products"]["p1"]["status"] == core.IN_STOCK
        assert [e["type"] for e in loaded["events"]] == ["RESTOCK"]

    def test_legacy_state_file_keeps_history_but_loses_chat_id(self, tmp_path):
        """Upgrade path: existing observations preserved, chat id removed."""
        path = tmp_path / "state.json"
        legacy = {
            "version": 1,
            "chat_id": "111222333",
            "last_daily_report_date": "2026-11-08",
            "products": {"p1": {"status": core.OUT_OF_STOCK, "baseline": True}},
            "events": [{"at": T0, "product_id": "p1", "type": "RESTOCK",
                        "message": "m"}],
        }
        path.write_text(json.dumps(legacy), encoding="utf-8")

        state = core.load_state(path)
        assert "chat_id" not in state
        assert state["products"]["p1"]["status"] == core.OUT_OF_STOCK
        assert state["last_daily_report_date"] == "2026-11-08"
        assert len(state["events"]) == 1

        # The next save persists history without the chat id.
        core.save_state(state, path)
        raw = path.read_text(encoding="utf-8")
        assert "chat_id" not in raw
        assert "111222333" not in raw
        assert "p1" in raw                      # observations still committed

    def test_runner_reads_chat_from_environment_not_state(self, tmp_path, monkeypatch):
        """github_runner must take its destination from core.chat_id()."""
        import inspect

        import github_runner

        source = inspect.getsource(github_runner)
        assert 'state.get("chat_id")' not in source
        assert "core.chat_id()" in source

        monkeypatch.setenv("TELEGRAM_CHAT_ID", "444555666")
        assert core.chat_id() == "444555666"


# =========================================================================== #
# GYFTR: public brand-detail JSON feed
# =========================================================================== #
class TestGyftrExtractor:
    """GYFTR's brand pages are shells; its own JSON feed is the stock source.

    The feed publishes an explicit per-product ``stock_left`` count, so a
    zero is a real reading while an empty catalogue ("not listed") stays
    UNKNOWN -- the same rule the JSON-LD extractor follows.
    """

    @staticmethod
    def _payload(products) -> str:
        return json.dumps({"code": 200, "message": "", "data": {"products": products}})

    @staticmethod
    def _run(payload: str, denomination=1000):
        return core.extract_gyftr(
            payload, {"denomination": denomination, "extractor": "gyftr_api"}
        )

    @staticmethod
    def _row(mrp=1000, stock_left=7, name="Sony Playstation Rs - 1000"):
        return {"product_name": name, "mrp": mrp, "stock_left": stock_left}

    def test_registered_in_extractors(self):
        assert core.EXTRACTORS["gyftr_api"] is core.extract_gyftr

    def test_positive_stock_left_is_in_stock(self):
        result = self._run(self._payload([self._row(stock_left=7)]))
        assert result["status"] == core.IN_STOCK
        assert result["price"] == 1000.0
        assert result["ok"] is True

    def test_zero_stock_left_is_out_of_stock(self):
        """The feed keeps sold-out rows listed, so zero is a real count."""
        result = self._run(self._payload([self._row(stock_left=0)]))
        assert result["status"] == core.OUT_OF_STOCK

    def test_missing_stock_count_is_unknown(self):
        result = self._run(self._payload([self._row(stock_left=None)]))
        assert result["status"] == core.UNKNOWN
        assert "stock count" in result["note"]

    def test_empty_catalogue_is_unknown_not_out_of_stock(self):
        """Brand exists but publishes nothing: 'not listed' is not 'sold out'."""
        result = self._run(self._payload([]))
        assert result["ok"] is True
        assert result["status"] == core.UNKNOWN
        assert "no products" in result["note"]

    def test_absent_denomination_is_unknown_not_out_of_stock(self):
        result = self._run(
            self._payload([self._row(mrp=500, name="Sony Playstation Rs - 500")]),
            denomination=1000,
        )
        assert result["status"] == core.UNKNOWN
        assert "not among" in result["note"]

    def test_denomination_falls_back_to_product_name(self):
        result = self._run(
            self._payload([self._row(mrp=None, stock_left=4,
                                     name="Sony Playstation Rs - 2,000")]),
            denomination=2000,
        )
        assert result["status"] == core.IN_STOCK

    def test_name_fallback_prefers_rs_amount_over_other_digits(self):
        result = self._run(
            self._payload([self._row(mrp=None, stock_left=1,
                                     name="PS5 voucher Rs - 1000")]),
            denomination=1000,
        )
        assert result["status"] == core.IN_STOCK

    def test_non_json_response_raises(self):
        """A mangled/blocked reply preserves the last known status instead."""
        with pytest.raises(core.ExtractionError):
            core.extract_gyftr("<html>403 Forbidden</html>",
                               {"denomination": 1000, "extractor": "gyftr_api"})

    def test_error_code_payload_raises(self):
        with pytest.raises(core.ExtractionError):
            self._run(json.dumps({"status": "fail", "statusCode": 404}))

    def test_missing_product_list_raises(self):
        with pytest.raises(core.ExtractionError):
            self._run(json.dumps({"code": 200, "data": {"brand": {}}}))

    def test_observe_end_to_end(self):
        p = product(
            id="gyftr-psn-1000", retailer="GYFTR", extractor="gyftr_api",
            url="https://api.gyftr.com/gyftrapi/api/v1/brand/detail/sony-playstation",
            link="https://www.gyftr.com/sony-playstation",
        )
        obs = core.observe(p, html=self._payload([self._row(stock_left=2)]))
        assert obs["ok"] is True
        assert obs["status"] == core.IN_STOCK
        assert obs["error"] == ""


class TestGyftrRequestHeaders:
    """The feed needs the same Origin/Referer the site's own JS sends.

    Nothing else changes: every other host gets the plain HEADERS, and the
    header dict passed around is a copy so nothing leaks globally.
    """

    FEED = "https://api.gyftr.com/gyftrapi/api/v1/brand/detail/sony-playstation"

    def test_feed_url_identifies_its_origin(self):
        headers = core._headers_for(self.FEED)
        assert headers["Origin"] == "https://www.gyftr.com"
        assert headers["Referer"] == "https://www.gyftr.com/"
        assert headers["Accept"] == "application/json, text/plain, */*"
        assert headers["User-Agent"] == core.USER_AGENT

    @pytest.mark.parametrize("url", [
        "https://shop.rooter.gg/product/playstation-gift-cards",
        "https://e2zstore.com/product/rs-1000-playstation-network-wallet-top-up/",
        "https://www.stanshop.co/playstation-psn-gift-card-in-india",
        "https://api.example.com/some/feed",
    ])
    def test_other_hosts_get_plain_headers(self, url):
        assert core._headers_for(url) == core.HEADERS

    def test_base_headers_are_never_mutated(self):
        headers = core._headers_for(self.FEED)
        headers["Origin"] = "https://evil.example"
        assert "Origin" not in core.HEADERS


# =========================================================================== #
# Woohoo: offered slabs from the page, stock from the public inventory ledger
# =========================================================================== #
class TestWoohooExtractor:
    """Woohoo publishes stock nowhere on the page -- the ledger is the signal.

    The shipped bundle maps every returned inventory row's denomination into
    ``outOfStockDenominations`` and blocks cart items whose price is listed
    there, so membership is the site's own explicit out-of-stock state. An
    offered slab absent from the ledger is therefore IN_STOCK, a listed slab
    is OUT_OF_STOCK, and anything unreadable stays UNKNOWN or preserves the
    previous status -- never a fabricated stock state.
    """

    PAGE_URL = "https://www.woohoo.in/playstation-e-gift-instant-voucher"
    ALL_SLABS = ["1000", "2000", "3000", "4000", "5000"]

    @pytest.fixture(autouse=True)
    def _clean_inventory_memo(self):
        core._WOOHOO_INVENTORY.clear()
        yield
        core._WOOHOO_INVENTORY.clear()

    @staticmethod
    def _page(slabs=None, upc="7864", include_product=True):
        slabs = TestWoohooExtractor.ALL_SLABS if slabs is None else slabs
        product_payload: dict = {}
        if include_product:
            product_payload = {"sku": "B2CEGVGBPS001",
                               "name": "PlayStation E-Gift Card"}
            product_payload["upc"] = {"id": upc}
            product_payload["price"] = {
                "type": "SLAB", "min": "1000", "max": "5000",
                "denominations": slabs, "defaultPrice": "2000",
            }
        state = {"appReducer": {"product": product_payload}}
        return (
            "<html><head><title>PlayStation E Gift Card</title></head>"
            "<body><script>window.__INITIAL_STATE = "
            + json.dumps(state) + ";</script></body></html>"
        )

    @staticmethod
    def _ledger(denominations, total=None, code="0"):
        rows = [{
            "entityId": 4200 + i, "upcId": 7864,
            "upc": "QC-EGV-PlayStation-VAR", "denomination": denom,
            "createdAt": "2026-11-07 11:19:52 +0000 UTC",
            "updatedAt": "2026-11-07 11:19:52 +0000 UTC",
        } for i, denom in enumerate(denominations)]
        payload = {
            "code": code, "inventories": rows,
            "message": "Inventories fetched successfully.",
            "total": len(rows) if total is None else total,
        }
        return json.dumps(payload)

    @staticmethod
    def _product(denomination=1000):
        return product(
            id=f"woohoo-psn-{denomination}", retailer="Woohoo",
            denomination=denomination,
            url=TestWoohooExtractor.PAGE_URL, extractor="woohoo_api",
        )

    @staticmethod
    def _serve(body, calls=None):
        """Fake ``core.fetch_html`` returning (or raising) ``body``."""
        def fake(url, timeout=30.0):
            if calls is not None:
                calls.append(url)
            if isinstance(body, BaseException):
                raise body
            return body
        return fake

    # -- wiring ------------------------------------------------------------ #
    def test_registered_in_extractors(self):
        assert core.EXTRACTORS["woohoo_api"] is core.extract_woohoo

    def test_inventory_url_derives_upc_from_configured_query(self):
        # urlencode percent-encodes the bracketed keys; decode to assert the
        # query's actual structure.
        url = unquote(core.woohoo_inventory_url("7864"))
        assert (url.startswith(
            "https://www.woohoo.in/proxy/locale/en-in/product/inventories?"))
        assert "universalProductCodes.entityId" in url
        assert "[value]=7864" in url
        assert "[limit]=2000" in url and "[offset]=0" in url

    # -- in stock ----------------------------------------------------------- #
    def test_offered_slab_absent_from_ledger_is_in_stock(self, monkeypatch):
        """The ledger lists what is sold out; absence means purchasable."""
        monkeypatch.setattr(core, "fetch_html",
                            self._serve(self._ledger(["2000", "3000"])))
        obs = core.observe(self._product(1000), html=self._page())
        assert obs["ok"] is True
        assert obs["status"] == core.IN_STOCK

    def test_empty_ledger_is_in_stock_for_every_offered_slab(self, monkeypatch):
        """Control brands return inventories: [] while normally purchasable."""
        monkeypatch.setattr(core, "fetch_html",
                            self._serve(self._ledger([])))
        for denom in (1000, 5000):
            obs = core.observe(self._product(denom), html=self._page())
            assert obs["status"] == core.IN_STOCK

    # -- out of stock ------------------------------------------------------- #
    def test_listed_denomination_is_explicitly_out_of_stock(self, monkeypatch):
        monkeypatch.setattr(core, "fetch_html",
                            self._serve(self._ledger(["1000", "2000"])))
        obs = core.observe(self._product(1000), html=self._page())
        assert obs["ok"] is True
        assert obs["status"] == core.OUT_OF_STOCK

    def test_ledger_row_without_denomination_is_product_out_of_stock(
            self, monkeypatch):
        """The bundle's isProductOutOfStock: a denom-less row sells nothing."""
        body = json.dumps({
            "code": "0",
            "inventories": [{"entityId": 1, "upcId": 7864, "denomination": ""}],
            "message": "", "total": 1,
        })
        monkeypatch.setattr(core, "fetch_html", self._serve(body))
        obs = core.observe(self._product(4000), html=self._page())
        assert obs["status"] == core.OUT_OF_STOCK

    # -- price and denomination come from the data, never the URL ----------- #
    def test_price_is_the_amount_the_page_publishes(self, monkeypatch):
        monkeypatch.setattr(core, "fetch_html",
                            self._serve(self._ledger(["1000", "5000"])))
        in_stock = core.observe(self._product(3000), html=self._page())
        assert in_stock["price"] == 3000.0
        out = core.observe(self._product(5000), html=self._page())
        assert out["status"] == core.OUT_OF_STOCK
        assert out["price"] == 5000.0

    def test_ledger_url_uses_the_upc_embedded_in_the_page(self, monkeypatch):
        calls: list[str] = []
        monkeypatch.setattr(core, "fetch_html",
                            self._serve(self._ledger([]), calls))
        core.observe(self._product(1000),
                     html=self._page(upc="9999"))
        assert len(calls) == 1
        assert "[value]=9999" in unquote(calls[0])

    # -- ambiguous reads stay UNKNOWN --------------------------------------- #
    def test_unoffered_denomination_is_unknown_without_touching_ledger(
            self, monkeypatch):
        """A slab Woohoo no longer offers is 'not sold', not 'sold out'."""
        calls: list[str] = []
        monkeypatch.setattr(core, "fetch_html",
                            self._serve(self._ledger([]), calls))
        obs = core.observe(self._product(7000), html=self._page())
        assert obs["ok"] is True
        assert obs["status"] == core.UNKNOWN
        assert "not among" in obs["note"]
        assert calls == []  # never asked the ledger about an unoffered slab

    def test_missing_slab_list_is_unknown(self, monkeypatch):
        monkeypatch.setattr(core, "fetch_html",
                            self._serve(self._ledger([])))
        obs = core.observe(self._product(1000),
                           html=self._page(slabs=[]))
        assert obs["status"] == core.UNKNOWN
        assert "no denomination list" in obs["note"]

    def test_incomplete_ledger_is_unknown_not_out_of_stock(self, monkeypatch):
        """total beyond the rows actually returned means a partial reply."""
        monkeypatch.setattr(core, "fetch_html",
                            self._serve(self._ledger(["1000", "2000"],
                                                     total=7)))
        obs = core.observe(self._product(3000), html=self._page())
        assert obs["ok"] is True
        assert obs["status"] == core.UNKNOWN
        assert "incomplete" in obs["note"]

    # -- malformed / failed reads ------------------------------------------- #
    def test_page_without_initial_state_raises(self):
        with pytest.raises(core.ExtractionError, match="__INITIAL_STATE"):
            core.extract_woohoo("<html>Access denied</html>",
                                {"denomination": 1000})

    def test_truncated_initial_state_raises(self):
        with pytest.raises(core.ExtractionError, match="truncated"):
            core.extract_woohoo(
                'window.__INITIAL_STATE = {"appReducer": {"product": {',
                {"denomination": 1000})

    def test_page_without_product_data_raises(self):
        with pytest.raises(core.ExtractionError, match="no product data"):
            core.extract_woohoo(self._page(include_product=False),
                                {"denomination": 1000})

    def test_page_without_upc_id_raises(self):
        page = ('window.__INITIAL_STATE = '
                + json.dumps({"appReducer": {"product": {"sku": "x"}}}))
        with pytest.raises(core.ExtractionError, match="UPC id"):
            core.extract_woohoo(page, {"denomination": 1000})

    def test_malformed_ledger_json_preserves_status_via_observe(
            self, monkeypatch):
        monkeypatch.setattr(core, "fetch_html",
                            self._serve("<html>503 Service Unavailable</html>"))
        obs = core.observe(self._product(1000), html=self._page())
        assert obs["ok"] is False
        assert obs["status"] is None  # never a stock state
        assert "not valid JSON" in obs["error"]

    def test_missing_stock_field_raises(self, monkeypatch):
        body = json.dumps({"code": "0", "message": "", "total": 0})
        monkeypatch.setattr(core, "fetch_html", self._serve(body))
        with pytest.raises(core.ExtractionError, match="no inventory list"):
            core.extract_woohoo(self._page(),
                                {"denomination": 1000, "extractor": "woohoo_api"})

    def test_error_code_payload_raises(self, monkeypatch):
        monkeypatch.setattr(
            core, "fetch_html",
            self._serve(self._ledger([], code="INTERNAL_ERROR")))
        with pytest.raises(core.ExtractionError, match="unexpected inventory"):
            core.extract_woohoo(self._page(),
                                {"denomination": 1000, "extractor": "woohoo_api"})

    @pytest.mark.parametrize("failure", [
        core.requests.HTTPError("503 Service Unavailable"),
        core.requests.Timeout("read timed out"),
        ConnectionError("connection reset"),
    ])
    def test_ledger_fetch_failures_never_produce_a_status(
            self, monkeypatch, failure):
        monkeypatch.setattr(core, "fetch_html", self._serve(failure))
        obs = core.observe(self._product(1000), html=self._page())
        assert obs["ok"] is False
        assert obs["status"] is None
        assert failure.__class__.__name__ in obs["error"]

    def test_page_fetch_failure_never_produces_a_status(self):
        session = _RaisingSession(core.requests.Timeout("read timed out"))
        obs = core.observe(self._product(1000), session=session)
        assert obs["ok"] is False
        assert obs["status"] is None

    # -- per-cycle sharing --------------------------------------------------- #
    def test_five_entries_share_one_ledger_request(self, monkeypatch):
        calls: list[str] = []
        monkeypatch.setattr(core, "fetch_html",
                            self._serve(self._ledger(["1000"]), calls))
        page = self._page()
        for denom in (1000, 2000, 3000, 4000, 5000):
            core.observe(self._product(denom), html=page)
        assert len(calls) == 1

    def test_a_failed_ledger_request_is_memoized_for_the_cycle(
            self, monkeypatch):
        calls: list[str] = []
        monkeypatch.setattr(
            core, "fetch_html",
            self._serve(core.requests.Timeout("read timed out"), calls))
        page = self._page()
        first = core.observe(self._product(1000), html=page)
        second = core.observe(self._product(2000), html=page)
        assert first["ok"] is False and second["ok"] is False
        assert len(calls) == 1  # one timeout per cycle, not one per entry

    # -- alert behaviour around the new extractor ---------------------------- #
    def test_no_restock_alert_on_first_observation(self):
        evaluation = core.evaluate(
            self._product(), None, observation(core.IN_STOCK, 1000.0), T1)
        assert evaluation.alerts == []
        assert evaluation.entry["baseline"] is True
        assert evaluation.entry["status"] == core.IN_STOCK

    def test_unknown_is_never_read_as_out_of_stock(self):
        previous = {
            "status": core.OUT_OF_STOCK, "price": 1000.0, "discount": "",
            "cashback": "", "last_error": "", "first_seen_at": T0,
            "last_changed_at": T0, "baseline": True,
            "last_known_status": core.OUT_OF_STOCK, "note": "",
        }
        evaluation = core.evaluate(
            self._product(), previous, observation(core.UNKNOWN, None), T1)
        assert evaluation.alerts == []
        assert evaluation.entry["status"] == core.UNKNOWN
        # The witnessed OUT_OF_STOCK survives UNKNOWN for the next comparison.
        assert evaluation.entry["last_known_status"] == core.OUT_OF_STOCK

    def test_fetch_failure_keeps_the_previous_known_status(self):
        previous = {
            "status": core.IN_STOCK, "price": 1000.0, "discount": "",
            "cashback": "", "last_error": "", "first_seen_at": T0,
            "last_changed_at": T0, "baseline": True,
            "last_known_status": core.IN_STOCK, "note": "",
        }
        failed = observation(ok=False, status=None,
                             error="requests.Timeout: read timed out")
        evaluation = core.evaluate(self._product(), previous, failed, T1)
        assert evaluation.alerts == []
        assert evaluation.entry["status"] == core.IN_STOCK  # not OUT_OF_STOCK
        assert evaluation.entry["last_error"] != ""

    def test_restock_fires_after_a_witnessed_out_of_stock(self):
        previous = {
            "status": core.OUT_OF_STOCK, "price": 1000.0, "discount": "",
            "cashback": "", "last_error": "", "first_seen_at": T0,
            "last_changed_at": T0, "baseline": True,
            "last_known_status": core.OUT_OF_STOCK, "note": "",
        }
        evaluation = core.evaluate(
            self._product(), previous, observation(core.IN_STOCK, 1000.0), T1)
        assert [a.type for a in evaluation.alerts] == ["RESTOCK"]
        assert self.PAGE_URL in evaluation.alerts[0].message

    def test_observe_end_to_end(self, monkeypatch):
        monkeypatch.setattr(core, "fetch_html",
                            self._serve(self._ledger(["1000", "2000",
                                                      "3000", "4000"])))
        obs = core.observe(self._product(5000), html=self._page())
        assert obs == {
            "ok": True, "status": core.IN_STOCK, "price": 5000.0,
            "discount": "", "cashback": "", "error": "", "note": "",
        }


class _RaisingSession:
    """Session stand-in whose ``get`` always fails (page-level fetch tests)."""

    def __init__(self, exc: BaseException):
        self.exc = exc

    def get(self, *args, **kwargs):
        raise self.exc


class TestAlertLink:
    """``link`` lets a data-feed URL alert with the human page instead."""

    @staticmethod
    def _previous(status=core.OUT_OF_STOCK, price=1000.0):
        return {
            "status": status, "price": price, "discount": "", "cashback": "",
            "last_error": "", "first_seen_at": T0, "last_changed_at": T0,
            "baseline": True, "last_known_status": status, "note": "",
        }

    def test_link_field_overrides_fetched_url_in_alerts(self):
        p = product(
            id="gyftr-psn-1000", retailer="GYFTR", extractor="gyftr_api",
            url="https://api.gyftr.com/gyftrapi/api/v1/brand/detail/sony-playstation",
            link="https://www.gyftr.com/sony-playstation",
        )
        evaluation = core.evaluate(p, self._previous(),
                                   observation(core.IN_STOCK, 1000.0), T1)
        assert [a.type for a in evaluation.alerts] == ["RESTOCK"]
        message = evaluation.alerts[0].message
        assert "https://www.gyftr.com/sony-playstation" in message
        assert "api.gyftr.com" not in message

    def test_url_is_used_when_no_link_is_given(self):
        evaluation = core.evaluate(product(), self._previous(),
                                   observation(core.IN_STOCK, 1000.0), T1)
        assert [a.type for a in evaluation.alerts] == ["RESTOCK"]
        assert product()["url"] in evaluation.alerts[0].message


# =========================================================================== #
# Disabled entries that can become monitorable (GYFTR's enable signal)
# =========================================================================== #
class TestEnableCandidates:
    """A disabled entry with a URL is re-checked each cycle.

    When it starts reading a real stock status it has become monitorable,
    so the run must say so (a GitHub Actions warning) instead of leaving it
    silently disabled. An empty catalogue stays UNKNOWN and silent.
    """

    FEED = "https://api.gyftr.com/gyftrapi/api/v1/brand/detail/sony-playstation"

    @staticmethod
    def _products():
        return [
            product(id="enabled-one", enabled=True),
            product(id="gyftr-1000", retailer="GYFTR", extractor="gyftr_api",
                    url=TestEnableCandidates.FEED, denomination=1000,
                    link="https://www.gyftr.com/sony-playstation", enabled=False),
            product(id="gyftr-2000", retailer="GYFTR", extractor="gyftr_api",
                    url=TestEnableCandidates.FEED, denomination=2000,
                    enabled=False),
            product(id="no-url", url="", enabled=False),
        ]

    @staticmethod
    def _payload(products) -> str:
        return json.dumps({"code": 200, "message": "", "data": {"products": products}})

    @staticmethod
    def _probe(payload_or_exc, monkeypatch):
        """Run the runner's probe against a canned feed; capture warnings."""
        import github_runner

        calls: list[str] = []

        def fake_fetch(url, **kwargs):
            calls.append(url)
            if isinstance(payload_or_exc, BaseException):
                raise payload_or_exc
            return payload_or_exc

        monkeypatch.setattr(core, "fetch_html", fake_fetch)
        warnings: list[str] = []
        cache: dict = {}
        messages = github_runner.probe_enable_candidates(
            TestEnableCandidates._products(), cache, delay=0.0,
            warn=warnings.append,
        )
        return messages, warnings, calls, cache

    def test_only_disabled_entries_with_a_url_are_candidates(self):
        ids = [p["id"] for p in core.enable_candidates(self._products())]
        assert ids == ["gyftr-1000", "gyftr-2000"]   # not enabled, not url-less

    def test_empty_feed_stays_silent_but_is_still_checked(self, monkeypatch):
        messages, warnings, calls, cache = self._probe(
            self._payload([]), monkeypatch)
        assert messages == [] and warnings == []
        # Both entries share one URL: exactly one request for the cycle.
        assert calls == [self.FEED]
        assert self.FEED in cache

    def test_listed_in_stock_entry_warns_to_enable(self, monkeypatch):
        messages, warnings, calls, _ = self._probe(
            self._payload([{"product_name": "Sony Playstation Rs - 1000",
                            "mrp": 1000, "stock_left": 7}]),
            monkeypatch,
        )
        assert len(messages) == 1          # 1000 reads a status; 2000 stays UNKNOWN
        assert "gyftr-1000" in messages[0]
        assert core.IN_STOCK in messages[0]
        assert warnings == messages
        assert calls == [self.FEED]

    def test_listed_out_of_stock_entry_also_warns(self, monkeypatch):
        """A readable stockout is the cue too -- it lets restocks alert later."""
        messages, _, _, _ = self._probe(
            self._payload([{"product_name": "Sony Playstation Rs - 1000",
                            "mrp": 1000, "stock_left": 0}]),
            monkeypatch,
        )
        assert len(messages) == 1
        assert core.OUT_OF_STOCK in messages[0]

    def test_fetch_failure_stays_silent(self, monkeypatch):
        """A broken feed must not crash the cycle or cry wolf."""
        messages, warnings, _, cache = self._probe(
            ConnectionError("boom"), monkeypatch)
        assert messages == [] and warnings == []
        assert isinstance(cache[self.FEED], ConnectionError)


# =========================================================================== #
# WooCommerce Store API fallback source (e2z)
# =========================================================================== #
class TestWcStoreApiExtractor:
    """The public Store API answers with *listed* products only.

    Listed with explicit stock fields = a reading. Absent = UNKNOWN, never
    OUT_OF_STOCK: this store hides out-of-stock products from the
    catalogue query, so absence is ambiguous by construction and must not
    be promoted into a stockout (which could then fake a restock).
    """

    PAGE = ("https://e2zstore.com/product/"
            "rs-1000-playstation-network-wallet-top-up/")

    @staticmethod
    def _product(**overrides):
        base = dict(
            id="e2z-psn-1000", retailer="e2z Store", denomination=1000,
            url=TestWcStoreApiExtractor.PAGE, extractor="wc_store_api",
            enabled=True,
        )
        base.update(overrides)
        return base

    @staticmethod
    def _listed(slug="rs-1000-playstation-network-wallet-top-up",
                price="100000", in_stock=True, purchasable=True, omit=()):
        item = {
            "slug": slug,
            "is_in_stock": in_stock,
            "is_purchasable": purchasable,
            "prices": {"price": price, "currency_code": "INR"},
        }
        for key in omit:
            item.pop(key, None)
        return item

    @staticmethod
    def _previous(status=core.OUT_OF_STOCK, price=1000.0):
        return {
            "status": status, "price": price, "discount": "", "cashback": "",
            "last_error": "", "first_seen_at": T0, "last_changed_at": T0,
            "baseline": True, "last_known_status": status, "note": "",
        }

    def test_registered_in_extractors(self):
        assert core.EXTRACTORS["wc_store_api"] is core.extract_wc_store_api

    def test_listed_in_stock_is_in_stock(self):
        result = core.extract_wc_store_api(json.dumps([self._listed()]),
                                           self._product())
        assert result["ok"] is True
        assert result["status"] == core.IN_STOCK
        assert result["price"] == 1000.0

    def test_listed_with_explicit_false_stock_is_out_of_stock(self):
        """An explicit stock field is a reading -- unlike an absence."""
        result = core.extract_wc_store_api(
            json.dumps([self._listed(in_stock=False, purchasable=False)]),
            self._product())
        assert result["status"] == core.OUT_OF_STOCK

    def test_absent_from_catalogue_is_unknown_not_out_of_stock(self):
        result = core.extract_wc_store_api(json.dumps([]), self._product())
        assert result["ok"] is True
        assert result["status"] == core.UNKNOWN

    def test_someone_elses_product_is_not_ours(self):
        payload = json.dumps([self._listed(slug="other-product",
                                           price="50000")])
        result = core.extract_wc_store_api(payload, self._product())
        assert result["status"] == core.UNKNOWN

    def test_missing_stock_field_is_unknown(self):
        result = core.extract_wc_store_api(
            json.dumps([self._listed(omit=("is_in_stock",))]),
            self._product())
        assert result["status"] == core.UNKNOWN

    def test_in_stock_but_not_purchasable_is_unknown(self):
        result = core.extract_wc_store_api(
            json.dumps([self._listed(purchasable=False)]), self._product())
        assert result["status"] == core.UNKNOWN

    def test_price_mismatch_is_unknown(self):
        """A wrong price means we are not looking at our product."""
        result = core.extract_wc_store_api(
            json.dumps([self._listed(price="99900")]), self._product())
        assert result["status"] == core.UNKNOWN

    def test_missing_prices_is_unknown(self):
        item = self._listed(omit=("prices",))
        result = core.extract_wc_store_api(json.dumps([item]),
                                           self._product())
        assert result["status"] == core.UNKNOWN

    def test_malformed_json_raises_extraction_error(self):
        with pytest.raises(core.ExtractionError, match="not valid JSON"):
            core.extract_wc_store_api("<html>403 Forbidden</html>",
                                      self._product())

    def test_non_product_object_payload_raises_extraction_error(self):
        """A dict that is not a product (e.g. an error body) is unusable."""
        with pytest.raises(core.ExtractionError,
                           match="expected list or product object"):
            core.extract_wc_store_api(json.dumps({"code": 404}),
                                      self._product())

    # -- single-product path route (payload is one object, not a list) ---- #
    def test_single_object_in_stock_payload_is_in_stock(self):
        result = core.extract_wc_store_api(json.dumps(self._listed()),
                                           self._product())
        assert result["ok"] is True
        assert result["status"] == core.IN_STOCK
        assert result["price"] == 1000.0

    def test_single_object_out_of_stock_payload_is_out_of_stock(self):
        """The path route's explicit false is a reading, hidden or not."""
        result = core.extract_wc_store_api(
            json.dumps(self._listed(in_stock=False, purchasable=False)),
            self._product())
        assert result["status"] == core.OUT_OF_STOCK

    def test_single_object_for_a_different_slug_is_unknown(self):
        result = core.extract_wc_store_api(
            json.dumps(self._listed(slug="other-product", price="50000")),
            self._product())
        assert result["status"] == core.UNKNOWN
        assert "different product" in result["note"]

    def test_single_object_missing_stock_field_is_unknown(self):
        result = core.extract_wc_store_api(
            json.dumps(self._listed(omit=("is_in_stock",))),
            self._product())
        assert result["status"] == core.UNKNOWN

    def test_single_object_price_mismatch_is_unknown(self):
        result = core.extract_wc_store_api(
            json.dumps(self._listed(price="99900")), self._product())
        assert result["status"] == core.UNKNOWN

    def test_malformed_response_never_produces_a_status(self, monkeypatch):
        monkeypatch.setattr(core, "fetch_html",
                            lambda url, **kwargs: "<html>oops</html>")
        obs = core.observe(self._product())
        assert obs["ok"] is False
        assert obs["status"] is None

    def test_absence_keeps_the_previous_status_and_never_alerts(self):
        """Not-listed while hidden must not fake a stockout or a restock."""
        obs = core.observe(self._product(), html=json.dumps([]))
        assert obs["ok"] is True
        assert obs["status"] == core.UNKNOWN
        evaluation = core.evaluate(self._product(), self._previous(), obs, T1)
        assert evaluation.alerts == []
        assert evaluation.entry["last_known_status"] == core.OUT_OF_STOCK

    def test_listed_in_stock_after_a_witnessed_stockout_alerts(self):
        obs = core.observe(self._product(),
                           html=json.dumps([self._listed()]))
        evaluation = core.evaluate(self._product(), self._previous(), obs, T1)
        assert [a.type for a in evaluation.alerts] == ["RESTOCK"]
        # The alert links the human product page, not the JSON endpoint.
        assert self.PAGE in evaluation.alerts[0].message


# =========================================================================== #
# Fallback source wiring (core.observe + github_runner.observe_cached)
# =========================================================================== #
class TestFallbackSource:
    """A product may carry a second, permitted source.

    It is read only when the primary page failed, and at most once per
    cycle: the runner replays the cached primary failure instead of
    re-asking the endpoint that just refused us. Without a configured
    fallback nothing changes -- the primary failure is reported verbatim.
    """

    PAGE = ("https://e2zstore.com/product/"
            "rs-1000-playstation-network-wallet-top-up/")
    API = ("https://e2zstore.com/wp-json/wc/store/v1/products"
           "/rs-1000-playstation-network-wallet-top-up")

    @staticmethod
    def _product(**overrides):
        base = dict(
            id="e2z-psn-1000", retailer="e2z Store", denomination=1000,
            url=TestFallbackSource.PAGE, extractor="jsonld_offers",
            enabled=True,
            fallback={"url": TestFallbackSource.API,
                      "extractor": "wc_store_api"},
        )
        base.update(overrides)
        return base

    @staticmethod
    def _previous(status=core.OUT_OF_STOCK, price=1000.0):
        return {
            "status": status, "price": price, "discount": "", "cashback": "",
            "last_error": "", "first_seen_at": T0, "last_changed_at": T0,
            "baseline": True, "last_known_status": status, "note": "",
        }

    @staticmethod
    def _api_listing(in_stock=True):
        return json.dumps([{
            "slug": "rs-1000-playstation-network-wallet-top-up",
            "is_in_stock": in_stock,
            "is_purchasable": in_stock,
            "prices": {"price": "100000", "currency_code": "INR"},
        }])

    def test_without_a_fallback_the_primary_failure_is_reported_unchanged(self):
        p = self._product()
        p.pop("fallback")
        err = core.requests.HTTPError("403 Client Error: Forbidden")
        obs = core.observe(p, primary_error=err)
        assert obs["ok"] is False
        assert obs["status"] is None
        assert "HTTPError" in obs["error"]

    def test_fallback_is_read_after_the_primary_page_fails(self, monkeypatch):
        calls: list[str] = []

        def fake_fetch(url, **kwargs):
            calls.append(url)
            if url == self.PAGE:
                raise core.requests.HTTPError("403 Client Error: Forbidden")
            return json.dumps([])   # hidden from the catalogue while OOS

        monkeypatch.setattr(core, "fetch_html", fake_fetch)
        obs = core.observe(self._product())
        assert obs["ok"] is True
        assert obs["status"] == core.UNKNOWN
        assert calls == [self.PAGE, self.API]

    def test_cached_primary_failure_is_not_reasked(self, monkeypatch):
        """The runner replays the cycle's cached failure: exactly one
        fallback read, and the endpoint that refused us is never asked
        again this cycle."""
        calls: list[str] = []

        def fake_fetch(url, **kwargs):
            calls.append(url)
            return self._api_listing()

        monkeypatch.setattr(core, "fetch_html", fake_fetch)
        cached = core.requests.HTTPError("403 Client Error: Forbidden")
        obs = core.observe(self._product(), primary_error=cached)
        assert obs["ok"] is True
        assert obs["status"] == core.IN_STOCK
        assert calls == [self.API]

    def test_both_sources_failing_preserves_the_previous_status(
            self, monkeypatch):
        def fake_fetch(url, **kwargs):
            raise core.requests.HTTPError("403 Client Error: Forbidden")

        monkeypatch.setattr(core, "fetch_html", fake_fetch)
        obs = core.observe(self._product())
        assert obs["ok"] is False
        assert obs["status"] is None
        evaluation = core.evaluate(self._product(),
                                   self._previous(status=core.IN_STOCK),
                                   obs, T1)
        assert evaluation.alerts == []
        assert evaluation.entry["status"] == core.IN_STOCK  # preserved

    def test_fallback_parse_failure_is_a_failed_observation(self, monkeypatch):
        def fake_fetch(url, **kwargs):
            if url == self.PAGE:
                raise core.requests.HTTPError("403 Client Error: Forbidden")
            return "<html>not json</html>"

        monkeypatch.setattr(core, "fetch_html", fake_fetch)
        obs = core.observe(self._product())
        assert obs["ok"] is False
        assert obs["status"] is None

    def test_unknown_fallback_extractor_fails_safe(self):
        p = self._product(fallback={"url": self.API, "extractor": "nope"})
        obs = core.observe(p, primary_error=RuntimeError("boom"))
        assert obs["ok"] is False
        assert obs["status"] is None
        assert "unknown fallback extractor" in obs["error"]

    def test_fallback_without_url_fails_safe(self):
        p = self._product(fallback={"extractor": "wc_store_api"})
        obs = core.observe(p, primary_error=RuntimeError("boom"))
        assert obs["ok"] is False
        assert obs["status"] is None

    def test_primary_page_that_fetches_but_no_longer_parses_falls_back(
            self, monkeypatch):
        """A changed page still reaches the second source -- but only
        through a real parse failure, never through 'no offers found'."""
        p = self._product(extractor="woohoo_api")
        monkeypatch.setattr(core, "fetch_html",
                            lambda url, **kwargs: json.dumps([]))
        obs = core.observe(p, html="<html>Access denied</html>")
        assert obs["ok"] is True
        assert obs["status"] == core.UNKNOWN

    def test_runner_replays_the_cached_failure_through_the_fallback(
            self, monkeypatch):
        import github_runner

        calls: list[str] = []

        def fake_fetch(url, **kwargs):
            calls.append(url)
            return json.dumps([])

        monkeypatch.setattr(core, "fetch_html", fake_fetch)
        cache = {self.PAGE:
                 core.requests.HTTPError("403 Client Error: Forbidden")}
        obs, fetched = github_runner.observe_cached(self._product(), cache)
        assert fetched is False          # no second primary request
        assert obs["ok"] is True
        assert obs["status"] == core.UNKNOWN
        assert calls == [self.API]       # exactly one fallback read


# =========================================================================== #
# Hubble: public voucher-product JSON API
# =========================================================================== #
class TestHubbleExtractor:
    """Hubble sells digital codes: no stock counter exists anywhere.

    The brand's own ``status`` and the orderable amount range are the
    readings. An ACTIVE brand whose range covers the denomination is
    IN_STOCK, an explicit non-ACTIVE status is OUT_OF_STOCK, and a
    denomination outside the range is "not offered" -- UNKNOWN, never a
    fake stockout (the GYFTR/JSON-LD rule).
    """

    @staticmethod
    def _payload(status="ACTIVE", min_amount=1000, max_amount=5000,
                 step=1, denominations=(1000, 2000), rewards=()):
        return json.dumps({
            "externalId": "01HFBM1T0MZ8C3M7PDRWRA8TKE",
            "brandKey": "playstation",
            "name": "Playstation",
            "status": status,
            "type": "GIFT_CARD",
            "amountConditions": {
                "minAmount": min_amount, "maxAmount": max_amount,
                "defaultAmount": 1000, "denominations": list(denominations),
                "stepAmount": step,
            },
            "rewardDetails": [
                {"discountPercentage": pct, "rewardType": kind}
                for pct, kind in rewards
            ],
        })

    @staticmethod
    def _run(payload, denomination=1000):
        return core.extract_hubble(
            payload, {"denomination": denomination, "extractor": "hubble_api"})

    def test_registered_in_extractors(self):
        assert core.EXTRACTORS["hubble_api"] is core.extract_hubble

    def test_active_preset_denomination_reads_in_stock_at_face_value(self):
        result = self._run(self._payload(), denomination=1000)
        assert result["ok"] is True
        assert result["status"] == core.IN_STOCK
        assert result["price"] == 1000.0
        assert result["discount"] == ""

    def test_custom_amount_inside_the_range_reads_in_stock(self):
        # Rs.3000/4000/5000 are not quick-pick presets but are sold through
        # the custom-amount input (min 1000, max 5000, step 1).
        for denomination in (3000, 4000, 5000):
            result = self._run(self._payload(), denomination=denomination)
            assert result["status"] == core.IN_STOCK, denomination
            assert result["price"] == float(denomination)

    def test_denomination_outside_the_range_is_unknown_not_out_of_stock(self):
        result = self._run(self._payload(), denomination=7000)
        assert result["status"] == core.UNKNOWN
        assert result["price"] is None
        assert "not orderable" in result["note"]

    def test_off_step_denomination_is_unknown(self):
        # Inside the range but not reachable from minAmount on the step.
        result = self._run(self._payload(min_amount=1000, step=500),
                           denomination=1250)
        assert result["status"] == core.UNKNOWN

    def test_non_active_brand_is_out_of_stock(self):
        # The store's own sellability flag: an explicit reading, not an
        # inference, so it counts as a real status.
        result = self._run(self._payload(status="INACTIVE"), denomination=1000)
        assert result["status"] == core.OUT_OF_STOCK
        assert "INACTIVE" in result["note"]

    def test_promo_percentage_lands_in_discount(self):
        result = self._run(self._payload(rewards=((5.0, "PREPAID"),)),
                           denomination=1000)
        assert result["status"] == core.IN_STOCK
        assert result["discount"] == "5% off"

    def test_zero_percent_reward_is_no_discount(self):
        result = self._run(self._payload(rewards=((0.0, "PREPAID"),)),
                           denomination=1000)
        assert result["discount"] == ""

    def test_missing_amount_conditions_is_unknown(self):
        payload = json.dumps({"status": "ACTIVE"})
        result = self._run(payload, denomination=1000)
        assert result["status"] == core.UNKNOWN
        assert "amount conditions" in result["note"]

    def test_unusable_amount_range_is_unknown(self):
        result = self._run(self._payload(min_amount="free", max_amount=5000),
                           denomination=1000)
        assert result["status"] == core.UNKNOWN
        assert "amount range" in result["note"]

    def test_invalid_json_raises_to_preserve_the_last_status(self):
        with pytest.raises(core.ExtractionError):
            self._run("<html>blocked</html>", denomination=1000)

    def test_wrong_shape_raises_to_preserve_the_last_status(self):
        with pytest.raises(core.ExtractionError):
            self._run(json.dumps(["not", "a", "brand"]), denomination=1000)
        with pytest.raises(core.ExtractionError):
            self._run(json.dumps({"brandKey": "playstation"}), denomination=1000)

    def test_promo_change_raises_the_discount_alert_once(self):
        product = {"id": "hubble-psn-1000", "retailer": "Hubble",
                   "denomination": 1000,
                   "url": "https://api.myhubble.money/v1/store/products/"
                          "voucher-product/01HFBM1T0MZ8C3M7PDRWRA8TKE",
                   "extractor": "hubble_api"}
        quiet = core.evaluate(product, None, self._run(self._payload()), T0)
        assert quiet.alerts == []                      # baseline, silent
        promo = core.evaluate(
            product, quiet.entry,
            self._run(self._payload(rewards=((5.0, "PREPAID"),))), T1)
        assert [a.type for a in promo.alerts] == ["DISCOUNT"]
        again = core.evaluate(
            product, promo.entry,
            self._run(self._payload(rewards=((5.0, "PREPAID"),))), T2)
        assert again.alerts == []                      # deduplicated


# =========================================================================== #
# fetch_html(): bounded retries for transient faults only
# =========================================================================== #
class TestFetchRetry:
    """403/429 are decisions, not glitches: exactly one attempt.

    Connection faults, timeouts and HTTP 5xx get one extra attempt and
    then raise, so the observation still fails safe (status preserved).
    """

    class _Response:
        def __init__(self, status, text="ok"):
            self.status_code = status
            self.text = text

        def raise_for_status(self):
            if self.status_code >= 400:
                raise core.requests.HTTPError(f"{self.status_code} Error",
                                              response=self)

    class _Session:
        def __init__(self, script):
            self.script = list(script)
            self.calls: list[str] = []

        def get(self, url, **kwargs):
            self.calls.append(url)
            item = self.script.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item

    def test_success_costs_one_request(self):
        session = self._Session([self._Response(200)])
        assert core.fetch_html("https://x.test/p", session=session) == "ok"
        assert len(session.calls) == 1

    @pytest.mark.parametrize("status", [400, 403, 404, 429])
    def test_client_errors_are_never_retried(self, status):
        session = self._Session([self._Response(status)])
        with pytest.raises(core.requests.HTTPError):
            core.fetch_html("https://x.test/p", session=session)
        assert len(session.calls) == 1

    @pytest.mark.parametrize("status", [500, 502, 503])
    def test_server_errors_get_exactly_one_extra_attempt(self, status):
        session = self._Session([self._Response(status),
                                 self._Response(status)])
        with pytest.raises(core.requests.HTTPError):
            core.fetch_html("https://x.test/p", session=session)
        assert len(session.calls) == 2

    def test_server_error_recovers_on_the_extra_attempt(self):
        session = self._Session([self._Response(503),
                                 self._Response(200, "recovered")])
        html = core.fetch_html("https://x.test/p", session=session)
        assert html == "recovered"
        assert len(session.calls) == 2

    @pytest.mark.parametrize("fault", [
        core.requests.ConnectionError("reset"),
        core.requests.Timeout("read timed out"),
        ConnectionError("reset"),
    ])
    def test_connection_faults_get_exactly_one_extra_attempt(self, fault):
        session = self._Session([fault, fault])
        with pytest.raises(type(fault)):
            core.fetch_html("https://x.test/p", session=session)
        assert len(session.calls) == 2

    def test_retries_zero_makes_every_answer_final(self):
        session = self._Session([self._Response(503)])
        with pytest.raises(core.requests.HTTPError):
            core.fetch_html("https://x.test/p", session=session, retries=0)
        assert len(session.calls) == 1


# =========================================================================== #
# Per-website alert quiet window and combined messages
# =========================================================================== #
class TestAlertQuietWindow:
    NOW = "2026-11-22T13:00:00+05:30"

    def test_new_state_is_not_quiet(self):
        assert core.website_is_quiet({}, "Rooter", self.NOW) is False
        empty = {"alert_quiet_until": {}}
        assert core.website_is_quiet(empty, "Rooter", self.NOW) is False

    def test_marked_website_is_quiet_until_the_window_expires(self):
        state: dict = {}
        core.mark_website_alerted(state, "Rooter", self.NOW, minutes=15)
        assert core.website_is_quiet(
            state, "Rooter", "2026-11-22T13:14:59+05:30") is True
        # Exactly at the boundary the window is over: notify again.
        assert core.website_is_quiet(
            state, "Rooter", "2026-11-22T13:15:00+05:30") is False
        assert core.website_is_quiet(
            state, "Rooter", "2026-11-22T14:00:00+05:30") is False

    def test_quiet_is_per_website(self):
        state: dict = {}
        core.mark_website_alerted(state, "Rooter", self.NOW)
        assert core.website_is_quiet(state, "StanShop", self.NOW) is False

    def test_empty_retailer_is_never_quiet(self):
        state = {"alert_quiet_until": {"": "2099-01-01T00:00:00+05:30"}}
        assert core.website_is_quiet(state, "", self.NOW) is False

    def test_corrupt_marker_fails_open(self):
        state = {"alert_quiet_until": {"Rooter": "not-a-timestamp"}}
        assert core.website_is_quiet(state, "Rooter", self.NOW) is False

    def test_default_window_is_15_minutes(self, monkeypatch):
        monkeypatch.delenv("ALERT_QUIET_MINUTES", raising=False)
        assert core.alert_quiet_minutes() == 15.0

    def test_window_length_is_env_configurable(self, monkeypatch):
        monkeypatch.setenv("ALERT_QUIET_MINUTES", "10")
        assert core.alert_quiet_minutes() == 10.0

    def test_invalid_env_falls_back_to_default_not_silence(self, monkeypatch):
        monkeypatch.setenv("ALERT_QUIET_MINUTES", "soon")
        assert core.alert_quiet_minutes() == 15.0

    def test_zero_disables_the_window(self, monkeypatch):
        monkeypatch.setenv("ALERT_QUIET_MINUTES", "0")
        state: dict = {}
        core.mark_website_alerted(state, "Rooter", self.NOW)
        assert core.website_is_quiet(state, "Rooter", self.NOW) is False


class TestCombineAlerts:
    @staticmethod
    def _restock(retailer: str, denom, price) -> core.Alert:
        link = "https://shop.example.test/p"
        return core.Alert(
            "RESTOCK", f"{retailer.lower()}-psn-{denom}",
            f"🟢 BACK IN STOCK\n{retailer} PSN ₹{denom}\n"
            f"Link: {link}\nPrice: ₹{price:,.2f}",
            retailer=retailer, detail=f"₹{denom} (₹{price:,.0f})", link=link,
        )

    def test_same_type_alerts_collapse_into_one_message(self):
        alerts = [self._restock("Rooter", d, p)
                  for d, p in ((1000, 985), (2000, 1970), (3000, 2955))]
        text = core.combine_alerts(alerts)
        assert text.count("🟢 BACK IN STOCK") == 1
        assert text.count("Link: https://shop.example.test/p") == 1
        assert "Rooter PSN" in text
        for expected in ("₹1000 (₹985)", "₹2000 (₹1,970)", "₹3000 (₹2,955)"):
            assert expected in text

    def test_mixed_types_keep_separate_sections(self):
        drop = core.Alert(
            "PRICE_DROP", "rooter-psn-2000",
            "🔻 PRICE DROP\nRooter PSN ₹2000\nLink: https://x.test/p",
            retailer="Rooter", detail="₹2000: ₹2,000 → ₹1,970",
            link="https://x.test/p",
        )
        text = core.combine_alerts([self._restock("Rooter", 1000, 985), drop])
        assert "🟢 BACK IN STOCK" in text
        assert "🔻 PRICE DROP" in text
        assert text.index("🟢") < text.index("🔻")
        assert text.count("Link: ") == 2

    def test_unstructured_alerts_fall_back_to_original_messages(self):
        text = core.combine_alerts([
            core.Alert("RESTOCK", "a", "message one"),
            core.Alert("RESTOCK", "b", "message two"),
        ])
        assert text == "message one\n\nmessage two"


class TestDispatchAlerts:
    NOW = "2026-11-22T13:00:00+05:30"

    @staticmethod
    def _alerts(retailer: str = "Rooter", count: int = 2) -> dict:
        return {
            retailer: [
                core.Alert("RESTOCK", f"p{i}", f"message {i}",
                           retailer=retailer, detail=f"₹{(i + 1) * 1000}",
                           link="https://x.test/p")
                for i in range(count)
            ]
        }

    @staticmethod
    def _collector():
        delivered: list[str] = []

        def deliver(text: str) -> bool:
            delivered.append(text)
            return True

        return delivered, deliver

    def test_one_combined_message_then_quiet(self):
        state: dict = {}
        delivered, deliver = self._collector()
        messages, suppressed = core.dispatch_alerts(
            state, self._alerts(), self.NOW, deliver)
        assert (messages, suppressed) == (1, 0)
        assert len(delivered) == 1
        assert delivered[0].count("RESTOCK") == 1 or "🟢" in delivered[0]
        assert "₹1000" in delivered[0] and "₹2000" in delivered[0]
        # Same website again inside the window: suppressed, nothing sent.
        messages, suppressed = core.dispatch_alerts(
            state, self._alerts(), "2026-11-22T13:10:00+05:30", deliver)
        assert (messages, suppressed) == (0, 2)
        assert len(delivered) == 1

    def test_other_website_is_not_affected(self):
        state: dict = {}
        _, deliver = self._collector()
        core.dispatch_alerts(state, self._alerts("Rooter"), self.NOW, deliver)
        messages, suppressed = core.dispatch_alerts(
            state, self._alerts("StanShop"), self.NOW, deliver)
        assert (messages, suppressed) == (1, 0)

    def test_after_the_window_a_new_event_notifies_again(self):
        state: dict = {}
        _, deliver = self._collector()
        core.dispatch_alerts(state, self._alerts(), self.NOW, deliver)
        messages, _ = core.dispatch_alerts(
            state, self._alerts(), "2026-11-22T13:15:00+05:30", deliver)
        assert messages == 1

    def test_failed_delivery_does_not_open_the_window(self):
        state: dict = {}
        messages, _ = core.dispatch_alerts(
            state, self._alerts(), self.NOW, lambda t: False)
        assert messages == 0
        assert not state.get("alert_quiet_until")
        # Next cycle retries immediately instead of being swallowed.
        messages, _ = core.dispatch_alerts(
            state, self._alerts(), "2026-11-22T13:01:00+05:30",
            lambda t: True)
        assert messages == 1

    def test_dry_run_neither_delivers_nor_opens_the_window(self):
        state: dict = {}
        delivered, deliver = self._collector()
        messages, suppressed = core.dispatch_alerts(
            state, self._alerts(), self.NOW, deliver, dry_run=True)
        assert (messages, suppressed) == (1, 0)
        assert delivered == []
        assert not state.get("alert_quiet_until")

    def test_dry_run_still_reports_suppression(self):
        state: dict = {}
        core.mark_website_alerted(state, "Rooter", self.NOW, minutes=15)
        messages, suppressed = core.dispatch_alerts(
            state, self._alerts(), "2026-11-22T13:05:00+05:30",
            lambda t: True, dry_run=True)
        assert (messages, suppressed) == (0, 2)

    def test_two_retailers_share_one_message(self):
        """Several websites flipping in one cycle = one notification total."""
        state: dict = {}
        delivered, deliver = self._collector()
        alerts = {**self._alerts("Rooter"), **self._alerts("StanShop")}
        messages, suppressed = core.dispatch_alerts(
            state, alerts, self.NOW, deliver)
        assert (messages, suppressed) == (1, 0)
        assert len(delivered) == 1
        # Each website keeps its own labelled section in the shared message.
        assert "Rooter PSN" in delivered[0]
        assert "StanShop PSN" in delivered[0]
        # The single send opens both websites' quiet windows.
        quiet = state["alert_quiet_until"]
        assert "Rooter" in quiet and "StanShop" in quiet

    def test_quiet_retailer_is_left_out_of_the_single_message(self):
        state: dict = {}
        core.mark_website_alerted(state, "Rooter", self.NOW, minutes=15)
        delivered, deliver = self._collector()
        alerts = {**self._alerts("Rooter"), **self._alerts("StanShop"),
                  **self._alerts("Hubble")}
        messages, suppressed = core.dispatch_alerts(
            state, alerts, "2026-11-22T13:05:00+05:30", deliver)
        assert (messages, suppressed) == (1, 2)
        assert len(delivered) == 1
        assert "Rooter" not in delivered[0]           # muted website is out
        assert "StanShop PSN" in delivered[0]
        assert "Hubble PSN" in delivered[0]
        # The muted website keeps its original window; the others opened one.
        quiet = state["alert_quiet_until"]
        assert quiet["Rooter"] == "2026-11-22T13:15:00+05:30"
        assert quiet["StanShop"] == "2026-11-22T13:20:00+05:30"

    def test_failed_send_opens_no_window_for_any_retailer(self):
        state: dict = {}
        alerts = {**self._alerts("Rooter"), **self._alerts("StanShop")}
        messages, _ = core.dispatch_alerts(
            state, alerts, self.NOW, lambda t: False)
        assert messages == 0
        assert not state.get("alert_quiet_until")
        # Nothing muted: the next cycle may send immediately.
        messages, _ = core.dispatch_alerts(
            state, alerts, "2026-11-22T13:01:00+05:30", lambda t: True)
        assert messages == 1

    def test_dry_run_counts_one_message_for_several_retailers(self):
        state: dict = {}
        delivered, deliver = self._collector()
        alerts = {**self._alerts("Rooter"), **self._alerts("Hubble")}
        messages, suppressed = core.dispatch_alerts(
            state, alerts, self.NOW, deliver, dry_run=True)
        assert (messages, suppressed) == (1, 0)
        assert delivered == []
        assert not state.get("alert_quiet_until")

    def test_evaluate_stamps_structured_alert_context(self):
        product = {"id": "rooter-psn-1000", "retailer": "Rooter",
                   "denomination": 1000, "url": "https://x.test/p",
                   "extractor": "rooter_rsc"}
        out = {"ok": True, "status": core.OUT_OF_STOCK, "price": 985.0,
               "discount": "", "cashback": ""}
        previous = core.evaluate(product, None, out, T0).entry
        result = core.evaluate(
            product, previous,
            {"ok": True, "status": core.IN_STOCK, "price": 985.0,
             "discount": "Pro price ₹993.33", "cashback": ""}, T1)
        types = [a.type for a in result.alerts]
        assert types[0] == "RESTOCK"
        restock = result.alerts[0]
        assert restock.retailer == "Rooter"
        assert restock.detail == "₹1000 (₹985)"
        assert restock.link == "https://x.test/p"
        discount = next(a for a in result.alerts if a.type == "DISCOUNT")
        assert discount.detail == "₹1000: Pro price ₹993.33"


# =========================================================================== #
# The committed products.yaml stays within the verified envelope
# =========================================================================== #
class TestRepositoryConfig:
    """Counts and the exact enabled set are pinned.

    Enabling a product is a deliberate, separately verified act; this is
    what proves no run or edit silently enabled one.
    """

    EXPECTED_ENABLED = {
        # Rooter 5
        "rooter-psn-1000", "rooter-psn-2000", "rooter-psn-3000",
        "rooter-psn-4000", "rooter-psn-5000",
        # e2z Store 6
        "e2z-psn-1000", "e2z-psn-2000", "e2z-psn-3000", "e2z-psn-4000",
        "e2z-psn-5000", "e2z-psn-7000",
        # StanShop 4
        "stan-psn-1000", "stan-psn-2000", "stan-psn-3000", "stan-psn-4000",
        # Woohoo 5
        "woohoo-psn-1000", "woohoo-psn-2000", "woohoo-psn-3000",
        "woohoo-psn-4000", "woohoo-psn-5000",
        # GYFTR 4 (its Rs.4000 card does not exist; see below)
        "gyftr-psn-1000", "gyftr-psn-2000", "gyftr-psn-3000",
        "gyftr-psn-5000",
        # Hubble 5 (all five amounts sit inside its orderable range)
        "hubble-psn-1000", "hubble-psn-2000", "hubble-psn-3000",
        "hubble-psn-4000", "hubble-psn-5000",
    }

    @pytest.fixture
    def products(self):
        return core.load_products()

    def test_configured_count_is_45(self, products):
        # The 45-entry baseline: Rooter, e2z Store, StanShop, Woohoo, GYFTR,
        # Hubble and the blocked-retailer placeholders.
        assert len(products) == 45

    def test_enabled_count_is_29(self, products):
        assert len(core.enabled_products(products)) == 29

    def test_enabled_set_is_exactly_the_verified_entries(self, products):
        enabled = {p["id"] for p in core.enabled_products(products)}
        assert enabled == self.EXPECTED_ENABLED

    def test_every_enabled_entry_has_a_known_extractor_and_https_url(
            self, products):
        for p in core.enabled_products(products):
            assert p.get("extractor") in core.EXTRACTORS, p["id"]
            assert str(p.get("url", "")).startswith("https://"), p["id"]

    def test_e2z_entries_carry_the_store_api_fallback(self, products):
        e2z = [p for p in products if p["id"].startswith("e2z-")]
        assert len(e2z) == 6
        for p in e2z:
            fallback = p.get("fallback") or {}
            assert fallback.get("extractor") == "wc_store_api", p["id"]
            url = str(fallback.get("url", ""))
            prefix = ("https://e2zstore.com/wp-json/wc/store/v1/products/")
            assert url.startswith(prefix), p["id"]
            # The requested slug must be exactly the page's slug.
            assert url[len(prefix):] == p["url"].rstrip("/").rsplit("/", 1)[-1], \
                p["id"]

    def test_blocked_retailers_stay_disabled(self, products):
        for p in products:
            if p["id"].startswith(("gamestheshop-", "amazon-", "paytm-")):
                assert p["enabled"] is False, p["id"]

    def test_unlisted_gyftr_denomination_stays_disabled(self, products):
        # GYFTR sells no Rs.4000 PlayStation card (verified against the live
        # feed 2026-11-22): an entry that can never read a real status must
        # not be enabled, but it keeps its URL as an enable-candidate so the
        # run annotates itself if GYFTR starts listing the denomination.
        entry = next(p for p in products if p["id"] == "gyftr-psn-4000")
        assert entry["enabled"] is False
        assert str(entry["url"]).startswith("https://")

    def test_enabled_gyftr_entries_share_one_feed_url(self, products):
        # Four enabled entries, one request per cycle: the feed URL must be
        # identical for every enabled GYFTR entry (the cycle fetch cache is
        # keyed by URL, which is also what makes the Rs.4000 probe free).
        gyftr = [p for p in core.enabled_products(products)
                 if p["id"].startswith("gyftr-")]
        assert len(gyftr) == 4
        assert len({p["url"] for p in gyftr}) == 1
        assert all(p["extractor"] == "gyftr_api" for p in gyftr)
