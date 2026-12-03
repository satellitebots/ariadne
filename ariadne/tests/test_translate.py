"""translate.py: the orchestrator model puts a person's answer in the shape its check command needs."""
from types import SimpleNamespace

from ariadne import translate
from ariadne.tests.test_engine import FLOWS

GATE = {"type": "run", "text": "python {checks}/sources_ledger.py SOURCES.md --within-days {within_days}"}
ASKS = {"within_days": "How far back may sources go: a number of days?"}


class Broker:
    def __init__(self):
        self.leases = []

    def acquire(self, kind, ref, model, **kw):
        self.leases.append((kind, model))
        return SimpleNamespace(release=lambda: None)


def ctx():
    return SimpleNamespace(broker=Broker(), flows=FLOWS, catalog=None,
                           orchestrator=SimpleNamespace(_model=lambda *a, **k: "orch-model"))


def spec(answer):
    return {"flow": "investigation", "params": {"within_days": answer, "question": "why did MSFT fall today?"},
            "steps": [{"title": "Gather", "instruction": "within {within_days} days", "gate": GATE}]}


def model(reply):
    seen = []

    def ask(m, prompt):
        seen.append((m, prompt))
        if isinstance(reply, Exception):
            raise reply
        return reply
    return ask, seen


def test_the_model_turns_words_into_the_value():
    ask, seen = model("4")
    sp, notes, qs = translate.shape(spec("no more than 4 days back."), ASKS, ctx(), "d1", ask=ask)
    assert sp["params"]["within_days"] == "4" and qs == []
    assert notes == ["within_days: 'no more than 4 days back.' -> 4"]
    m, prompt = seen[0]
    assert m == "orch-model" and "--within-days" in prompt and "no more than 4 days back." in prompt
    assert ASKS["within_days"] in prompt


def test_the_model_reads_what_the_plain_rule_cannot():
    ask, _ = model("7")
    sp, _, _ = translate.shape(spec("the past week"), ASKS, ctx(), "d1", ask=ask)
    assert sp["params"]["within_days"] == "7"


def test_an_unclear_answer_becomes_a_question_for_the_person():
    ask, _ = model("UNCLEAR: How many days back, as a number?")
    sp, notes, qs = translate.shape(spec("recent stuff"), ASKS, ctx(), "d1", ask=ask)
    assert qs == ["within_days: How many days back, as a number?"]
    assert sp["params"]["within_days"] == "recent stuff" and notes == []


def test_no_model_falls_back_to_the_plain_rule():
    ask, _ = model(ConnectionError("server down"))
    sp, notes, _ = translate.shape(spec("no more than 4 days back."), ASKS, ctx(), "d1", ask=ask)
    assert sp["params"]["within_days"] == "4" and notes[0].endswith("(plain rule)")


def test_a_reply_that_is_not_one_value_is_not_trusted():
    ask, _ = model("about 4 days")
    sp, notes, _ = translate.shape(spec("no more than 4 days back."), ASKS, ctx(), "d1", ask=ask)
    assert sp["params"]["within_days"] == "4" and notes[0].endswith("(plain rule)")


def test_a_clean_value_needs_no_model_and_no_lease():
    ask, seen = model("x")
    c = ctx()
    sp, notes, qs = translate.shape(spec("14"), ASKS, c, "d1", ask=ask)
    assert seen == [] and c.broker.leases == [] and sp["params"]["within_days"] == "14" and notes == []


def test_answers_that_only_go_into_prose_are_left_as_written():
    """The question goes into instructions, not a command: words are fine there."""
    ask, seen = model("x")
    sp, _, _ = translate.shape(spec("14"), ASKS, ctx(), "d1", ask=ask)
    assert sp["params"]["question"] == "why did MSFT fall today?" and seen == []
