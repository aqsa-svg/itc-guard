"""Scoring the matcher against the fixture answer key.

Only ever used against generated fixtures. Real portal data has no answer key,
which is the whole reason the fixtures exist.
"""

from .answer_key import AnswerKey, AnswerKeyError, TruthEntry
from .evaluate import (
    EvaluationReport,
    MatchVerdict,
    TierScore,
    UnmatchedKind,
    UnmatchedRow,
    Verdict,
    evaluate,
)
from .report import render_evaluation

__all__ = [
    "AnswerKey",
    "AnswerKeyError",
    "EvaluationReport",
    "MatchVerdict",
    "TierScore",
    "TruthEntry",
    "UnmatchedKind",
    "UnmatchedRow",
    "Verdict",
    "evaluate",
    "render_evaluation",
]
