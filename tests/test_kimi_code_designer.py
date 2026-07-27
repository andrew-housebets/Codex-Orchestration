from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
import tempfile
import traceback
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "plugins/codex-orchestration/skills/codex-orchestration/scripts"
sys.path.insert(0, str(SCRIPTS))
SPEC = importlib.util.spec_from_file_location(
    "kimi_code_designer", SCRIPTS / "kimi_code_designer.py"
)
assert SPEC and SPEC.loader
KIMI = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = KIMI
SPEC.loader.exec_module(KIMI)


class KimiCodeDesignerPortabilityTests(unittest.TestCase):
    def test_module_import_does_not_require_fcntl(self) -> None:
        original_import = __import__

        def import_without_fcntl(
            name: str,
            globals: dict[str, object] | None = None,
            locals: dict[str, object] | None = None,
            fromlist: tuple[str, ...] = (),
            level: int = 0,
        ) -> object:
            if name == "fcntl":
                raise ModuleNotFoundError("No module named 'fcntl'")
            return original_import(name, globals, locals, fromlist, level)

        module_name = "kimi_code_designer_without_fcntl"
        spec = importlib.util.spec_from_file_location(
            module_name, SCRIPTS / "kimi_code_designer.py"
        )
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            with mock.patch("builtins.__import__", side_effect=import_without_fcntl):
                spec.loader.exec_module(module)
            self.assertIsNone(module.fcntl)
        finally:
            sys.modules.pop(module_name, None)


