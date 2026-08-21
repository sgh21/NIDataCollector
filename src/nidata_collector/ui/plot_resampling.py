from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
from scipy import signal


PASSBAND_FRACTION_OF_OUTPUT_NYQUIST = 0.8
PASSBAND_RIPPLE_DB = 0.1
STOPBAND_ATTENUATION_DB = 80.0
MAX_STAGE_FACTOR = 16


@dataclass(frozen=True)
class AntiAliasResamplePlan:
    input_sample_rate_hz: float
    requested_max_output_rate_hz: float
    stage_factors: tuple[int, ...]

    @property
    def decimation_factor(self) -> int:
        return math.prod(self.stage_factors)

    @property
    def output_sample_rate_hz(self) -> float:
        return self.input_sample_rate_hz / self.decimation_factor

    @property
    def passband_hz(self) -> float:
        if not self.stage_factors:
            return self.output_sample_rate_hz * 0.5
        return (
            self.output_sample_rate_hz
            * 0.5
            * PASSBAND_FRACTION_OF_OUTPUT_NYQUIST
        )


class _StreamingDecimationStage:
    def __init__(self, factor: int) -> None:
        if factor < 2:
            raise ValueError("Decimation stage factor must be at least 2.")
        self.factor = factor
        passband = PASSBAND_FRACTION_OF_OUTPUT_NYQUIST / factor
        stopband = 1.0 / factor
        order, critical_frequency = signal.ellipord(
            passband,
            stopband,
            PASSBAND_RIPPLE_DB,
            STOPBAND_ATTENUATION_DB,
        )
        self.sos = signal.ellip(
            order,
            PASSBAND_RIPPLE_DB,
            STOPBAND_ATTENUATION_DB,
            critical_frequency,
            btype="lowpass",
            output="sos",
        )
        self.zi: np.ndarray | None = None
        self.phase = 0

    def process(self, values: np.ndarray) -> np.ndarray:
        samples = np.asarray(values, dtype=np.float64)
        if samples.ndim != 1:
            raise ValueError("Plot resampling input must be one-dimensional.")
        if not samples.size:
            return samples.copy()

        if self.zi is None:
            self.zi = signal.sosfilt_zi(self.sos) * samples[0]
        filtered, self.zi = signal.sosfilt(self.sos, samples, zi=self.zi)

        start = (self.factor - 1 - self.phase) % self.factor
        self.phase = (self.phase + samples.size) % self.factor
        return np.asarray(filtered[start:: self.factor], dtype=np.float64)


class StreamingAntiAliasResampler:
    """Stateful low-pass filtering and decimation for live plot data."""

    def __init__(self) -> None:
        self.plan: AntiAliasResamplePlan | None = None
        self._stages: list[_StreamingDecimationStage] = []

    @property
    def output_sample_rate_hz(self) -> float:
        if self.plan is None:
            return 0.0
        return self.plan.output_sample_rate_hz

    @property
    def passband_hz(self) -> float:
        if self.plan is None:
            return 0.0
        return self.plan.passband_hz

    def configure(
        self,
        input_sample_rate_hz: float,
        max_output_sample_rate_hz: float,
    ) -> bool:
        new_plan = build_resample_plan(
            input_sample_rate_hz,
            max_output_sample_rate_hz,
        )
        current = self.plan
        filter_changed = (
            current is None
            or not math.isclose(
                current.input_sample_rate_hz,
                new_plan.input_sample_rate_hz,
                rel_tol=1e-9,
                abs_tol=1e-9,
            )
            or current.stage_factors != new_plan.stage_factors
        )
        self.plan = new_plan
        if filter_changed:
            self._stages = [
                _StreamingDecimationStage(factor)
                for factor in new_plan.stage_factors
            ]
        return filter_changed

    def process(self, values: np.ndarray) -> np.ndarray:
        if self.plan is None:
            raise RuntimeError("Configure the plot resampler before processing data.")
        output = np.asarray(values, dtype=np.float64)
        if output.ndim != 1:
            raise ValueError("Plot resampling input must be one-dimensional.")
        for stage in self._stages:
            output = stage.process(output)
        return np.asarray(output, dtype=np.float64)


def build_resample_plan(
    input_sample_rate_hz: float,
    max_output_sample_rate_hz: float,
) -> AntiAliasResamplePlan:
    if not math.isfinite(input_sample_rate_hz) or input_sample_rate_hz <= 0:
        raise ValueError("Input sample rate must be positive and finite.")
    if not math.isfinite(max_output_sample_rate_hz) or max_output_sample_rate_hz <= 0:
        raise ValueError("Maximum output sample rate must be positive and finite.")

    required_factor = max(
        1,
        int(math.ceil(input_sample_rate_hz / max_output_sample_rate_hz)),
    )
    return AntiAliasResamplePlan(
        input_sample_rate_hz=float(input_sample_rate_hz),
        requested_max_output_rate_hz=float(max_output_sample_rate_hz),
        stage_factors=_balanced_stage_factors(required_factor),
    )


def _balanced_stage_factors(required_factor: int) -> tuple[int, ...]:
    if required_factor <= 1:
        return ()
    stage_count = max(
        1,
        int(math.ceil(math.log(required_factor, MAX_STAGE_FACTOR))),
    )
    factors: list[int] = []
    remaining_factor = required_factor
    for remaining_stages in range(stage_count, 0, -1):
        factor = int(math.ceil(remaining_factor ** (1.0 / remaining_stages)))
        factor = max(2, min(MAX_STAGE_FACTOR, factor))
        factors.append(factor)
        remaining_factor = int(math.ceil(remaining_factor / factor))
    return tuple(factors)
