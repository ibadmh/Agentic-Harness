"""Splitting an expense, adding up balances and settling them."""

from .money import TallyError


def split(cents: int, people: list[tuple[str, int]]) -> dict[str, int]:
    names = [name for name, _ in people]
    if not people or len(set(names)) != len(names):
        raise TallyError("an expense needs one or more different people")
    if any(type(w) is not int or not 1 <= w <= 100 for _, w in people):
        raise TallyError("a weight is a whole number from 1 to 100")
    total = sum(weight for _, weight in people)
    shares = {name: cents * weight // total for name, weight in people}
    for name in names[: cents - sum(shares.values())]:
        shares[name] += 1
    return shares


def balances(expenses: list[dict]) -> dict[str, int]:
    result: dict[str, int] = {}
    for e in expenses:
        result[e["payer"]] = result.get(e["payer"], 0) + e["cents"]
        for name, share in split(e["cents"], e["people"]).items():
            result[name] = result.get(name, 0) - share
    return result


def settle(balances: dict[str, int]) -> list[tuple[str, str, int]]:
    if sum(balances.values()):
        raise TallyError("the balances do not add up to zero")
    left = dict(balances)
    payments = []
    while any(left.values()):
        debtor = min(left, key=lambda name: (left[name], name))
        creditor = min(left, key=lambda name: (-left[name], name))
        cents = min(-left[debtor], left[creditor])
        left[debtor] += cents
        left[creditor] -= cents
        payments.append((debtor, creditor, cents))
    return payments
