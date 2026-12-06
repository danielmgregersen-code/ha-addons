"""Offline tests for interval execution measurement.

Run with:  PYTHONPATH=app python3 -m unittest discover -s tests -v

Imports `memory` only (stdlib), so these run where openai and requests are absent.

The property that matters most here is the refusal to accuse: when lap pressing
goes wrong, the result must be "unclear" with no rep count, not a confident
"you missed two reps".
"""
import os
import tempfile
import unittest

from memory import (
    EXEC_VERSION,
    MemoryStore,
    _duration_seconds,
    _exec_tag,
    _power_target,
    compare_execution,
    execution_sentence,
    parse_planned_workout,
    plan_text,
)

PLAN_TEXT = """Warmup
- 10m 50-65%
- 3m 75-85%
- Press lap 1m 50-60%

Main set 3x
- Sweetspot 15m 88-92%
- Recovery 5m 50-60%
- Recovery Press lap 1m 50-60%

Cooldown
- Cooldown Press lap 10m 50-65%"""


def plan():
    return parse_planned_workout(PLAN_TEXT)


def iv(duration, power, pct=None, group_id=1, type_="WORK", index=None):
    return {"type": type_, "duration_seconds": duration, "avg_power": power,
            "intensity_pct": pct, "group_id": group_id, "start_index": index}


def payload(intervals, count=None):
    groups = [{"group_id": 1, "count": count}] if count else []
    return {"activity_id": "i1", "interval_count": len(intervals),
            "intervals": intervals, "groups": groups}


class TestDurationParsing(unittest.TestCase):
    def test_every_documented_form(self):
        cases = {"Sweetspot 15m 88-92%": 900, "1m30 110%": 90, "1h30m 70%": 5400,
                 "10:00 80%": 600, "45sec 130%": 45, "10min 75%": 600, "30s 120%": 30}
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(_duration_seconds(text)[0], expected)

    def test_cadence_is_not_a_duration(self):
        """"90 rpm" read as 90 minutes would make every rep look cut short."""
        self.assertIsNone(_duration_seconds("90 rpm")[0])

    def test_ambiguous_forms_are_refused(self):
        for text in ("20-30m 70%", "2x20 90%"):
            with self.subTest(text=text):
                self.assertIsNone(_duration_seconds(text)[0])


class TestTargetParsing(unittest.TestCase):
    def test_power_bands(self):
        self.assertEqual(_power_target("88-92%")["low"], 88)
        self.assertEqual(_power_target("76-80% FTP")["high"], 80)
        self.assertEqual(_power_target("100-140w")["unit"], "w")
        self.assertTrue(_power_target("Ramp 60-80%")["ramp"])

    def test_heart_rate_and_cadence_are_not_power(self):
        """A 60% HR step read as 60% FTP becomes a missed sweetspot rep."""
        for text in ("60% HR", "100% LTHR", "90 rpm", "3m 120% HR 95rpm"):
            with self.subTest(text=text):
                self.assertIsNone(_power_target(text))


class TestWorkoutParser(unittest.TestCase):
    def test_the_documented_example(self):
        parsed = plan()
        self.assertEqual(parsed["reps_planned"], 3)
        self.assertEqual(len(parsed["sets"]), 1)
        self.assertEqual(parsed["sets"][0]["work_seconds"], 900)
        self.assertEqual(parsed["sets"][0]["band"], {"unit": "pct", "low": 88,
                                                     "high": 92, "ramp": False})

    def test_warmup_cooldown_recovery_and_press_lap_are_excluded(self):
        self.assertEqual(plan()["sets"][0]["reps"], 3)
        self.assertEqual(plan()["sets"][0]["steps"], 1)

    def test_two_sets(self):
        parsed = parse_planned_workout(
            "Set 1 4x\n- VO2max 3m 118-122%\n- Recovery 3m 50-60%\n\n"
            "Set 2 2x\n- Threshold 8m 98-102%\n- Recovery 4m 50-60%")
        self.assertEqual(parsed["reps_planned"], 6)
        self.assertEqual(len(parsed["sets"]), 2)

    def test_refuses_what_it_does_not_understand(self):
        """A guess here becomes "you missed two reps" months later."""
        for bad in (None, "", "   ", 42, "Easy spin for an hour, keep it chill",
                    "Main set 2x20\n- 90%", "- Ride steady\n- Coffee\n- Home\n- 10m 80%"):
            with self.subTest(bad=repr(bad)[:30]):
                self.assertIsNone(parse_planned_workout(bad))

    def test_endurance_plan_is_recognised_but_has_no_reps(self):
        """Distinct from None: the format was understood, there is just nothing
        rep-shaped to judge."""
        parsed = parse_planned_workout("Endurance\n- 90m 60-70%")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["sets"], [])
        self.assertEqual(parsed["reps_planned"], 0)

    def test_over_unders_are_marked_ambiguous(self):
        parsed = parse_planned_workout(
            "Main set 3x\n- Over 2m 105%\n- Under 3m 88%\n- Recovery 5m 50%")
        self.assertTrue(parsed["sets"][0]["ambiguous"])


