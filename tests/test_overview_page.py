import json
import unittest

from services.market import tokenoskobi_product_slice_02_server as s2


class OverviewPageTests(unittest.TestCase):
    def setUp(self):
        self._old = s2.overview_snapshot

    def tearDown(self):
        s2.overview_snapshot = self._old

    def test_first_data_is_embedded_so_first_paint_is_not_empty(self):
        s2.overview_snapshot = lambda *a, **k: {"available": True, "x": "ğ</script><!--"}
        page = s2.overview_page()
        self.assertNotIn("/*__BOOT__*/null", page)
        self.assertNotIn("</script><!--", page.split("const BOOT =", 1)[1].split("\n", 1)[0])    # sayfayı bozamaz
        line = page.split("const BOOT = ", 1)[1].split(";", 1)[0]
        self.assertEqual(json.loads(line.replace("<\\/", "</").replace("<\\!--", "<!--"))["available"], True)

    def test_falls_back_to_the_plain_page_when_data_is_unavailable(self):
        def boom(*a, **k):
            raise RuntimeError("no db")
        s2.overview_snapshot = boom
        self.assertIn("/*__BOOT__*/null", s2.overview_page())


if __name__ == "__main__":
    unittest.main()
