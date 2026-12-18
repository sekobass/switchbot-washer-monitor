"""高速脱水の履歴照合と、停止観測による残り時間予測を統合する。"""

import math
from dataclasses import dataclass, replace
from functools import lru_cache

from .model import Estimate
from .spin import SimpleRules, SimpleSpinDetector, missing_interval, simple_correction
from .spin_learning import build_profile, estimate_from_matches, profile

COMBINED_METHODS = {"spin_combined": 120, "spin_combined_60": 60, "spin_combined_90": 90,
                    "spin_practical": 120, "spin_practical_median": 120}


def combined_base_method(method):
    return "survival_median" if method == "spin_practical_median" else "hybrid"

MEDIAN_FINISH_SECONDS = 30
STOP_EXPIRY_SECONDS = 180
RESUME_SECONDS = 40
EXTENDED_SPIN_SECONDS = 600
PRE_SPIN_LOW_A = 0.65


def preceding_low(samples, onset, rules):
    end = onset
    for at, amps in reversed(samples):
        if at >= end:
            continue
        if amps is None or amps > PRE_SPIN_LOW_A or end - at > rules.max_gap_seconds:
            break
        end = at
        if onset - end >= 180:
            return 180
    return onset - end


@lru_cache(maxsize=128)
def examples(run, rules):
    """過去運転の終了近傍と、それより前の独立した高負荷区間を区別する。"""
    final = profile(run, rules)
    samples = tuple(((sample.at - run.start).total_seconds(), sample.amps) for sample in run.samples)
    detector = SimpleSpinDetector(rules)
    for at, amps in samples:
        detector.feed(at, amps)
    middle = []
    for event in detector.events:
        if event.name != "stop" or run.seconds - event.anchor < 300:
            continue
        item = build_profile(run, rules, event.episode, event.anchor)
        if item:
            middle.append((item, preceding_low(samples, item.start, rules)))
    return (final, preceding_low(samples, final.start, rules) if final else 0), tuple(middle)


@dataclass(frozen=True)
class Decision:
    stage: str = "fallback"
    reason: str = "no_qualified_spin"
    anchor: float = 0
    duration_candidates: tuple = ()
    phase: object = None


