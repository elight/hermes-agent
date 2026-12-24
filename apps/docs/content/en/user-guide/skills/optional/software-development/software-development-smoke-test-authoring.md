---
title: "Smoke Test Authoring — Write user-facing smoke tests from spec and test plan only"
sidebar_label: "Smoke Test Authoring"
description: "Write user-facing smoke tests from spec and test plan only"
---

<!-- This page is auto-generated from the skill's SKILL.md by apps/docs/scripts/generate-skill-docs.py. Edit the source SKILL.md, not this page. -->

# Smoke Test Authoring

Write user-facing smoke tests from spec and test plan only.

## Skill metadata

| | |
|---|---|
| Source | Optional — install with `hermes skills install official/software-development/smoke-test-authoring` |
| Path | `optional-skills/software-development/smoke-test-authoring` |
| Version | `1.0.0` |
| Author | Hermes pipeline team (elight fork) |
| License | MIT |
| Platforms | linux, macos |
| Tags | `smoke-tests`, `playwright`, `qa`, `staging`, `web-ui`, `pytest` |
| Related skills | [`test-driven-development`](../../bundled/software-development/software-development-test-driven-development.md), [`dogfood`](../../bundled/software-development/software-development-dogfood.md) |

## Reference: full SKILL.md

:::info
The following is the complete skill definition that Hermes loads when this skill is triggered. This is what the agent sees as instructions when the skill is active.
:::

# Smoke test authoring

Write browser smoke tests the way a user experiences the app: by what is on the
screen, not by what is in the code. This skill is for SMOKE cards. On a smoke
card you receive the spec, the PM's numbered test plan, and the staging URL. You
do not receive the feature card, the diff, the PR, or any code, and you must not
ask for them. That is the point: a smoke test that was written with the code in
hand proves the developer's intent, not the user's outcome.

## The one rule

Find and operate every element the way a person would — by its role, its label,
or its visible text. If a user cannot see a name for it, it does not exist for
you.

## Inputs (a hard allow-list)

1. **The spec.** Requirements are numbered `R-<n>:` in a `## Requirements`
   section.
2. **The PM's test plan.** Items are numbered `TP-<n> (covers R-<m>): ...` in a
   `## Test plan` section. The fork keeps a checker for that grammar
   (`scripts/check_spec_test_plan.py`); run it on the plan when it exists.
3. **The staging URL** of the running app, and the test credentials from the
   test profile's env file (never pasted into a card, chat, or commit).

Nothing else. No diff. No PR. No component source. No HTML dump. No "let me
just check which class the button uses". If a plan item is ambiguous, comment on
the plan card and ask the PM to name the button — do not go read the code for
it.

## Finding elements like a user

Playwright's user-facing locators, Python API:

```python
page.get_by_role("button", name="Send")          # what it is and its accessible name
page.get_by_label("Message")                     # the label printed next to the field
page.get_by_text("Start a new chat session")     # words a person reads on screen
```

Never select by what only the code knows. Banned without exception:

- CSS selector strings (anything matching on `#id`, `.class`, tag trees) and
  the Playwright APIs that take them.
- XPath expressions in any form, including engine prefixes.
- Reading or dumping the page's HTML/source to pick a handle, at authoring
  time or at run time.
- Coordinates and pixel offsets. Users click named things, not (431, 212).

Waiting is structural: wait for the accessible element to appear
(`expect(locator).to_be_visible()`), not for a fixed sleep. Assertions are on
visible state: text, enabled/disabled, row counts, role presence.

## One test per plan item, named for it

Every `TP-<n>` gets at least one test. The test's docstring names the plan item
it covers, so a report line can say which plan item a red test is about:

```python
def test_tp3_composer_keeps_send_button(page):
    """TP-3 (covers R-2): the chat composer keeps a visible Send control."""
    page.goto(STAGING_URL)
    sign_in(page)                                # credentials from env, not the repo
    page.get_by_role("link", name="Chat").click()
    page.get_by_role("button", name="Start a new chat session").click()
    page.get_by_label("Message").fill("smoke tp3: no-op")
    expect(page.get_by_role("button", name="Send")).to_be_visible()
```