class TestComparison(unittest.TestCase):
    def test_clean_session(self):
        got = compare_execution(plan(), payload(
            [iv(900, 225, 90), iv(898, 223, 89), iv(901, 221, 88)], count=3))
        self.assertEqual(got["basis"], "plan")
        self.assertEqual(got["match"], "group")
        self.assertEqual((got["reps_done"], got["reps_planned"]), (3, 3))
        self.assertEqual(got["target_hit"], 3)
        self.assertEqual(got["short_reps"], 0)

    def test_a_genuine_shortfall_is_reported(self):
        got = compare_execution(plan(), payload([iv(900, 225, 90), iv(900, 223, 89)]))
        self.assertEqual((got["reps_done"], got["reps_planned"]), (2, 3))

    def test_merged_reps_make_no_accusation(self):
        """Same work, fewer pieces: a lap pressed late, not a missed rep."""
        got = compare_execution(plan(), payload([iv(1800, 224, 89), iv(900, 222, 88)]))
        self.assertEqual(got["basis"], "unclear")
        self.assertEqual(got["reason"], "split_or_merged")
        self.assertNotIn("reps_done", got)

    def test_split_reps_make_no_accusation(self):
        got = compare_execution(plan(), payload(
            [iv(450, 225, 90), iv(450, 224, 90), iv(900, 223, 89), iv(900, 221, 88)]))
        self.assertEqual(got["basis"], "unclear")
        self.assertNotIn("reps_done", got)

    def test_a_warmup_surge_is_not_a_rep(self):
        got = compare_execution(plan(), payload(
            [iv(40, 340, 135), iv(900, 225, 90), iv(898, 223, 89), iv(900, 221, 88)]))
        self.assertEqual(got["reps_done"], 3)

    def test_fade_and_under_target(self):
        faded = compare_execution(plan(), payload(
            [iv(900, 240, 96), iv(900, 225, 90), iv(900, 209, 84)], count=3))
        self.assertLess(faded["fade_pct"], -10)
        low = compare_execution(plan(), payload(
            [iv(900, 200, 80), iv(900, 198, 79), iv(900, 196, 78)], count=3))
        self.assertEqual(low["target_hit"], 0)
        self.assertLess(low["target_rel"], 95)   # direction survives, not just the miss

    def test_a_cut_short_rep(self):
        got = compare_execution(plan(), payload(
            [iv(900, 225, 90), iv(900, 223, 89), iv(600, 221, 88)], count=3))
        self.assertEqual(got["short_reps"], 1)

    def test_stale_ftp_does_not_fail_an_old_session(self):
        """intensity_pct carries the FTP in force at the time; today's FTP would
        score these 0/3 instead of 3/3."""
        got = compare_execution(plan(), payload(
            [iv(900, 205, 90), iv(900, 204, 89), iv(900, 203, 88)], count=3), ftp=250)
        self.assertEqual(got["target_hit"], 3)

    def test_no_plan_yields_actual_side_only(self):
        got = compare_execution(None, payload([iv(600, 250), iv(620, 248)]))
        self.assertEqual(got["basis"], "actual_only")
        self.assertNotIn("reps_planned", got)

    def test_empty_payload(self):
        got = compare_execution(plan(), {"activity_id": "i1", "interval_count": 0,
                                         "message": "No interval data found."})
        self.assertEqual(got["basis"], "none")

    def test_erg_is_flagged(self):
        got = compare_execution(plan(), payload([iv(900, 225, 90)] * 3, count=3), trainer=True)
        self.assertTrue(got["erg"])


