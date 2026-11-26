import pytest

from servicios.runtime_lock import MarketDataAlreadyRunning, MarketDataProcessLock


def test_market_data_lock_is_exclusive_and_released(tmp_path):
    path = tmp_path / "market-data.lock"
    owner = MarketDataProcessLock(path)
    contender = MarketDataProcessLock(path)

    owner.acquire()
    with pytest.raises(MarketDataAlreadyRunning):
        contender.acquire()
    owner.release()

    contender.acquire()
    contender.release()
