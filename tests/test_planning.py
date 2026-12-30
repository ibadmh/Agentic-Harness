import re

import pytest
from conftest import CONFIG, task

from agentic_harness.cases import TEMPLATE, CaseError, check_cases, missing_ids, parse_cases
from agentic_harness.config import ConfigError, parse
from agentic_harness.context import task_packet
from agentic_harness.planning import PlanError, check_plan, crowded, plan, plan_text
from agentic_harness.sessions import Paused
from agentic_harness.state import Case, Run, Task

HEAD = "| ID | Feature | Steps or input | Expected | Kind | How |\n|---|---|---|---|---|---|\n"
ROW_1 = "| TC-01 | Sign in | right password | dashboard | normal | unit |\n"
ROW_2 = "| TC-02 | Sign in | wrong password | locked | edge | api |\n"
DESIGN = "# Shop\n\n## Test cases\n\n" + HEAD + ROW_1 + ROW_2
APP = CONFIG + '[app]\nstart = "run"\nurl = "http://localhost:3000"\n'


def ids(cases):
    return [c.id for c in cases]


def refused(design):
    with pytest.raises(CaseError) as error:
        parse_cases(design)
    problems, _, template = str(error.value).partition("Template:")
    assert TEMPLATE.strip() in template
    return problems


# Reading the design


def test_a_table_is_read_in_full():
    assert parse_cases(DESIGN) == [
        Case("TC-01", "Sign in", "right password", "dashboard", "normal", "unit"),
        Case("TC-02", "Sign in", "wrong password", "locked", "edge", "api"),
    ]
    assert len(parse_cases(TEMPLATE)) == 3


@pytest.mark.parametrize(
    "text",
    [
        DESIGN.replace("\n", "\r\n"),
        "\ufeff" + DESIGN.removeprefix("# Shop\n\n"),
        DESIGN.replace("## Test cases", "## 4. TEST CASES (must pass) ##"),
        DESIGN.replace("## Test cases", "## Test cases\n\n### Signing in"),
        DESIGN.replace("|---|", "|:--|", 1).replace("| ID ", "|**id**").replace("| How |", "|HOW"),
        DESIGN.replace("| TC-01 |", "TC-01|").replace("| TC-02 |", "   |  `TC-02`  |"),
        DESIGN.replace("normal", "Normal").replace("Steps or input", "Steps / input"),
        DESIGN.replace("| How |", "| How (unit, api, browser) |"),
        DESIGN.replace(
            "Test cases\n", "Test cases\n\n| Kind | Meaning |\n|---|---|\n| edge | x |\n"
        ),
    ],
)
def test_the_form_of_a_table_may_vary(text):
    assert parse_cases(text) == parse_cases(DESIGN)


def test_columns_may_come_in_any_order_with_others_between():
    text = (
        "# Test cases\n| How | Owner | Expected | ID | Kind | Input | Feature |\n"
        "|-|-|-|-|-|-|-|\n| api | me | 404 | A_1 | error | /x | Pages |\n"
    )
    assert parse_cases(text) == [Case("A_1", "Pages", "/x", "404", "error", "api")]


def test_an_escaped_pipe_belongs_to_its_cell():
    text = DESIGN.replace("right password", r"a \| b").replace("| dashboard", r"| `x\|y`")
    assert (parse_cases(text)[0].steps, parse_cases(text)[0].expected) == ("a | b", "`x|y`")
    assert "TC-01: more cells than columns" in refused(DESIGN.replace("right password", "a | b"))


def test_tables_of_several_design_files_are_all_read():
    other = "# Reports\n\n## Test cases\n\n" + HEAD + ROW_1.replace("TC-01", "TC-03")
    assert ids(parse_cases(f"{DESIGN}\n\n## Later\n\ntext\n\n{other}")) == [
        "TC-01",
        "TC-02",
        "TC-03",
    ]
    both = refused(f"{DESIGN}\n\n{DESIGN}")
    assert "TC-01 and TC-01: every case needs an id" in both and "TC-02 and TC-02" in both


