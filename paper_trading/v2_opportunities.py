"""Online candidate screen. Only price history available before the current decision."""

from statistics import fmean
from decimal import Decimal as D
from math import sqrt, isfinite
from backend.identity import Denied
from paper_trading.entry_quality import EntryQuality
from paper_trading.entry_fees import describe
from paper_trading.v2_market import SCALE
from paper_trading.v2_sizing import cents, size_order, round_trip_cost, value

WINDOWS = (3, 5, 8, 13, 21, 32)
SIZES = (0.01, 0.02, 0.04, 0.06, 0.08, 0.10, 0.12)


def scan(
    asset, history, book, *, now, signal, cash_chf, equity_chf, held_units, can_buy,
    max_buy_target_pct=None, physical_target_pct=None, proposal_cap_pct=None,
    committee_factor=None, committee_veto=False, quantity_step=None, cost_guard=False, legs=1,
    tactical_buy_target_pct=None, belenos_target_pct=None, provider_target_pct=None,
    observe_cost_margin=None, confirm_signal_cost=False, cost_reserve=None, market_lot=None,
    autonomous=False, allocation_fraction=None, native_terms=None, native_forecast_mean=None,
):
    """Compare four price rules, six horizons and seven explicit allocations.

    Outputs distinguish configurations scored, feasible orders after deduplication
    and the single selected order. A score is a heuristic, not a forecast of profit.
    """
    if native_forecast_mean is not None and (native_terms is None or signal!="buy" or
            not autonomous or type(native_forecast_mean) not in (int,float) or not isfinite(native_forecast_mean)):
        raise ValueError("native_forecast_screen_identity")
    if autonomous:
        if allocation_fraction is None or not 0 <= allocation_fraction <= 1:
            raise ValueError("El perfil autónomo necesita una asignación válida")
        allocations = (float(allocation_fraction),)
    else:
        allocations = SIZES
    mid = float(book.mid)
    size = 0
    eligible = {}
    rejected = {"signal": 0, "quotes_or_risk": 0, "cost_or_edge": 0, "size": 0}
    quality = EntryQuality.measure(history, mid) if cost_guard else None
    require_confirmation = bool(quality and confirm_signal_cost and len(history) >= 5)
    if require_confirmation:
        # Match the five-reference momentum used by the technical vote, expressed
        # as a fraction in exactly the same quote currency as the candidate's cost.
        current_momentum = mid / history[-5] - 1
        since_last_close = mid / history[-1] - 1
        rejected["signal_cost"] = 0
    if quality:
        rejected.update(confirmation=0, volatility_limit=0, sell_band=0)
    if max_buy_target_pct is not None:
        rejected["quantum"] = 0
    if physical_target_pct is not None:
        rejected["qpu"] = 0
    bounds = [x for x in (belenos_target_pct, provider_target_pct) if x is not None]
    exposure_limit = (min(bounds) if signal == "buy" else max(bounds)) if bounds else None
    limit_name = "qpu_providers" if provider_target_pct is not None else "belenos"
    if exposure_limit is not None:
        rejected[limit_name] = 0
    if committee_factor is not None or committee_veto:
        rejected["committee"] = 0
    best = None
    preview=None
    spread = float((book.ask - book.bid) / book.mid)
    fresh = book.current(now)
    if native_terms is None:
        cash = cents(str(cash_chf))
        equity = cents(str(equity_chf))
    else:
        if (cash_chf is not None or equity_chf is not None or legs!=1 or not autonomous or market_lot is not None
                or cost_reserve is not None or native_terms.currency not in ("USD","USDT","EUR")
                or native_terms.q.market!=asset or native_terms.q.book!=book
                or native_terms.side!=signal or native_terms.now!=now
                or native_terms.held!=int(D(str(held_units))*SCALE)):
            raise ValueError("native_scan_currency_or_route_mismatch")
        cash,equity=native_terms.cash_minor,native_terms.equity_minor
    held = int(D(str(held_units)) * SCALE)
    # Sizing is identical across rules and horizons proposing the same side/target.
    sizes = {}
    resized = {}
    lot_blockers = {}
    for window in WINDOWS:
        if len(history) < window:
            continue
        past = history[-window:]
        avg = fmean(past)
        recent = fmean(past[-max(2, window // 3) :])
        momentum = mid / past[0] - 1
        break_edge = max(0.0, mid / max(past) - 1) - max(0.0, min(past) / mid - 1)
        features = (
            ("momentum", momentum),
            ("reversion", avg / mid - 1),
            ("ma_cross", recent / avg - 1),
            ("breakout", break_edge),
        )
        for rule, edge in features:
            side = "buy" if edge > 0 else "sell" if edge < 0 else "hold"
            for raw_target in allocations:
                size += 1
                if side == "hold" or side != signal:
                    rejected["signal"] += 1
                    continue
                if committee_veto or (committee_factor is not None and not 0 < committee_factor <= 1):
                    rejected["committee"] += 1
                    continue
                approved_target = raw_target if committee_factor is None else round(raw_target * committee_factor, 10)
                target = approved_target
                if autonomous:
                    applicable = [pct for pct in (physical_target_pct, exposure_limit)
                                  if pct is not None and pct >= 0]
                    if side == "buy" and max_buy_target_pct is not None:
                        applicable.append(max_buy_target_pct)
                    if applicable and side == "buy":
                        target = min(target, min(applicable) / 100)
                    elif applicable and side == "sell":
                        exposure = float(D(held) * book.mid * 100 / SCALE / equity) if equity else 0
                        target = min(target, max(0., exposure - max(applicable) / 100))
                    if applicable and target <= 0:
                        category = limit_name if exposure_limit is not None else (
                            "qpu" if physical_target_pct is not None else "quantum")
                        rejected[category] += 1
                        continue
                if side == "buy" and tactical_buy_target_pct is not None:
                    target = min(target, tactical_buy_target_pct / 100)
                if not fresh or (not autonomous and spread > 0.015) or (side == "buy" and not can_buy):
                    rejected["quotes_or_risk"] += 1
                    continue
                if target not in sizes:
                    if native_terms is not None:
                        if native_forecast_mean is not None and quality and require_confirmation and quality.confirmed:
                            resize={}
                            sizes[target]=native_terms.plan(target,entry_mean=native_forecast_mean,resize=resize)
                            if resize:
                                resized[target]=resize
                        else:
                            sizes[target]=native_terms.plan(target)
                    else:
                        plan = size_order(
                            book, side, target, cash=cash, equity=equity, held=held, quantity_step=quantity_step, legs=legs,
                            require_exit_depth=cost_guard, autonomous=autonomous, fx_market=market_lot
                        )
                        touch = book.ask if side == "buy" else book.bid
                        paper_cost = 0 if plan.reason else round_trip_cost(book,side,plan,legs=legs)
                        screening_cost = paper_cost
                        if not plan.reason and side == "buy" and cost_reserve:
                            screening_cost = round_trip_cost(book,side,plan,legs=legs,cost_reserve=cost_reserve)
                        lot_reason = None
                        if not plan.reason and market_lot:
                            from paper_trading.market_orders import check_market_lot
                            try:
                                check_market_lot(market_lot, side, plan.qty)
                                if cost_guard and side == "buy":
                                    check_market_lot(market_lot, "sell", held + plan.qty)
                            except Denied as blocked:
                                lot_reason = blocked.reason
                        sizes[target] = (
                            plan,
                            float(D(plan.qty) * touch / SCALE),
                            screening_cost, paper_cost, lot_reason,
                        )
                plan, notional, cost, paper_cost, lot_reason = sizes[target]
                if plan.reason:
                    cause = "exit_depth" if plan.reason == "exit_depth" else "size"
                    rejected[cause] = rejected.get(cause, 0) + 1
                    if native_terms is not None:
                        lot_blockers[plan.reason]=lot_blockers.get(plan.reason,0)+1
                    continue
                if lot_reason:
                    rejected["size"] += 1
                    lot_blockers[lot_reason] = lot_blockers.get(lot_reason,0)+1
                    continue
                # Reduction of inventory under a bearish consensus is allowed even
                # when saving future loss does not cover an immediate round-trip cost.
                strength = abs(edge)
                if quality:
                    physical_exit = (side == "sell" and physical_target_pct is not None
                                     and physical_target_pct >= 0 and value(held,book.mid)>equity*physical_target_pct/100)
                    if require_confirmation and (
                        (side=="buy" and ((native_forecast_mean is None and current_momentum <= 1.25*cost) or since_last_close < -paper_cost))
                        or (side=="sell" and not physical_exit and -current_momentum <= .5*cost)
                    ):
                        rejected["signal_cost"] += 1
                        continue
                    if side == "buy":
                        # A higher assumed fee must never make a price jump more acceptable.
                        reason = quality.buy_rejection(target, paper_cost, autonomous=autonomous)
                        if reason:
                            rejected[reason] += 1
                            continue
                        # The native model supplies the forward economic edge;
                        # historical directional agreement and quality are
                        # independent confirmations, not another cost hurdle.
                        strength = native_forecast_mean if native_forecast_mean is not None else strength*sqrt(min(1.0, 3 / window))
                    elif strength <= 0.5 * cost and not physical_exit:
                        if observe_cost_margin is not None and strength >= .75 * .5 * cost:
                            observe_cost_margin(side, strength, cost)
                        rejected["sell_band"] += 1
                        continue
                net = strength - cost * (1.25 if quality and side == "buy" else 1)
                if side == "buy" and net <= 0:
                    if observe_cost_margin is not None and strength >= .75 * cost * (1.25 if quality else 1):
                        observe_cost_margin(side, strength, cost)
                    rejected["cost_or_edge"] += 1
                    continue
                if physical_target_pct is not None and (
                    physical_target_pct < 0
                    or (side=="buy" and target*100>physical_target_pct)
                    or (side=="sell" and value(held-plan.qty,book.mid) < equity*physical_target_pct//100)
                ):
                    if physical_target_pct<0 and proposal_cap_pct is not None and (side=="sell" or target*100<=proposal_cap_pct):
                        score=(net if side=="buy" else abs(edge))*notional
                        if preview is None or score>preview[0]:
                            preview=(score,dict(side=side,target_fraction=target,edge=edge,cost=cost))
                    rejected["qpu"] += 1
                    continue
                if side == "buy" and max_buy_target_pct is not None and target > max_buy_target_pct / 100:
                    rejected["quantum"] += 1
                    continue
                if exposure_limit is not None:
                    resulting_units = held + plan.qty if side == "buy" else held - plan.qty
                    exposure = value(resulting_units, book.mid)
                    bound = equity * D(str(exposure_limit)) / 100
                    if (side == "buy" and exposure > bound) or (side == "sell" and exposure < bound):
                        rejected[limit_name] += 1
                        continue
                # Collapse several hypotheses specifying the same executable amount.
                intent = (side, plan.qty)
                score = net * notional if side == "buy" else abs(edge) * notional
                if intent not in eligible or eligible[intent] < score:
                    eligible[intent] = score
                rank = (
                    score,
                    notional,
                    abs(edge),
                    target,
                )  # stable order on identical ranks
                if best is None or rank > best[0]:
                    best = (
                        rank,
                        {
                            "asset": asset,
                            "side": side,
                            "rule": rule,
                            "window": window,
                            "target_pct": target * 100,
                            "target_fraction": target,
                            **({"raw_target_pct":raw_target*100,"target_pct_after_committee":approved_target*100}
                               if committee_factor is not None else {}),
                            **({"notional_chf":round(notional,6),"gross_chf":plan.gross/100,"fee_chf":plan.fee/100}
                               if native_terms is None else {"currency":native_terms.currency,"notional":round(notional,6),
                                   "gross":plan.gross/100,"fee":plan.fee/100}),
                            "quantity": str(D(plan.qty) / SCALE),
                            **({"entry_resize":resized[target]} if target in resized else {}),
                            "edge_pct": 100 * edge,
                            **({"adjusted_edge_pct": 100 * strength, "risk_cap_pct": None if autonomous else quality.exposure_limit * 100}
                               if quality else {}),
                            "roundtrip_cost_pct": 100 * cost,
                            **({"economic_edge_source":"native_forward_mean","forecast_mean_pct":100*native_forecast_mean}
                               if native_forecast_mean is not None else {}),
                            **({"entry_fee_reserve":describe(cost_reserve),"paper_roundtrip_cost_pct":100*paper_cost}
                               if side=="buy" and cost_reserve else {}),
                        },
                    )
    return {
        "candidates": size,
        "unique_feasible": len(eligible),
        "rejected": rejected,
        **({"lot_blockers":lot_blockers} if lot_blockers else {}),
        "selected": best[1] if best else None,
        **({"hardware_candidate":preview[1] if preview else None} if proposal_cap_pct is not None else {}),
    }
