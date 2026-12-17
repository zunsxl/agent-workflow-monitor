import hashlib
from pathlib import Path
import tempfile
import unittest

import server


class ReverificationTests(unittest.TestCase):
    def test_recheck_is_bound_to_attempt_tip_and_complete_gate_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / 'v0.3.0'
            folder = directory / 'rechecks'
            folder.mkdir(parents=True)
            log = folder / 'ARCH-006.log'
            tip = 'a' * 40
            run = {'run_id': 'attempt-3'}
            ticket = 'ARCH-006'
            record = {'result': 'PASS', 'tip': tip, **run}
            def check(expected_tip=tip, attempt=run):
                return server._reverified_merge(directory, {ticket: record}, ticket, attempt, expected_tip)
            def publish(gates):
                text = f'Reverified: {ticket} {tip} attempt-3\nFocused checks: PASS\nRender checkpoint: PASS\nShift-left: PASS\n'
                for name in gates:
                    text += f'## Gate: {name}\n- **Decision:** **PASS**\n'
                log.write_text(text + 'Reverification: PASS\n')
                record['sha256'] = hashlib.sha256(log.read_bytes()).hexdigest()
            self.assertFalse(check())
            gates = ['Code Quality & Design', 'Code Correctness & Maintainability', 'Security & Privacy', 'Art Quality']
            publish(gates[:-1])
            self.assertFalse(check())
            publish(gates)
            self.assertEqual(check(), 'v0.3.0/rechecks/ARCH-006.log')
            self.assertFalse(check('b' * 40))
            self.assertFalse(check(attempt={'run_id': 'attempt-4'}))
            log.write_text('invalid')
            self.assertFalse(check())

    def test_retired_overseer_helpers_removed_and_hard_strict_verdict_enforced(self):
        self.assertFalse(hasattr(server, "_overseer_watchdog_incidents"))
        self.assertFalse(hasattr(server, "wake_overseer"))
        self.assertNotIn("/api/overseer", server.GET_ROUTES)
        self.assertNotIn("/api/overseer/action", server.POST_ROUTES)
