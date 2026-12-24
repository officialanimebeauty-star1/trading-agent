from __future__ import annotations

import unittest

from olamyad_agent.teacher import (
    LEVELS,
    generate_learning_plan,
    get_module,
    grade_quiz,
    list_modules,
    module_outline,
)


class TestCurriculum(unittest.TestCase):
    def test_modules_ordered_beginner_to_advanced(self) -> None:
        modules = list_modules()
        ranks = [LEVELS.index(m.level) for m in modules]
        self.assertEqual(ranks, sorted(ranks))
        self.assertEqual({m.level for m in modules}, set(LEVELS))
        ids = [m.id for m in modules]
        self.assertEqual(len(ids), len(set(ids)))
        for module in modules:
            self.assertTrue(module.lessons, module.id)
            self.assertGreaterEqual(len(module.quiz), 2, module.id)
            self.assertGreater(module.minutes, 0)
            qids = [q.id for q in module.quiz]
            self.assertEqual(len(qids), len(set(qids)))
            for q in module.quiz:
                self.assertGreaterEqual(len(q.choices), 2)
                self.assertTrue(q.explanation)

    def test_list_modules_by_level_and_outline_hides_answers(self) -> None:
        beginner = list_modules("beginner")
        self.assertTrue(beginner)
        self.assertTrue(all(m.level == "beginner" for m in beginner))
        intermediate = list_modules("intermediate")
        self.assertTrue(all(m.level == "intermediate" for m in intermediate))
        outline = module_outline(include_answers=False)
        self.assertTrue(all("correct_index" not in q for m in outline for q in m["quiz"]))
        with_answers = module_outline(include_answers=True)
        self.assertTrue(all("correct_index" in q for m in with_answers for q in m["quiz"]))
        with self.assertRaises(ValueError):
            list_modules("expert")
        with self.assertRaises(KeyError):
            get_module("nope")

    def test_grade_quiz_perfect_and_failed(self) -> None:
        module = get_module("risk_and_position_sizing")
        perfect = {q.id: q.correct_index for q in module.quiz}
        result = grade_quiz(module, perfect)
        self.assertEqual(result.total, len(module.quiz))
        self.assertEqual(result.correct, result.total)
        self.assertEqual(result.score, 1.0)
        self.assertTrue(result.passed)
        self.assertTrue(all(f.correct for f in result.feedback))

        wrong = {q.id: (q.correct_index + 1) % len(q.choices) for q in module.quiz}
        failed = grade_quiz(module, wrong)
        self.assertEqual(failed.correct, 0)
        self.assertEqual(failed.score, 0.0)
        self.assertFalse(failed.passed)
        self.assertTrue(all(not f.correct for f in failed.feedback))
        self.assertTrue(all(f.explanation for f in failed.feedback))

        empty = grade_quiz(module, {})
        self.assertEqual(empty.correct, 0)
        self.assertFalse(empty.passed)
        self.assertTrue(all(not f.answered for f in empty.feedback))

    def test_grade_quiz_accepts_choice_text_digit_string_and_sequence(self) -> None:
        module = get_module("market_structure_basics")
        first, second = module.quiz
        by_text = {first.id: first.choices[first.correct_index].upper(), second.id: "bogus choice"}
        result = grade_quiz(module, by_text)
        self.assertEqual(result.correct, 1)
        self.assertFalse(result.passed)  # 1/2 = 0.5 < 0.7
        self.assertTrue(result.passed is False)
        self.assertTrue(grade_quiz(module, by_text, pass_threshold=0.5).passed)

        by_index_strings = [str(q.correct_index) for q in module.quiz]
        self.assertTrue(grade_quiz(module, by_index_strings).passed)
        by_sequence = [q.correct_index for q in module.quiz]
        self.assertTrue(grade_quiz(module, by_sequence).passed)
        partial_sequence = [0] * len(module.quiz)
        self.assertEqual(grade_quiz(module, partial_sequence).total, len(module.quiz))

        with self.assertRaises(ValueError):
            grade_quiz(module, {}, pass_threshold=1.5)
        from olamyad_agent.teacher.curriculum import QuizQuestion

        with self.assertRaises(ValueError):
            grade_quiz([QuizQuestion(id="x", prompt="?", choices=("a", "b"), correct_index=5, explanation="")], [])

    def test_learning_plan_by_level(self) -> None:
        beginner = generate_learning_plan("beginner", available_minutes_per_week=60)
        all_modules = list_modules()
        self.assertEqual(beginner.level, "beginner")
        self.assertEqual(beginner.total_modules, len(all_modules))
        self.assertEqual(beginner.total_minutes, sum(m.minutes for m in all_modules))
        self.assertEqual(
            [mid for week in beginner.weeks for mid in week.module_ids],
            [m.id for m in all_modules],
        )
        self.assertTrue(all(w.minutes <= 60 for w in beginner.weeks))
        self.assertGreater(len(beginner.weeks), 1)

        intermediate = generate_learning_plan("intermediate", available_minutes_per_week=200)
        intermediate_ids = {
            mid for week in intermediate.weeks for mid in week.module_ids
        }
        self.assertEqual(
            intermediate_ids, {m.id for m in all_modules if m.level != "beginner"}
        )
        self.assertEqual(
            [week.week for week in intermediate.weeks],
            list(range(1, len(intermediate.weeks) + 1)),
        )

        advanced = generate_learning_plan("Advanced", available_minutes_per_week=200)
        self.assertEqual(advanced.level, "advanced")
        advanced_ids = [mid for week in advanced.weeks for mid in week.module_ids]
        self.assertEqual(
            advanced_ids, [m.id for m in all_modules if m.level == "advanced"]
        )

        completed = generate_learning_plan(
            "advanced",
            available_minutes_per_week=200,
            completed_modules=([m.id for m in all_modules if m.level == "advanced"][0], "unknown_id"),
        )
        remaining = [mid for week in completed.weeks for mid in week.module_ids]
        self.assertEqual(len(remaining), 1)
        self.assertTrue(any("unknown completed" in note for note in completed.notes))

        done = generate_learning_plan(
            "advanced",
            available_minutes_per_week=200,
            completed_modules=[m.id for m in all_modules if m.level == "advanced"],
        )
        self.assertEqual(done.total_modules, 0)
        self.assertEqual(done.weeks, ())
        self.assertTrue(any("no modules left" in note for note in done.notes))

        tiny = generate_learning_plan("beginner", available_minutes_per_week=1)
        self.assertEqual(len(tiny.weeks), len(all_modules))
        self.assertTrue(any("longer than the weekly time" in n for n in tiny.notes))

        with self.assertRaises(ValueError):
            generate_learning_plan("guru")
        with self.assertRaises(ValueError):
            generate_learning_plan("beginner", available_minutes_per_week=0)

        payload = beginner.to_dict()
        self.assertEqual(payload["level"], "beginner")
        self.assertEqual(len(payload["weeks"]), len(beginner.weeks))


if __name__ == "__main__":
    unittest.main()
