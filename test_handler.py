import json
import hmac
import hashlib
import pytest
from decimal import Decimal
from handler import execute_action, handle_webhook

@pytest.fixture
def sample_payload():
    """Standard payload provided in requirements."""
    return {
        "item_id": "MLB123456789",
        "listing_type": "gold_pro",
        "shipping_mode": "me2",
        "base_cost_brl": 45.5,
        "tax_regime": "simples_nacional",
        "is_full_fulfillment": True,
        "current_sale_price": 129.9
    }

@pytest.fixture
def tenant_context():
    """Standard tenant context with secrets for webhook verification."""
    return {
        "access_token": "v1-test-token",
        "webhook_secret": "top_secret_key",
        "headers": {}
    }

def test_calculate_real_net_margin_accuracy(sample_payload):
    """
    Test 1: Verifies the primary calculation logic with the standard sample payload.
    Checks exact numeric invariants for the 'gold_pro' (16.5%) tier.
    """
    result = execute_action("calculate_real_net_margin", sample_payload, {})
    
    analysis = result["analysis"]
    breakdown = analysis["breakdown"]
    
    # Expected values:
    # Price: 129.90
    # ML Fee (16.5%): 21.43
    # Fixed Fee: 0.00 (Price > 79)
    # Shipping (Full/ME2): 19.90
    # Tax (Simples 4%): 5.20
    # Total Deductions: 46.53
    # Net Payout: 129.90 - 46.53 = 83.37
    # Net Profit: 83.37 - 45.50 = 37.87
    # Margin: (37.87 / 129.90) * 100 = 29.15%
    
    assert result["item_id"] == "MLB123456789"
    assert breakdown["ml_commission"] == 21.43
    assert breakdown["shipping_subsidy_cost"] == 19.90
    assert breakdown["tax_deduction"] == 5.20
    assert breakdown["fixed_unit_fee"] == 0.0
    assert analysis["net_payout"] == 83.37
    assert analysis["net_profit"] == 37.87
    assert analysis["margin_percentage"] == 29.15
    assert result["flags"]["is_profitable"] is True
    assert result["flags"]["below_floor"] is False

def test_secondary_actions_and_edge_cases(sample_payload, tenant_context):
    """
    Test 2: Verifies sync actions and repricing alerts with B2B edge cases.
    """
    # Test Sync Action
    sync_res = execute_action("sync_shipping_subsidy_data", {}, tenant_context)
    assert sync_res["status"] == "success"
    # Note: sync_mode depends on httpx presence in environment
    assert "tables_updated" in sync_res

    # Test Repricing Alert - Breach Floor Price
    sample_payload["floor_price"] = 150.00  # Current price is 129.9
    alert_res = execute_action("trigger_repricing_floor_alert", sample_payload, {})
    assert alert_res["alert_active"] is True
    assert "Floor Price breached" in alert_res["reason"]
    assert alert_res["suggested_min_price"] == 63.70  # 45.5 * 1.4

    # Test Repricing Alert - Low Margin (Below 10%)
    low_margin_payload = sample_payload.copy()
    low_margin_payload["current_sale_price"] = 60.00 # Low price
    low_margin_payload["base_cost_brl"] = 50.00
    alert_res_low = execute_action("trigger_repricing_floor_alert", low_margin_payload, {})
    assert alert_res_low["alert_active"] is True
    assert "Margin below 10%" in alert_res_low["reason"]

def test_handle_webhook_with_signature(tenant_context):
    """
    Test 3: Verifies webhook handling with realistic ML payload and HMAC verification.
    """
    webhook_payload = {
        "resource": "/orders/200000123456789",
        "topic": "orders/v2",
        "total_amount": 150.0,
        "item_id": "MLB999"
    }
    
    # Generate valid signature
    secret = tenant_context["webhook_secret"].encode()
    body_json = json.dumps(webhook_payload).encode()
    signature = hmac.new(secret, body_json, hashlib.sha256).hexdigest()
    tenant_context["headers"]["x-hub-signature"] = f"sha256={signature}"
    
    # Test valid signature
    response = handle_webhook("orders/v2", webhook_payload, tenant_context)
    assert response["handled"] is True
    assert response["order_id"] == "200000123456789"
    assert "margin_audit" in response
    
    # Test invalid signature
    tenant_context["headers"]["x-hub-signature"] = "sha256=invalid_hash"
    bad_response = handle_webhook("orders/v2", webhook_payload, tenant_context)
    assert bad_response["handled"] is False
    assert bad_response["reason"] == "invalid_signature"

def test_boundary_and_invalid_values():
    """
    Test 4: Boundary conditions, zero values, and invalid inputs.
    """
    # Price exactly at threshold (R$ 79.00) - No fixed fee
    boundary_payload = {
        "current_sale_price": 79.00,
        "base_cost_brl": 10.0,
        "listing_type": "gold_special"
    }
    res_boundary = execute_action("calculate_real_net_margin", boundary_payload, {})
    assert res_boundary["analysis"]["breakdown"]["fixed_unit_fee"] == 0.0
    
    # Price just below threshold (R$ 78.99) - Fixed fee applies
    sub_boundary_payload = boundary_payload.copy()
    sub_boundary_payload["current_sale_price"] = 78.99
    res_sub = execute_action("calculate_real_net_margin", sub_boundary_payload, {})
    assert res_sub["analysis"]["breakdown"]["fixed_unit_fee"] == 6.0
    
    # Zero Price - Division by zero resilience
    zero_payload = {"current_sale_price": 0, "base_cost_brl": 10}
    res_zero = execute_action("calculate_real_net_margin", zero_payload, {})
    assert res_zero["analysis"]["margin_percentage"] == 0.0
    
    # Invalid Action
    invalid_res = execute_action("invalid_action_name", {}, {})
    assert "error" in invalid_res
    
    # Invalid Payload Type
    with pytest.raises(ValueError, match="Invalid payload type"):
        execute_action("calculate_real_net_margin", "not_a_dict", {})

def test_shipping_logic_variations():
    """
    Verifies shipping subsidy logic for different modes (Flex vs ME2).
    """
    base = {"current_sale_price": 100.0, "is_full_fulfillment": False}
    
    # ME2 Flex
    flex_payload = {**base, "shipping_mode": "me2_flex"}
    res_flex = execute_action("calculate_real_net_margin", flex_payload, {})
    assert res_flex["analysis"]["breakdown"]["shipping_subsidy_cost"] == 15.0
    
    # ME2 Standard (Not Full)
    me2_payload = {**base, "shipping_mode": "me2"}
    res_me2 = execute_action("calculate_real_net_margin", me2_payload, {})
    assert res_me2["analysis"]["breakdown"]["shipping_subsidy_cost"] == 24.50

def test_tax_regime_impact():
    """
    Verifies tax calculation for different Brazilian regimes.
    """
    base = {"current_sale_price": 100.0, "base_cost_brl": 50.0}
    
    # Lucro Presumido (15%)
    lp_res = execute_action("calculate_real_net_margin", {**base, "tax_regime": "lucro_presumido"}, {})
    assert lp_res["analysis"]["breakdown"]["tax_deduction"] == 15.0
    
    # Isento (0%)
    isento_res = execute_action("calculate_real_net_margin", {**base, "tax_regime": "isento"}, {})
    assert isento_res["analysis"]["breakdown"]["tax_deduction"] == 0.0