A coverage lint belongs in the same pull request as the tests: collect the test
docstrings, diff the TP ids against the plan file, and fail on any uncovered
item. A test may cover several items; an item with no test is a red CI.

## No model in the runner

The runner is scripted and deterministic: fixed inputs, fixed expected values,
assertions in code. A model is allowed while you author tests (to draft them
from the plan); a model is never allowed inside the loop that decides pass or
fail. A checker that asks an LLM "does this page look right?" cannot answer
twice the same way, which makes it a demo, not a gate. Where a plan item is only
half scriptable (does this reply make sense?), the scripted half still runs and
the subjective half stays on the human plan — do not fake it with a model call.

## Failures are verdicts, not retry fuel

Two kinds of red, and only two:

- **Test bug.** The test misclicked, raced, lost credentials, or relied on an
  unverified locator behaviour. A locator's engine behaviour is testable on a
  throwaway page in one minute — probe it before blaming the app. Fix the
  test, rerun, say so in the report.
- **Feature defect.** The element a user should be able to find by its
  user-facing name is not there. The report line is exactly:

  ```text
  feature defect: TP-<n> has no findable <thing> on <where>
  ```

  and the feature card goes back to its owner. Not the test.

The forbidden reflex: element not found by its name → open the page's HTML,
grab a class name, make it green. That turns the smoke suite into a mirror of
the implementation and destroys the only independent check the program has. If
the button exists but its accessible name is wrong, that IS the defect the plan
is there to catch — report it and let review decide, never fix it by selector.

## Tests land before the feature does

The tests for a feature are authored from the spec while the feature is still in
development, merged before the feature reaches staging, and run against staging
knowing they are red. They fail until the feature ships, then go green —
feature-level TDD. A suite where tests are written after staging "works" is
describing what got built, which is circular.

## Where the tests live, and who reads them

- Tests live in the suite of the project under test: for `elight/hermes-agent`
  that is `tests/smoke/` in that repo; other apps keep a per-project suite repo.
  One suite per app, versioned with the app.
- Each app's staging slots are fixed by the program. For `elight/hermes-agent`
  there are two dedicated VMs, fully separate from production: `staging-main`
  runs `main` and `hotfix/*`, `staging-nmm` runs `nmm`. A green run on one
  track never counts for the other. The merge tooling (`hermes update`,
  merging `nmm` into `main`) merges only when the suite passed on that exact
  commit SHA.
- Every run reports to Direwolf, the smoke-results app, keyed by project,
  track, and SHA: per-test results, one ordered event log per test, a
  screenshot for every failure, and the Playwright report. A run that has not
  landed in Direwolf as a complete run folder does not count and does not
  unblock anything.
- The suite never dispatches, writes cards, or comments. It reports; people and
  the merge rules read the report.
- The suite runner needs no model: the app under test points at a fake model
  endpoint returning scripted replies, and real-model judgement stays the PM's
  hand-test. The suite's own README is
  authoritative on flags, ports, and result-file paths — this skill teaches how
  to write a test, the suite defines how a run is recorded.

## Worked shape (authoring pass)

1. Read spec + plan. Run the spec/plan checker. Ambiguous item name? Ask the
   PM before coding.
2. List TP items → one test function each, docstring `TP-<n> (covers R-<m>)`.
3. Sign in like a user: fill the fields the sign-in page labels, click the
   button the page names.
4. Add the coverage lint in the same pull request.
5. Push, open the PR, and paste the run output (green or honestly red) into the
   PR. Red against a missing feature is a correct, shippable test.

## Checklist before requesting review

- [ ] Inputs were spec + plan + staging URL only; no code was opened.
- [ ] Every element found by role, label, or visible text.
- [ ] Every `TP-<n>` covered; docstrings name their items; coverage lint runs in CI.
- [ ] No model call inside the runner.
- [ ] Unfindable elements produce `feature defect: ...` report lines, not new selectors.
- [ ] Results reported to Direwolf: event log per test, screenshot on failure, SHA recorded.