class CombinedSpin:
    """観測順に進める。確定済み履歴のみを参照し、稼働状態には書き込まない。"""

    def __init__(self, rules, runs, method):
        self.rules = rules
        self.method = method
        self.confirm = COMBINED_METHODS[method]
        self.detector = SimpleSpinDetector(rules, SimpleRules(high_seconds=self.confirm))
        self.history = [(run, *examples(run, rules)) for run in runs
                        if run.seconds >= rules.min_training_seconds]
        self.low_since = None
        self.prior_low = 0
        self.high_onset = None
        self.resume_since = None
        self.stop_episode = None
        self.trusted = None
        self.decision = Decision()

    def feed(self, at, amps):
        previous = self.detector.previous
        if previous is not None and at <= previous[0]:
            return
        span = at - previous[0] if previous else 0
        gap = missing_interval(amps, previous, span, self.detector.cadences, self.rules)
        if gap:
            self.trusted = self.low_since = self.resume_since = self.stop_episode = self.high_onset = None
        if amps is not None and amps <= PRE_SPIN_LOW_A:
            if self.low_since is None:
                self.low_since = at
        else:
            if amps is not None and amps >= SimpleRules().high_a and self.low_since is not None:
                self.prior_low = min(180, at - self.low_since)
                self.high_onset = at
            self.low_since = None

        self.detector.feed(at, amps)
        phase = self.detector.snapshot()
        if gap:
            self.decision = Decision(reason="gap")
        elif phase.name == "high":
            if phase.anchor != self.high_onset:
                self.prior_low = 0
                self.high_onset = phase.anchor
            candidates, reason = self.match(phase, at, stopping=False)
            if candidates:
                self.trusted = phase.episode
            elif self.trusted == phase.episode:
                self.trusted = None
            self.decision = Decision("high" if candidates else "fallback", reason,
                                     phase.anchor, candidates, phase)
        elif phase.name == "stop":
            if self.stop_episode != phase.anchor:
                self.stop_episode = phase.anchor
                self.resume_since = None
                self.decision = self.accept_stop(phase, at)
            self.update_stopped(phase, at, amps)
        else:
            reason = phase.reason if self.decision.stage != "fallback" else self.decision.reason
            self.trusted = self.stop_episode = self.resume_since = None
            self.decision = Decision(reason=reason)

    def accept_stop(self, phase, at):
        age = phase.anchor - phase.episode
        if age < SimpleRules().high_seconds:
            return Decision(reason="stop_high_under_120s")
        candidates, reason = self.match(phase, at, stopping=True)
        if candidates:
            return Decision("stop", "trusted_spin_stopped" if self.trusted == phase.episode
                            else "independent_stop_with_matching_history", phase.anchor, candidates, phase)
        return Decision(reason=reason)

    def update_stopped(self, phase, at, amps):
        if self.decision.stage != "stop":
            return
        if amps > 0.30:
            if self.resume_since is None:
                self.resume_since = at
        else:
            self.resume_since = None
        if self.resume_since is not None and at - self.resume_since >= RESUME_SECONDS:
            self.decision = Decision(reason="sustained_load_resumed")
        elif at - phase.anchor >= STOP_EXPIRY_SECONDS:
            self.decision = Decision(reason="stop_forecast_expired")

    def practical_match(self, phase, at, *, stopping):
        """最終高負荷の時間的特徴を優先する比較方式。波形一致を必須にしない。"""
        # 長い高負荷区間は通常の脱水継続時間の推定には使用しない。
        profiles = [final for _, (final, _), _ in self.history
                    if final is not None and final.duration <= EXTENDED_SPIN_SECONDS]
        if len(profiles) < 2:
            return (), "practical_insufficient_history"
        age = (phase.anchor if stopping else at) - phase.episode
        # 早すぎる途中脱水を排除するため、過去の最終工程の時刻を下限にする。
        earliest_start = min(item.start for item in profiles) - 180
        earliest_stop = min(item.stop for item in profiles) - 180
        minimum_duration = max(SimpleRules().high_seconds,
                               min(item.duration for item in profiles) - 60)
        maximum_duration = max(item.duration for item in profiles) + 120
        tail = MEDIAN_FINISH_SECONDS if self.method == "spin_practical_median" else SimpleRules().finish_seconds
        if stopping:
            if phase.anchor < earliest_stop or age < minimum_duration:
                return (), "practical_stop_too_early_or_short"
            if age > maximum_duration and at < self.rules.long_run_seconds:
                return (), "practical_unusual_duration"
            # 長時間運転も停止を観測してから補正する。高負荷中の終了時刻は断定しない。
            return tuple(item.duration + tail for item in profiles), "practical_stop"
        if phase.episode < earliest_start:
            return (), "practical_high_too_early"
        nearby = [item for item in profiles
                  if abs(item.start - phase.episode) <= 600 and item.duration > age]
        if not nearby:
            return (), "practical_no_duration_match"
        return tuple(item.duration + tail for item in nearby), "practical_high"

    def match(self, phase, at, *, stopping):
        if self.method in ("spin_practical", "spin_practical_median"):
            return self.practical_match(phase, at, stopping=stopping)
        age = (phase.anchor if stopping else at) - phase.episode
        final_scores = []
        middle_scores = []

        def distance(item, prior):
            if abs(item.start - phase.episode) > 420:
                return None
            if (stopping and abs(item.duration - age) > 120) or (
                not stopping and item.duration <= age
            ):
                return None
            average, variance, peak = item.features_at(min(age, item.duration))
            if abs(average - phase.mean) > 0.35 or abs(variance - phase.variance) > 0.35:
                return None
            return (abs(item.start - phase.episode) / 180 + 2 * abs(average - phase.mean)
                    + abs(variance - phase.variance) + abs(peak - phase.peak) / 4
                    + abs(prior - self.prior_low) / 180)

        for run, (final, prior), middle in self.history:
            if final and (run.seconds >= self.rules.long_run_seconds
                          or (final.duration <= EXTENDED_SPIN_SECONDS and at < self.rules.long_run_seconds)):
                score = distance(final, prior)
                if score is not None and -60 <= final.duration + final.tail - age <= 1200:
                    final_scores.append((score, final.duration + final.tail))
            for item, lead_in in middle:
                score = distance(item, lead_in)
                if score is not None:
                    middle_scores.append(score)

        if not final_scores:
            return (), "no_matching_final_history"
        final_scores.sort()
        best = final_scores[0][0]
        if middle_scores and min(middle_scores) <= best + 0.3:
            return (), "similar_to_intermediate_spin"
        values = tuple(value for score, value in final_scores[:5] if score <= min(2.6, best + 0.8))
        # 暫定の早い判定と独立した停止判定には、複数の類似例が必要。
        minimum = 1 if stopping and self.trusted == phase.episode else 2
        if len(values) < minimum or max(values) - min(values) > 240:
            return (), "insufficient_consistent_history"
        return values, "matching_final_spin"

    def predict(self, base, elapsed):
        decision = self.decision
        if decision.stage == "fallback":
            return base, decision
        observed = self.detector.previous[0]
        if elapsed - observed > self.rules.max_gap_seconds:
            return base, Decision(reason="observation_stale")
        if decision.stage == "stop":
            if elapsed - decision.anchor >= STOP_EXPIRY_SECONDS:
                return base, Decision(reason="stop_forecast_expired")
            if self.method == "spin_practical_median":
                seconds = max(0, math.ceil(MEDIAN_FINISH_SECONDS - (elapsed - decision.anchor)))
                result = Estimate(math.ceil(seconds / 60), 0, math.ceil((seconds + 60) / 60),
                                  "low", self.method, remaining_seconds=seconds)
            else:
                result = simple_correction(base, decision.phase, observed, elapsed, self.rules,
                                           method=self.method)
            return replace(result, similar_runs=len(decision.duration_candidates)), decision
        age = elapsed - decision.anchor
        values = decision.duration_candidates
        # 高負荷継続中は、寿命の短い候補しか残らなければ履歴予測に戻す。
        if max(values) <= age:
            return base, Decision(reason="spin_outlasted_history")
        return estimate_from_matches([value - age for value in values], self.method,
                                     minimum_minutes=3), decision
