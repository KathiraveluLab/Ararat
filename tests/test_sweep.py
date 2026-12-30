"""Workflow parameters, `--set` and `--sweep`."""

import csv
import json
import unittest

from test_json_data import COUNTER, ROOT
from test_reuse import CompiledTest, edge

# Writes the number and the text from its command line.
ECHO = "json.dump({'n': float(args[0]), 'text': args[1], 'on': args[2]}, open(out, 'w'))"
ARGUMENTS = ["${n}", "a ${text}!", "${on}"]
PARAMETERS = {"n": 1, "text": "x", "on": True}


class SweepTest(CompiledTest):
    def echo(self, **fields):
        return self.agent(0, "echo", ECHO, **{"arguments": ARGUMENTS, "reuse": True, **fields})

    def table(self):
        """The rows of the printed table without its header."""
        return [line.split() for line in self.output.split("  ----")[-1].splitlines()[1:] if line.startswith("  ")]


class TestParameters(SweepTest):
    def test_values_reach_the_service_with_their_type(self):
        self.write([self.echo(json_input={"n": "${n}", "deep": [{"on": "${on}"}], "note": "n=${n}"})], parameters=PARAMETERS)
        for options, received in (
            ((), {"n": 1, "deep": [{"on": True}], "note": "n=1"}),
            (("--set", "n=2.5", "--set", "on=false"), {"n": 2.5, "deep": [{"on": False}], "note": "n=2.5"}),
            (("--set", "text=$(id); 'b' = c"), {"n": 1, "deep": [{"on": True}], "note": "n=1"}),
        ):
            with self.subTest(options=options):
                self.assertEqual(self.services(*options), ["echo"])
                self.assertEqual(json.loads(self.received("echo")[0]), received)
                self.assertEqual(self.services(*options), [])

    def test_text_without_parameters_stays_as_it_is(self):
        self.write([self.agent(0, "n", COUNTER, json_input={"count": 1, "path": "${HOME}"})])
        self.services()
        self.assertEqual(json.loads(self.received("n")[0]), {"count": 1, "path": "${HOME}"})

    def test_mistakes_are_found_before_anything_runs(self):
        node = self.echo()
        for nodes, document, options, message in (
            ([node], {}, (), "uses the parameter 'n', which the workflow file does not declare"),
            ([node], {"parameters": [1]}, (), "Field 'parameters' must map names to values"),
            ([node], {"parameters": {**PARAMETERS, "a-b": 1}}, (), "'a-b' is not a usable parameter name"),
            ([node], {"parameters": {**PARAMETERS, "n": [1]}}, (), "Parameter 'n' must be a number, a string or a boolean"),
            ([node], {"parameters": {**PARAMETERS, "extra": 1}}, (), "No node uses the parameter 'extra'"),
            ([node], {"parameters": PARAMETERS}, ("--set", "m=1"), "The workflow file has no parameter 'm'"),
            ([node], {"parameters": PARAMETERS}, ("--set", "n=two"), "Parameter 'n' is a number in the workflow file"),
            ([node], {"parameters": PARAMETERS}, ("--set", "n=nan"), "it cannot be set to 'nan'"),
            ([node], {"parameters": PARAMETERS}, ("--set", "on=1"), "Parameter 'on' is a boolean in the workflow file"),
            ([node], {"parameters": PARAMETERS}, ("--set", "n"), "--set requires <parameter>=<value>"),
            ([self.echo(arguments="-v")], {}, (), "field 'arguments' must be a non-empty list"),
            ([self.echo(arguments=[["-v"]])], {}, (), "may only hold strings, numbers and booleans"),
            ([self.echo(arguments=["--json-out=x"])], {}, (), "cannot set '--json-out=x'"),
            ([self.echo(arguments=["v"], reuse="yes")], {}, (), "field 'reuse' must be true, false or {files: [...]}"),
            ([self.echo(arguments=["v"], reuse={"files": []})], {}, (), "key 'files' must be a non-empty list of paths"),
            ([self.echo(arguments=["v"], json_io=False)], {}, (), "sets 'reuse' without 'json_io: true'"),
        ):
            with self.subTest(message=message):
                self.write(nodes, **document)
                self.assertEqual(self.services(*options, succeeds=False), [])
                self.assertIn(message, self.output)


