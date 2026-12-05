"""
Barnes Bros. Gross Sheet: Lightspeed 3PA test pull.

What this does (test stage only):
  - Reads the 3PA login from Azure Key Vault (through app settings that
    reference the vault; the values never appear in this code).
  - Asks Lightspeed for deals in one month.
  - Keeps only deals whose Stage Name is "DELIVERY - PAPERWORK COMPLETE".
  - Returns the Gross Sheet fields as JSON.

What this does NOT do yet:
  - It does not write to the database or the Gross Sheet.
  - It does not run on a schedule. It only runs when called by hand.

Manual run:
  GET /api/test_pull?month=2026-11
"""

import json
import logging
import os
import re
from datetime import date

import azure.functions as func
import requests

app = func.FunctionApp(http_auth_level=func.AuthLevel.FUNCTION)

BASE_URL = os.environ.get(
    "LS_BASE_URL", "https://int.lightspeeddataservices.com/lsapi"
)
TARGET_STAGE = "DELIVERY - PAPERWORK COMPLETE"
PAGE_SIZE = 500  # Lightspeed asks for 500 records or fewer per request
TIMEOUT_SECONDS = 120


def _norm(text):
    """Compare stage names ignoring spaces, dashes and capitalization."""
    return re.sub(r"[^A-Z0-9]", "", (text or "").upper())


TARGET_STAGE_NORM = _norm(TARGET_STAGE)


def _get(record, *names):
    """Case-insensitive field lookup; returns the first name that exists."""
    if not isinstance(record, dict):
        return None
    lower = {k.lower(): v for k, v in record.items()}
    for name in names:
        if name.lower() in lower:
            return lower[name.lower()]
    return None


def _login():
    user = os.environ.get("LS_USERNAME")
    password = os.environ.get("LS_PASSWORD")
    cmf = os.environ.get("LS_CMF")
    if not (user and password and cmf):
        raise RuntimeError(
            "Lightspeed login settings are missing. Check the Key Vault "
            "references in the Function App's environment variables."
        )
    return user, password, cmf


def _fetch_all(endpoint, odata_filter=None):
    """Pull every page of an endpoint, 500 records at a time."""
    user, password, cmf = _login()
    url = f"{BASE_URL}/{endpoint}/{cmf}"
    records = []
    skip = 0
    while True:
        params = {"$top": PAGE_SIZE, "$skip": skip}
        if odata_filter:
            params["$filter"] = odata_filter
        resp = requests.get(
            url,
            params=params,
            auth=(user, password),
            headers={"Accept": "application/json"},
            timeout=TIMEOUT_SECONDS,
        )
        if resp.status_code != 200:
            raise RuntimeError(
                f"{endpoint} returned HTTP {resp.status_code}: {resp.text[:300]}"
            )
        page = resp.json()
        if not isinstance(page, list):
            page = [page] if page else []
        records.extend(page)
        if len(page) < PAGE_SIZE:
            break
        skip += PAGE_SIZE
    return records


def _month_bounds(month_text):
    year, month = (int(x) for x in month_text.split("-"))
    start = date(year, month, 1)
    end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    return start, end


def _in_month(value, start, end):
    if not value:
        return False
    try:
        d = date.fromisoformat(str(value)[:10])
    except ValueError:
        return False
    return start <= d < end


def _extra_lines(unit, deal):
    lines = _get(unit, "DealExtraLines") or _get(deal, "DealExtraLines", "Deal Extra Lines") or []
    out = []
    for line in lines if isinstance(lines, list) else []:
        out.append(
            {
                "name": _get(line, "LineName"),
                "type": _get(line, "mappingtype"),
                "front_or_back": _get(line, "LineType"),
                "amount": _get(line, "Amount"),
            }
        )
    return out


