"""
ImmoMetrica Clean-Room Investment & Cashflow Calculation Engine
Extracted and reverse-engineered from ImmoMetrica core JavaScript bundle.
Includes AfA (Absetzung für Abnutzung), Building/Land Split, Gutachten-Restnutzungsdauer,
and German V+V (Vermietung & Verpachtung) Tax Effect calculations.
"""

from typing import Dict, Any, Optional
from app.geo_resolver import resolve_location_and_tax, GRUNDERWERBSTEUER_DE

def calculate_buy_costs(
    price: float,
    country: str = "DE",
    transfer_tax_percent: float = 6.0,
    commission_percent: float = 3.57,
    fixed_commission: float = 0.0,
    notary_percent: float = 2.0
) -> Dict[str, float]:
    """
    Computes ancillary acquisition costs (Kaufnebenkosten):
    - Notary & Land Registry (Notar & Grundbuch): ~2.0%
    - Property Transfer Tax (Grunderwerbsteuer): based on state / country
    - Broker Commission (Maklerprovision): 0% to 3.57% or fixed
    """
    notary_costs = round(price * (notary_percent / 100.0), 2)

    if country == "CH":
        # Swiss average stamp & notary ~0.8%
        transfer_tax = round(price * 0.008, 2)
    elif country == "AT":
        # Austria: 3.5% GrESt + 1.1% Grundbuch + 3.0% Makler + 1.2% Notar
        transfer_tax = round(price * (transfer_tax_percent / 100.0), 2)
    else:
        transfer_tax = round(price * (transfer_tax_percent / 100.0), 2)

    if fixed_commission > 0:
        broker_costs = round(fixed_commission, 2)
    elif commission_percent > 0:
        broker_costs = round(price * (commission_percent / 100.0), 2)
    else:
        broker_costs = 0.0

    total_costs = round(notary_costs + transfer_tax + broker_costs, 2)

    return {
        "notary_costs": notary_costs,
        "transfer_tax": transfer_tax,
        "broker_costs": broker_costs,
        "total_buy_costs": total_costs,
        "total_buy_costs_percent": round((total_costs / price) * 100.0, 2) if price > 0 else 0.0
    }

