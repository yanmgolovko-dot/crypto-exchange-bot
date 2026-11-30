import pytest

from bot.services.acquisition import parse_campaign_link


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ("go_ltc_grand_chat", ("ltc", "grand_chat")),
        ("go_sell_usdt_telegram-post", ("sell_usdt", "telegram-post")),
        ("src_card", (None, "card")),
        ("REF123", (None, None)),
        ("go_buy_xmr_chat", (None, None)),
        ("go_btc_" + "x" * 49, (None, None)),
    ],
)
def test_campaign_link_routes(payload, expected):
    assert parse_campaign_link(payload) == expected


@pytest.mark.asyncio
async def test_funnel_counts_unique_users_and_ignores_staff_payouts(db):
    for user_id in (101, 202, 303):
        await db.users.add_or_update_user(user_id, f"user{user_id}", "Test")
    await db.users.record_acquisition_source(101, "grand_chat")
    await db.users.record_acquisition_source(202, "grand_chat")
    await db.users.record_acquisition_step(101, "direction")
    await db.users.record_acquisition_step(101, "direction")
    await db.users.record_acquisition_step(202, "quote")
    await db.users.record_acquisition_step(303, "quote")
    assert [tuple(row) for row in await db.users.acquisition_funnel()] == [
        ("grand_chat", 2, 2, 1, 0, 0, 0),
    ]
    order_ids = []
    for user_id in (101, 202):
        order_id = await db.orders.create_order(
            user_id=user_id, username=f"user{user_id}", crypto_type="BTC", amount_rub=5500,
            amount_crypto=0.001, rate=5_000_000, fee_percent=10, crypto_address="test-address",
        )
        order_ids.append(order_id)
        assert await db.orders.accept_bank_receipt(order_id, "test.pdf")
        assert await db.orders.update_order_status(order_id, "completed", expected_status="paid")
    assert await db.finance.mark_staff_payout(order_ids[1], 10)
    assert await db.users.count_vip_exchanges(101) == 1
    assert await db.users.count_vip_exchanges(202) == 0
    assert await db.users.count_vip_exchanges(303) == 0
    assert [tuple(row) for row in await db.users.acquisition_funnel()] == [
        ("grand_chat", 2, 2, 2, 1, 1, 1),
    ]
    for order_id, user_id in zip(order_ids, (101, 202)):
        review_id = await db.reviews.create_review(user_id, order_id, 5)
        await db.reviews.approve_review(review_id)
    fake = await db.reviews.create_review(None, None, 5, fake_exchanges=10)
    await db.reviews.approve_review(fake)
    assert [review.order_id for review in await db.reviews.get_verified_reviews()] == [order_ids[0]]
