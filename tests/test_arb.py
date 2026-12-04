from datetime import datetime, timezone

from kalshi_bot import arb, fees


def test_fees_and_rebate():
    cfg = arb.ArbConfig()
    assert arb.kalshi_fee(10, 0.5) == 0.18                      # 0.07*10*.25 = 0.175 -> 0.18
    before = datetime(2026, 12, 1, tzinfo=timezone.utc); after = datetime(2027, 1, 2, tzinfo=timezone.utc)
    assert abs(arb.pm_coef(cfg, before) - 0.0695 * 0.3) < 1e-12 and arb.pm_coef(cfg, after) == 0.0695


def test_book_parsing_both_venues():
    k = arb.kalshi_asks({"orderbook_fp": {"yes_dollars": [["0.40", "5"], ["0.42", "3"]], "no_dollars": [["0.55", "7"]]}})
    assert [(l.price, l.qty) for l in k["yes"]] == [(0.45, 7.0)]            # 1 - best NO bid
    assert [(l.price, l.qty) for l in k["no"]] == [(0.58, 3.0), (0.6, 5.0)]
    p = arb.pm_asks({"marketData": {"bids": [{"px": {"value": "0.47"}, "qty": "10"}],
                                    "offers": [{"px": {"value": "0.50"}, "qty": "4"}]}})
    assert p["yes"][0].price == 0.5 and p["no"][0].price == 0.53 and p["no"][0].qty == 10


def test_arb_found_only_when_cheaper_than_a_dollar():
    cfg = arb.ArbConfig(min_edge=0.01, min_profit=0.0, max_contracts=50, max_cost=100)
    a = arb.Instrument("kalshi", "K", "yes", "A"); b = arb.Instrument("pm", "P", "no", "B")
    good = arb.price_pair("x", a, [arb.Level(0.45, 10)], b, [arb.Level(0.50, 6), arb.Level(0.52, 10)], cfg,
                          datetime(2026, 12, 1, tzinfo=timezone.utc))
    assert good and good.n == 6 and good.edge > 0.01     # 0.45+0.50 clears; 0.45+0.52 is 99.3c after fees, stops
    assert good.total_cost < good.n
    bad = arb.price_pair("x", a, [arb.Level(0.50, 10)], b, [arb.Level(0.50, 10)], cfg)
    assert bad is None                                                      # $1.00 + fees: no arb


def test_caps_limit_size():
    cfg = arb.ArbConfig(min_edge=0.01, min_profit=0.0, max_contracts=5, max_cost=100)
    a = arb.Instrument("kalshi", "K", "yes", "A"); b = arb.Instrument("pm", "P", "no", "B")
    o = arb.price_pair("x", a, [arb.Level(0.40, 100)], b, [arb.Level(0.40, 100)], cfg)
    assert o.n == 5
    cfg2 = arb.ArbConfig(min_edge=0.01, min_profit=0.0, max_contracts=100, max_cost=4.0)
    o2 = arb.price_pair("x", a, [arb.Level(0.40, 100)], b, [arb.Level(0.40, 100)], cfg2)
    assert o2.total_cost <= 4.0 + 0.05


def test_pm_order_body_uses_yes_price_for_no(monkeypatch):
    pm = arb.PolyClient()
    pm._key = type("K", (), {"sign": lambda self, m: b"sig"})(); pm.key_id = "kid"
    sent = {}
    class R:
        status_code = 200; content = b"{}"
        def json(self): return {}
    def post(url, json=None, headers=None, timeout=None):
        sent.update(json=json, headers=headers, url=url); return R()
    monkeypatch.setattr(pm.s, "post", post)
    pm.order("slug-x", "no", "buy", 7, 0.83)
    assert sent["json"]["price"]["value"] == "0.1700" and sent["json"]["intent"] == "ORDER_INTENT_BUY_SHORT"
    assert sent["json"]["tif"] == "TIME_IN_FORCE_FILL_OR_KILL" and "Idempotency-Key" in sent["headers"]
    assert sent["headers"]["X-PM-Access-Key"] == "kid"


def test_implausible_edge_is_flagged_as_suspect():
    cfg = arb.ArbConfig(min_edge=0.01, min_profit=0.0, max_contracts=5, max_cost=100)
    a = arb.Instrument("kalshi", "K", "yes", "A"); b = arb.Instrument("pm", "P", "no", "B")
    fake = arb.price_pair("x", a, [arb.Level(0.20, 50)], b, [arb.Level(0.20, 50)], cfg)   # 60c edge
    assert fake is not None and fake.suspect
    real = arb.price_pair("x", a, [arb.Level(0.46, 50)], b, [arb.Level(0.50, 50)], cfg)   # about 1.7c edge after fees
    assert real is not None and not real.suspect


def test_event_title_overlap_is_strict():
    assert arb.title_overlap("Will Kash Patel be out as FBI Director?", "Kash Patel out as FBI Director") > 0.7
    assert arb.title_overlap("Prime Minister of Sweden after the next election", "Prime Minister of India after next general election") < 0.7


