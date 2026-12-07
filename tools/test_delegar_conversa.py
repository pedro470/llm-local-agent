"""Modo conversa (05/12/2026): protocolo de arquivos entre tools/arquiteto_mcp.py (executor) e tools/delegar.py
(arquiteto). Sem GPU: a ferramenta perguntar roda numa thread e a resposta entra por conversa_responder."""

import importlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

# Isola os testes: nada vai para logs/ do repositório nem chama a CLI do OpenCode (antes de importar o delegar).
os.environ.setdefault("DELEGAR_LOG_DIR", tempfile.mkdtemp(prefix="delegar-test-"))
os.environ.setdefault("DELEGAR_SEM_EXPORT", "1")

import tools.delegar as delegar


def _load_arquiteto(conv: Path, espera: int = 10, maximo: int = 2):
    env = {"DELEGAR_CONVERSA_DIR": str(conv), "DELEGAR_ESPERA_S": str(espera), "DELEGAR_MAX_PERGUNTAS": str(maximo)}
    with mock.patch.dict(os.environ, env):
        sys.modules.pop("tools.arquiteto_mcp", None)
        return importlib.import_module("tools.arquiteto_mcp")


def _wait_pending(conv: Path, timeout: float = 5) -> dict | None:
    t0 = time.time()
    while time.time() - t0 < timeout:
        q = delegar.conversa_pendente(conv)
        if q:
            return q
        time.sleep(0.1)
    return None