class TestRendering(unittest.TestCase):
    def test_only_an_established_record_is_tagged(self):
        self.assertIn("ex 3/3", _exec_tag({"basis": "plan", "reps_done": 3, "reps_planned": 3}))
        for record in ({"basis": "unclear"}, {"basis": "actual_only"}, {"basis": "none"}, None):
            self.assertEqual(_exec_tag(record), "")

    def test_the_sentence_refuses_to_guess(self):
        unclear = execution_sentence({"basis": "unclear", "reason": "split_or_merged"})
        self.assertIn("not established", unclear)
        self.assertEqual(execution_sentence({"basis": "actual_only"}), "")
        self.assertEqual(execution_sentence(None), "")

    def test_the_sentence_states_the_numbers(self):
        text = execution_sentence({"basis": "plan", "reps_done": 2, "reps_planned": 3,
                                   "target_hit": 1, "target_rel": 94, "fade_pct": -6.1})
        self.assertIn("2 of 3 reps", text)
        self.assertIn("1 on target", text)

    def test_trainer_sessions_say_target_hits_are_the_trainers_doing(self):
        text = execution_sentence({"basis": "plan", "reps_done": 3, "reps_planned": 3,
                                   "erg": True})
        self.assertIn("trainer", text)


class TestStore(unittest.TestCase):
    def store(self):
        return MemoryStore(os.path.join(tempfile.mkdtemp(), "m.json"))

    def _activity(self, **kw):
        base = {"id": "i1", "date": "2026-11-10", "type": "Ride",
                "duration_seconds": 5400, "tss": 98,
                "start_date_local": "2026-11-10T16:00:00"}
        base.update(kw)
        return base

    def test_execution_survives_a_numeric_upsert(self):
        """The 120-second loop must not wipe a measurement."""
        s = self.store()
        s.upsert_session(self._activity())
        s.set_execution("i1", {"basis": "plan", "reps_done": 3, "reps_planned": 3})
        for _ in range(5):
            s.upsert_session(self._activity())
        self.assertEqual(s.execution_for("i1")["reps_done"], 3)

    def test_identical_measurements_write_once(self):
        s = self.store()
        record = {"basis": "plan", "reps_done": 3, "reps_planned": 3}
        self.assertTrue(s.set_execution("i1", record))
        self.assertFalse(s.set_execution("i1", dict(record)))

    def test_the_fetch_guard(self):
        s = self.store()
        s.upsert_session(self._activity())
        self.assertTrue(s.needs_execution("i1", tss=98))
        s.set_execution("i1", {"v": EXEC_VERSION, "basis": "plan", "tss": 98})
        self.assertFalse(s.needs_execution("i1", tss=98))
        self.assertTrue(s.needs_execution("i1", tss=140))   # re-upload self-heals

    def test_a_record_from_an_older_schema_is_remeasured(self):
        """The raw interval payload is not kept, so a richer record can only be
        rebuilt by fetching again — the drip picks these up by version."""
        s = self.store()
        s.upsert_session(self._activity())
        s.set_execution("i1", {"v": EXEC_VERSION - 1, "basis": "plan", "tss": 98})
        self.assertTrue(s.needs_execution("i1", tss=98))
        s.set_execution("i1", {"v": EXEC_VERSION, "basis": "plan", "tss": 98})
        self.assertFalse(s.needs_execution("i1", tss=98))

    def test_failures_stop_retrying(self):
        s = self.store()
        for _ in range(3):
            s.mark_execution_attempt("i1")
        self.assertFalse(s.needs_execution("i1"))
        self.assertEqual(s.execution_for("i1")["basis"], "none")

    def test_plans_are_recorded_and_retrievable(self):
        s = self.store()
        s.record_plans([{"id": 77, "date": "2026-11-10", "category": "WORKOUT",
                         "description": PLAN_TEXT}])
        self.assertEqual(s.plan_for_event(77)["reps_planned"], 3)
        self.assertEqual(s.plan_for_event("77")["reps_planned"], 3)
        self.assertIsNone(s.plan_for_event(None))

    def test_the_queue_skips_group_rides_and_done_sessions(self):
        s = self.store()
        s.upsert_session(self._activity(id="i1"))
        s.upsert_session(self._activity(id="i2", group_ride=True))
        s.upsert_session(self._activity(id="i3"))
        s.set_execution("i3", {"v": EXEC_VERSION, "basis": "plan"})
        self.assertEqual(set(s.sessions_needing_execution(10)), {"i1"})

    def test_the_queue_re_measures_an_older_schema(self):
        """The drip is where the back catalogue lives. Its own narrower test meant a
        version bump never reached anything outside the ride loop's fortnight."""
        s = self.store()
        s.upsert_session(self._activity(id="i1"))
        s.set_execution("i1", {"v": 1, "basis": "plan", "reps_done": 3})
        self.assertEqual(s.sessions_needing_execution(10), ["i1"])

    def test_the_queue_revisits_a_session_whose_plan_has_since_arrived(self):
        s = self.store()
        s.upsert_session(self._activity(id="i1", paired_event_id=77))
        s.set_execution("i1", {"v": EXEC_VERSION, "basis": "actual_only",
                               "reason": "no_plan", "tss": 98})
        self.assertEqual(s.sessions_needing_execution(10), [])
        s.record_plans([{"id": 77, "date": "2026-11-10", "category": "WORKOUT",
                         "description": PLAN_TEXT}])
        self.assertEqual(s.sessions_needing_execution(10), ["i1"])

    def test_plan_status_separates_the_three_failures(self):
        s = self.store()
        self.assertEqual(s.plan_status(None), "no_pairing")
        self.assertEqual(s.plan_status(77), "plan_not_recorded")
        s.record_plans([{"id": 77, "date": "2026-11-10", "category": "WORKOUT",
                         "description": "Just ride steady for 90 minutes."}])
        self.assertEqual(s.plan_status(77), "plan_unparsed")
        s.record_plans([{"id": 78, "date": "2026-11-10", "category": "WORKOUT",
                         "description": PLAN_TEXT}])
        self.assertEqual(s.plan_status(78), "ok")

    def test_a_migration_runs_once(self):
        s = self.store()
        self.assertTrue(s.needs_migration("plans_180d"))
        s.mark_migration("plans_180d")
        self.assertFalse(s.needs_migration("plans_180d"))
        self.assertTrue(s.needs_migration("wellness_180d"))


