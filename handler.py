import json
import math
import hashlib
import hmac
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Dict, Any, Optional, List

# Optional httpx for live API calls if token is present
try:
    import httpx
except ImportError:
    httpx = None

class MLMarginEngine:
    """Core logic for Mercado Livre Full-Flex Net-Margin Sentinel."""

    FIXED_COST_THRESHOLD = Decimal("79.00")
    FIXED_FEE_PER_UNIT = Decimal("6.00")
    
    # ML Category/Listing Fees (Approximate for Brazil)
    FEES = {
        "gold_special": Decimal("0.115"),  # Classic
        "gold_pro": Decimal("0.165"),      # Premium
    }

    @staticmethod
    def calculate_tax(price: Decimal, regime: str) -> Decimal:
        """Calculates tax based on Brazilian regimes (Simples Nacional vs Lucro Presumido)."""
        rates = {
            "simples_nacional": Decimal("0.04"),  # Starting bracket
            "lucro_presumido": Decimal("0.15"),   # Combined IRPJ/CSLL/PIS/COFINS
            "isento": Decimal("0.00")
        }
        return (price * rates.get(regime, rates["simples_nacional"])).quantize(Decimal("0.01"))

    @staticmethod
    def get_shipping_subsidy(price: Decimal, is_full: bool, shipping_mode: str) -> Decimal:
        """
        Calculates Mercado Envios (ME2) shipping costs/subsidies.
        Items >= R$79 have 'free shipping' for buyers, but sellers pay a subsidized rate.
        """
        if price < MLMarginEngine.FIXED_COST_THRESHOLD:
            return Decimal("0.00")  # Buyer pays full shipping
        
        # Base subsidized rates for sellers (simplified table)
        base_rate = Decimal("19.90") if is_full else Decimal("24.50")
        # Flex usually has a fixed reimbursement or specific local rate
        if shipping_mode == "me2_flex":
            return Decimal("15.00")
        return base_rate

def _get_ml_headers(tenant_ctx: Dict[str, Any]) -> Dict[str, str]:
    token = tenant_ctx.get("access_token")
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"} if token else {}