@pytest.mark.parametrize("fence", ["```", "~~~", "````md"])
def test_a_table_in_a_code_block_is_ignored(fence):
    end = fence.removesuffix("md")
    block = f"{fence}\n## Test cases\n\n{HEAD}{ROW_1}{end}\n"
    assert "no test case table" in refused(f"# Design\n\n## Test cases\n\n{block}")
    text = DESIGN + "\n" + block.replace("TC-01", "TC-09") + "\n" + HEAD
    assert ids(parse_cases(text + ROW_1.replace("TC-01", "TC-03"))) == ["TC-01", "TC-02", "TC-03"]
    assert "never closed" in refused(f"{DESIGN}\n{fence}\nx\n")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("# Shop\n\nBuild it.\n", "no test case table"),
        (DESIGN.replace("Test cases", "Other"), "no test case table"),
        (DESIGN.replace("## Test cases", "## Test cases\n\n## Data"), "no test case table"),
        ("# Test cases\n\n" + HEAD, "no rows"),
        (DESIGN.replace("Expected", "Result"), "no column Expected"),
        (
            DESIGN + "\n| ID | What | Result |\n|---|---|---|\n| TC-03 | x | y |\n",
            "no column Feature",
        ),
        (DESIGN.replace("Feature", "Input"), "more than one column Steps or input"),
        (DESIGN.replace("TC-02", ""), "a row has no id: |  | Sign in | wrong password"),
        (DESIGN.replace("TC-02", "TC-01"), "TC-01 and TC-01: every case"),
        (DESIGN.replace("TC-02", "tc_01"), "look the same in a test's name"),
        (DESIGN.replace("TC-02", "TC 02"), "'TC 02' is not an id"),
        (DESIGN.replace("TC-02", "2"), "'2' is not an id"),
        (DESIGN.replace("edge", "corner"), "TC-02: kind is 'corner'"),
        (DESIGN.replace("| api |", "|"), "TC-02: how is ''"),
        (DESIGN.replace("locked", " "), "TC-02: the expected result is empty"),
        (DESIGN.replace("locked", "-"), "TC-02: the expected result is empty"),
    ],
)
def test_poor_content_is_refused(text, message):
    assert message in refused(text)


def test_every_problem_is_listed_at_once():
    found = refused(DESIGN.replace("dashboard", "").replace("edge", "x").replace("api", "y"))
    assert found.count("\n- ") == 3


# Spreading the cases over tasks


def case(ident, kind="normal", source="design", how="unit"):
    return Case(ident, "f", "s", "e", kind, how, source)


def with_cases(ident, *cases):
    t = task(ident)
    t.cases = list(cases)
    return t


N, E = case("TC-01"), case("TC-02", "edge")


def test_a_good_spread_passes_and_two_tasks_may_share_a_case():
    assert check_cases([with_cases("a", N, E)], [N, E]) == ""
    own = case("TC-A1", "error", "planner")
    assert check_cases([with_cases("a", N, E), with_cases("b", N, own)], [N, E]) == ""


def test_every_fault_in_the_spread_is_told_at_once():
    own = case("X-1", "normal", "planner")
    third = case("TC-03")
    tasks = [with_cases("a", N, own), with_cases("b", own, case("TC-99", "edge")), with_cases("c")]
    lines = check_cases(tasks, [N, E, third]).splitlines()
    assert lines == [
        "a has no edge or error case",
        "b names 'TC-99', which is not a case of the design",
        "b has no edge or error case",
        "c has no normal case",
        "c has no edge or error case",
        "the added case X-1 is used 2 times (a, b); give each its own id",
        "no task has these cases of the design: TC-02, TC-03",
    ]


def test_an_added_case_is_held_to_the_same_rules():
    own = Case("bad id 1", kind="edge", how="unit", source="planner")
    found = check_cases([with_cases("a", N, own)], [N])
    assert "is not an id" in found and "expected result is empty" in found


@pytest.mark.parametrize(
    "text",
    ["def test_tc_01_signs_in():", "def test_TC01():", 'it("tc-01: signs in")', "// TC-01",
     "void testTC01SignsIn()", "func TestTc01SignsIn(", "test_x_tc_01"],
)  # fmt: skip
def test_an_id_is_found_however_a_test_has_to_write_it(text):
    assert missing_ids(with_cases("a", N, E), {"t": text}) == ["TC-02"]


@pytest.mark.parametrize("text", ["tc_10", "TC-11", "tc_010", "etc-1", "tc_1a", "tc 1", ""])
def test_a_longer_id_does_not_count(text):
    assert missing_ids(with_cases("a", case("TC-1")), {"t": text}) == ["TC-1"]


def test_ids_that_begin_alike_are_told_apart():
    t = with_cases("a", case("TC-1"), case("TC-1-2"), case("SignIn-3"))
    assert missing_ids(t, {"t": "test_tc_1_2_x"}) == ["TC-1", "SignIn-3"]
    assert missing_ids(t, {"t": "test_tc_1_2_x test_tc_1", "u": "sign_in_3"}) == []
    assert missing_ids(task("a"), {}) == []


# Checking a plan


def test_a_plan_is_told_everything_at_once():
    a, b = task("a"), task("b", "a", "z")
    a.criteria, a.acceptance, b.files = [" "], ["test_base.py", "x.py"], ["/etc/x", ""]
    with pytest.raises(PlanError) as error:
        check_plan([a, b], ["test_*.py"], ["test_base.py"])
    message = str(error.value)
    for part in (
        "a has an empty interface, but is needed by b",
        "a has no criteria",
        "a: 'test_base.py' already exists",
        "a: no test command matches 'x.py'",
        "b depends on unknown tasks: ['z']",
        "b: '/etc/x' is not a path",
        "b: '.' is not a path",
    ):
        assert part in message
    assert len(message.splitlines()) == 7


