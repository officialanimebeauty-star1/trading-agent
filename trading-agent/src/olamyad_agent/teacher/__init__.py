"""AI teacher service (Phase 7).

Read-only on stored records; text out only. No function in this package calls
the execution layer or the OMS.

- ``provider.py``     LLM provider protocol + deterministic fake client
- ``facts.py``        stored-fact extraction and number sanitising
- ``explanation.py``  explain_signal / explain_rejection (strictly from stored fields)
- ``curriculum.py``   beginner -> advanced modules, quizzes, grading, learning plans
- ``chart_review.py`` chart image review stub with provider protocol and disclaimers
"""

from .chart_review import (
    ALLOWED_MEDIA_TYPES,
    DISCLAIMERS,
    ChartReview,
    ChartReviewProvider,
    ChartReviewRefused,
    ChartReviewRequest,
    FakeChartReviewProvider,
    detect_image_type,
    review_chart,
)
from .curriculum import (
    LEVELS,
    MODULES,
    LearningPlan,
    Module,
    QuizQuestion,
    QuizResult,
    generate_learning_plan,
    get_module,
    grade_quiz,
    list_modules,
    module_outline,
)
from .explanation import (
    RejectionExplanation,
    SignalExplanation,
    explain_rejection,
    explain_signal,
)
from .facts import collect_stored_numbers, sanitize_narrative
from .provider import (
    DEFAULT_SYSTEM_PROMPT,
    FakeLLMClient,
    LLMClient,
    LLMRequest,
    LLMResponse,
)

__all__ = [
    "ALLOWED_MEDIA_TYPES",
    "ChartReview",
    "ChartReviewProvider",
    "ChartReviewRefused",
    "ChartReviewRequest",
    "DEFAULT_SYSTEM_PROMPT",
    "DISCLAIMERS",
    "FakeChartReviewProvider",
    "FakeLLMClient",
    "LEVELS",
    "LLMClient",
    "LLMRequest",
    "LLMResponse",
    "LearningPlan",
    "MODULES",
    "Module",
    "QuizQuestion",
    "QuizResult",
    "RejectionExplanation",
    "SignalExplanation",
    "collect_stored_numbers",
    "detect_image_type",
    "explain_rejection",
    "explain_signal",
    "generate_learning_plan",
    "get_module",
    "grade_quiz",
    "list_modules",
    "module_outline",
    "review_chart",
    "sanitize_narrative",
]
