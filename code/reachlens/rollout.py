"""Compare mutually exclusive signed rollout options using their planned counts."""

from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
import re

from .models import MarketingRequest, number
from .policies import MONEY


@dataclass(frozen=True)
class Leg:
    region: str
    scope_id: str
    ad_id: str
    price: Decimal
    orders: int
    installs: int
    uninstalls: int

    @property
    def key(self):
        return self.scope_id, self.ad_id

    def allocation(self) -> dict:
        return {"ad_variant_id": self.ad_id, "scope": {"scope_id": self.scope_id},
                "allocation_usd": number(self.price)}


@dataclass(frozen=True)
class Option:
    name: str
    legs: tuple[Leg, ...]
    market_cap: Decimal | None

    @property
    def price(self) -> Decimal:
        return sum(leg.price for leg in self.legs)

    @property
    def orders(self) -> int:
        return sum(leg.orders for leg in self.legs)

    def summary(self, request: MarketingRequest, evidence: dict, allowed: set | None = None) -> dict:
        limits = {(r["scope_id"], r["ad_id"]): r for r in evidence["limits"]}
        scopes = {s["scope_id"]: s for s in evidence["scopes"]}
        sources = [request.case_id]
        blockers = []
        if self.price > request.budget_usd:
            blockers.append("over_budget")
        markets = []
        for leg in self.legs:
            if allowed is not None and leg.key not in allowed:
                blockers.append(f"{leg.region}: placement_not_cleared")
            limit = limits.get(leg.key)
            sources.extend(leg.key)
            scope = scopes[leg.scope_id]
            if scope["eligible"] != 1:
                blockers.append(f"{leg.region}: scope_ineligible")
            cap = scope["max_spend_usd"]
            if cap is not None and leg.price > Decimal(str(cap)):
                blockers.append(f"{leg.region}: scope_cap")
            if limit:
                sources.append(limit["limit_id"])
                if limit["max_spend_usd"] is not None and leg.price > Decimal(str(limit["max_spend_usd"])):
                    blockers.append(f"{leg.region}: ad_cap")
                if limit["remaining_capacity"] is not None and leg.orders > limit["remaining_capacity"]:
                    blockers.append(f"{leg.region}: capacity")
            rate = Fraction(leg.uninstalls * 100, leg.installs)
            if self.market_cap is not None and rate > self.market_cap:
                blockers.append(f"{leg.region}: market_uninstall_cap")
            markets.append({**leg.allocation(), "region": leg.region, "status": "projected",
                            "projected_qualifying_outcomes": leg.orders, "installs": leg.installs,
                            "uninstalls": leg.uninstalls, "uninstall_rate_pct": number(rate, 6)})
        installs = sum(x.installs for x in self.legs)
        uninstalls = sum(x.uninstalls for x in self.legs)
        combined = Fraction(uninstalls * 100, installs)
        if combined > request.secondary_limit_pct:
            blockers.append("combined_uninstall_limit")
        return {"option": self.name, "status": "projected", "spend_usd": number(self.price),
                "projected_qualifying_outcomes": self.orders, "markets": markets,
                "market_limit_pct": number(self.market_cap), "source_ids": sources,
                "secondary": {"name": request.secondary_metric, "status": "projected",
                              "value": number(combined, 6), "unit": "percent",
                              "numerator": uninstalls, "denominator": installs,
                              "operator": "<=", "limit": number(request.secondary_limit_pct),
                              "meets_limit": combined <= request.secondary_limit_pct},
                "blockers": blockers}


def rollout_options(request: MarketingRequest, evidence: dict) -> list[Option]:
    """Parse two individual buys and their overlapping bundle, bound to distinct markets."""
    text = request.question
    approval = re.search(r"Apply the (\d+(?:\.\d+)?)% secondary limit to the rollout", text, re.I)
    cap = re.search(r"(\d+(?:\.\d+)?)% uninstall cap in every funded market", text, re.I)
    if (request.objective != "max_confirmed_outcomes" or request.secondary_operator != "<="
            or request.secondary_metric != "seven_day_uninstall_rate" or not approval
            or Decimal(approval[1]) != request.secondary_limit_pct
            or "bundle overlaps both standalone buys" not in text.lower()
            or (not cap and "account-wide" not in text.lower())):
        return []
    market_cap = Decimal(cap[1]) if cap else None
    standalone = re.findall(
        r"spend \$" + MONEY + r" on (ad_\w+) in (.+?) for (\d+) qualifying orders from "
        r"(\d+) installs with (\d+) expected uninstalls?\.", text, re.I)
    bundle = re.search(
        r"bundle: spend \$" + MONEY + r" on (.+?) (ad_\w+) for (\d+) qualifying orders and \$"
        + MONEY + r" on (.+?) (ad_\w+) for (\d+)\. The bundle projects (\d+) uninstalls? from "
        r"(\d+) (.+?) installs and (\d+) from (\d+) (.+?) installs\.", text, re.I)
    if len(standalone) != 2 or not bundle:
        return []
    clients = {a["ad_id"] for a in evidence["ads"] if a["ad_source"] == "campaign"
               and a["campaign_id"] == request.campaign_id}
    delivered = {(d["scope_id"], d["ad_id"]) for d in evidence["deliveries"]}
    singles, pair = [], []
    for price, ad, region, count, installs, losses in standalone:
        scopes = [s["scope_id"] for s in evidence["scopes"] if s["region"] == region
                  and s["case_id"] == request.case_id
                  and (s["scope_id"], ad) in delivered]
        if ad not in clients or len(scopes) != 1:
            return []
        singles.append(Leg(region, scopes[0], ad, Decimal(price), int(count), int(installs), int(losses)))
    if len({leg.region for leg in singles}) != 2:
        return []
    by_region = {leg.region: leg for leg in singles}
    audits = {bundle[i+2]: (int(bundle[i+1]), int(bundle[i])) for i in (9, 12)}
    if set(audits) != set(by_region) or {bundle[2], bundle[6]} != set(by_region):
        return []
    for i in (1, 5):
        region, ad = bundle[i+1], bundle[i+2]
        base = by_region[region]
        if ad != base.ad_id:
            return []
        pair.append(Leg(region, base.scope_id, ad, Decimal(bundle[i]), int(bundle[i+3]), *audits[region]))
    if any(x.price <= 0 or x.installs <= 0 or max(x.uninstalls, x.orders) > x.installs
           for x in singles + pair):
        return []
    # No mixed bundle/standalone combination and no repeated or prorated option.
    return [Option(leg.region, (leg,), market_cap) for leg in singles] + [
        Option("both_standalones", tuple(singles), market_cap), Option("bundle", tuple(pair), market_cap)]
