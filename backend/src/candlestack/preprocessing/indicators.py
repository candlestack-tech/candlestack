"""The indicator features of the BLESK models, each computed as the ``ta`` library computes it.

The BLESK models were trained on ``ta``'s numbers, quirks included (research #118): Keltner's
original version, the older Aroon on the close, Wilder's smoothing seeded with a plain mean. A
block here gives those numbers from the candles with Polars and NumPy, without ``ta``.

Each block takes the candles and gives one Float64 value per candle, null for its warm-up: the
first candles whose value would change if the candles started earlier. A block over the last
``window`` candles has a warm-up of the candles before its first full window. A recursive one
(an EMA, Wilder's smoothing) depends on every earlier candle: its warm-up ends where the first
candles weigh less than 1e-6 in a value, (1 - alpha) ** k < e ** -14, so its values do not
depend on where the candles start. The run loads that many candles before the period, so the
first value of the period is the same as on a longer history.

The BLESK data took its recursive indicators from TA-Lib instead (research #265), which starts
each smoothing from the mean of its first window: the EMA from the mean of its first ``window``
values, Wilder's smoothing of the RSI and the ATR from the mean of the ``window`` values after
the first candle, which has no close before it. The ``@2`` blocks start that way. Their
warm-up is TA-Lib's: the candles before the first value, which therefore depends on where the
candles start, as TA-Lib's does. After the ``@1`` warm-up the two agree within 1e-6.
"""

from collections.abc import Callable
from typing import Annotated

import numpy as np
import polars as pl
from pydantic import BaseModel, ConfigDict, Field

HIGH, LOW, CLOSE, VOLUME = pl.col("high"), pl.col("low"), pl.col("close"), pl.col("volume")
# How many smoothing windows a recursive block needs until its start weighs under 1e-6:
# (1 - 2 / (n + 1)) ** (7 n) and (1 - 1 / n) ** (14 n) are both below e ** -14.
EMA_WINDOWS = 7
WILDER_WINDOWS = 14
# ADX smooths Wilder's smoothing once more: its start's weight falls as k / n * (1 - 1 / n) ** k,
# under 1e-6 after about 18 windows, and its first value comes after 2 windows.
ADX_WINDOWS = 20
# Under this sum of the mean rise and the mean fall the closes count as flat and the RSI is 0,
# as in the data the BLESK models were trained on: on a long stretch of one close (a stock not
# yet listed, or suspended) both means fade towards 0 at the same pace, and their ratio alone
# would hold the last RSI for good. After a move of one cent, the sum falls under it only once
# the close stayed the same for about 480 candles (the default window of 20).
RSI_FLAT = 1e-14

Window = Annotated[int, Field(ge=2, le=1000)]
Multiple = Annotated[float, Field(gt=0, le=10)]


