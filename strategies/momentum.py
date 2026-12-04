"""One-step direction from a known synthetic three-tick window."""


def signal(prices):
    if len(prices) != 3 or min(prices) <= 0:
        raise ValueError("three positive prices required")
    if prices[0] < prices[1] < prices[2]:
        return "buy"
    if prices[0] > prices[1] > prices[2]:
        return "sell"
    return "hold"
