from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import sys
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = (
    REPO_ROOT
    / "plugins"
    / "codex-orchestration"
    / "skills"
    / "codex-orchestration"
    / "scripts"
)
sys.path.insert(0, str(SCRIPTS))

import external_providers as PROVIDERS  # noqa: E402


class ExternalProviderTests(unittest.TestCase):
    def test_bundled_native_and_subscription_templates_are_strict(self) -> None:
        openrouter = PROVIDERS.load_provider("openrouter")
        fable = PROVIDERS.load_provider("claude-fable")
        opus = PROVIDERS.load_provider("claude-opus")
        kimi = PROVIDERS.load_provider("kimi-code")
        self.assertEqual(openrouter["wire_api"], "responses")
        self.assertEqual(openrouter["base_url"], "https://openrouter.ai/api/v1")
        self.assertEqual(
            openrouter["models"]["moonshotai/kimi-k3"]["context_window"],
            1_048_576,
        )
        self.assertEqual(openrouter["version"], 2)
        self.assertFalse(openrouter["experimental"])
        self.assertFalse(openrouter["qualified"])
        self.assertIn(
            "https://openrouter.ai/moonshotai/kimi-k3",
            openrouter["models"]["moonshotai/kimi-k3"]["capability_source"],
        )
        self.assertEqual(fable["lane"], "subscription")
        self.assertEqual(fable["runtime_identity"], "cli_metadata")
        self.assertEqual(opus["lane"], "subscription")
        self.assertEqual(opus["runtime_identity"], "cli_metadata")
        self.assertEqual(set(opus["models"]), {"claude-opus-5"})
        self.assertEqual(
            opus["models"]["claude-opus-5"]["supported_efforts"],
            ["low", "medium", "high", "xhigh", "max"],
        )
        self.assertEqual(kimi["lane"], "subscription")
        self.assertEqual(kimi["runtime_identity"], "conditional")
        self.assertEqual(kimi["models"]["k3"]["supported_efforts"], ["max"])
        self.assertEqual(
            kimi["subscription_adapter"],
            {
                "module": "kimi_code_designer",
                "allowed_seats": ["designer"],
                "allowed_operations": ["design_handoff"],
                "trust_strategy": "first_party_oauth_isolated_request_trace",
            },
        )

    def test_subscription_contracts_are_exact_per_adapter(self) -> None:
        for provider_id in ("claude-fable", "kimi-code"):
            baseline = PROVIDERS.load_provider(provider_id)
            mutations = (
                ("module", "arbitrary_cli"),
                ("allowed_seats", ["designer", "executor"]),
                ("allowed_operations", ["general_prompt"]),
                ("trust_strategy", "trust_everything"),
            )
            for key, replacement in mutations:
                value = deepcopy(baseline)
                value["subscription_adapter"][key] = replacement
                with self.subTest(provider=provider_id, key=key):
                    with self.assertRaises(PROVIDERS.ProviderError):
                        PROVIDERS.validate_provider(value, expected_id=provider_id)

        baseline = PROVIDERS.load_provider("kimi-code")
        for invalid_module in (None, [], {}):
            value = deepcopy(baseline)
            value["subscription_adapter"]["module"] = invalid_module
            with self.subTest(module=invalid_module):
                with self.assertRaisesRegex(
                    PROVIDERS.ProviderError, "module is invalid"
                ):
                    PROVIDERS.validate_provider(value, expected_id="kimi-code")

        for key, invalid in (
            ("lane", []),
            ("runtime_identity", {}),
            ("auth", []),
        ):
            value = deepcopy(baseline)
            value[key] = invalid
            with self.subTest(key=key):
                with self.assertRaises(PROVIDERS.ProviderError):
                    PROVIDERS.validate_provider(value, expected_id="kimi-code")

        value = deepcopy(baseline)
        value["models"]["k3"]["supported_efforts"] = ["max", {}]
        with self.assertRaises(PROVIDERS.ProviderError):
            PROVIDERS.validate_provider(value, expected_id="kimi-code")

    def test_kimi_effort_is_explicit_and_never_clamped(self) -> None:
        provider = PROVIDERS.load_provider("openrouter")
        model = "moonshotai/kimi-k3"
        self.assertEqual(PROVIDERS.resolve_effort(provider, model, "auto"), "max")
        self.assertEqual(PROVIDERS.resolve_effort(provider, model, "max"), "max")
        for effort in ("xhigh", "high", "medium", "low", "minimal", "none"):
            with self.subTest(effort=effort):
                with self.assertRaisesRegex(PROVIDERS.ProviderError, "unsupported"):
                    PROVIDERS.resolve_effort(provider, model, effort)
        with self.assertRaisesRegex(PROVIDERS.ProviderError, "not in provider"):
            PROVIDERS.resolve_effort(provider, "moonshotai/missing", "max")

    def test_official_but_per_install_unqualified_provider_fails_closed(self) -> None:
        provider = PROVIDERS.load_provider("openrouter")
        with self.assertRaisesRegex(PROVIDERS.ProviderError, "Gate 0"):
            PROVIDERS.require_qualified(provider)

    def test_unsafe_endpoints_and_template_extensions_are_rejected(self) -> None:
        baseline = PROVIDERS.load_provider("openrouter")
        bad_urls = (
            "http://openrouter.ai/api/v1",
            "https://user:pass@openrouter.ai/api/v1",
            "https://openrouter.ai/api/v1?token=x",
            "https://openrouter.ai/api/v1#fragment",
            "file:///tmp/provider",
        )
        for url in bad_urls:
            value = deepcopy(baseline)
            value["base_url"] = url
            with self.subTest(url=url):
                with self.assertRaises(PROVIDERS.ProviderError):
                    PROVIDERS.validate_provider(value, expected_id="openrouter")

        value = deepcopy(baseline)
        value["auth_command"] = "/tmp/project-helper"
        with self.assertRaises(PROVIDERS.ProviderError):
            PROVIDERS.validate_provider(value, expected_id="openrouter")

    def test_provider_filename_id_and_model_shapes_are_bound(self) -> None:
        baseline = PROVIDERS.load_provider("openrouter")
        with self.assertRaisesRegex(PROVIDERS.ProviderError, "do not match"):
            PROVIDERS.validate_provider(baseline, expected_id="other")

        value = deepcopy(baseline)
        model = value["models"]["moonshotai/kimi-k3"]
        model["supported_efforts"] = ["max", "max"]
        with self.assertRaisesRegex(PROVIDERS.ProviderError, "efforts"):
            PROVIDERS.validate_provider(value, expected_id="openrouter")

        value = deepcopy(baseline)
        value["models"]["moonshotai/kimi-k3"]["auto_compact_token_limit"] = 1_048_576
        with self.assertRaisesRegex(PROVIDERS.ProviderError, "below"):
            PROVIDERS.validate_provider(value, expected_id="openrouter")

    def test_provider_loader_cannot_escape_bundled_directory(self) -> None:
        for provider_id in ("../outside", "/tmp/outside", "Bad.Provider", ""):
            with self.subTest(provider_id=provider_id):
                with self.assertRaises(PROVIDERS.ProviderError):
                    PROVIDERS.load_provider(provider_id)


if __name__ == "__main__":
    unittest.main()
