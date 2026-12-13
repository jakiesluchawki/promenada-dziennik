"""Synthetic Synergia layouts. No school records, credentials or network."""
import contextlib
from datetime import datetime
import io
import json
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "scripts"))
import collector
from librus_http import GradeLayoutError, failure_code, prelogin_retryable
from schedule_due import needs_collection
from verify_publication import validate_fresh


def markup(forecasts=(), empty=False):
    head = [
        ("Oceny bieżące", '<a class="ocena" title="Kategoria: Projekt">4+</a>'),
        ("Śr.I", "3,9"), ("I", "4"),
        ("Oceny bieżące", '<a class="ocena" title="Opis: Praca">bz</a>'),
        ("Śr.II", "4,7"), ("II", "5"), ("Śr.R", ""), ("R", "5"),
    ]
    for term in forecasts:
        head.insert(next(i for i, pair in enumerate(head) if pair[0] == term), ("("+term+")", "3"))
    label = "".join("<td>"+key+"</td>" for key, _ in head)
    row = "".join("<td>"+("Brak ocen" if key.startswith("Oceny") else "-")+"</td>"
                  if empty else "<td>"+val+"</td>" for key, val in head)
    return f"""<div id="body">
      <table><tr><td><img id="przedmioty_unrelated"></td><td>Opis</td>
       <td><a class="ocena">extra</a></td><td></td><td></td><td></td><td></td>
       <td></td><td></td><td></td></tr></table>
      <table><thead><tr><th rowspan="2"></th><td rowspan="2">Przedmiot</td>
       <td colspan="3">Okres 1</td><td colspan="3">Okres 2</td>
       <td colspan="2">Koniec roku</td></tr><tr>{label}</tr></thead>
      <tbody><tr><td><img id="przedmioty_1"></td><td>Muzyka</td>{row}</tr>
       <tr><td colspan="14"><table><tr><th>Ocena</th><th>K</th>
         <th>Kategoria</th><th>Data</th></tr></table></td></tr>
       <tr><td><img id="przedmioty_behaviour"></td><td>Zachowanie</td><td colspan="2">-</td></tr>
      </tbody></table></div>"""


def parse(html):
    doc = collector.BeautifulSoup(html, "html.parser")
    sec = {"text": collector.text_clean(doc)}
    collector.parse_section("grades", doc, sec)
    return sec


class GradeTables(unittest.TestCase):
    def test_forecast_does_not_replace_current_or_final_grades(self):
        for forecasts in [(), ("R",), ("I", "II"), ("I", "II", "R")]:
            with self.subTest(forecasts=forecasts):
                result = parse(markup(forecasts))
                self.assertEqual(len(result["subjects"]), 1)
                item = result["subjects"][0]
                self.assertEqual(item["subject"], "Muzyka")
                self.assertEqual(item["grades"], [
                    {"value": "4+", "term": 1, "details": "Kategoria: Projekt"},
                    {"value": "bz", "term": 2, "details": "Opis: Praca"}])
                self.assertEqual([item[k] for k in ("term1", "final1", "term2", "final2", "year")],
                                 ["4+", "4", "bz", "5", "5"])
                for term, key in [("I", "predicted1"), ("II", "predicted2"), ("R", "predictedYear")]:
                    self.assertEqual(item.get(key), "3" if term in forecasts else None)
                self.assertFalse(collector.missing_grade_rows(result))

    def test_no_marks_is_distinct_from_no_subjects(self):
        sec = parse(markup(("R",), empty=True))
        self.assertEqual(sec["subjects"][0]["grades"], [])
        self.assertFalse(collector.missing_grade_rows(sec))
        self.assertTrue(collector.missing_grade_rows(dict(sec, subjects=[])))
        self.assertFalse(collector.missing_grade_rows({"text": "Bieżące oceny opisowe"}))

    def test_unknown_column_or_changed_mark_tag_cannot_silently_discard_entries(self):
        for html in [markup().replace("<td>R</td>", "<td>?</td>"),
                     markup().replace('class="ocena"', 'class="new"'),
                     markup().replace("<td>3,9</td>", ""),
                     markup().replace("<td>Muzyka</td>", "<td></td>")]:
            with self.assertRaises(GradeLayoutError):
                parse(html)

    def test_partial_or_empty_cached_reports_need_repair_in_the_same_time_slot(self):
        sec = parse(markup(("R",)))
        now = datetime.fromisoformat("2026-12-13T12:50:00+00:00")
        data = {"collected_at": now.isoformat(), "accounts": {"demo": {
            "status": "ok", "checked_at": now.isoformat(), "sections": {"grades": sec}}}}
        self.assertFalse(needs_collection(data, now))
        sec["text"] = sec["text"].replace("Zachowanie", "Ocena\nK\nKategoria\nData\nZachowanie")
        self.assertTrue(needs_collection(data, now))
        sec["subjects"] = []
        with self.assertRaises(ValueError):
            validate_fresh(data, now)

    def test_only_the_broken_account_is_retried_and_a_parser_failure_keeps_previous_data(self):
        timestamp = "2026-01-01T10:00:00+00:00"
        a = {"checked_at": timestamp, "status": "ok", "sections": {"grades": parse(markup())}}
        b = json.loads(json.dumps(a))
        b["sections"]["grades"]["subjects"] = []
        self.assertEqual(failure_code(GradeLayoutError()), "grades_layout")
        with tempfile.TemporaryDirectory() as tmp, patch.object(collector, "BASE", pathlib.Path(tmp)), \
                patch.object(collector, "secret", return_value='{"a":{},"b":{}}'), \
                patch.dict(collector.os.environ, {"MAHBRUS_RECOVERY_SINCE": timestamp}), \
                patch.object(collector, "collect_account", side_effect=GradeLayoutError()) as load, \
                contextlib.redirect_stdout(io.StringIO()):
            path = pathlib.Path(tmp)/"snapshot.json"
            path.write_text(json.dumps({"accounts": {"a": a, "b": b}}))
            with self.assertRaises(SystemExit):
                collector.main()
            load.assert_called_once_with("b", b)
            report = json.loads(path.read_text())
            self.assertEqual(report["accounts"]["a"], a)
            self.assertEqual(report["accounts"]["b"]["checked_at"], timestamp)
            self.assertEqual(report["accounts"]["b"]["sections"], b["sections"])
            self.assertFalse(prelogin_retryable(report))
            with patch.dict(collector.os.environ, {"MAHBRUS_RECOVERY_SINCE": ""}):
                with self.assertRaises(SystemExit):
                    collector.main()
            account = json.loads(path.read_text())["accounts"]["a"]
            self.assertEqual(account["error_code"], "grades_layout")
            self.assertEqual(account["sections"], a["sections"])
            self.assertEqual(account["checked_at"], timestamp)
