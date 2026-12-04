import os
import unittest
from functools import partial
from types import SimpleNamespace
from unittest.mock import patch

from src import rag


class AnswerFallbackTests(unittest.TestCase):
    definition = "O que é o IMERS?"
    trend = "Como mudou o IMERS de Porto Alegre entre 2024 e 2025?"

    def setUp(self):
        self.enterContext(patch.object(rag, "RETRIEVAL_MODE", "lexical"))

    def test_definition_from_the_base_without_api_key(self):
        with patch.dict(os.environ, {"OPENROUTER_API_KEY": ""}):
            with patch.object(rag, "retrieve", partial(rag.retrieve, top_k=1)):
                result = rag.answer(self.definition, include_details=True)

        self.assertEqual(result.notice, "model_unavailable")
        self.assertIn("IMERS significa Índice Municipal da Educação do RS", result.text)
        self.assertIn("[[1]]", result.text)
        self.assertEqual(result.sources[0]["citation_id"], 1)
        self.assertTrue(result.sources[0]["url"].startswith("https://www.estado.rs.gov.br/"))

    def test_timeout_and_empty_model_response_keep_a_source_excerpt(self):
        for error in (TimeoutError("model timed out"), None):
            with self.subTest(error=error), patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key"}):
                with patch("langchain_openai.ChatOpenAI") as model, self.assertLogs(rag.LOGGER):
                    invoke = model.return_value.invoke
                    invoke.side_effect = error
                    invoke.return_value = SimpleNamespace(content=" ")
                    result = rag.answer(self.definition, include_details=True)

                invoke.assert_called_once()
                self.assertEqual(result.notice, "model_unavailable")
                self.assertIn("IMERS significa", result.text)
                self.assertIn("IMERS: significado", result.sources[0]["source_locator"])

    def test_two_year_comparison_uses_the_same_official_record_for_each_value(self):
        with patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key"}):
            with patch.object(rag, "generate_answer") as generate:
                result = rag.answer(self.trend, include_details=True)

        generate.assert_not_called()
        for value, year in (("42,80", "2024"), ("46,18", "2025"), ("+3,38 pontos", "2024-2025")):
            self.assertIn(f"**{value}**\n[[1:{year}]]", result.text)
        self.assertEqual(len(result.sources), 1)
        self.assertEqual(result.sources[0]["codigo_ibge"], "4314902")
        self.assertEqual(result.sources[0]["url"], "https://imersvis.dee.rs.gov.br/")

    def test_compound_question_can_still_use_model_with_numbered_sources(self):
        question = "Como mudou o IMERS de Porto Alegre e a PRE entre 2024 e 2025?"
        with patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key"}):
            with patch.object(rag, "generate_answer", return_value="Resposta\n[[1:2025]]") as generate:
                result = rag.answer(question, include_details=True)

        generate.assert_called_once()
        self.assertTrue(result.generated)
        self.assertEqual(result.sources[0]["citation_id"], 1)
        self.assertEqual(result.sources[0]["entity"], "Porto Alegre")