def test_paths_are_written_as_git_writes_them():
    a = task("a")
    a.files, a.acceptance = ["./a.py", "src//b.py", "a.py"], ["./test_a.py"]
    check_plan([a], ["test_*.py"])
    assert (a.files, a.acceptance) == (["a.py", "src/b.py"], ["test_a.py"])
    a.acceptance = ["./test_a.py"]
    with pytest.raises(PlanError, match="already exists"):
        check_plan([a], ["test_*.py"], ["test_a.py"])


def test_a_browser_case_needs_an_app():
    seen = case("TC-01", how="browser")
    t = with_cases("a", seen, E)
    check_plan([t], ["test_*.py"], cases=[seen, E], app_url="http://localhost:3000")
    with pytest.raises(PlanError, match=r"TC-01: there is no app .* `\[app\]` in harness.toml"):
        check_plan([t], ["test_*.py"], cases=[seen, E], app_url="")


# The planner


def item(ident, *after, **more):
    return {
        "id": ident, "title": ident, "description": "d", "depends_on": list(after),
        "files": [f"{ident}.py"], "interface": "f()", "acceptance": [f"test_{ident}.py"],
        "criteria": ["works"], "must_not": [], **more,
    }  # fmt: skip


def answer(*items):
    return lambda _work: {"goal": "g", "differences": [], "tasks": list(items)}


NEW = {"id": "TC-A1", "feature": "f", "steps": "s", "expected": "e", "kind": "error", "how": "unit"}


def test_the_designs_words_win_over_the_planners(make):
    engine, agent = make()
    engine.run.state.cases = parse_cases(DESIGN)
    reworded = {**NEW, "id": "tc_02", "expected": "anything goes", "kind": "normal"}
    agent.then("planner", answer(item("a", cases=["TC-01", reworded]),
                                 item("b", cases=["TC-01", "TC-01", NEW])))  # fmt: skip
    plan(engine)
    a, b = Run.load(engine.run.dir).state.tasks
    assert a.cases == parse_cases(DESIGN)
    assert b.cases == [a.cases[0], Case(**NEW, source="planner")]
    assert "`cases` spreads the design's test cases" in agent.prompts[0][1]


def test_a_refused_plan_goes_back_with_its_problems(make):
    engine, agent = make()
    engine.run.state.cases = parse_cases(DESIGN)
    agent.then("planner", answer(item("a", cases=["TC-01", NEW]), item("b", cases=[NEW, "TC-77"])))
    agent.then("planner", answer(item("a", cases=["TC-01", "TC-02"])))
    plan(engine)
    prompt = agent.prompts[1][1]
    assert "<previous_plan>" in prompt and '"test_b.py"' in prompt
    for part in ("'TC-77'", "b has no normal case", "TC-A1 is used 2 times", "design: TC-02"):
        assert part in prompt
    assert len(engine.run.state.tasks) == 1


def crowd(shared, *ids, after=()):
    return [item(i, *after, files=[f"{i}.py", *shared]) for i in ids]


def test_a_file_that_keeps_most_tasks_apart_goes_back_once(make):
    engine, agent = make(config=CONFIG + "[limits]\nworkers = 3\n")
    page = ["docs/STATUS.md"]
    agent.then("planner", answer(*crowd(page, "a", "b", "c"), item("d")))
    agent.then("planner", answer(*crowd(page, "a", "b", "c"), item("d")))
    plan(engine)
    assert "'docs/STATUS.md' is in `files` of 3 of the 4 tasks" in agent.prompts[1][1]
    assert len(agent.prompts) == 2  # it only costs time, so a second such plan is taken
    assert len(engine.run.state.tasks) == 4


@pytest.mark.parametrize(
    "tasks",
    [
        [*crowd(["x"], "a", "b"), item("c"), item("d")],  # no more than half
        [item("a", files=["x"]), item("b", "a", files=["x"]), item("c", "b", files=["x"])],
        crowd(["x"], "a", "b"),  # too few to matter
    ],
)
def test_a_file_shared_by_few_tasks_or_by_a_chain_is_fine(tasks):
    assert not crowded([Task(**t) for t in tasks])


def test_a_plan_may_not_take_over_an_existing_test(make):
    engine, agent = make()
    agent.then("planner", answer(item("a", acceptance=["./test_base.py"])))
    agent.then("planner", answer(item("a", acceptance=["./test_a.py"])))
    plan(engine)
    assert "'test_base.py' already exists" in agent.prompts[1][1]
    assert engine.run.state.tasks[0].acceptance == ["test_a.py"]


