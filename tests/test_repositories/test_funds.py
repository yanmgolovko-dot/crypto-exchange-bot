import pytest

from bot.services.db.funds_repository import split_kopecks
from bot.services.db.wallet_funding_repository import WalletFunding


def test_split_preserves_the_last_kopeck():
    assert split_kopecks(3, [20, 30, 30, 20]) == [1, 1, 1, 0]
    assert split_kopecks(75000, [20, 30, 30, 20]) == [15000, 22500, 22500, 15000]


@pytest.mark.asyncio
async def test_fund_ledger_counts_actual_costs_and_records_one_payout(db):
    await db.users.add_or_update_user(777, "tester", "Buyer")
    await db.funds.enable()
    wallet = await db.wallets.add_wallet("BTC", "test-purchase-wallet", "test-secret")
    cold_address = "1BoatSLRHtKNngkdXEeobR76b53LETtpyT"
    await db.funds.set_wallet("hosting", "BTC", cold_address)
    with pytest.raises(ValueError, match="используется"):
        await db.funds.set_wallet("growth", "BTC", cold_address)
    order_id = await db.orders.create_order(
        user_id=777, username="tester", crypto_type="BTC", amount_rub=10900,
        amount_crypto=0.002, rate=5_000_000, fee_percent=10,
        crypto_address="test-buyer", network_fee_crypto=0.00001,
    )
    assert await db.orders.update_order_status(order_id, "paid", expected_status="pending")
    asset = WalletFunding(wallet, "BTC", 1_005_000, 100_000_000, 201_000, 201_000, 201_000, 201_000, 201_000, "a" * 64)
    await db.wallet_fundings.record(asset, 10, order_id=order_id)
    await db.finance.add_financial_record("expense", "referral_payment", 100, order_id=order_id)
    await db.finance.add_financial_record("expense", "network_fee_expense", 50, order_id=order_id)
    assert await db.orders.update_order_status(order_id, "completed", expected_status="paid")
    enabled, rows, missing = await db.funds.overview()
    assert enabled and missing == 0
    assert rows["hosting"][3:] == (15000, 0)
    assert sum(row[3] for row in rows.values()) == 75000
    await db.funds.record_payout("hosting", "BTC", cold_address, 10000, 1200, "c" * 64, 10)
    with pytest.raises(ValueError, match="уже учтён"):
        await db.funds.record_payout("hosting", "BTC", cold_address, 1000, 1200, "c" * 64, 10)
    _, rows, _ = await db.funds.overview()
    assert rows["hosting"][3:] == (15000, 10000)
    assert await db.finance.mark_staff_payout(order_id, 10)
    _, rows, _ = await db.funds.overview()
    assert rows["hosting"][3:] == (0, 10000)