class _Params(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


def _window(default: int, description: str = "Candles in the window") -> Window:
    return Field(default=default, description=description)


class Bollinger(_Params):
    window: Window = _window(20)
    dev: Multiple = Field(default=2.0, description="Standard deviations from the mean")


class Keltner(_Params):
    window: Window = _window(20)


class Squeeze(_Params):
    bollinger_window: Window = _window(20, "Candles in the Bollinger bands")
    bollinger_dev: Multiple = Field(
        default=2.0, description="Standard deviations of the Bollinger bands"
    )
    keltner_window: Window = _window(20, "Candles in the mean close of the Keltner channel")
    keltner_atr_window: Window = _window(20, "Candles in the mean true range of the channel")
    keltner_multiplier: Multiple = Field(
        default=1.5, description="Mean true ranges from the mean close"
    )


class Rsi(_Params):
    window: Window = _window(20)


class Roc(_Params):
    window: Window = _window(20, "Candles back the close is compared with")


class Tsi(_Params):
    slow: Window = _window(25, "Candles in the first, slow EMA")
    fast: Window = _window(13, "Candles in the second, fast EMA")


class Atr(_Params):
    window: Window = _window(14)


class Adx(_Params):
    window: Window = _window(14)


class Aroon(_Params):
    window: Window = _window(25)


class Mfi(_Params):
    window: Window = _window(14)


class Vwap(_Params):
    window: Window = _window(14)


class Cmf(_Params):
    window: Window = _window(14)


class ObvChange(_Params):
    window: Window = _window(50, "Candles in the mean volume")


class PocketPivot(_Params):
    window: Window = _window(
        9, "Candles before this one whose largest volume of the other direction it must beat"
    )
    size: Multiple = Field(default=1.3, description="How many times that largest volume")
    volume_window: Window = _window(50, "Candles in the mean volume it must also beat")


class Sma(_Params):
    window: Window = _window(20)


class Ema(_Params):
    window: Window = _window(20)


class Macd(_Params):
    fast: Window = _window(12, "Candles in the fast EMA")
    slow: Window = _window(26, "Candles in the slow EMA")
    signal: Window = _window(9, "Candles in the signal EMA of the MACD")


def _values(frame: pl.DataFrame, values: pl.Expr, warm_up: int) -> pl.Series:
    """``values`` on the candles, null for the first ``warm_up`` candles."""
    kept = pl.when(pl.int_range(pl.len()) >= warm_up).then(values)
    return frame.select(kept.cast(pl.Float64)).to_series()


def _true_range() -> pl.Expr:
    """The candle's true range as ``ta`` takes it: the first candle's is its high minus low."""
    before = CLOSE.shift(1)
    return pl.max_horizontal(HIGH - LOW, (HIGH - before).abs(), (LOW - before).abs())


def _from_mean(values: pl.Expr, window: int, seed_at: int, alpha: float) -> pl.Expr:
    """An exponential smoothing started from the mean of the ``window`` values up to the row
    ``seed_at``, then ``previous + alpha * (value - previous)`` on each later row."""
    row = pl.int_range(pl.len())
    seeded = (
        pl.when(row == seed_at).then(values.rolling_mean(window)).when(row > seed_at).then(values)
    )
    return seeded.ewm_mean(alpha=alpha, adjust=False)


def _wilder(values: pl.Expr, window: int, seed_at: int) -> pl.Expr:
    """Wilder's smoothing: the mean of the ``window`` values up to the row ``seed_at``, then
    ``(previous * (window - 1) + value) / window`` on each later row."""
    return _from_mean(values, window, seed_at, 1 / window)


def _talib_ema(values: pl.Expr, window: int, seed_at: int) -> pl.Expr:
    """TA-Lib's EMA: the mean of the ``window`` values up to the row ``seed_at``, then
    ``alpha = 2 / (window + 1)``."""
    return _from_mean(values, window, seed_at, 2 / (window + 1))


def _ema(values: pl.Expr, window: int) -> pl.Expr:
    """``ta``'s EMA: from the first value, null until ``window`` values were seen."""
    return values.ewm_mean(span=window, adjust=False, min_samples=window)


def _bollinger(window: int, dev: float) -> tuple[pl.Expr, pl.Expr]:
    mean = CLOSE.rolling_mean(window)
    deviation = CLOSE.rolling_std(window, ddof=0)
    return mean + dev * deviation, mean - dev * deviation


def bollinger_high(frame: pl.DataFrame, params: Bollinger) -> pl.Series:
    """``bollinger-high@1``: the mean close plus ``dev`` standard deviations (of the population)."""
    return _values(frame, _bollinger(params.window, params.dev)[0], params.window - 1)


def bollinger_low(frame: pl.DataFrame, params: Bollinger) -> pl.Series:
    """``bollinger-low@1``: the mean close minus ``dev`` standard deviations."""
    return _values(frame, _bollinger(params.window, params.dev)[1], params.window - 1)


def keltner_high(frame: pl.DataFrame, params: Keltner) -> pl.Series:
    """``keltner-high@1``: ``ta``'s original Keltner channel, the mean of
    ``(4 high - 2 low + close) / 3``."""
    band = ((4 * HIGH - 2 * LOW + CLOSE) / 3).rolling_mean(params.window)
    return _values(frame, band, params.window - 1)


def keltner_low(frame: pl.DataFrame, params: Keltner) -> pl.Series:
    """``keltner-low@1``: the mean of ``(-2 high + 4 low + close) / 3``."""
    band = ((-2 * HIGH + 4 * LOW + CLOSE) / 3).rolling_mean(params.window)
    return _values(frame, band, params.window - 1)


def squeeze_warm_up(params: Squeeze) -> int:
    # The first candle's true range has no close before it, so the mean true range waits one
    # more candle.
    return max(params.bollinger_window - 1, params.keltner_window - 1, params.keltner_atr_window)


def squeeze(frame: pl.DataFrame, params: Squeeze) -> pl.Series:
    """``squeeze@1``: 1 when both Bollinger bands lie inside a Keltner channel of the mean close
    plus and minus ``keltner_multiplier`` mean true ranges, else 0."""
    high, low = _bollinger(params.bollinger_window, params.bollinger_dev)
    middle = CLOSE.rolling_mean(params.keltner_window)
    width = params.keltner_multiplier * _true_range().rolling_mean(params.keltner_atr_window)
    inside = (high < middle + width) & (low > middle - width)
    return _values(frame, inside.cast(pl.Float64), squeeze_warm_up(params))


def rsi_warm_up(params: Rsi) -> int:
    return WILDER_WINDOWS * params.window


def rsi(frame: pl.DataFrame, params: Rsi) -> pl.Series:
    """``rsi@1``: the relative strength index with Wilder's smoothing from the first candle,
    whose change ``ta`` counts as 0; 100 while no close fell, and 0 once the closes stayed
    flat so long that the mean rise and the mean fall add up to less than ``RSI_FLAT``."""
    change = CLOSE.diff()
    alpha = 1 / params.window
    up = pl.when(change > 0).then(change).otherwise(0.0).ewm_mean(alpha=alpha, adjust=False)
    down = pl.when(change < 0).then(-change).otherwise(0.0).ewm_mean(alpha=alpha, adjust=False)
    value = (
        pl.when(up + down < RSI_FLAT)
        .then(0.0)
        .when(down == 0)
        .then(100.0)
        .otherwise(100 - 100 / (1 + up / down))
    )
    return _values(frame, value, rsi_warm_up(params))


def roc_warm_up(params: Roc) -> int:
    return params.window


def roc(frame: pl.DataFrame, params: Roc) -> pl.Series:
    """``roc@1``: the change of the close from ``window`` candles before, in percent."""
    before = CLOSE.shift(params.window)
    return _values(frame, (CLOSE - before) / before * 100, params.window)


def tsi_warm_up(params: Tsi) -> int:
    return EMA_WINDOWS * (params.slow + params.fast)


def tsi(frame: pl.DataFrame, params: Tsi) -> pl.Series:
    """``tsi@1``: the true strength index, the close's change smoothed by two EMAs over its
    absolute value smoothed the same way, in percent."""
    change = CLOSE.diff()
    smoothed = _ema(_ema(change, params.slow), params.fast)
    absolute = _ema(_ema(change.abs(), params.slow), params.fast)
    return _values(frame, smoothed / absolute * 100, tsi_warm_up(params))


def atr_warm_up(params: Atr) -> int:
    # Seeded at the candle window - 1, then 14 windows of Wilder's smoothing.
    return (WILDER_WINDOWS + 1) * params.window - 1


def atr(frame: pl.DataFrame, params: Atr) -> pl.Series:
    """``atr@1``: the average true range, Wilder's smoothing seeded with the mean of the first
    ``window`` true ranges."""
    value = _wilder(_true_range(), params.window, params.window - 1)
    return _values(frame, value, atr_warm_up(params))


def adx_warm_up(params: Adx) -> int:
    return ADX_WINDOWS * params.window


def adx(frame: pl.DataFrame, params: Adx) -> pl.Series:
    """``adx@1``: the average directional index as ``ta`` 0.11 computes it: the directional
    movements and the true range smoothed by Wilder from the candle ``window``, then the
    directional index smoothed again, from the candle ``2 window - 1``."""
    window = params.window
    before = CLOSE.shift(1)
    true_range = pl.max_horizontal(HIGH, before) - pl.min_horizontal(LOW, before)
    true_range = pl.when(before.is_not_null()).then(true_range)
    rise, fall = HIGH.diff(), -LOW.diff()
    plus = pl.when((rise > fall) & (rise > 0)).then(rise).otherwise(0.0)
    minus = pl.when((fall > rise) & (fall > 0)).then(fall).otherwise(0.0)
    plus, minus = (pl.when(before.is_not_null()).then(move) for move in (plus, minus))
    smoothed_range = _wilder(true_range, window, window)
    plus_di = _ratio(_wilder(plus, window, window), smoothed_range)
    minus_di = _ratio(_wilder(minus, window, window), smoothed_range)
    index = _ratio((plus_di - minus_di).abs(), plus_di + minus_di)
    return _values(frame, _wilder(index, window, 2 * window - 1), adx_warm_up(params))


def _ratio(numerator: pl.Expr, denominator: pl.Expr) -> pl.Expr:
    """100 times the ratio, 0 where the denominator is 0, as ``ta``'s ADX takes it."""
    return pl.when(denominator == 0).then(0.0).otherwise(100 * numerator / denominator)


def _aroon(frame: pl.DataFrame, window: int, pick: Callable[..., np.ndarray]) -> pl.Series:
    """``ta`` 0.10's Aroon on the close: 100 x (the position of the extreme close in the last
    ``window`` closes, the oldest at 1) / window; the first of equal extremes counts."""
    close = frame["close"].to_numpy()
    values = np.full(close.size, np.nan)
    if close.size >= window:
        views = np.lib.stride_tricks.sliding_window_view(close, window)
        values[window - 1 :] = (pick(views, axis=1) + 1) / window * 100
    return _values(frame, pl.lit(pl.Series(values)), window - 1)


def aroon_up(frame: pl.DataFrame, params: Aroon) -> pl.Series:
    """``aroon-up@1``: how recent the highest close of the window is, 100 when it is this one."""
    return _aroon(frame, params.window, np.argmax)


def aroon_down(frame: pl.DataFrame, params: Aroon) -> pl.Series:
    """``aroon-down@1``: how recent the lowest close of the window is, 100 when it is this one."""
    return _aroon(frame, params.window, np.argmin)


def aroon(frame: pl.DataFrame, params: Aroon) -> pl.Series:
    """``aroon@1``: Aroon up minus Aroon down."""
    return aroon_up(frame, params) - aroon_down(frame, params)


def sma(frame: pl.DataFrame, params: Sma) -> pl.Series:
    """``sma@1``: the mean close of the last ``window`` candles."""
    return _values(frame, CLOSE.rolling_mean(params.window), params.window - 1)


def ema_warm_up(params: Ema) -> int:
    return EMA_WINDOWS * params.window


def ema(frame: pl.DataFrame, params: Ema) -> pl.Series:
    """``ema@1``: the EMA of the close (``span`` ``window``) from the first candle."""
    return _values(frame, _ema(CLOSE, params.window), ema_warm_up(params))


def macd_warm_up(params: Macd) -> int:
    return EMA_WINDOWS * (max(params.fast, params.slow) + params.signal)


def macd_diff(frame: pl.DataFrame, params: Macd) -> pl.Series:
    """``macd-diff@1``: the MACD (the fast EMA minus the slow EMA of the close) minus its signal
    EMA, the MACD histogram."""
    line = _ema(CLOSE, params.fast) - _ema(CLOSE, params.slow)
    return _values(frame, line - _ema(line, params.signal), macd_warm_up(params))


# The @2 blocks: the recursive indicators started as TA-Lib starts them (research #265). Each
# warm-up is TA-Lib's lookback, the candles before its first value.
# TA-Lib's ADX counts a smoothed true range or a sum of the directional indicators under this
# as 0 (its TA_IS_ZERO): the index of that candle is left out.
TALIB_ZERO = 1e-14


def talib_rsi_warm_up(params: Rsi) -> int:
    return params.window


def talib_rsi(frame: pl.DataFrame, params: Rsi) -> pl.Series:
    """``rsi@2``: TA-Lib's relative strength index, ``100 * rise / (rise + fall)`` of the mean
    rise and fall by Wilder's smoothing, started from the means of the ``window`` changes after
    the first candle; 0 once the closes stayed flat so long that the two add up to less than
    ``RSI_FLAT``, as in the BLESK data."""
    change = CLOSE.diff()
    window = params.window
    up = _wilder(pl.when(change > 0).then(change).otherwise(0.0), window, window)
    down = _wilder(pl.when(change < 0).then(-change).otherwise(0.0), window, window)
    value = pl.when(up + down < RSI_FLAT).then(0.0).otherwise(100 * up / (up + down))
    return _values(frame, value, talib_rsi_warm_up(params))


def talib_tsi_warm_up(params: Tsi) -> int:
    return params.slow + params.fast - 1


def talib_tsi(frame: pl.DataFrame, params: Tsi) -> pl.Series:
    """``tsi@2``: the true strength index of two TA-Lib EMAs: the close's change from the
    second candle on, smoothed by an EMA of ``slow`` and then of ``fast`` candles, each started
    from the mean of its first window, over its absolute value smoothed the same way."""
    change = CLOSE.diff()
    slow, fast = params.slow, params.fast

    def smoothed(values: pl.Expr) -> pl.Expr:
        return _talib_ema(_talib_ema(values, slow, slow), fast, slow + fast - 1)

    value = smoothed(change) / smoothed(change.abs()) * 100
    return _values(frame, value, talib_tsi_warm_up(params))


def talib_atr_warm_up(params: Atr) -> int:
    return params.window


def talib_atr(frame: pl.DataFrame, params: Atr) -> pl.Series:
    """``atr@2``: TA-Lib's average true range, Wilder's smoothing of the true range started
    from the mean of the ``window`` true ranges after the first candle (candles 1 to
    ``window``)."""
    value = _wilder(_true_range(), params.window, params.window)
    return _values(frame, value, talib_atr_warm_up(params))


def talib_adx_warm_up(params: Adx) -> int:
    return 2 * params.window - 1


def talib_adx(frame: pl.DataFrame, params: Adx) -> pl.Series:
    """``adx@2``: TA-Lib's average directional index. The true range and the directional
    movements are summed from the second candle to the candle ``window - 1``, then smoothed by
    Wilder on each later candle; the directional index from the candle ``window`` on is
    averaged over its first ``window`` candles, then smoothed by Wilder. Where the smoothed
    true range or the sum of the directional indicators is 0, the index counts 0 in the first
    average and leaves the ADX as it was afterwards, as TA-Lib does."""
    window = params.window
    before = CLOSE.shift(1)
    known = before.is_not_null()
    true_range = pl.max_horizontal(HIGH, before) - pl.min_horizontal(LOW, before)
    rise, fall = HIGH.diff(), -LOW.diff()
    plus = pl.when((rise > fall) & (rise > 0)).then(rise).otherwise(0.0)
    minus = pl.when((fall > rise) & (fall > 0)).then(fall).otherwise(0.0)
    # TA-Lib's sums of `window - 1` values are `window` times a mean of `window` values with
    # the first candle's as 0; Wilder's smoothing of those means keeps every ratio of TA-Lib's.
    smoothed_range, smoothed_plus, smoothed_minus = (
        _wilder(pl.when(known).then(values).otherwise(0.0), window, window - 1)
        for values in (true_range, plus, minus)
    )
    plus_di = 100 * smoothed_plus / smoothed_range
    minus_di = 100 * smoothed_minus / smoothed_range
    total = plus_di + minus_di
    index = (
        pl.when((window * smoothed_range).abs() < TALIB_ZERO)
        .then(None)
        .when(total.abs() < TALIB_ZERO)
        .then(None)
        .otherwise(100 * (plus_di - minus_di).abs() / total)
    )
    row, seed_at = pl.int_range(pl.len()), 2 * window - 1
    seeded = (
        pl.when(row == seed_at)
        .then(index.fill_null(0.0).rolling_mean(window))
        .when(row > seed_at)
        .then(index)
    )
    # A candle without an index leaves the ADX as it was.
    value = seeded.ewm_mean(alpha=1 / window, adjust=False, ignore_nulls=True).forward_fill()
    return _values(frame, value, talib_adx_warm_up(params))


def talib_ema_warm_up(params: Ema) -> int:
    return params.window - 1


def talib_ema(frame: pl.DataFrame, params: Ema) -> pl.Series:
    """``ema@2``: TA-Lib's EMA of the close, started from the mean of the first ``window``
    closes."""
    window = params.window
    return _values(frame, _talib_ema(CLOSE, window, window - 1), talib_ema_warm_up(params))


def talib_macd_warm_up(params: Macd) -> int:
    return max(params.fast, params.slow) + params.signal - 2


def talib_macd_diff(frame: pl.DataFrame, params: Macd) -> pl.Series:
    """``macd-diff@2``: TA-Lib's MACD histogram. The fast and the slow EMA of the close both
    start at the candle ``slow - 1``, each from the mean of its own window up to it; the MACD,
    their difference, minus its signal EMA, which starts from the mean of the first ``signal``
    MACDs. As in TA-Lib, the shorter of ``fast`` and ``slow`` is the fast EMA."""
    fast, slow = sorted((params.fast, params.slow))
    line = _talib_ema(CLOSE, fast, slow - 1) - _talib_ema(CLOSE, slow, slow - 1)
    signal = _talib_ema(line, params.signal, slow + params.signal - 2)
    return _values(frame, line - signal, talib_macd_warm_up(params))


# The volume indicators of the BLESK models with volume (25 x 28, research #117): MFI, VWAP and
# CMF as ``ta`` 0.11 computes them, OBV and the pocket pivot as the research code does.


def _typical_price() -> pl.Expr:
    # Polars divides by a scalar as a multiplication by its inverse, which can change the last
    # bit; the MFI compares typical prices for equality, so divide as ta (numpy) does.
    return (HIGH + LOW + CLOSE).map_batches(
        lambda total: pl.Series(np.divide(total.to_numpy(), 3.0)), return_dtype=pl.Float64
    )


def mfi_warm_up(params: Mfi) -> int:
    # The first candle of the window has no typical price before it, so it waits one more.
    return params.window


def mfi(frame: pl.DataFrame, params: Mfi) -> pl.Series:
    """``mfi@1``: ``ta``'s money flow index, ``100 - 100 / (1 + rising / falling)`` of the sums
    over the last ``window`` candles of the money flow (typical price times volume) of the
    candles whose typical price rose and of those whose fell; 100 when none fell, NaN, as in
    ``ta``, when no money flowed either way."""
    price = _typical_price()
    before = price.shift(1)
    flow = price * VOLUME
    rising = pl.when(price > before).then(flow).otherwise(0.0).rolling_sum(params.window)
    falling = pl.when(price < before).then(flow).otherwise(0.0).rolling_sum(params.window)
    return _values(frame, 100 - 100 / (1 + rising / falling), mfi_warm_up(params))


def vwap(frame: pl.DataFrame, params: Vwap) -> pl.Series:
    """``vwap@1``: ``ta``'s volume-weighted average price, the typical prices of the last
    ``window`` candles weighted by their volumes."""
    weighted = (_typical_price() * VOLUME).rolling_sum(params.window)
    return _values(frame, weighted / VOLUME.rolling_sum(params.window), params.window - 1)


def cmf(frame: pl.DataFrame, params: Cmf) -> pl.Series:
    """``cmf@1``: ``ta``'s Chaikin money flow, each candle's volume weighted by where its close
    lies in its range (1 at the high, -1 at the low, 0 for a candle without a range), summed
    over the last ``window`` candles over their volume."""
    where = pl.when(HIGH == LOW).then(0.0).otherwise((2 * CLOSE - HIGH - LOW) / (HIGH - LOW))
    flow = (where * VOLUME).rolling_sum(params.window)
    return _values(frame, flow / VOLUME.rolling_sum(params.window), params.window - 1)


def obv_change(frame: pl.DataFrame, params: ObvChange) -> pl.Series:
    """``obv-change@1``: the change of the on-balance volume over the mean volume of the last
    ``window`` candles: the candle's volume, signed by the move of its close (0 when it did
    not move), over that mean. The on-balance volume itself is a sum from the first candle, so
    its level depends on where the candles start; the BLESK models take only this change."""
    signed = CLOSE.diff().sign() * VOLUME
    return _values(frame, signed / VOLUME.rolling_mean(params.window), params.window - 1)


def pocket_pivot_warm_up(params: PocketPivot) -> int:
    # The earliest of the `window` candles before needs the close before it.
    return max(params.volume_window - 1, params.window + 1)


def pocket_pivot(frame: pl.DataFrame, params: PocketPivot) -> pl.Series:
    """``pocket-pivot@1``: 1 on a candle whose close did not fall, closes above the middle of
    its range and has a volume above the mean volume of the last ``volume_window`` candles and
    above ``size`` times the largest volume of a falling close in the ``window`` candles before
    it; -1 on the mirror image (a falling close below the middle, against the largest volume of
    a rising close); else 0."""
    change = CLOSE.diff()
    above_mean = VOLUME - VOLUME.rolling_mean(params.volume_window) > 0
    from_middle = CLOSE - (HIGH + LOW) / 2

    def beats(moved: pl.Expr) -> pl.Expr:
        """The volume is above ``size`` times the largest of the earlier candles that moved."""
        largest = pl.when(moved).then(VOLUME).otherwise(0.0).shift(1).rolling_max(params.window)
        return VOLUME - params.size * largest > 0

    value = (
        pl.when((change >= 0) & above_mean & beats(change < 0) & (from_middle > 0))
        .then(1.0)
        .when((change < 0) & above_mean & beats(change > 0) & (from_middle < 0))
        .then(-1.0)
        .otherwise(0.0)
    )
    return _values(frame, value, pocket_pivot_warm_up(params))
