from dataclasses import replace

import pytest

from bot.services.db.wallet_funding_repository import WalletFunding
from bot.services.wallet_funding import parse_units


@pytest.mark.asyncio
async def test_wallet_funding_cost_and_duplicate_transaction(db):
    wallet_id = await db.wallets.add_wallet("LTC", "test-wallet", "test-secret")
    funding = WalletFunding(
        wallet_id, "LTC", 800_000, 100_000_000, 100_000_000,
        100_000_000, 99_000_000, 99_000_000, 98_000_000, "A" * 64,
    )
    assert funding.credited_cost == 800_000
    assert replace(funding, kucoin_debit=49_500_000, wallet_credit=48_500_000).credited_cost == 400_000
    with pytest.raises(ValueError):
        await db.wallet_fundings.record(replace(funding, wallet_credit=100_000_000), 10)
    identifier = await db.wallet_fundings.record(funding, 10)
    assert identifier
    assert await db.wallet_fundings.record(replace(funding, tx_hash="a" * 64), 11) is None
    assert tuple((await db.wallet_fundings.totals())[0]) == ("LTC", 98_000_000, 800_000, 1_000_000, 1_000_000)
    stored = await db.wallet_fundings.get(identifier)
    assert stored["created_by"] == 10
    assert stored["tx_hash"] == "a" * 64
    assert (await db.wallets.get_wallet(wallet_id)).balance == 0


def test_input_precision():
    assert parse_units("8 000,05", 2) == 800_005
    assert parse_units("0,00000001", 8) == 1
    for value in ("NaN", "-1", "0", "1e2", "0,000000001"):
        with pytest.raises(ValueError):
            parse_units(value, 8)
