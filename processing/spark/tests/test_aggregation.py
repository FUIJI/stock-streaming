import json
import os

import pytest
from pyspark.sql import SparkSession
from pyspark.sql import functions as F

from jobs.common import TRADE_SCHEMA, parse_trades
from jobs.ohlcv_aggregation import aggregate_ohlcv, silver_rows

BASE_MS = 1_784_284_800_000  # 2026-07-17 10:40:00 UTC


@pytest.fixture(scope="session")
def spark():
    session = (
        SparkSession.builder.master("local[2]")
        .appName("processing-tests")
        .config("spark.sql.shuffle.partitions", "2")
        .getOrCreate()
    )
    yield session
    session.stop()


def make_trades(spark, rows):
    return spark.createDataFrame(rows, schema=TRADE_SCHEMA).withColumn(
        "event_time", F.timestamp_millis(F.col("ts"))
    )


def test_ohlcv_single_window(spark):
    trades = make_trades(
        spark,
        [
            ("AAPL", 100.0, 10.0, BASE_MS + 1_000),
            ("AAPL", 105.0, 5.0, BASE_MS + 20_000),
            ("AAPL", 95.0, 2.0, BASE_MS + 40_000),
            ("AAPL", 102.0, 3.0, BASE_MS + 59_000),
        ],
    )
    [row] = aggregate_ohlcv(trades).collect()

    assert row.symbol == "AAPL"
    assert row.open == 100.0
    assert row.high == 105.0
    assert row.low == 95.0
    assert row.close == 102.0
    assert row.volume == 20.0
    assert row.trade_count == 4


def test_ohlcv_splits_windows_and_symbols(spark):
    trades = make_trades(
        spark,
        [
            ("AAPL", 100.0, 1.0, BASE_MS + 1_000),
            ("AAPL", 110.0, 1.0, BASE_MS + 61_000),  # next minute
            ("MSFT", 400.0, 1.0, BASE_MS + 2_000),
        ],
    )
    out = {(r.symbol, r.bucket_start.minute): r for r in aggregate_ohlcv(trades).collect()}

    assert len(out) == 3
    assert out[("AAPL", 40)].close == 100.0
    assert out[("AAPL", 41)].open == 110.0
    assert out[("MSFT", 40)].trade_count == 1


def test_silver_gets_each_candle_once_after_its_window_closes(spark, tmp_path):
    """Append mode, as in the job: a candle reaches silver only once the 30s watermark
    passes the end of its minute, and then only once."""
    source, staging = tmp_path / "trades", tmp_path / "staging"
    source.mkdir()
    staging.mkdir()
    trades = (
        spark.readStream.schema(TRADE_SCHEMA).json(str(source))
        .withColumn("event_time", F.timestamp_millis(F.col("ts")))
    )
    query = (
        silver_rows(aggregate_ohlcv(trades)).writeStream.format("memory")
        .queryName("silver_test").outputMode("append")
        .option("checkpointLocation", str(tmp_path / "checkpoint"))
        .start()
    )

    def arrive(name, rows):
        lines = [json.dumps({"symbol": s, "price": p, "volume": 1.0, "ts": BASE_MS + ms})
                 for s, p, ms in rows]
        (staging / name).write_text("\n".join(lines))
        os.replace(staging / name, source / name)  # the file source needs whole files
        query.processAllAvailable()
        return spark.table("silver_test").collect()

    try:
        assert arrive("1.json", [("AAPL", 100.0, 1_000), ("AAPL", 101.0, 30_000)]) == []
        # 10:41:20 -> watermark 10:40:50: the 10:40 candle is still open
        assert arrive("2.json", [("AAPL", 102.0, 80_000)]) == []
        # 10:41:40 -> watermark 10:41:10: the 10:40 candle is final
        [row] = arrive("3.json", [("AAPL", 103.0, 100_000)])
    finally:
        query.stop()

    assert (row.symbol, row.bucket_start.minute) == ("AAPL", 40)
    assert (row.open, row.close, row.trade_count) == (100.0, 101.0, 2)
    assert str(row.trade_date) == "2026-07-17"


def test_parse_trades_drops_malformed(spark):
    raw = spark.createDataFrame(
        [
            ('{"symbol":"AAPL","price":10.5,"volume":1.0,"ts":%d}' % BASE_MS,),
            ("not json at all",),
        ],
        ["value"],
    )
    rows = parse_trades(raw).collect()
    assert len(rows) == 1
    assert rows[0].symbol == "AAPL"
    assert rows[0].event_time is not None
