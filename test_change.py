from unittest.mock import AsyncMock, Mock

import pytest
from bitcoinlib.keys import Key
from bitcoinlib.transactions import Transaction

from bot.services.crypto_wallets import LitecoinServiceBlockCypher


@pytest.mark.asyncio
async def test_litecoin_change(monkeypatch):
    service = LitecoinServiceBlockCypher('dummy_token')
    service.get_utxo = AsyncMock(return_value=[
        {'txid': 'a' * 64, 'vout': 0, 'satoshis': 50_000_000, 'confirmations': 3}
    ])
    sender = Key(network='litecoin')
    recipient = Key(network='litecoin')
    broadcast = Mock(return_value={'txid': 'b' * 64})
    monkeypatch.setattr('bot.services.crypto_wallets.Service', Mock(return_value=Mock(sendrawtransaction=broadcast)))

    txid = await service.send_transaction(sender.wif(), recipient.address(), 0.1, 100_000)

    assert txid == 'b' * 64
    broadcast.assert_called_once()
    transaction = Transaction.parse_hex(broadcast.call_args.args[0], network='litecoin')
    assert [(output.address, output.value) for output in transaction.outputs] == [
        (recipient.address(), 10_000_000),
        (sender.address(), 39_900_000),
    ]
