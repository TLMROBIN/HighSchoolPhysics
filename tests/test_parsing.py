import unittest

from highschoolphysics.parsing import (
    ParseAdapterError,
    normalize_parser_output,
    parse_deterministic_text,
    run_parser,
)


class ParsingTests(unittest.TestCase):
    def test_deterministic_text_parser_splits_numbered_questions(self):
        text = """
        1. 质量为2kg的物体受到6N合外力，2s末速度是多少？
        A. 1m/s
        B. 2m/s
        C. 6m/s
        D. 12m/s
        答案：C
        2. 简述牛顿第二定律的适用条件。
        答案：宏观低速惯性参考系
        """
        result = parse_deterministic_text(text, parser_version="test-v1")
        self.assertEqual(len(result["items"]), 2)
        self.assertEqual(result["items"][0]["question_number"], "1")
        self.assertEqual(result["items"][0]["question_type"], "single_choice")
        self.assertEqual(result["items"][0]["answer"]["answer"], "C")
        self.assertEqual(result["items"][1]["question_type"], "short_answer")

    def test_normalizer_marks_low_confidence_item_needs_review(self):
        raw = {
            "items": [
                {
                    "item_index": 1,
                    "page_number": 1,
                    "question_number": "1",
                    "stem": "题干",
                    "question_type": "single_choice",
                    "options": {"A": "1", "B": "2"},
                    "answer": {"type": "single_choice", "answer": "B"},
                    "confidence": 0.61,
                }
            ],
            "parser_name": "deterministic_text",
            "parser_version": "test-v1",
        }
        normalized = normalize_parser_output(raw)
        self.assertEqual(
            normalized["items"][0]["review_status"],
            "needs_review",
        )
        self.assertIn("low_confidence", normalized["items"][0]["warnings"])

    def test_normalizer_marks_duplicate_question_numbers_needs_review(self):
        normalized = normalize_parser_output(
            {
                "items": [
                    {"item_index": 1, "question_number": "3", "stem": "第一题", "confidence": 0.9},
                    {"item_index": 2, "question_number": "3", "stem": "第二题", "confidence": 0.9},
                ]
            }
        )
        self.assertTrue(
            all("duplicate_question_number" in item["warnings"] for item in normalized["items"])
        )
        self.assertTrue(all(item["review_status"] == "needs_review" for item in normalized["items"]))

    def test_run_parser_fail_closed_reports_missing_external_adapter(self):
        with self.assertRaises(ParseAdapterError):
            run_parser(
                parser_mode="markitdown",
                source_text="1. 测试\n答案：A",
                parser_version="test-v1",
                config={"command_path": "/path/not-present"},
                fallback_policy="fail_closed",
            )

    def test_markitdown_adapter_normalizes_injected_runner_text(self):
        result = run_parser(
            parser_mode="markitdown",
            source_text="placeholder",
            parser_version="test-v2",
            config={"file_name": "sample.docx"},
            adapter_runner=lambda mode, source_text, config: (
                "1. MarkItDown 解析出的题干\nA. 1\nB. 2\n答案：B"
            ),
            fallback_policy="fail_closed",
        )

        self.assertEqual(result["parser_name"], "markitdown")
        self.assertEqual(result["items"][0]["stem"], "MarkItDown 解析出的题干")
        self.assertEqual(result["items"][0]["answer"]["answer"], "B")

    def test_legacy_mineru_text_modes_require_an_original_file(self):
        for mode in ("mineru_local", "mineru_api"):
            with self.subTest(mode=mode), self.assertRaisesRegex(ParseAdapterError, "上传 PDF 或旧 DOC 原件"):
                run_parser(mode, "1. A fixture", fallback_policy="deterministic_text")


if __name__ == "__main__":
    unittest.main()
