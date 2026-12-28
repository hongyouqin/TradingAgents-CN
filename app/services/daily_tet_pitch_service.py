"""Generate the daily TET recommendation list from locally synchronized quotes."""

import asyncio
import logging
import math
import os
import time
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional

import numpy as np
import pandas as pd
from pymongo import ASCENDING, DESCENDING, UpdateOne
from pymongo.errors import PyMongoError

from app.core.database import get_mongo_db
from tradingagents.utils.trend_emotion_timing import ATrendEmotionTiming

logger = logging.getLogger("webapi")

PITCH_COLLECTION = "stock_pitchs"
QUOTES_COLLECTION = "stock_daily_quotes"
STATUS_COLLECTION = "tet_daily_pitch_sync_status"
HS300_SYMBOLS = ("000300", "000300.SH", "399300", "399300.SZ", "sh000300")
HISTORY_LOOKBACK_DAYS = 420
MIN_HISTORY_BARS = 160
DEFAULT_TOP_N = 100
SYMBOL_BATCH_SIZE = 20
BATCH_RETRY_ATTEMPTS = 3
SOURCE_PRIORITY = {"tushare": 0, "akshare": 1, "baostock": 2}
ISO_DATE_PATTERN = r"^\d{4}-\d{2}-\d{2}$"
COMPACT_DATE_PATTERN = r"^\d{8}$"
QUOTE_PROJECTION = {
    "_id": 0,
    "symbol": 1,
    "code": 1,
    "trade_date": 1,
    "open": 1,
    "high": 1,
    "low": 1,
    "close": 1,
    "volume": 1,
    "vol": 1,
    "data_source": 1,
}


def _normalize_date(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, (datetime, date, pd.Timestamp)):
        return value.strftime("%Y-%m-%d")
    text = str(value).strip()
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    if len(text) >= 10:
        return text[:10]
    return None


def _normalize_code(value: Any) -> str:
    return str(value or "").strip().split(".", 1)[0].zfill(6)


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
        return result if np.isfinite(result) else default
    except (TypeError, ValueError):
        return default


def _quotes_filter(start_iso: str, start_compact: str, extra: Optional[dict] = None) -> dict:
    clauses: List[dict] = [
        {"period": "daily"},
        {"$or": [{"market": "CN"}, {"market": {"$exists": False}}]},
        {
            "$or": [
                {"trade_date": {"$gte": start_iso}},
                {"trade_date": {"$gte": start_compact}},
            ]
        },
    ]
    if extra:
        clauses.append(extra)
    return {"$and": clauses}


def _source_rank(doc: dict) -> int:
    return SOURCE_PRIORITY.get(doc.get("data_source"), len(SOURCE_PRIORITY))


def _quotes_to_frame(docs: Iterable[dict], benchmark: bool = False) -> pd.DataFrame:
    rows = []
    for doc in docs:
        trade_date = _normalize_date(doc.get("trade_date"))
        close = _safe_float(doc.get("close"), default=np.nan)
        if not trade_date or not np.isfinite(close) or close <= 0:
            continue
        row = {
            "trade_date": pd.to_datetime(trade_date),
            "close": close,
        }
        if not benchmark:
            row.update({
                "open": _safe_float(doc.get("open"), close),
                "high": _safe_float(doc.get("high"), close),
                "low": _safe_float(doc.get("low"), close),
                "vol": _safe_float(doc.get("volume") or doc.get("vol")),
            })
        rows.append(row)
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows).drop_duplicates("trade_date").sort_values("trade_date").reset_index(drop=True)


