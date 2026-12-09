"""Keep agent-facing instructions outcome-led rather than transport recipes."""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class SkillContractTests(unittest.TestCase):
    def test_skill_is_entrypoint_not_duplicate_manual(self):
        text = (ROOT / 'SKILL.md').read_text()
        self.assertLess(len(text.splitlines()), 45)
        self.assertIn('references/digest-prompt.md', text)
        self.assertNotIn('## API Keys & Environment', text)
        self.assertNotIn('## Scripts Pipeline', text)

    def test_email_and_pdf_contracts_do_not_prescribe_commands(self):
        prompt = (ROOT / 'references/digest-prompt.md').read_text()
        delivery = prompt.split('## Delivery', 1)[1].split('## Security', 1)[0]
        for text in [delivery,
                     (ROOT / 'references/templates/email.md').read_text(),
                     (ROOT / 'references/templates/pdf.md').read_text()]:
            self.assertNotIn('```bash', text)
            self.assertNotIn('send with `send-email.py`', text)
            self.assertNotIn('Convert via `sanitize-html.py`', text)
        self.assertIn('authorized', delivery)
        self.assertIn('SMTP acceptance is not', delivery)
        self.assertIn('ambiguous', delivery)

    def test_collection_does_not_force_refresh_or_shared_temp_paths(self):
        prompt = (ROOT / 'references/digest-prompt.md').read_text()
        collection = prompt.split('## Data Collection Pipeline', 1)[1].split('## Mandatory Security', 1)[0]
        self.assertNotIn('--force', collection)
        self.assertNotIn('/tmp/td-merged.json', collection)
        self.assertIn('run-scoped', collection)
        self.assertIn('failed', collection)


if __name__ == '__main__':
    unittest.main()