if __name__ == "__main__":
    unittest.main()


class TestPlannedStructureAndReps(unittest.TestCase):
    """What the review was missing: what was prescribed, and how many landed."""

    def test_plan_text_one_set(self):
        self.assertEqual(plan_text(plan()), "3x15m@88-92%")

    def test_plan_text_two_sets(self):
        two = parse_planned_workout(
            "Set 1 4x\n- VO2max 3m 118-122%\n- Recovery 3m 50-60%\n\n"
            "Set 2 2x\n- Threshold 8m 98-102%\n- Recovery 4m 50-60%")
        self.assertEqual(plan_text(two), "4x3m@118-122% + 2x8m@98-102%")

    def test_plan_text_handles_watt_targets_and_no_plan(self):
        watts = parse_planned_workout("Main set 2x\n- Effort 10m 250-280w\n- Recovery 5m 50-60%")
        self.assertEqual(plan_text(watts), "2x10m@250-280w")
        self.assertEqual(plan_text(None), "")

    def test_the_record_carries_the_plan_and_each_rep(self):
        got = compare_execution(plan(), payload(
            [iv(900, 228, 91), iv(900, 222, 89), iv(900, 209, 84)], count=3))
        self.assertEqual(got["plan_text"], "3x15m@88-92%")
        self.assertEqual(got["reps"], [228, 222, 209])
        self.assertEqual(got["rep_unit"], "W")
        self.assertEqual(got["v"], EXEC_VERSION)

    def test_the_tag_answers_both_questions(self):
        got = compare_execution(plan(), payload(
            [iv(900, 228, 91), iv(900, 222, 89), iv(900, 209, 84)], count=3))
        tag = _exec_tag(got)
        self.assertIn("3x15m@88-92%", tag)      # what was planned
        self.assertIn("2✓", tag)                # how many landed
        self.assertIn("228/222/209W", tag)      # what each rep held

    def test_a_long_set_is_summarised_not_dumped(self):
        """A 10x1min session would otherwise crowd a week of others out of the block."""
        got = compare_execution(
            parse_planned_workout("Main set 10x\n- VO2 1m 118-122%\n- Recovery 1m 50-60%"),
            payload([iv(60, 300 - i, 120 - i) for i in range(10)], count=10))
        tag = _exec_tag(got)
        self.assertIn("+4 more", tag)
        self.assertLess(len(tag), 90)

    def test_a_session_without_power_falls_back_to_percentages(self):
        got = compare_execution(plan(), payload(
            [iv(900, None, 91), iv(900, None, 89), iv(900, None, 88)], count=3))
        self.assertEqual(got.get("rep_unit"), "%")
        self.assertNotIn("None", _exec_tag(got))

    def test_no_power_and_no_percentage_renders_no_rep_fragment(self):
        got = compare_execution(plan(), payload(
            [iv(900, None, None), iv(900, None, None), iv(900, None, None)], count=3))
        self.assertNotIn("reps", got)
        self.assertNotIn("None", _exec_tag(got))

    def test_the_auto_review_note_leads_with_what_was_prescribed(self):
        got = compare_execution(plan(), payload(
            [iv(900, 228, 91), iv(900, 222, 89)], count=2))
        self.assertIn("prescribed 3x15m@88-92%", execution_sentence(got))