def test_fee_formulas_and_configurable_schedule():
    # Kalshi: 0.07 * p * (1 - p) per contract, rounded up to the cent per order
    assert arb.kalshi_fee(1, 0.5) == 0.02                       # 0.0175 -> 0.02
    assert arb.kalshi_fee(100, 0.30) == 1.47                    # 0.07*100*0.21
    cfg = arb.ArbConfig(kalshi_taker=0.05, pm_taker=0.02, pm_rebate=False)
    assert arb.kalshi_fee(100, 0.5, cfg) == 1.25
    assert arb.pm_fee(100, 0.5, cfg) == 0.50                    # Polymarket schedule comes from config
    cfg2 = arb.ArbConfig(pm_taker=0.10, pm_rebate_frac=0.5)
    assert abs(arb.pm_coef(cfg2, datetime(2026, 12, 1, tzinfo=timezone.utc)) - 0.05) < 1e-12


def test_arb_needs_net_cost_under_a_dollar_after_fees_and_slippage():
    a = arb.Instrument("kalshi", "K", "yes", "A"); b = arb.Instrument("pm", "P", "no", "B")
    when = datetime(2026, 12, 1, tzinfo=timezone.utc)
    loose = arb.ArbConfig(min_edge=0.0, min_profit=0.0, slippage=0.0)
    # 0.49 + 0.49 = 0.98; fees about 2.3c -> about 1.003: prices under $1 but NOT an arb
    assert arb.price_pair("x", a, [arb.Level(0.49, 10)], b, [arb.Level(0.49, 10)], loose, when) is None
    ok = arb.price_pair("x", a, [arb.Level(0.47, 10)], b, [arb.Level(0.49, 10)], loose, when)
    assert ok is not None and ok.net_cost_per_pair < 1.0
    # the same prices stop being an arb once a 2c slippage allowance is required
    strict = arb.ArbConfig(min_edge=0.0, min_profit=0.0, slippage=0.02)
    assert arb.price_pair("x", a, [arb.Level(0.47, 10)], b, [arb.Level(0.49, 10)], strict, when) is None
    assert abs(ok.profit - (ok.n - ok.total_cost - ok.slip)) < 1e-9


def test_stake_split_is_equal_contracts_floored_to_both_books():
    cfg = arb.ArbConfig(min_edge=0.01, min_profit=0.0, max_contracts=100, max_cost=1000)
    a = arb.Instrument("kalshi", "K", "yes", "A"); b = arb.Instrument("pm", "P", "no", "B")
    o = arb.price_pair("x", a, [arb.Level(0.40, 7.9)], b, [arb.Level(0.40, 30)], cfg)
    assert o.n == 7                                             # whole contracts, limited by the thinner book
    n, fa, fb = arb.walk([arb.Level(0.40, 7.9)], [arb.Level(0.40, 30)], 0.07, 0.02, cfg)
    assert sum(q for _, q in fa) == sum(q for _, q in fb) == n == 7
    o2 = arb.price_pair("x", a, [arb.Level(0.40, 50)], b, [arb.Level(0.40, 3.5)], cfg)
    assert o2.n == 3


def test_kalshi_fee_rounds_up_to_the_cent_and_stake_split():
    # 0.07 * p * (1 - p) per contract, rounded UP to the next cent on the whole order
    assert fees.taker_fee_cents(1, 50) == 2          # 1.75c -> 2c
    assert fees.taker_fee_cents(1, 10) == 1          # 0.63c -> 1c
    assert fees.taker_fee_cents(100, 50) == 175      # 175.0c stays 175c
    assert fees.taker_fee_cents(3, 40) == 6          # 0.07*3*0.4*0.6 = 5.04c -> 6c
    assert fees.taker_fee_cents(0, 50) == 0
    assert arb.kalshi_fee(1, 0.50) == 0.02
    assert arb.kalshi_fee(10, 0.50) == fees.fee_dollars(10, 0.50)
    assert abs(fees.fee_dollars(10, 0.46) - 0.18) < 1e-9   # 0.07*10*0.46*0.54 = 17.388c -> 18c
    q = fees.pair_quote(10, 0.46, 0.50, rate_b=0.02)
    assert q["contracts"] == 10
    assert q["fee_a"] == fees.fee_dollars(10, 0.46)
    assert q["fee_b"] == fees.fee_dollars(10, 0.50, 0.02)
    assert abs(q["stake_a"] - (10 * 0.46 + q["fee_a"])) < 1e-9
    assert abs(q["stake_b"] - (10 * 0.50 + q["fee_b"])) < 1e-9
    assert q["stake_a"] != q["stake_b"]                       # equal contracts, unequal dollars
    assert abs(q["cost"] - (q["stake_a"] + q["stake_b"])) < 1e-9
    assert abs(q["edge"] - (10 - q["cost"])) < 1e-9
    assert abs(q["edge_pct"] - (q["edge"] / 10 * 100)) < 1e-9
    assert abs(q["net_per_pair"] - q["cost"] / 10) < 1e-9
    tight = fees.pair_quote(10, 0.49, 0.50, rate_b=0.02)
    assert tight["fee_a"] == 0.18 and tight["edge"] < 0   # 49c + 50c does not clear both fees


def test_config_reads_env_overrides(monkeypatch):
    monkeypatch.setenv("ARB_MAX_COST", "5"); monkeypatch.setenv("ARB_DAILY_LOSS_LIMIT", "2.5")
    monkeypatch.setenv("ARB_PM_TAKER", "0.05")
    cfg = arb.ArbConfig.from_env(max_contracts=4, min_edge=None)
    assert cfg.max_cost == 5.0 and cfg.daily_loss_limit == 2.5 and cfg.pm_taker == 0.05
    assert cfg.max_contracts == 4 and cfg.min_edge == 0.01 and cfg.live is False
