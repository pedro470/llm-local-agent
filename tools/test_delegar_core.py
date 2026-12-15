"""Contrato das funções puras e do fluxo v4 (worktree, EOL, auditoria de testes, laço) de tools/delegar.py."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# Isola os testes: nada vai para logs/ do repositório nem chama a CLI do OpenCode (antes de importar o delegar).
os.environ.setdefault("DELEGAR_LOG_DIR", tempfile.mkdtemp(prefix="delegar-test-"))
os.environ.setdefault("DELEGAR_SEM_EXPORT", "1")

import tools.delegar as delegar
from tools.delegar import (
    _apply_delta_to_root,
    _audit_original_tests,
    _capture_lf_files,
    _create_worktree,
    _is_test_file,
    _normalize_crlf_regressions,
    _remove_worktree,
    _sync_dirty_to_worktree,
    changed_files,
    parse_status,
    snapshot,
)


def _init_repo(tmp: Path) -> Path:
    repo = tmp / "repo"
    repo.mkdir()
    for args in (
        ["init", "-b", "main"],
        ["config", "user.email", "test@local"],
        ["config", "user.name", "Test"],
        ["config", "core.autocrlf", "false"],
    ):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    (repo / "app.py").write_bytes(b"def soma(a, b):\n    return a + b\n")
    (repo / "test_app.py").write_bytes(
        b"from app import soma\nassert soma(2, 2) == 4\n"
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    return repo


class TestParseStatus(unittest.TestCase):
    def test_report_normal(self):
        text = "STATUS: OK\nARQUIVOS: a.py, b.py\nVERIFICACAO: passou\nNOTAS: sem mais"
        self.assertEqual(parse_status(text), "OK")

    def test_two_status_lines_take_last(self):
        text = "STATUS: BLOQUEADO\npergunta ao arquiteto...\nSTATUS: FALHOU"
        self.assertEqual(parse_status(text), "FALHOU")

    def test_lowercase_status(self):
        self.assertEqual(parse_status("status: ok"), "ok")

    def test_empty_text(self):
        self.assertEqual(parse_status(""), "SEM RELATÓRIO")

    def test_no_status_line(self):
        self.assertEqual(parse_status("feito\nsem linha de status aqui\nok"), "SEM RELATÓRIO")

    def test_leading_spaces_and_trailing_stripped(self):
        text = "  STATUS:    FALHOU   \nNOTAS: x"
        self.assertEqual(parse_status(text), "FALHOU")


class TestChangedFiles(unittest.TestCase):
    def test_new_file(self):
        self.assertEqual(changed_files({}, {"a.py": "h1"}), ["a.py"])

    def test_dirty_before_and_changed(self):
        self.assertEqual(changed_files({"a.py": "h1"}, {"a.py": "h2"}), ["a.py"])

    def test_dirty_before_and_untouched(self):
        # mesmo hash nos dois lados: o executor não mexeu, não aparece
        self.assertEqual(changed_files({"a.py": "h1"}, {"a.py": "h1"}), [])

    def test_dirty_before_reverted(self):
        # sujo antes e sumiu de after: o executor reverteu para o estado do repositório
        self.assertEqual(changed_files({"a.py": "h1"}, {}), ["a.py"])

    def test_order_modified_then_removed_sorted(self):
        before = {"z.py": "1", "m.py": "2", "r.py": "3"}
        after = {"b.py": "9", "z.py": "novo", "a.py": "novo"}
        # mudados/novos ordenados (after) primeiro, depois os removidos ordenados
        self.assertEqual(changed_files(before, after), ["a.py", "b.py", "z.py", "m.py", "r.py"])

    def test_empty_both(self):
        self.assertEqual(changed_files({}, {}), [])


class TestWorktreeAndEol(unittest.TestCase):
    def test_worktree_dirty_sync_and_clean_apply(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td))
            # Suja um arquivo antes da delegação
            (repo / "app.py").write_bytes(b"def soma(a, b):\n    return a + b + 0\n")
            before = snapshot(repo)
            wt = _create_worktree(repo, "ut1")
            try:
                _sync_dirty_to_worktree(repo, wt, before)
                self.assertEqual((wt / "app.py").read_bytes(), (repo / "app.py").read_bytes())
                wt_before = snapshot(wt)
                # Executor altera app.py e cria novo.py
                (wt / "app.py").write_bytes(b"def soma(a, b):\n    return a + b + 1\n")
                (wt / "novo.py").write_bytes(b"X = 1\n")
                files = changed_files(wt_before, snapshot(wt))
                self.assertEqual(files, ["app.py", "novo.py"])
                conflicts = _apply_delta_to_root(repo, wt, files, before)
                self.assertEqual(conflicts, [])
                self.assertEqual((repo / "app.py").read_bytes(), b"def soma(a, b):\n    return a + b + 1\n")
                self.assertEqual((repo / "novo.py").read_bytes(), b"X = 1\n")
            finally:
                _remove_worktree(repo, wt)
            self.assertFalse(wt.exists())

    def test_apply_detects_concurrent_conflict(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td))
            before = snapshot(repo)
            wt = _create_worktree(repo, "ut2")
            try:
                (wt / "app.py").write_bytes(b"executor\n")
                # Edição concorrente no repo principal enquanto o executor rodava
                (repo / "app.py").write_bytes(b"humano\n")
                conflicts = _apply_delta_to_root(repo, wt, ["app.py"], before)
                self.assertEqual(conflicts, ["app.py"])
                # Repo principal não foi sobrescrito
                self.assertEqual((repo / "app.py").read_bytes(), b"humano\n")
            finally:
                _remove_worktree(repo, wt)

    def test_eol_guard_normalizes_lf_regression_only(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td))
            (repo / "win.txt").write_bytes(b"a\r\nb\r\n")
            (repo / "bin.dat").write_bytes(b"\x00\x01\r\n")
            lf_before = _capture_lf_files(repo)
            self.assertIn("app.py", lf_before)
            self.assertNotIn("win.txt", lf_before)
            self.assertNotIn("bin.dat", lf_before)
            # Simula script Python no Windows reescrevendo app.py com CRLF
            (repo / "app.py").write_bytes(b"def soma(a, b):\r\n    return a + b\r\n")
            norm = _normalize_crlf_regressions(repo, ["app.py", "win.txt", "bin.dat"], lf_before)
            self.assertEqual(norm, ["app.py"])
            self.assertNotIn(b"\r\n", (repo / "app.py").read_bytes())
            self.assertIn(b"\r\n", (repo / "win.txt").read_bytes())


class TestOriginalTestAudit(unittest.TestCase):
    def test_is_test_file_heuristics(self):
        self.assertTrue(_is_test_file("test_app.py"))
        self.assertTrue(_is_test_file("front/test/show.test.mjs"))
        self.assertTrue(_is_test_file("src/foo.spec.ts"))
        self.assertTrue(_is_test_file("tests/helper.py"))
        self.assertFalse(_is_test_file("front/jogo/show.mjs"))
        self.assertFalse(_is_test_file("tools/delegar.py"))

    def test_audit_reruns_baseline_and_restores_executor_test(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td))
            before = snapshot(repo)
            wt = _create_worktree(repo, "ut3")
            try:
                # Executor quebra soma() e "ajusta" o teste para passar
                (wt / "app.py").write_bytes(b"def soma(a, b):\n    return 5\n")
                (wt / "test_app.py").write_bytes(b"from app import soma\nassert soma(2, 2) == 5\n")
                verify = f'"{sys.executable}" test_app.py'
                audit = _audit_original_tests(repo, wt, ["app.py", "test_app.py"], before, verify)
                self.assertIsNotNone(audit)
                self.assertEqual(audit["modified_tests"][0]["path"], "test_app.py")
                self.assertEqual(audit["baseline_verify"]["exit"], 1)
                # Arquivo de teste do executor foi restaurado no worktree após a auditoria
                self.assertIn(b"== 5", (wt / "test_app.py").read_bytes())
            finally:
                _remove_worktree(repo, wt)


class TestDelegateV4EndToEnd(unittest.TestCase):
    def _fake_info(self) -> dict:
        return {
            "session": "ses_test",
            "texts": ["STATUS: OK\nARQUIVOS: app.py\nVERIFICACAO: passou\nNOTAS: ok"],
            "events": {},
            "tools": {"bash": 3},
            "tokens": {"input": 10, "output": 10, "reasoning": 5},
            "steps": 3,
            "timeout": False,
            "exit": 0,
            "loop": None,
            "seconds": 1.0,
        }

    def test_delegate_clean_oos_and_lock_tests(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td))
            spec = "## Arquivos\n- alterar: app.py\n- alterar: test_app.py\n"
            verify = f'"{sys.executable}" test_app.py'

            def fake_exec_tamper(_msg, wt, *_a, **_kw):
                (wt / "app.py").write_bytes(b"def soma(a, b):\n    return 5\n")
                (wt / "test_app.py").write_bytes(b"from app import soma\nassert soma(2, 2) == 5\n")
                return self._fake_info()

            with mock.patch.object(delegar, "ALLOWED_ROOTS", [Path(td).resolve()]), \
                 mock.patch.object(delegar, "preflight", return_value=repo.resolve()), \
                 mock.patch.object(delegar, "run_executor", side_effect=fake_exec_tamper):
                # Com lock_tests=True: bloqueia, preserva worktree e não altera repo
                r_lock = delegar.delegate(spec, repo, verify=verify, lock_tests=True)
                self.assertTrue(r_lock["tests_locked_failed"])
                self.assertIsNotNone(r_lock["worktree_preserved"])
                self.assertIn(b"a + b", (repo / "app.py").read_bytes())
                _remove_worktree(repo, Path(r_lock["worktree_preserved"]))

                # Com lock_tests=False: aplica no repo, remove worktree e inclui auditoria
                r_warn = delegar.delegate(spec, repo, verify=verify, lock_tests=False)
                self.assertFalse(r_warn["tests_locked_failed"])
                self.assertIsNone(r_warn["worktree_preserved"])
                self.assertIn(b"return 5", (repo / "app.py").read_bytes())
                self.assertIn("AUDITORIA DE TESTES ORIGINAIS", delegar.format_report(r_warn))

    def test_loop_detector_allows_shell_edits_between_repeated_tests(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td))
            raw_log = Path(td) / "raw.jsonl"
            # Simula 4 chamadas idênticas de `node --test` com uma edição real em disco antes da 4ª
            ev_test = json.dumps({
                "type": "tool_use",
                "sessionID": "ses_1",
                "part": {"tool": "bash", "state": {"status": "completed", "input": {"command": "node --test"}}},
            }) + "\n"

            class FakeProc:
                pid = 12345
                returncode = 0

                def __init__(self):
                    self.killed = False
                    self.stdout = self._gen()

                def _gen(self):
                    yield ev_test
                    yield ev_test
                    yield ev_test
                    # Antes da 4ª chamada idêntica, o modelo editou o arquivo via shell
                    (repo / "app.py").write_bytes(b"def soma(a, b):\n    return a + b + 2\n")
                    yield ev_test

                def kill(self):
                    self.killed = True

                def wait(self, timeout=None):
                    return 0

                def poll(self):
                    return 0

            proc = FakeProc()
            real_popen = subprocess.Popen

            def fake_popen(cmd, *a, **kw):
                if isinstance(cmd, list) and cmd and cmd[0] == "git":
                    return real_popen(cmd, *a, **kw)
                return proc

            with mock.patch.object(delegar.subprocess, "Popen", side_effect=fake_popen):
                info = delegar.run_executor("msg", repo, "m", "t", None, 60, raw_log)
            self.assertIsNone(info["loop"])
            self.assertFalse(proc.killed)


class TestTravaDeRaciocinio(unittest.TestCase):
    """01/12/2026: passo sem nenhuma ação por mais de stall_s -> mata, retoma a sessão pedindo a dúvida."""

    def test_run_status_com_trava(self):
        base = {"timeout": False, "loop": None, "stall": "500 s num passo sem nenhuma ação"}
        self.assertEqual(delegar.run_status({**base, "unblock": {"status": "BLOQUEADO", "stall": None}}, "x"),
                         "BLOQUEADO")
        self.assertEqual(delegar.run_status({**base, "unblock": {"status": "OK", "stall": None}}, "x"), "OK")
        self.assertEqual(delegar.run_status({**base, "unblock": {"status": "OK", "stall": "de novo"}}, "x"),
                         "TRAVOU")
        self.assertEqual(delegar.run_status({**base, "unblock": {"status": "SEM RELATÓRIO"}}, "x"), "TRAVOU")
        self.assertEqual(delegar.run_status(base, "OK"), "TRAVOU")  # sem sessão para retomar
        self.assertEqual(delegar.run_status({**base, "timeout": True}, "OK"), "TIMEOUT")
        self.assertEqual(delegar.run_status({"timeout": False, "loop": None, "stall": None}, "OK"), "OK")

    def test_vigia_mata_passo_parado(self):
        with tempfile.TemporaryDirectory() as td:
            raw_log = Path(td) / "raw.jsonl"
            ev = json.dumps({"type": "step_start", "sessionID": "ses_t", "part": {}}) + "\n"

            class FakeProc:
                pid = 999999
                returncode = None

                def __init__(self):
                    self.killed = False
                    self.stdout = self._gen()

                def _gen(self):
                    yield ev                      # um evento e depois silêncio (raciocínio longo)
                    for _ in range(100):          # até 10 s; o vigia deve matar em ~1-3 s
                        if self.killed:
                            return
                        import time as _t
                        _t.sleep(0.1)

                def kill(self):
                    self.killed = True
                    self.returncode = -9

                def wait(self, timeout=None):
                    return self.returncode

                def poll(self):
                    return self.returncode

            proc = FakeProc()
            with mock.patch.object(delegar.subprocess, "Popen", return_value=proc), \
                 mock.patch.object(delegar, "_kill_tree", side_effect=lambda p: p.kill()):
                info = delegar.run_executor("msg", Path(td), "m", "t", None, 60, raw_log, stall_s=1)
            self.assertTrue(proc.killed)
            self.assertIsNotNone(info["stall"])
            self.assertEqual(info["session"], "ses_t")
            self.assertFalse(info["timeout"])

    def test_delegate_destrava_e_devolve_bloqueado(self):
        from collections import Counter
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td))
            calls = []

            def fake_exec(msg, wt, model, title, session, timeout, raw_log, **kw):
                calls.append({"msg": msg, "session": session, "title": title, "stall_s": kw.get("stall_s")})
                info = {"session": "ses_trava", "events": {}, "steps": 2, "timeout": False, "exit": 0,
                        "loop": None, "seconds": 500.0, "stall": None,
                        "tokens": Counter(input=10, output=900), "tools": Counter(read=2), "texts": []}
                if len(calls) == 1:
                    info["stall"] = "481 s num passo sem nenhuma ação"
                else:
                    info["seconds"] = 20.0
                    info["texts"] = ["STATUS: BLOQUEADO\nARQUIVOS:\nVERIFICACAO: não rodada\n"
                                     "NOTAS: Mudo os dados do teste do clímax ou o critério do grupo?"]
                return info

            with mock.patch.object(delegar, "ALLOWED_ROOTS", [Path(td).resolve()]), \
                 mock.patch.object(delegar, "preflight", return_value=repo.resolve()), \
                 mock.patch.object(delegar, "run_executor", side_effect=fake_exec):
                r = delegar.delegate("## Arquivos\n- alterar: app.py\n", repo, stall_s=480)
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1]["session"], "ses_trava")          # retomou a MESMA sessão
            self.assertIn("480 segundos", calls[1]["msg"])
            self.assertTrue(calls[1]["title"].endswith("-destravar"))
            self.assertEqual(r["status"], "BLOQUEADO")
            self.assertEqual(r["unblock"]["status"], "BLOQUEADO")
            self.assertEqual(r["seconds"], 520.0)
            self.assertEqual(r["steps"], 4)
            rep = delegar.format_report(r)
            self.assertIn("TRAVA:", rep)
            self.assertIn("--session ses_trava", rep)
            self.assertIn("clímax", rep)


class TestMelhoriasWindowsEEscopo(unittest.TestCase):
    def test_parse_scope_virgulas_e_h1(self):
        spec = (
            "# Arquivos\n"
            "- alterar: `worker/alinhador.py`, worker/test/test_alinhador.py (corrige v5, deriva)\n"
            "- criar: front/nova.mjs, front/css/nova.css\n"
        )
        self.assertEqual(
            delegar.parse_scope(spec),
            [
                "worker/alinhador.py",
                "worker/test/test_alinhador.py",
                "front/nova.mjs",
                "front/css/nova.css",
            ],
        )

    def test_run_verify_resolve_venv_do_repo_e_spawn_error(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            wt = Path(td) / "wt"
            (repo / ".venv" / "Scripts").mkdir(parents=True)
            (wt).mkdir(parents=True)
            (repo / ".venv" / "pyvenv.cfg").write_text(
                f"home = {Path(sys.base_prefix)}\ninclude-system-site-packages = false\n",
                encoding="utf-8",
            )
            exe_alvo = repo / ".venv" / "Scripts" / "python.exe"
            shutil.copy2(sys.executable, exe_alvo)
            (wt / "check.py").write_text("import sys; sys.exit(0)\n", encoding="utf-8")

            res = delegar.run_verify(r".\.venv\Scripts\python.exe check.py", wt, root=repo)
            self.assertEqual(res["exit"], 0, res)
            self.assertFalse(res["spawn_error"])

            err = delegar.run_verify(r".\.venv\Scripts\nao_existe.exe check.py", wt, root=wt)
            self.assertEqual(err["exit"], -1)
            self.assertTrue(err["spawn_error"])

    def test_audit_spawn_error_nao_trava_nem_finge_falha_de_teste(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td))
            spec = "## Arquivos\n- alterar: app.py, test_app.py\n"

            def fake_exec_edit(_msg, wt, *_a, **_kw):
                (wt / "app.py").write_bytes(b"def soma(a, b):\n    return a + b\n")
                (wt / "test_app.py").write_bytes(b"from app import soma\nassert soma(2, 2) == 4  # editado\n")
                return {
                    "session": "ses_spawn",
                    "texts": ["STATUS: OK\nARQUIVOS: app.py, test_app.py\nVERIFICACAO: ok\nNOTAS: ok"],
                    "events": {},
                    "tools": {"edit": 2},
                    "tokens": {"input": 10, "output": 10, "reasoning": 0},
                    "steps": 2,
                    "timeout": False,
                    "exit": 0,
                    "loop": None,
                    "seconds": 1.0,
                }

            with mock.patch.object(delegar, "ALLOWED_ROOTS", [Path(td).resolve()]), \
                 mock.patch.object(delegar, "preflight", return_value=repo.resolve()), \
                 mock.patch.object(delegar, "run_executor", side_effect=fake_exec_edit):
                r = delegar.delegate(
                    spec,
                    repo,
                    verify=".venv/Scripts/executavel_inexistente.exe test_app.py",
                    lock_tests=True,
                )
            # trava ligada e linha de base que não rodou: na dúvida não aplica (06/12, revisão do diff do Gemini)
            self.assertTrue(r["tests_locked_failed"])
            self.assertIsNotNone(r["worktree_preserved"])
            self.assertNotIn(b"# editado", (repo / "test_app.py").read_bytes())
            self.assertTrue(any("erro de spawn" in w for w in r["warnings"]))
            self.assertEqual(r["status"], "OK (VERIFICAÇÃO NÃO RODOU)")
            rep = delegar.format_report(r)
            self.assertIn("ERRO AO EXECUTAR COMANDO", rep)
            _remove_worktree(repo, Path(r["worktree_preserved"]))

    def test_delegar_mcp_max_wait_e_granularidade(self):
        tools_dir = str(Path(__file__).resolve().parent)
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        import delegar_mcp
        self.assertLessEqual(delegar_mcp.MAX_WAIT, 120)
        ins = delegar_mcp.mcp.instructions
        for trecho in ("ESCOPO E CONTEXTO", "1 a 3 arquivos", "256K", "## Se houver conflito",
                       "estado de partida", "conversa=True", "sessao=", "diagnostico"):
            self.assertIn(trecho, ins)
        self.assertNotIn("linhas exatas", ins)  # contraria a skill: o executor acha as linhas com grep
        self.assertNotIn("contrato exato", ins)


class TestAjustes20261206(unittest.TestCase):
    """Ajustes da análise do uso real de 06/12 (logs/delegar-uso-real-20261206/RESULTADO.md)."""

    def test_track_context_conta_compactacao_e_pico(self):
        info = {}
        for ctx in (7_630, 41_256, 110_176, 11_420, 50_000, 102_738):  # o Erro 3 de 06/12
            delegar._track_context(info, ctx)
        self.assertEqual(info["ctx_peak"], 110_176)
        self.assertEqual(info["compactions"], 1)
        info2 = {}
        for ctx in (20_000, 8_000, 9_000):  # queda abaixo do mínimo não é compactação
            delegar._track_context(info2, ctx)
        self.assertEqual(info2.get("compactions", 0), 0)

    def test_with_verify(self):
        self.assertEqual(delegar.with_verify("OK", {"exit": 0}), "OK")
        self.assertEqual(delegar.with_verify("OK", {"exit": 1}), "OK (VERIFICAÇÃO FALHOU)")
        self.assertEqual(delegar.with_verify("OK", {"exit": -1, "spawn_error": True}),
                         "OK (VERIFICAÇÃO NÃO RODOU)")
        self.assertEqual(delegar.with_verify("BLOQUEADO", {"exit": 1}), "BLOQUEADO")
        self.assertEqual(delegar.with_verify("OK", None), "OK")

    def test_parse_scope_e_anotacoes_e_crase(self):
        spec = ("## Arquivos\n"
                "- alterar: `a.py` (função `x`, linhas 10-20), `b.py` e `c/d.mjs` — só a função `foo`\n"
                "- criar: e.py e f.py; g.py\n")
        self.assertEqual(delegar.parse_scope(spec), ["a.py", "b.py", "c/d.mjs", "e.py", "f.py", "g.py"])

    def test_escopo_largo_avisa(self):
        spec = "## Arquivos\n- alterar: `a.py`, `b.py`, `c.py`, `d.py`, `e.py`\n"
        _, warnings = delegar.resolve_scope(spec, None, False)
        self.assertTrue(any("escopo com 5 arquivos" in w for w in warnings))

    def test_shell_resolve_venv_relativo_do_repo(self):
        with tempfile.TemporaryDirectory() as td:
            repo, wt = Path(td) / "repo", Path(td) / "wt"
            (repo / ".venv" / "Scripts").mkdir(parents=True)
            wt.mkdir()
            exe = repo / ".venv" / "Scripts" / "py.cmd"
            exe.write_text("@echo off\r\nexit /b 0\r\n", encoding="utf-8")
            cmd = r".venv\Scripts\py.cmd ok && echo fim"
            self.assertEqual(delegar._resolve_shell_cmd(cmd, wt, repo), f"{exe} ok && echo fim")
            (wt / "node").mkdir()  # pasta com o nome do programa não é o programa
            self.assertEqual(delegar._resolve_verify_exe("node", wt, repo), "node")
            if sys.platform == "win32":
                res = delegar.run_verify(cmd, wt, root=repo)
                self.assertEqual(res["exit"], 0, res)
                err = delegar.run_verify(r".venv\Scripts\nao_existe.cmd && echo fim", wt, root=repo)
                self.assertTrue(err["spawn_error"], err)

    def test_especificacao_em_arquivo_no_worktree(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td))
            spec = "## Arquivos\n- alterar: app.py\n\nDobre a soma."
            seen = {}

            def fake_exec(msg, wt, *_a, **_kw):
                f = wt / delegar.SPEC_FILE
                seen["arquivo"] = f.read_text(encoding="utf-8") if f.is_file() else None
                seen["msg"] = msg
                (wt / "app.py").write_bytes(b"def soma(a, b):\n    return 2 * (a + b)\n")
                return {"session": "ses_x", "texts": ["STATUS: OK\nARQUIVOS: app.py\nVERIFICACAO: ok\nNOTAS: -"],
                        "events": {}, "tools": {"edit": 1}, "tokens": {"input": 5, "output": 5},
                        "steps": 2, "timeout": False, "exit": 0, "loop": None, "seconds": 1.0,
                        "ctx_peak": 60_000, "compactions": 1, "retries": 0}

            with mock.patch.object(delegar, "ALLOWED_ROOTS", [Path(td).resolve()]), \
                 mock.patch.object(delegar, "preflight", return_value=repo.resolve()), \
                 mock.patch.object(delegar, "run_executor", side_effect=fake_exec):
                r = delegar.delegate(spec, repo)
            self.assertIn("Dobre a soma.", seen["arquivo"])
            self.assertIn(delegar.SPEC_FILE, seen["msg"])
            self.assertEqual(r["files"], ["app.py"])  # a cópia da especificação não conta como mudança
            self.assertEqual(r["out_of_scope"], [])
            self.assertFalse((repo / ".delegar").exists())
            self.assertEqual((r["ctx_peak"], r["compactions"]), (60_000, 1))
            rep = delegar.format_report(r)
            self.assertIn("pico de 60000", rep)
            self.assertIn("1 compactação", rep)
            last = (delegar.LOG_DIR / "delegar.jsonl").read_text(encoding="utf-8").splitlines()[-1]
            self.assertEqual(json.loads(last)["compactions"], 1)

    def test_diagnose_de_sessao_exportada(self):
        def asst(ctx_in, cache, out, parts, finish="tool-calls"):
            return {"type": "assistant", "finish": finish, "time": {"created": 0, "completed": 2000},
                    "tokens": {"input": ctx_in, "output": out, "cache": {"read": cache}}, "content": parts}
        read_all = {"type": "tool", "name": "read", "state": {"status": "completed", "input": {"path": "s.py"}}}
        read_part = {"type": "tool", "name": "read",
                     "state": {"status": "completed", "input": {"path": "s.py", "offset": 10, "limit": 5}}}
        edit = {"type": "tool", "name": "edit", "state": {"status": "completed", "input": {"filePath": "s.py"}}}
        export = {"messages": [
            {"type": "user", "content": [{"type": "text", "text": "faça X"}]},
            asst(5_000, 0, 50, [{"type": "reasoning", "text": "pensando"}, read_all]),
            asst(2_000, 100_000, 60, [read_part]),
            {"type": "compaction", "summary": "resumo"},
            asst(9_000, 3_000, 40, [edit]),
            asst(100, 11_000, 1, [], finish="stop"),
        ]}
        out = delegar.diagnose(export)
        self.assertIn("pico de contexto: 102000", out)
        self.assertIn("compactações: 1", out)
        self.assertIn("1 inteiras, 1 por trecho", out)
        self.assertIn("a primeira no passo 3", out)
        self.assertIn("TERMINOU SEM TEXTO", out)
        self.assertIn("read s.py (INTEIRO)", out)
        self.assertIn("read s.py:10-14", out)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "x.sessao.json"
            p.write_text(json.dumps(export), encoding="utf-8")
            self.assertEqual(delegar.diagnose_target(str(Path(td) / "x.jsonl")), out)

    def test_mcp_registra_chamadas_e_diagnostico(self):
        tools_dir = str(Path(__file__).resolve().parent)
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        import delegar_mcp as dm
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(dm, "CALLS", Path(td) / "calls.jsonl"), mock.patch.object(dm, "JOBS", Path(td)):
            job = {"id": "abc123", "state": "concluido", "created": 0.0, "updated": 0.0, "model": "m",
                   "report": "r", "workdir": td, "result": {},
                   "events": [{"t": 1.0, "state": "executando", "pid": 9}]}
            dm._save(job)
            out = dm.diagnostico("abc123")
            self.assertIn("+    1.0 s  executando (pid 9)", out)
            lines = [json.loads(x) for x in (Path(td) / "calls.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual([e["event"] for e in lines], ["inicio", "fim"])
            self.assertEqual(lines[0]["args"], {"alvo": "abc123"})
            self.assertEqual(lines[1]["result"], out)
            self.assertIn("ERRO", dm.diagnostico("naoexiste1"))


class TestRadiance20261207(unittest.TestCase):
    """07/12: o padrão é o Radiance (porta 8000); os presets do router seguem como llama-local/<preset>."""

    def test_resolve_model(self):
        self.assertEqual(delegar.resolve_model(None), "radiance/qwen4-35b")
        self.assertEqual(delegar.resolve_model("qwen#low"), "radiance/qwen4-35b#low")
        # 14/12: o Inkling saiu do llama.cpp e foi para o Radiance.
        self.assertEqual(delegar.resolve_model("abl"), "radiance/inkling2-mini-abl")
        self.assertEqual(delegar.resolve_model("abl#low"), "radiance/inkling2-mini-abl#low")
        self.assertEqual(delegar.resolve_model("radiance/qwen4-35b"), "radiance/qwen4-35b")
        self.assertEqual(delegar.resolve_model("inkling"), "radiance/inkling2-mini-abl")
        self.assertEqual(delegar.resolve_model("gemma4-26b-heretic-q6"), "llama-local/gemma4-26b-heretic-q6")

    def test_server_check_escolhe_o_servidor_do_modelo(self):
        with mock.patch.object(delegar, "troca_ok", return_value=False), \
                mock.patch.object(delegar, "radiance_ok", return_value=True), \
                mock.patch.object(delegar, "router_ok", return_value=False):
            delegar.server_check("radiance/qwen4-35b#high")  # não levanta: o router não importa
            with self.assertRaisesRegex(delegar.DelegarError, "stop-radiance"):
                delegar.server_check("llama-local/gemma4-26b-heretic-q6")
        with mock.patch.object(delegar, "troca_ok", return_value=False), \
                mock.patch.object(delegar, "radiance_ok", return_value=False):
            with self.assertRaisesRegex(delegar.DelegarError, "start-radiance"):
                delegar.server_check(delegar.DEFAULT_MODEL)

    def test_server_check_com_troca_no_ar_aceita_qualquer_modelo(self):
        # 07/12: com o troca (porta 8090) no ar, ele liga o servidor certo; nenhum dos dois precisa estar de pé.
        with mock.patch.object(delegar, "troca_ok", return_value=True), \
                mock.patch.object(delegar, "radiance_ok", return_value=False), \
                mock.patch.object(delegar, "router_ok", return_value=False):
            delegar.server_check("llama-local/gemma4-26b-heretic-q6")
            delegar.server_check(delegar.DEFAULT_MODEL)

    def test_radiance_ok_aceita_modelo_descarregado(self):
        # Ocioso, o /health responde 503; o /v1/models responde 200 e é o que conta.
        resp = mock.MagicMock(status=200)
        resp.__enter__.return_value = resp
        with mock.patch.object(delegar.urllib.request, "urlopen", return_value=resp) as u:
            self.assertTrue(delegar.radiance_ok())
            self.assertTrue(u.call_args[0][0].endswith("/v1/models"))


if __name__ == "__main__":
    unittest.main()