OVER_UNDER_TEXT = """Warmup
- 10m 50-65%
- Press lap 1m 50-60%

Main set 3x
- Over 2m 100-105%
- Under 3m 88-92%
- Recovery Press lap 3m 50-60%

Cooldown
- Cooldown Press lap 10m 50-65%"""


class TestProseDoesNotRefuseTheWorkout(unittest.TestCase):
    """The planning prompt mandates a fueling line as the first item of every
    description. Any non-step line containing "N x" used to refuse the whole
    workout, so sessions the add-on itself had planned were never measured."""

    def test_a_fueling_note_naming_the_structure_still_parses(self):
        got = parse_planned_workout(
            "Fueling: 90 g/hr across the 3 x 15 min efforts, liquids only.\n" + PLAN_TEXT)
        self.assertEqual(plan_text(got), "3x15m@88-92%")

    def test_a_title_line_naming_the_structure_still_parses(self):
        got = parse_planned_workout("Base Sweet Spot - 3 x 15m\n" + PLAN_TEXT)
        self.assertEqual(plan_text(got), "3x15m@88-92%")

    def test_a_trailing_note_still_parses(self):
        got = parse_planned_workout(PLAN_TEXT + "\nTotal 3 x 15 min at sweet spot.")
        self.assertEqual(plan_text(got), "3x15m@88-92%")

    def test_prose_between_a_repeat_header_and_its_steps_keeps_the_rep_count(self):
        """The reset to one rep must not fire on a line that is not the header."""
        got = parse_planned_workout(
            PLAN_TEXT.replace("Main set 3x", "Main set 3x\nHold 90 rpm throughout."))
        self.assertEqual(got["reps_planned"], 3)

    def test_an_ambiguous_repeat_header_is_still_refused(self):
        """Where the count genuinely is ambiguous, silence beats a guess."""
        for header in ("Main set 2x20", "Main set 1 - 3x15m"):
            with self.subTest(header=header):
                self.assertIsNone(
                    parse_planned_workout(PLAN_TEXT.replace("Main set 3x", header)))


class TestAmbiguousSetsReportWhatIsEstablished(unittest.TestCase):
    """Over-unders: the rep count and the fade across reps are established, the band
    per rep is not. Rendering nothing left the hardest sessions blank."""

    def _measured(self):
        plan = parse_planned_workout(OVER_UNDER_TEXT)
        efforts = []
        for over, under in ((305, 255), (300, 250), (292, 244)):
            efforts.append(iv(120, over, 102))
            efforts.append(iv(180, under, 90))
        return plan, compare_execution(plan, payload(efforts))

    def test_reps_are_counted_but_the_band_is_not_judged(self):
        _, got = self._measured()
        self.assertEqual(got["basis"], "unclear")
        self.assertEqual(got["reason"], "ambiguous_set")
        self.assertEqual((got["reps_done"], got["reps_planned"]), (3, 3))
        self.assertNotIn("target_hit", got)

    def test_the_prescribed_structure_renders_without_a_band(self):
        _, got = self._measured()
        self.assertEqual(got["plan_text"], "3x5m")

    def test_fade_compares_reps_not_the_over_against_the_under(self):
        """Unweighted, an "over" against the next "under" reads as a 20% collapse
        inside every rep."""
        _, got = self._measured()
        self.assertEqual(got["reps"], [275, 270, 263])
        self.assertLess(-6, got["fade_pct"])
        self.assertLess(got["fade_pct"], 0)

    def test_the_tag_says_the_band_was_not_judged(self):
        _, got = self._measured()
        tag = _exec_tag(got, structured=True)
        self.assertIn("3x5m 3/3", tag)
        self.assertIn("275/270/263W", tag)
        self.assertIn("(over-unders: band not judged)", tag)
        self.assertNotIn("\u2713", tag)

    def test_the_auto_review_note_keeps_the_rep_count_it_measured(self):
        """The unclear branch told the model no rep count was established. For an
        over-under set that throws away a fact the comparison did establish."""
        _, got = self._measured()
        sentence = execution_sentence(got)
        self.assertIn("prescribed 3x5m", sentence)
        self.assertIn("3 of 3 reps", sentence)
        self.assertIn("NOT established", sentence)

    def test_it_stays_out_of_the_aggregates(self):
        """A rep whose band was never judged must not enter an on-target percentage."""
        _, got = self._measured()
        self.assertEqual(MemoryStore._exec_records([{"exec": got}]), [])


