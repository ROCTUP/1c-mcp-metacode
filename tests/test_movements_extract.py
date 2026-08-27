from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

from incremental.hashing import _extract_movements  # noqa: E402


class ExtractMovementsTests(unittest.TestCase):
    def test_accounting_and_info_registers(self) -> None:
        got = _extract_movements({
            "Движения": [
                "РегистрБухгалтерии.Хозрасчетный",
                "РегистрСведений.ЖурналУчетаСчетовФактур",
            ],
            "Проведение": "Разрешить",
        })
        self.assertIn(("РегистрыБухгалтерии", "Хозрасчетный"), got)
        self.assertIn(("РегистрыСведений", "ЖурналУчетаСчетовФактур"), got)
        payload = json.loads(got[("РегистрыБухгалтерии", "Хозрасчетный")])
        self.assertEqual(payload["ВидРегистра"], "РегистрБухгалтерии")
        self.assertEqual(payload["Проведение"], "Разрешить")


if __name__ == "__main__":
    unittest.main()