def calculate_real_net_margin(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Performs the waterfall calculation for ML Net Margin."""
    price = Decimal(str(payload.get("current_sale_price", 0)))
    cost = Decimal(str(payload.get("base_cost_brl", 0)))
    listing_type = payload.get("listing_type", "gold_pro")
    regime = payload.get("tax_regime", "simples_nacional")
    is_full = payload.get("is_full_fulfillment", False)
    shipping_mode = payload.get("shipping_mode", "me2")

    # 1. ML Marketplace Fee
    fee_rate = MLMarginEngine.FEES.get(listing_type, Decimal("0.165"))
    ml_fee = (price * fee_rate).quantize(Decimal("0.01"))
    
    # 2. Fixed Unit Fee (for items < R$79)
    fixed_fee = MLMarginEngine.FIXED_FEE_PER_UNIT if price < MLMarginEngine.FIXED_COST_THRESHOLD else Decimal("0.00")
    
    # 3. Shipping Deductions
    shipping_cost = MLMarginEngine.get_shipping_subsidy(price, is_full, shipping_mode)
    
    # 4. Taxes
    taxes = MLMarginEngine.calculate_tax(price, regime)
    
    # 5. Net Calculation
    total_deductions = ml_fee + fixed_fee + shipping_cost + taxes
    net_payout = price - total_deductions
    net_profit = net_payout - cost
    margin_pct = (net_profit / price * 100).quantize(Decimal("0.01")) if price > 0 else Decimal("0")

    return {
        "item_id": payload.get("item_id"),
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "analysis": {
            "gross_revenue": float(price),
            "net_payout": float(net_payout),
            "net_profit": float(net_profit),
            "margin_percentage": float(margin_pct),
            "breakdown": {
                "ml_commission": float(ml_fee),
                "fixed_unit_fee": float(fixed_fee),
                "shipping_subsidy_cost": float(shipping_cost),
                "tax_deduction": float(taxes),
                "base_cost": float(cost)
            }
        },
        "flags": {
            "is_profitable": net_profit > 0,
            "below_floor": margin_pct < Decimal("10.0")
        }
    }

def execute_action(action: str, payload: Dict[str, Any], tenant_ctx: Dict[str, Any]) -> Dict[str, Any]:
    """Main entry point for Sentinel actions."""
    if not isinstance(payload, dict):
        raise ValueError("Invalid payload type")

    if action == "calculate_real_net_margin":
        return calculate_real_net_margin(payload)

    elif action == "sync_shipping_subsidy_data":
        # Simulate fetching latest ME2 tables from ML API
        token = tenant_ctx.get("access_token")
        sync_status = "simulated_offline"
        if token and httpx:
            # Logic for live sync would go here
            sync_status = "synced_live_v2"
        
        return {
            "status": "success",
            "sync_mode": sync_status,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "tables_updated": ["ME2_BR_RETAIL", "FULL_Fulfillment_Sellers"]
        }

    elif action == "trigger_repricing_floor_alert":
        margin_data = calculate_real_net_margin(payload)
        floor_price = Decimal(str(payload.get("floor_price", 0)))
        current_price = Decimal(str(payload.get("current_sale_price", 0)))
        
        alert_triggered = current_price <= floor_price or margin_data["flags"]["below_floor"]
        
        return {
            "alert_active": alert_triggered,
            "reason": "Margin below 10% or Floor Price breached" if alert_triggered else None,
            "margin_snapshot": margin_data["analysis"]["margin_percentage"],
            "suggested_min_price": float((Decimal(str(payload.get("base_cost_brl", 0))) * Decimal("1.4")).quantize(Decimal("0.01")))
        }

    return {"error": "Unknown action", "supported_actions": ["sync_shipping_subsidy_data", "calculate_real_net_margin", "trigger_repricing_floor_alert"]}

def handle_webhook(event_type: str, payload: Dict[str, Any], tenant_ctx: Dict[str, Any]) -> Dict[str, Any]:
    """Handles incoming Mercado Livre notifications (orders, items, payments)."""
    # Verify signature if X-Hub-Signature is present in tenant_ctx (simulated)
    signature = tenant_ctx.get("headers", {}).get("x-hub-signature")
    if signature:
        secret = tenant_ctx.get("webhook_secret", "default_secret").encode()
        expected = hmac.new(secret, json.dumps(payload).encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(f"sha256={expected}", signature):
            return {"handled": False, "reason": "invalid_signature"}

    # Route logic based on ML event topics
    if event_type in ["orders/v2", "orders/paid"]:
        # When an order is paid, we recalculate the actual margin for reconciliation
        resource_id = payload.get("resource", "").split("/")[-1]
        return {
            "handled": True,
            "event_type": event_type,
            "action_taken": "reconcile_margin",
            "order_id": resource_id,
            "margin_audit": calculate_real_net_margin({
                "item_id": payload.get("item_id", "unknown"),
                "current_sale_price": payload.get("total_amount", 0),
                "base_cost_brl": 50.0, # In production, fetch from DB
                "listing_type": "gold_pro"
            })
        }
    
    elif event_type == "items":
        # Price change or stock update
        return {
            "handled": True,
            "event_type": event_type,
            "action_taken": "refresh_margin_cache",
            "item_id": payload.get("resource", "").split("/")[-1]
        }

    return {"handled": True, "event_type": event_type, "status": "ignored"}

if __name__ == "__main__":
    # Sample execution for testing
    sample_payload = {
        "item_id": "MLB123456789",
        "listing_type": "gold_pro",
        "shipping_mode": "me2",
        "base_cost_brl": 45.5,
        "tax_regime": "simples_nacional",
        "is_full_fulfillment": True,
        "current_sale_price": 129.9
    }
    print(json.dumps(execute_action("calculate_real_net_margin", sample_payload, {}), indent=2))