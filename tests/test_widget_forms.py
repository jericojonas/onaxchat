import unittest

from widget_forms import embed_origins, form_answers, form_fields


class WidgetFormTests(unittest.TestCase):
    def test_answers_validate_types_options_required_fields_and_finite_numbers(self):
        fields = form_fields([
            {"id": "consent", "label": "Setuju", "type": "checkbox", "required": True},
            {"id": "amount", "label": "Jumlah", "type": "number"},
            {"id": "method", "label": "Metode", "type": "select", "options": ["QRIS", "Bank"]},
        ])
        valid = {"consent": True, "amount": "1000.50", "method": "QRIS"}
        self.assertEqual(form_answers(fields, valid)[0]["answer"], "Ya")
        for change in ({"consent": False}, {"consent": "true"}, {"amount": "NaN"},
                       {"amount": "Infinity"}, {"method": "Other"}, {"unknown": "x"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                form_answers(fields, {**valid, **change})

    def test_question_schema_rejects_reserved_duplicates_and_non_string_types(self):
        base = {"id": "question", "label": "Pertanyaan", "type": "text"}
        for fields in ([{**base, "id": "login_id"}], [base, base], [{**base, "type": []}],
                       [{**base, "options": ["not a dropdown"]}], [base] * 21):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                form_fields(fields)

    def test_embed_origins_normalize_and_reject_paths_credentials_and_csp_injection(self):
        self.assertEqual(embed_origins(["https://EXAMPLE.com:443/", "https://example.com",
                                       "http://[::1]:8891"]), ["https://example.com", "http://[::1]:8891"])
        for value in ("https://*.example.com", "http://example.com", "https://user:pass@example.com",
                      "https://example.com/path", "https://example.com?token=x", "https://example.com#x",
                      "https://example.com;frame-ancestors", "https://example.com\n", "https://[broken"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                embed_origins([value])
