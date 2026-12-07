import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import urllib.error

from scripts import generate_blog, publish_linkedin


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def read(self):
        return json.dumps(self.payload).encode("utf-8")


def completion(content, finish_reason="stop"):
    return FakeResponse({"choices": [{"message": {"content": content}, "finish_reason": finish_reason}]})


def http_error(code, body=b'{"error":{"message":"nope"}}'):
    error = urllib.error.HTTPError(generate_blog.OPENROUTER_URL, code, "error", hdrs=None, fp=None)
    error.read = mock.Mock(return_value=body)
    return error


PARAGRAPH = "<p>" + " ".join(["Practise out loud and get honest feedback every single day."] * 8) + "</p>"
GOOD_BODY = "\n".join(
    [PARAGRAPH, "<h2>Prepare with intent</h2>", PARAGRAPH, PARAGRAPH,
     "<h2>Deliver with presence</h2>", PARAGRAPH, "<blockquote>Clarity beats volume.</blockquote>",
     "<h2>Review and repeat</h2>", PARAGRAPH, PARAGRAPH]
)
GOOD_RESPONSE = (
    "TITLE: How to Own the Room in Your Next Presentation\n"
    "META_DESCRIPTION: Practical steps to present with confidence.\n"
    "EXCERPT: Confidence is built, not born. Here is how.\n"
    "BODY:\n" + GOOD_BODY
)


def patched_routes(*models):
    return mock.patch.object(
        generate_blog, "model_candidates", return_value=[("openrouter", m) for m in models]
    )


