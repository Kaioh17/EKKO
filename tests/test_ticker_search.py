import pytest
from fastapi import HTTPException

from backend.routers.briefing import search_tickers


def test_maps_quotes_and_skips_ones_without_a_symbol(monkeypatch):
    class Search:
        def __init__(self, *args, **kwargs):
            self.quotes = [{"symbol": "AAPL", "shortname": "Apple Inc.", "exchDisp": "NASDAQ", "typeDisp": "Equity"}, {"shortname": "no symbol"}]

    monkeypatch.setattr("yfinance.Search", Search)
    assert search_tickers("apple") == [{"symbol": "AAPL", "name": "Apple Inc.", "exchange": "NASDAQ", "type": "Equity"}]


def test_search_failure_is_a_502(monkeypatch):
    def boom(*args, **kwargs):
        raise OSError("offline")

    monkeypatch.setattr("yfinance.Search", boom)
    with pytest.raises(HTTPException) as err:
        search_tickers("apple")
    assert err.value.status_code == 502