class TestUnmeasuredSessionsSayWhy(unittest.TestCase):
    def test_a_hard_session_with_no_plan_on_record_says_so(self):
        """Including how many efforts the device recorded: that the athlete clearly
        did intervals is a fact, and it is not the same as finding none."""
        record = {"v": EXEC_VERSION, "basis": "actual_only", "reason": "plan_not_recorded",
                  "efforts": 3, "fade_pct": 0.0, "median_pct": 90}
        self.assertEqual(_exec_tag(record, structured=True),
                         " ex 3 efforts (no plan on record)")

    def test_a_marker_never_carries_the_actual_side_averages(self):
        """A bare "fade +0%" beside a failure reads as a measurement that worked."""
        record = {"v": EXEC_VERSION, "basis": "none", "reason": "no_intervals",
                  "fade_pct": 0.0}
        self.assertEqual(_exec_tag(record, structured=True),
                         " ex not measured (no laps recorded)")

    def test_an_endurance_ride_says_nothing(self):
        """A plan with nothing rep-shaped in it has no reps to have been missed."""
        record = {"v": EXEC_VERSION, "basis": "actual_only", "reason": "unstructured"}
        self.assertEqual(_exec_tag(record, structured=True), "")

    def test_an_easy_ride_with_no_plan_is_not_a_gap(self):
        record = {"v": EXEC_VERSION, "basis": "actual_only", "reason": "no_plan"}
        self.assertEqual(_exec_tag(record, structured=False), "")

    def test_laps_that_did_not_line_up_are_reported_whatever_the_intensity(self):
        """A deload session is not "hard", and its failed measurement is still a gap:
        the record itself proves a plan was compared against it."""
        record = {"v": EXEC_VERSION, "basis": "unclear", "reason": "split_or_merged",
                  "reps_planned": 4}
        self.assertEqual(_exec_tag(record, structured=False),
                         " ex not measured (laps did not line up with the plan)")

    def test_a_never_measured_hard_session_says_not_yet(self):
        self.assertEqual(_exec_tag(None, structured=True), " ex not measured yet")
        self.assertEqual(_exec_tag(None), "")


class TestNoPlanIsDistinguishedFromUnstructured(unittest.TestCase):
    def test_a_recorded_endurance_plan_reads_as_unstructured(self):
        got = compare_execution(parse_planned_workout("Warmup\n- 90m 60-70%"),
                                payload([iv(5400, 180, 70)]))
        self.assertEqual(got["reason"], "unstructured")

    def test_no_plan_at_all_reads_as_no_plan(self):
        got = compare_execution(None, payload([iv(5400, 180, 70)]))
        self.assertEqual(got["reason"], "no_plan")