def test_a_design_with_browser_cases_and_no_app_costs_nothing(make):
    engine, agent = make()
    engine.run.state.cases = parse_cases(DESIGN.replace("| unit |", "| browser |"))
    with pytest.raises(Paused, match=r"TC-01: there is no app"):
        plan(engine)
    assert agent.prompts == []


def schema_of(engine, agent):
    """Plan once and return the schema that one task had to follow."""
    seen = []
    ask = agent.ask

    def spy(role, prompt, schema, log, *, writable):
        seen.append(schema)
        return ask(role, prompt, schema, log, writable=writable)

    agent.ask = spy
    plan(engine)
    return seen[0]["properties"]["tasks"]["items"]["properties"]


def test_the_planner_can_only_add_browser_cases_when_there_is_an_app(make):
    engine, agent = make(config=APP)
    engine.run.state.cases = parse_cases(DESIGN)
    agent.then("planner", answer(item("a", cases=["TC-01", "TC-02"])))
    new = schema_of(engine, agent)["cases"]["items"]["anyOf"][1]["properties"]
    assert new["how"]["enum"] == ["unit", "api", "browser"]


def test_a_run_without_cases_is_planned_as_before(make):
    engine, agent = make()
    agent.then("planner", answer(item("a")))
    assert "cases" not in schema_of(engine, agent)
    assert engine.run.state.tasks[0].cases == []
    prompt = agent.prompts[0][1]
    assert "`cases`" not in prompt and "{cases}" not in prompt
    assert "Tests run in a container with no network" in prompt


# What a person approves


def test_the_plan_shows_everything_a_person_approves(make):
    engine, _ = make()
    a, b, c, d = task("a"), task("b", "a"), task("c", "a"), task("d", "b", "c")
    a.interface, a.must_not = "def f(x: List<T>) -> int\n```\nexample\n```", ["use a database"]
    piped = Case("TC-A1", "F", "a | b", "two\nlines", "error", "api", "planner")
    a.cases, b.cases = [N, E], [N, piped]
    engine.run.state.goal = "The goal."
    engine.run.state.tasks = [a, b, c, d]
    text = plan_text(engine.run, ["no database yet"])
    top, tasks = text.split("## Tasks, in order")
    assert "- Tasks: 4, of which at most 2 can run at the same time" in top
    assert (
        "Test cases: 3, by kind 1 normal, 1 edge, 1 error; by how 2 unit, 1 api, 0 browser" in top
    )
    assert "- Added by planner: TC-A1" in top and "- TC-01 is shared by a, b" in top
    assert "no database yet" in top
    assert "Files: `a.py`" in tasks and "Acceptance tests: `test_a.py`" in tasks
    assert "````\ndef f(x: List<T>) -> int" in tasks and "- use a database" in tasks
    assert r"| TC-A1 | F | a \| b | two lines | error | api | added by planner |" in tasks
    assert "| TC-01 | f | s | e | normal | unit | design |" in tasks


def test_an_old_run_is_shown_without_cases(make):
    engine, _ = make(task("a"), task("b"))
    text = plan_text(engine.run, [])
    assert "at most 2 can run" in text and "Test cases" not in text


# How large a task may be


def test_small_tasks_carry_everything_and_the_design_stays_with_the_planner(make):
    engine, agent = make()
    agent.then("planner", answer(item("a")))
    plan(engine)
    prompt = agent.prompts[0][1]
    assert "usually 1 to 5 files" in prompt and "another session writes its acceptance" in prompt
    assert not re.search(r"\{(session|size|tests|lines)\}", prompt)
    built = task_packet("build", engine.cfg, engine.run, engine.repo, engine.run.state.tasks[0])
    assert "<design>" not in built


def test_a_large_task_is_an_area_of_the_design_which_its_builder_reads(make):
    config = CONFIG + '[limits]\ntask_lines = 2500\n[roles.tester]\nprovider = "none"\n'
    engine, agent = make(config=config)
    agent.then("planner", answer(item("a")))
    plan(engine)
    prompt = agent.prompts[0][1]
    assert "2,500 lines" in prompt and "make one task" in prompt
    assert "usually 1 to 5 files" not in prompt and "Put everything it needs" not in prompt
    assert "also writes its acceptance tests" in prompt and "another session" not in prompt
    assert not re.search(r"\{(session|size|tests|lines)\}", prompt)
    built = task_packet("build", engine.cfg, engine.run, engine.repo, engine.run.state.tasks[0])
    assert "<design>\nBuild a thing.\n</design>" in built


def test_a_negative_size_is_refused():
    with pytest.raises(ConfigError, match="task_lines"):
        parse("[limits]\ntask_lines = -1\n")
