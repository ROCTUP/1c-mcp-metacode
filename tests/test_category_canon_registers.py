from __future__ import annotations

import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

from graphdb.category_canon import canon_category  # noqa: E402


class CategoryCanonRegistersTests(unittest.TestCase):
    def test_registers_expands_to_four(self) -> None:
        self.assertEqual(
            set(canon_category("Регистры")),
            {
                "РегистрыСведений",
                "РегистрыНакопления",
                "РегистрыБухгалтерии",
                "РегистрыРасчета",
            },
        )


if __name__ == "__main__":
    unittest.main()