def _gross_sheet_rows(deal, source):
    """One row per unit on the deal, Gross Sheet fields only."""
    units = _get(deal, "Units") or [{}]
    rows = []
    for unit in units:
        rows.append(
            {
                "source": source,
                "deal_no": _get(deal, "DealNo"),
                "stage": _get(deal, "stagename"),
                "dates": {
                    "originating": _get(deal, "OriginatingDate"),
                    "contract": _get(deal, "ContractDate"),
                    "delivery": _get(deal, "DeliveryDate"),
                    "finance": _get(deal, "FinanceDate"),
                },
                "cust_id": _get(deal, "CustID", "custid"),
                "buyer_name": _get(deal, "CustomerName", "BuyerName", "custname", "name"),
                "new_used": _get(unit, "Newused"),
                "year": _get(unit, "Year"),
                "make": _get(unit, "Make", "manufacturer"),
                "model": _get(unit, "Model"),
                "vin": _get(unit, "VIN"),
                "stock_no": _get(unit, "stocknumber"),
                "unit_type": _get(unit, "unittype"),
                "unit_category": _get(unit, "majorunitsalescategory"),
                "unit_class": _get(unit, "Class"),
                "sales_type": _get(unit, "SalesType"),
                "salesperson": _get(deal, "SalesmanName"),
                "salesperson_2": _get(deal, "Salesman2name"),
                "split_1": _get(deal, "Salesman1split"),
                "split_2": _get(deal, "Salesman2split"),
                "front_end_margin": _get(deal, "femargin"),
                "cash_price": _get(deal, "totalcashprice"),
                "prev_deposits": _get(deal, "totalprevpymt"),
                "balance_to_finance": _get(deal, "balancetofinance"),
                "amount_financed": _get(deal, "AmtFinanced"),
                "lienholder": _get(deal, "lienholder"),
                "license_fees": _get(unit, "Licfees"),
                "sales_tax_deal": _get(deal, "Salestaxtotal"),
                "vehicle_tax_deal": _get(deal, "Vehicletaxtotal"),
                "total_tax_unit": _get(unit, "Totaltax"),
                "mfr_rebate": _get(unit, "ManufToDealerRebateAmt"),
                "extra_lines": _extra_lines(unit, deal),
            }
        )
    return rows


@app.route(route="test_pull", methods=["GET"])
def test_pull(req: func.HttpRequest) -> func.HttpResponse:
    month = req.params.get("month", "2026-11")
    try:
        start, end = _month_bounds(month)
    except Exception:
        return func.HttpResponse("month must look like 2026-11", status_code=400)

    try:
        # Open deals: Lightspeed says to read these as a full snapshot.
        open_deals = _fetch_all("OpenDealDetail")

        # Finalized deals for the month (by finance date or originating date).
        s, e = start.isoformat(), end.isoformat()
        flt = (
            f"(FinanceDate ge datetime'{s}T00:00:00' and FinanceDate lt datetime'{e}T00:00:00')"
            f" or (OriginatingDate ge datetime'{s}T00:00:00' and OriginatingDate lt datetime'{e}T00:00:00')"
        )
        final_deals = _fetch_all("DealDetail", flt)
    except Exception as exc:  # report the problem, never the login
        logging.exception("Lightspeed pull failed")
        return func.HttpResponse(
            json.dumps({"ok": False, "error": str(exc)}),
            status_code=502,
            mimetype="application/json",
        )

    stage_counts = {}
    rows = []
    for source, deals in (("OpenDealDetail", open_deals), ("DealDetail", final_deals)):
        for deal in deals:
            stage = _get(deal, "stagename") or "(blank)"
            dated_in_month = any(
                _in_month(_get(deal, f), start, end)
                for f in ("OriginatingDate", "ContractDate", "DeliveryDate", "FinanceDate")
            )
            if dated_in_month:
                key = f"{source}: {stage}"
                stage_counts[key] = stage_counts.get(key, 0) + 1
            if dated_in_month and _norm(stage) == TARGET_STAGE_NORM:
                rows.extend(_gross_sheet_rows(deal, source))

    # Field names only (no values) so we can see what Lightspeed actually sends,
    # for example whether a buyer name field exists.
    sample = (open_deals or final_deals or [{}])[0]
    sample_unit = (_get(sample, "Units") or [{}])[0]
    result = {
        "ok": True,
        "month": month,
        "records_received": {
            "OpenDealDetail": len(open_deals),
            "DealDetail": len(final_deals),
        },
        "stage_counts_in_month": stage_counts,
        "paperwork_complete_rows": len(rows),
        "deal_field_names": sorted(sample.keys()) if isinstance(sample, dict) else [],
        "unit_field_names": sorted(sample_unit.keys()) if isinstance(sample_unit, dict) else [],
        "rows": rows,
    }
    return func.HttpResponse(
        json.dumps(result, default=str, indent=1),
        mimetype="application/json",
    )