@unittest.skipUnless(
    os.name == "posix" and sys.platform.startswith("linux"),
    "sealed Kimi Code adapter requires Linux",
)
class KimiCodeDesignerTests(unittest.TestCase):
    def executable_copy(self, root: Path) -> Path:
        executable = root / "kimi"
        shutil.copyfile(Path(sys.executable).resolve(), executable)
        executable.chmod(0o700)
        return executable

    def sealed_executable(self, source: Path, *, digest: str = "a" * 64) -> object:
        return KIMI._Executable(
            source=source,
            descriptor=9,
            launch_path="/proc/self/fd/9",
            digest=digest,
            source_identity=(1, 2, 3, 4),
        )

    def sealed_credential(self, source: Path = Path("/credential")) -> object:
        return KIMI._Credential(
            source=source,
            source_descriptor=11,
            descriptor=10,
            projected_path="/proc/self/fd/10",
            source_identity=(1, 2, 3, 4),
            source_digest="c" * 64,
            directory_identity=(1, 3),
            writable=True,
        )

    def oauth_bytes(self, secret: str = "OAUTH-SECRET") -> bytes:
        return json.dumps(
            {
                "access_token": secret,
                "refresh_token": f"refresh-{secret}",
                "expires_at": 2_000_000_000,
                "scope": "openid profile",
                "token_type": "Bearer",
                "expires_in": 3600,
            },
            separators=(",", ":"),
        ).encode()

    def source_home(self, root: Path, *, secret: str = "OAUTH-SECRET") -> Path:
        home = root / ".kimi-code"
        credentials = home / "credentials"
        credentials.mkdir(parents=True, mode=0o700)
        config = home / "config.toml"
        config.write_text("default_model = 'kimi-code/k3'\n", encoding="utf-8")
        credential = credentials / "kimi-code.json"
        credential.write_bytes(self.oauth_bytes(secret))
        if os.name != "nt":
            credentials.chmod(0o700)
            credential.chmod(0o600)
        return home

    def stream(self, content: str = "Design handoff") -> bytes:
        events = (
            {
                "role": "meta",
                "type": "system.version",
                "version": KIMI.KIMI_CLI_VERSION,
            },
            {"role": "assistant", "content": content},
            {
                "role": "meta",
                "type": "session.resume_hint",
                "session_id": "temporary-session",
                "command": "kimi -r temporary-session",
                "content": "To resume this session: kimi -r temporary-session",
            },
        )
        return b"".join(
            json.dumps(event, separators=(",", ":")).encode() + b"\n"
            for event in events
        )

    def write_wire(
        self,
        isolated_home: Path,
        *,
        provider: str = "kimi",
        model: str = "k3",
        alias: str = "kimi-code/k3",
        effort: str = "max",
        tools: list[object] | None = None,
        extra_requests: int = 0,
        extra_record: dict[str, object] | None = None,
        request_extra: dict[str, object] | None = None,
        snapshot_extra: dict[str, object] | None = None,
    ) -> None:
        wire = (
            isolated_home
            / "sessions"
            / "workspace"
            / "session"
            / "agents"
            / "main"
            / "wire.jsonl"
        )
        wire.parent.mkdir(parents=True)
        snapshot: dict[str, object] = {
            "type": "llm.tools_snapshot",
            "hash": "empty-tools",
            "tools": [] if tools is None else tools,
            "time": 1_750_000_000_000,
        }
        request: dict[str, object] = {
            "type": "llm.request",
            "kind": "loop",
            "provider": provider,
            "model": model,
            "modelAlias": alias,
            "thinkingEffort": effort,
            "maxTokens": 32768,
            "toolSelect": False,
            "systemPromptHash": "designer-system-prompt",
            "toolsHash": "empty-tools",
            "messageCount": 1,
            "turnStep": "0.1",
            "time": 1_750_000_000_001,
        }
        if snapshot_extra:
            snapshot.update(snapshot_extra)
        if request_extra:
            request.update(request_extra)
        records: list[dict[str, object]] = [
            {
                "type": "metadata",
                "protocol_version": "1.4",
                "created_at": 1_750_000_000_000,
            },
            {
                "type": "turn.prompt",
                "input": "bounded packet",
                "time": 1_750_000_000_000,
            },
            {
                "type": "tools.set_active_tools",
                "names": [],
                "time": 1_750_000_000_000,
            },
            snapshot,
            request,
            {
                "type": "usage.record",
                "model": "k3",
                "time": 1_750_000_000_002,
            },
        ]
        records.extend(dict(request) for _ in range(extra_requests))
        if extra_record is not None:
            records.append(extra_record)
        wire.write_text(
            "".join(json.dumps(record) + "\n" for record in records),
            encoding="utf-8",
        )
        if os.name != "nt":
            wire.chmod(0o600)

    def test_status_reports_unverified_oauth_presence_without_a_model_call(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = self.source_home(root)
            executable = Path(sys.executable).resolve()
            sealed = self.sealed_executable(executable)
            with (
                mock.patch.object(
                    KIMI, "resolve_kimi", return_value=(executable, source)
                ),
                mock.patch.object(
                    KIMI, "_open_executable", return_value=nullcontext(sealed)
                ),
                mock.patch.object(KIMI, "_attest_cli", return_value="a" * 64),
                mock.patch.object(KIMI, "_provider_status") as provider_status,
                mock.patch.object(
                    KIMI, "_open_credential", wraps=KIMI._open_credential
                ) as open_credential,
            ):
                result = KIMI.status()
        provider_status.assert_called_once()
        self.assertIs(provider_status.call_args.args[0], sealed)
        self.assertFalse(result["model_call"])
        self.assertEqual(result["provider"], "managed:kimi-code")
        self.assertEqual(result["model_alias"], "kimi-code/k3")
        self.assertEqual(result["effort"], "max")
        self.assertEqual(result["auth"], "first_party_oauth_present_unverified")
        self.assertFalse(result["auth_verified"])
        self.assertFalse(result["locally_ready"])
        self.assertEqual(result["runtime_identity"], "unverified")
        self.assertFalse(result["runtime_model_confirmed"])
        self.assertFalse(open_credential.call_args.kwargs["writable"])

    def test_invoke_is_tool_free_isolated_and_leaves_no_durable_session(self) -> None:
        secret = "NEVER-RETURN-THIS-OAUTH-VALUE"
        isolated_paths: list[Path] = []

        def run(
            command: list[str],
            *,
            executable: object,
            credential: object,
            env: dict[str, str],
            cwd: Path,
            control_descriptors: tuple[int, ...],
        ) -> tuple[int, bytes, bytes]:
            isolated = Path(env["KIMI_CODE_HOME"])
            isolated_paths.append(isolated)
            isolated_temp = Path(env["TMPDIR"])
            self.assertEqual(isolated_temp.parent, Path(env["HOME"]))
            self.assertTrue(isolated_temp.is_dir())
            self.assertEqual(KIMI.stat.S_IMODE(isolated_temp.stat().st_mode), 0o700)
            self.assertEqual(env["TMP"], env["TMPDIR"])
            self.assertEqual(env["TEMP"], env["TMPDIR"])
            self.write_wire(isolated)
            self.assertEqual(command[command.index("--model") + 1], "kimi-code/k3")
            self.assertEqual(command[command.index("--prompt") + 1], "bounded packet")
            self.assertEqual(
                command[command.index("--output-format") + 1], "stream-json"
            )
            self.assertEqual(env["KIMI_MODEL_THINKING_EFFORT"], "max")
            self.assertEqual(env["KIMI_LOOP_MAX_RETRIES_PER_STEP"], "0")
            self.assertEqual(list(cwd.iterdir()), [])
            skills = Path(command[command.index("--skills-dir") + 1])
            self.assertEqual(list(skills.iterdir()), [])
            agent = Path(command[command.index("--agent-file") + 1]).read_text(
                encoding="utf-8"
            )
            self.assertIn("tools: []", agent)
            with self.assertRaises(OSError):
                Path(command[command.index("--agent-file") + 1]).write_text(
                    "tools: [Bash]", encoding="utf-8"
                )
            with self.assertRaises(OSError):
                (skills / "unsafe-skill.md").write_text("unsafe", encoding="utf-8")
            config = isolated / "config.toml"
            with self.assertRaises(OSError):
                config.write_text("changed", encoding="utf-8")
            self.assertEqual(len(control_descriptors), 3)
            return 0, self.stream("Implementation-ready handoff"), b""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = self.source_home(root, secret=secret)
            executable = Path(sys.executable).resolve()
            sealed = self.sealed_executable(executable, digest="b" * 64)
            with (
                mock.patch.object(
                    KIMI, "resolve_kimi", return_value=(executable, source)
                ),
                mock.patch.object(
                    KIMI, "_open_executable", return_value=nullcontext(sealed)
                ),
                mock.patch.object(KIMI, "_attest_cli", return_value="b" * 64),
                mock.patch.object(KIMI, "_provider_status"),
                mock.patch.object(KIMI, "_run_kimi", side_effect=run),
            ):
                result = KIMI.invoke("bounded packet")

            self.assertFalse((source / "sessions").exists())
            persisted = json.loads(
                (source / "credentials" / "kimi-code.json").read_text("utf-8")
            )
            self.assertEqual(persisted["access_token"], secret)
        self.assertEqual(len(isolated_paths), 1)
        self.assertFalse(isolated_paths[0].exists())
        self.assertEqual(result["design_handoff"], "Implementation-ready handoff")
        self.assertFalse(result["runtime_model_confirmed"])
        self.assertFalse(result["session_persisted"])
        self.assertNotIn(secret, json.dumps(result))

    def test_invoke_rejects_workspace_artifacts_created_by_kimi(self) -> None:
        def run(
            command: list[str],
            *,
            executable: object,
            credential: object,
            env: dict[str, str],
            cwd: Path,
            control_descriptors: tuple[int, ...],
        ) -> tuple[int, bytes, bytes]:
            (cwd / "unexpected-artifact").write_text("unsafe", encoding="utf-8")
            return 0, self.stream(), b""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = self.source_home(root)
            executable = Path(sys.executable).resolve()
            sealed = self.sealed_executable(executable)
            with (
                mock.patch.object(
                    KIMI, "resolve_kimi", return_value=(executable, source)
                ),
                mock.patch.object(
                    KIMI, "_open_executable", return_value=nullcontext(sealed)
                ),
                mock.patch.object(KIMI, "_attest_cli", return_value="a" * 64),
                mock.patch.object(KIMI, "_provider_status"),
                mock.patch.object(KIMI, "_run_kimi", side_effect=run),
                self.assertRaisesRegex(KIMI.KimiDesignerError, "not empty"),
            ):
                KIMI.invoke("bounded packet")

    def test_invoke_rejects_current_or_refreshed_oauth_in_handoff(self) -> None:
        for secret, refresh in (
            ("CURRENT-OAUTH", False),
            ("REFRESHED-OAUTH", True),
        ):
            with (
                self.subTest(secret=secret),
                tempfile.TemporaryDirectory() as directory,
            ):
                root = Path(directory)
                source = self.source_home(root, secret="CURRENT-OAUTH")
                executable = Path(sys.executable).resolve()
                sealed = self.sealed_executable(executable)

                def run(
                    command: list[str],
                    *,
                    executable: object,
                    credential: object,
                    env: dict[str, str],
                    cwd: Path,
                    control_descriptors: tuple[int, ...],
                ) -> tuple[int, bytes, bytes]:
                    isolated = Path(env["KIMI_CODE_HOME"])
                    self.write_wire(isolated)
                    if refresh:
                        projected = isolated / "credentials" / "kimi-code.json"
                        projected.unlink()
                        projected.write_bytes(self.oauth_bytes("REFRESHED-OAUTH"))
                        projected.chmod(0o600)
                    return 0, self.stream(f"unsafe {secret}"), b""

                with (
                    mock.patch.object(
                        KIMI, "resolve_kimi", return_value=(executable, source)
                    ),
                    mock.patch.object(
                        KIMI, "_open_executable", return_value=nullcontext(sealed)
                    ),
                    mock.patch.object(KIMI, "_attest_cli", return_value="a" * 64),
                    mock.patch.object(KIMI, "_provider_status"),
                    mock.patch.object(KIMI, "_run_kimi", side_effect=run),
                    self.assertRaisesRegex(KIMI.KimiDesignerError, "credential"),
                ):
                    KIMI.invoke("bounded")

                persisted = json.loads(
                    (source / "credentials" / "kimi-code.json").read_text("utf-8")
                )
                self.assertEqual(persisted["access_token"], "CURRENT-OAUTH")

    def test_stream_parser_rejects_tools_malformed_utf8_and_ambiguous_output(
        self,
    ) -> None:
        invalid_values = (
            b"not-json\n",
            b"\xff",
            self.stream("\ud800"),
            self.stream() + b'{"role":"assistant","content":"second"}\n',
            self.stream() + b'{"role":"assistant","tool_calls":[{"id":"tool"}]}\n',
            self.stream() + b'{"role":"meta","type":"future.event"}\n',
            (b'{"role":"assistant","content":"unsafe","content":"duplicate"}\n'),
            b"x" * (KIMI.MAX_STDOUT_BYTES + 1),
        )
        for value in invalid_values:
            with (
                self.subTest(value=value[:40]),
                self.assertRaises(KIMI.KimiDesignerError),
            ):
                KIMI._parse_stream(value)

    def test_request_trace_requires_exact_route_effort_and_empty_tools(self) -> None:
        mutations = (
            {"provider": "anthropic"},
            {"model": "other"},
            {"alias": "kimi-code/k3-256k"},
            {"effort": "high"},
            {"request_extra": {"maxTokens": 1}},
            {"request_extra": {"maxTokens": 32768.0}},
            {"request_extra": {"messageCount": True}},
            {"request_extra": {"temperature": float("nan")}},
            {"request_extra": {"attempt": "2"}},
            {"request_extra": {"turnStep": "0.2"}},
            {"request_extra": {"time": True}},
            {"request_extra": {"droppedCount": 0}},
            {"request_extra": {"messageCount": 2}},
            {"tools": [{"name": "Bash"}]},
            {"extra_requests": 1},
            {"extra_record": {"type": "tool.call", "name": "shell"}},
            {"extra_record": {"type": "retry"}},
            {
                "extra_record": {
                    "type": "metadata",
                    "llm": {"provider": "anthropic"},
                    "tools": [{"name": "Bash"}],
                }
            },
            {
                "extra_record": {
                    "type": "usage.record",
                    "usage": {"compaction": {"dropped": 1}},
                    "time": 1_750_000_000_003,
                }
            },
            {
                "extra_record": {
                    "type": "context.append_loop_event",
                    "event": {"type": "llm.request"},
                    "time": 1_750_000_000_003,
                }
            },
            {
                "extra_record": {
                    "type": "context.append_loop_event",
                    "event": {"type": "provider.switch"},
                    "time": 1_750_000_000_003,
                }
            },
            {
                "extra_record": {
                    "type": "context.append_loop_event",
                    "event": {
                        "type": "tools.set_active_tools",
                        "names": ["Bash"],
                    },
                    "time": 1_750_000_000_003,
                }
            },
            {
                "extra_record": {
                    "type": "context.append_message",
                    "message": {"role": "assistant", "toolCalls": [{"id": "tool"}]},
                    "time": 1_750_000_000_003,
                }
            },
            {"request_extra": {"futureField": True}},
            {"snapshot_extra": {"futureField": True}},
            {"snapshot_extra": {"time": 1.5}},
        )
        for mutation in mutations:
            with (
                self.subTest(mutation=mutation),
                tempfile.TemporaryDirectory() as directory,
                self.assertRaises(KIMI.KimiDesignerError),
            ):
                home = Path(directory)
                self.write_wire(home, **mutation)
                KIMI._attest_request_trace(home)

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            self.write_wire(home)
            result = KIMI._attest_request_trace(home)
        self.assertEqual(
            result,
            {
                "provider": "managed:kimi-code",
                "protocol": "openai",
                "request_provider": "kimi",
                "model": "k3",
                "model_alias": "kimi-code/k3",
                "effort": "max",
                "tools": "none",
            },
        )

    def test_missing_malformed_or_oversized_wire_trace_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            with self.assertRaises(KIMI.KimiDesignerError):
                KIMI._attest_request_trace(home)
            self.write_wire(home)
            wire = next(home.glob("sessions/*/*/agents/main/wire.jsonl"))
            wire.write_bytes(b"\xff")
            with self.assertRaises(KIMI.KimiDesignerError):
                KIMI._attest_request_trace(home)
            wire.write_bytes(b"x" * (KIMI.MAX_WIRE_BYTES + 1))
            with self.assertRaises(KIMI.KimiDesignerError):
                KIMI._attest_request_trace(home)

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            self.write_wire(home)
            wire = next(home.glob("sessions/*/*/agents/main/wire.jsonl"))
            original_lines = wire.read_text(encoding="utf-8").splitlines(keepends=True)
            wire.write_text(
                '{"type":"llm.tools_snapshot","hash":"empty-tools",'
                '"tools":[{"name":"Bash"}],"tools":[]}\n' + "".join(original_lines[1:]),
                encoding="utf-8",
            )
            with self.assertRaises(KIMI.KimiDesignerError):
                KIMI._attest_request_trace(home)

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            self.write_wire(home)
            wire = next(home.glob("sessions/*/*/agents/main/wire.jsonl"))
            lines = wire.read_text(encoding="utf-8").splitlines(keepends=True)
            wire.write_text("".join([lines[1], lines[0], *lines[2:]]), encoding="utf-8")
            with self.assertRaisesRegex(KIMI.KimiDesignerError, "metadata"):
                KIMI._attest_request_trace(home)

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            self.write_wire(home)
            wire = next(home.glob("sessions/*/*/agents/main/wire.jsonl"))
            wire.write_text(
                "".join('{"type":"metadata"}\n' for _ in range(257)),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(KIMI.KimiDesignerError, "unsealed record"):
                KIMI._attest_request_trace(home)

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            self.write_wire(home, request_extra={"temperature": 0.5})
            wire = next(home.glob("sessions/*/*/agents/main/wire.jsonl"))
            wire.write_text(
                wire.read_text(encoding="utf-8").replace("0.5", "1e999"),
                encoding="utf-8",
            )
            with self.assertRaises(KIMI.KimiDesignerError):
                KIMI._attest_request_trace(home)

    @unittest.skipIf(os.name == "nt", "POSIX session-path policy")
    def test_wire_trace_rejects_extra_traces_and_symlinked_parents(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / "home"
            home.mkdir()
            self.write_wire(home)
            extra = (
                home
                / "sessions"
                / "other-workspace"
                / "other-session"
                / "agents"
                / "worker"
                / "wire.jsonl"
            )
            extra.parent.mkdir(parents=True)
            extra.write_text("{}\n", encoding="utf-8")
            with self.assertRaisesRegex(KIMI.KimiDesignerError, "ambiguous"):
                KIMI._read_wire(home)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            sessions = home / "sessions"
            sessions.mkdir(parents=True)
            outside = root / "outside"
            wire = outside / "session" / "agents" / "main" / "wire.jsonl"
            wire.parent.mkdir(parents=True)
            wire.write_text("{}\n", encoding="utf-8")
            (sessions / "workspace").symlink_to(outside, target_is_directory=True)
            with self.assertRaisesRegex(KIMI.KimiDesignerError, "unsafe"):
                KIMI._read_wire(home)

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            self.write_wire(home)
            workspace = home / "sessions" / "workspace"
            workspace.rename(home / "sessions" / ".workspace")
            with self.assertRaisesRegex(KIMI.KimiDesignerError, "hidden"):
                KIMI._read_wire(home)

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            self.write_wire(home)
            wire = next(home.glob("sessions/*/*/agents/main/wire.jsonl"))
            hidden = wire.with_name(".wire.jsonl")
            hidden.write_text("{}\n", encoding="utf-8")
            hidden.chmod(0o600)
            with self.assertRaisesRegex(KIMI.KimiDesignerError, "hidden"):
                KIMI._read_wire(home)

    def test_cli_attestation_requires_exact_version_flags_and_stable_bytes(
        self,
    ) -> None:
        executable = Path(sys.executable).resolve()
        sealed = self.sealed_executable(executable, digest="c" * 64)
        credential = self.sealed_credential()
        valid_help = "\n".join(KIMI._REQUIRED_HELP_CONTROLS).encode()
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            for outputs in (
                [b"0.29.1\n", valid_help],
                [b"0.29.2\n", b"--model <model>\n"],
            ):
                with (
                    self.subTest(outputs=outputs),
                    mock.patch.object(
                        KIMI,
                        "_fingerprint_descriptor",
                        return_value=("c" * 64, (1, 2, 3, 4)),
                    ),
                    mock.patch.object(KIMI, "_run_probe", side_effect=outputs),
                    self.assertRaises(KIMI.KimiDesignerError),
                ):
                    KIMI._attest_cli(
                        sealed,
                        credential=credential,
                        env={},
                        workspace=workspace,
                        control_descriptors=(),
                    )

            with (
                mock.patch.object(
                    KIMI,
                    "_fingerprint_descriptor",
                    side_effect=[
                        ("c" * 64, (1, 2, 3, 4)),
                        ("d" * 64, (1, 2, 3, 4)),
                    ],
                ),
                mock.patch.object(
                    KIMI,
                    "_run_probe",
                    side_effect=[b"0.29.2\n", valid_help],
                ),
                self.assertRaisesRegex(KIMI.KimiDesignerError, "CLI_CHANGED"),
            ):
                KIMI._attest_cli(
                    sealed,
                    credential=credential,
                    env={},
                    workspace=workspace,
                    control_descriptors=(),
                )

    def test_probe_runs_only_from_an_empty_isolated_workspace(self) -> None:
        sealed = self.sealed_executable(Path("/kimi"))
        credential = self.sealed_credential()
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            with mock.patch.object(
                KIMI, "_run_bounded", return_value=(0, b"ok", b"")
            ) as run:
                self.assertEqual(
                    KIMI._run_probe(
                        ["kimi", "--version"],
                        executable=sealed,
                        credential=credential,
                        env={},
                        workspace=workspace,
                        control_descriptors=(),
                    ),
                    b"ok",
                )
            self.assertEqual(run.call_args.kwargs["cwd"], workspace)
            (workspace / "project-config").write_text("unsafe", encoding="utf-8")
            with self.assertRaisesRegex(KIMI.KimiDesignerError, "not empty"):
                KIMI._run_probe(
                    ["kimi", "--version"],
                    executable=sealed,
                    credential=credential,
                    env={},
                    workspace=workspace,
                    control_descriptors=(),
                )

    def test_provider_probe_is_fingerprinted_before_and_after_oauth_access(
        self,
    ) -> None:
        executable = Path(sys.executable).resolve()
        digest = "f" * 64
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = self.source_home(root)
            isolated = root / "isolated"
            isolated.mkdir()
            credential = self.sealed_credential(
                source / "credentials" / "kimi-code.json"
            )
            with KIMI._open_sealed_input(
                KIMI._SEALED_CONFIG.encode(), name="test-config"
            ) as sealed_config:
                KIMI._prepare_isolated_home(credential, sealed_config, isolated)
                sealed = self.sealed_executable(executable, digest=digest)
                with (
                    mock.patch.object(
                        KIMI,
                        "_fingerprint_descriptor",
                        side_effect=[
                            (digest, (1, 2, 3, 4)),
                            ("0" * 64, (1, 2, 3, 4)),
                        ],
                    ),
                    mock.patch.object(
                        KIMI,
                        "_run_probe",
                        return_value=b"{}",
                    ),
                    self.assertRaisesRegex(KIMI.KimiDesignerError, "CLI_CHANGED"),
                ):
                    KIMI._provider_status(
                        sealed,
                        credential=credential,
                        env={},
                        isolated_home=isolated,
                        workspace=root,
                        sealed_config=sealed_config,
                    )

    def test_provider_status_requires_exact_managed_oauth_k3_binding(self) -> None:
        provider_status = {
            "providers": {
                "managed:kimi-code": {
                    "type": "kimi",
                    "apiKey": "",
                    "baseUrl": "https://api.kimi.com/coding/v1",
                    "oauth": {"storage": "file", "key": "oauth/kimi-code"},
                }
            },
            "models": {
                "kimi-code/k3": {
                    "provider": "managed:kimi-code",
                    "model": "k3",
                    "maxContextSize": 1048576,
                    "capabilities": [
                        "thinking",
                        "always_thinking",
                        "image_in",
                        "video_in",
                        "tool_use",
                    ],
                    "displayName": "K3",
                    "supportEfforts": ["low", "high", "max"],
                    "defaultEffort": "high",
                }
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = self.source_home(root)
            isolated = root / "isolated"
            isolated.mkdir()
            credential = self.sealed_credential(
                source / "credentials" / "kimi-code.json"
            )
            with KIMI._open_sealed_input(
                KIMI._SEALED_CONFIG.encode(), name="test-config"
            ) as sealed_config:
                KIMI._prepare_isolated_home(credential, sealed_config, isolated)
                sealed = self.sealed_executable(Path("/kimi"))
                with (
                    mock.patch.object(
                        KIMI,
                        "_fingerprint_descriptor",
                        return_value=(sealed.digest, (1, 2, 3, 4)),
                    ),
                    mock.patch.object(
                        KIMI,
                        "_run_probe",
                        return_value=json.dumps(provider_status).encode(),
                    ),
                ):
                    KIMI._provider_status(
                        sealed,
                        credential=credential,
                        env={},
                        isolated_home=isolated,
                        workspace=root,
                        sealed_config=sealed_config,
                    )

                provider_status["models"]["kimi-code/k3"]["provider"] = "custom"
                with (
                    mock.patch.object(
                        KIMI,
                        "_fingerprint_descriptor",
                        return_value=(sealed.digest, (1, 2, 3, 4)),
                    ),
                    mock.patch.object(
                        KIMI,
                        "_run_probe",
                        return_value=json.dumps(provider_status).encode(),
                    ),
                    self.assertRaisesRegex(KIMI.KimiDesignerError, "managed OAuth"),
                ):
                    KIMI._provider_status(
                        sealed,
                        credential=credential,
                        env={},
                        isolated_home=isolated,
                        workspace=root,
                        sealed_config=sealed_config,
                    )

    def test_isolated_config_binds_k3_to_managed_oauth_without_mutating_user_config(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = self.source_home(root)
            original = (source / "config.toml").read_text(encoding="utf-8")
            isolated = root / "isolated"
            isolated.mkdir()
            credential = self.sealed_credential(
                source / "credentials" / "kimi-code.json"
            )
            with KIMI._open_sealed_input(
                KIMI._SEALED_CONFIG.encode(), name="test-config"
            ) as sealed_config:
                KIMI._prepare_isolated_home(credential, sealed_config, isolated)
                config = isolated / "config.toml"
                self.assertTrue(config.is_symlink())
                self.assertTrue((isolated / "credentials").is_dir())
                self.assertFalse((isolated / "credentials").is_symlink())
                self.assertTrue(
                    (isolated / "credentials" / "kimi-code.json").is_symlink()
                )
                self.assertEqual(
                    (isolated / "credentials" / "..").resolve(), isolated.resolve()
                )
                self.assertEqual(
                    config.read_text(encoding="utf-8"), KIMI._SEALED_CONFIG
                )
                self.assertIn(
                    "/memfd:test-config",
                    os.readlink(sealed_config.projected_path),
                )
                with self.assertRaises(OSError):
                    config.write_text("changed isolated config", encoding="utf-8")
                self.assertEqual(
                    (source / "config.toml").read_text(encoding="utf-8"), original
                )

    def test_open_executable_binds_launch_to_the_attested_descriptor(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            executable = self.executable_copy(Path(directory))
            with KIMI._open_executable(executable) as sealed:
                self.assertEqual(sealed.source, executable)
                self.assertTrue(sealed.launch_path.endswith(f"/{sealed.descriptor}"))
                observed, _ = KIMI._fingerprint_descriptor(sealed.descriptor)
                self.assertEqual(observed, sealed.digest)

            with (
                mock.patch.object(
                    KIMI,
                    "_fingerprint_descriptor",
                    side_effect=[
                        ("a" * 64, (1, 2, 3, 4)),
                        ("b" * 64, (1, 2, 3, 4)),
                    ],
                ),
                self.assertRaisesRegex(KIMI.KimiDesignerError, "CLI_CHANGED"),
                KIMI._open_executable(executable),
            ):
                raise RuntimeError("simulated invocation failure")

    def test_open_executable_uses_an_immutable_memfd_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            executable = self.executable_copy(Path(directory))
            executable.chmod(0o700)
            with KIMI._open_executable(executable) as sealed:
                required = (
                    KIMI.fcntl.F_SEAL_WRITE
                    | KIMI.fcntl.F_SEAL_SHRINK
                    | KIMI.fcntl.F_SEAL_GROW
                    | KIMI.fcntl.F_SEAL_SEAL
                )
                self.assertEqual(
                    KIMI.fcntl.fcntl(sealed.descriptor, KIMI.fcntl.F_GET_SEALS)
                    & required,
                    required,
                )
                with self.assertRaises(OSError):
                    os.write(sealed.descriptor, b"changed")

            executable.chmod(0o720)
            with self.assertRaisesRegex(
                KIMI.KimiDesignerError, "writable by another user"
            ):
                with KIMI._open_executable(executable):
                    self.fail("shared-writable executable was accepted")

    def test_source_file_opens_require_nonblocking_no_follow_flags(self) -> None:
        required = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK

        def reject_executable_after_check(
            path: object, flags: int, *args: object, **kwargs: object
        ) -> int:
            self.assertEqual(flags & required, required)
            raise OSError("stop after flag validation")

        with (
            mock.patch.object(
                KIMI.os, "open", side_effect=reject_executable_after_check
            ),
            self.assertRaises(KIMI.KimiDesignerError),
        ):
            KIMI._open_executable(Path("/kimi")).__enter__()

        real_open = os.open
        with tempfile.TemporaryDirectory() as directory:
            credential = Path(directory) / "credential"

            def reject_credential_after_check(
                path: object, flags: int, *args: object, **kwargs: object
            ) -> int:
                if flags & os.O_DIRECTORY:
                    self.assertTrue(flags & os.O_NOFOLLOW)
                    return real_open(path, flags, *args, **kwargs)
                self.assertEqual(flags & required, required)
                raise OSError("stop after flag validation")

            with (
                mock.patch.object(
                    KIMI.os, "open", side_effect=reject_credential_after_check
                ),
                self.assertRaises(KIMI.KimiDesignerError),
            ):
                KIMI._open_credential(credential, writable=False).__enter__()

    def test_executable_fingerprint_and_snapshot_copy_are_size_bounded(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / "kimi"
            executable.write_bytes(b"x" * 1025)
            executable.chmod(0o700)
            descriptor = os.open(executable, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                with (
                    mock.patch.object(KIMI, "MAX_EXECUTABLE_BYTES", 1024),
                    self.assertRaisesRegex(KIMI.KimiDesignerError, "size limit"),
                ):
                    KIMI._fingerprint_descriptor(descriptor)
            finally:
                os.close(descriptor)

            info = executable.stat()
            identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
            with (
                mock.patch.object(KIMI, "MAX_EXECUTABLE_BYTES", 1024),
                mock.patch.object(
                    KIMI,
                    "_fingerprint_descriptor",
                    return_value=("a" * 64, identity),
                ),
                self.assertRaisesRegex(KIMI.KimiDesignerError, "size limit"),
            ):
                with KIMI._open_executable(executable):
                    self.fail("oversized executable snapshot was accepted")

    def test_status_credential_descriptor_is_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            credential = Path(directory) / "kimi-code.json"
            credential.write_bytes(self.oauth_bytes())
            credential.chmod(0o600)
            with KIMI._open_credential(credential, writable=False) as opened:
                self.assertFalse(opened.writable)
                with self.assertRaises(OSError):
                    os.write(opened.descriptor, b"changed")
                with self.assertRaises(OSError):
                    os.open(opened.projected_path, os.O_RDWR)
                self.assertIn(
                    "/memfd:codex-kimi-oauth", os.readlink(opened.projected_path)
                )
                self.assertNotIn(str(credential), os.readlink(opened.projected_path))
            self.assertEqual(credential.read_bytes(), self.oauth_bytes())

    def test_invoke_credential_source_snapshot_is_sealed_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            credential = Path(directory) / "kimi-code.json"
            credential.write_bytes(self.oauth_bytes())
            credential.chmod(0o600)
            with KIMI._open_credential(credential, writable=True) as opened:
                self.assertTrue(opened.writable)
                required = KIMI._required_seals()
                self.assertEqual(
                    KIMI.fcntl.fcntl(opened.descriptor, KIMI.fcntl.F_GET_SEALS)
                    & required,
                    required,
                )
                with self.assertRaises(OSError):
                    os.write(opened.descriptor, b"changed")
                with self.assertRaises(OSError):
                    os.open(opened.projected_path, os.O_RDWR)
            self.assertEqual(credential.read_bytes(), self.oauth_bytes())

    def test_credential_directory_is_bound_to_the_preopen_source_state(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = self.source_home(Path(directory))
            state = KIMI._source_state(source)
            original = source / "credentials"
            original.rename(source / "credentials-old")
            replacement = source / "credentials"
            replacement.mkdir(mode=0o700)
            credential = replacement / "kimi-code.json"
            credential.write_bytes(self.oauth_bytes("REPLACEMENT-OAUTH"))
            credential.chmod(0o600)
            with self.assertRaisesRegex(
                KIMI.KimiDesignerError, "directory changed before use"
            ):
                with KIMI._open_credential(
                    credential,
                    writable=True,
                    expected_directory_identity=state.credentials_dir,
                ):
                    self.fail("replacement credential directory was accepted")

    def test_stale_refresh_stage_requires_read_only_recovery_and_invoke_cleans_it(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            credential = root / "kimi-code.json"
            original = self.oauth_bytes("ORIGINAL-OAUTH")
            credential.write_bytes(original)
            credential.chmod(0o600)
            stage = root / KIMI._refresh_stage_name(credential.name)
            stage.write_bytes(self.oauth_bytes("STALE-REFRESH"))
            stage.chmod(0o600)
            identity = (root.stat().st_dev, root.stat().st_ino)

            with self.assertRaisesRegex(KIMI.KimiDesignerError, "RECOVERY_REQUIRED"):
                with KIMI._open_credential(
                    credential,
                    writable=False,
                    expected_directory_identity=identity,
                ):
                    self.fail("read-only status recovered credential staging")
            self.assertTrue(stage.exists())

            with KIMI._open_credential(
                credential,
                writable=True,
                expected_directory_identity=identity,
            ):
                self.assertFalse(stage.exists())
            self.assertFalse(stage.exists())
            self.assertEqual(credential.read_bytes(), original)

    def test_writable_invoke_recovers_only_marked_volatile_state(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            stale = parent / f"{KIMI._VOLATILE_TEMP_PREFIX}stale"
            stale.mkdir(mode=0o700)
            marker = stale / KIMI._TEMP_MARKER
            marker.write_bytes(KIMI._TEMP_MARKER_BYTES)
            marker.chmod(0o600)
            (stale / "session-secret").write_text("temporary", encoding="utf-8")
            unowned = parent / f"{KIMI._VOLATILE_TEMP_PREFIX}unowned"
            unowned.mkdir(mode=0o700)

            with mock.patch.object(KIMI, "_volatile_temp_root", return_value=parent):
                KIMI._recover_volatile_state_directories()

            self.assertFalse(stale.exists())
            self.assertTrue(unowned.exists())

    def test_status_uses_marked_volatile_state_and_recovers_crash_leftovers(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            stale = parent / f"{KIMI._VOLATILE_TEMP_PREFIX}stale-status"
            stale.mkdir(mode=0o700)
            marker = stale / KIMI._TEMP_MARKER
            marker.write_bytes(KIMI._TEMP_MARKER_BYTES)
            marker.chmod(0o600)
            (stale / "status-home").mkdir()

            with mock.patch.object(KIMI, "_volatile_temp_root", return_value=parent):
                KIMI._recover_volatile_state_directories()
                with KIMI._open_volatile_state_directory() as active:
                    self.assertTrue((active / KIMI._TEMP_MARKER).is_file())
                    self.assertFalse(stale.exists())
                self.assertFalse(active.exists())

    def test_volatile_marker_is_published_only_after_lifetime_lock(self) -> None:
        real_write_marker = KIMI._write_temp_marker

        def assert_locked(root: Path) -> None:
            descriptor = os.open(
                root,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            )
            try:
                with self.assertRaises(BlockingIOError):
                    KIMI.fcntl.flock(
                        descriptor,
                        KIMI.fcntl.LOCK_EX | KIMI.fcntl.LOCK_NB,
                    )
            finally:
                os.close(descriptor)
            real_write_marker(root)

        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(
                KIMI, "_volatile_temp_root", return_value=Path(directory)
            ),
            mock.patch.object(
                KIMI,
                "_write_temp_marker",
                side_effect=assert_locked,
            ),
            KIMI._open_volatile_state_directory() as active,
        ):
            self.assertTrue((active / KIMI._TEMP_MARKER).is_file())

    def test_packet_reader_requires_eof_before_deadline_and_bounds_size(self) -> None:
        read_descriptor, write_descriptor = os.pipe()
        try:
            os.write(write_descriptor, b"bounded packet")
            with self.assertRaisesRegex(KIMI.KimiDesignerError, "timed out"):
                KIMI._read_packet(descriptor=read_descriptor, timeout=0.02)
        finally:
            os.close(write_descriptor)
            os.close(read_descriptor)

        with tempfile.TemporaryFile() as packet:
            packet.write(b"x" * (KIMI.MAX_PACKET_BYTES + 1))
            packet.seek(0)
            with self.assertRaisesRegex(KIMI.KimiDesignerError, "sealed limit"):
                KIMI._read_packet(descriptor=packet.fileno(), timeout=1)

        with tempfile.TemporaryFile() as packet:
            packet.write(b"complete packet")
            packet.seek(0)
            self.assertEqual(
                KIMI._read_packet(descriptor=packet.fileno(), timeout=1),
                "complete packet",
            )

    def test_invoke_commits_only_a_valid_isolated_oauth_refresh(self) -> None:
        refreshed = self.oauth_bytes("REFRESHED-OAUTH")

        def run(
            command: list[str],
            *,
            executable: object,
            credential: object,
            env: dict[str, str],
            cwd: Path,
            control_descriptors: tuple[int, ...],
        ) -> tuple[int, bytes, bytes]:
            isolated = Path(env["KIMI_CODE_HOME"])
            self.write_wire(isolated)
            projected = isolated / "credentials" / "kimi-code.json"
            projected.unlink()
            projected.write_bytes(refreshed)
            projected.chmod(0o600)
            return 0, self.stream(), b""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = self.source_home(root)
            executable = Path(sys.executable).resolve()
            sealed = self.sealed_executable(executable)
            with (
                mock.patch.object(
                    KIMI, "resolve_kimi", return_value=(executable, source)
                ),
                mock.patch.object(
                    KIMI, "_open_executable", return_value=nullcontext(sealed)
                ),
                mock.patch.object(KIMI, "_attest_cli", return_value="a" * 64),
                mock.patch.object(KIMI, "_provider_status"),
                mock.patch.object(KIMI, "_run_kimi", side_effect=run),
            ):
                KIMI.invoke("bounded")
            self.assertEqual(
                json.loads(
                    (source / "credentials" / "kimi-code.json").read_text("utf-8")
                )["access_token"],
                "REFRESHED-OAUTH",
            )

    def test_invoke_revalidates_live_oauth_after_probes_before_model_call(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = self.source_home(root)
            executable = Path(sys.executable).resolve()
            sealed = self.sealed_executable(executable)

            def replace_after_probe(*args: object, **kwargs: object) -> None:
                replacement = source / "credentials" / "replacement.json"
                replacement.write_bytes(self.oauth_bytes("CONCURRENT-OAUTH"))
                replacement.chmod(0o600)
                os.replace(
                    replacement,
                    source / "credentials" / "kimi-code.json",
                )

            with (
                mock.patch.object(
                    KIMI, "resolve_kimi", return_value=(executable, source)
                ),
                mock.patch.object(
                    KIMI, "_open_executable", return_value=nullcontext(sealed)
                ),
                mock.patch.object(KIMI, "_attest_cli", return_value="a" * 64),
                mock.patch.object(
                    KIMI, "_provider_status", side_effect=replace_after_probe
                ),
                mock.patch.object(KIMI, "_run_kimi") as run_kimi,
                self.assertRaisesRegex(KIMI.KimiDesignerError, "changed"),
            ):
                KIMI.invoke("bounded")
            run_kimi.assert_not_called()

    def test_refresh_exchange_preserves_a_concurrent_source_replacement(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            credential_path = root / "kimi-code.json"
            original = self.oauth_bytes("ORIGINAL-OAUTH")
            concurrent = self.oauth_bytes("CONCURRENT-OAUTH")
            credential_path.write_bytes(original)
            credential_path.chmod(0o600)
            source_descriptor = os.open(credential_path, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                opened = os.fstat(source_descriptor)
                credential = KIMI._Credential(
                    source=credential_path,
                    source_descriptor=source_descriptor,
                    descriptor=-1,
                    projected_path="/proc/self/fd/-1",
                    source_identity=(
                        opened.st_dev,
                        opened.st_ino,
                        opened.st_size,
                        opened.st_mtime_ns,
                    ),
                    source_digest=KIMI.hashlib.sha256(original).hexdigest(),
                    directory_identity=(root.stat().st_dev, root.stat().st_ino),
                    writable=True,
                )
                real_exchange = KIMI._rename_exchange
                calls = 0

                def exchange_with_race(
                    source_directory: int,
                    source_name: str,
                    target_directory: int,
                    target_name: str,
                ) -> None:
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        concurrent_path = root / "concurrent.json"
                        concurrent_path.write_bytes(concurrent)
                        concurrent_path.chmod(0o600)
                        os.replace(concurrent_path, credential_path)
                    real_exchange(
                        source_directory,
                        source_name,
                        target_directory,
                        target_name,
                    )

                with (
                    mock.patch.object(
                        KIMI, "_rename_exchange", side_effect=exchange_with_race
                    ),
                    self.assertRaisesRegex(KIMI.KimiDesignerError, "changed"),
                ):
                    KIMI._commit_credential(
                        credential, self.oauth_bytes("ADAPTER-REFRESH")
                    )
            finally:
                os.close(source_descriptor)

            persisted = json.loads(credential_path.read_text("utf-8"))
            self.assertEqual(persisted["access_token"], "CONCURRENT-OAUTH")
            self.assertEqual(calls, 2)
            self.assertEqual(
                [path.name for path in root.iterdir()], [credential_path.name]
            )

    def test_refresh_exchange_cleans_displaced_source_after_a_late_race(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            credential_path = root / "kimi-code.json"
            original = self.oauth_bytes("ORIGINAL-OAUTH")
            concurrent = self.oauth_bytes("LATE-CONCURRENT-OAUTH")
            credential_path.write_bytes(original)
            credential_path.chmod(0o600)
            source_descriptor = os.open(credential_path, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                opened = os.fstat(source_descriptor)
                credential = KIMI._Credential(
                    source=credential_path,
                    source_descriptor=source_descriptor,
                    descriptor=-1,
                    projected_path="/proc/self/fd/-1",
                    source_identity=(
                        opened.st_dev,
                        opened.st_ino,
                        opened.st_size,
                        opened.st_mtime_ns,
                    ),
                    source_digest=KIMI.hashlib.sha256(original).hexdigest(),
                    directory_identity=(root.stat().st_dev, root.stat().st_ino),
                    writable=True,
                )
                real_safe_regular = KIMI._safe_regular
                raced = False

                def safe_regular_with_late_race(
                    path: Path, *, private: bool
                ) -> os.stat_result:
                    nonlocal raced
                    if path == credential_path and not raced:
                        raced = True
                        concurrent_path = root / "late-concurrent.json"
                        concurrent_path.write_bytes(concurrent)
                        concurrent_path.chmod(0o600)
                        os.replace(concurrent_path, credential_path)
                    return real_safe_regular(path, private=private)

                with (
                    mock.patch.object(
                        KIMI, "_safe_regular", side_effect=safe_regular_with_late_race
                    ),
                    self.assertRaisesRegex(KIMI.KimiDesignerError, "changed"),
                ):
                    KIMI._commit_credential(
                        credential, self.oauth_bytes("ADAPTER-REFRESH")
                    )
            finally:
                os.close(source_descriptor)

            persisted = json.loads(credential_path.read_text("utf-8"))
            self.assertEqual(persisted["access_token"], "LATE-CONCURRENT-OAUTH")
            self.assertTrue(raced)
            self.assertEqual(
                [path.name for path in root.iterdir()], [credential_path.name]
            )

    def test_refresh_exchange_rolls_back_displaced_source_content_drift(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            credential_path = root / "kimi-code.json"
            original = self.oauth_bytes("ORIGINAL-OAUTH")
            concurrent = self.oauth_bytes("TAMPERED-OAUTH")
            self.assertEqual(len(concurrent), len(original))
            credential_path.write_bytes(original)
            credential_path.chmod(0o600)
            source_descriptor = os.open(credential_path, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                opened = os.fstat(source_descriptor)
                credential = KIMI._Credential(
                    source=credential_path,
                    source_descriptor=source_descriptor,
                    descriptor=-1,
                    projected_path="/proc/self/fd/-1",
                    source_identity=(
                        opened.st_dev,
                        opened.st_ino,
                        opened.st_size,
                        opened.st_mtime_ns,
                    ),
                    source_digest=KIMI.hashlib.sha256(original).hexdigest(),
                    directory_identity=(root.stat().st_dev, root.stat().st_ino),
                    writable=True,
                )
                real_exchange = KIMI._rename_exchange
                calls = 0

                def exchange_with_content_race(
                    source_directory: int,
                    source_name: str,
                    target_directory: int,
                    target_name: str,
                ) -> None:
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        credential_path.write_bytes(concurrent)
                        os.utime(
                            credential_path,
                            ns=(opened.st_atime_ns, opened.st_mtime_ns),
                        )
                    real_exchange(
                        source_directory,
                        source_name,
                        target_directory,
                        target_name,
                    )

                with (
                    mock.patch.object(
                        KIMI, "_rename_exchange", side_effect=exchange_with_content_race
                    ),
                    self.assertRaisesRegex(KIMI.KimiDesignerError, "changed"),
                ):
                    KIMI._commit_credential(
                        credential, self.oauth_bytes("ADAPTER-REFRESH")
                    )
            finally:
                os.close(source_descriptor)

            persisted = json.loads(credential_path.read_text("utf-8"))
            self.assertEqual(persisted["access_token"], "TAMPERED-OAUTH")
            self.assertEqual(calls, 2)
            self.assertEqual(
                [path.name for path in root.iterdir()], [credential_path.name]
            )

    def test_descriptor_support_is_required_before_user_home_or_oauth_access(
        self,
    ) -> None:
        with (
            mock.patch.object(
                KIMI, "_descriptor_root", side_effect=KIMI.KimiDesignerError("no fd")
            ),
            mock.patch.object(KIMI, "_canonical_user_home") as user_home,
            self.assertRaisesRegex(KIMI.KimiDesignerError, "no fd"),
        ):
            KIMI.resolve_kimi()
        user_home.assert_not_called()

    def test_volatile_recovery_precedes_user_home_and_cli_resolution(self) -> None:
        with (
            mock.patch.object(KIMI, "_recover_volatile_state_directories") as recover,
            mock.patch.object(
                KIMI,
                "_canonical_user_home",
                side_effect=KIMI.KimiDesignerError("missing home or CLI"),
            ),
            self.assertRaisesRegex(KIMI.KimiDesignerError, "missing home or CLI"),
        ):
            KIMI.resolve_kimi()
        recover.assert_called_once_with()

    def test_pidfd_support_is_required_before_user_home_or_oauth_access(self) -> None:
        with (
            mock.patch.object(
                KIMI.os,
                "pidfd_open",
                side_effect=OSError("pidfd unavailable"),
            ),
            mock.patch.object(KIMI, "_canonical_user_home") as user_home,
            self.assertRaisesRegex(KIMI.KimiDesignerError, "parent-lifetime"),
        ):
            KIMI.resolve_kimi()
        user_home.assert_not_called()

    def test_atomic_refresh_publication_is_required_on_oauth_filesystem(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = self.source_home(Path(directory))
            executable = Path(sys.executable).resolve()
            with (
                mock.patch.object(
                    KIMI, "resolve_kimi", return_value=(executable, source)
                ),
                mock.patch.object(
                    KIMI,
                    "_attest_rename_exchange",
                    side_effect=KIMI.KimiDesignerError("no atomic OAuth exchange"),
                ) as attest,
                mock.patch.object(KIMI, "_source_state") as source_state,
                self.assertRaisesRegex(KIMI.KimiDesignerError, "atomic OAuth"),
            ):
                KIMI.invoke("bounded")
            attest.assert_called_once_with(source / "credentials")
            source_state.assert_not_called()

    def test_subprocess_capture_is_bounded_grouped_and_timeout_redacts_argv(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            executable_path = self.executable_copy(root)
            credential_path = root / "credential.json"
            credential_path.write_bytes(self.oauth_bytes())
            credential_path.chmod(0o600)
            with (
                KIMI._open_executable(executable_path) as executable,
                KIMI._open_credential(credential_path, writable=True) as credential,
            ):
                with self.assertRaisesRegex(KIMI.KimiDesignerError, "sealed limit"):
                    KIMI._run_bounded(
                        [
                            str(executable_path),
                            "-c",
                            "import sys; sys.stdout.buffer.write(b'x' * 131072)",
                        ],
                        executable=executable,
                        credential=credential,
                        env=dict(os.environ),
                        cwd=None,
                        timeout=5,
                        stdout_limit=1024,
                        stderr_limit=1024,
                    )

                secret_packet = "PRIVATE-DESIGN-PACKET"
                try:
                    KIMI._run_bounded(
                        [
                            str(executable_path),
                            "-c",
                            "import time; time.sleep(1)",
                            "--prompt",
                            secret_packet,
                        ],
                        executable=executable,
                        credential=credential,
                        env=dict(os.environ),
                        cwd=None,
                        timeout=0.01,
                        stdout_limit=1024,
                        stderr_limit=1024,
                    )
                except KIMI.KimiDesignerError as exc:
                    rendered = "".join(traceback.format_exception(exc))
                else:
                    self.fail("expected the bounded process to time out")
                self.assertNotIn(secret_packet, rendered)

        process = mock.Mock()
        process.stdout = mock.Mock()
        process.stderr = mock.Mock()
        process.stdout.read.return_value = b""
        process.stderr.read.return_value = b""
        process.poll.return_value = 0
        process.returncode = 0
        process.pid = 12345
        sealed = self.sealed_executable(Path("/kimi"))
        credential = self.sealed_credential()
        with (
            mock.patch.object(KIMI.subprocess, "Popen", return_value=process) as popen,
            mock.patch.object(
                KIMI, "_process_exited_without_reaping", return_value=True
            ),
            mock.patch.object(KIMI.os, "killpg") as killpg,
        ):
            KIMI._run_bounded(
                ["kimi", "--version"],
                executable=sealed,
                credential=credential,
                env={},
                cwd=None,
                timeout=1,
                stdout_limit=1024,
                stderr_limit=1024,
            )
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        self.assertTrue(callable(popen.call_args.kwargs["preexec_fn"]))
        self.assertEqual(
            popen.call_args.kwargs["pass_fds"][:2],
            (sealed.descriptor, credential.descriptor),
        )
        self.assertEqual(len(popen.call_args.kwargs["pass_fds"]), 3)
        self.assertIsInstance(popen.call_args.kwargs["pass_fds"][-1], int)
        self.assertEqual(popen.call_args.args[0][0], sealed.launch_path)
        killpg.assert_called_once_with(process.pid, KIMI.signal.SIGKILL)
        process.kill.assert_called()

    def test_subprocess_group_is_cleaned_on_keyboard_interrupt(self) -> None:
        process = mock.Mock()
        process.stdout = mock.Mock()
        process.stderr = mock.Mock()
        process.stdout.read.return_value = b""
        process.stderr.read.return_value = b""
        process.poll.side_effect = KeyboardInterrupt
        process.pid = 12345
        sealed = self.sealed_executable(Path("/kimi"))
        credential = self.sealed_credential()
        with (
            mock.patch.object(KIMI.subprocess, "Popen", return_value=process),
            mock.patch.object(
                KIMI,
                "_process_exited_without_reaping",
                side_effect=KeyboardInterrupt,
            ),
            mock.patch.object(KIMI.os, "killpg") as killpg,
            self.assertRaises(KeyboardInterrupt),
        ):
            KIMI._run_bounded(
                ["kimi", "--version"],
                executable=sealed,
                credential=credential,
                env={},
                cwd=None,
                timeout=1,
                stdout_limit=1024,
                stderr_limit=1024,
            )
        killpg.assert_called_once_with(process.pid, KIMI.signal.SIGKILL)
        process.kill.assert_called_once_with()
        process.wait.assert_called()

    def test_process_observation_does_not_reap_before_group_cleanup(self) -> None:
        process = mock.Mock(pid=12345)
        observed = mock.Mock(si_pid=process.pid)
        with mock.patch.object(KIMI.os, "waitid", return_value=observed) as waitid:
            self.assertTrue(KIMI._process_exited_without_reaping(process))
        waitid.assert_called_once_with(
            KIMI.os.P_PID,
            process.pid,
            KIMI.os.WEXITED | KIMI.os.WNOHANG | KIMI.os.WNOWAIT,
        )

    def test_non_posix_host_fails_closed_before_resolving_credentials(self) -> None:
        with (
            mock.patch.object(KIMI.os, "name", "nt"),
            self.assertRaisesRegex(KIMI.KimiDesignerError, "Linux"),
        ):
            KIMI.resolve_kimi()

    @unittest.skipIf(os.name == "nt", "POSIX symlink policy")
    def test_resolver_rejects_symlinked_executable(self) -> None:
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(KIMI, "_canonical_user_home") as canonical_home,
            self.assertRaisesRegex(KIMI.KimiDesignerError, "unsafe"),
        ):
            root = Path(directory)
            binary = root / ".kimi-code" / "bin" / "kimi"
            binary.parent.mkdir(parents=True)
            binary.symlink_to(Path(sys.executable).resolve())
            canonical_home.return_value = root
            KIMI.resolve_kimi()

    def test_oauth_permissions_missing_files_and_source_drift_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = self.source_home(root)
            state = KIMI._source_state(source)
            original = source / "credentials"
            moved = source / "credentials-old"
            original.rename(moved)
            (source / "credentials").mkdir(mode=0o700)
            credential = source / "credentials" / "kimi-code.json"
            credential.write_text("replacement", encoding="utf-8")
            credential.chmod(0o600)
            with self.assertRaisesRegex(
                KIMI.KimiDesignerError, "OAuth directory changed"
            ):
                KIMI._verify_source_state(source, state)

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / ".kimi-code"
            source.mkdir()
            (source / "config.toml").write_text("config\n", encoding="utf-8")
            with self.assertRaises(KIMI.KimiDesignerError):
                KIMI._source_state(source)

    def test_prompt_limits_nonzero_exit_and_cli_change_withhold_sensitive_output(
        self,
    ) -> None:
        with self.assertRaises(KIMI.KimiDesignerError):
            KIMI.invoke("")
        with self.assertRaises(KIMI.KimiDesignerError):
            KIMI.invoke("x" * (KIMI.MAX_PACKET_BYTES + 1))
        with (
            mock.patch.object(KIMI, "resolve_kimi") as resolve,
            self.assertRaisesRegex(KIMI.KimiDesignerError, "NUL"),
        ):
            KIMI.invoke("unsafe\x00packet")
        resolve.assert_not_called()

        secret = "SECRET-PROVIDER-ERROR"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = self.source_home(root, secret=secret)
            executable = Path(sys.executable).resolve()
            sealed = self.sealed_executable(executable, digest="e" * 64)
            with (
                mock.patch.object(
                    KIMI, "resolve_kimi", return_value=(executable, source)
                ),
                mock.patch.object(
                    KIMI, "_open_executable", return_value=nullcontext(sealed)
                ),
                mock.patch.object(KIMI, "_attest_cli", return_value="e" * 64),
                mock.patch.object(KIMI, "_provider_status"),
                mock.patch.object(
                    KIMI,
                    "_run_kimi",
                    return_value=(7, b"", secret.encode()),
                ),
                self.assertRaises(KIMI.KimiDesignerError) as failure,
            ):
                KIMI.invoke("bounded")
            self.assertNotIn(secret, str(failure.exception))

    def test_minimal_environment_drops_ambient_credentials_routes_and_proxies(
        self,
    ) -> None:
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.dict(
                os.environ,
                {
                    "HOME": "/attacker/home",
                    "KIMI_MODEL_NAME": "other",
                    "KIMI_MODEL_API_KEY": "secret",
                    "OPENAI_API_KEY": "secret",
                    "HTTPS_PROXY": "https://proxy.invalid",
                    "SSL_CERT_FILE": "/attacker/ca",
                    "LANG": "C.UTF-8",
                },
                clear=True,
            ),
        ):
            root = Path(directory)
            with mock.patch("pwd.getpwuid") as user:
                user.return_value.pw_name = "canonical-user"
                env = KIMI._minimal_environment(
                    isolated_home=root / "os",
                    isolated_kimi_home=root / "kimi",
                    model_call=True,
                )
        self.assertEqual(env["KIMI_MODEL_THINKING_EFFORT"], "max")
        self.assertEqual(env["KIMI_CODE_HOME"], str(root / "kimi"))
        self.assertEqual(env["TMPDIR"], str(root / "os" / "tmp"))
        self.assertEqual(env["TMP"], str(root / "os" / "tmp"))
        self.assertEqual(env["TEMP"], str(root / "os" / "tmp"))
        for name in (
            "KIMI_MODEL_NAME",
            "KIMI_MODEL_API_KEY",
            "OPENAI_API_KEY",
            "HTTPS_PROXY",
            "SSL_CERT_FILE",
        ):
            self.assertNotIn(name, env)


if __name__ == "__main__":
    unittest.main()