def _collect_frames(docs: Iterable[dict]) -> Dict[str, pd.DataFrame]:
    """Keep one bar per stock and trading day, preferring the higher-priority data source."""
    buckets: Dict[str, Dict[str, dict]] = {}
    for doc in docs:
        code = _normalize_code(doc.get("symbol") or doc.get("code"))
        trade_date = _normalize_date(doc.get("trade_date"))
        if not trade_date:
            continue
        bucket = buckets.setdefault(code, {})
        current = bucket.get(trade_date)
        if current is None or _source_rank(doc) < _source_rank(current):
            bucket[trade_date] = doc

    frames: Dict[str, pd.DataFrame] = {}
    for code, bucket in buckets.items():
        frame = _quotes_to_frame(bucket.values())
        if not frame.empty:
            frames[code] = frame
    return frames


class DailyTETPitchService:
    """Calculates and persists a daily TET ranking without manual spreadsheet imports."""

    def __init__(self, top_n: int = DEFAULT_TOP_N):
        self.top_n = top_n

    async def _ensure_indexes(self, db) -> None:
        await db[PITCH_COLLECTION].create_index(
            [("date", ASCENDING), ("stock_code", ASCENDING)],
            unique=True,
            name="date_stock_unique",
        )
        await db[PITCH_COLLECTION].create_index(
            [("date", DESCENDING), ("rank", ASCENDING)],
            name="date_rank",
        )
        await db[STATUS_COLLECTION].create_index(
            [("job", ASCENDING)],
            unique=True,
            name="tet_pitch_job_unique",
        )

    async def _latest_trade_date(self, db, start_iso: str, start_compact: str) -> Optional[str]:
        """Find the newest daily bar date without scanning the whole history."""
        latest: List[str] = []
        for pattern in (ISO_DATE_PATTERN, COMPACT_DATE_PATTERN):
            doc = await db[QUOTES_COLLECTION].find_one(
                _quotes_filter(start_iso, start_compact, {"trade_date": {"$regex": pattern}}),
                {"_id": 0, "trade_date": 1},
                sort=[("trade_date", DESCENDING)],
            )
            normalized = _normalize_date(doc.get("trade_date")) if doc else None
            if normalized:
                latest.append(normalized)
        return max(latest) if latest else None

    async def _load_universe(
        self,
        db,
        latest_date: str,
        start_iso: str,
        start_compact: str,
        stock_info: Dict[str, dict],
    ) -> Dict[str, List[str]]:
        """Return the raw symbols traded on the latest date, grouped by normalized code."""
        raw_symbols = await db[QUOTES_COLLECTION].distinct(
            "symbol",
            _quotes_filter(
                start_iso,
                start_compact,
                {"trade_date": {"$in": [latest_date, latest_date.replace("-", "")]}},
            ),
        )
        hs300_codes = {_normalize_code(symbol) for symbol in HS300_SYMBOLS}
        raw_by_code: Dict[str, List[str]] = {}
        for raw in raw_symbols:
            if not raw:
                continue
            code = _normalize_code(raw)
            if not code.isdigit() or len(code) != 6 or code in hs300_codes:
                continue
            if stock_info and code not in stock_info:
                continue
            raw_by_code.setdefault(code, []).append(raw)
        return raw_by_code

    async def _load_batch_frames(
        self,
        db,
        raw_symbols: List[str],
        start_iso: str,
        start_compact: str,
    ) -> Dict[str, pd.DataFrame]:
        cursor = db[QUOTES_COLLECTION].find(
            _quotes_filter(start_iso, start_compact, {"symbol": {"$in": raw_symbols}}),
            QUOTE_PROJECTION,
        ).sort([("symbol", ASCENDING), ("trade_date", ASCENDING)])
        docs = [doc async for doc in cursor]
        return _collect_frames(docs)

    async def _load_batch_with_retry(
        self,
        db,
        raw_symbols: List[str],
        start_iso: str,
        start_compact: str,
    ) -> Dict[str, pd.DataFrame]:
        for attempt in range(1, BATCH_RETRY_ATTEMPTS + 1):
            try:
                return await self._load_batch_frames(db, raw_symbols, start_iso, start_compact)
            except PyMongoError as exc:
                if attempt == BATCH_RETRY_ATTEMPTS:
                    raise
                logger.warning("TET 行情分批读取失败，第 %s 次重试: %s", attempt, exc)
                await asyncio.sleep(5 * attempt)
        return {}

    async def _load_hs300(self, db, start_date: date, required_date: str) -> pd.DataFrame:
        start_iso = start_date.isoformat()
        start_compact = start_date.strftime("%Y%m%d")
        docs = await db[QUOTES_COLLECTION].find(
            _quotes_filter(start_iso, start_compact, {"symbol": {"$in": list(HS300_SYMBOLS)}}),
            QUOTE_PROJECTION,
        ).sort("trade_date", ASCENDING).to_list(length=None)
        frame = _quotes_to_frame(docs, benchmark=True)
        if (
            len(frame) >= MIN_HISTORY_BARS
            and _normalize_date(frame.iloc[-1]["trade_date"]) >= required_date
        ):
            return frame

        fallback = await asyncio.to_thread(self._fetch_hs300_from_provider, start_date)
        if (
            not fallback.empty
            and _normalize_date(fallback.iloc[-1]["trade_date"]) >= required_date
        ):
            return fallback
        return frame

    @staticmethod
    def _fetch_hs300_from_provider(start_date: date) -> pd.DataFrame:
        """Fallback to a single benchmark download when it is not in local history."""
        start = start_date.strftime("%Y%m%d")
        end = date.today().strftime("%Y%m%d")
        token = os.getenv("TUSHARE_TOKEN", "").strip().strip('"').strip("'")
        if token:
            try:
                import tushare as ts

                pro = ts.pro_api(token)
                frame = pro.index_daily(
                    ts_code="000300.SH",
                    start_date=start,
                    end_date=end,
                    fields="trade_date,close",
                )
                if frame is not None and not frame.empty:
                    frame = frame.rename(columns={"trade_date": "trade_date"})
                    frame["trade_date"] = pd.to_datetime(frame["trade_date"], errors="coerce")
                    frame["close"] = pd.to_numeric(frame["close"], errors="coerce")
                    return frame.dropna(subset=["trade_date", "close"]).sort_values("trade_date").reset_index(drop=True)
            except Exception:
                logger.warning("Tushare benchmark lookup failed; trying AKShare fallback", exc_info=True)

        try:
            import akshare as ak

            frame = ak.stock_zh_index_daily_em(symbol="sh000300")
            if frame is not None and not frame.empty:
                date_col = "date" if "date" in frame.columns else "trade_date"
                frame = frame.rename(columns={date_col: "trade_date"})
                frame["trade_date"] = pd.to_datetime(frame["trade_date"], errors="coerce")
                frame["close"] = pd.to_numeric(frame["close"], errors="coerce")
                return (
                    frame.loc[frame["trade_date"] >= pd.Timestamp(start_date), ["trade_date", "close"]]
                    .dropna()
                    .sort_values("trade_date")
                    .reset_index(drop=True)
                )
        except Exception:
            logger.warning("AKShare benchmark lookup failed", exc_info=True)
        return pd.DataFrame()

    @staticmethod
    def score_candidates(
        stock_frames: Dict[str, pd.DataFrame],
        benchmark_frame: pd.DataFrame,
        target_date: str,
        stock_info: Optional[Dict[str, dict]] = None,
    ) -> List[dict]:
        """Run the existing TET indicators and return every qualifying stock, unranked."""
        candidates: List[dict] = []
        stock_info = stock_info or {}
        benchmark = benchmark_frame.copy(deep=True)
        if benchmark.empty or "trade_date" not in benchmark or "close" not in benchmark:
            return candidates

        for code, frame in stock_frames.items():
            if frame is None or frame.empty or len(frame) < MIN_HISTORY_BARS:
                continue
            stock_frame = frame.copy(deep=True)
            stock_frame = stock_frame.sort_values("trade_date").reset_index(drop=True)
            if _normalize_date(stock_frame.iloc[-1]["trade_date"]) != target_date:
                continue
            try:
                tet = ATrendEmotionTiming(code)
                # load_data renames the frames in-place, so each stock needs its own copies.
                tet.load_data(stock_frame.copy(deep=True), benchmark.copy(deep=True))
                tet.calculate_trend_score()
                tet.calculate_emotion_index()
                tet.calculate_anchored_trend()
                tet.calculate_timing()
                latest = tet.get_latest()
                if latest["anchored_trend_score"] <= 0.2 or latest["timing_indicator"] <= 0.8:
                    continue

                close = pd.to_numeric(stock_frame["close"], errors="coerce")
                volatility = close.pct_change().fillna(0).rolling(window=20).std().iloc[-1] * np.sqrt(252)
                volatility = _safe_float(volatility)
                expected_return = latest["anchored_trend_score"] * volatility
                details = stock_info.get(_normalize_code(code), {})
                candidates.append({
                    "date": target_date,
                    "stock_code": _normalize_code(code),
                    "stock_name": details.get("name") or details.get("stock_name") or _normalize_code(code),
                    "industry": details.get("industry") or details.get("sector"),
                    "trend_score": latest["trend_score"],
                    "emotion_index": latest["emotion_index"],
                    "anchored_trend_score": latest["anchored_trend_score"],
                    "timing_indicator": latest["timing_indicator"],
                    "hist_volatility": round(volatility, 4),
                    "expected_return": round(expected_return, 4),
                    "buy_signal": 1,
                    "action": latest["action"],
                    "source": "automatic_tet",
                })
            except Exception:
                logger.debug("TET calculation failed for %s", code, exc_info=True)
        return candidates

    @staticmethod
    def rank_candidates(candidates: List[dict], top_n: int = DEFAULT_TOP_N) -> List[dict]:
        candidates.sort(
            key=lambda item: (item["anchored_trend_score"], item["timing_indicator"]),
            reverse=True,
        )
        top = candidates[:top_n]
        for rank, record in enumerate(top, start=1):
            record["rank"] = rank
        return top

    @staticmethod
    def calculate_recommendations(
        stock_frames: Dict[str, pd.DataFrame],
        benchmark_frame: pd.DataFrame,
        target_date: str,
        stock_info: Optional[Dict[str, dict]] = None,
        top_n: int = DEFAULT_TOP_N,
    ) -> List[dict]:
        candidates = DailyTETPitchService.score_candidates(
            stock_frames, benchmark_frame, target_date, stock_info
        )
        return DailyTETPitchService.rank_candidates(candidates, top_n)

    async def run_daily_generation(self) -> Dict[str, Any]:
        db = get_mongo_db()
        await self._ensure_indexes(db)
        started_at = datetime.utcnow()
        try:
            start_date = date.today() - timedelta(days=HISTORY_LOOKBACK_DAYS)
            start_iso = start_date.isoformat()
            start_compact = start_date.strftime("%Y%m%d")

            latest_date = await self._latest_trade_date(db, start_iso, start_compact)
            if not latest_date:
                raise RuntimeError("未找到可用于 TET 计算的 A 股日线数据")

            benchmark_frame = await self._load_hs300(db, start_date, latest_date)
            if (
                benchmark_frame.empty
                or len(benchmark_frame) < MIN_HISTORY_BARS
                or _normalize_date(benchmark_frame.iloc[-1]["trade_date"]) < latest_date
            ):
                raise RuntimeError("缺少足够且覆盖最新交易日的沪深300基准数据，无法计算 TET")

            info_cursor = db.stock_basic_info.find(
                {
                    "$or": [
                        {"market_info.market": "CN"},
                        {"category": "stock_cn"},
                        {"market": {"$in": ["主板", "创业板", "科创板", "北交所"]}},
                    ]
                },
                {"_id": 0, "code": 1, "name": 1, "stock_name": 1, "industry": 1, "sector": 1, "status": 1},
            )
            stock_info: Dict[str, dict] = {}
            async for item in info_cursor:
                if item.get("status") == "D":
                    continue
                key = _normalize_code(item.get("code"))
                if key:
                    stock_info[key] = item

            raw_by_code = await self._load_universe(db, latest_date, start_iso, start_compact, stock_info)
            if not raw_by_code:
                raise RuntimeError("日线数据中没有有效的 A 股股票记录")

            codes = sorted(raw_by_code)
            total_batches = math.ceil(len(codes) / SYMBOL_BATCH_SIZE)
            logger.info("TET 最新交易日 %s，待计算股票 %s 只，共 %s 批", latest_date, len(codes), total_batches)
            candidates: List[dict] = []
            universe_count = 0
            for batch_index in range(total_batches):
                batch_started = time.monotonic()
                batch_codes = codes[batch_index * SYMBOL_BATCH_SIZE:(batch_index + 1) * SYMBOL_BATCH_SIZE]
                raw_symbols = [raw for code in batch_codes for raw in raw_by_code[code]]
                frames = await self._load_batch_with_retry(db, raw_symbols, start_iso, start_compact)
                universe_count += len(frames)
                candidates.extend(await asyncio.to_thread(
                    self.score_candidates, frames, benchmark_frame, latest_date, stock_info
                ))
                await db[STATUS_COLLECTION].update_one(
                    {"job": "daily_tet_pitch"},
                    {"$set": {
                        "job": "daily_tet_pitch",
                        "date": latest_date,
                        "status": "running",
                        "progress": f"{batch_index + 1}/{total_batches}",
                        "started_at": started_at,
                    }},
                    upsert=True,
                )
                logger.info(
                    "TET 分批计算进度: %s/%s，耗时 %.1fs",
                    batch_index + 1,
                    total_batches,
                    time.monotonic() - batch_started,
                )

            records = self.rank_candidates(candidates, self.top_n)

            now = datetime.utcnow()
            for record in records:
                record["generated_at"] = now

            collection = db[PITCH_COLLECTION]
            if records:
                operations = [
                    UpdateOne(
                        {"date": latest_date, "stock_code": record["stock_code"]},
                        {"$set": record},
                        upsert=True,
                    )
                    for record in records
                ]
                await collection.bulk_write(operations, ordered=False)
                ranked_codes = [record["stock_code"] for record in records]
                await collection.delete_many({
                    "date": latest_date,
                    "source": "automatic_tet",
                    "stock_code": {"$nin": ranked_codes},
                })
                await collection.delete_many({
                    "date": latest_date,
                    "source": {"$ne": "automatic_tet"},
                })
            else:
                await collection.delete_many({"date": latest_date})

            result = {
                "job": "daily_tet_pitch",
                "date": latest_date,
                "status": "completed",
                "generated_count": len(records),
                "universe_count": universe_count,
                "started_at": started_at,
                "completed_at": datetime.utcnow(),
            }
            await db[STATUS_COLLECTION].update_one(
                {"job": "daily_tet_pitch"},
                {"$set": result},
                upsert=True,
            )
            logger.info("Daily TET recommendations generated: %s", result)
            return result
        except Exception as exc:
            status = {
                "job": "daily_tet_pitch",
                "status": "failed",
                "error": str(exc),
                "started_at": started_at,
                "completed_at": datetime.utcnow(),
            }
            await db[STATUS_COLLECTION].update_one(
                {"job": "daily_tet_pitch"},
                {"$set": status},
                upsert=True,
            )
            logger.exception("Daily TET recommendation generation failed")
            raise


async def run_daily_tet_pitch_generation() -> Dict[str, Any]:
    """APScheduler entry point."""
    return await DailyTETPitchService().run_daily_generation()
