from datetime import datetime

import pandas as pd

from app.services import daily_tet_pitch_service as pitch_service


def _stock_frame() -> pd.DataFrame:
    dates = pd.date_range("2025-01-01", periods=pitch_service.MIN_HISTORY_BARS, freq="B")
    return pd.DataFrame({
        "trade_date": dates,
        "open": [10.0] * len(dates),
        "high": [11.0] * len(dates),
        "low": [9.0] * len(dates),
        "close": [10.0 + index * 0.01 for index in range(len(dates))],
        "vol": [1000.0] * len(dates),
    })


class _FakeTET:
    def __init__(self, code):
        self.code = code

    def load_data(self, stock_frame, benchmark_frame):
        return self

    def calculate_trend_score(self):
        return self

    def calculate_emotion_index(self):
        return self

    def calculate_anchored_trend(self):
        return self

    def calculate_timing(self):
        return self

    def get_latest(self):
        values = {
            "000001": (0.3, 0.9),
            "000002": (0.5, 1.1),
            "000003": (0.2, 1.5),
        }
        anchored, timing = values[self.code]
        return {
            "trend_score": 0.6,
            "emotion_index": -0.1,
            "anchored_trend_score": anchored,
            "timing_indicator": timing,
            "action": "BUY",
        }


def test_normalize_date_accepts_compact_and_datetime_values():
    assert pitch_service._normalize_date("20261219") == "2026-12-19"
    assert pitch_service._normalize_date(datetime(2026, 12, 19)) == "2026-12-19"


def test_calculate_recommendations_applies_tet_thresholds_and_top_n(monkeypatch):
    monkeypatch.setattr(pitch_service, "ATrendEmotionTiming", _FakeTET)
    frame = _stock_frame()
    target_date = frame.iloc[-1]["trade_date"].strftime("%Y-%m-%d")
    stocks = {f"{index:06d}": frame for index in range(1, 4)}

    results = pitch_service.DailyTETPitchService.calculate_recommendations(
        stock_frames=stocks,
        benchmark_frame=pd.DataFrame({
            "trade_date": frame["trade_date"],
            "close": [3000.0] * len(frame),
        }),
        target_date=target_date,
        stock_info={"000002": {"name": "测试股票"}},
        top_n=2,
    )

    assert [item["stock_code"] for item in results] == ["000002", "000001"]
    assert [item["rank"] for item in results] == [1, 2]
    assert results[0]["stock_name"] == "测试股票"
    assert all(item["buy_signal"] == 1 for item in results)


def test_rank_candidates_ranks_by_anchored_trend_across_batches():
    first_batch = [{"stock_code": "000001", "anchored_trend_score": 0.3, "timing_indicator": 1.0}]
    second_batch = [{"stock_code": "000002", "anchored_trend_score": 0.5, "timing_indicator": 1.1}]

    ranked = pitch_service.DailyTETPitchService.rank_candidates(first_batch + second_batch, top_n=1)

    assert [item["stock_code"] for item in ranked] == ["000002"]
    assert ranked[0]["rank"] == 1


def test_collect_frames_prefers_higher_priority_source_per_day():
    docs = [
        {"symbol": "000001", "trade_date": "2026-12-22", "close": 10.0, "data_source": "baostock"},
        {"symbol": "000001", "trade_date": "20261222", "close": 11.0, "data_source": "tushare"},
        {"symbol": "000001.SZ", "trade_date": "2026-12-23", "close": 12.0, "data_source": "akshare"},
    ]

    frame = pitch_service._collect_frames(docs)["000001"]

    assert len(frame) == 2
    assert frame.iloc[0]["close"] == 11.0
    assert pitch_service._normalize_date(frame.iloc[-1]["trade_date"]) == "2026-12-23"


def test_quotes_filter_limits_to_daily_bars_and_batch_symbols():
    query = pitch_service._quotes_filter("2025-01-01", "20250101", {"symbol": {"$in": ["000001"]}})

    clauses = query["$and"]
    assert {"period": "daily"} in clauses
    assert {"symbol": {"$in": ["000001"]}} in clauses
