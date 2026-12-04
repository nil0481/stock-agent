import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from radar import llm


def response(content="A valid summary.", **extra):
    result = Mock()
    result.json.return_value = {
        "choices": [{"message": {"content": content}, "finish_reason": "stop", **extra}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }
    return result


class FallbackTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {
            "FREEMODEL_API_KEY": "test-free-key", "OPENAI_API_KEY": "test-openai-key",
            "FREEMODEL_BASE_URL": "https://free.example/v1", "FREEMODEL_MODEL": "free-model",
            "OPENAI_MODEL": "gpt-5.4-mini",
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)
        post = patch.object(llm.requests, "post")
        self.post = post.start()
        self.addCleanup(post.stop)
        cache = patch.object(llm, "_cache", {})
        cache.start()
        self.addCleanup(cache.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        cache_file = patch.object(llm, "CACHE_FILE", Path(temp.name) / "cache.json")
        cache_file.start()
        self.addCleanup(cache_file.stop)
        llm.reset_stats()
        self.messages = [{"role": "user", "content": "Summarise this filing."}]

    def test_free_success_never_calls_openai(self):
        self.post.return_value = response()
        self.assertEqual(llm._chat(self.messages), "A valid summary.")
        self.post.assert_called_once()
        self.assertEqual(self.post.call_args.args[0], "https://free.example/v1/chat/completions")
        self.assertEqual(self.post.call_args.kwargs["headers"]["Authorization"], "Bearer test-free-key")

    def test_request_errors_fall_back_with_separate_key_and_payload(self):
        for error in (requests.Timeout(), requests.ConnectionError(), requests.HTTPError()):
            with self.subTest(error=type(error).__name__):
                self.post.reset_mock()
                self.post.side_effect = [error, response("OpenAI summary.")]
                self.assertEqual(llm._chat(self.messages, 1800), "OpenAI summary.")
                self.assertEqual(self.post.call_count, 2)
                request = self.post.call_args
                self.assertEqual(request.args[0], "https://api.openai.com/v1/chat/completions")
                self.assertEqual(request.kwargs["headers"]["Authorization"], "Bearer test-openai-key")
                self.assertEqual(request.kwargs["json"]["max_completion_tokens"], 1800)
                self.assertEqual(request.kwargs["json"]["messages"], self.messages)
                self.assertNotIn("temperature", request.kwargs["json"])

    def test_bad_responses_fall_back(self):
        invalid_json = Mock()
        invalid_json.json.side_effect = ValueError("invalid JSON")
        missing_choices = Mock()
        missing_choices.json.return_value = {"choices": []}
        http_failure = Mock()
        http_failure.raise_for_status.side_effect = requests.HTTPError()
        for bad in (response(None), response("  "), response(finish_reason="length"),
                    response(finish_reason="content_filter"), invalid_json, missing_choices, http_failure):
            with self.subTest(response=bad):
                self.post.reset_mock()
                self.post.side_effect = [bad, response("Fallback.")]
                self.assertEqual(llm._chat(self.messages), "Fallback.")
                self.assertEqual(self.post.call_count, 2)

    def test_no_openai_key_means_no_fallback(self):
        os.environ.pop("OPENAI_API_KEY")
        self.post.side_effect = requests.Timeout()
        with self.assertRaises(requests.Timeout):
            llm._chat(self.messages)
        self.post.assert_called_once()

    def test_openai_only_and_model_override(self):
        os.environ.pop("FREEMODEL_API_KEY")
        os.environ["OPENAI_MODEL"] = "custom-model"
        self.post.return_value = response()
        self.assertTrue(llm.enabled())
        llm._chat(self.messages)
        self.post.assert_called_once()
        self.assertEqual(self.post.call_args.args[0], "https://api.openai.com/v1/chat/completions")
        self.assertEqual(self.post.call_args.kwargs["json"]["model"], "custom-model")

    def test_neither_key_disables_llm(self):
        os.environ.clear()
        self.assertFalse(llm.enabled())
        self.assertIsNone(llm.narrative("Facts."))
        self.assertEqual(llm.one_liners([{"id": "a", "text": "Facts."}]), {})
        self.post.assert_not_called()

    def test_both_fail_keep_basic_summary_path(self):
        self.post.side_effect = requests.Timeout()
        self.assertIsNone(llm.narrative("Facts."))
        self.assertEqual(self.post.call_count, 2)
        self.assertEqual(llm.one_liners([{"id": "a", "text": "Facts."}]), {})
        self.assertEqual(self.post.call_count, 4)
        self.assertEqual(llm._cache, {})

    def test_invalid_filing_output_falls_back_and_caches_success(self):
        items = [{"id": "a", "text": "Company won a contract."}]
        self.post.side_effect = [response("Cannot summarise."), response(
            '[{"id":"a","line":"Company won a contract.","impact":"positive","material":true}]')]
        result = llm.one_liners(items)
        self.assertEqual(result["a"]["impact"], "positive")
        self.assertEqual(self.post.call_count, 2)
        self.assertEqual(llm.one_liners(items), result)
        self.assertEqual(self.post.call_count, 2)
        self.assertEqual(llm.STATS["cached"], 1)

    def test_invented_numbers_in_narrative_fall_back(self):
        self.post.side_effect = [response("Revenue rose 99%."), response("Revenue rose 20%.")]
        self.assertEqual(llm.narrative("Revenue rose 20%."), "Revenue rose 20%.")
        self.assertEqual(self.post.call_count, 2)
        self.assertEqual(llm.STATS["calls"], 2)
        self.assertEqual(llm.STATS["prompt_tokens"], 20)

    def test_invalid_filing_fields_fall_back(self):
        items = [{"id": "a", "text": "Company won a contract."}]
        good = '[{"id":"a","line":"Company won a contract.","impact":"positive","material":true}]'
        for bad in ('[{"id":"a","impact":"positive"}]',
                    good.replace('Company won a contract.', 'Company won 99 contracts.'),
                    good.replace('"a"', '"unknown"'),
                    good.replace('"material":true', '"material":null')):
            with self.subTest(output=bad):
                llm._cache.clear()
                self.post.reset_mock()
                self.post.side_effect = [response(bad), response(good)]
                self.assertEqual(llm.one_liners(items)["a"]["line"], "Company won a contract.")
                self.assertEqual(self.post.call_count, 2)

    def test_adding_fallback_key_preserves_free_cache(self):
        os.environ.pop("OPENAI_API_KEY")
        self.post.return_value = response("A valid summary.")
        self.assertEqual(llm.narrative("Facts."), "A valid summary.")
        os.environ["OPENAI_API_KEY"] = "test-openai-key"
        self.assertEqual(llm.narrative("Facts."), "A valid summary.")
        self.post.assert_called_once()

    def test_empty_freemodel_model_defaults_to_gpt_6_luna(self):
        os.environ["FREEMODEL_MODEL"] = ""
        self.post.return_value = response()
        self.assertEqual(llm._model(), "gpt-6-luna")
        llm._chat(self.messages)
        self.assertEqual(self.post.call_args.kwargs["json"]["model"], "gpt-6-luna")


if __name__ == "__main__":
    unittest.main()