class TestProtocolo(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conv = Path(self.tmp.name) / "c1"

    def tearDown(self):
        self.tmp.cleanup()

    def test_resposta_volta_como_resultado_da_ferramenta(self):
        a = _load_arquiteto(self.conv)
        out = {}
        t = threading.Thread(target=lambda: out.update(r=a.perguntar("nome?", ["dobro", "duplo"], "duplo")))
        t.start()
        q = _wait_pending(self.conv)
        self.assertEqual(q["n"], 1)
        self.assertEqual(q["opcoes"], ["dobro", "duplo"])
        self.assertIn("entregue", delegar.conversa_responder(self.conv, "duplo"))
        t.join(10)
        self.assertTrue(out["r"].startswith("Resposta do arquiteto: duplo"))
        self.assertIsNone(delegar.conversa_pendente(self.conv))
        resumo = delegar.conversa_resumo(self.conv)
        self.assertEqual(resumo[0]["resposta"], "duplo")
        self.assertIsNotNone(resumo[0]["espera_s"])

    def test_sem_resposta_manda_bloquear_em_vez_de_adivinhar(self):
        a = _load_arquiteto(self.conv, espera=1)
        r = a.perguntar("dúvida?")
        self.assertIn("BLOQUEADO", r)
        self.assertIsNone(delegar.conversa_pendente(self.conv))  # o pendente sai mesmo sem resposta

    def test_limite_de_perguntas(self):
        a = _load_arquiteto(self.conv, espera=1, maximo=1)
        a.perguntar("primeira?")
        self.assertIn("Limite de 1", a.perguntar("segunda?"))

    def test_responder_sem_pendente_e_resposta_vazia(self):
        self.assertTrue(delegar.conversa_responder(self.conv, "x").startswith("ERRO"))
        a = _load_arquiteto(self.conv)
        t = threading.Thread(target=lambda: a.perguntar("q?"))
        t.start()
        _wait_pending(self.conv)
        self.assertTrue(delegar.conversa_responder(self.conv, "   ").startswith("ERRO"))
        delegar.conversa_responder(self.conv, "ok")
        t.join(10)

    def test_id_invalido(self):
        with self.assertRaises(delegar.DelegarError):
            delegar.conversa_dir("../fora")

    def test_config_injetada_liga_so_o_servidor_arquiteto(self):
        env = delegar.conversa_env(self.conv)
        cfg = json.loads(env["OPENCODE_CONFIG_CONTENT"])
        srv = cfg["mcp"]["servers"]["arquiteto"]
        self.assertFalse(srv["codemode"])
        self.assertGreater(srv["timeout"], delegar.CONV_ESPERA_S * 1000)
        self.assertEqual(srv["environment"]["DELEGAR_CONVERSA_DIR"], str(self.conv))
        self.assertLess(delegar.CONV_ESPERA_S, 900)  # sleep-idle do roteador


class TestEsperar(unittest.TestCase):
    def test_sai_com_10_na_pergunta_e_0_no_fim(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(delegar, "CONV_DIR", Path(tmp)):
            conv = delegar.conversa_dir("c2")
            conv.mkdir()
            (conv / "pergunta-1.json").write_text(json.dumps({"n": 1, "pergunta": "q?", "quando": "2026-12-05T00:00:00"}),
                                                  encoding="utf-8")
            (conv / "pendente").write_text("1", encoding="utf-8")
            self.assertEqual(delegar.esperar_pergunta("c2", 5), 10)
            (conv / "pendente").unlink()
            (conv / "fim").write_text("x", encoding="utf-8")
            self.assertEqual(delegar.esperar_pergunta("c2", 5), 0)


class TestReusoDeId(unittest.TestCase):
    def test_id_ja_usado_e_recusado(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(delegar, "CONV_DIR", Path(tmp)):
            conv = delegar.conversa_dir("usada")
            conv.mkdir()
            (conv / "pergunta-1.json").write_text("{}", encoding="utf-8")
            spec = "# T\n\n## Arquivos\n- alterar: x.py\n"
            with self.assertRaises(delegar.DelegarError) as e:
                delegar.delegate(spec, delegar.HOME_REPO, conversa="usada")
            self.assertIn("já foi usada", str(e.exception))


class TestMcpArquiteto(unittest.TestCase):
    """O caminho do arquiteto pelo MCP: status volta na hora com a pergunta e responder a entrega."""

    def test_status_pergunta_responder_relatorio(self):
        import asyncio

        import tools.delegar_mcp as dm

        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)

            def fake_delegate(spec, workdir, verify, session, model, title, timeout, on_state, lock_tests, conversa):
                conv = dm.core.conversa_dir(conversa)  # o MCP importa o núcleo como `delegar`, outro módulo
                conv.mkdir(parents=True)
                q = {"n": 1, "pergunta": "qual nome?", "opcoes": ["a", "b"], "recomendacao": "a",
                     "quando": "2026-12-05T00:00:00"}
                (conv / "pergunta-1.json").write_text(json.dumps(q), encoding="utf-8")
                (conv / "pendente").write_text("1", encoding="utf-8")
                on_state("pergunta", {"pergunta": q})
                t0 = time.time()
                while not (conv / "resposta-1.json").exists() and time.time() - t0 < 10:
                    time.sleep(0.1)
                (conv / "pendente").unlink()
                on_state("executando", {"pergunta": None})
                return {"resposta": json.loads((conv / "resposta-1.json").read_text(encoding="utf-8"))["resposta"]}

            with mock.patch.object(dm.core, "CONV_DIR", tmp / "conv"), mock.patch.object(dm, "JOBS", tmp / "jobs"), \
                    mock.patch.object(dm.core, "delegate", fake_delegate), \
                    mock.patch.object(dm.core, "format_report", lambda r: f"RELATORIO resposta={r['resposta']}"):
                out = dm.delegar("# T\n\n## Arquivos\n- alterar: x.py\n", pasta=str(delegar.HOME_REPO), conversa=True)
                job = out.split()[1]
                st = asyncio.run(dm.status(job, aguardar_segundos=10))
                self.assertIn("PERGUNTA 1", st)
                self.assertIn("responder(job_id=", st)
                self.assertIn("entregue", dm.responder(job, "use a"))
                self.assertNotIn("PERGUNTA 1", asyncio.run(dm.status(job, aguardar_segundos=0)))  # não repete
                fim = asyncio.run(dm.status(job, aguardar_segundos=10))
                self.assertIn("RELATORIO resposta=use a", fim)

    def test_responder_recusa_job_sem_conversa(self):
        import tools.delegar_mcp as dm

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(dm, "JOBS", Path(tmp)):
            dm._save({"id": "abc123", "state": "executando", "created": time.time(), "workdir": "x"})
            self.assertIn("não está em modo conversa", dm.responder("abc123", "oi"))


if __name__ == "__main__":
    unittest.main()