def calculate_cashflow(
    price: float,
    rent: float,
    equity_value: float = 20.0,
    equity_type: str = "percent", # "percent" or "amount"
    interest_rate: Optional[float] = None, # Zinssatz in % (None = Dr. Klein Tagesaktueller 10J-Benchmark)
    repayment_rate: float = 2.0,    # Tilgungssatz in %
    additional_costs: float = 50.0, # Nicht umlegbare Bewirtschaftungskosten (Hausgeld/Instandhaltung)
    renovation_costs: float = 0.0,  # Sanierungskosten
    buy_costs_from_equity: bool = True,
    country: str = "DE",
    state: Optional[str] = None,
    postal_code: Optional[str] = None,
    city: Optional[str] = None,
    commission_percent: float = 3.57,
    fixed_commission: float = 0.0,
    living_space: float = 0.0,
    market_value: Optional[float] = None,
    # AfA & Tax effect parameters (V+V)
    include_afa: bool = False,
    building_share_percent: float = 80.0,
    depreciation_years: float = 50.0,
    marginal_tax_rate: float = 42.0
) -> Dict[str, Any]:
    """
    Exact implementation of ImmoMetrica's cashflowCalculator component:
    Credit = Price - Equity + [BuyCosts if financed] + RenovationCosts
    Rate = Credit * (Interest% + Repayment%) / 12
    Cashflow = MonthlyRent - MonthlyRate - AdditionalCosts
    Automatically infers federal state and Grunderwerbsteuer from postal_code/city/state.
    Optionally computes German V+V depreciation (AfA) and tax refunds/liability.
    """
    drklein_quote = None
    no_financing_offer = False
    no_offer_reason: Optional[str] = None
    if interest_rate is None or interest_rate <= 0:
        try:
            from app.interest_service import get_property_mortgage_interest_quote
            drklein_quote = get_property_mortgage_interest_quote(
                price=price,
                equity_value=equity_value,
                equity_type=equity_type,
                postal_code=postal_code,
                repayment_rate=repayment_rate,
                renovation_costs=renovation_costs,
                commission_percent=commission_percent,
                buy_costs_from_equity=buy_costs_from_equity,
                city=city,
                state=state,
                fixed_commission=fixed_commission,
            )
            nom_rate = drklein_quote.get("nominal_rate") if drklein_quote else None
            if nom_rate is not None and float(nom_rate) > 0:
                interest_rate = float(nom_rate)
            else:
                interest_rate = None
                no_financing_offer = True
                no_offer_reason = (drklein_quote or {}).get("no_offer_reason") or "Kein Finanzierungsangebot von Dr. Klein verfügbar."
        except Exception:
            interest_rate = None
            no_financing_offer = True
            no_offer_reason = "Kein Finanzierungsangebot von Dr. Klein verfügbar."

    geo_info = resolve_location_and_tax(postal_code=postal_code, city=city, state=state)
    resolved_state = geo_info["state"]
    transfer_tax_rate = geo_info["tax_rate"]

    buy_costs_data = calculate_buy_costs(
        price=price,
        country=country,
        transfer_tax_percent=transfer_tax_rate,
        commission_percent=commission_percent,
        fixed_commission=fixed_commission
    )
    total_buy_costs = buy_costs_data["total_buy_costs"]

    if equity_type == "percent":
        equity_amount = round((equity_value / 100.0) * price, 2)
    else:
        equity_amount = round(equity_value, 2)

    # Loan principal calculation
    loan_amount = price - equity_amount
    if not buy_costs_from_equity:
        loan_amount += total_buy_costs
    if renovation_costs > 0:
        loan_amount += renovation_costs
    loan_amount = max(0.0, round(loan_amount, 2))

    # Total investment amount
    total_investment = price + total_buy_costs + renovation_costs
    actual_equity_invested = equity_amount + (total_buy_costs if buy_costs_from_equity else 0.0)

    # Monthly bank rate & cashflow (only computable when a financing interest rate exists)
    if interest_rate is not None:
        annual_rate_percent = interest_rate + repayment_rate
        monthly_rate: Optional[float] = round(loan_amount * (annual_rate_percent / 100.0) / 12.0, 2)
        monthly_cashflow: Optional[float] = round(rent - monthly_rate - additional_costs, 2)
        annual_cashflow: Optional[float] = round(monthly_cashflow * 12.0, 2)
        cash_on_cash: Optional[float] = round((annual_cashflow / actual_equity_invested) * 100.0, 2) if actual_equity_invested > 0 else 0.0
    else:
        monthly_rate = None
        monthly_cashflow = None
        annual_cashflow = None
        cash_on_cash = None

    # Gross Rental Yield (Bruttomietrendite)
    gross_yield = round(((rent * 12.0) / price) * 100.0, 2) if price > 0 else 0.0

    # Net Rental Yield (Nettomietrendite)
    net_rent_annual = max(0.0, (rent - additional_costs) * 12.0)
    net_yield = round((net_rent_annual / total_investment) * 100.0, 2) if total_investment > 0 else 0.0

    # Purchase Price Multiple (Faktor / Vervielfältiger)
    multiplier = round(price / (rent * 12.0), 1) if rent > 0 else 0.0

    # Market Deviation (Abweichung zum Marktwert)
    market_deviation_pct = 0.0
    if market_value and market_value > 0:
        market_deviation_pct = round(((price - market_value) / market_value) * 100.0, 1)

    # AfA & German Real Estate Tax Calculations (Vermietung & Verpachtung - V+V)
    depreciation_years = float(depreciation_years) if depreciation_years and float(depreciation_years) > 0 else 50.0
    afa_rate_percent = round((100.0 / depreciation_years), 2)
    building_share_clean = max(0.0, min(100.0, float(building_share_percent)))
    land_share_clean = round(100.0 - building_share_clean, 2)

    # Depreciable base = building portion of acquisition cost (Kaufpreis + Nebenkosten) + 100% Sanierung
    depreciable_base = round((price + total_buy_costs) * (building_share_clean / 100.0) + renovation_costs, 2)
    land_value = round((price + total_buy_costs) * (land_share_clean / 100.0), 2)

    annual_afa = round(depreciable_base * (afa_rate_percent / 100.0), 2)
    monthly_afa = round(annual_afa / 12.0, 2)

    # Annual additional operating costs (non-allocatable)
    annual_additional_costs = round(additional_costs * 12.0, 2)

    # Annual gross rental revenue
    annual_gross_rent = round(rent * 12.0, 2)

    marginal_tax_rate_clean = max(0.0, min(60.0, float(marginal_tax_rate)))
    if interest_rate is not None and monthly_cashflow is not None:
        annual_interest: Optional[float] = round(loan_amount * (interest_rate / 100.0), 2)
        monthly_interest: Optional[float] = round(annual_interest / 12.0, 2)
        annual_tax_deductions: Optional[float] = round(annual_interest + annual_additional_costs + annual_afa, 2)
        taxable_income_vv: Optional[float] = round(annual_gross_rent - annual_tax_deductions, 2)
        annual_tax_effect: Optional[float] = round(-taxable_income_vv * (marginal_tax_rate_clean / 100.0), 2)
        monthly_tax_effect: Optional[float] = round(annual_tax_effect / 12.0, 2)
        monthly_cashflow_after_tax: Optional[float] = round(monthly_cashflow + (monthly_tax_effect if include_afa else 0.0), 2)
        annual_cashflow_after_tax: Optional[float] = round(monthly_cashflow_after_tax * 12.0, 2)
    else:
        annual_interest = None
        monthly_interest = None
        annual_tax_deductions = None
        taxable_income_vv = None
        annual_tax_effect = None
        monthly_tax_effect = None
        monthly_cashflow_after_tax = None
        annual_cashflow_after_tax = None

    try:
        from app.interest_service import generate_drklein_calculator_url
        drklein_calculator_url = generate_drklein_calculator_url(
            price=price,
            equity=equity_amount,
            loan_amount=loan_amount,
            postal_code=geo_info.get("postal_code") or postal_code,
            repayment_rate=repayment_rate,
            buy_costs_from_equity=buy_costs_from_equity,
            renovation_costs=renovation_costs,
            commission_percent=commission_percent
        )
    except Exception:
        drklein_calculator_url = f"https://www.drklein.de/bauzinsen-rechner.html?kaufpreis={int(round(price))}#construction-interest-calculator"

    if no_financing_offer:
        bank_name = (drklein_quote or {}).get("bank_name") or "Kein Finanzierungsangebot"
        is_live_quote = False
    else:
        bank_name = drklein_quote.get("bank_name", "Dr. Klein Partnerbank") if drklein_quote else "Individueller Zinssatz"
        is_live_quote = drklein_quote.get("is_live_quote", False) if drklein_quote else False

    return {
        "price": price,
        "rent": rent,
        "living_space": living_space,
        "rent_per_sqm": round(rent / living_space, 2) if living_space > 0 else 0.0,
        "price_per_sqm": round(price / living_space, 2) if living_space > 0 else 0.0,
        "equity_amount": equity_amount,
        "equity_type": equity_type,
        "equity_value": equity_value,
        "actual_equity_invested": actual_equity_invested,
        "total_buy_costs": total_buy_costs,
        "buy_costs_details": buy_costs_data,
        "renovation_costs": round(renovation_costs, 2),
        "total_investment": round(total_investment, 2),
        "loan_amount": loan_amount,
        "interest_rate": interest_rate,
        "repayment_rate": repayment_rate,
        "monthly_rate": monthly_rate,
        "additional_costs": additional_costs,
        "monthly_cashflow": monthly_cashflow,
        "annual_cashflow": annual_cashflow,
        "cashflow_tone": "cashflow-neutral" if monthly_cashflow is None else ("cashflow-positive" if monthly_cashflow >= 0 else "cashflow-negative"),
        "gross_yield": gross_yield,
        "net_yield": net_yield,
        "cash_on_cash": cash_on_cash,
        "multiplier": multiplier,
        "state": resolved_state,
        "transfer_tax_rate": transfer_tax_rate,
        "postal_code": geo_info["postal_code"],
        "city": geo_info["city"],
        "market_value": market_value,
        "market_deviation_percent": market_deviation_pct,
        "is_undervalued": market_deviation_pct < -5.0,
        # AfA & Tax details
        "include_afa": include_afa,
        "building_share_percent": building_share_clean,
        "land_share_percent": land_share_clean,
        "depreciation_years": depreciation_years,
        "afa_rate_percent": afa_rate_percent,
        "marginal_tax_rate": marginal_tax_rate_clean,
        "depreciable_base": depreciable_base,
        "land_value": land_value,
        "annual_afa": annual_afa,
        "monthly_afa": monthly_afa,
        "annual_interest": annual_interest,
        "monthly_interest": monthly_interest,
        "annual_tax_deductions": annual_tax_deductions,
        "taxable_income_vv": taxable_income_vv,
        "annual_tax_effect": annual_tax_effect,
        "monthly_tax_effect": monthly_tax_effect,
        "monthly_cashflow_after_tax": monthly_cashflow_after_tax,
        "annual_cashflow_after_tax": annual_cashflow_after_tax,
        "drklein_calculator_url": drklein_calculator_url,
        "mortgage_bank_name": bank_name,
        "is_drklein_live_quote": is_live_quote,
        "no_financing_offer": no_financing_offer,
        "no_offer_reason": no_offer_reason,
        "rates_by_term": drklein_quote.get("rates_by_term", []) if drklein_quote else []
    }