class TestSweep(SweepTest):
    def test_every_combination_gets_a_row_and_shares_the_rest(self):
        first = self.agent(1, "first", COUNTER, reuse=True)
        last = self.agent(2, "last", "json.dump({'sum': data['0']['n'] + data['1']['count'], 'list': [1]}, open(out, 'w'))", reuse=True)
        self.write([self.echo(), first, last], [edge(1, [0, 1], [2])], parameters=PARAMETERS)
        table = self.scratch / "table.csv"
        # The text does not reach the last node on its own, but its input does contain it.
        started = self.services("--sweep", "n=1,2", "--sweep", 'text="p,q",r', "--csv", table)
        self.assertEqual({name: started.count(name) for name in started}, {"echo": 4, "first": 1, "last": 4})
        self.assertEqual(self.table(), [
            ["1", "p,q", "2.0", "0", "of", "3", "ok"], ["1", "r", "2.0", "1", "of", "3", "ok"],
            ["2", "p,q", "3.0", "1", "of", "3", "ok"], ["2", "r", "3.0", "1", "of", "3", "ok"],
        ])
        with open(table, encoding="utf-8", newline="") as file:
            rows = list(csv.reader(file))
        self.assertEqual(rows[0], ["n", "text", "2.sum", "reused", "result"])
        self.assertEqual(rows[1], ["1", "p,q", "2.0", "0 of 3", "ok"])
        self.assertEqual(self.services("--sweep", "n=1,2", "--sweep", 'text="p,q",r'), [])

    def test_a_failed_combination_does_not_stop_the_others(self):
        body = "assert args[0] != '2'; " + ECHO
        self.write([self.agent(0, "echo", body, arguments=ARGUMENTS, max_attempts=1)], parameters=PARAMETERS)
        report = ("--report", "0.text", "--report", "0.missing")
        self.assertEqual(self.services("--sweep", "n=1,2,3", *report, succeeds=False), ["echo"] * 3)
        self.assertEqual(self.table(), [
            ["1", "a", "x!", "-", "0", "of", "1", "ok"], ["2", "-", "-", "0", "of", "0", "failed"],
            ["3", "a", "x!", "-", "0", "of", "1", "ok"],
        ])
        self.assertIn("Workflow run failed for at least one combination of the sweep", self.output)

    def test_mistakes_are_found_before_the_first_run(self):
        self.write([self.echo()], parameters=PARAMETERS)
        for options, message in (
            (("--sweep", "n"), "--sweep requires <parameter>=<value>,<value>"),
            (("--sweep", "n=1,1"), "--sweep names the value '1' of 'n' twice"),
            (("--sweep", "n=1", "--sweep", "n=2"), "--sweep names the parameter 'n' twice"),
            (("--sweep", "n=1,x"), "it cannot be set to 'x'"),
            (("--sweep", "n=1", "--set", "n=2"), "'n' is given with --set and with --sweep"),
            (("--sweep", "n=" + ",".join(map(str, range(1001)))), "more than 1000 combinations"),
            (("--sweep", "n=1", "--report", "echo.n"), "--report requires <node ID>.<field>"),
            (("--sweep", "n=1", "--report", "7.n"), "--report 7.n: no node with this ID sets 'json_io: true'"),
            (("--sweep", "n=1", "--csv", self.scratch / "missing" / "t.csv"), "No such file"),
            (("--sweep", "n=1", "--explain"), "--sweep cannot be combined with --resume or --explain"),
            (("--csv", "t.csv"), "--report and --csv need --sweep"),
            (("--iteration", "3"), "Unknown option '--iteration'"),
        ):
            with self.subTest(message=message):
                self.assertEqual(self.services(*options, succeeds=False), [])
                self.assertIn(message, self.output)

    def test_the_bundled_example(self):
        workflow = ROOT / "workflows" / "cloud_threshold_sweep.yaml"
        code, self.output = self.ararat(
            workflow, "--iterations", 1, "--sweep", "min_cloud_blue=0.12,0.3", "--sweep", "healthy_ndvi=0.4,0.6")
        self.assertEqual(code, 0, self.output)
        rows = self.table()
        self.assertEqual([row[-4:-1] for row in rows], [["0", "of", "4"], ["3", "of", "4"], ["2", "of", "4"], ["3", "of", "4"]])
        self.assertEqual(len({tuple(row[2:-4]) for row in rows}), 4, "a threshold has no effect")


if __name__ == "__main__":
    unittest.main()
