"""
Unit tests for the five new data providers added in the provider-abstraction feature.
All tests are pure-Python / no-network: HTTP calls are mocked where needed.
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import httpx
import pandas as pd
import pytest

from app import config as app_config
from app.models.instrument_event import EventTimeHint, InstrumentEventType
from app.models.ohlcv import Timeframe
from app.providers.alpaca import (
    AlpacaProvider,
    _is_crypto,
    _parse_corporate_action_events,
    _to_alpaca_crypto,
    _trading_base_url,
    estimate_latest_ohlcv_request_count,
    estimate_ohlcv_request_count,
)
from app.providers.alpha_vantage import AlphaVantageProvider
from app.providers.binance import (
    BinanceProvider,
    _from_binance,
    _to_binance,
    estimate_latest_ohlcv_request_weight,
    estimate_ohlcv_request_weight,
)
from app.providers.coingecko import CoinGeckoProvider
from app.providers.crypto_market_data import (
    BitstampProvider,
    CoinbaseProvider,
    KrakenProvider,
    estimate_bitstamp_latest_ohlcv_request_count,
    estimate_bitstamp_ohlcv_request_count,
    estimate_coinbase_latest_ohlcv_request_count,
    estimate_coinbase_ohlcv_request_count,
    estimate_kraken_latest_ohlcv_request_count,
    estimate_kraken_ohlcv_request_count,
)
from app.providers.edgar import EdgarProvider, _ensure_ticker_map
from app.providers.errors import (
    ProviderNotConfiguredError,
    ProviderRateLimitError,
    ProviderResponseError,
)
from app.providers.fred import FREDProvider, fred_series_for, is_fred_symbol
from app.providers.massive import MassiveProvider
from app.providers.massive import (
    estimate_corporate_actions_request_count as estimate_massive_corporate_actions_request_count,
)
from app.providers.massive import (
    estimate_latest_ohlcv_request_count as estimate_massive_latest_ohlcv_request_count,
)
from app.providers.massive import (
    estimate_ohlcv_request_count as estimate_massive_ohlcv_request_count,
)
from app.providers.optional_market_data import (
    TwelveDataProvider,
    estimate_twelve_data_latest_ohlcv_request_count,
    estimate_twelve_data_ohlcv_request_count,
)
from app.providers.registry import (
    get_discovery_provider,
    get_event_provider,
    get_metadata_provider,
    get_price_history_provider,
    get_search_provider,
    list_provider_capabilities,
    provider_supports_adjustment,
)
from app.providers.yfinance import YFinanceProvider


def test_yfinance_rejects_calendar_year_without_network_fallback():
    provider = YFinanceProvider()
    with pytest.raises(ProviderResponseError, match="does not support timeframe Y1"):
        provider.fetch_ohlcv(
            "AAPL",
            Timeframe.Y1,
            datetime(2024, 1, 1, tzinfo=UTC),
            datetime(2025, 1, 1, tzinfo=UTC),
        )
    with pytest.raises(ProviderResponseError, match="does not support timeframe Y1"):
        provider.latest_window_start(Timeframe.Y1, 1)


def test_yfinance_history_retains_the_complete_provider_row_payload():
    provider = YFinanceProvider()
    frame = pd.DataFrame(
        [{"Open": 100.0, "High": 102.0, "Low": 99.0, "Close": 101.0, "Volume": 1234, "custom": 7}],
        index=pd.DatetimeIndex([datetime(2026, 1, 2, tzinfo=UTC)]),
    )
    ticker = MagicMock()
    ticker.history.return_value = frame

    with patch("app.providers.yfinance.yf.Ticker", return_value=ticker):
        bars = provider.fetch_ohlcv(
            "AAPL",
            Timeframe.D1,
            datetime(2026, 1, 1, tzinfo=UTC),
            datetime(2026, 1, 3, tzinfo=UTC),
            adjusted=False,
        )

    assert len(bars) == 1
    assert bars[0].provenance["provider_payload"] == {
        "Open": 100.0,
        "High": 102.0,
        "Low": 99.0,
        "Close": 101.0,
        "Volume": 1234,
        "custom": 7,
    }


@pytest.mark.parametrize("provider_cls", [AlpacaProvider, BinanceProvider])
def test_crypto_and_equity_adapters_reject_calendar_year_latest_windows(provider_cls):
    with pytest.raises(ProviderResponseError, match="does not support timeframe Y1"):
        provider_cls().latest_window_start(Timeframe.Y1, 1)


def test_alpaca_rejects_calendar_year_history_before_transport():
    provider = AlpacaProvider()
    with (
        patch("app.providers.alpaca.settings") as configured,
        patch("app.providers.alpaca.httpx.get") as get,
    ):
        configured.ALPACA_API_KEY = "key"
        configured.ALPACA_SECRET_KEY = "secret"
        configured.ALPACA_DATA_FEED = "iex"
        with pytest.raises(ProviderResponseError, match="does not support timeframe Y1"):
            provider.fetch_ohlcv(
                "AAPL",
                Timeframe.Y1,
                datetime(2024, 1, 1, tzinfo=UTC),
                datetime(2025, 1, 1, tzinfo=UTC),
                adjusted=False,
            )
    get.assert_not_called()


def test_binance_rejects_calendar_year_history_before_transport():
    provider = BinanceProvider()
    with patch("app.providers.binance.httpx.get") as get:
        with pytest.raises(ProviderResponseError, match="does not support timeframe Y1"):
            provider.fetch_ohlcv(
                "BTC-USD",
                Timeframe.Y1,
                datetime(2024, 1, 1, tzinfo=UTC),
                datetime(2025, 1, 1, tzinfo=UTC),
                adjusted=False,
            )
    get.assert_not_called()


def test_alpha_vantage_rejects_calendar_year_latest_windows():
    with pytest.raises(ProviderResponseError, match="does not support timeframe Y1"):
        AlphaVantageProvider().latest_window_start(Timeframe.Y1, 1)


def test_fred_rejects_calendar_year_latest_windows():
    with pytest.raises(ProviderResponseError, match="does not support timeframe Y1"):
        FREDProvider().latest_window_start(Timeframe.Y1, 1)


# ── Registry capability detection ────────────────────────────────────────────


class TestRegistryCapabilities:
    def test_provider_adjustment_contract_is_explicit(self):
        assert provider_supports_adjustment("alpha_vantage", True) is False
        assert provider_supports_adjustment("ibkr", True) is False
        assert provider_supports_adjustment("tiingo", True) is False
        assert provider_supports_adjustment("twelve_data", True) is False
        assert provider_supports_adjustment("binance", True) is False
        assert provider_supports_adjustment("alpaca", True) is True
        assert provider_supports_adjustment("alpha_vantage", False) is True
        assert provider_supports_adjustment("alpha_vantage", None) is True

    def test_raw_only_providers_serve_adjusted_history_without_corporate_actions(self):
        for provider in ("binance", "coinbase", "kraken", "twelve_data"):
            assert provider_supports_adjustment(provider, True, identity_adjustment=True) is True
            assert provider_supports_adjustment(provider, True, identity_adjustment=False) is False

    def test_alpaca_capabilities(self):
        caps = set(list_provider_capabilities("alpaca"))
        assert "account_usage" in caps
        assert "price_history" in caps
        assert "adjusted_price_history" in caps
        assert "latest_price" in caps
        assert "instrument_events" in caps
        assert "universe_discovery" in caps
        assert "option_chain" not in caps
        # Alpaca asset API has no profile fields beyond basics; not routable.
        assert "instrument_metadata" not in caps

    def test_fred_capabilities(self):
        caps = set(list_provider_capabilities("fred"))
        assert "price_history" in caps
        assert "latest_price" in caps
        assert "universe_discovery" not in caps
        assert "instrument_metadata" not in caps

    def test_binance_capabilities(self):
        caps = set(list_provider_capabilities("binance"))
        assert "account_usage" in caps
        assert "price_history" in caps
        assert "adjusted_price_history" not in caps
        assert "latest_price" in caps
        assert "universe_discovery" in caps
        assert "instrument_metadata" not in caps
        assert "option_chain" not in caps

    def test_coingecko_capabilities(self):
        caps = set(list_provider_capabilities("coingecko"))
        assert "instrument_search" in caps
        assert "instrument_metadata" in caps
        assert "universe_discovery" in caps
        assert "account_usage" not in caps
        assert "coingecko" in app_config.settings.PROVIDER_CHAIN_SEEDS["account_usage"]
        assert "price_history" not in caps
        assert "option_chain" not in caps

    def test_coingecko_pro_plan_exposes_account_usage_capability(self, monkeypatch):
        monkeypatch.setattr(app_config.settings, "COINGECKO_REVIEWED_PLAN", "basic")
        assert "account_usage" in list_provider_capabilities("coingecko")

    def test_edgar_capabilities(self):
        caps = set(list_provider_capabilities("edgar"))
        assert "instrument_search" in caps
        assert "instrument_metadata" in caps
        assert "instrument_events" in caps
        assert "market_events" in caps
        assert "price_history" not in caps
        assert "universe_discovery" in caps

    def test_alpaca_is_price_history_provider(self):
        provider = get_price_history_provider("alpaca")
        assert provider.name == "alpaca"

    def test_alpaca_is_event_provider(self):
        provider = get_event_provider("alpaca")
        assert provider.name == "alpaca"

    def test_alpaca_is_discovery_provider(self):
        provider = get_discovery_provider("alpaca")
        assert provider.name == "alpaca"

    def test_fred_is_price_history_provider(self):
        provider = get_price_history_provider("fred")
        assert provider.name == "fred"

    def test_binance_is_price_history_provider(self):
        provider = get_price_history_provider("binance")
        assert provider.name == "binance"

    def test_coingecko_is_search_provider(self):
        provider = get_search_provider("coingecko")
        assert provider.name == "coingecko"

    def test_coingecko_is_metadata_provider(self):
        provider = get_metadata_provider("coingecko")
        assert provider.name == "coingecko"

    def test_edgar_is_metadata_provider(self):
        provider = get_metadata_provider("edgar")
        assert provider.name == "edgar"

    def test_edgar_is_event_provider(self):
        provider = get_event_provider("edgar")
        assert provider.name == "edgar"

    def test_massive_reference_capabilities(self):
        caps = set(list_provider_capabilities("massive"))
        assert caps == {
            "instrument_search",
            "instrument_metadata",
            "universe_discovery",
            "market_events",
            "price_history",
            "adjusted_price_history",
            "instrument_events",
            "corporate_actions",
        }
        assert get_search_provider("massive").name == "massive"
        assert get_metadata_provider("massive").name == "massive"
        assert get_discovery_provider("massive").name == "massive"
        assert get_price_history_provider("massive").name == "massive"

    def test_alpha_vantage_capabilities(self):
        caps = set(list_provider_capabilities("alpha_vantage"))
        assert {
            "instrument_search",
            "price_history",
            "latest_price",
            "universe_discovery",
            "market_events",
            "earnings",
        } <= caps
        assert get_event_provider("alpha_vantage").name == "alpha_vantage"


# ── Alpaca symbol helpers ─────────────────────────────────────────────────────


class TestAlpacaSymbolHelpers:
    @pytest.mark.parametrize(
        "symbol,expected",
        [
            ("BTC-USD", True),
            ("ETH-USD", True),
            ("BTC/USD", True),
            ("ETH-BTC", True),
            ("AAPL", False),
            ("MSFT", False),
            ("SPY", False),
            ("BRK-A", False),  # equity with hyphen — quote side is "A", not in crypto list
        ],
    )
    def test_is_crypto(self, symbol, expected):
        assert _is_crypto(symbol) == expected

    @pytest.mark.parametrize(
        "symbol,expected",
        [
            ("BTC-USD", "BTC/USD"),
            ("ETH-USD", "ETH/USD"),
            ("SOL-USD", "SOL/USD"),
            ("BTCUSDT", "BTCUSDT"),  # no hyphen — passthrough
        ],
    )
    def test_to_alpaca_crypto(self, symbol, expected):
        assert _to_alpaca_crypto(symbol) == expected


# ── Alpaca credential warning ─────────────────────────────────────────────────


class TestAlpacaCredentialWarning:
    def test_ok_returns_false_and_warns_when_keys_missing(self, caplog):
        provider = AlpacaProvider()
        with patch("app.providers.alpaca.settings") as mock_settings:
            mock_settings.ALPACA_API_KEY = ""
            mock_settings.ALPACA_SECRET_KEY = ""
            with caplog.at_level(logging.WARNING, logger="app.providers.alpaca"):
                result = provider._ok()
        assert result is False
        assert "ALPACA_API_KEY" in caplog.text

    def test_ok_returns_true_when_keys_present(self):
        provider = AlpacaProvider()
        with patch("app.providers.alpaca.settings") as mock_settings:
            mock_settings.ALPACA_API_KEY = "key"
            mock_settings.ALPACA_SECRET_KEY = "secret"
            assert provider._ok() is True

    def test_fetch_ohlcv_raises_when_no_credentials(self):
        provider = AlpacaProvider()
        with patch("app.providers.alpaca.settings") as mock_settings:
            mock_settings.ALPACA_API_KEY = ""
            mock_settings.ALPACA_SECRET_KEY = ""
            with pytest.raises(ProviderNotConfiguredError):
                provider.fetch_ohlcv(
                    "AAPL",
                    Timeframe.D1,
                    datetime(2024, 1, 1, tzinfo=UTC),
                    datetime(2024, 2, 1, tzinfo=UTC),
                )

    def test_account_usage_observes_native_request_window_headers(self):
        response = MagicMock()
        response.status_code = 200
        response.headers = {
            "x-ratelimit-limit": "200",
            "x-ratelimit-remaining": "199",
            "x-ratelimit-reset": str(int(datetime.now(UTC).timestamp()) + 30),
        }
        response.raise_for_status.return_value = None
        response.json.return_value = {"bars": {"AAPL": {"c": 1}}}
        with (
            patch("app.providers.alpaca.settings") as configured,
            patch("app.providers.alpaca.httpx.get", return_value=response) as get,
        ):
            configured.ALPACA_API_KEY = "key"
            configured.ALPACA_SECRET_KEY = "secret"
            configured.ALPACA_DATA_FEED = "iex"
            usage = AlpacaProvider().fetch_account_usage()

        assert usage is not None
        assert usage.provider == "alpaca"
        assert usage.account_plan == "market_data_headers"
        assert usage.dimensions[0].name == "market_data_requests_per_minute"
        assert usage.dimensions[0].limit == 200
        assert usage.dimensions[0].remaining == 199
        assert usage.dimensions[0].consumed == 1
        assert usage.reset_at is not None and usage.reset_at.tzinfo is not None
        assert get.call_args.args[0] == "https://data.alpaca.markets/v2/stocks/bars/latest"
        assert usage.raw_payload == {"bars": {"AAPL": {"c": 1}}}
        assert usage.response_headers["x-ratelimit-limit"] == "200"

    def test_account_usage_retains_current_boundary_without_promoting_it(self):
        response = MagicMock()
        response.status_code = 200
        response.headers = {
            "x-ratelimit-limit": "200",
            "x-ratelimit-remaining": "199",
            "x-ratelimit-reset": str(int(datetime.now(UTC).timestamp()) - 1),
        }
        response.raise_for_status.return_value = None
        response.json.return_value = {"bars": {"AAPL": {"c": 1}}}
        with (
            patch("app.providers.alpaca.settings") as configured,
            patch("app.providers.alpaca.httpx.get", return_value=response),
        ):
            configured.ALPACA_API_KEY = "key"
            configured.ALPACA_SECRET_KEY = "secret"
            configured.ALPACA_DATA_FEED = "iex"
            usage = AlpacaProvider().fetch_account_usage()

        assert usage is not None
        assert usage.reset_at is not None
        assert usage.reset_at <= usage.observed_at

    @pytest.mark.parametrize(
        "headers",
        [
            {"x-ratelimit-limit": "200", "x-ratelimit-remaining": "199"},
            {
                "x-ratelimit-limit": "200",
                "x-ratelimit-remaining": "199",
                "x-ratelimit-reset": "not-an-epoch",
            },
        ],
    )
    def test_account_usage_rejects_missing_or_malformed_reset_header(self, headers):
        response = MagicMock()
        response.status_code = 200
        response.headers = headers
        response.raise_for_status.return_value = None
        response.json.return_value = {"bars": {"AAPL": {"c": 1}}}
        with (
            patch("app.providers.alpaca.settings") as configured,
            patch("app.providers.alpaca.httpx.get", return_value=response),
        ):
            configured.ALPACA_API_KEY = "key"
            configured.ALPACA_SECRET_KEY = "secret"
            configured.ALPACA_DATA_FEED = "iex"
            with pytest.raises(ProviderResponseError, match="native limit/remaining/reset"):
                AlpacaProvider().fetch_account_usage()

    def test_discover_universe_page_raises_when_no_credentials(self):
        provider = AlpacaProvider()
        with patch("app.providers.alpaca.settings") as mock_settings:
            mock_settings.ALPACA_API_KEY = ""
            mock_settings.ALPACA_SECRET_KEY = ""
            with pytest.raises(ProviderNotConfiguredError):
                provider.discover_universe_page("EQUITY", 0)

    def test_assets_use_paper_trading_host_for_paper_credentials(self):
        response = MagicMock()
        response.json.return_value = [
            {
                "symbol": "AAPL",
                "name": "Apple Inc.",
                "exchange": "NASDAQ",
                "tradable": True,
            }
        ]
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.alpaca.settings") as configured,
            patch("app.providers.alpaca._asset_cache", {}),
            patch("app.providers.alpaca.httpx.get", return_value=response) as get,
        ):
            configured.ALPACA_API_KEY = "key"
            configured.ALPACA_SECRET_KEY = "secret"
            configured.ALPACA_TRADING_BASE_URL = "https://paper-api.alpaca.markets/v2"
            page = AlpacaProvider().discover_universe_page("EQUITY", 0)
        assert page["quotes"][0]["symbol"] == "AAPL"
        assert get.call_args.args[0] == "https://paper-api.alpaca.markets/v2/assets"

    def test_assets_cache_is_scoped_to_host_and_credentials(self):
        first_response = MagicMock()
        first_response.json.return_value = [
            {"symbol": "AAPL", "name": "Apple Inc.", "exchange": "NASDAQ", "tradable": True}
        ]
        first_response.raise_for_status.return_value = None
        second_response = MagicMock()
        second_response.json.return_value = [
            {"symbol": "MSFT", "name": "Microsoft Corp.", "exchange": "NASDAQ", "tradable": True}
        ]
        second_response.raise_for_status.return_value = None
        with (
            patch("app.providers.alpaca.settings") as configured,
            patch("app.providers.alpaca._asset_cache", {}),
            patch(
                "app.providers.alpaca.httpx.get",
                side_effect=[first_response, second_response],
            ) as get,
        ):
            configured.ALPACA_API_KEY = "first-key"
            configured.ALPACA_SECRET_KEY = "first-secret"
            configured.ALPACA_TRADING_BASE_URL = "https://paper-api.alpaca.markets/v2"
            first_page = AlpacaProvider().discover_universe_page("EQUITY", 0)
            configured.ALPACA_API_KEY = "second-key"
            configured.ALPACA_SECRET_KEY = "second-secret"
            configured.ALPACA_TRADING_BASE_URL = "https://api.alpaca.markets/v2"
            second_page = AlpacaProvider().discover_universe_page("EQUITY", 0)

        assert first_page["quotes"][0]["symbol"] == "AAPL"
        assert second_page["quotes"][0]["symbol"] == "MSFT"
        assert get.call_count == 2
        assert get.call_args_list[0].args[0] == "https://paper-api.alpaca.markets/v2/assets"
        assert get.call_args_list[1].args[0] == "https://api.alpaca.markets/v2/assets"

    def test_get_instrument_profile_preserves_asset_identity_and_listing_metadata(self):
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {
            "id": "asset-uuid",
            "class": "us_equity",
            "exchange": "NASDAQ",
            "symbol": "AAPL",
            "name": "Apple Inc.",
            "status": "active",
            "tradable": True,
            "marginable": True,
            "shortable": True,
            "easy_to_borrow": True,
            "fractionable": True,
            "currency": "USD",
        }
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.alpaca.settings") as configured,
            patch("app.providers.alpaca.httpx.get", return_value=response) as get,
        ):
            configured.ALPACA_API_KEY = "key"
            configured.ALPACA_SECRET_KEY = "secret"
            configured.ALPACA_TRADING_BASE_URL = "https://paper-api.alpaca.markets/v2"
            profile = AlpacaProvider().get_instrument_profile("aapl")
        assert profile is not None
        assert profile.symbol == "AAPL"
        assert profile.name == "Apple Inc."
        assert profile.exchange == "NASDAQ"
        assert profile.quote_type == "EQUITY"
        assert profile.identifiers[0].identifier_type == "ALPACA_ASSET_ID"
        assert profile.identifiers[0].identifier_value == "asset-uuid"
        assert profile.listings[0].provider_instrument_type == "us_equity"
        assert profile.extra["fractionable"] is True
        assert get.call_args.args[0] == "https://paper-api.alpaca.markets/v2/assets/AAPL"

    def test_get_instrument_profile_returns_none_for_documented_not_found(self):
        response = httpx.Response(
            404,
            request=httpx.Request("GET", "https://paper-api.alpaca.markets/v2/assets/UNKNOWN"),
        )
        with (
            patch("app.providers.alpaca.settings") as configured,
            patch("app.providers.alpaca.httpx.get", return_value=response),
        ):
            configured.ALPACA_API_KEY = "key"
            configured.ALPACA_SECRET_KEY = "secret"
            configured.ALPACA_TRADING_BASE_URL = "https://paper-api.alpaca.markets/v2"
            assert AlpacaProvider().get_instrument_profile("UNKNOWN") is None

    def test_get_instrument_profile_normalizes_alpaca_crypto_symbol(self):
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {
            "id": "crypto-asset-uuid",
            "class": "crypto",
            "exchange": "CRYPTO",
            "symbol": "BTC/USD",
            "name": "Bitcoin / US Dollar",
            "status": "active",
            "tradable": True,
            "fractionable": True,
            "currency": "USD",
        }
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.alpaca.settings") as configured,
            patch("app.providers.alpaca.httpx.get", return_value=response) as get,
        ):
            configured.ALPACA_API_KEY = "key"
            configured.ALPACA_SECRET_KEY = "secret"
            configured.ALPACA_TRADING_BASE_URL = "https://paper-api.alpaca.markets/v2"
            profile = AlpacaProvider().get_instrument_profile("BTC-USD")
        assert profile is not None
        assert profile.symbol == "BTC-USD"
        assert profile.quote_type == "CRYPTOCURRENCY"
        assert profile.listings[0].provider_symbol == "BTC/USD"
        assert get.call_args.args[0] == "https://paper-api.alpaca.markets/v2/assets/BTC%2FUSD"

    def test_get_instrument_profile_rejects_malformed_success_payload(self):
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {"symbol": "AAPL"}
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.alpaca.settings") as configured,
            patch("app.providers.alpaca.httpx.get", return_value=response),
        ):
            configured.ALPACA_API_KEY = "key"
            configured.ALPACA_SECRET_KEY = "secret"
            configured.ALPACA_TRADING_BASE_URL = "https://paper-api.alpaca.markets/v2"
            with pytest.raises(ProviderResponseError, match="omitted name"):
                AlpacaProvider().get_instrument_profile("AAPL")

    def test_invalid_assets_host_fails_closed(self):
        with patch("app.providers.alpaca.settings") as configured:
            configured.ALPACA_TRADING_BASE_URL = "https://attacker.invalid/v2"
            with pytest.raises(ProviderNotConfiguredError):
                _trading_base_url()

    def test_http_status_failures_are_not_converted_to_empty_history(self):
        provider = AlpacaProvider()
        response = httpx.Response(
            429,
            headers={"retry-after": "2"},
            request=httpx.Request("GET", "https://data.alpaca.markets/v2/stocks/bars"),
        )
        with (
            patch("app.providers.alpaca.settings") as configured,
            patch("app.providers.alpaca.httpx.get", return_value=response),
        ):
            configured.ALPACA_API_KEY = "key"
            configured.ALPACA_SECRET_KEY = "secret"
            configured.ALPACA_DATA_FEED = "iex"
            with pytest.raises(httpx.HTTPStatusError):
                provider.fetch_ohlcv(
                    "AAPL",
                    Timeframe.D1,
                    datetime(2024, 1, 1, tzinfo=UTC),
                    datetime(2024, 2, 1, tzinfo=UTC),
                )

    def test_transport_failures_are_typed_instead_of_empty_history(self):
        provider = AlpacaProvider()
        failure = httpx.ConnectError(
            "connection failed",
            request=httpx.Request("GET", "https://data.alpaca.markets/v2/stocks/bars"),
        )
        with (
            patch("app.providers.alpaca.settings") as configured,
            patch("app.providers.alpaca.httpx.get", side_effect=failure),
        ):
            configured.ALPACA_API_KEY = "key"
            configured.ALPACA_SECRET_KEY = "secret"
            configured.ALPACA_DATA_FEED = "iex"
            with pytest.raises(ProviderResponseError) as exc_info:
                provider.fetch_ohlcv(
                    "AAPL",
                    Timeframe.D1,
                    datetime(2024, 1, 1, tzinfo=UTC),
                    datetime(2024, 2, 1, tzinfo=UTC),
                )
        assert exc_info.value.provider_name == "alpaca"

    def test_invalid_json_is_typed_instead_of_empty_history(self):
        provider = AlpacaProvider()
        response = MagicMock()
        response.json.side_effect = ValueError("malformed payload")
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.alpaca.settings") as configured,
            patch("app.providers.alpaca.httpx.get", return_value=response),
        ):
            configured.ALPACA_API_KEY = "key"
            configured.ALPACA_SECRET_KEY = "secret"
            configured.ALPACA_DATA_FEED = "iex"
            with pytest.raises(ProviderResponseError) as exc_info:
                provider.fetch_ohlcv(
                    "AAPL",
                    Timeframe.D1,
                    datetime(2024, 1, 1, tzinfo=UTC),
                    datetime(2024, 2, 1, tzinfo=UTC),
                )
        assert exc_info.value.provider_name == "alpaca"


# ── Alpaca OHLCV bar parsing ──────────────────────────────────────────────────


class TestAlpacaOHLCVParsing:
    def test_history_request_count_covers_all_bar_pages(self):
        start = datetime(2020, 1, 1, tzinfo=UTC)
        end = start + timedelta(days=2501)
        assert estimate_ohlcv_request_count(Timeframe.D1, start, end) == 3

    def test_latest_request_count_covers_provider_lookback(self):
        with patch("app.providers.alpaca.settings") as configured:
            configured.ALPACA_DATA_FEED = "iex"
            assert estimate_latest_ohlcv_request_count(Timeframe.M1, 1000) == 3

    def test_latest_request_count_reserves_sip_tail_request(self):
        # Default feed is SIP: the latest window reaches the free-tier delay
        # window, so the adapter adds one IEX tail request.
        with patch("app.providers.alpaca.settings") as configured:
            configured.ALPACA_DATA_FEED = "sip"
            assert estimate_latest_ohlcv_request_count(Timeframe.M1, 1000) == 4

    def test_fetch_ohlcv_parses_stock_bars(self):
        provider = AlpacaProvider()
        fake_response = {
            "bars": {
                "AAPL": [
                    {
                        "t": "2024-01-02T05:00:00Z",
                        "o": 185.0,
                        "h": 187.0,
                        "l": 184.0,
                        "c": 186.0,
                        "v": 50000000,
                        "vw": 185.5,
                    },
                    {
                        "t": "2024-01-03T05:00:00Z",
                        "o": 186.0,
                        "h": 188.0,
                        "l": 185.0,
                        "c": 187.0,
                        "v": 45000000,
                        "vw": 186.5,
                    },
                ]
            },
            "next_page_token": None,
        }
        mock_resp = MagicMock()
        mock_resp.json.return_value = fake_response
        mock_resp.raise_for_status.return_value = None

        with (
            patch("app.providers.alpaca.settings") as mock_settings,
            patch("app.providers.alpaca.httpx.get", return_value=mock_resp) as mock_get,
        ):
            mock_settings.ALPACA_API_KEY = "key"
            mock_settings.ALPACA_SECRET_KEY = "secret"
            mock_settings.ALPACA_DATA_FEED = "iex"
            bars = provider.fetch_ohlcv(
                "AAPL",
                Timeframe.D1,
                datetime(2024, 1, 1, tzinfo=UTC),
                datetime(2024, 1, 5, tzinfo=UTC),
            )

        assert len(bars) == 2
        assert float(bars[0].open) == 185.0
        assert float(bars[0].close) == 186.0
        assert float(bars[1].open) == 186.0
        assert bars[0].adjustment_basis == "split_adjusted"
        assert bars[0].adjustment_version == "alpaca-split"
        assert mock_get.call_args.kwargs["params"]["adjustment"] == "split"
        assert bars[0].provenance["provider"] == "alpaca"

    @pytest.mark.parametrize(
        "rows",
        [
            [{"t": "2024-01-02T05:00:00Z", "o": 185.0}],
            [{"t": "2024-01-02T05:00:00Z", "o": 185.0, "h": 187.0, "l": 184.0, "c": "NaN"}],
            ["not-a-bar"],
        ],
    )
    def test_fetch_ohlcv_rejects_malformed_or_non_finite_rows(self, rows):
        provider = AlpacaProvider()
        response = MagicMock()
        response.json.return_value = {"bars": {"AAPL": rows}, "next_page_token": None}
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.alpaca.settings") as configured,
            patch("app.providers.alpaca.httpx.get", return_value=response),
        ):
            configured.ALPACA_API_KEY = "key"
            configured.ALPACA_SECRET_KEY = "secret"
            configured.ALPACA_DATA_FEED = "iex"
            with pytest.raises(ProviderResponseError, match="Alpaca returned"):
                provider.fetch_ohlcv(
                    "AAPL",
                    Timeframe.D1,
                    datetime(2024, 1, 1, tzinfo=UTC),
                    datetime(2024, 1, 5, tzinfo=UTC),
                )

    def test_fetch_ohlcv_rejects_invalid_pagination_token(self):
        provider = AlpacaProvider()
        response = MagicMock()
        response.json.return_value = {
            "bars": {"AAPL": []},
            "next_page_token": {"unexpected": "object"},
        }
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.alpaca.settings") as configured,
            patch("app.providers.alpaca.httpx.get", return_value=response),
        ):
            configured.ALPACA_API_KEY = "key"
            configured.ALPACA_SECRET_KEY = "secret"
            configured.ALPACA_DATA_FEED = "iex"
            with pytest.raises(ProviderResponseError, match="pagination token"):
                provider.fetch_ohlcv(
                    "AAPL",
                    Timeframe.D1,
                    datetime(2024, 1, 1, tzinfo=UTC),
                    datetime(2024, 1, 5, tzinfo=UTC),
                )

    def test_fetch_ohlcv_rejects_repeated_pagination_token(self):
        provider = AlpacaProvider()
        response = MagicMock()
        response.json.side_effect = [
            {"bars": {"AAPL": []}, "next_page_token": "same-token"},
            {"bars": {"AAPL": []}, "next_page_token": "same-token"},
        ]
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.alpaca.settings") as configured,
            patch("app.providers.alpaca.httpx.get", return_value=response),
        ):
            configured.ALPACA_API_KEY = "key"
            configured.ALPACA_SECRET_KEY = "secret"
            configured.ALPACA_DATA_FEED = "iex"
            with pytest.raises(ProviderResponseError, match="repeated pagination token"):
                provider.fetch_ohlcv(
                    "AAPL",
                    Timeframe.D1,
                    datetime(2024, 1, 1, tzinfo=UTC),
                    datetime(2024, 1, 5, tzinfo=UTC),
                )

    @pytest.mark.parametrize("field", ["adjustment_factor", "adjustmentFactor"])
    def test_corporate_actions_parse_only_the_recognized_explicit_factor(self, field):
        events = _parse_corporate_action_events(
            {"cash_dividends": [{"ex_date": "2025-01-02", "rate": "0.25", field: "0.9975"}]},
            "AAPL",
            datetime(2025, 1, 3, tzinfo=UTC),
        )

        assert [event.adjustment_factor for event in events] == [Decimal("0.9975")]

    def test_corporate_actions_do_not_infer_factor_from_dividend_rate(self):
        events = _parse_corporate_action_events(
            {"cash_dividends": [{"ex_date": "2025-01-02", "rate": "0.25"}]},
            "AAPL",
            datetime(2025, 1, 3, tzinfo=UTC),
        )

        assert events
        assert all(event.dividend_amount == Decimal("0.25") for event in events)
        assert all(event.adjustment_factor is None for event in events)

    @pytest.mark.parametrize(
        "actions,match",
        [
            ({"forward_splits": "not-an-array"}, "invalid forward_splits"),
            ({"reverse_splits": [{"ex_date": "not-a-date"}]}, "reverse split"),
            ({"cash_dividends": [{"ex_date": "2024-01-02", "rate": "NaN"}]}, "cash-dividend"),
            (
                {"cash_dividends": [{"ex_date": "2024-01-02", "adjustment_factor": "0"}]},
                "invalid adjustment factor",
            ),
            (
                {"cash_dividends": [{"ex_date": "2024-01-02", "adjustment_factor": "-0.1"}]},
                "invalid adjustment factor",
            ),
            (
                {"cash_dividends": [{"ex_date": "2024-01-02", "adjustment_factor": "NaN"}]},
                "invalid adjustment factor",
            ),
            (
                {"cash_dividends": [{"ex_date": "2024-01-02", "adjustmentFactor": "bad"}]},
                "invalid adjustment factor",
            ),
            (
                {
                    "cash_dividends": [
                        {
                            "ex_date": "2024-01-02",
                            "adjustment_factor": "0.9975",
                            "adjustmentFactor": "0.99",
                        }
                    ]
                },
                "conflicting adjustment factors",
            ),
            ({"cash_dividends": [{"rate": "1"}]}, "cash dividend without"),
        ],
    )
    def test_corporate_actions_reject_malformed_collections_and_rows(self, actions, match):
        response = MagicMock()
        response.json.return_value = {"corporate_actions": actions}
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.alpaca.settings") as configured,
            patch("app.providers.alpaca.httpx.get", return_value=response),
        ):
            configured.ALPACA_API_KEY = "key"
            configured.ALPACA_SECRET_KEY = "secret"
            with pytest.raises(ProviderResponseError, match=match):
                AlpacaProvider().fetch_instrument_events("AAPL")

    def test_corporate_actions_use_current_v1_endpoint_and_follow_page_tokens(self):
        responses = []
        for payload in (
            {
                "corporate_actions": {
                    "cash_dividends": [
                        {
                            "id": "div-1",
                            "ex_date": "2025-01-02",
                            "payable_date": "2025-01-10",
                            "rate": 0.25,
                            "adjustment_factor": "0.9975",
                        }
                    ]
                },
                "next_page_token": "next-page",
            },
            {
                "corporate_actions": {
                    "forward_splits": [
                        {
                            "id": "split-1",
                            "ex_date": "2025-02-03",
                            "new_rate": 2,
                            "old_rate": 1,
                        }
                    ]
                },
                "next_page_token": None,
            },
        ):
            response = MagicMock()
            response.json.return_value = payload
            response.raise_for_status.return_value = None
            responses.append(response)
        with (
            patch("app.providers.alpaca.settings") as configured,
            patch("app.providers.alpaca.httpx.get", side_effect=responses) as get,
        ):
            configured.ALPACA_API_KEY = "key"
            configured.ALPACA_SECRET_KEY = "secret"
            configured.ALPACA_CORPORATE_ACTIONS_MAX_PAGES = 0
            events = AlpacaProvider().fetch_instrument_events("AAPL")

        assert [event.event_type.value for event in events] == [
            "ex_dividend",
            "dividend",
            "split",
        ]
        assert events[1].event_time.date() == date(2025, 1, 10)
        assert events[0].adjustment_factor == Decimal("0.9975")
        assert events[1].adjustment_factor == Decimal("0.9975")
        assert get.call_count == 2
        assert get.call_args_list[0].args[0] == "https://data.alpaca.markets/v1/corporate-actions"
        assert get.call_args_list[0].kwargs["params"]["symbols"] == "AAPL"
        assert get.call_args_list[0].kwargs["params"]["types"] == (
            "forward_split,reverse_split,unit_split,cash_dividend,stock_dividend,"
            "spin_off,cash_merger,stock_merger,stock_and_cash_merger,redemption,"
            "name_change,worthless_removal,rights_distribution,partial_call,"
            "reorganization,capital_gains_distribution"
        )
        assert get.call_args_list[0].kwargs["params"]["limit"] == 1000
        assert get.call_args_list[1].kwargs["params"]["page_token"] == "next-page"

    def test_corporate_actions_follow_all_pages_even_when_local_bound_is_one(self):
        responses = []
        for payload in (
            {
                "corporate_actions": {"cash_dividends": []},
                "next_page_token": "next-page",
            },
            {"corporate_actions": {"cash_dividends": []}, "next_page_token": None},
        ):
            response = MagicMock()
            response.json.return_value = payload
            response.raise_for_status.return_value = None
            responses.append(response)
        with (
            patch("app.providers.alpaca.settings") as configured,
            patch("app.providers.alpaca.httpx.get", side_effect=responses) as get,
        ):
            configured.ALPACA_API_KEY = "key"
            configured.ALPACA_SECRET_KEY = "secret"
            configured.ALPACA_CORPORATE_ACTIONS_MAX_PAGES = 1
            events = AlpacaProvider().fetch_instrument_events("AAPL")

        assert events == []
        assert get.call_count == 2

    def test_corporate_actions_rejects_repeated_pagination_cycle(self):
        responses = []
        for token in ("page-a", "page-b", "page-a"):
            response = MagicMock()
            response.json.return_value = {
                "corporate_actions": {"cash_dividends": []},
                "next_page_token": token,
            }
            response.raise_for_status.return_value = None
            responses.append(response)
        with (
            patch("app.providers.alpaca.settings") as configured,
            patch("app.providers.alpaca.httpx.get", side_effect=responses) as get,
        ):
            configured.ALPACA_API_KEY = "key"
            configured.ALPACA_SECRET_KEY = "secret"
            configured.ALPACA_CORPORATE_ACTIONS_MAX_PAGES = 0
            with pytest.raises(
                ProviderResponseError,
                match="repeated corporate-actions pagination token",
            ):
                AlpacaProvider().fetch_instrument_events("AAPL")

        assert get.call_count == 3


# ── Binance symbol helpers ────────────────────────────────────────────────────


class TestBinanceSymbolHelpers:
    @pytest.mark.parametrize(
        "symbol,expected",
        [
            ("BTC-USD", "BTCUSDT"),
            ("ETH-USD", "ETHUSDT"),
            ("SOL-USD", "SOLUSDT"),
        ],
    )
    def test_to_binance(self, symbol, expected):
        assert _to_binance(symbol) == expected

    @pytest.mark.parametrize("symbol", ["AAPL", "BTC-ETH", "BTCUSD"])
    def test_to_binance_returns_none_for_non_usd_pairs(self, symbol):
        assert _to_binance(symbol) is None

    @pytest.mark.parametrize(
        "binance_sym,expected",
        [
            ("BTCUSDT", "BTC-USD"),
            ("ETHUSDT", "ETH-USD"),
            ("SOLUSDT", "SOL-USD"),
        ],
    )
    def test_from_binance(self, binance_sym, expected):
        assert _from_binance(binance_sym) == expected

    def test_fetch_ohlcv_returns_empty_for_non_crypto(self):
        provider = BinanceProvider()
        bars = provider.fetch_ohlcv(
            "AAPL",
            Timeframe.D1,
            datetime(2024, 1, 1, tzinfo=UTC),
            datetime(2024, 1, 5, tzinfo=UTC),
            adjusted=False,
        )
        assert bars == []

    def test_discovery_returns_empty_for_non_crypto_type(self):
        provider = BinanceProvider()
        result = provider.discover_universe_page("EQUITY", 0)
        assert result == {"total": 0, "quotes": []}

    def test_supported_discovery_types(self):
        assert BinanceProvider().supported_discovery_types() == ["CRYPTOCURRENCY"]

    def test_adjusted_history_is_rejected_before_transport(self):
        provider = BinanceProvider()
        with patch("app.providers.binance.httpx.get") as get:
            with pytest.raises(ProviderResponseError, match="candles are raw"):
                provider.fetch_ohlcv(
                    "BTC-USD",
                    Timeframe.D1,
                    datetime(2024, 1, 1, tzinfo=UTC),
                    datetime(2024, 1, 2, tzinfo=UTC),
                    adjusted=True,
                )
        get.assert_not_called()

    def test_account_usage_parses_native_weight_header(self):
        response = httpx.Response(
            200,
            json={"serverTime": 1_726_000_000_000},
            headers={"X-MBX-USED-WEIGHT-1M": "37"},
            request=httpx.Request("GET", "https://api.binance.com/api/v3/time"),
        )
        with patch("app.providers.binance.httpx.get", return_value=response) as get:
            usage = BinanceProvider().fetch_account_usage()

        get.assert_called_once_with("https://api.binance.com/api/v3/time", timeout=10)
        assert usage.provider == "binance"
        assert usage.unit == "weight"
        assert usage.limit == 6000
        assert usage.remaining == 5963
        assert usage.consumed == 37
        assert usage.reset_at is not None and usage.reset_at.tzinfo is not None
        assert usage.dimensions[0].name == "request_weight_per_minute"
        assert usage.raw_payload == {"serverTime": 1_726_000_000_000}
        assert usage.response_headers["x-mbx-used-weight-1m"] == "37"

    def test_account_usage_rejects_missing_native_weight_header(self):
        response = httpx.Response(
            200,
            json={"serverTime": 1_726_000_000_000},
            request=httpx.Request("GET", "https://api.binance.com/api/v3/time"),
        )
        with patch("app.providers.binance.httpx.get", return_value=response):
            with pytest.raises(ProviderResponseError, match="USED-WEIGHT-1M"):
                BinanceProvider().fetch_account_usage()


# ── Binance OHLCV bar parsing ─────────────────────────────────────────────────


class TestBinanceOHLCVParsing:
    def test_fetch_ohlcv_parses_klines(self):
        provider = BinanceProvider()
        # klines format: [open_time_ms, open, high, low, close, volume, close_time_ms, ...]
        start_ms = int(datetime(2024, 1, 2, tzinfo=UTC).timestamp() * 1000)
        fake_klines = [
            [start_ms, "42000.0", "43000.0", "41000.0", "42500.0", "1000.5", start_ms + 86399999],
        ]
        mock_resp = MagicMock()
        mock_resp.json.return_value = fake_klines
        mock_resp.raise_for_status.return_value = None

        with patch("app.providers.binance.httpx.get", return_value=mock_resp) as get:
            bars = provider.fetch_ohlcv(
                "BTC-USD",
                Timeframe.D1,
                datetime(2024, 1, 2, tzinfo=UTC),
                datetime(2024, 1, 3, tzinfo=UTC),
                adjusted=False,
            )

        get.assert_called_once()
        assert len(bars) == 1
        assert float(bars[0].open) == 42000.0
        assert float(bars[0].close) == 42500.0
        assert bars[0].adjustment_basis == "raw"
        assert bars[0].adjustment_version == "provider-native"
        assert bars[0].provenance["provider"] == "binance"

    def test_fetch_ohlcv_continues_after_a_full_page_without_dropping_rows(self):
        provider = BinanceProvider()
        start = datetime(2024, 1, 1, tzinfo=UTC)
        start_ms = int(start.timestamp() * 1000)
        daily_ms = 86_400_000

        def kline(open_ms):
            return [open_ms, "1", "2", "1", "1.5", "10", open_ms + daily_ms - 1]

        pages = [
            [kline(start_ms + index * daily_ms) for index in range(1000)],
            [kline(start_ms + 1000 * daily_ms)],
        ]
        responses = []
        for page in pages:
            response = MagicMock()
            response.json.return_value = page
            response.raise_for_status.return_value = None
            responses.append(response)

        with patch("app.providers.binance.httpx.get", side_effect=responses) as get:
            bars = provider.fetch_ohlcv(
                "BTC-USD",
                Timeframe.D1,
                start,
                start + timedelta(days=1001),
                adjusted=False,
            )

        assert get.call_count == 2
        assert len(bars) == 1001
        assert bars[0].ts == start
        assert bars[-1].ts == start + timedelta(days=1000)

    def test_transport_failure_is_typed(self):
        failure = httpx.ConnectError(
            "connection failed",
            request=httpx.Request("GET", "https://api.binance.com/api/v3/klines"),
        )
        with patch("app.providers.binance.httpx.get", side_effect=failure):
            with pytest.raises(ProviderResponseError) as exc_info:
                BinanceProvider().fetch_ohlcv(
                    "BTC-USD",
                    Timeframe.D1,
                    datetime(2024, 1, 2, tzinfo=UTC),
                    datetime(2024, 1, 3, tzinfo=UTC),
                    adjusted=False,
                )
        assert exc_info.value.provider_name == "binance"

    def test_malformed_klines_payload_is_typed(self):
        mock_resp = MagicMock()
        mock_resp.json.side_effect = ValueError("not json")
        mock_resp.raise_for_status.return_value = None
        with patch("app.providers.binance.httpx.get", return_value=mock_resp):
            with pytest.raises(ProviderResponseError) as exc_info:
                BinanceProvider().fetch_ohlcv(
                    "BTC-USD",
                    Timeframe.D1,
                    datetime(2024, 1, 2, tzinfo=UTC),
                    datetime(2024, 1, 3, tzinfo=UTC),
                    adjusted=False,
                )
        assert exc_info.value.provider_name == "binance"

    @pytest.mark.parametrize(
        "row",
        [
            {"open_time": 1704153600000},
            [1704153600000, "1", "2"],
            [1704153600000, "NaN", "2", "1", "1.5", "10"],
        ],
    )
    def test_malformed_klines_rows_are_typed(self, row):
        response = MagicMock()
        response.json.return_value = [row]
        response.raise_for_status.return_value = None
        with patch("app.providers.binance.httpx.get", return_value=response):
            with pytest.raises(ProviderResponseError) as exc_info:
                BinanceProvider().fetch_ohlcv(
                    "BTC-USD",
                    Timeframe.D1,
                    datetime(2024, 1, 2, tzinfo=UTC),
                    datetime(2024, 1, 3, tzinfo=UTC),
                    adjusted=False,
                )
        assert exc_info.value.provider_name == "binance"

    def test_non_progressing_klines_page_is_typed(self):
        start_ms = int(datetime(2024, 1, 2, tzinfo=UTC).timestamp() * 1000)
        response = MagicMock()
        response.json.return_value = [
            [start_ms, "1", "2", "1", "1.5", "10"],
            [start_ms, "1", "2", "1", "1.5", "10"],
        ]
        response.raise_for_status.return_value = None
        with patch("app.providers.binance.httpx.get", return_value=response):
            with pytest.raises(ProviderResponseError, match="not increasing"):
                BinanceProvider().fetch_ohlcv(
                    "BTC-USD",
                    Timeframe.D1,
                    datetime(2024, 1, 2, tzinfo=UTC),
                    datetime(2024, 1, 3, tzinfo=UTC),
                    adjusted=False,
                )

    def test_rate_limit_http_is_typed(self):
        response = httpx.Response(
            429,
            headers={"Retry-After": "2"},
            request=httpx.Request("GET", "https://api.binance.com/api/v3/klines"),
        )
        with patch("app.providers.binance.httpx.get", return_value=response):
            with pytest.raises(ProviderRateLimitError) as exc_info:
                BinanceProvider().fetch_ohlcv(
                    "BTC-USD",
                    Timeframe.D1,
                    datetime(2024, 1, 2, tzinfo=UTC),
                    datetime(2024, 1, 3, tzinfo=UTC),
                    adjusted=False,
                )
        assert exc_info.value.provider_name == "binance"
        assert exc_info.value.status_code == 429

    def test_malformed_exchange_info_payload_is_typed(self):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"symbols": {}}
        mock_resp.raise_for_status.return_value = None
        with patch("app.providers.binance.httpx.get", return_value=mock_resp):
            with pytest.raises(ProviderResponseError) as exc_info:
                BinanceProvider().discover_universe_page("CRYPTOCURRENCY", 0)
        assert exc_info.value.provider_name == "binance"

    def test_malformed_exchange_info_rows_are_typed(self):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"symbols": [{"symbol": "BTCUSDT", "quoteAsset": "USDT"}]}
        mock_resp.raise_for_status.return_value = None
        with patch("app.providers.binance.httpx.get", return_value=mock_resp):
            with pytest.raises(ProviderResponseError, match="invalid baseAsset"):
                BinanceProvider().discover_universe_page("CRYPTOCURRENCY", 0)

    def test_malformed_ticker_payload_is_typed(self):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"price": "Infinity"}
        mock_resp.raise_for_status.return_value = None
        with patch("app.providers.binance.httpx.get", return_value=mock_resp):
            with pytest.raises(ProviderResponseError, match="non-finite"):
                BinanceProvider().get_current_price("BTC-USD")

    def test_historical_weight_estimate_rounds_up_per_1000_candle_page(self):
        start = datetime(2024, 1, 1, tzinfo=UTC)
        end = start + timedelta(days=1001)
        assert estimate_ohlcv_request_weight(Timeframe.D1, start, end) == 4
        # Binance endTime is inclusive, so an exact 1,000-interval span can
        # include 1,001 candle opens and needs a second page reservation.
        assert estimate_ohlcv_request_weight(Timeframe.D1, start, start + timedelta(days=1000)) == 4
        assert estimate_ohlcv_request_weight(Timeframe.D1, start, start + timedelta(days=30)) == 2
        assert estimate_latest_ohlcv_request_weight(Timeframe.D1, 1001) == 4
        assert estimate_latest_ohlcv_request_weight(Timeframe.M1, 1000) == 6


# ── Coinbase/Kraken paginated OHLCV ──────────────────────────────────────────


class TestCryptoOHLCVPagination:
    @pytest.fixture(autouse=True)
    def allow_coinbase_fixture_transport(self, monkeypatch):
        monkeypatch.setattr(
            "app.providers.crypto_market_data.coinbase_market_data_use_authority_missing",
            lambda: [],
        )
        monkeypatch.setattr(
            "app.providers.crypto_market_data.kraken_market_data_use_authority_missing",
            lambda: [],
        )

    def test_coinbase_requires_written_authority_before_transport(self, monkeypatch):
        monkeypatch.setattr(
            "app.providers.crypto_market_data.coinbase_market_data_use_authority_missing",
            lambda: ["COINBASE_MARKET_DATA_USE_AUTHORIZED"],
        )
        with patch("app.providers.crypto_market_data.httpx.get") as get:
            with pytest.raises(ProviderNotConfiguredError, match="written authority"):
                CoinbaseProvider().get_current_price("BTC-USD")
        get.assert_not_called()

    def test_kraken_requires_written_authority_before_transport(self, monkeypatch):
        monkeypatch.setattr(
            "app.providers.crypto_market_data.kraken_market_data_use_authority_missing",
            lambda: ["KRAKEN_MARKET_DATA_USE_AUTHORIZED"],
        )
        with patch("app.providers.crypto_market_data.httpx.get") as get:
            with pytest.raises(ProviderNotConfiguredError, match="written authority"):
                KrakenProvider().get_current_price("BTC-USD")
        get.assert_not_called()

    @pytest.mark.parametrize("provider", [CoinbaseProvider(), KrakenProvider()])
    def test_adjusted_history_is_rejected_before_transport(self, provider):
        with patch("app.providers.crypto_market_data.httpx.get") as get:
            with pytest.raises(ProviderResponseError, match="exchange candles are raw"):
                provider.fetch_ohlcv(
                    "BTC-USD",
                    Timeframe.D1,
                    datetime(2024, 1, 1, tzinfo=UTC),
                    datetime(2024, 1, 2, tzinfo=UTC),
                    adjusted=True,
                )
        get.assert_not_called()

    @pytest.mark.parametrize("provider_name", ["coinbase", "kraken"])
    def test_http_capacity_failure_is_typed(self, provider_name):
        response = httpx.Response(
            429,
            json={"error": "too many requests"},
            headers={"Retry-After": "2", "X-RateLimit-Limit": "15"},
            request=httpx.Request("GET", "https://provider.example"),
        )
        provider = CoinbaseProvider() if provider_name == "coinbase" else KrakenProvider()
        with patch("app.providers.crypto_market_data.httpx.get", return_value=response):
            with pytest.raises(ProviderRateLimitError) as exc_info:
                provider.get_current_price("BTC-USD")
        assert exc_info.value.provider_name == provider_name
        assert exc_info.value.status_code == 429
        assert exc_info.value.headers == {
            "retry-after": "2",
            "x-ratelimit-limit": "15",
        }
        assert exc_info.value.retry_at is not None

    @pytest.mark.parametrize("provider", [CoinbaseProvider(), KrakenProvider()])
    def test_unsupported_crypto_timeframe_is_typed(self, provider):
        start = datetime(2024, 1, 1, tzinfo=UTC)
        with pytest.raises(ProviderResponseError, match="unsupported crypto timeframe"):
            provider.fetch_ohlcv(
                "BTC-USD", Timeframe.MN, start, start + timedelta(days=1), adjusted=False
            )

    def test_coinbase_transport_failure_is_typed(self):
        failure = httpx.ConnectError(
            "connection failed",
            request=httpx.Request(
                "GET", "https://api.exchange.coinbase.com/products/BTC-USD/ticker"
            ),
        )
        with patch("app.providers.crypto_market_data.httpx.get", side_effect=failure):
            with pytest.raises(ProviderResponseError) as exc_info:
                CoinbaseProvider().get_current_price("BTC-USD")
        assert exc_info.value.provider_name == "coinbase"

    def test_kraken_invalid_json_is_typed(self):
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.status_code = 200
        response.json.side_effect = ValueError("malformed payload")
        with patch("app.providers.crypto_market_data.httpx.get", return_value=response):
            with pytest.raises(ProviderResponseError) as exc_info:
                KrakenProvider().get_current_price("BTC-USD")
        assert exc_info.value.provider_name == "kraken"

    def test_coinbase_history_pages_300_candle_ranges(self):
        provider = CoinbaseProvider()
        start = datetime(2024, 1, 1, tzinfo=UTC)
        end = start + timedelta(minutes=301)
        first = [[start.timestamp(), "1", "2", "1.5", "1.75", "10"]]
        second_ts = start + timedelta(minutes=300)
        second = [[second_ts.timestamp(), "2", "3", "2.5", "2.75", "20"]]
        responses = [
            httpx.Response(
                200,
                json=first,
                request=httpx.Request("GET", "https://api.exchange.coinbase.com"),
            ),
            httpx.Response(
                200,
                json=second,
                request=httpx.Request("GET", "https://api.exchange.coinbase.com"),
            ),
        ]
        with patch("app.providers.crypto_market_data.httpx.get", side_effect=responses) as get:
            bars = provider.fetch_ohlcv("BTC-USD", Timeframe.M1, start, end, adjusted=False)

        assert get.call_count == 2
        assert [bar.ts for bar in bars] == [start, second_ts]
        assert all(bar.adjustment_basis == "raw" for bar in bars)
        assert all(bar.provenance["provider"] == "coinbase" for bar in bars)
        assert estimate_coinbase_ohlcv_request_count(Timeframe.M1, start, end) == 2
        assert estimate_coinbase_latest_ohlcv_request_count(Timeframe.M1, 301) == 2

    def test_kraken_refuses_history_beyond_rest_retention_without_transport(self):
        provider = KrakenProvider()
        start = datetime(2024, 1, 1, tzinfo=UTC)
        end = start + timedelta(minutes=722)
        capped_rows = [
            [
                (start + timedelta(minutes=index)).timestamp(),
                "1",
                "2",
                "1.5",
                "1.75",
                "1.7",
                "10",
            ]
            for index in range(2, 722)
        ]
        response = httpx.Response(
            200,
            json={"result": {"XXBTZUSD": capped_rows, "last": int(end.timestamp())}},
            request=httpx.Request("GET", "https://api.kraken.com/0/public/OHLC"),
        )
        with patch("app.providers.crypto_market_data.httpx.get", return_value=response) as get:
            with pytest.raises(ProviderResponseError, match="refusing incomplete history"):
                provider.fetch_ohlcv("BTC-USD", Timeframe.M1, start, end, adjusted=False)

        get.assert_called_once()
        assert estimate_kraken_ohlcv_request_count(Timeframe.M1, start, end) == 2
        assert estimate_kraken_latest_ohlcv_request_count(Timeframe.M1, 721) == 2

    def test_kraken_recent_history_fits_one_rest_request(self):
        provider = KrakenProvider()
        start = datetime(2024, 1, 1, tzinfo=UTC)
        row = [start.timestamp(), "1", "2", "1.5", "1.75", "1.7", "10"]
        response = httpx.Response(
            200,
            json={
                "result": {
                    "XXBTZUSD": [row],
                    "last": int((start + timedelta(minutes=719)).timestamp()),
                }
            },
            request=httpx.Request("GET", "https://api.kraken.com/0/public/OHLC"),
        )
        with patch("app.providers.crypto_market_data.httpx.get", return_value=response) as get:
            bars = provider.fetch_ohlcv(
                "BTC-USD", Timeframe.M1, start, start + timedelta(minutes=720), adjusted=False
            )

        get.assert_called_once()
        assert [bar.ts for bar in bars] == [start]
        assert bars[0].adjustment_basis == "raw"
        assert bars[0].provenance["provider"] == "kraken"
        assert (
            estimate_kraken_ohlcv_request_count(Timeframe.M1, start, start + timedelta(minutes=720))
            == 1
        )
        assert estimate_kraken_latest_ohlcv_request_count(Timeframe.M1, 720) == 1

    def test_coinbase_malformed_candle_rows_are_typed(self):
        start = datetime(2024, 1, 1, tzinfo=UTC)
        response = httpx.Response(
            200,
            json=[[start.timestamp(), "1"]],
            request=httpx.Request("GET", "https://api.exchange.coinbase.com"),
        )
        with patch("app.providers.crypto_market_data.httpx.get", return_value=response):
            with pytest.raises(ProviderResponseError) as exc_info:
                CoinbaseProvider().fetch_ohlcv(
                    "BTC-USD", Timeframe.M1, start, start + timedelta(minutes=1), adjusted=False
                )
        assert exc_info.value.provider_name == "coinbase"

    def test_kraken_malformed_candle_rows_are_typed(self):
        start = datetime(2024, 1, 1, tzinfo=UTC)
        response = httpx.Response(
            200,
            json={"result": {"XXBTZUSD": [[start.timestamp(), "1"]], "last": 1}},
            request=httpx.Request("GET", "https://api.kraken.com/0/public/OHLC"),
        )
        with patch("app.providers.crypto_market_data.httpx.get", return_value=response):
            with pytest.raises(ProviderResponseError) as exc_info:
                KrakenProvider().fetch_ohlcv(
                    "BTC-USD", Timeframe.M1, start, start + timedelta(minutes=1), adjusted=False
                )
        assert exc_info.value.provider_name == "kraken"

    def test_crypto_invalid_ticker_shapes_are_typed(self):
        coinbase_response = httpx.Response(
            200,
            json={"price": "not-a-number"},
            request=httpx.Request("GET", "https://api.exchange.coinbase.com"),
        )
        with patch("app.providers.crypto_market_data.httpx.get", return_value=coinbase_response):
            with pytest.raises(ProviderResponseError):
                CoinbaseProvider().get_current_price("BTC-USD")

        kraken_response = httpx.Response(
            200,
            json={"result": {}},
            request=httpx.Request("GET", "https://api.kraken.com/0/public/Ticker"),
        )
        with patch("app.providers.crypto_market_data.httpx.get", return_value=kraken_response):
            with pytest.raises(ProviderResponseError):
                KrakenProvider().get_current_price("BTC-USD")

    @pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
    def test_crypto_nonfinite_candle_values_are_typed(self, value):
        start = datetime(2024, 1, 1, tzinfo=UTC)
        response = httpx.Response(
            200,
            json=[[start.timestamp(), value, "2", "1.5", "1.75", "10"]],
            request=httpx.Request("GET", "https://api.exchange.coinbase.com"),
        )
        with patch("app.providers.crypto_market_data.httpx.get", return_value=response):
            with pytest.raises(ProviderResponseError):
                CoinbaseProvider().fetch_ohlcv(
                    "BTC-USD", Timeframe.M1, start, start + timedelta(minutes=1), adjusted=False
                )

    def test_crypto_out_of_range_candle_timestamp_is_typed(self):
        start = datetime(2024, 1, 1, tzinfo=UTC)
        response = httpx.Response(
            200,
            json=[["1e300", "1", "2", "1.5", "1.75", "10"]],
            request=httpx.Request("GET", "https://api.exchange.coinbase.com"),
        )
        with patch("app.providers.crypto_market_data.httpx.get", return_value=response):
            with pytest.raises(ProviderResponseError):
                CoinbaseProvider().fetch_ohlcv(
                    "BTC-USD", Timeframe.M1, start, start + timedelta(minutes=1), adjusted=False
                )

    def test_crypto_directory_rows_are_typed(self):
        coinbase_response = httpx.Response(
            200,
            json=[{"id": "BTC-USD"}, "invalid"],
            request=httpx.Request("GET", "https://api.exchange.coinbase.com/products"),
        )
        with patch("app.providers.crypto_market_data.httpx.get", return_value=coinbase_response):
            with pytest.raises(ProviderResponseError):
                CoinbaseProvider().discover_universe_page("CRYPTOCURRENCY", 0)

        kraken_response = httpx.Response(
            200,
            json={"result": {"XXBTZUSD": "invalid"}},
            request=httpx.Request("GET", "https://api.kraken.com/0/public/AssetPairs"),
        )
        with patch("app.providers.crypto_market_data.httpx.get", return_value=kraken_response):
            with pytest.raises(ProviderResponseError):
                KrakenProvider().discover_universe_page("CRYPTOCURRENCY", 0)

    def test_kraken_discovery_uses_display_pair_without_erasing_internal_x(self):
        products = {
            "ARUSD": {
                "base": "AR",
                "quote": "ZUSD",
                "altname": "ARUSD",
                "wsname": "AR/USD",
            },
            "ARXUSD": {
                "base": "ARX",
                "quote": "ZUSD",
                "altname": "ARXUSD",
                "wsname": "ARX/USD",
            },
        }
        for index in range(498):
            code = f"COIN{index}"
            products[f"{code}USD"] = {
                "base": code,
                "quote": "ZUSD",
                "altname": f"{code}USD",
                "wsname": f"{code}/USD",
            }
        products["LASTUSD"] = {
            "base": "LAST",
            "quote": "ZUSD",
            "altname": "LASTUSD",
            "wsname": "LAST/USD",
        }
        response = httpx.Response(
            200,
            json={"error": [], "result": products},
            request=httpx.Request("GET", "https://api.kraken.com/0/public/AssetPairs"),
        )
        with patch("app.providers.crypto_market_data.httpx.get", return_value=response):
            provider = KrakenProvider()
            first = provider.discover_universe_page("CRYPTOCURRENCY", 0)
            last = provider.discover_universe_page("CRYPTOCURRENCY", 500)

        assert first["total"] == 501
        assert first["next_offset"] == 500
        assert first["complete"] is False
        assert [first["quotes"][index]["symbol"] for index in range(2)] == [
            "AR-USD",
            "ARX-USD",
        ]
        assert first["quotes"][1]["source_record"] == products["ARXUSD"]
        assert last["quotes"][0]["symbol"] == "LAST-USD"
        assert last["next_offset"] is None
        assert last["complete"] is True

    def test_crypto_directory_missing_identity_is_typed(self):
        coinbase_response = httpx.Response(
            200,
            json=[{"quote_currency": "USD", "status": "online", "id": "BTC-USD"}],
            request=httpx.Request("GET", "https://api.exchange.coinbase.com/products"),
        )
        with patch("app.providers.crypto_market_data.httpx.get", return_value=coinbase_response):
            with pytest.raises(ProviderResponseError, match="incomplete product identity"):
                CoinbaseProvider().discover_universe_page("CRYPTOCURRENCY", 0)

        kraken_response = httpx.Response(
            200,
            json={"result": {"XXBTZUSD": {"quote": "ZUSD", "wsname": "XBT/USD"}}},
            request=httpx.Request("GET", "https://api.kraken.com/0/public/AssetPairs"),
        )
        with patch("app.providers.crypto_market_data.httpx.get", return_value=kraken_response):
            with pytest.raises(ProviderResponseError, match="incomplete asset-pair identity"):
                KrakenProvider().discover_universe_page("CRYPTOCURRENCY", 0)


# ── Bitstamp public market data ─────────────────────────────────────────────


def _bitstamp_response(payload, status: int = 200, url: str = "https://www.bitstamp.net/api/v2"):
    return httpx.Response(status, json=payload, request=httpx.Request("GET", url))


def _bitstamp_candle(ts: datetime, close: str = "1.75") -> dict[str, str]:
    return {
        "timestamp": str(int(ts.timestamp())),
        "open": "1.5",
        "high": "2",
        "low": "1",
        "close": close,
        "volume": "10",
    }


def _bitstamp_market(
    base: str,
    counter: str = "USD",
    *,
    market_type: str = "SPOT",
    trading: str = "Enabled",
    symbol: str | None = None,
) -> dict[str, str]:
    market_symbol = symbol or f"{base}{counter}".lower()
    return {
        "name": f"{base}/{counter}",
        "market_symbol": market_symbol,
        "base_currency": base,
        "counter_currency": counter,
        "trading": trading,
        "market_type": market_type,
    }


class TestBitstampProvider:
    @pytest.fixture(autouse=True)
    def allow_bitstamp_fixture_transport(self, monkeypatch):
        monkeypatch.setattr(
            "app.providers.crypto_market_data.bitstamp_market_data_use_authority_missing",
            lambda: [],
        )

    def test_requires_written_authority_before_transport(self, monkeypatch):
        monkeypatch.setattr(
            "app.providers.crypto_market_data.bitstamp_market_data_use_authority_missing",
            lambda: ["BITSTAMP_MARKET_DATA_USE_AUTHORIZED"],
        )
        start = datetime(2024, 1, 1, tzinfo=UTC)
        with patch("app.providers.crypto_market_data.httpx.get") as get:
            with pytest.raises(ProviderNotConfiguredError, match="written authority"):
                BitstampProvider().get_current_price("BTC-USD")
            with pytest.raises(ProviderNotConfiguredError, match="written authority"):
                BitstampProvider().fetch_ohlcv(
                    "BTC-USD", Timeframe.D1, start, start + timedelta(days=1), adjusted=False
                )
            with pytest.raises(ProviderNotConfiguredError, match="written authority"):
                BitstampProvider().discover_universe_page("CRYPTOCURRENCY", 0)
        get.assert_not_called()

    def test_adjusted_history_is_rejected_before_transport(self):
        with patch("app.providers.crypto_market_data.httpx.get") as get:
            with pytest.raises(ProviderResponseError, match="exchange candles are raw"):
                BitstampProvider().fetch_ohlcv(
                    "BTC-USD",
                    Timeframe.D1,
                    datetime(2024, 1, 1, tzinfo=UTC),
                    datetime(2024, 1, 2, tzinfo=UTC),
                    adjusted=True,
                )
        get.assert_not_called()

    @pytest.mark.parametrize("timeframe", [Timeframe.W1, Timeframe.MN])
    def test_timeframes_without_a_bitstamp_step_are_typed(self, timeframe):
        start = datetime(2024, 1, 1, tzinfo=UTC)
        with patch("app.providers.crypto_market_data.httpx.get") as get:
            with pytest.raises(ProviderResponseError, match="unsupported crypto timeframe"):
                BitstampProvider().fetch_ohlcv(
                    "BTC-USD", timeframe, start, start + timedelta(days=30), adjusted=False
                )
            with pytest.raises(ProviderResponseError, match="unsupported crypto timeframe"):
                BitstampProvider().fetch_latest_ohlcv("BTC-USD", timeframe, 5, adjusted=False)
        get.assert_not_called()
        assert estimate_bitstamp_ohlcv_request_count(timeframe, start, start + timedelta(1)) is None
        assert estimate_bitstamp_latest_ohlcv_request_count(timeframe, 5) is None

    @pytest.mark.parametrize(
        ("symbol", "market"),
        [
            ("BTC-USD", "btcusd"),
            ("btc/usd", "btcusd"),
            ("PAXG", "paxgusd"),
            ("eth-usdt", "ethusdt"),
        ],
    )
    def test_canonical_symbols_map_to_market_symbols(self, symbol, market):
        response = _bitstamp_response({"last": "101.5"})
        with patch("app.providers.crypto_market_data.httpx.get", return_value=response) as get:
            assert BitstampProvider().get_current_price(symbol) == 101.5
        assert get.call_args.args[0] == f"https://www.bitstamp.net/api/v2/ticker/{market}/"

    @pytest.mark.parametrize("symbol", ["", "-USD", "BTC-US D", "../BTC-USD"])
    def test_unsafe_symbols_are_rejected_before_transport(self, symbol):
        with patch("app.providers.crypto_market_data.httpx.get") as get:
            with pytest.raises(ProviderResponseError, match="unsupported Bitstamp market symbol"):
                BitstampProvider().get_current_price(symbol)
        get.assert_not_called()

    def test_history_pages_bucket_aligned_1000_candle_windows(self):
        provider = BitstampProvider()
        start = datetime(2024, 1, 1, tzinfo=UTC)
        end = start + timedelta(minutes=1001)
        second_ts = start + timedelta(minutes=1000)
        responses = [
            _bitstamp_response(
                {"data": {"pair": "BTC/USD", "ohlc": [_bitstamp_candle(start, "1.75")]}}
            ),
            _bitstamp_response(
                {"data": {"pair": "BTC/USD", "ohlc": [_bitstamp_candle(second_ts, "2.75")]}}
            ),
        ]
        with patch("app.providers.crypto_market_data.httpx.get", side_effect=responses) as get:
            bars = provider.fetch_ohlcv("BTC-USD", Timeframe.M1, start, end, adjusted=False)

        assert get.call_count == 2
        first_call, second_call = get.call_args_list
        assert first_call.args[0] == "https://www.bitstamp.net/api/v2/ohlc/btcusd/"
        assert first_call.kwargs["params"] == {
            "step": 60,
            "limit": 1000,
            "start": int(start.timestamp()),
        }
        assert second_call.kwargs["params"] == {
            "step": 60,
            "limit": 1,
            "start": int(second_ts.timestamp()),
        }
        assert all("end" not in call.kwargs["params"] for call in get.call_args_list)
        assert [bar.ts for bar in bars] == [start, second_ts]
        assert [bar.close for bar in bars] == [1.75, 2.75]
        assert all(bar.is_adjusted is False for bar in bars)
        assert all(bar.adjustment_basis == "raw" for bar in bars)
        assert all(bar.adjustment_version == "provider-native" for bar in bars)
        assert bars[0].provenance == {
            "provider": "bitstamp",
            "endpoint": "/api/v2/ohlc/btcusd/",
            "provider_symbol": "btcusd",
            "provider_payload": _bitstamp_candle(start, "1.75"),
        }
        assert estimate_bitstamp_ohlcv_request_count(Timeframe.M1, start, end) == get.call_count
        assert estimate_bitstamp_latest_ohlcv_request_count(Timeframe.M1, 1001) == 2
        assert estimate_bitstamp_latest_ohlcv_request_count(Timeframe.M1, 1000) == 1
        assert estimate_bitstamp_latest_ohlcv_request_count(Timeframe.M1, 0) == 0

    def test_unaligned_start_pages_from_its_bucket_and_filters_earlier_candles(self):
        provider = BitstampProvider()
        bucket = datetime(2024, 1, 1, tzinfo=UTC)
        start = bucket + timedelta(minutes=30)
        # 1000 days from an unaligned start spill 30 minutes past the aligned
        # 1000-candle window, so a second single-candle request is needed.
        end = start + timedelta(days=1000)
        rows = [_bitstamp_candle(bucket + timedelta(days=index)) for index in range(1000)]
        responses = [
            _bitstamp_response({"data": {"pair": "BTC/USD", "ohlc": rows}}),
            _bitstamp_response({"data": {"pair": "BTC/USD", "ohlc": []}}),
        ]
        with patch("app.providers.crypto_market_data.httpx.get", side_effect=responses) as get:
            bars = provider.fetch_ohlcv("BTC-USD", Timeframe.D1, start, end, adjusted=False)

        # The bucket containing ``start`` precedes it and is excluded; the
        # aligned 1000-day window plus the trailing partial day need two calls.
        assert get.call_count == 2
        assert get.call_args_list[0].kwargs["params"]["start"] == int(bucket.timestamp())
        assert get.call_args_list[1].kwargs["params"] == {
            "step": 86400,
            "limit": 1,
            "start": int((bucket + timedelta(days=1000)).timestamp()),
        }
        assert len(bars) == 999
        assert bars[0].ts == bucket + timedelta(days=1)
        assert estimate_bitstamp_ohlcv_request_count(Timeframe.D1, start, end) == 2
        assert estimate_bitstamp_ohlcv_request_count(Timeframe.D1, end, start) == 0

    def test_listing_gap_windows_return_no_bars(self):
        start = datetime(2010, 1, 1, tzinfo=UTC)
        response = _bitstamp_response({"data": {"pair": "BTC/USD", "ohlc": []}})
        with patch("app.providers.crypto_market_data.httpx.get", return_value=response) as get:
            bars = BitstampProvider().fetch_ohlcv(
                "BTC-USD", Timeframe.D1, start, start + timedelta(days=30), adjusted=False
            )
        assert bars == []
        get.assert_called_once()

    def test_latest_window_requests_limit_buckets_ending_with_current_candle(self, monkeypatch):
        provider = BitstampProvider()
        rows = [
            _bitstamp_candle(datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=index))
            for index in range(3)
        ]
        response = _bitstamp_response({"data": {"pair": "BTC/USD", "ohlc": rows}})
        window_start = datetime(2024, 1, 1, tzinfo=UTC)
        monkeypatch.setattr(
            provider, "latest_window_start", lambda _timeframe, _limit: window_start
        )
        with patch("app.providers.crypto_market_data.httpx.get", return_value=response) as get:
            bars = provider.fetch_latest_ohlcv("BTC-USD", Timeframe.D1, 2, adjusted=False)

        get.assert_called_once()
        assert get.call_args.kwargs["params"] == {
            "step": 86400,
            "limit": 2,
            "start": int(window_start.timestamp()),
        }
        assert [bar.ts for bar in bars] == [
            datetime(2024, 1, 1, tzinfo=UTC),
            datetime(2024, 1, 2, tzinfo=UTC),
        ]
        assert provider.fetch_latest_ohlcv("BTC-USD", Timeframe.D1, 0) == []

    def test_latest_window_start_is_bucket_aligned(self):
        start = BitstampProvider().latest_window_start(Timeframe.H1, 3)
        now = datetime.now(UTC)
        assert start.minute == 0 and start.second == 0 and start.microsecond == 0
        assert timedelta(hours=2) <= now - start < timedelta(hours=3)

    @pytest.mark.parametrize(
        "payload",
        [
            [],
            {"data": {}},
            {"data": {"ohlc": {}}},
            {"data": {"ohlc": [{"timestamp": "1704067200", "open": "1"}]}},
            {"data": {"ohlc": ["invalid"]}},
            {
                "data": {
                    "ohlc": [{**_bitstamp_candle(datetime(2024, 1, 1, tzinfo=UTC)), "high": "nan"}]
                }
            },
            {
                "data": {
                    "ohlc": [
                        {**_bitstamp_candle(datetime(2024, 1, 1, tzinfo=UTC)), "timestamp": "1e300"}
                    ]
                }
            },
        ],
    )
    def test_malformed_candle_payloads_are_typed(self, payload):
        start = datetime(2024, 1, 1, tzinfo=UTC)
        with patch(
            "app.providers.crypto_market_data.httpx.get",
            return_value=_bitstamp_response(payload),
        ):
            with pytest.raises(ProviderResponseError) as exc_info:
                BitstampProvider().fetch_ohlcv(
                    "BTC-USD", Timeframe.D1, start, start + timedelta(days=1), adjusted=False
                )
        assert exc_info.value.provider_name == "bitstamp"

    def test_validation_error_and_unknown_market_are_typed(self):
        validation = _bitstamp_response(
            {
                "code": "validation-error",
                "errors": [{"code": "validation-error", "message": "Not a valid choice."}],
            },
            status=400,
        )
        with patch("app.providers.crypto_market_data.httpx.get", return_value=validation):
            with pytest.raises(ProviderResponseError) as exc_info:
                BitstampProvider().get_current_price("BTC-USD")
        assert exc_info.value.status_code == 400

        missing = httpx.Response(
            404, request=httpx.Request("GET", "https://www.bitstamp.net/api/v2/ticker/nousd/")
        )
        with patch("app.providers.crypto_market_data.httpx.get", return_value=missing):
            with pytest.raises(ProviderResponseError) as exc_info:
                BitstampProvider().get_current_price("NO-USD")
        assert exc_info.value.status_code == 404
        assert exc_info.value.provider_name == "bitstamp"

    def test_status_error_envelope_with_http_200_is_typed(self):
        response = _bitstamp_response({"status": "error", "reason": "Invalid market"})
        with patch("app.providers.crypto_market_data.httpx.get", return_value=response):
            with pytest.raises(ProviderResponseError):
                BitstampProvider().get_current_price("BTC-USD")

    def test_http_capacity_failure_is_typed(self):
        response = httpx.Response(
            429,
            json={"status": "error"},
            headers={"Retry-After": "2"},
            request=httpx.Request("GET", "https://www.bitstamp.net/api/v2/ticker/btcusd/"),
        )
        with patch("app.providers.crypto_market_data.httpx.get", return_value=response):
            with pytest.raises(ProviderRateLimitError) as exc_info:
                BitstampProvider().get_current_price("BTC-USD")
        assert exc_info.value.provider_name == "bitstamp"
        assert exc_info.value.status_code == 429
        assert exc_info.value.retry_at is not None

    def test_transport_failure_is_typed(self):
        failure = httpx.ConnectError(
            "connection failed",
            request=httpx.Request("GET", "https://www.bitstamp.net/api/v2/ticker/btcusd/"),
        )
        with patch("app.providers.crypto_market_data.httpx.get", side_effect=failure):
            with pytest.raises(ProviderResponseError) as exc_info:
                BitstampProvider().get_current_price("BTC-USD")
        assert exc_info.value.provider_name == "bitstamp"

    @pytest.mark.parametrize("payload", [{"last": "not-a-number"}, {"last": ""}, {}, ["1"]])
    def test_invalid_ticker_shapes_are_typed(self, payload):
        with patch(
            "app.providers.crypto_market_data.httpx.get",
            return_value=_bitstamp_response(payload),
        ):
            with pytest.raises(ProviderResponseError):
                BitstampProvider().get_current_price("BTC-USD")

    def test_discovery_keeps_enabled_usd_crypto_spot_markets_only(self):
        markets = [
            _bitstamp_market("EUR"),
            _bitstamp_market("BTC"),
            _bitstamp_market("BTC", "EUR"),
            _bitstamp_market("ETH"),
            _bitstamp_market("USDC"),
            _bitstamp_market("BTC", market_type="PERPETUAL", symbol="btcusd-perp"),
            _bitstamp_market("OLD", trading="Disabled"),
            _bitstamp_market("GBP"),
        ]
        currencies = [
            {"currency": "BTC", "type": "crypto"},
            {"currency": "ETH", "type": "crypto"},
            {"currency": "USDC", "type": "crypto"},
            {"currency": "EUR", "type": "fiat"},
            {"currency": "GBP", "type": "fiat"},
            {"currency": "USD", "type": "fiat"},
        ]
        responses = [_bitstamp_response(markets), _bitstamp_response(currencies)]
        with patch("app.providers.crypto_market_data.httpx.get", side_effect=responses) as get:
            page = BitstampProvider().discover_universe_page("CRYPTOCURRENCY", 0)

        assert [call.args[0] for call in get.call_args_list] == [
            "https://www.bitstamp.net/api/v2/markets/",
            "https://www.bitstamp.net/api/v2/currencies/",
        ]
        assert page["total"] == 3
        assert page["next_offset"] is None
        assert page["complete"] is True
        assert [quote["symbol"] for quote in page["quotes"]] == ["BTC-USD", "ETH-USD", "USDC-USD"]
        assert page["quotes"][0] == {
            "symbol": "BTC-USD",
            "longName": "BTC/USD",
            "exchange": "Bitstamp",
            "quoteType": "CRYPTOCURRENCY",
            "status": "active",
            "source_record": markets[1],
        }

    def test_discovery_pages_500_quotes(self):
        markets = [_bitstamp_market(f"COIN{index}") for index in range(501)]
        currencies = [{"currency": f"COIN{index}", "type": "crypto"} for index in range(501)]
        with patch(
            "app.providers.crypto_market_data.httpx.get",
            side_effect=[
                _bitstamp_response(markets),
                _bitstamp_response(currencies),
                _bitstamp_response(markets),
                _bitstamp_response(currencies),
            ],
        ):
            provider = BitstampProvider()
            first = provider.discover_universe_page("CRYPTOCURRENCY", 0)
            last = provider.discover_universe_page("CRYPTOCURRENCY", 500)

        assert first["total"] == 501
        assert first["next_offset"] == 500
        assert first["complete"] is False
        assert len(first["quotes"]) == 500
        assert [quote["symbol"] for quote in last["quotes"]] == ["COIN500-USD"]
        assert last["next_offset"] is None
        assert last["complete"] is True

    def test_discovery_skips_other_quote_types_without_transport(self):
        with patch("app.providers.crypto_market_data.httpx.get") as get:
            assert BitstampProvider().discover_universe_page("EQUITY", 0) == {
                "total": 0,
                "quotes": [],
            }
        get.assert_not_called()
        assert BitstampProvider().supported_discovery_types() == ["CRYPTOCURRENCY"]

    @pytest.mark.parametrize(
        ("markets", "currencies", "match"),
        [
            ({"markets": []}, [], "invalid markets array"),
            ([_bitstamp_market("BTC"), "invalid"], [], "non-object market row"),
            ([_bitstamp_market("BTC")], {"currency": "BTC"}, "invalid currencies array"),
            (
                [{**_bitstamp_market("BTC"), "base_currency": ""}],
                [{"currency": "BTC", "type": "crypto"}],
                "incomplete market identity",
            ),
            (
                [_bitstamp_market("BTC", symbol="btc/usd")],
                [{"currency": "BTC", "type": "crypto"}],
                "incomplete market identity",
            ),
            (
                [_bitstamp_market("NEW")],
                [{"currency": "BTC", "type": "crypto"}],
                "unclassified market base currency",
            ),
        ],
    )
    def test_discovery_malformed_directories_are_typed(self, markets, currencies, match):
        with patch(
            "app.providers.crypto_market_data.httpx.get",
            side_effect=[_bitstamp_response(markets), _bitstamp_response(currencies)],
        ):
            with pytest.raises(ProviderResponseError, match=match):
                BitstampProvider().discover_universe_page("CRYPTOCURRENCY", 0)


def test_twelve_data_history_pages_5000_point_ranges():
    provider = TwelveDataProvider()
    start = datetime(2024, 1, 1, tzinfo=UTC)
    end = start + timedelta(days=5001)
    first = {
        "values": [
            {
                "datetime": start.isoformat(),
                "open": "1",
                "high": "2",
                "low": "1",
                "close": "1.5",
                "volume": "10",
            }
        ]
    }
    second_ts = start + timedelta(days=5000)
    second = {
        "values": [
            {
                "datetime": second_ts.isoformat(),
                "open": "2",
                "high": "3",
                "low": "2",
                "close": "2.5",
                "volume": "20",
            }
        ]
    }
    with patch.object(provider, "_get", side_effect=[first, second]) as get:
        bars = provider.fetch_ohlcv("AAPL", Timeframe.D1, start, end, adjusted=False)

    assert get.call_count == 2
    assert [bar.ts for bar in bars] == [start, second_ts]
    assert estimate_twelve_data_ohlcv_request_count(Timeframe.D1, start, end) == 2
    assert estimate_twelve_data_latest_ohlcv_request_count(Timeframe.D1, 5001) == 2


class TestTwelveDataAccountUsage:
    def test_twelve_data_usage_preserves_request_and_credit_pools_separately(self):
        provider = TwelveDataProvider()
        payload = {
            "timestamp": "2026-10-04 12:00:00",
            "current_usage": 3,
            "plan_limit": 8,
            "daily_usage": 37,
            "plan_daily_limit": 800,
            "plan_category": "Basic",
        }
        headers = {"api-credits-used": "4", "api-credits-left": "4"}
        with patch.object(provider, "_get_with_headers", return_value=(payload, headers)):
            usage = provider.fetch_account_usage()

        assert usage is not None
        assert usage.account_plan == "Basic"
        dimensions = {dimension.name: dimension for dimension in usage.dimensions}
        assert set(dimensions) == {
            "credits_per_minute",
            "requests_per_minute",
            "requests_per_day",
        }
        assert dimensions["credits_per_minute"].unit == "credits"
        assert dimensions["credits_per_minute"].limit == 8
        assert dimensions["credits_per_minute"].consumed == 4
        assert dimensions["requests_per_minute"].unit == "requests"
        assert dimensions["requests_per_minute"].limit == 8
        assert dimensions["requests_per_minute"].consumed == 3
        assert dimensions["requests_per_day"].unit == "requests"
        assert dimensions["requests_per_day"].limit == 800
        assert dimensions["requests_per_day"].consumed == 37
        daily_reset = dimensions["requests_per_day"].reset_at
        assert daily_reset is not None and daily_reset.tzinfo is UTC
        assert daily_reset == usage.observed_at.replace(
            hour=0, minute=0, second=0, microsecond=0
        ) + timedelta(days=1)

    def test_twelve_data_usage_does_not_infer_optional_daily_request_pool(self):
        provider = TwelveDataProvider()
        payload = {"current_usage": 2, "plan_limit": 8}
        headers = {"api-credits-used": "2", "api-credits-left": "6"}
        with patch.object(provider, "_get_with_headers", return_value=(payload, headers)):
            usage = provider.fetch_account_usage()

        assert usage is not None
        dimensions = {dimension.name for dimension in usage.dimensions}
        assert "requests_per_minute" in dimensions
        assert "requests_per_day" not in dimensions

    def test_twelve_data_usage_rejects_boolean_request_counters(self):
        provider = TwelveDataProvider()
        payload = {"current_usage": True, "plan_limit": 8}
        headers = {"api-credits-used": "1", "api-credits-left": "7"}
        with patch.object(provider, "_get_with_headers", return_value=(payload, headers)):
            with pytest.raises(ProviderResponseError, match="invalid current_usage"):
                provider.fetch_account_usage()


# ── FRED series map ───────────────────────────────────────────────────────────


class TestFREDSeriesMap:
    @pytest.mark.parametrize(
        "symbol",
        [
            "^IRX",
            "^FVX",
            "^TNX",
            "^TYX",
            "EURUSD=X",
            "GBPUSD=X",
            "AUDUSD=X",
            "FEDFUNDS",
            "CPIAUCSL",
            "UNRATE",
            "VIXCLS",
            "DCOILWTICO",
        ],
    )
    def test_known_symbols_are_recognised(self, symbol):
        assert is_fred_symbol(symbol) is True

    def test_equity_symbol_is_not_fred(self):
        assert is_fred_symbol("AAPL") is False

    def test_fred_series_for_returns_correct_id(self):
        assert fred_series_for("^TNX") == "DGS10"
        assert fred_series_for("EURUSD=X") == "DEXUSEU"
        assert fred_series_for("DCOILWTICO") == "DCOILWTICO"

    def test_fred_series_for_unknown_returns_none(self):
        assert fred_series_for("AAPL") is None


class TestFREDCredentialWarning:
    def test_warns_when_api_key_missing(self, caplog):
        provider = FREDProvider()
        with patch("app.providers.fred.settings") as mock_settings:
            mock_settings.FRED_API_KEY = ""
            with caplog.at_level(logging.WARNING, logger="app.providers.fred"):
                with pytest.raises(ProviderNotConfiguredError):
                    provider.fetch_ohlcv(
                        "^TNX",
                        Timeframe.D1,
                        datetime(2024, 1, 1, tzinfo=UTC),
                        datetime(2024, 2, 1, tzinfo=UTC),
                    )
        assert "FRED_API_KEY" in caplog.text

    def test_unsupported_timeframe_is_typed_before_transport(self):
        provider = FREDProvider()
        with patch("app.providers.fred.settings") as mock_settings:
            mock_settings.FRED_API_KEY = "key"
            with patch("app.providers.fred.httpx.get") as get:
                with pytest.raises(ProviderResponseError, match="does not support timeframe M1"):
                    provider.fetch_ohlcv(
                        "^TNX",
                        Timeframe.M1,
                        datetime(2024, 1, 1, tzinfo=UTC),
                        datetime(2024, 2, 1, tzinfo=UTC),
                    )
        get.assert_not_called()

    def test_unknown_symbol_returns_empty_without_warning(self, caplog):
        provider = FREDProvider()
        with caplog.at_level(logging.WARNING, logger="app.providers.fred"):
            bars = provider.fetch_ohlcv(
                "AAPL",
                Timeframe.D1,
                datetime(2024, 1, 1, tzinfo=UTC),
                datetime(2024, 2, 1, tzinfo=UTC),
            )
        assert bars == []
        assert "FRED_API_KEY" not in caplog.text


class TestMassiveReferenceProvider:
    def test_missing_key_is_honest_and_empty(self):
        with patch("app.providers.massive.settings") as mock_settings:
            mock_settings.MASSIVE_API_KEY = ""
            mock_settings.MARKETDATA_API_KEY = ""
            provider = MassiveProvider()
            with pytest.raises(ProviderNotConfiguredError):
                provider.search_instruments("AAPL")
            assert provider.discover_universe_page("CRYPTOCURRENCY", 0) == {
                "total": 0,
                "quotes": [],
            }
            with pytest.raises(ProviderNotConfiguredError):
                provider.fetch_market_events()

    def test_corporate_actions_normalize_split_and_dividend_pages(self):
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.side_effect = [
            {
                "results": [
                    {
                        "id": "split-1",
                        "ticker": "AAPL",
                        "adjustment_type": "forward_split",
                        "execution_date": "2024-06-10",
                        "split_from": 1,
                        "split_to": 2,
                    }
                ]
            },
            {
                "results": [
                    {
                        "id": "div-1",
                        "ticker": "AAPL",
                        "cash_amount": 0.25,
                        "currency": "USD",
                        "declaration_date": "2024-05-02",
                        "ex_dividend_date": "2024-05-10",
                        "record_date": "2024-05-13",
                        "pay_date": "2024-05-16",
                    }
                ]
            },
        ]
        with (
            patch("app.providers.massive.settings") as mock_settings,
            patch("app.providers.massive.httpx.get", return_value=response) as get,
        ):
            mock_settings.MASSIVE_API_KEY = "key"
            mock_settings.MARKETDATA_API_KEY = ""
            mock_settings.MASSIVE_CORPORATE_ACTIONS_MAX_PAGES = 1
            events = MassiveProvider().fetch_instrument_events("aapl")
        assert [event.event_type for event in events] == [
            InstrumentEventType.EX_DIVIDEND,
            InstrumentEventType.DIVIDEND,
            InstrumentEventType.SPLIT,
        ]
        assert events[0].dividend_amount == Decimal("0.25")
        assert events[2].split_ratio == Decimal("2")
        assert events[0].raw_payload and "div-1" in events[0].raw_payload
        assert [call.args[0] for call in get.call_args_list] == [
            "https://api.massive.com/stocks/v1/splits",
            "https://api.massive.com/stocks/v1/dividends",
        ]

    def test_corporate_actions_do_not_require_a_local_page_bound(self):
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"results": []}
        with (
            patch("app.providers.massive.settings") as mock_settings,
            patch("app.providers.massive.httpx.get", return_value=response) as get,
        ):
            mock_settings.MASSIVE_API_KEY = "key"
            mock_settings.MARKETDATA_API_KEY = ""
            mock_settings.MASSIVE_CORPORATE_ACTIONS_MAX_PAGES = 0
            assert MassiveProvider().fetch_instrument_events("AAPL") == []
        assert get.call_count == 2

    def test_corporate_actions_follow_valid_cursor_without_crossing_bound(self):
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.side_effect = [
            {
                "results": [
                    {
                        "id": "split-1",
                        "ticker": "AAPL",
                        "adjustment_type": "forward_split",
                        "execution_date": "2024-06-10",
                        "split_from": 1,
                        "split_to": 2,
                    }
                ],
                "next_url": "https://api.massive.com/stocks/v1/splits?cursor=next",
            },
            {"results": []},
            {"results": []},
        ]
        with (
            patch("app.providers.massive.settings") as mock_settings,
            patch("app.providers.massive.httpx.get", return_value=response) as get,
        ):
            mock_settings.MASSIVE_API_KEY = "key"
            mock_settings.MARKETDATA_API_KEY = ""
            mock_settings.MASSIVE_CORPORATE_ACTIONS_MAX_PAGES = 2
            events = MassiveProvider().fetch_instrument_events("AAPL")
        assert len(events) == 1
        assert get.call_args_list[1].kwargs["params"] == {
            "apiKey": "key",
            "cursor": "next",
        }
        assert get.call_args_list[2].args[0] == "https://api.massive.com/stocks/v1/dividends"

    @pytest.mark.parametrize(
        "next_url,match",
        [
            ("https://evil.example/stocks/v1/splits?cursor=next", "untrusted next_url host"),
            ("https://api.massive.com/stocks/v1/dividends?cursor=next", "unexpected next_url path"),
            ("https://api.massive.com/stocks/v1/splits?page=2", "without one valid cursor"),
        ],
    )
    def test_corporate_actions_reject_untrusted_or_malformed_cursor(self, next_url, match):
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "results": [
                {
                    "id": "split-1",
                    "ticker": "AAPL",
                    "adjustment_type": "forward_split",
                    "execution_date": "2024-06-10",
                    "split_from": 1,
                    "split_to": 2,
                }
            ],
            "next_url": next_url,
        }
        with (
            patch("app.providers.massive.settings") as mock_settings,
            patch("app.providers.massive.httpx.get", return_value=response),
        ):
            mock_settings.MASSIVE_API_KEY = "key"
            mock_settings.MARKETDATA_API_KEY = ""
            mock_settings.MASSIVE_CORPORATE_ACTIONS_MAX_PAGES = 1
            with pytest.raises(ProviderResponseError, match=match):
                MassiveProvider().fetch_instrument_events("AAPL")

    @pytest.mark.parametrize(
        "payload,match",
        [
            ({"results": [{"ticker": "MSFT", "execution_date": "2024-01-01"}]}, "different ticker"),
            (
                {
                    "results": [
                        {
                            "ticker": "AAPL",
                            "execution_date": "bad",
                            "adjustment_type": "forward_split",
                        }
                    ]
                },
                "invalid execution_date",
            ),
            (
                {
                    "results": [
                        {"ticker": "AAPL", "execution_date": "2024-01-01", "adjustment_type": "bad"}
                    ]
                },
                "invalid adjustment_type",
            ),
        ],
    )
    def test_corporate_actions_reject_malformed_split_rows(self, payload, match):
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = payload
        with (
            patch("app.providers.massive.settings") as mock_settings,
            patch("app.providers.massive.httpx.get", return_value=response),
        ):
            mock_settings.MASSIVE_API_KEY = "key"
            mock_settings.MARKETDATA_API_KEY = ""
            mock_settings.MASSIVE_CORPORATE_ACTIONS_MAX_PAGES = 1
            with pytest.raises(ProviderResponseError, match=match):
                MassiveProvider().fetch_instrument_events("AAPL")

    def test_custom_bars_parse_adjustment_and_follow_safe_cursor(self):
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.side_effect = [
            {
                "adjusted": True,
                "request_id": "req-1",
                "results": [
                    {
                        "t": 1704067200000,
                        "o": 10,
                        "h": 12,
                        "l": 9,
                        "c": 11,
                        "v": 100,
                        "vw": 10.5,
                        "n": 4,
                    }
                ],
                "next_url": "https://api.massive.com/v2/aggs/ticker/AAPL/range/1/day/1704067200000/1704153600000?cursor=next",
            },
            {
                "adjusted": True,
                "request_id": "req-2",
                "results": [
                    {
                        "t": 1704153600000,
                        "o": 11,
                        "h": 13,
                        "l": 10,
                        "c": 12,
                        "v": 120,
                    }
                ],
            },
        ]
        with (
            patch("app.providers.massive.settings") as mock_settings,
            patch("app.providers.massive.httpx.get", return_value=response) as get,
        ):
            mock_settings.MASSIVE_API_KEY = "key"
            mock_settings.MARKETDATA_API_KEY = ""
            bars = MassiveProvider().fetch_ohlcv(
                "AAPL",
                Timeframe.D1,
                datetime(2024, 1, 1, tzinfo=UTC),
                datetime(2024, 1, 3, tzinfo=UTC),
                adjusted=True,
            )
        assert [bar.ts for bar in bars] == [
            datetime(2024, 1, 1, tzinfo=UTC),
            datetime(2024, 1, 2, tzinfo=UTC),
        ]
        assert bars[0].is_adjusted is True
        assert bars[0].adjustment_version == "massive-split-adjusted"
        assert bars[0].provenance["request_id"] == "req-1"
        assert get.call_count == 2
        assert (
            get.call_args_list[1]
            .args[0]
            .startswith("https://api.massive.com/v2/aggs/ticker/AAPL/range/1/day/")
        )
        assert get.call_args_list[1].kwargs["params"]["cursor"] == "next"

    def test_custom_bars_reject_untrusted_cursor_and_invalid_ohlc(self):
        for payload in (
            {
                "results": [{"t": 1704067200000, "o": 10, "h": 8, "l": 9, "c": 11, "v": 1}],
            },
            {
                "results": [{"t": 1704067200000, "o": 10, "h": 12, "l": 9, "c": 11, "v": 1}],
                "next_url": "https://evil.example/v2/aggs/ticker/AAPL?cursor=next",
            },
        ):
            response = MagicMock()
            response.raise_for_status.return_value = None
            response.json.return_value = payload
            with (
                patch("app.providers.massive.settings") as mock_settings,
                patch("app.providers.massive.httpx.get", return_value=response),
            ):
                mock_settings.MASSIVE_API_KEY = "key"
                mock_settings.MARKETDATA_API_KEY = ""
                with pytest.raises(ProviderResponseError, match="Massive"):
                    MassiveProvider().fetch_ohlcv(
                        "AAPL",
                        Timeframe.D1,
                        datetime(2024, 1, 1, tzinfo=UTC),
                        datetime(2024, 1, 3, tzinfo=UTC),
                    )

    def test_custom_bars_request_estimates_include_page_cap_and_latest_padding(self):
        start = datetime(2024, 1, 1, tzinfo=UTC)
        end = start + timedelta(minutes=50_001)
        assert estimate_massive_ohlcv_request_count(Timeframe.M1, start, end) == 2
        assert estimate_massive_latest_ohlcv_request_count(Timeframe.M1, 1) == 1
        assert estimate_massive_ohlcv_request_count(Timeframe.M1, start, start) == 0
        assert estimate_massive_corporate_actions_request_count(3) == 6
        assert estimate_massive_corporate_actions_request_count(0) is None

    def test_search_and_discovery_parse_reference_rows(self):
        response = MagicMock()
        response.json.side_effect = [
            {
                "results": [
                    {
                        "ticker": "AAPL",
                        "name": "Apple Inc.",
                        "primary_exchange": "XNAS",
                        "type": "CS",
                    }
                ]
            },
            {
                "results": [
                    {
                        "ticker": "AAPL",
                        "name": "Apple Inc.",
                        "primary_exchange": "XNAS",
                        "type": "CS",
                    }
                ],
                "next_url": "https://api.massive.com/v3/reference/tickers?cursor=abc",
            },
            {"results": []},
        ]
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.massive.settings") as mock_settings,
            patch("app.providers.massive.httpx.get", return_value=response) as get,
        ):
            mock_settings.MASSIVE_API_KEY = "key"
            mock_settings.MARKETDATA_API_KEY = ""
            provider = MassiveProvider()
            result = provider.search_instruments("AAPL")
            page = provider.discover_universe_page("EQUITY", 0)
            next_page = provider.discover_universe_page("EQUITY", 1000)
        assert result[0].symbol == "AAPL"
        assert result[0].exchange == "XNAS"
        assert page["quotes"][0]["instrument_type"] == "CS"
        assert page["next_url"] == "https://api.massive.com/v3/reference/tickers?cursor=abc"
        assert page["next_cursor"] == "abc"
        assert page["total"] is None and page["complete"] is False
        assert next_page["quotes"] == []
        assert next_page["total"] is None and next_page["complete"] is True
        assert get.call_count == 3
        assert get.call_args_list[1].kwargs["params"].get("cursor") is None
        assert get.call_args_list[2].kwargs["params"]["cursor"] == "abc"

    def test_massive_universe_discovery_accepts_persisted_cursor(self):
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"results": []}
        with (
            patch("app.providers.massive.settings") as mock_settings,
            patch("app.providers.massive.httpx.get", return_value=response) as get,
        ):
            mock_settings.MASSIVE_API_KEY = "key"
            mock_settings.MARKETDATA_API_KEY = ""
            provider = MassiveProvider()
            page = provider.discover_universe_page("EQUITY", 5_000, cursor="persisted-cursor")

        assert page["complete"] is True
        assert get.call_args.kwargs["params"]["cursor"] == "persisted-cursor"

    def test_massive_otc_discovery_uses_separate_complete_cursor_and_preserves_raw_rows(self):
        stock_response = MagicMock()
        stock_response.raise_for_status.return_value = None
        stock_response.json.return_value = {
            "results": [{"ticker": "AAPL", "name": "Apple Inc.", "type": "CS"}],
            "next_url": "https://api.massive.com/v3/reference/tickers?cursor=stocks-next",
        }
        otc_row = {
            "active": True,
            "composite_figi": "BBG000000001",
            "locale": "us",
            "market": "otc",
            "name": "Example OTC Corp.",
            "primary_exchange": "OTCM",
            "ticker": "EXOTC",
            "type": "CS",
        }
        otc_response = MagicMock()
        otc_response.raise_for_status.return_value = None
        otc_payload = {
            "results": [otc_row],
            "next_url": "https://api.massive.com/v3/reference/tickers?cursor=otc-next",
        }
        otc_response.json.return_value = otc_payload
        otc_terminal_response = MagicMock()
        otc_terminal_response.raise_for_status.return_value = None
        otc_terminal_response.json.return_value = {"results": []}
        with (
            patch("app.providers.massive.settings") as mock_settings,
            patch(
                "app.providers.massive.httpx.get",
                side_effect=[stock_response, otc_response, otc_terminal_response],
            ) as get,
        ):
            mock_settings.MASSIVE_API_KEY = "key"
            mock_settings.MARKETDATA_API_KEY = ""
            provider = MassiveProvider()
            stock_page = provider.discover_universe_page("EQUITY", 0)
            otc_page = provider.discover_universe_page("OTC", 0)
            otc_next_page = provider.discover_universe_page("OTC", 1000)

        assert provider.supported_discovery_types() == ["EQUITY", "OTC"]
        assert stock_page["complete"] is False
        assert otc_page["quotes"][0]["symbol"] == "EXOTC"
        assert otc_page["quotes"][0]["raw_payload"] == otc_row
        assert otc_page["raw_payload"] == otc_payload
        assert otc_page["complete"] is False
        assert otc_next_page["quotes"] == []
        assert otc_next_page["complete"] is True
        assert get.call_args_list[0].kwargs["params"]["market"] == "stocks"
        assert get.call_args_list[1].kwargs["params"]["market"] == "otc"
        assert get.call_args_list[2].kwargs["params"]["market"] == "otc"
        assert get.call_args_list[2].kwargs["params"]["cursor"] == "otc-next"

    def test_ticker_overview_normalizes_identifiers_listing_and_lifecycle(self):
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "request_id": "req-profile",
            "results": {
                "active": True,
                "cik": "0000320193",
                "composite_figi": "BBG000B9XRY4",
                "share_class_figi": "BBG001S5N8V8",
                "currency_name": "usd",
                "description": "Consumer technology company",
                "last_updated_utc": "2024-01-02T00:00:00Z",
                "locale": "us",
                "market": "stocks",
                "name": "Apple Inc.",
                "primary_exchange": "XNAS",
                "sic_code": 3571,
                "sic_description": "Electronic computers",
                "ticker": "AAPL",
                "type": "CS",
            },
        }
        with (
            patch("app.providers.massive.settings") as mock_settings,
            patch("app.providers.massive.httpx.get", return_value=response) as get,
        ):
            mock_settings.MASSIVE_API_KEY = "key"
            mock_settings.MARKETDATA_API_KEY = ""
            profile = MassiveProvider().get_instrument_profile("aapl")
        assert profile is not None
        assert profile.symbol == "AAPL"
        assert profile.name == "Apple Inc."
        assert profile.description == "Consumer technology company"
        assert profile.exchange == "XNAS"
        assert profile.currency == "USD"
        assert {item.identifier_type for item in profile.identifiers} == {
            "CIK",
            "COMPOSITE_FIGI",
            "SHARE_CLASS_FIGI",
        }
        assert profile.identifiers[1].is_primary is True
        assert profile.listings[0].known_at == datetime(2024, 1, 2, tzinfo=UTC)
        assert profile.extra["sic_code"] == 3571
        assert profile.extra["industry"] == "Electronic computers"
        assert profile.extra["classification_system"] == "SEC_SIC"
        assert profile.extra["industry_evidence"] == {
            "provider": "massive",
            "source_field": "sic_description",
            "sic_code": "3571",
            "classification_system": "SEC_SIC",
        }
        assert get.call_args.args[0] == "https://api.massive.com/v3/reference/tickers/AAPL"
        assert get.call_args.kwargs["params"] == {"apiKey": "key"}

    @pytest.mark.parametrize(
        "payload,match",
        [
            ({"results": []}, "invalid results object"),
            ({"results": {"ticker": "MSFT"}}, "different ticker"),
            ({"results": {"ticker": "AAPL", "active": "yes"}}, "invalid active flag"),
        ],
    )
    def test_ticker_overview_rejects_malformed_identity(self, payload, match):
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = payload
        with (
            patch("app.providers.massive.settings") as mock_settings,
            patch("app.providers.massive.httpx.get", return_value=response),
        ):
            mock_settings.MASSIVE_API_KEY = "key"
            mock_settings.MARKETDATA_API_KEY = ""
            with pytest.raises(ProviderResponseError, match=match):
                MassiveProvider().get_instrument_profile("AAPL")

    @pytest.mark.parametrize(
        "payload",
        [
            {"results": "not-an-array"},
            {"results": [{"name": "Missing ticker"}, 42]},
        ],
    )
    def test_search_rejects_malformed_reference_rows(self, payload):
        response = MagicMock()
        response.json.return_value = payload
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.massive.settings") as mock_settings,
            patch("app.providers.massive.httpx.get", return_value=response),
        ):
            mock_settings.MASSIVE_API_KEY = "key"
            mock_settings.MARKETDATA_API_KEY = ""
            with pytest.raises(ProviderResponseError, match="Massive"):
                MassiveProvider().search_instruments("AAPL")

    @pytest.mark.parametrize(
        "next_url,match",
        [
            ({"cursor": "abc"}, "invalid next_url"),
            ("https://api.massive.com/v3/reference/tickers?page=2", "without one valid cursor"),
            (
                "https://api.massive.com/v3/reference/tickers?cursor=one&cursor=two",
                "without one valid cursor",
            ),
        ],
    )
    def test_discovery_rejects_malformed_continuation_cursor(self, next_url, match):
        response = MagicMock()
        response.json.return_value = {
            "results": [{"ticker": "AAPL", "name": "Apple Inc.", "type": "CS"}],
            "next_url": next_url,
        }
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.massive.settings") as mock_settings,
            patch("app.providers.massive.httpx.get", return_value=response),
        ):
            mock_settings.MASSIVE_API_KEY = "key"
            mock_settings.MARKETDATA_API_KEY = ""
            with pytest.raises(ProviderResponseError, match=match):
                MassiveProvider().discover_universe_page("EQUITY", 0)

    def test_ipo_calendar_normalizes_bounds_status_and_cursor_without_following_pages(self):
        response = MagicMock()
        response.json.return_value = {
            "results": [
                {
                    "ticker": "NEW",
                    "isin": "US0000000001",
                    "issuer_name": "New Corp",
                    "listing_date": "2024-01-02",
                    "last_updated": "2024-01-01T12:30:00Z",
                    "ipo_status": "upcoming",
                    "primary_exchange": "XNAS",
                },
                {
                    "ticker": "OLD",
                    "issuer_name": "Old Corp",
                    "listing_date": "2023-12-31",
                    "ipo_status": "history",
                },
            ],
            "next_url": "https://api.massive.com/vX/reference/ipos?cursor=next",
        }
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.massive.settings") as mock_settings,
            patch("app.providers.massive.httpx.get", return_value=response) as get,
        ):
            mock_settings.MASSIVE_API_KEY = "key"
            mock_settings.MARKETDATA_API_KEY = ""
            page = MassiveProvider().fetch_market_events_page(
                start=date(2024, 1, 1), end=date(2024, 1, 3), status="UPCOMING"
            )
        assert len(page["events"]) == 1
        event = page["events"][0]
        assert event.event_key == "massive:ipo:NEW:2024-01-02"
        assert event.event_time == datetime(2024, 1, 1, 12, 30, tzinfo=UTC)
        assert event.is_provisional is True
        assert event.raw_payload["primary_exchange"] == "XNAS"
        assert page["next_url"].endswith("cursor=next")
        assert page["next_cursor"] == "next"
        assert page["complete"] is False
        assert get.call_count == 1
        assert get.call_args.args[0] == "https://api.massive.com/vX/reference/ipos"
        assert get.call_args.kwargs["params"]["ipo_status"] == "upcoming"

    @pytest.mark.parametrize(
        "payload",
        [
            {"results": ["not-a-row"]},
            {"results": [{"ticker": "NO_DATE"}]},
            {"results": [{"listing_date": "2024-01-02"}]},
        ],
    )
    def test_ipo_calendar_rejects_malformed_rows(self, payload):
        response = MagicMock()
        response.json.return_value = payload
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.massive.settings") as mock_settings,
            patch("app.providers.massive.httpx.get", return_value=response),
        ):
            mock_settings.MASSIVE_API_KEY = "key"
            mock_settings.MARKETDATA_API_KEY = ""
            with pytest.raises(ProviderResponseError, match="Massive"):
                MassiveProvider().fetch_market_events()

    @pytest.mark.parametrize(
        "next_url",
        [
            {"cursor": "abc"},
            "https://api.massive.com/vX/reference/ipos?page=2",
        ],
    )
    def test_ipo_calendar_rejects_malformed_continuation_cursor(self, next_url):
        response = MagicMock()
        response.json.return_value = {
            "results": [
                {
                    "ticker": "NEW",
                    "issuer_name": "New Corp",
                    "listing_date": "2024-01-02",
                }
            ],
            "next_url": next_url,
        }
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.massive.settings") as mock_settings,
            patch("app.providers.massive.httpx.get", return_value=response),
        ):
            mock_settings.MASSIVE_API_KEY = "key"
            mock_settings.MARKETDATA_API_KEY = ""
            with pytest.raises(ProviderResponseError, match="Massive IPO calendar"):
                MassiveProvider().fetch_market_events_page()

    def test_market_holidays_normalize_array_rows_and_early_close(self):
        response = MagicMock()
        response.json.return_value = [
            {
                "date": "2024-11-28",
                "exchange": "NYSE",
                "name": "Thanksgiving",
                "status": "closed",
            },
            {
                "date": "2024-11-29",
                "exchange": "NASDAQ",
                "name": "Thanksgiving",
                "open": "2024-11-29T14:30:00.000Z",
                "close": "2024-11-29T18:00:00.000Z",
                "status": "early-close",
            },
        ]
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.massive.settings") as mock_settings,
            patch("app.providers.massive.httpx.get", return_value=response) as get,
        ):
            mock_settings.MASSIVE_API_KEY = "key"
            mock_settings.MARKETDATA_API_KEY = ""
            events = MassiveProvider().fetch_market_holidays(
                start=date(2024, 11, 28), end=date(2024, 11, 29)
            )
        assert [event.event_type for event in events] == ["market_holiday", "market_holiday"]
        assert events[0].event_key == "massive:market_holiday:NYSE:2024-11-28:closed"
        assert events[1].event_time == datetime(2024, 11, 29, 14, 30, tzinfo=UTC)
        assert events[1].raw_payload["close"] == "2024-11-29T18:00:00.000Z"
        assert get.call_args.args[0] == "https://api.massive.com/v1/marketstatus/upcoming"

    @pytest.mark.parametrize(
        "payload",
        [
            {"results": [{"exchange": "NYSE"}]},
            {"results": [{"date": "not-a-date"}, "not-a-row"]},
        ],
    )
    def test_market_holidays_reject_malformed_rows(self, payload):
        response = MagicMock()
        response.json.return_value = payload
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.massive.settings") as mock_settings,
            patch("app.providers.massive.httpx.get", return_value=response),
        ):
            mock_settings.MASSIVE_API_KEY = "key"
            mock_settings.MARKETDATA_API_KEY = ""
            with pytest.raises(ProviderResponseError, match="Massive market-holiday"):
                MassiveProvider().fetch_market_holidays()

    def test_ipo_calendar_http_429_is_typed_and_redacted(self):
        response = MagicMock()
        response.status_code = 429
        response.headers = {"Retry-After": "60"}
        request = httpx.Request("GET", "https://api.massive.com/vX/reference/ipos?apiKey=secret")
        response.request = request
        response.raise_for_status.side_effect = httpx.HTTPStatusError(
            "429 for https://api.massive.com/vX/reference/ipos?apiKey=secret",
            request=request,
            response=response,
        )
        with (
            patch("app.providers.massive.settings") as mock_settings,
            patch("app.providers.massive.httpx.get", return_value=response),
        ):
            mock_settings.MASSIVE_API_KEY = "secret"
            mock_settings.MARKETDATA_API_KEY = ""
            with pytest.raises(ProviderRateLimitError) as exc_info:
                MassiveProvider().fetch_market_events()
        assert exc_info.value.status_code == 429
        assert "secret" not in str(exc_info.value)


class TestAlphaVantageProvider:
    def test_missing_key_is_empty(self):
        with patch("app.providers.alpha_vantage.settings") as mock_settings:
            mock_settings.ALPHA_VANTAGE_API_KEY = ""
            with pytest.raises(ProviderNotConfiguredError):
                AlphaVantageProvider().search_instruments("AAPL")

    def test_daily_history_is_parsed_and_bounded(self):
        response = MagicMock()
        response.json.return_value = {
            "Time Series (Daily)": {
                "2024-01-03": {
                    "1. open": "101",
                    "2. high": "103",
                    "3. low": "100",
                    "4. close": "102",
                    "5. volume": "1000",
                },
                "2024-01-02": {
                    "1. open": "99",
                    "2. high": "100",
                    "3. low": "98",
                    "4. close": "99",
                    "5. volume": "900",
                },
            }
        }
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.alpha_vantage.settings") as mock_settings,
            patch("app.providers.alpha_vantage.httpx.get", return_value=response) as get,
        ):
            mock_settings.ALPHA_VANTAGE_API_KEY = "key"
            bars = AlphaVantageProvider().fetch_ohlcv(
                "AAPL",
                Timeframe.D1,
                datetime(2024, 1, 2, tzinfo=UTC),
                datetime(2024, 1, 4, tzinfo=UTC),
                adjusted=False,
            )
        assert [bar.close for bar in bars] == [99.0, 102.0]
        assert get.call_args.kwargs["params"]["outputsize"] == "compact"
        assert bars[0].adjustment_basis == "raw"
        assert bars[0].adjustment_version == "provider-native"
        assert bars[0].provenance["provider"] == "alpha_vantage"

    @pytest.mark.parametrize(
        ("timeframe", "function", "series_name", "date_texts"),
        [
            (
                Timeframe.W1,
                "TIME_SERIES_WEEKLY",
                "Weekly Time Series",
                ("2024-01-05", "2023-12-29"),
            ),
            (
                Timeframe.MN,
                "TIME_SERIES_MONTHLY",
                "Monthly Time Series",
                ("2024-01-31", "2023-12-29"),
            ),
        ],
    )
    def test_weekly_and_monthly_history_use_documented_series_endpoints(
        self, timeframe, function, series_name, date_texts
    ):
        response = MagicMock()
        response.json.return_value = {
            series_name: {
                date_texts[0]: {
                    "1. open": "101",
                    "2. high": "103",
                    "3. low": "100",
                    "4. close": "102",
                    "5. volume": "1000",
                },
                date_texts[1]: {
                    "1. open": "99",
                    "2. high": "100",
                    "3. low": "98",
                    "4. close": "99",
                    "5. volume": "900",
                },
            }
        }
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.alpha_vantage.settings") as mock_settings,
            patch("app.providers.alpha_vantage.httpx.get", return_value=response) as get,
        ):
            mock_settings.ALPHA_VANTAGE_API_KEY = "key"
            bars = AlphaVantageProvider().fetch_ohlcv(
                "AAPL",
                timeframe,
                datetime(2023, 12, 1, tzinfo=UTC),
                datetime(2024, 2, 1, tzinfo=UTC),
                adjusted=False,
            )

        assert [bar.close for bar in bars] == [99.0, 102.0]
        assert all(bar.timeframe is timeframe for bar in bars)
        assert all(bar.provenance["endpoint"] == function for bar in bars)
        assert get.call_args.kwargs["params"] == {
            "function": function,
            "apikey": "key",
            "symbol": "AAPL",
        }

    @pytest.mark.parametrize("timeframe", [Timeframe.W1, Timeframe.MN])
    def test_non_daily_history_rejects_adjusted_surface(self, timeframe):
        with (
            patch("app.providers.alpha_vantage.settings") as configured,
            patch("app.providers.alpha_vantage.httpx.get") as get,
        ):
            configured.ALPHA_VANTAGE_API_KEY = "key"
            with pytest.raises(
                ProviderResponseError,
                match="free weekly/monthly history is raw; request adjusted=False",
            ):
                AlphaVantageProvider().fetch_ohlcv(
                    "AAPL",
                    timeframe,
                    datetime(2024, 1, 1, tzinfo=UTC),
                    datetime(2024, 3, 1, tzinfo=UTC),
                )
        get.assert_not_called()

    def test_adjusted_history_is_rejected_on_free_raw_endpoint(self):
        with (
            patch("app.providers.alpha_vantage.settings") as configured,
            patch("app.providers.alpha_vantage.httpx.get") as get,
        ):
            configured.ALPHA_VANTAGE_API_KEY = "key"
            with pytest.raises(
                ProviderResponseError,
                match="free daily history is raw; request adjusted=False",
            ):
                AlphaVantageProvider().fetch_ohlcv(
                    "AAPL",
                    Timeframe.D1,
                    datetime(2024, 1, 2, tzinfo=UTC),
                    datetime(2024, 1, 4, tzinfo=UTC),
                )
        get.assert_not_called()

    def test_compact_history_rejects_a_range_older_than_the_100_point_window(self):
        response = MagicMock()
        response.json.return_value = {
            "Time Series (Daily)": {
                (datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=offset)).date().isoformat(): {
                    "1. open": "101",
                    "2. high": "103",
                    "3. low": "100",
                    "4. close": "102",
                    "5. volume": "1000",
                }
                for offset in range(100)
            }
        }
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.alpha_vantage.settings") as configured,
            patch("app.providers.alpha_vantage.httpx.get", return_value=response),
        ):
            configured.ALPHA_VANTAGE_API_KEY = "key"
            with pytest.raises(
                ProviderResponseError,
                match="compact history is capped at the latest 100 daily points",
            ):
                AlphaVantageProvider().fetch_ohlcv(
                    "AAPL",
                    Timeframe.D1,
                    datetime(2023, 12, 1, tzinfo=UTC),
                    datetime(2024, 4, 1, tzinfo=UTC),
                    adjusted=False,
                )

    def test_unsupported_timeframe_is_typed_before_transport(self):
        provider = AlphaVantageProvider()
        with patch("app.providers.alpha_vantage.httpx.get") as get:
            with pytest.raises(ProviderResponseError, match="does not support timeframe M1"):
                provider.fetch_ohlcv(
                    "AAPL",
                    Timeframe.M1,
                    datetime(2024, 1, 2, tzinfo=UTC),
                    datetime(2024, 1, 4, tzinfo=UTC),
                    adjusted=False,
                )
        get.assert_not_called()

    @pytest.mark.parametrize(
        ("timeframe", "minimum_days"),
        [(Timeframe.W1, 56), (Timeframe.MN, 372)],
    )
    def test_latest_window_start_supports_weekly_and_monthly(self, timeframe, minimum_days):
        start = AlphaVantageProvider().latest_window_start(timeframe, 1)
        assert datetime.now(UTC) - start >= timedelta(days=minimum_days - 1)

    def test_listing_status_preserves_the_complete_universe_and_asset_types(self):
        response = MagicMock()
        response.text = (
            "symbol,name,exchange,assetType,ipoDate,delistingDate,status\n"
            "AAPL,Apple Inc.,NASDAQ,Common Stock,1980-12-12,,Active\n"
            "MSFT,Microsoft Corp.,NASDAQ,Common Stock,1986-03-13,,Active\n"
            "SPY,SPDR S&P 500 ETF,NYSE ARCA,ETF,1993-01-22,,Active\n"
        )
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.alpha_vantage.settings") as mock_settings,
            patch("app.providers.alpha_vantage.httpx.get", return_value=response) as get,
        ):
            mock_settings.ALPHA_VANTAGE_API_KEY = "key"
            page = AlphaVantageProvider().discover_universe_page("EQUITY", 0)
        assert page["total"] == 3
        assert page["complete"] is True
        assert [row["symbol"] for row in page["quotes"]] == ["AAPL", "MSFT", "SPY"]
        assert [row["instrument_type"] for row in page["quotes"]] == [
            "EQUITY",
            "EQUITY",
            "ETF",
        ]
        assert page["quotes"][0]["status"] == "active"
        assert page["quotes"][2]["raw_payload"]["assetType"] == "ETF"
        assert "symbol,name,exchange,assetType" in page["raw_payload"]
        get.assert_called_once()

    def test_listing_status_retains_incomplete_rows_for_snapshot_before_rejection(self):
        response = MagicMock()
        response.text = (
            "symbol,name,exchange,assetType,ipoDate,delistingDate,status\n"
            "AAPL,Apple Inc.,NASDAQ,Common Stock,1980-12-12,,Active\n"
            ",Unresolved Listing,OTC,Common Stock,,,\n"
        )
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.alpha_vantage.settings") as mock_settings,
            patch("app.providers.alpha_vantage.httpx.get", return_value=response),
        ):
            mock_settings.ALPHA_VANTAGE_API_KEY = "key"
            page = AlphaVantageProvider().discover_universe_page("EQUITY", 0)

        assert page["complete"] is False
        assert page["validation_errors"] == [
            "Alpha Vantage returned a listing row without a symbol"
        ]
        assert page["total"] == 2
        assert len(page["quotes"]) == 2
        assert page["quotes"][1]["symbol"] == ""
        assert page["raw_payload"] == response.text

    def test_listing_status_allows_missing_names_when_symbol_is_present(self):
        response = MagicMock()
        response.text = (
            "symbol,name,exchange,assetType,ipoDate,delistingDate,status\n"
            "AAPL,Apple Inc.,NASDAQ,Stock,1980-12-12,,Active\n"
            "ABCD,,NYSE,Stock,2024-01-02,,Active\n"
        )
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.alpha_vantage.settings") as mock_settings,
            patch("app.providers.alpha_vantage.httpx.get", return_value=response),
        ):
            mock_settings.ALPHA_VANTAGE_API_KEY = "key"
            page = AlphaVantageProvider().discover_universe_page("EQUITY", 0)

        assert page["complete"] is True
        assert page["validation_errors"] == []
        assert page["total"] == 2
        assert page["quotes"][1]["symbol"] == "ABCD"
        assert page["quotes"][1]["name"] == ""
        assert page["quotes"][1]["raw_payload"]["name"] == ""

    def test_listing_status_rejects_a_second_page_without_spending_a_request(self):
        with (
            patch("app.providers.alpha_vantage.settings") as mock_settings,
            patch("app.providers.alpha_vantage.httpx.get") as get,
        ):
            mock_settings.ALPHA_VANTAGE_API_KEY = "key"
            with pytest.raises(ProviderResponseError, match="full CSV in one response"):
                AlphaVantageProvider().discover_universe_page("EQUITY", 1000)
        get.assert_not_called()

    def test_ipo_calendar_becomes_bounded_market_events(self):
        response = MagicMock()
        response.text = (
            "symbol,name,ipoDate,status\n"
            "NEW,New Corp,2024-01-02,expected\n"
            "OLD,Old Corp,2023-12-31,completed\n"
        )
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.alpha_vantage.settings") as mock_settings,
            patch("app.providers.alpha_vantage.httpx.get", return_value=response) as get,
        ):
            mock_settings.ALPHA_VANTAGE_API_KEY = "key"
            events = AlphaVantageProvider().fetch_market_events(
                start=date(2024, 1, 1), end=date(2024, 1, 3)
            )

        assert len(events) == 1
        assert events[0].event_type == "ipo"
        assert events[0].event_key == "alpha_vantage:ipo:NEW:2024-01-02"
        assert events[0].effective_date == date(2024, 1, 2)
        assert events[0].is_provisional is True
        assert get.call_args.kwargs["params"]["function"] == "IPO_CALENDAR"

    def test_earnings_calendar_becomes_bounded_market_events(self):
        response = MagicMock()
        response.text = (
            "symbol,name,reportDate,fiscalDateEnding,estimate,currency\n"
            "AAPL,Apple Inc.,2024-01-02,2023-12-30,2.10,USD\n"
            "MSFT,Microsoft Corp.,2024-01-05,2023-12-31,2.75,USD\n"
        )
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.alpha_vantage.settings") as mock_settings,
            patch("app.providers.alpha_vantage.httpx.get", return_value=response) as get,
        ):
            mock_settings.ALPHA_VANTAGE_API_KEY = "key"
            events = AlphaVantageProvider().fetch_earnings_calendar(
                horizon="3month",
                start=date(2024, 1, 1),
                end=date(2024, 1, 3),
            )

        assert len(events) == 1
        assert events[0].event_type == "earnings"
        assert events[0].event_key == "alpha_vantage:earnings_calendar:AAPL:2024-01-02"
        assert events[0].effective_date == date(2024, 1, 2)
        assert events[0].source_version == "EARNINGS_CALENDAR:3month"
        assert get.call_args.kwargs["params"] == {
            "function": "EARNINGS_CALENDAR",
            "apikey": "key",
            "horizon": "3month",
        }

    def test_earnings_calendar_rejects_unknown_horizon(self):
        with pytest.raises(ProviderResponseError, match="horizon must be"):
            AlphaVantageProvider().fetch_earnings_calendar(horizon="1year")

    def test_earnings_calendar_rejects_invalid_report_date(self):
        response = MagicMock(status_code=200)
        response.text = "symbol,name,reportDate\nAAPL,Apple Inc.,not-a-date\n"
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.alpha_vantage.settings") as configured,
            patch("app.providers.alpha_vantage.httpx.get", return_value=response),
        ):
            configured.ALPHA_VANTAGE_API_KEY = "key"
            with pytest.raises(ProviderResponseError, match="earnings-calendar date"):
                AlphaVantageProvider().fetch_earnings_calendar()

    def test_earnings_history_normalizes_annual_and_quarterly_rows(self):
        response = MagicMock()
        response.json.return_value = {
            "symbol": "AAPL",
            "annualEarnings": [
                {"fiscalDateEnding": "2023-09-30", "reportedEPS": "6.13"},
            ],
            "quarterlyEarnings": [
                {
                    "fiscalDateEnding": "2024-03-30",
                    "reportedDate": "2024-05-02",
                    "reportedEPS": "1.53",
                    "estimatedEPS": "1.50",
                    "surprise": "0.03",
                    "surprisePercentage": "2.0",
                },
                {
                    "fiscalDateEnding": "2024-06-29",
                    "reportedDate": "",
                    "reportedEPS": "None",
                    "estimatedEPS": "1.35",
                },
            ],
        }
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.alpha_vantage.settings") as configured,
            patch("app.providers.alpha_vantage.httpx.get", return_value=response) as get,
        ):
            configured.ALPHA_VANTAGE_API_KEY = "key"
            events = AlphaVantageProvider().fetch_instrument_events("aapl")

        assert [event.event_type for event in events] == [
            InstrumentEventType.EARNINGS,
            InstrumentEventType.EARNINGS,
            InstrumentEventType.EARNINGS_ESTIMATE,
        ]
        assert [event.event_time.date() for event in events] == [
            date(2023, 9, 30),
            date(2024, 5, 2),
            date(2024, 6, 29),
        ]
        assert str(events[1].eps_actual) == "1.53"
        assert str(events[1].eps_estimate) == "1.50"
        assert str(events[1].eps_surprise_pct) == "2.0"
        assert events[2].time_hint is EventTimeHint.UNKNOWN
        assert events[0].source_event_key.startswith("alpha_vantage:earnings:annual:AAPL:")
        assert get.call_args.kwargs["params"] == {
            "function": "EARNINGS",
            "apikey": "key",
            "symbol": "AAPL",
        }

    @pytest.mark.parametrize(
        "payload,match",
        [
            ({"annualEarnings": [], "quarterlyEarnings": "not-an-array"}, "quarterlyEarnings"),
            (
                {"annualEarnings": [{"reportedEPS": "1.2"}], "quarterlyEarnings": []},
                "fiscalDateEnding",
            ),
            (
                {
                    "annualEarnings": [],
                    "quarterlyEarnings": [
                        {"fiscalDateEnding": "2024-03-30", "reportedDate": "not-a-date"}
                    ],
                },
                "reportedDate",
            ),
            (
                {
                    "annualEarnings": [],
                    "quarterlyEarnings": [{"fiscalDateEnding": "2024-03-30", "reportedEPS": "NaN"}],
                },
                "reportedEPS",
            ),
        ],
    )
    def test_earnings_history_rejects_malformed_rows(self, payload, match):
        response = MagicMock(status_code=200)
        response.json.return_value = payload
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.alpha_vantage.settings") as configured,
            patch("app.providers.alpha_vantage.httpx.get", return_value=response),
        ):
            configured.ALPHA_VANTAGE_API_KEY = "key"
            with pytest.raises(ProviderResponseError, match=match):
                AlphaVantageProvider().fetch_instrument_events("AAPL")

    def test_http_success_error_message_is_typed(self):
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {"Error Message": "Invalid API call."}
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.alpha_vantage.settings") as configured,
            patch("app.providers.alpha_vantage.httpx.get", return_value=response),
        ):
            configured.ALPHA_VANTAGE_API_KEY = "key"
            with pytest.raises(ProviderResponseError) as exc_info:
                AlphaVantageProvider().fetch_ohlcv(
                    "AAPL",
                    Timeframe.D1,
                    datetime(2024, 1, 1, tzinfo=UTC),
                    datetime(2024, 2, 1, tzinfo=UTC),
                    adjusted=False,
                )
        assert exc_info.value.provider_name == "alpha_vantage"

    def test_csv_endpoint_error_message_is_typed(self):
        response = MagicMock()
        response.status_code = 200
        response.text = '{"Error Message":"Invalid API call."}'
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.alpha_vantage.settings") as configured,
            patch("app.providers.alpha_vantage.httpx.get", return_value=response),
        ):
            configured.ALPHA_VANTAGE_API_KEY = "key"
            with pytest.raises(ProviderResponseError):
                AlphaVantageProvider().discover_universe_page("EQUITY", 0)

    def test_transport_failure_is_typed(self):
        failure = httpx.ConnectError(
            "connection failed",
            request=httpx.Request("GET", "https://www.alphavantage.co/query"),
        )
        with (
            patch("app.providers.alpha_vantage.settings") as configured,
            patch("app.providers.alpha_vantage.httpx.get", side_effect=failure),
        ):
            configured.ALPHA_VANTAGE_API_KEY = "key"
            with pytest.raises(ProviderResponseError) as exc_info:
                AlphaVantageProvider().search_instruments("AAPL")
        assert exc_info.value.provider_name == "alpha_vantage"

    def test_invalid_json_is_typed(self):
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.status_code = 200
        response.json.side_effect = ValueError("malformed payload")
        with (
            patch("app.providers.alpha_vantage.settings") as configured,
            patch("app.providers.alpha_vantage.httpx.get", return_value=response),
        ):
            configured.ALPHA_VANTAGE_API_KEY = "key"
            with pytest.raises(ProviderResponseError) as exc_info:
                AlphaVantageProvider().search_instruments("AAPL")
        assert exc_info.value.provider_name == "alpha_vantage"

    @pytest.mark.parametrize(
        "payload",
        [
            {"bestMatches": "not-an-array"},
            {"bestMatches": [{"1. symbol": "AAPL"}, "not-a-row"]},
        ],
    )
    def test_symbol_search_rejects_malformed_rows(self, payload):
        response = MagicMock(status_code=200)
        response.json.return_value = payload
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.alpha_vantage.settings") as configured,
            patch("app.providers.alpha_vantage.httpx.get", return_value=response),
        ):
            configured.ALPHA_VANTAGE_API_KEY = "key"
            with pytest.raises(ProviderResponseError, match="Alpha Vantage"):
                AlphaVantageProvider().search_instruments("AAPL")

    @pytest.mark.parametrize(
        "payload",
        [
            {"Time Series (Daily)": "not-an-object"},
            {"Time Series (Daily)": {"2024-01-02": "not-a-row"}},
            {"Time Series (Daily)": {"2024-01-02": {"1. open": "1"}}},
        ],
    )
    def test_daily_history_rejects_malformed_rows(self, payload):
        response = MagicMock(status_code=200)
        response.json.return_value = payload
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.alpha_vantage.settings") as configured,
            patch("app.providers.alpha_vantage.httpx.get", return_value=response),
        ):
            configured.ALPHA_VANTAGE_API_KEY = "key"
            with pytest.raises(ProviderResponseError, match="Alpha Vantage"):
                AlphaVantageProvider().fetch_ohlcv(
                    "AAPL",
                    Timeframe.D1,
                    datetime(2024, 1, 1, tzinfo=UTC),
                    datetime(2024, 1, 5, tzinfo=UTC),
                    adjusted=False,
                )

    def test_non_rate_limit_http_failure_is_typed(self):
        response = httpx.Response(
            500,
            request=httpx.Request("GET", "https://www.alphavantage.co/query"),
        )
        with (
            patch("app.providers.alpha_vantage.settings") as configured,
            patch("app.providers.alpha_vantage.httpx.get", return_value=response),
        ):
            configured.ALPHA_VANTAGE_API_KEY = "key"
            with pytest.raises(ProviderResponseError) as exc_info:
                AlphaVantageProvider().search_instruments("AAPL")
        assert exc_info.value.provider_name == "alpha_vantage"

    def test_listing_csv_rejects_missing_columns(self):
        response = MagicMock(status_code=200)
        response.text = "symbol,name\nAAPL,Apple\n"
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.alpha_vantage.settings") as configured,
            patch("app.providers.alpha_vantage.httpx.get", return_value=response),
        ):
            configured.ALPHA_VANTAGE_API_KEY = "key"
            with pytest.raises(ProviderResponseError, match="listing CSV"):
                AlphaVantageProvider().discover_universe_page("EQUITY", 0)

    def test_ipo_csv_rejects_invalid_dates(self):
        response = MagicMock(status_code=200)
        response.text = "symbol,name,ipoDate\nNEW,New Corp,not-a-date\n"
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.alpha_vantage.settings") as configured,
            patch("app.providers.alpha_vantage.httpx.get", return_value=response),
        ):
            configured.ALPHA_VANTAGE_API_KEY = "key"
            with pytest.raises(ProviderResponseError, match="invalid IPO date"):
                AlphaVantageProvider().fetch_market_events()

    def test_ipo_csv_information_message_is_typed_as_rate_limit(self):
        response = MagicMock(status_code=200)
        response.text = (
            "symbol,name,ipoDate,priceRangeLow,priceRangeHigh,currency,exchange\nI,n,f,o,r,m,a\n"
        )
        response.raise_for_status.return_value = None
        before = datetime.now(UTC) + timedelta(days=1)
        with (
            patch("app.providers.alpha_vantage.settings") as configured,
            patch("app.providers.alpha_vantage.httpx.get", return_value=response),
        ):
            configured.ALPHA_VANTAGE_API_KEY = "key"
            with pytest.raises(ProviderRateLimitError) as exc_info:
                AlphaVantageProvider().fetch_market_events()
        after = datetime.now(UTC) + timedelta(days=1)
        assert before <= exc_info.value.retry_at <= after
        assert str(exc_info.value) == (
            "Alpha Vantage CSV response indicates the documented daily request capacity"
        )
        assert "symbol,name" not in str(exc_info.value)

    def test_json_daily_capacity_message_gets_provider_window(self):
        response = MagicMock(status_code=200)
        response.json.return_value = {
            "Information": "The standard API call frequency is 25 requests per day."
        }
        response.headers = {"X-RateLimit-Remaining": "0"}
        response.raise_for_status.return_value = None
        before = datetime.now(UTC) + timedelta(days=1)
        with (
            patch("app.providers.alpha_vantage.settings") as configured,
            patch("app.providers.alpha_vantage.httpx.get", return_value=response),
        ):
            configured.ALPHA_VANTAGE_API_KEY = "key"
            with pytest.raises(ProviderRateLimitError) as exc_info:
                AlphaVantageProvider().search_instruments("AAPL")
        after = datetime.now(UTC) + timedelta(days=1)
        assert before <= exc_info.value.retry_at <= after
        assert exc_info.value.headers == {"X-RateLimit-Remaining": "0"}


class TestCryptoProviderErrorEnvelopes:
    def test_kraken_http_success_error_array_is_typed(self):
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {"error": ["EQuery:Unknown asset pair"]}
        response.raise_for_status.return_value = None
        with (
            patch(
                "app.providers.crypto_market_data.kraken_market_data_use_authority_missing",
                return_value=[],
            ),
            patch("app.providers.crypto_market_data.httpx.get", return_value=response),
        ):
            with pytest.raises(ProviderResponseError) as exc_info:
                KrakenProvider().get_current_price("BTC-USD")
        assert exc_info.value.provider_name == "kraken"


class TestFREDOHLCVParsing:
    @staticmethod
    def _authorize_fred_fixture_use(configured):
        configured.FRED_APPLICATION_USER_SCOPE = "owner_personal_only"
        configured.FRED_APPLICATION_USER_SCOPE_EVIDENCE = "unit test fixture"
        configured.FRED_PERSISTED_STORAGE_AUTHORIZED = True
        configured.FRED_PERSISTED_STORAGE_AUTHORITY_EVIDENCE = "unit test fixture"
        configured.FRED_AUTOMATED_USE_AUTHORIZED = True
        configured.FRED_AUTOMATED_USE_AUTHORITY_EVIDENCE = "unit test fixture"
        configured.FRED_SERIES_RIGHTS_EVIDENCE = {
            series_id: "unit test fixture" for series_id in app_config.FRED_MAPPED_SERIES_IDS
        }

    def test_scalar_observation_becomes_ohlc_bar(self):
        provider = FREDProvider()
        fake_observations = {
            "observations": [
                {"date": "2024-01-02", "value": "4.52"},
                {"date": "2024-01-03", "value": "4.55"},
                {"date": "2024-01-04", "value": "."},  # FRED missing-data marker
            ]
        }
        mock_resp = MagicMock()
        mock_resp.json.return_value = fake_observations
        mock_resp.raise_for_status.return_value = None

        with (
            patch("app.providers.fred.settings") as mock_settings,
            patch("app.providers.fred.httpx.get", return_value=mock_resp),
        ):
            mock_settings.FRED_API_KEY = "key"
            self._authorize_fred_fixture_use(mock_settings)
            bars = provider.fetch_ohlcv(
                "^TNX",
                Timeframe.D1,
                datetime(2024, 1, 1, tzinfo=UTC),
                datetime(2024, 1, 10, tzinfo=UTC),
            )

        assert len(bars) == 2  # the "." observation is skipped
        assert float(bars[0].open) == float(bars[0].close) == 4.52
        assert float(bars[0].high) == float(bars[0].low) == 4.52
        assert bars[0].volume is None

    def test_history_rejects_shared_application_key_before_transport(self):
        provider = FREDProvider()
        with (
            patch("app.providers.fred.settings") as configured,
            patch("app.providers.fred.httpx.get") as get,
        ):
            configured.FRED_API_KEY = "key"
            self._authorize_fred_fixture_use(configured)
            configured.FRED_APPLICATION_USER_SCOPE = "shared_application_key"
            with pytest.raises(ProviderNotConfiguredError, match="FRED_APPLICATION_USER_SCOPE"):
                provider.fetch_ohlcv(
                    "^TNX",
                    Timeframe.D1,
                    datetime(2024, 1, 1, tzinfo=UTC),
                    datetime(2024, 1, 10, tzinfo=UTC),
                )
        get.assert_not_called()

    def test_history_requires_exact_series_rights_before_transport(self):
        provider = FREDProvider()
        with (
            patch("app.providers.fred.settings") as configured,
            patch("app.providers.fred.httpx.get") as get,
        ):
            configured.FRED_API_KEY = "key"
            configured.FRED_PERSISTED_STORAGE_AUTHORIZED = True
            configured.FRED_PERSISTED_STORAGE_AUTHORITY_EVIDENCE = "unit test evidence"
            configured.FRED_AUTOMATED_USE_AUTHORIZED = True
            configured.FRED_AUTOMATED_USE_AUTHORITY_EVIDENCE = "unit test evidence"
            configured.FRED_SERIES_RIGHTS_EVIDENCE = {}
            with pytest.raises(ProviderNotConfiguredError, match="DGS10"):
                provider.fetch_ohlcv(
                    "^TNX",
                    Timeframe.D1,
                    datetime(2024, 1, 1, tzinfo=UTC),
                    datetime(2024, 1, 10, tzinfo=UTC),
                )
        get.assert_not_called()

    def test_http_429_is_typed_instead_of_becoming_empty_success(self):
        provider = FREDProvider()
        response = httpx.Response(
            429,
            headers={"retry-after": "2", "x-rate-limit-remaining": "0"},
            request=httpx.Request("GET", "https://api.stlouisfed.org/fred/series/observations"),
        )
        with (
            patch("app.providers.fred.settings") as mock_settings,
            patch("app.providers.fred.httpx.get", return_value=response),
        ):
            mock_settings.FRED_API_KEY = "key"
            self._authorize_fred_fixture_use(mock_settings)
            with pytest.raises(ProviderRateLimitError) as exc_info:
                provider.fetch_ohlcv(
                    "^TNX",
                    Timeframe.D1,
                    datetime(2024, 1, 1, tzinfo=UTC),
                    datetime(2024, 1, 10, tzinfo=UTC),
                )

        assert exc_info.value.provider_name == "fred"
        assert exc_info.value.status_code == 429
        assert exc_info.value.headers["retry-after"] == "2"
        assert exc_info.value.retry_at is not None

    def test_latest_price_http_429_is_typed(self):
        provider = FREDProvider()
        response = httpx.Response(
            429,
            headers={"retry-after": "3"},
            request=httpx.Request("GET", "https://api.stlouisfed.org/fred/series/observations"),
        )
        with (
            patch("app.providers.fred.settings") as mock_settings,
            patch("app.providers.fred.httpx.get", return_value=response),
        ):
            mock_settings.FRED_API_KEY = "key"
            self._authorize_fred_fixture_use(mock_settings)
            with pytest.raises(ProviderRateLimitError):
                provider.get_current_price("^TNX")

    def test_http_success_error_code_is_typed(self):
        provider = FREDProvider()
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {
            "error_code": 400,
            "error_message": "Bad series request",
        }
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.fred.settings") as configured,
            patch("app.providers.fred.httpx.get", return_value=response),
        ):
            configured.FRED_API_KEY = "key"
            self._authorize_fred_fixture_use(configured)
            with pytest.raises(ProviderResponseError) as exc_info:
                provider.fetch_ohlcv(
                    "^TNX",
                    Timeframe.D1,
                    datetime(2024, 1, 1, tzinfo=UTC),
                    datetime(2024, 2, 1, tzinfo=UTC),
                )
        assert exc_info.value.provider_name == "fred"

    def test_transport_failures_are_typed_instead_of_empty_history(self):
        provider = FREDProvider()
        failure = httpx.ConnectError(
            "connection failed",
            request=httpx.Request("GET", "https://api.stlouisfed.org/fred/series/observations"),
        )
        with (
            patch("app.providers.fred.settings") as configured,
            patch("app.providers.fred.httpx.get", side_effect=failure),
        ):
            configured.FRED_API_KEY = "key"
            self._authorize_fred_fixture_use(configured)
            with pytest.raises(ProviderResponseError) as exc_info:
                provider.fetch_ohlcv(
                    "^TNX",
                    Timeframe.D1,
                    datetime(2024, 1, 1, tzinfo=UTC),
                    datetime(2024, 2, 1, tzinfo=UTC),
                )
        assert exc_info.value.provider_name == "fred"

    def test_invalid_json_is_typed_instead_of_empty_history(self):
        provider = FREDProvider()
        response = MagicMock()
        response.json.side_effect = ValueError("malformed payload")
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.fred.settings") as configured,
            patch("app.providers.fred.httpx.get", return_value=response),
        ):
            configured.FRED_API_KEY = "key"
            self._authorize_fred_fixture_use(configured)
            with pytest.raises(ProviderResponseError) as exc_info:
                provider.fetch_ohlcv(
                    "^TNX",
                    Timeframe.D1,
                    datetime(2024, 1, 1, tzinfo=UTC),
                    datetime(2024, 2, 1, tzinfo=UTC),
                )
        assert exc_info.value.provider_name == "fred"

    @pytest.mark.parametrize(
        "payload",
        [
            {"observations": "not-an-array"},
            {"observations": [{"date": "2024-01-02", "value": "4.5"}, "not-a-row"]},
            {"observations": [{"date": "2024-01-02", "value": "NaN"}]},
            {"observations": [{"date": "not-a-date", "value": "4.5"}]},
        ],
    )
    def test_malformed_observations_are_typed(self, payload):
        provider = FREDProvider()
        response = MagicMock(status_code=200)
        response.json.return_value = payload
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.fred.settings") as configured,
            patch("app.providers.fred.httpx.get", return_value=response),
        ):
            configured.FRED_API_KEY = "key"
            self._authorize_fred_fixture_use(configured)
            with pytest.raises(ProviderResponseError, match="FRED"):
                provider.fetch_ohlcv(
                    "^TNX",
                    Timeframe.D1,
                    datetime(2024, 1, 1, tzinfo=UTC),
                    datetime(2024, 1, 10, tzinfo=UTC),
                )

    def test_non_rate_limit_http_failure_is_typed_instead_of_empty_history(self):
        provider = FREDProvider()
        response = httpx.Response(
            500,
            request=httpx.Request("GET", "https://api.stlouisfed.org/fred/series/observations"),
        )
        with (
            patch("app.providers.fred.settings") as configured,
            patch("app.providers.fred.httpx.get", return_value=response),
        ):
            configured.FRED_API_KEY = "key"
            self._authorize_fred_fixture_use(configured)
            with pytest.raises(ProviderResponseError) as exc_info:
                provider.fetch_ohlcv(
                    "^TNX",
                    Timeframe.D1,
                    datetime(2024, 1, 1, tzinfo=UTC),
                    datetime(2024, 1, 10, tzinfo=UTC),
                )
        assert exc_info.value.provider_name == "fred"


# ── CoinGecko ─────────────────────────────────────────────────────────────────


def _authorize_coingecko_test_settings(configured):
    configured.COINGECKO_MARKET_DATA_USE_AUTHORIZED = True
    configured.COINGECKO_MARKET_DATA_USE_AUTHORITY_REFERENCE = "fixture-only written authority"
    configured.COINGECKO_MARKET_DATA_USE_AUTHORITY_SCOPE = (
        "written_api_use_archive_audience_attribution_and_retention_after_termination"
    )
    configured.COINGECKO_MARKET_DATA_USE_REVIEWED_AT = datetime.now(UTC) - timedelta(minutes=1)
    configured.COINGECKO_MARKET_DATA_USE_EXPIRES_AT = None


class TestCoinGeckoCredentialWarning:
    def test_missing_key_is_explicit(self, caplog):
        provider = CoinGeckoProvider()
        with patch("app.providers.coingecko.settings") as mock_settings:
            mock_settings.COINGECKO_API_KEY = ""
            with pytest.raises(ProviderNotConfiguredError):
                provider._headers()

    def test_missing_key_does_not_call_network(self, caplog):
        provider = CoinGeckoProvider()
        with patch("app.providers.coingecko.settings") as mock_settings:
            mock_settings.COINGECKO_API_KEY = ""
            with pytest.raises(ProviderNotConfiguredError):
                provider._headers()

    def test_includes_key_header_when_configured(self):
        provider = CoinGeckoProvider()
        with patch("app.providers.coingecko.settings") as mock_settings:
            mock_settings.COINGECKO_API_KEY = "demo-key-123"
            _authorize_coingecko_test_settings(mock_settings)
            headers = provider._headers()
        assert headers == {"x-cg-demo-api-key": "demo-key-123"}

    def test_missing_persistent_data_authority_blocks_before_network_access(self):
        provider = CoinGeckoProvider()
        with (
            patch("app.providers.coingecko.settings") as configured,
            patch("app.providers.coingecko.httpx.get") as get,
        ):
            configured.COINGECKO_API_KEY = "demo-key-123"
            with pytest.raises(ProviderNotConfiguredError, match="not authorized"):
                provider.search_instruments("bitcoin", limit=1)
        get.assert_not_called()

    def test_account_usage_maps_provider_monthly_counters_and_calendar_reset(self, monkeypatch):
        provider = CoinGeckoProvider()
        monkeypatch.setattr(app_config.settings, "COINGECKO_REVIEWED_PLAN", "basic")
        payload = {
            "plan": "Basic",
            "rate_limit_request_per_minute": 100,
            "monthly_call_credit": 10000,
            "current_total_monthly_calls": 321,
            "current_remaining_monthly_calls": 9679,
            "api_key_rate_limit_request_per_minute": 100,
            "api_key_monthly_call_credit": 10000,
            "api_key_current_total_monthly_calls": 29,
        }
        with patch.object(provider, "_get", return_value=payload) as get:
            usage = provider.fetch_account_usage()
        get.assert_called_once_with("/key")
        assert usage.provider == "coingecko"
        assert usage.account_plan == "Basic"
        dimensions = {item.name: item for item in usage.dimensions}
        assert dimensions["calls_per_month"].limit == 10000
        assert dimensions["calls_per_month"].consumed == 29
        assert dimensions["calls_per_month"].remaining == 9971
        assert dimensions["calls_per_month"].reset_at == datetime(
            usage.observed_at.year + (usage.observed_at.month == 12),
            1 if usage.observed_at.month == 12 else usage.observed_at.month + 1,
            1,
            tzinfo=UTC,
        )
        assert dimensions["calls_per_minute"].limit == 100
        assert dimensions["calls_per_minute"].remaining is None
        assert dimensions["calls_per_minute"].consumed is None

    def test_account_usage_rejects_inconsistent_provider_counters(self, monkeypatch):
        provider = CoinGeckoProvider()
        monkeypatch.setattr(app_config.settings, "COINGECKO_REVIEWED_PLAN", "basic")
        with patch.object(
            provider,
            "_get",
            return_value={
                "plan": "Basic",
                "rate_limit_request_per_minute": 100,
                "monthly_call_credit": 10000,
                "current_total_monthly_calls": 321,
                "current_remaining_monthly_calls": 9678,
                "api_key_rate_limit_request_per_minute": 100,
                "api_key_monthly_call_credit": 10000,
                "api_key_current_total_monthly_calls": 10001,
            },
        ):
            with pytest.raises(ProviderResponseError, match="inconsistent API-key counters"):
                provider.fetch_account_usage()

    def test_account_usage_requires_key_specific_counters(self, monkeypatch):
        provider = CoinGeckoProvider()
        monkeypatch.setattr(app_config.settings, "COINGECKO_REVIEWED_PLAN", "basic")
        with patch.object(
            provider,
            "_get",
            return_value={
                "plan": "Basic",
                "rate_limit_request_per_minute": 100,
                "monthly_call_credit": 10000,
                "current_total_monthly_calls": 321,
                "current_remaining_monthly_calls": 9679,
            },
        ):
            with pytest.raises(ProviderResponseError, match="api_key_monthly_call_credit"):
                provider.fetch_account_usage()

    def test_demo_account_usage_is_rejected_before_network_access(self, monkeypatch):
        provider = CoinGeckoProvider()
        monkeypatch.setattr(app_config.settings, "COINGECKO_REVIEWED_PLAN", "demo")
        with patch.object(provider, "_get") as get:
            with pytest.raises(ProviderNotConfiguredError, match="Pro-only"):
                provider.fetch_account_usage()
        get.assert_not_called()

    def test_profile_uses_ranked_symbol_search_before_metadata_fetch(self):
        provider = CoinGeckoProvider()
        search_response = MagicMock()
        search_response.status_code = 200
        search_response.content = b"search"
        search_response.headers = {}
        search_response.raise_for_status.return_value = None
        search_response.json.return_value = {
            "coins": [
                {"id": "bitcoin", "symbol": "BTC", "name": "Bitcoin"},
                {"id": "unrelated-btc", "symbol": "BTC", "name": "Unrelated BTC"},
            ]
        }
        profile_response = MagicMock()
        profile_response.status_code = 200
        profile_response.content = b"profile"
        profile_response.headers = {}
        profile_response.raise_for_status.return_value = None
        profile_response.json.return_value = {
            "id": "bitcoin",
            "symbol": "btc",
            "name": "Bitcoin",
            "description": {"en": ""},
            "market_data": {},
            "platforms": {},
            "links": {"homepage": [""]},
        }
        with (
            patch("app.providers.coingecko.settings") as configured,
            patch(
                "app.providers.coingecko.httpx.get",
                side_effect=[search_response, profile_response],
            ) as get,
        ):
            configured.COINGECKO_API_KEY = "demo-key-123"
            _authorize_coingecko_test_settings(configured)
            profile = provider.get_instrument_profile("BTC-USD")

        assert profile is not None
        assert profile.extra["coingecko_id"] == "bitcoin"
        assert get.call_count == 2

    def test_discovery_returns_empty_for_non_crypto(self):
        provider = CoinGeckoProvider()
        result = provider.discover_universe_page("EQUITY", 0)
        assert result == {"total": 0, "quotes": []}

    def test_discovery_retains_native_identity_and_full_market_row(self):
        provider = CoinGeckoProvider()
        source_row = {
            "id": "example-token",
            "symbol": "ext",
            "name": "Example Token",
            "market_cap": 1234,
            "fully_diluted_valuation": 2345,
            "platforms": {"ethereum": "0xabc"},
        }
        response = MagicMock(status_code=200)
        response.json.return_value = [source_row]
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.coingecko.settings") as configured,
            patch("app.providers.coingecko.httpx.get", return_value=response),
        ):
            configured.COINGECKO_API_KEY = "demo-key-123"
            _authorize_coingecko_test_settings(configured)
            page = provider.discover_universe_page("CRYPTOCURRENCY", 0)

        assert page["quotes"][0]["coingecko_id"] == "example-token"
        assert page["quotes"][0]["raw_payload"] == source_row
        assert page["quotes"][0]["symbol"] == "EXT-USD"
        assert page["complete"] is True
        assert page["next_offset"] is None

    def test_discovery_continues_past_a_full_page_without_inventing_total(self):
        provider = CoinGeckoProvider()
        source_rows = [
            {
                "id": f"coin-{index}",
                "symbol": f"c{index}",
                "name": f"Coin {index}",
            }
            for index in range(250)
        ]
        response = MagicMock(status_code=200)
        response.json.return_value = source_rows
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.coingecko.settings") as configured,
            patch("app.providers.coingecko.httpx.get", return_value=response),
        ):
            configured.COINGECKO_API_KEY = "demo-key-123"
            _authorize_coingecko_test_settings(configured)
            page = provider.discover_universe_page("CRYPTOCURRENCY", 0)

        assert page["total"] is None
        assert page["next_offset"] == 250
        assert page["complete"] is False
        assert page["quotes"][-1]["raw_payload"] == source_rows[-1]

    def test_supported_discovery_types(self):
        assert CoinGeckoProvider().supported_discovery_types() == ["CRYPTOCURRENCY"]

    def test_transport_failure_is_typed(self):
        failure = httpx.ConnectError(
            "connection failed",
            request=httpx.Request("GET", "https://api.coingecko.com/api/v3/search"),
        )
        with (
            patch("app.providers.coingecko.settings") as configured,
            patch("app.providers.coingecko.httpx.get", side_effect=failure),
        ):
            configured.COINGECKO_API_KEY = "demo-key-123"
            _authorize_coingecko_test_settings(configured)
            with pytest.raises(ProviderResponseError) as exc_info:
                CoinGeckoProvider().search_instruments("BTC")
        assert exc_info.value.provider_name == "coingecko"

    @pytest.mark.parametrize(
        "payload",
        [
            {"coins": "not-an-array"},
            {"coins": [{"id": "bitcoin", "symbol": "BTC"}, "not-a-row"]},
            {"coins": [{"id": "bitcoin", "name": "Bitcoin"}]},
        ],
    )
    def test_search_rejects_malformed_coin_rows(self, payload):
        response = MagicMock(status_code=200)
        response.json.return_value = payload
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.coingecko.settings") as configured,
            patch("app.providers.coingecko.httpx.get", return_value=response),
        ):
            configured.COINGECKO_API_KEY = "demo-key-123"
            _authorize_coingecko_test_settings(configured)
            with pytest.raises(ProviderResponseError, match="CoinGecko"):
                CoinGeckoProvider().search_instruments("BTC")

    @pytest.mark.parametrize("payload", ["not-an-array", [{"symbol": "btc"}, "not-a-row"]])
    def test_discovery_rejects_malformed_market_rows(self, payload):
        response = MagicMock(status_code=200)
        response.json.return_value = payload
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.coingecko.settings") as configured,
            patch("app.providers.coingecko.httpx.get", return_value=response),
        ):
            configured.COINGECKO_API_KEY = "demo-key-123"
            _authorize_coingecko_test_settings(configured)
            with pytest.raises(ProviderResponseError, match="CoinGecko"):
                CoinGeckoProvider().discover_universe_page("CRYPTOCURRENCY", 0)

    def test_non_rate_limit_http_failure_is_typed(self):
        response = httpx.Response(
            500,
            request=httpx.Request("GET", "https://api.coingecko.com/api/v3/search"),
        )
        with (
            patch("app.providers.coingecko.settings") as configured,
            patch("app.providers.coingecko.httpx.get", return_value=response),
        ):
            configured.COINGECKO_API_KEY = "demo-key-123"
            _authorize_coingecko_test_settings(configured)
            with pytest.raises(ProviderResponseError) as exc_info:
                CoinGeckoProvider().search_instruments("BTC")
        assert exc_info.value.provider_name == "coingecko"

    def test_invalid_json_is_typed(self):
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.status_code = 200
        response.json.side_effect = ValueError("malformed payload")
        with (
            patch("app.providers.coingecko.settings") as configured,
            patch("app.providers.coingecko.httpx.get", return_value=response),
        ):
            configured.COINGECKO_API_KEY = "demo-key-123"
            _authorize_coingecko_test_settings(configured)
            with pytest.raises(ProviderResponseError) as exc_info:
                CoinGeckoProvider().search_instruments("BTC")
        assert exc_info.value.provider_name == "coingecko"


# ── EDGAR ticker map parsing ──────────────────────────────────────────────────


class TestEdgarTickerMap:
    @pytest.fixture(autouse=True)
    def _configured_sec_user_agent(self, monkeypatch):
        monkeypatch.setattr(
            "app.providers.edgar.settings.EDGAR_USER_AGENT",
            "charting-platform unit-test test@example.invalid",
        )

    def test_missing_user_agent_is_explicit(self):
        with patch("app.providers.edgar.settings") as configured:
            configured.EDGAR_USER_AGENT = ""
            with pytest.raises(ProviderNotConfiguredError):
                EdgarProvider()._headers()

    def test_placeholder_user_agent_is_explicit(self):
        with patch("app.providers.edgar.settings") as configured:
            configured.EDGAR_USER_AGENT = "charting-platform your.email@example.com"
            with pytest.raises(ProviderNotConfiguredError):
                EdgarProvider()._headers()

            configured.EDGAR_USER_AGENT = "ChartingPlatform <real contact email>"
            with pytest.raises(ProviderNotConfiguredError):
                EdgarProvider()._headers()

    def test_sec_exchange_directory_pages_all_reported_us_venues(self):
        import app.providers.edgar as edgar_module

        edgar_module._exchange_directory = []
        edgar_module._exchange_directory_ts = 0.0
        fake_response = {
            "fields": ["cik", "name", "ticker", "exchange"],
            "data": [
                [320193, "Apple Inc.", "AAPL", "Nasdaq"],
                [66740, "Berkshire Hathaway Inc.", "BRK-B", "NYSE"],
                [1018724, "AMC Networks Inc.", "AMCX", "NYSE American"],
            ],
        }
        mock_resp = MagicMock()
        mock_resp.json.return_value = fake_response
        mock_resp.raise_for_status.return_value = None

        with patch("app.providers.edgar.httpx.get", return_value=mock_resp):
            page = EdgarProvider().discover_universe_page("EQUITY", 0)

        assert page["total"] == 3
        assert [(row["symbol"], row["exchange"], row["sec_cik"]) for row in page["quotes"]] == [
            ("AAPL", "Nasdaq", 320193),
            ("AMCX", "NYSE American", 1018724),
            ("BRK-B", "NYSE", 66740),
        ]
        assert page["offset"] == 0
        assert page["limit"] == 250
        assert page["complete"] is True
        assert page["next_offset"] is None
        assert page["quotes"][0]["source_record"] == {
            "cik": 320193,
            "name": "Apple Inc.",
            "ticker": "AAPL",
            "exchange": "Nasdaq",
        }
        assert len(page["source_fingerprint"]) == 64
        assert EdgarProvider().discover_universe_page("ETF", 0) == {"total": 0, "quotes": []}

    def test_sec_exchange_directory_emits_explicit_page_continuation(self):
        import app.providers.edgar as edgar_module

        edgar_module._exchange_directory = [
            {
                "ticker": f"TICK{index}",
                "name": f"Company {index}",
                "exchange": "NYSE",
                "cik": index + 1,
                "source_record": {"ticker": f"TICK{index}", "source_field": index},
            }
            for index in range(300)
        ]
        edgar_module._exchange_directory_fingerprint = "a" * 64
        with (
            patch("app.providers.edgar.EdgarProvider._ensure_exchange_directory"),
            patch("app.providers.edgar.EdgarProvider._headers", return_value={}),
        ):
            provider = EdgarProvider()
            first = provider.discover_universe_page("EQUITY", 0)
            second = provider.discover_universe_page("EQUITY", 250)

        assert first["total"] == 300
        assert len(first["quotes"]) == 250
        assert first["next_offset"] == 250
        assert first["complete"] is False
        assert first["quotes"][0]["source_record"] == {
            "ticker": "TICK0",
            "source_field": 0,
        }
        assert len(second["quotes"]) == 50
        assert second["next_offset"] is None
        assert second["complete"] is True

    def test_sec_exchange_directory_accepts_object_rows_and_pages(self):
        import app.providers.edgar as edgar_module

        edgar_module._exchange_directory = []
        edgar_module._exchange_directory_ts = 0.0
        fake_response = {
            "0": {"cik": "1", "name": "One Corp", "ticker": "ONE", "exchange": "OTC"},
            "1": {"cik": "2", "name": "Two Corp", "ticker": "TWO", "exchange": "Cboe BZX"},
        }
        mock_resp = MagicMock()
        mock_resp.json.return_value = fake_response
        mock_resp.raise_for_status.return_value = None

        with patch("app.providers.edgar.httpx.get", return_value=mock_resp):
            first = EdgarProvider().discover_universe_page("EQUITY", 0)

        assert first["total"] == 2
        assert first["quotes"][0]["symbol"] == "ONE"
        assert first["next_offset"] is None
        assert first["complete"] is True
        empty_page = EdgarProvider().discover_universe_page("EQUITY", 250)
        assert empty_page["total"] == 2
        assert empty_page["offset"] == 250
        assert empty_page["limit"] == 250
        assert empty_page["quotes"] == []
        assert empty_page["source_fingerprint"] == first["source_fingerprint"]

    def test_sec_exchange_directory_fingerprint_changes_with_source_snapshot(self):
        import app.providers.edgar as edgar_module

        edgar_module._exchange_directory = []
        edgar_module._exchange_directory_ts = 0.0
        first_response = MagicMock()
        first_response.json.return_value = {
            "fields": ["cik", "name", "ticker", "exchange"],
            "data": [[1, "One Corp", "ONE", "NYSE"]],
        }
        first_response.raise_for_status.return_value = None
        with patch("app.providers.edgar.httpx.get", return_value=first_response):
            first = EdgarProvider().discover_universe_page("EQUITY", 0)

        edgar_module._exchange_directory = []
        edgar_module._exchange_directory_ts = 0.0
        second_response = MagicMock()
        second_response.json.return_value = {
            "fields": ["cik", "name", "ticker", "exchange"],
            "data": [[2, "Two Corp", "TWO", "Nasdaq"]],
        }
        second_response.raise_for_status.return_value = None
        with patch("app.providers.edgar.httpx.get", return_value=second_response):
            second = EdgarProvider().discover_universe_page("EQUITY", 0)

        assert first["source_fingerprint"] != second["source_fingerprint"]

    def test_sec_exchange_directory_marks_distinct_issuers_with_same_ticker_ambiguous(self):
        import app.providers.edgar as edgar_module

        edgar_module._exchange_directory = []
        edgar_module._exchange_directory_ts = 0.0
        fake_response = {
            "fields": ["cik", "name", "ticker", "exchange"],
            "data": [
                [1, "One Holdings", "DUP", "NYSE"],
                [2, "Two Holdings", "DUP", "OTC"],
                [3, "Three Holdings", "OK", "Nasdaq"],
            ],
        }
        mock_resp = MagicMock()
        mock_resp.json.return_value = fake_response
        mock_resp.raise_for_status.return_value = None

        with patch("app.providers.edgar.httpx.get", return_value=mock_resp):
            page = EdgarProvider().discover_universe_page("EQUITY", 0)

        duplicate_rows = [row for row in page["quotes"] if row["symbol"] == "DUP"]
        assert len(duplicate_rows) == 2
        assert all(len(row["identity_ambiguity"]) == 2 for row in duplicate_rows)
        assert page["quotes"][-1]["symbol"] == "OK"

    @pytest.mark.parametrize(
        "payload",
        [
            {"fields": ["cik", "name", "ticker"], "data": [[1, "One", "ONE", "EXTRA"]]},
            {"fields": ["cik", "name", "ticker"], "data": [[1, "One"], "not-a-row"]},
            {"data": [{"cik": 1}, "not-a-row"]},
            {"0": {"cik": 1, "name": "One"}, "1": "not-a-row"},
        ],
    )
    def test_sec_exchange_directory_rejects_malformed_rows(self, payload):
        import app.providers.edgar as edgar_module

        edgar_module._exchange_directory = []
        edgar_module._exchange_directory_ts = 0.0
        mock_resp = MagicMock()
        mock_resp.json.return_value = payload
        mock_resp.raise_for_status.return_value = None

        with patch("app.providers.edgar.httpx.get", return_value=mock_resp):
            with pytest.raises(ProviderResponseError, match="SEC EDGAR exchange directory"):
                EdgarProvider().discover_universe_page("EQUITY", 0)

    def test_sec_ticker_directory_rejects_malformed_rows(self):
        import app.providers.edgar as edgar_module

        edgar_module._ticker_map = {}
        edgar_module._ticker_map_ts = 0.0
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "0": {"ticker": "AAPL", "cik_str": "not-a-cik", "title": "Apple"},
        }
        mock_resp.raise_for_status.return_value = None

        with patch("app.providers.edgar.httpx.get", return_value=mock_resp):
            with pytest.raises(ProviderResponseError, match="SEC EDGAR ticker directory"):
                edgar_module._ensure_ticker_map({"User-Agent": "test test@example.invalid"})

    def test_search_instruments_uses_cached_sec_directory(self):
        import app.providers.edgar as edgar_module

        edgar_module._ticker_map = {
            "AAPL": {"cik": 320193, "title": "Apple Inc."},
            "MSFT": {"cik": 789019, "title": "Microsoft Corporation"},
        }
        edgar_module._ticker_map_ts = edgar_module._ticker_map_ts + 9999999

        results = EdgarProvider().search_instruments("apple", limit=5)

        assert [(item.symbol, item.name) for item in results] == [("AAPL", "Apple Inc.")]

    def test_sec_issuer_directory_pages_unique_ciks_and_fingerprints_the_source(self, monkeypatch):
        import app.providers.edgar as edgar_module

        ticker_map = {
            "BETA": {"cik": 20, "title": "Beta Holdings"},
            "ALPHA": {"cik": 10, "title": "Alpha Corp"},
            "ALPHA-A": {"cik": 10, "title": "Alpha Corp"},
            "DUPE": {
                "cik": None,
                "title": "DUPE",
                "identity_ambiguity": True,
                "candidates": [
                    {"cik": 30, "title": "Third Issuer"},
                    {"cik": 40, "title": "Fourth Issuer"},
                ],
            },
        }
        monkeypatch.setattr(edgar_module, "_ticker_map", ticker_map)
        monkeypatch.setattr(edgar_module, "_ticker_map_ts", edgar_module._ticker_map_ts + 9999999)

        provider = EdgarProvider()
        first = provider.discover_issuer_ciks_page(0, limit=2)
        second = provider.discover_issuer_ciks_page(2, limit=2)

        assert first["total"] == 4
        assert first["source_fingerprint"] == second["source_fingerprint"]
        assert len(first["source_fingerprint"]) == 64
        assert [row["cik"] for row in first["issuers"]] == ["0000000010", "0000000020"]
        assert first["issuers"][0]["tickers"] == ["ALPHA", "ALPHA-A"]
        assert [row["cik"] for row in second["issuers"]] == ["0000000030", "0000000040"]
        ticker_map["BETA"]["title"] = "Beta Holdings Renamed"
        changed = provider.discover_issuer_ciks_page(0, limit=2)
        assert changed["source_fingerprint"] != first["source_fingerprint"]

    @pytest.mark.parametrize(
        "offset,limit",
        [(True, 1), (-1, 1), (0, True), (0, 0), (0, 501)],
    )
    def test_sec_issuer_directory_pages_reject_invalid_bounds(self, offset, limit):
        with pytest.raises(ValueError, match="offset must be non-negative"):
            EdgarProvider().discover_issuer_ciks_page(offset, limit=limit)

    def test_ensure_ticker_map_parses_sec_json(self):
        import app.providers.edgar as edgar_module

        # Reset module cache so our fake data is loaded
        edgar_module._ticker_map = {}
        edgar_module._ticker_map_ts = 0.0

        fake_sec_response = {
            "0": {"cik_str": "320193", "ticker": "AAPL", "title": "Apple Inc."},
            "1": {"cik_str": "789019", "ticker": "MSFT", "title": "Microsoft Corporation"},
        }
        mock_resp = MagicMock()
        mock_resp.json.return_value = fake_sec_response
        mock_resp.raise_for_status.return_value = None

        with patch("app.providers.edgar.httpx.get", return_value=mock_resp):
            _ensure_ticker_map({"User-Agent": "test test@test.com"})

        assert edgar_module._ticker_map["AAPL"] == {"cik": 320193, "title": "Apple Inc."}
        assert edgar_module._ticker_map["MSFT"] == {"cik": 789019, "title": "Microsoft Corporation"}

    def test_sec_duplicate_ticker_is_preserved_as_ambiguous_and_not_resolved(self):
        import app.providers.edgar as edgar_module

        edgar_module._ticker_map = {}
        edgar_module._ticker_map_ts = 0.0
        fake_sec_response = {
            "0": {"cik_str": "320193", "ticker": "DUPE", "title": "First Issuer"},
            "1": {"cik_str": "789019", "ticker": "DUPE", "title": "Second Issuer"},
        }
        mock_resp = MagicMock()
        mock_resp.json.return_value = fake_sec_response
        mock_resp.raise_for_status.return_value = None

        with patch("app.providers.edgar.httpx.get", return_value=mock_resp):
            _ensure_ticker_map({"User-Agent": "test test@test.com"})

        entry = edgar_module._ticker_map["DUPE"]
        assert entry["identity_ambiguity"] is True
        assert {candidate["cik"] for candidate in entry["candidates"]} == {320193, 789019}
        with patch.object(edgar_module, "_ensure_ticker_map"):
            assert edgar_module._resolve_cik("DUPE", {}) is None
        assert EdgarProvider().search_instruments("DUPE", limit=5) == []

    def test_sec_http_status_failure_is_not_converted_to_synthetic_profile(self):
        import app.providers.edgar as edgar_module

        edgar_module._ticker_map = {"AAPL": {"cik": 320193, "title": "Apple Inc."}}
        edgar_module._ticker_map_ts = edgar_module._ticker_map_ts + 9999999
        edgar_module._profile_cache = {}
        response = httpx.Response(
            429,
            headers={"retry-after": "3"},
            request=httpx.Request("GET", "https://data.sec.gov/submissions/CIK0000320193.json"),
        )
        provider = EdgarProvider()
        with (
            patch("app.providers.edgar.settings") as configured,
            patch("app.providers.edgar.httpx.get", return_value=response),
        ):
            configured.EDGAR_USER_AGENT = "charting-platform test test@example.invalid"
            with pytest.raises(httpx.HTTPStatusError):
                provider.get_instrument_profile("AAPL")

    def test_sec_transport_failure_is_not_converted_to_synthetic_profile(self):
        import app.providers.edgar as edgar_module

        edgar_module._ticker_map = {"AAPL": {"cik": 320193, "title": "Apple Inc."}}
        edgar_module._ticker_map_ts = edgar_module._ticker_map_ts + 9999999
        edgar_module._profile_cache = {}
        failure = httpx.ConnectError(
            "connection failed",
            request=httpx.Request("GET", "https://data.sec.gov/submissions/CIK0000320193.json"),
        )
        provider = EdgarProvider()
        with (
            patch("app.providers.edgar.settings") as configured,
            patch("app.providers.edgar.httpx.get", side_effect=failure),
        ):
            configured.EDGAR_USER_AGENT = "charting-platform test test@example.invalid"
            with pytest.raises(ProviderResponseError) as exc_info:
                provider.get_instrument_profile("AAPL")
        assert exc_info.value.provider_name == "edgar"

    def test_sec_invalid_json_is_not_converted_to_synthetic_profile(self):
        import app.providers.edgar as edgar_module

        edgar_module._ticker_map = {"AAPL": {"cik": 320193, "title": "Apple Inc."}}
        edgar_module._ticker_map_ts = edgar_module._ticker_map_ts + 9999999
        edgar_module._profile_cache = {}
        response = MagicMock()
        response.json.side_effect = ValueError("malformed payload")
        response.raise_for_status.return_value = None
        provider = EdgarProvider()
        with (
            patch("app.providers.edgar.settings") as configured,
            patch("app.providers.edgar.httpx.get", return_value=response),
        ):
            configured.EDGAR_USER_AGENT = "charting-platform test test@example.invalid"
            with pytest.raises(ProviderResponseError) as exc_info:
                provider.get_instrument_profile("AAPL")
        assert exc_info.value.provider_name == "edgar"

    @pytest.mark.parametrize(
        ("field", "value", "message"),
        [
            ("tickers", "AAPL", "invalid tickers array"),
            ("exchanges", "XNAS", "invalid exchanges array"),
            ("exchanges", ["XNAS", "XNYS"], "mismatched ticker/exchange arrays"),
        ],
    )
    def test_sec_profile_rejects_malformed_listing_arrays(self, field, value, message):
        import app.providers.edgar as edgar_module

        edgar_module._ticker_map = {"AAPL": {"cik": 320193, "title": "Apple Inc."}}
        edgar_module._ticker_map_ts = edgar_module._ticker_map_ts + 9999999
        edgar_module._profile_cache = {}
        payload = {
            "name": "Apple Inc.",
            "tickers": ["AAPL"],
            "exchanges": ["XNAS"],
        }
        payload[field] = value
        response = MagicMock()
        response.json.return_value = payload
        response.raise_for_status.return_value = None
        provider = EdgarProvider()
        with (
            patch("app.providers.edgar.settings") as configured,
            patch("app.providers.edgar.httpx.get", return_value=response),
        ):
            configured.EDGAR_USER_AGENT = "charting-platform test test@example.invalid"
            with pytest.raises(ProviderResponseError, match=message):
                provider.get_instrument_profile("AAPL")

    def test_get_instrument_profile_returns_none_for_unknown_ticker(self):
        import app.providers.edgar as edgar_module

        edgar_module._ticker_map = {}  # empty cache — no CIK resolution possible
        edgar_module._ticker_map_ts = 0.0

        mock_resp = MagicMock()
        mock_resp.json.return_value = {}  # empty ticker map
        mock_resp.raise_for_status.return_value = None

        provider = EdgarProvider()
        with patch("app.providers.edgar.httpx.get", return_value=mock_resp):
            result = provider.get_instrument_profile("UNKNOWN_XYZ")
        assert result is None

    def test_fetch_instrument_events_parses_10q_and_10k(self):
        import app.providers.edgar as edgar_module

        edgar_module._ticker_map = {"AAPL": {"cik": 320193, "title": "Apple Inc."}}
        edgar_module._ticker_map_ts = edgar_module._ticker_map_ts + 9999999  # mark as fresh

        fake_submissions = {
            "filings": {
                "recent": {
                    "form": ["10-Q", "8-K", "10-K"],
                    "filingDate": ["2024-02-01", "2024-01-15", "2023-11-03"],
                    "accessionNumber": [
                        "0000320193-24-000010",
                        "0000320193-24-000005",
                        "0000320193-23-000100",
                    ],
                }
            }
        }
        mock_resp = MagicMock()
        mock_resp.json.return_value = fake_submissions
        mock_resp.raise_for_status.return_value = None

        provider = EdgarProvider()
        with (
            patch("app.providers.edgar.httpx.get", return_value=mock_resp),
            patch("app.providers.edgar.settings") as mock_settings,
        ):
            mock_settings.EDGAR_USER_AGENT = "test test@test.com"
            events = provider.fetch_instrument_events("AAPL")

        # Only 10-Q and 10-K should be included, not 8-K
        assert len(events) == 2
        titles = [e.title for e in events]
        assert any("Quarterly" in t for t in titles)
        assert any("Annual" in t for t in titles)

    def test_fetch_ipo_pipeline_events_normalizes_candidate_filings(self):
        submissions = {
            "name": "Example Issuer, Inc.",
            "tickers": ["EXMP"],
            "filings": {
                "recent": {
                    "form": ["S-1", "8-K", "F-1/A", "424B4"],
                    "filingDate": ["2024-01-02", "2024-01-03", "2024-02-04", "2024-03-05"],
                    "accessionNumber": [
                        "0000123456-24-000001",
                        "0000123456-24-000002",
                        "0000123456-24-000003",
                        "0000123456-24-000004",
                    ],
                    "primaryDocument": ["s1.htm", "8k.htm", "f1a.htm", "424b4.htm"],
                }
            },
        }
        response = MagicMock()
        response.json.return_value = submissions
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.edgar.settings") as configured,
            patch("app.providers.edgar.httpx.get", return_value=response) as get,
        ):
            configured.EDGAR_USER_AGENT = "test test@example.invalid"
            events = EdgarProvider().fetch_ipo_pipeline_events(
                "123456",
                start=date(2024, 1, 1),
                end=date(2024, 2, 29),
                max_events=1,
            )

        assert [event.raw_payload["form"] for event in events] == ["S-1", "F-1/A"]
        assert events[0].event_type == "ipo_pipeline"
        assert events[0].event_key == "edgar:ipo_pipeline:0000123456:000012345624000001"
        assert events[0].is_provisional is True
        assert events[0].raw_payload["filing_url"].endswith("/s1.htm")
        get.assert_called_once_with(
            "https://data.sec.gov/submissions/CIK0000123456.json",
            headers={"User-Agent": "test test@example.invalid"},
            timeout=20,
        )

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"cik": "not-a-cik"},
            {"cik": "123", "max_events": 0},
            {"cik": "123", "start": date(2024, 2, 1), "end": date(2024, 1, 1)},
        ],
    )
    def test_fetch_ipo_pipeline_events_rejects_invalid_bounds(self, kwargs):
        provider = EdgarProvider()
        with pytest.raises((ProviderResponseError, ValueError)):
            provider.fetch_ipo_pipeline_events(**kwargs)

    def test_fetch_ipo_pipeline_events_rejects_misaligned_arrays(self):
        response = MagicMock()
        response.json.return_value = {
            "filings": {
                "recent": {
                    "form": ["S-1"],
                    "filingDate": ["2024-01-02"],
                    "accessionNumber": [],
                }
            }
        }
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.edgar.settings") as configured,
            patch("app.providers.edgar.httpx.get", return_value=response),
        ):
            configured.EDGAR_USER_AGENT = "test test@example.invalid"
            with pytest.raises(ProviderResponseError, match="misaligned filing arrays"):
                EdgarProvider().fetch_ipo_pipeline_events("123456")

    def test_fetch_instrument_events_rejects_misaligned_filing_arrays(self):
        import app.providers.edgar as edgar_module

        edgar_module._ticker_map = {"AAPL": {"cik": 320193, "title": "Apple Inc."}}
        edgar_module._ticker_map_ts = edgar_module._ticker_map_ts + 9999999
        response = MagicMock()
        response.json.return_value = {
            "filings": {
                "recent": {
                    "form": ["10-Q"],
                    "filingDate": [],
                    "accessionNumber": ["0000320193-24-000010"],
                }
            }
        }
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.edgar.settings") as configured,
            patch("app.providers.edgar.httpx.get", return_value=response),
        ):
            configured.EDGAR_USER_AGENT = "test test@example.invalid"
            with pytest.raises(ProviderResponseError, match="misaligned filing arrays"):
                EdgarProvider().fetch_instrument_events("AAPL")

    def test_fetch_fundamental_facts_rejects_malformed_nested_rows(self):
        response = MagicMock()
        response.json.return_value = {"facts": {"us-gaap": {"Revenue": {"units": {"USD": [42]}}}}}
        response.raise_for_status.return_value = None
        with (
            patch("app.providers.edgar.settings") as configured,
            patch("app.providers.edgar.httpx.get", return_value=response),
        ):
            configured.EDGAR_USER_AGENT = "test test@example.invalid"
            with pytest.raises(ProviderResponseError, match="malformed observation"):
                EdgarProvider().fetch_fundamental_facts("320193")


# ── Alpaca invalid-symbol answer ──────────────────────────────────────────────


def _alpaca_response(status_code: int, payload: dict) -> httpx.Response:
    request = httpx.Request("GET", "https://data.alpaca.markets/v2/stocks/bars")
    return httpx.Response(status_code, json=payload, request=request)


class TestAlpacaInvalidSymbol:
    def _fetch(self, response: httpx.Response):
        provider = AlpacaProvider()
        with (
            patch("app.providers.alpaca.settings") as mock_settings,
            patch("app.providers.alpaca.httpx.get", return_value=response),
        ):
            mock_settings.ALPACA_API_KEY = "key"
            mock_settings.ALPACA_SECRET_KEY = "secret"
            mock_settings.ALPACA_DATA_FEED = "iex"
            return provider.fetch_ohlcv(
                "HOLDING-E1F6F0DFF8",
                Timeframe.D1,
                datetime(2026, 11, 1, tzinfo=UTC),
                end=datetime(2026, 11, 13, tzinfo=UTC),
            )

    def test_invalid_symbol_400_is_a_no_data_answer_not_a_transport_failure(self):
        # Alpaca's deterministic answer for a symbol it does not list. Retrying
        # cannot change it, so it must not surface as a retryable HTTP error.
        response = _alpaca_response(400, {"message": "invalid symbol: HOLDING-E1F6F0DFF8"})
        assert self._fetch(response) == []

    def test_other_400_still_raises(self):
        response = _alpaca_response(400, {"message": "invalid timeframe"})
        with pytest.raises(httpx.HTTPStatusError):
            self._fetch(response)