class CallLLMTests(unittest.TestCase):
    def setUp(self):
        patches = [
            mock.patch.object(generate_blog, "OPENROUTER_API_KEY", "test-key"),
            mock.patch.object(generate_blog, "GENERATION_ROUNDS", 1),
            mock.patch("time.sleep"),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def test_out_of_credits_falls_back_to_free_model(self):
        with (
            patched_routes("paid-model", "free/model:free"),
            mock.patch("urllib.request.urlopen", side_effect=[http_error(402), completion(GOOD_RESPONSE)]) as urlopen,
        ):
            article = generate_blog.call_llm("prompt", validate=generate_blog.parse_article)

        self.assertEqual(article["title"], "How to Own the Room in Your Next Presentation")
        models = [json.loads(call.args[0].data)["model"] for call in urlopen.call_args_list]
        self.assertEqual(models, ["paid-model", "free/model:free"])

    def test_empty_and_truncated_responses_move_on_to_next_model(self):
        truncated = '{"title": "Half an article", "body_html": "<p>Cut off mid'
        with (
            patched_routes("free/a:free", "free/b:free"),
            mock.patch(
                "urllib.request.urlopen",
                side_effect=[completion(""), completion(truncated, "length"), completion(GOOD_RESPONSE)],
            ) as urlopen,
        ):
            article = generate_blog.call_llm("prompt", validate=generate_blog.parse_article)

        self.assertGreaterEqual(article["word_count"], generate_blog.MIN_ARTICLE_WORDS)
        self.assertEqual(urlopen.call_count, 3)

    def test_free_models_get_a_large_budget_and_no_json_mode(self):
        with patched_routes("free/a:free"), mock.patch("urllib.request.urlopen", return_value=completion("x")) as urlopen:
            generate_blog.call_llm("prompt")

        payload = json.loads(urlopen.call_args.args[0].data)
        self.assertEqual(payload["max_tokens"], generate_blog.FREE_MODEL_MAX_TOKENS)
        self.assertNotIn("response_format", payload)

    def test_raises_when_every_model_fails(self):
        with patched_routes("a", "b"), mock.patch("urllib.request.urlopen", side_effect=http_error(402)):
            with self.assertRaises(generate_blog.LLMGenerationError):
                generate_blog.call_llm("prompt")


class ParseArticleTests(unittest.TestCase):
    def test_parses_header_and_body_format(self):
        article = generate_blog.parse_article(GOOD_RESPONSE)
        self.assertEqual(article["excerpt"], "Confidence is built, not born. Here is how.")
        self.assertIn("<h2>Prepare with intent</h2>", article["body_html"])

    def test_accepts_complete_json(self):
        raw = json.dumps({"title": "A Clear Title For Speakers", "excerpt": "Short.", "body_html": GOOD_BODY})
        self.assertEqual(generate_blog.parse_article("```json\n" + raw + "\n```")["title"], "A Clear Title For Speakers")

    def test_converts_markdown_body_to_html(self):
        markdown = GOOD_BODY.replace("<h2>", "## ").replace("</h2>", "\n").replace("<p>", "\n").replace("</p>", "\n")
        markdown = markdown.replace("<blockquote>", "> ").replace("</blockquote>", "\n")
        article = generate_blog.parse_article("TITLE: **Markdown Model Article**\nBODY:\n" + markdown)
        self.assertEqual(article["title"], "Markdown Model Article")
        self.assertIn("<h2>Deliver with presence</h2>", article["body_html"])
        self.assertIn("<blockquote>", article["body_html"])

    def test_trims_unfinished_tail_and_strips_unsafe_tags(self):
        raw = GOOD_RESPONSE + '<script>alert(1)</script><h2>Unfinished sect'
        body = generate_blog.parse_article(raw)["body_html"]
        self.assertNotIn("<script", body)
        self.assertNotIn("Unfinished", body)

    def test_rejects_short_articles(self):
        with self.assertRaises(generate_blog.ArticleValidationError):
            generate_blog.parse_article("TITLE: A Perfectly Fine Title\nBODY:\n<h2>A</h2><p>Too short.</p><h2>B</h2>")


class SiteTests(unittest.TestCase):
    def test_duplicate_title_gets_date_suffix_instead_of_overwriting_old_post(self):
        existing = [{"slug": "how-to-speak-clearly", "date": "2026-08-01"}]
        slug = generate_blog.unique_slug("How to Speak Clearly", "2026-09-13", existing)
        self.assertEqual(slug, "how-to-speak-clearly-2026-09-13")

    def test_pick_topic_prefers_unpublished_topics(self):
        existing = [{"slug": generate_blog.slugify(t["title_seed"])} for t in generate_blog.TOPICS[1:]]
        self.assertEqual(generate_blog.pick_topic(existing), generate_blog.TOPICS[0])

    def test_render_escapes_title(self):
        article = {"title": 'Q&A: "Speak" <Up>', "meta_description": "m", "read_time": "4 min read", "body_html": "<p>x</p>"}
        html = generate_blog.render_post(article, {"tag": "Confidence"}, "2026-12-07")
        self.assertIn("Q&amp;A: &quot;Speak&quot; &lt;Up&gt;", html)
        self.assertNotIn("{{", html)

    def test_main_is_a_no_op_when_today_already_has_an_article(self):
        with tempfile.TemporaryDirectory() as directory:
            data_path = os.path.join(directory, "blog-data.json")
            Path(data_path).write_text(json.dumps([{"slug": "x", "date": "2026-12-07"}]), encoding="utf-8")
            with (
                mock.patch.object(generate_blog, "BLOG_DATA_PATH", data_path),
                mock.patch.object(generate_blog, "POSTS_DIR", directory),
                mock.patch.object(generate_blog, "today_ist", return_value="2026-12-07"),
                mock.patch.object(generate_blog, "call_llm") as call_llm,
            ):
                self.assertEqual(generate_blog.main([]), 0)
            call_llm.assert_not_called()

    def test_corrupt_blog_data_is_an_error_not_an_empty_list(self):
        with tempfile.TemporaryDirectory() as directory:
            data_path = os.path.join(directory, "blog-data.json")
            Path(data_path).write_text("[{broken", encoding="utf-8")
            with mock.patch.object(generate_blog, "BLOG_DATA_PATH", data_path):
                with self.assertRaises(json.JSONDecodeError):
                    generate_blog.load_blog_data()


class LinkedInLogTests(unittest.TestCase):
    def _site(self, root: Path):
        (root / "posts").mkdir()
        (root / "blog-data.json").write_text(
            json.dumps([{"slug": "today", "title": "Today", "date": "2026-12-07", "tag": "Confidence"}]),
            encoding="utf-8",
        )
        (root / "posts" / "today.html").write_text('<div class="article-content"><p>Body</p></div>', encoding="utf-8")
        return ["--blog-data", str(root / "blog-data.json"), "--posts-dir", str(root / "posts"),
                "--date", "2026-12-07", "--log", str(root / "linkedin-log.json"), "--skip-if-posted"]

    def test_posts_once_then_skips(self):
        with tempfile.TemporaryDirectory() as directory:
            args = self._site(Path(directory))
            with (
                mock.patch.dict(os.environ, {"MAKE_WEBHOOK_URL": "https://hook.example.com/x"}),
                mock.patch.object(publish_linkedin, "deliver_payload", return_value=(200, "Accepted")) as deliver,
            ):
                self.assertEqual(publish_linkedin.main(args), 0)
                self.assertEqual(publish_linkedin.main(args), 0)
            self.assertEqual(deliver.call_count, 1)
            self.assertIn("today", json.loads((Path(directory) / "linkedin-log.json").read_text()))

    def test_failed_delivery_is_not_recorded_so_next_run_retries(self):
        with tempfile.TemporaryDirectory() as directory:
            args = self._site(Path(directory))
            with (
                mock.patch.dict(os.environ, {"MAKE_WEBHOOK_URL": "https://hook.example.com/x"}),
                mock.patch.object(publish_linkedin, "deliver_payload", side_effect=publish_linkedin.PublishError("down")),
            ):
                self.assertEqual(publish_linkedin.main(args), 1)
            self.assertFalse((Path(directory) / "linkedin-log.json").exists())


if __name__ == "__main__":
    unittest.main()
