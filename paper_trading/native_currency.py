"""Native USD/USDT shadow settlement primitives, with explicit custody and units.

Not wired to the active ledger or authorized to execute orders. All monetary values
are Decimal in their declared currency. No implicit FX, account reset or transfer.
"""
from dataclasses import dataclass
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR
import math
from paper_trading.v2_market import Book

CURRENCIES=frozenset(("USD","USDT"))
UNIT=D("0.00000001")

class NativeInputError(ValueError):
    def __init__(self,reason):
        self.reason=reason
        super().__init__(reason)

def decimal(value,*,positive=False):
    if isinstance(value,bool):raise NativeInputError("invalid_amount")
    try:x=D(str(value))
    except (ValueError,ArithmeticError,TypeError) as err:raise NativeInputError("invalid_amount") from err
    if not x.is_finite() or x<0 or x>D("1e15") or (positive and x==0):
        raise NativeInputError("invalid_amount")
    return x

def freshness(book,now):
    if not math.isfinite(now) or now<0:raise NativeInputError("invalid_clock")
    if book is None or book.received_at is None:return "missing_book_receipt"
    times=(book.bid_at,book.ask_at,book.received_at)
    if max(times)>now:return "future_timestamp"
    if not book.current(now):return "native_stale"
    return "fresh"

@dataclass(frozen=True)
class NativeQuote:
    venue:str
    market:str
    base:str
    currency:str
    book:Book
    def validate(self,now):
        euro=self.currency=="EUR" and self.venue=="kraken" and self.market.startswith("kraken:") and self.market.endswith("EUR")
        if (not euro and self.currency not in CURRENCIES) or not self.venue or not self.market or not self.base or self.base==self.currency:
            raise NativeInputError("unsupported_route")
        result=freshness(self.book,now)
        if result!="fresh":raise NativeInputError(result)
        return self

@dataclass(frozen=True)
class FeePolicy:
    fraction:D
    minimum:D
    slippage:D
    increment:D
    def validate(self):
        for v in (self.fraction,self.minimum,self.slippage,self.increment):decimal(v)
        if self.fraction>=1 or self.slippage>=1 or self.increment<=0:
            raise NativeInputError("invalid_fee_policy")

@dataclass(frozen=True)
class Settlement:
    venue:str
    market:str
    base:str
    currency:str
    side:str
    quantity:D
    price:D
    gross:D
    fee:D
    @property
    def cash_delta(self):
        return -self.gross-self.fee if self.side=="buy" else self.gross-self.fee

def round_step(amount,step,rounding):
    return (amount/step).to_integral_value(rounding=rounding)*step

def settle(quote,side,quantity,now,policy,*,lot_step,min_quantity,min_notional):
    quote.validate(now)
    policy.validate()
    quantity=decimal(quantity,positive=True)
    step=decimal(lot_step,positive=True)
    minimum=decimal(min_quantity,positive=True)
    minimum_cash=decimal(min_notional,positive=True)
    if side not in ("buy","sell"):raise NativeInputError("invalid_side")
    if quantity%step or quantity<minimum:raise NativeInputError("min_lot")
    buy=side=="buy"
    book=quote.book
    if quantity>(book.ask_size if buy else book.bid_size):raise NativeInputError("missing_depth")
    price=book.ask*(1+policy.slippage) if buy else book.bid*(1-policy.slippage)
    raw=quantity*price
    if raw<minimum_cash:raise NativeInputError("min_notional")
    gross=round_step(raw,policy.increment,ROUND_CEILING if buy else ROUND_FLOOR)
    fee=round_step(max(gross*policy.fraction,policy.minimum),policy.increment,ROUND_CEILING)
    if gross<=fee:raise NativeInputError("cost_exceeds_gross")
    return Settlement(quote.venue,quote.market,quote.base,quote.currency,side,quantity,price,gross,fee)

def settlement_venue(venue,currency):
    # One owner paper USD pool. The ledger key remains unchanged for replay.
    if venue in ("alpaca_iex","ibkr_demo","dukascopy","saxo_sim"):
        if currency!="USD":raise NativeInputError("native_market_mismatch")
        return "kraken"
    return venue


def apply(cash,positions,fill):
    # Custody belongs to each venue. Do not silently fund a different venue.
    new_cash=dict(cash); new_positions=dict(positions)
    ck=(fill.venue,fill.currency);pk=(fill.venue,fill.market,fill.base)
    available=decimal(cash.get(ck,0));held=decimal(positions.get(pk,0))
    updated_cash=available+fill.cash_delta
    updated_held=held+(fill.quantity if fill.side=="buy" else -fill.quantity)
    if updated_cash<0:raise NativeInputError("native_funds")
    if updated_held<0:raise NativeInputError("insufficient_position")
    new_cash[ck]=updated_cash;new_positions[pk]=updated_held
    return new_cash,new_positions

def usd_liquidation_value(amount,currency,now,usdt_usd=None):
    """Conservative mark for risk, not a conversion or transaction."""
    amount=decimal(amount)
    if currency=="USD" or amount==0:return amount
    if currency=="EUR":
        from paper_trading.native_eur124 import mark,KEY
        return mark(amount,{KEY:usdt_usd},now)
    if currency!="USDT":raise NativeInputError("unsupported_reference")
    if usdt_usd is None or (usdt_usd.base,usdt_usd.currency)!=("USDT","USD"):
        raise NativeInputError("missing_usdt_usd")
    try:usdt_usd.validate(now)
    except NativeInputError as err:raise NativeInputError("usdt_usd_"+err.reason) from err
    return amount*usdt_usd.book.bid

def expected_net(probability,gain,loss,entry_cost,exit_cost):
    p=decimal(probability)
    if p>1:raise NativeInputError("invalid_probability")
    return p*decimal(gain)-(1-p)*decimal(loss)-decimal(entry_cost)-decimal(exit_cost)
