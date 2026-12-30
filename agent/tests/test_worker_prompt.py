"""Prompt assembly + time-note logic in worker.py (pure functions only)."""

from worker import (
    _build_instructions,
    _time_note,
    _topic_budgets,
    build_schedule,
    wrap_window,
)


def _node(q: str, budget: int | None = None, node_type: str = "topic") -> dict:
    return {"seed_question": q, "soft_budget_seconds": budget, "node_type": node_type}


class TestTopicBudgets:
    def test_scales_soft_budgets_to_interview_clock(self):
        # Two 300s topics against a 600s interview: 85% of the clock split
        # proportionally → ~4 min each, not the raw 5 min from the plan.
        out = _topic_budgets([_node("a", 300), _node("b", 300)], 600)
        assert out == [("a", 4), ("b", 4)]

    def test_proportional_split_keeps_ratios(self):
        # 85% of 1800s split 2:1 → 1020s and 510s → 17 and 8 min (8.5 rounds down).
        out = _topic_budgets([_node("a", 600), _node("b", 300)], 1800)
        assert out == [("a", 17), ("b", 8)]

    def test_even_split_when_budget_missing(self):
        out = _topic_budgets([_node("a", 300), _node("b", None)], 600)
        assert out[0][1] == out[1][1]

    def test_falls_back_to_default_questions(self):
        out = _topic_budgets([], 900)
        assert len(out) == 3
        assert all(m >= 1 for _, m in out)

    def test_excludes_wrap_and_candidate_questions_nodes(self):
        nodes = [
            _node("real", 300),
            _node("bye", 60, node_type="wrap"),
            _node("any questions?", 60, node_type="candidate_questions"),
        ]
        out = _topic_budgets(nodes, 600)
        assert [q for q, _ in out] == ["real"]

    def test_minimum_one_minute_per_topic(self):
        out = _topic_budgets([_node(f"q{i}", 300) for i in range(10)], 120)
        assert all(m == 1 for _, m in out)


class TestTimeNote:
    SCHEDULE = [400, 800, 1200]

    def note(self, elapsed: int, remaining: int) -> str:
        return _time_note(elapsed, remaining, 180, self.SCHEDULE)

    def test_names_the_topic_that_is_due(self):
        note = self.note(420, 1380)
        assert "7 min elapsed" in note
        assert "23 min remaining" in note
        assert "topic 2 of 3" in note
        assert "too early to wrap up" in note
        assert "never read aloud" in note

    def test_plan_finished_early_means_more_depth_not_the_end(self):
        note = self.note(1300, 500)
        assert "least evidence" in note
        assert "too early to wrap up" in note

    def test_final_minutes_invite_questions_but_no_goodbye(self):
        note = self.note(1650, 150)
        assert "ask the hiring team" in note
        assert "Do not say goodbye yet" in note

    def test_close_leaves_time_for_the_goodbye(self):
        assert "Time to close" in self.note(1715, 85)


def test_schedule_fills_the_interview():
    ends = build_schedule([_node("a", 300), _node("b", 300)], 1800)
    assert ends == sorted(ends)
    assert ends[-1] >= 1800 - wrap_window(1800) - 60


def test_wrap_window_is_shorter_for_short_interviews():
    assert wrap_window(900) == 150
    assert wrap_window(1800) == 180


class TestBuildInstructions:
    def test_prompt_carries_duration_budgets_and_time_rules(self):
        boot = {
            "nodes": [_node("Tell me about X.", 300), _node("Tell me about Y.", 300)],
            "config": {"max_duration_seconds": 900},
            "voice": {"elevenlabs_id": "v", "style": "crisp and direct"},
        }
        prompt = _build_instructions(boot, 900)
        assert "about 15 minutes" in prompt
        assert "1. (about " in prompt
        assert "# Time\n" in prompt
        assert "[Time check" in prompt
        assert "Maintain a crisp and direct tone." in prompt

    def test_empty_boot_still_produces_full_prompt(self):
        prompt = _build_instructions({}, 600)
        assert "about 10 minutes" in prompt
        assert "# Time\n" in prompt
        assert prompt.count("(about ") == 3  # default question bank

    def test_role_rubric_and_sample_questions_drive_the_interview(self):
        boot = {
            "nodes": [
                _node("Hello!", 45, node_type="intro"),
                {**_node("Design X.", 300), "target_criteria": ["design"]},
            ],
            "rubric": [
                {
                    "key": "design",
                    "name": "System Design",
                    "description": "Weighs trade-offs.",
                    "weight": 60.0,
                }
            ],
            "context": {
                "requisition": {
                    "title": "Backend Engineer",
                    "role_objective": "Own lending.",
                    "technical_requirements": ["Postgres"],
                    "sample_questions": ["How do you avoid double charges?"],
                },
                "resume": "# Asha",
            },
        }
        prompt = _build_instructions(boot, 1800)
        for text in (
            "Own lending.",
            "Required skills: Postgres",
            "System Design (weight 60): Weighs trade-offs.",
            "How do you avoid double charges?",
            "Design X. [assesses: System Design]",
            "# Asha",
        ):
            assert text in prompt
        # The greeting is spoken separately, not a topic to spend minutes on.
        assert "Hello!" not in prompt
