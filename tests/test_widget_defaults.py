import json
import tempfile
import unittest
from pathlib import Path

from storage import Store


GENERIC_CATEGORIES = ["Pertanyaan umum", "Bantuan produk/layanan", "Dukungan teknis", "Lainnya"]


class WidgetDefaultTests(unittest.TestCase):
    def test_new_widgets_use_general_prechat_categories(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "chat.sqlite3")

            self.assertEqual(store.widget("general")["categories"], GENERIC_CATEGORIES)
            self.assertEqual(store.widget("group-a")["categories"], GENERIC_CATEGORIES)

    def test_custom_categories_are_preserved_when_store_is_reopened(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "chat.sqlite3"
            store = Store(path)
            with store.connect() as db:
                db.execute("UPDATE widgets SET categories=? WHERE id='group-a'",
                           (json.dumps(["General support"]),))
                db.execute("UPDATE widgets SET categories=? WHERE id='group-b'", (json.dumps(["Sales", "Other"]),))

            reopened = Store(path)

            self.assertEqual(reopened.widget("group-a")["categories"], ["General support"])
            self.assertEqual(reopened.widget("group-b")["categories"], ["Sales", "Other"])