def calculate_zvg_max_bid(
    verkehrswert: float,
    monthly_rent: float = 0.0,
    capex_costs: float = 0.0,
    market_value: Optional[float] = None,
    assumed_rights_value: float = 0.0,
    target_yield_percent: float = 7.5,
    zvg_risk_discount_percent: Optional[float] = None,
    no_interior_inspection: bool = True,
    is_liquidation: bool = False,
    bodenwert: float = 0.0,
    state: Optional[str] = None,
    postal_code: Optional[str] = None,
    city: Optional[str] = None,
    interest_rate: float = 3.8,
    repayment_rate: float = 2.0,
    additional_costs_monthly: float = 0.0,
    equity_percent: float = 20.0,
    buy_costs_from_equity: bool = True,
    custom_bid: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Calculate procedural ZVG thresholds (50%, 70%, 10% security) and economic
    maximum bare-bid limits ('Lohnt sich bis max. X EUR') combining target yield,
    break-even cashflow, and market-value/liquidation safety caps.
    """
    vw = max(0.0, float(verkehrswert or 0.0))
    rent_m = max(0.0, float(monthly_rent or 0.0))
    annual_rent = rent_m * 12.0
    capex = max(0.0, float(capex_costs or 0.0))
    rights = max(0.0, float(assumed_rights_value or 0.0))
    target_y = max(2.0, min(25.0, float(target_yield_percent or 7.5)))
    risk_pct = float(zvg_risk_discount_percent) if zvg_risk_discount_percent is not None else (15.0 if no_interior_inspection else 10.0)
    risk_pct = max(0.0, min(50.0, risk_pct))
    eq_pct = max(0.0, min(100.0, float(equity_percent or 20.0)))
    i_rate = max(0.5, float(interest_rate or 3.8))
    r_rate = max(0.0, float(repayment_rate or 2.0))

    geo = resolve_location_and_tax(postal_code=postal_code, city=city, state=state)
    transfer_tax_pct = float(geo.get("tax_rate") or 6.5)
    court_fee_pct = 0.7
    interim_interest_pct = 0.7
    ancillary_pct = round(transfer_tax_pct + court_fee_pct + interim_interest_pct, 2)
    nk_factor = 1.0 + ancillary_pct / 100.0

    # Conservative non-recoverable operating costs if omitted
    eff_add_costs = max(0.0, float(additional_costs_monthly or 0.0))
    if eff_add_costs <= 0.0 and rent_m > 0:
        eff_add_costs = round(rent_m * 0.15, 2)

    limit_50 = round(vw * 0.50, 2)
    limit_70 = round(vw * 0.70, 2)
    bidder_security = round(vw * 0.10, 2)

    # 1. Yield-based max bare bid
    if annual_rent > 0:
        budget_all_in = annual_rent / (target_y / 100.0)
        max_bid_yield = max(0.0, round((budget_all_in - capex - rights) / nk_factor, -2))
    else:
        max_bid_yield = None

    # 2. Break-even cashflow max bare bid (monthly_rent - eff_add_costs - monthly_debt >= 0)
    annual_debt_rate = (i_rate + r_rate) / 100.0
    if rent_m > 0 and annual_debt_rate > 0:
        net_op_annual = max(0.0, (rent_m - eff_add_costs) * 12.0)
        max_loan = net_op_annual / annual_debt_rate
        bid_loan_coeff = (1.0 - eq_pct / 100.0) + (0.0 if buy_costs_from_equity else (ancillary_pct / 100.0))
        if bid_loan_coeff > 0.01:
            max_bid_cashflow_zero = max(0.0, round((max_loan - capex - rights) / bid_loan_coeff, -2))
        else:
            max_bid_cashflow_zero = None
    else:
        max_bid_cashflow_zero = None

    # 3. Substance / Market-value max bare bid
    if is_liquidation:
        liq_base = float(bodenwert or vw)
        max_bid_substance = max(0.0, round(((liq_base - capex) * (1.0 - risk_pct / 100.0) - rights) / nk_factor, -2))
    else:
        eff_mv = max(float(market_value or 0.0), vw)
        max_bid_substance = max(0.0, round(((eff_mv * (1.0 - risk_pct / 100.0)) - rights) / nk_factor, -2))

    # Recommended max bid = strictest of yield target & substance cap (or substance if no rent / liquidation)
    if is_liquidation or max_bid_yield is None:
        max_bid_rec = max_bid_substance
    else:
        max_bid_rec = min(max_bid_yield, max_bid_substance)

    max_bid_pct_of_vw = round((max_bid_rec / vw) * 100.0, 1) if vw > 0 else 0.0
    if vw <= 0:
        verdict_zone = "UNKNOWN"
        verdict_hint = "Kein Verkehrswert hinterlegt."
    elif max_bid_rec < limit_50:
        verdict_zone = "SECOND_AUCTION_ONLY"
        verdict_hint = "Unterhalb 50-%-Grenze: Wirtschaftlich erst im 2. Termin (nach Wegfall der 5/10- & 7/10-Grenzen) oder mit geringeren Sanierungskosten sinnvoll."
    elif max_bid_rec < limit_70:
        verdict_zone = "CORRIDOR_50_70"
        verdict_hint = "Zwischen 50 % und 70 % des Verkehrswerts: Zuschlagschance im 1. Termin nur, wenn Gläubiger nicht nach § 74a ZVG widerspricht (sonst 2. Termin)."
    else:
        verdict_zone = "FIRST_AUCTION_VIABLE"
        verdict_hint = "Über 70 % des Verkehrswerts: Im 1. Versteigerungstermin ohne Gläubiger-Versagungsschutz direkt zuschlagsfähig."

    def _eval_bid(label: str, bid: float) -> Dict[str, Any]:
        b = max(0.0, round(float(bid or 0.0), 2))
        anc = round(b * (ancillary_pct / 100.0), 2)
        all_in = round(b + anc + capex + rights, 2)
        eq_for_bid = round(b * (eq_pct / 100.0), 2)
        cash_needed = round(max(bidder_security, eq_for_bid + (anc if buy_costs_from_equity else 0.0)), 2)
        loan = max(0.0, round(all_in - eq_for_bid - (anc if buy_costs_from_equity else 0.0), 2))
        m_rate = round(loan * annual_debt_rate / 12.0, 2)
        m_cf = round(rent_m - m_rate - eff_add_costs, 2) if rent_m > 0 else None
        g_yield = round((annual_rent / b) * 100.0, 2) if (b > 0 and annual_rent > 0) else 0.0
        a_yield = round((annual_rent / all_in) * 100.0, 2) if (all_in > 0 and annual_rent > 0) else 0.0
        return {
            "label": label,
            "bid": b,
            "pct_of_vw": round((b / vw) * 100.0, 1) if vw > 0 else 0.0,
            "ancillary_costs": anc,
            "capex_costs": round(capex, 2),
            "rights_value": round(rights, 2),
            "all_in_investment": all_in,
            "equity_required": cash_needed,
            "loan_amount": loan,
            "monthly_rate": m_rate,
            "monthly_cashflow": m_cf,
            "gross_yield": g_yield,
            "all_in_yield": a_yield,
            "above_50": b >= limit_50,
            "above_70": b >= limit_70,
        }

    scenarios = []
    if vw > 0:
        for lbl, val in (
            ("50-%-Mindestgebot", limit_50),
            ("60 % Verkehrswert", round(vw * 0.60, 2)),
            ("70-%-Grenze", limit_70),
            ("Empf. Maximalgebot", max_bid_rec),
            ("85 % Verkehrswert", round(vw * 0.85, 2)),
            ("100 % Verkehrswert", vw),
        ):
            scenarios.append(_eval_bid(lbl, val))

    evaluated_bid = _eval_bid("Dein Test-Gebot", custom_bid if custom_bid is not None else max_bid_rec)

    return {
        "verkehrswert": vw,
        "limit_50": limit_50,
        "limit_70": limit_70,
        "bidder_security": bidder_security,
        "state": geo.get("state") or state or "Nordrhein-Westfalen",
        "transfer_tax_percent": transfer_tax_pct,
        "court_fee_percent": court_fee_pct,
        "interim_interest_percent": interim_interest_pct,
        "ancillary_percent": ancillary_pct,
        "commission_percent": 0.0,
        "monthly_rent_used": round(rent_m, 2),
        "additional_costs_monthly": eff_add_costs,
        "capex_used": round(capex, 2),
        "assumed_rights_value": round(rights, 2),
        "target_yield_percent": target_y,
        "zvg_risk_discount_percent": risk_pct,
        "is_liquidation": bool(is_liquidation),
        "max_bid_yield": max_bid_yield,
        "max_bid_cashflow_zero": max_bid_cashflow_zero,
        "max_bid_substance": max_bid_substance,
        "max_bid_recommended": max_bid_rec,
        "max_bid_pct_of_vw": max_bid_pct_of_vw,
        "verdict_zone": verdict_zone,
        "verdict_hint": verdict_hint,
        "evaluated_bid": evaluated_bid,
        "scenarios": scenarios,
    }
