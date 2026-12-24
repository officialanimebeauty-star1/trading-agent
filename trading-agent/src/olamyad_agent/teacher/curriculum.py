"""Teacher curriculum: beginner-to-advanced modules, quizzes and grading (Phase 7).

Pure data and deterministic functions: module list ordered from beginner to
advanced, each with short lessons and a multiple-choice quiz; grading returns
a score and per-question feedback; the learning plan paces the modules left for
a user's level into weeks based on the time they have per week.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

LEVELS = ("beginner", "intermediate", "advanced")
_LEVEL_RANK = {name: i for i, name in enumerate(LEVELS)}


def _validate_level(level: str) -> str:
    text = str(level).strip().lower()
    if text not in _LEVEL_RANK:
        raise ValueError(f"level must be one of {LEVELS}, got {level!r}")
    return text


@dataclass(frozen=True)
class QuizQuestion:
    id: str
    prompt: str
    choices: tuple[str, ...]
    correct_index: int
    explanation: str

    def __post_init__(self) -> None:
        if not self.choices:
            raise ValueError("a quiz question needs at least one choice")
        if not 0 <= self.correct_index < len(self.choices):
            raise ValueError("correct_index out of range")

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "prompt": self.prompt,
            "choices": list(self.choices),
            "correct_index": self.correct_index,
            "explanation": self.explanation,
        }


@dataclass(frozen=True)
class Lesson:
    id: str
    title: str
    minutes: int
    content: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "minutes": self.minutes,
            "content": self.content,
        }


@dataclass(frozen=True)
class Module:
    id: str
    level: str
    order: int
    title: str
    summary: str
    minutes: int
    lessons: tuple[Lesson, ...]
    quiz: tuple[QuizQuestion, ...]

    def lesson_ids(self) -> tuple[str, ...]:
        return tuple(lesson.id for lesson in self.lessons)

    def question_ids(self) -> tuple[str, ...]:
        return tuple(q.id for q in self.quiz)

    def to_dict(self, include_answers: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.id,
            "level": self.level,
            "order": self.order,
            "title": self.title,
            "summary": self.summary,
            "minutes": self.minutes,
            "lessons": [lesson.to_dict() for lesson in self.lessons],
            "quiz": [
                q.to_dict() if include_answers else {
                    "id": q.id,
                    "prompt": q.prompt,
                    "choices": list(q.choices),
                }
                for q in self.quiz
            ],
        }
        return data


def _q(id: str, prompt: str, choices: Sequence[str], correct_index: int, explanation: str) -> QuizQuestion:
    return QuizQuestion(
        id=id,
        prompt=prompt,
        choices=tuple(choices),
        correct_index=correct_index,
        explanation=explanation,
    )


MODULES: tuple[Module, ...] = (
    Module(
        id="market_structure_basics",
        level="beginner",
        order=1,
        title="Market structure basics",
        summary="Trends, swing highs and lows, support and resistance.",
        minutes=25,
        lessons=(
            Lesson(
                id="ms_1",
                title="Swing points and trend",
                minutes=10,
                content=(
                    "A trend is a sequence of swing highs and swing lows. Higher highs with "
                    "higher lows describes an uptrend; lower highs with lower lows describes a "
                    "downtrend. When neither sequence holds, the market is ranging. Structure "
                    "is read on closed bars only, so a bar still forming never changes a "
                    "decision."
                ),
            ),
            Lesson(
                id="ms_2",
                title="Support and resistance",
                minutes=10,
                content=(
                    "Support is a price area where buying has previously stopped a decline; "
                    "resistance is an area where selling has previously stopped a rally. They "
                    "are zones, not single prices, and a zone that breaks can later act in "
                    "the opposite role."
                ),
            ),
            Lesson(
                id="ms_3",
                title="Regimes: trending and ranging",
                minutes=5,
                content=(
                    "The same strategy rarely works in every market state. A pullback "
                    "strategy fits a trend; a range-fade strategy fits a range. Labelling the "
                    "regime lets you judge a strategy only against the conditions it was "
                    "designed for."
                ),
            ),
        ),
        quiz=(
            _q(
                "ms_q1",
                "Which sequence describes an uptrend?",
                (
                    "Lower highs and lower lows",
                    "Higher highs and higher lows",
                    "Equal highs and equal lows",
                ),
                1,
                "An uptrend prints higher swing highs and higher swing lows.",
            ),
            _q(
                "ms_q2",
                "Support and resistance are best treated as:",
                ("Exact single prices", "Zones", "Guaranteed turning points"),
                1,
                "They are areas where price reacted before, not exact levels or guarantees.",
            ),
        ),
    ),
    Module(
        id="candles_and_timeframes",
        level="beginner",
        order=2,
        title="Candles and timeframes",
        summary="What a candle shows, why bar close matters, and how timeframes relate.",
        minutes=20,
        lessons=(
            Lesson(
                id="ct_1",
                title="Anatomy of a candle",
                minutes=10,
                content=(
                    "A candle records the open, high, low and close of one period. The body "
                    "spans open to close; the wicks show the extremes reached during the "
                    "period. A long wick says price visited that level and came back."
                ),
            ),
            Lesson(
                id="ct_2",
                title="Bar close and no lookahead",
                minutes=10,
                content=(
                    "A decision made on a candle must use only closed candles. Using the "
                    "current forming bar's high or close is lookahead: in a backtest it "
                    "borrows information the live system would not have had."
                ),
            ),
        ),
        quiz=(
            _q(
                "ct_q1",
                "A candle's wick shows:",
                (
                    "The fee paid on the trade",
                    "The extreme prices reached during the period",
                    "The number of trades in the period",
                ),
                1,
                "Wicks mark the high and low visited during the candle's period.",
            ),
            _q(
                "ct_q2",
                "Why must strategy decisions use closed bars only?",
                (
                    "To avoid lookahead that live trading could not have",
                    "Because open bars have no price",
                    "To make backtests slower",
                ),
                0,
                "A forming bar is not final; using it in a backtest is lookahead.",
            ),
        ),
    ),
    Module(
        id="indicators_intro",
        level="beginner",
        order=3,
        title="Indicators: RSI, moving averages, ATR",
        summary="What common indicators measure and what they do not predict.",
        minutes=25,
        lessons=(
            Lesson(
                id="ind_1",
                title="Moving averages",
                minutes=8,
                content=(
                    "A moving average smooths price over a window. Price above a rising "
                    "average often describes an uptrend; the average itself lags price and "
                    "does not forecast it."
                ),
            ),
            Lesson(
                id="ind_2",
                title="RSI",
                minutes=8,
                content=(
                    "RSI scales recent gains against recent losses into a bounded reading. A "
                    "high reading means strong recent gains, not automatically a reversal; in "
                    "a strong trend RSI can stay high for a long time."
                ),
            ),
            Lesson(
                id="ind_3",
                title="ATR",
                minutes=9,
                content=(
                    "Average True Range measures how much price moves per bar. It is used "
                    "for stop distance and position sizing, and to spot unusually volatile "
                    "conditions."
                ),
            ),
        ),
        quiz=(
            _q(
                "ind_q1",
                "ATR is most directly used for:",
                ("Predicting the next candle direction", "Measuring typical bar movement", "Counting trades"),
                1,
                "ATR measures the typical size of price movement per bar.",
            ),
            _q(
                "ind_q2",
                "A high RSI reading in a strong uptrend means:",
                (
                    "A reversal is guaranteed",
                    "Recent gains were strong; it can stay high in a trend",
                    "Volume is zero",
                ),
                1,
                "RSI is bounded and can stay high while a trend continues; it is not a signal by itself.",
            ),
        ),
    ),
    Module(
        id="risk_and_position_sizing",
        level="intermediate",
        order=4,
        title="Risk and position sizing",
        summary="Risk per trade, stop distance and R multiples.",
        minutes=25,
        lessons=(
            Lesson(
                id="risk_1",
                title="Risk per trade",
                minutes=10,
                content=(
                    "Risk per trade is the share of account equity lost if the stop is hit. "
                    "Position size follows from it: size = (equity * risk%) / stop distance. "
                    "The stop distance comes from the setup, not from the size you want."
                ),
            ),
            Lesson(
                id="risk_2",
                title="R multiples",
                minutes=8,
                content=(
                    "One R is the initial risk at the stop. A trade that makes twice the "
                    "risk is +2R. Measuring results in R makes trades of different sizes "
                    "comparable."
                ),
            ),
            Lesson(
                id="risk_3",
                title="Hard limits",
                minutes=7,
                content=(
                    "Daily loss cap, maximum drawdown cap, max open positions and max trades "
                    "per day are hard gates. When one is breached the order is rejected, not "
                    "resized."
                ),
            ),
        ),
        quiz=(
            _q(
                "risk_q1",
                "With equity 10,000, risk 1% and a stop 50 points away, position size is:",
                ("2 units", "10,000 units", "0.02 units"),
                0,
                "Risk amount = 100; size = 100 / 50 = 2 units.",
            ),
            _q(
                "risk_q2",
                "A trade that risks 100 and makes 200 is:",
                ("+0.5R", "+1R", "+2R"),
                2,
                "200 / 100 = 2R.",
            ),
            _q(
                "risk_q3",
                "When a daily loss limit is breached, the risk gate should:",
                ("Reject the new order", "Double the position", "Ignore it if the setup is strong"),
                0,
                "Limits are hard gates: the order is rejected.",
            ),
        ),
    ),
    Module(
        id="orders_stops_targets",
        level="intermediate",
        order=5,
        title="Orders, stops and targets",
        summary="Entries, stop loss, take-profit ladder and reward-to-risk.",
        minutes=20,
        lessons=(
            Lesson(
                id="ord_1",
                title="Entry, stop, target",
                minutes=10,
                content=(
                    "Every plan names an entry area, a stop where the idea is wrong, and "
                    "targets. The stop defines the risk; the first target defines the "
                    "reward-to-risk ratio measured against that risk."
                ),
            ),
            Lesson(
                id="ord_2",
                title="Invalidation",
                minutes=10,
                content=(
                    "Invalidation is the price or condition that cancels the idea even before "
                    "the stop is touched. Writing it down at entry keeps the exit rule "
                    "objective."
                ),
            ),
        ),
        quiz=(
            _q(
                "ord_q1",
                "Reward-to-risk compares:",
                ("Distance to target with distance to stop", "Account size with trade size", "Fees with spread"),
                0,
                "RR = reward distance / stop distance from the entry reference.",
            ),
            _q(
                "ord_q2",
                "What does the stop loss define?",
                ("The guaranteed profit", "The risk per unit if the idea is wrong", "The broker fee"),
                1,
                "The stop is where the trade idea is wrong; its distance sets the risk.",
            ),
        ),
    ),
    Module(
        id="backtesting_and_walk_forward",
        level="intermediate",
        order=6,
        title="Backtesting and walk-forward validation",
        summary="Realistic costs, out-of-sample tests and sample size.",
        minutes=25,
        lessons=(
            Lesson(
                id="bt_1",
                title="Costs and no lookahead",
                minutes=8,
                content=(
                    "A backtest that ignores fees, spread and slippage overstates results. "
                    "Decisions must use only data available at the decision bar."
                ),
            ),
            Lesson(
                id="bt_2",
                title="Walk-forward",
                minutes=9,
                content=(
                    "Walk-forward splits history into rolling train and test windows. "
                    "Parameters are chosen on train data and scored on unseen test data; only "
                    "the out-of-sample trades are evidence."
                ),
            ),
            Lesson(
                id="bt_3",
                title="Sample size and noise",
                minutes=8,
                content=(
                    "A handful of trades cannot separate skill from luck. Reports must show "
                    "the sample size, and below the minimum it is labelled insufficient data, "
                    "not a result."
                ),
            ),
        ),
        quiz=(
            _q(
                "bt_q1",
                "In walk-forward validation, which trades count as evidence?",
                ("Train-window trades", "Out-of-sample test-window trades", "All trades equally"),
                1,
                "Train metrics are optimistically biased; only test-window trades are out of sample.",
            ),
            _q(
                "bt_q2",
                "A strategy shows 3 trades and a 100% win rate. The correct label is:",
                ("Proven edge", "Insufficient data", "Ready for live trading"),
                1,
                "Three trades are far below any useful sample size.",
            ),
        ),
    ),
    Module(
        id="regime_drift_and_weakness",
        level="advanced",
        order=7,
        title="Regime analysis, drift and weakness review",
        summary="Per-regime buckets, live-vs-backtest drift and weakness flags.",
        minutes=25,
        lessons=(
            Lesson(
                id="adv_1",
                title="Per-regime performance",
                minutes=8,
                content=(
                    "Break a strategy's results down by regime. A strategy can be profitable "
                    "overall while losing in one regime; that weakness is hidden by the "
                    "average until the buckets are separated."
                ),
            ),
            Lesson(
                id="adv_2",
                title="Live vs backtest drift",
                minutes=9,
                content=(
                    "Drift monitoring compares rolling live performance with the backtest "
                    "expectation band. Outside the band raises an alert to review, not an "
                    "automatic change."
                ),
            ),
            Lesson(
                id="adv_3",
                title="Review queue and approval gate",
                minutes=8,
                content=(
                    "A parameter change is proposed, backtested, walk-forward tested and "
                    "checked out of sample; only an approved review item changes live "
                    "parameters, and every step is audited."
                ),
            ),
        ),
        quiz=(
            _q(
                "adv_q1",
                "Live expectancy falls below the backtest band on a large enough sample. The system should:",
                ("Change parameters automatically", "Raise a drift alert for review", "Ignore it"),
                1,
                "Drift raises an alert; changes go through the review queue and approval.",
            ),
            _q(
                "adv_q2",
                "A proposed parameter change can change live parameters after:",
                (
                    "It is proposed",
                    "It passes validation and is explicitly approved",
                    "The backtest looks good",
                ),
                1,
                "Only an approved, validated review item changes live parameters.",
            ),
        ),
    ),
    Module(
        id="trading_psychology_and_journal",
        level="advanced",
        order=8,
        title="Process, journal and mistake review",
        summary="Following the plan, logging decisions and reviewing mistakes without hindsight bias.",
        minutes=20,
        lessons=(
            Lesson(
                id="psy_1",
                title="Process over outcome",
                minutes=10,
                content=(
                    "A good decision can lose and a bad decision can win. Judge trades by "
                    "whether the rules and risk limits were followed, not only by the result "
                    "on one trade."
                ),
            ),
            Lesson(
                id="psy_2",
                title="Mistake review",
                minutes=10,
                content=(
                    "Reviewing closed trades against the recorded rule conditions shows which "
                    "rule was broken or followed. Revenge trades, oversized positions and "
                    "moved stops are process errors even when they end in profit."
                ),
            ),
        ),
        quiz=(
            _q(
                "psy_q1",
                "A trade that followed every rule and lost is:",
                ("A process mistake", "A valid decision with a losing outcome", "Proof the rules fail"),
                1,
                "Outcomes are uncertain; following the rules is the right measure of the decision.",
            ),
            _q(
                "psy_q2",
                "Journaling closed trades against the recorded conditions helps you:",
                ("Predict the next candle", "Spot repeated rule breaks", "Remove the need for a stop"),
                1,
                "It surfaces repeated process errors.",
            ),
        ),
    ),
)


def _ordered(modules: Sequence[Module]) -> tuple[Module, ...]:
    return tuple(sorted(modules, key=lambda m: (_LEVEL_RANK[m.level], m.order, m.id)))


def list_modules(level: str | None = None) -> tuple[Module, ...]:
    """Curriculum modules ordered beginner -> advanced (optionally at one level)."""
    ordered = _ordered(MODULES)
    if level is None:
        return ordered
    wanted = _validate_level(level)
    return tuple(m for m in ordered if m.level == wanted)


def get_module(module_id: str) -> Module:
    for module in MODULES:
        if module.id == module_id:
            return module
    raise KeyError(f"unknown curriculum module {module_id!r}")


def module_outline(modules: Sequence[Module] | None = None, *, include_answers: bool = False) -> list[dict[str, Any]]:
    """Serialisable module list (answers hidden by default)."""
    items = _ordered(modules) if modules is not None else list_modules()
    return [m.to_dict(include_answers=include_answers) for m in items]


# ---------------------------------------------------------------------------
# Quiz grading
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class AnswerFeedback:
    question_id: str
    given: Any
    correct: bool
    correct_index: int
    correct_choice: str
    explanation: str
    answered: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "question_id": self.question_id,
            "given": self.given,
            "answered": self.answered,
            "correct": self.correct,
            "correct_index": self.correct_index,
            "correct_choice": self.correct_choice,
            "explanation": self.explanation,
        }


@dataclass(frozen=True)
class QuizResult:
    total: int
    correct: int
    score: float
    passed: bool
    pass_threshold: float
    feedback: tuple[AnswerFeedback, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "correct": self.correct,
            "score": self.score,
            "passed": self.passed,
            "pass_threshold": self.pass_threshold,
            "feedback": [f.to_dict() for f in self.feedback],
        }


def _resolve_answer(question: QuizQuestion, answer: Any) -> int | None:
    """Map an answer (0-based index or choice text) to a choice index, else None."""
    if answer is None:
        return None
    if isinstance(answer, bool):
        return None
    if isinstance(answer, int):
        return answer if 0 <= answer < len(question.choices) else None
    if isinstance(answer, str):
        text = answer.strip()
        if text.isdigit():
            idx = int(text)
            return idx if 0 <= idx < len(question.choices) else None
        lowered = text.lower()
        for idx, choice in enumerate(question.choices):
            if choice.strip().lower() == lowered:
                return idx
    return None


def grade_quiz(
    module_or_questions: Module | Sequence[QuizQuestion],
    answers: Mapping[str, Any] | Sequence[Any],
    *,
    pass_threshold: float = 0.7,
) -> QuizResult:
    """Grade quiz answers; missing answers count as incorrect.

    ``answers`` is a mapping ``question_id -> answer`` or a sequence in question
    order. An answer is a 0-based choice index, a digit string, or the choice
    text itself.
    """
    if not 0.0 <= pass_threshold <= 1.0:
        raise ValueError("pass_threshold must be between 0 and 1")
    questions = (
        module_or_questions.quiz
        if isinstance(module_or_questions, Module)
        else tuple(module_or_questions)
    )
    if not questions:
        raise ValueError("no quiz questions to grade")

    def given_for(q: QuizQuestion, position: int) -> Any:
        if isinstance(answers, Mapping):
            return answers.get(q.id)
        if position < len(answers):
            return answers[position]
        return None

    feedback: list[AnswerFeedback] = []
    correct_count = 0
    for position, question in enumerate(questions):
        given = given_for(question, position)
        resolved = _resolve_answer(question, given)
        is_correct = resolved == question.correct_index
        if is_correct:
            correct_count += 1
        feedback.append(
            AnswerFeedback(
                question_id=question.id,
                given=given,
                answered=given is not None,
                correct=is_correct,
                correct_index=question.correct_index,
                correct_choice=question.choices[question.correct_index],
                explanation=question.explanation,
            )
        )
    total = len(questions)
    score = correct_count / total
    return QuizResult(
        total=total,
        correct=correct_count,
        score=score,
        passed=score >= pass_threshold,
        pass_threshold=pass_threshold,
        feedback=tuple(feedback),
    )


# ---------------------------------------------------------------------------
# Learning plan
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PlanWeek:
    week: int
    module_ids: tuple[str, ...]
    titles: tuple[str, ...]
    minutes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "week": self.week,
            "module_ids": list(self.module_ids),
            "titles": list(self.titles),
            "minutes": self.minutes,
        }


@dataclass(frozen=True)
class LearningPlan:
    level: str
    weekly_minutes: int
    total_modules: int
    total_minutes: int
    weeks: tuple[PlanWeek, ...]
    notes: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "level": self.level,
            "weekly_minutes": self.weekly_minutes,
            "total_modules": self.total_modules,
            "total_minutes": self.total_minutes,
            "weeks": [w.to_dict() for w in self.weeks],
            "notes": list(self.notes),
        }


def generate_learning_plan(
    level: str,
    *,
    available_minutes_per_week: int = 180,
    completed_modules: Sequence[str] = (),
    modules: Sequence[Module] | None = None,
) -> LearningPlan:
    """Pace the modules for a user's level into weeks by weekly study time.

    A beginner starts at the beginner modules; intermediate starts at the
    intermediate modules (advanced ones included); advanced gets the advanced
    modules. Completed modules are skipped.
    """
    if available_minutes_per_week < 1:
        raise ValueError("available_minutes_per_week must be at least 1")
    normalized_level = _validate_level(level)
    start_rank = _LEVEL_RANK[normalized_level]
    pool = _ordered(modules if modules is not None else MODULES)
    completed = {str(m) for m in completed_modules}
    selected = [
        m for m in pool if _LEVEL_RANK[m.level] >= start_rank and m.id not in completed
    ]
    notes: list[str] = []
    unknown_completed = sorted(completed - {m.id for m in pool})
    if unknown_completed:
        notes.append(f"ignored unknown completed module id(s): {', '.join(unknown_completed)}")
    if not selected:
        notes.append("no modules left for this level; all selected modules are completed")

    weeks: list[PlanWeek] = []
    current: list[Module] = []
    current_minutes = 0
    for module in selected:
        if current and current_minutes + module.minutes > available_minutes_per_week:
            weeks.append(
                PlanWeek(
                    week=len(weeks) + 1,
                    module_ids=tuple(m.id for m in current),
                    titles=tuple(m.title for m in current),
                    minutes=current_minutes,
                )
            )
            current = []
            current_minutes = 0
        current.append(module)
        current_minutes += module.minutes
        if current_minutes >= available_minutes_per_week:
            weeks.append(
                PlanWeek(
                    week=len(weeks) + 1,
                    module_ids=tuple(m.id for m in current),
                    titles=tuple(m.title for m in current),
                    minutes=current_minutes,
                )
            )
            current = []
            current_minutes = 0
    if current:
        weeks.append(
            PlanWeek(
                week=len(weeks) + 1,
                module_ids=tuple(m.id for m in current),
                titles=tuple(m.title for m in current),
                minutes=current_minutes,
            )
        )
    if weeks and any(w.minutes > available_minutes_per_week for w in weeks):
        notes.append("some modules are longer than the weekly time; they get a week of their own")
    return LearningPlan(
        level=normalized_level,
        weekly_minutes=int(available_minutes_per_week),
        total_modules=len(selected),
        total_minutes=sum(m.minutes for m in selected),
        weeks=tuple(weeks),
        notes=tuple(notes),
    )


__all__ = [
    "LEVELS",
    "MODULES",
    "AnswerFeedback",
    "LearningPlan",
    "Lesson",
    "Module",
    "PlanWeek",
    "QuizQuestion",
    "QuizResult",
    "generate_learning_plan",
    "get_module",
    "grade_quiz",
    "list_modules",
    "module_outline",
]