class TestThePlanIsAMinimum(unittest.TestCase):
    """Work done on top of the prescribed set is an extension, not a deviation.

    An extra effort used to enter the rep comparison purely because its duration fell
    in the window, producing "4/3" and — because short_reps zips the pool against the
    prescribed durations in order — a phantom "1 short" against a prescription it was
    never part of. The accusation even depended on where the extra effort sorted.
    """

    REPS = [iv(900, 272, 91, index=10), iv(900, 269, 90, index=20),
            iv(900, 268, 90, index=30)]

    def _measure(self, efforts):
        return compare_execution(plan(), payload(sorted(
            efforts, key=lambda i: i["start_index"])))

    def test_a_hill_inside_a_longer_ride_is_not_a_short_rep(self):
        got = self._measure(self.REPS + [iv(420, 265, 89, index=25)])
        self.assertEqual((got["reps_done"], got["reps_planned"]), (3, 3))
        self.assertEqual(got["short_reps"], 0)
        self.assertEqual(got["extra_efforts"], 1)
        self.assertEqual(got["extra_min"], 7)

    def test_where_the_extra_effort_falls_makes_no_difference(self):
        """It used to: sorting third was an accusation, sorting last was not."""
        verdicts = [self._measure(self.REPS + [iv(420, 265, 89, index=i)])
                    for i in (5, 15, 25, 99)]
        for got in verdicts:
            self.assertEqual((got["reps_done"], got["short_reps"]), (3, 0))
        self.assertEqual({got["fade_pct"] for got in verdicts}, {verdicts[0]["fade_pct"]})

    def test_the_fade_is_measured_across_the_prescribed_reps_only(self):
        clean = self._measure(self.REPS)
        extended = self._measure(self.REPS + [iv(420, 200, 67, index=25)])
        self.assertEqual(extended["fade_pct"], clean["fade_pct"])
        self.assertEqual(extended["reps"], clean["reps"])

    def test_a_fourth_full_rep_reads_as_three_plus_one(self):
        """Four equal efforts against a prescription of three: the true statement is
        "all three done, and one more", not "four of three"."""
        got = self._measure(self.REPS + [iv(900, 262, 88, index=40)])
        self.assertEqual((got["reps_done"], got["reps_planned"]), (3, 3))
        self.assertEqual(got["extra_efforts"], 1)
        self.assertLessEqual(got["target_hit"], got["reps_planned"])

    def test_a_genuine_shortfall_still_reads_as_one(self):
        """The whole point of the measurement. This must not become a way to hide
        missed work."""
        got = self._measure([iv(900, 272, 91, index=10), iv(600, 265, 89, index=20)])
        self.assertEqual((got["reps_done"], got["reps_planned"]), (2, 3))
        self.assertEqual(got["short_reps"], 1)
        self.assertNotIn("extra_efforts", got)

    def test_an_effort_below_the_pool_floor_is_still_invisible(self):
        """Unchanged: too short to be mistaken for a rep, so it never enters."""
        got = self._measure(self.REPS + [iv(120, 300, 100, index=25)])
        self.assertEqual(got["reps_done"], 3)
        self.assertNotIn("extra_efforts", got)

    def test_the_tag_marks_the_extra_as_extra(self):
        got = self._measure(self.REPS + [iv(420, 265, 89, index=25)])
        tag = _exec_tag(got, structured=True)
        self.assertIn("3/3", tag)
        self.assertIn("+1 extra effort 7m", tag)
        self.assertNotIn("short", tag)
        self.assertNotIn("4/3", tag)

    def test_the_auto_review_note_credits_the_extra_work(self):
        got = self._measure(self.REPS + [iv(420, 265, 89, index=25)])
        sentence = execution_sentence(got)
        self.assertIn("3 of 3 reps", sentence)
        self.assertIn("beyond the prescribed set", sentence)
        self.assertIn("Credit it", sentence)


class TestTheCoachIsNotToldToPenaliseVolume(unittest.TestCase):
    def test_no_prompt_judges_a_session_on_planned_load(self):
        import agent
        for name in (n for n in dir(agent) if n.endswith("_PROMPT")):
            with self.subTest(prompt=name):
                text = getattr(agent, name)
                self.assertNotIn("TSS vs expected", text)
                self.assertNotIn("under/over target", text)
                self.assertNotIn("junk miles", text)

    def test_the_judging_prompts_carry_the_training_model(self):
        import agent
        for name in ("AUTO_REVIEW_SYSTEM_PROMPT", "REVIEW_SYSTEM_PROMPT",
                     "WEEKLY_RECAP_SYSTEM_PROMPT"):
            with self.subTest(prompt=name):
                self.assertIn("The plan is a minimum", getattr(agent, name))

    def test_planning_is_told_not_to_fill_the_week_with_easy_rides(self):
        import agent
        text = agent.PLANNING_SYSTEM_PROMPT
        self.assertIn("Create ONLY the structured sessions", text)
        self.assertIn("recorded as having skipped", text)

    def test_the_credit_does_not_become_an_instruction_to_do_more(self):
        """The athlete asked for extra work to count positively. That must not turn
        the coach into one that asks for more than the plan."""
        import agent
        self.assertIn("Do NOT prescribe or encourage more than the plan",
                      agent.AUTO_REVIEW_SYSTEM_PROMPT)
