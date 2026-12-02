"""Regressions for what stopped the scheduled `update` run three months in a row."""
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))

import fulltext  # noqa: E402
import sweep_github  # noqa: E402
import validate  # noqa: E402


class InlineMathKeepsTheFigureAfterIt(unittest.TestCase):
    def test_less_than_cell(self):
        # LaTeXML writes `$<$0.001` as a <math alttext="&lt;"> followed by the number.
        html = (b'<td><math alttext="&lt;"><mo>&lt;</mo></math>0.001</td>'
                b'<td>0.89</td>')
        text = fulltext.html_to_text(html)
        self.assertIn("< 0.001", text)
        self.assertIn("0.89", text)


class FixCountsRedoesTheSums(unittest.TestCase):
    def test_evidence_sums_follow_the_count(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root)
        os.makedirs(os.path.join(root, "docs"))
        for fname, template, _ in validate.DOC_COUNTS:
            path = os.path.join(root, fname)
            with open(path, "a", encoding="utf-8") as f:
                f.write(template.format(papers=124, repos=30, unlabelled=2, questions=744,
                                        per_arm=372, paper_months=248, hours=21) + "\n")
        old_root = validate.ROOT
        validate.ROOT = root
        self.addCleanup(setattr, validate, "ROOT", old_root)
        papers, repos = [{}] * 126, [{"reviewed": True}] * 35
        self.assertTrue(validate.check_doc_counts(papers, repos))
        self.assertEqual(validate.check_doc_counts(papers, repos, fix=True), [])
        with open(os.path.join(root, "docs", "EVIDENCE.md"), encoding="utf-8") as f:
            text = f.read()
        self.assertIn("≈ 756 questions, ~378 per arm", text)
        self.assertIn("≈ 252 paper-months", text)
        self.assertIn("sidecars for 126 papers (~21 hours)", text)


class SeedOnlyADescriptionThatFits(unittest.TestCase):
    def test_cap_matches_schema(self):
        self.assertEqual(sweep_github.DESCRIPTION_MAX, 160)


if __name__ == "__main__":
    unittest.main()
