"""Rode na pasta do projeto: python3 -m unittest discover -s tests"""
import hashlib
import hmac
import http.client
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RAIZ)
import quadro as qa  # noqa: E402

USUARIO, AGENTE = qa.Ator("user", "Pessoa Teste"), qa.Ator("agent", "Robô")
SENHA, SEGREDO = "senha-bem-comprida", "segredo-de-teste"


class Destino:
    """Destino falso do webhook, só em 127.0.0.1."""

    def __init__(self):
        self.recebidos, self.respostas = [], []
        dono = self

        class R(BaseHTTPRequestHandler):
            def do_POST(self):
                corpo = self.rfile.read(int(self.headers["Content-Length"]))
                dono.recebidos.append((dict((k.lower(), v) for k, v in self.headers.items()), corpo))
                codigo = dono.respostas.pop(0) if dono.respostas else 202
                self.send_response(codigo)
                if codigo == 302:
                    self.send_header("Location", "/outro")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass

        self.http = HTTPServer(("127.0.0.1", 0), R)
        self.url = f"http://127.0.0.1:{self.http.server_port}/gancho"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def fechar(self):
        self.http.shutdown()
        self.http.server_close()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.q = qa.Quadro(os.path.join(self.tmp.name, "data"))

    def conectar(self):
        self.destino = Destino()
        self.addCleanup(self.destino.fechar)
        self.q.salvar_ajustes({"webhook_url": self.destino.url, "webhook_secret": SEGREDO})

    def esvaziar(self):
        while self.q.entregar_proxima():
            pass

    def vencer(self):
        with self.q.gravar() as c:
            c.execute("UPDATE deliveries SET next_at=0 WHERE status='pending'")

    def tipos(self):
        return [e["type"] for e in reversed(self.q.entregas())]


class Avisos(Base):
    def test_assinatura_vale_para_os_bytes_exatos(self):
        self.conectar()
        card = self.q.criar(USUARIO, {"title": "Ação já ✓"})
        self.q.mover(USUARIO, card["id"], "a_fazer")
        self.esvaziar()
        cab, corpo = self.destino.recebidos[0]
        momento, entrega = cab["x-openbot-timestamp"], cab["x-openbot-delivery-id"]
        esperado = hmac.new(SEGREDO.encode(), f"{momento}.{entrega}.".encode() + corpo, hashlib.sha256).hexdigest()
        self.assertEqual(cab["x-openbot-signature"], "sha256=" + esperado)
        self.assertRegex(entrega, r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
        self.assertLess(abs(time.time() - int(momento)), 5)
        dados = json.loads(corpo)
        self.assertEqual(set(dados), {"type", "occurredAt", "data"})
        self.assertEqual(dados["type"], "card.ready")
        self.assertEqual(dados["data"], {"card_id": card["id"], "board_id": 1, "parent_card_id": None,
                                         "title": "Ação já ✓", "author": "Pessoa Teste"})

    def test_repete_com_mesmo_id_e_horario_novo(self):
        self.conectar()
        self.destino.respostas = [503, 504, 202]
        card = self.q.criar(USUARIO, {"title": "x"})
        self.q.comentar(USUARIO, card["id"], "oi")
        real = time.time
        esperas = []
        try:
            for n in range(3):
                qa.time.time = lambda n=n: real() + n * 1000
                self.assertTrue(self.q.entregar_proxima())
                e = self.q.entregas()[0]
                if e["status"] == "pending":
                    esperas.append(e["next_at"] - qa.time.time())
                    self.assertFalse(self.q.entregar_proxima(), "não pode repetir antes da hora")
        finally:
            qa.time.time = real
        self.assertEqual(self.q.entregas()[0]["status"], "delivered")
        self.assertLess(esperas[0], esperas[1])
        cabs = [c for c, _ in self.destino.recebidos]
        self.assertEqual(len({c["x-openbot-delivery-id"] for c in cabs}), 1)
        self.assertEqual(len({c["x-openbot-timestamp"] for c in cabs}), 3)
        self.assertEqual(len({b for _, b in self.destino.recebidos}), 1)

    def test_repeticao_tem_limite(self):
        self.conectar()
        self.destino.respostas = [503] * 50
        self.q.testar_webhook(USUARIO)
        for _ in range(30):
            self.vencer()
            self.q.entregar_proxima()
        self.assertEqual(len(self.destino.recebidos), len(qa.ESPERAS) + 1)
        self.assertEqual(self.q.entregas()[0]["status"], "failed")

    def test_erros_definitivos_nao_repetem_e_dao_para_reenviar(self):
        self.conectar()
        for codigo in (400, 401, 404, 413, 302):
            self.destino.recebidos.clear()
            self.destino.respostas = [codigo]
            self.q.testar_webhook(USUARIO)
            self.vencer()
            self.esvaziar()
            e = self.q.entregas()[0]
            self.assertEqual((e["status"], e["http_status"], len(self.destino.recebidos)), ("failed", codigo, 1))
            self.assertIn(str(codigo), e["error"])
        self.q.reenviar(e["id"])
        self.destino.respostas = [200]
        self.esvaziar()
        self.assertEqual(self.q.entregas()[0]["status"], "delivered")
        self.assertEqual(self.destino.recebidos[0][0]["x-openbot-delivery-id"],
                         self.destino.recebidos[1][0]["x-openbot-delivery-id"])

    def test_destino_desligado_fica_na_fila_do_banco(self):
        self.conectar()
        self.q.salvar_ajustes({"webhook_url": "http://127.0.0.1:1/x"})
        self.q.testar_webhook(USUARIO)
        self.q.entregar_proxima()
        e = qa.Quadro(self.q.pasta).entregas()[0]
        self.assertEqual((e["status"], e["attempts"]), ("pending", 1))
        self.assertIn("recusou a conexão", e["error"])

    def test_sem_conexao_mostra_falha_e_ping_sem_card(self):
        card = self.q.criar(USUARIO, {"title": "x"})
        self.q.mandar(USUARIO, card["id"])
        self.assertEqual(self.q.entregas()[0]["status"], "failed")
        self.conectar()
        self.q.testar_webhook(USUARIO)
        self.esvaziar()
        dados = json.loads(self.destino.recebidos[0][1])["data"]
        self.assertIsNone(dados["card_id"])
        self.assertIsNone(dados["board_id"])

    def test_agente_nunca_avisa(self):
        self.conectar()
        card = self.q.criar(AGENTE, {"title": "x", "column": "a_fazer"})
        self.q.mover(AGENTE, card["id"], "fazendo")
        self.q.mover(AGENTE, card["id"], "a_fazer")
        self.q.comentar(AGENTE, card["id"], "pronto")
        self.q.mandar(AGENTE, card["id"])
        self.assertEqual(self.q.entregas(), [])

    def test_so_tres_acoes_do_usuario_avisam(self):
        self.conectar()
        i = self.q.criar(USUARIO, {"title": "x", "column": "a_fazer"})["id"]
        self.q.editar(USUARIO, i, {"title": "y"})
        self.q.mover(USUARIO, i, "a_fazer", 0)
        self.q.arquivar(USUARIO, i, True)
        self.q.arquivar(USUARIO, i, False)
        self.assertEqual(self.tipos(), [])
        self.q.mandar(USUARIO, i)
        self.q.mover(USUARIO, i, "fazendo")
        self.q.mover(USUARIO, i, "a_fazer")
        self.q.comentar(USUARIO, i, "oi")
        self.assertEqual(self.tipos(), ["card.ready", "card.ready", "comment.created"])


class SubQuadros(Base):
    def setUp(self):
        super().setUp()
        self.conectar()
        self.sub = self.q.criar_quadro("Lattes")["id"]
        self.pai = self.q.criar(USUARIO, {"title": "Lattes da Fulana"})["id"]

    def test_item_e_card_sao_a_mesma_coisa_e_nada_avisa(self):
        self.q.novos_itens(USUARIO, self.pai, ["Artigos", "Cursos"])
        self.q.mudar_item(USUARIO, self.pai, 1, feito=True)
        card = self.q.ligar(USUARIO, self.pai, self.sub)
        self.assertEqual([(x["title"], x["column"]) for x in card["items"]],
                         [("Artigos", "feito"), ("Cursos", "a_fazer")])
        novo = self.q.novos_itens(USUARIO, self.pai, ["Bancas"])[0]
        filho = self.q.mostrar(novo["card_id"])
        self.assertEqual((filho["board_id"], filho["column"], filho["parent_card_id"], filho["parent_title"]),
                         (self.sub, "a_fazer", self.pai, "Lattes da Fulana"))
        self.q.mudar_item(USUARIO, self.pai, novo["id"], feito=True)
        self.assertEqual(self.q.mostrar(novo["id"])["column"], "feito")
        self.q.mudar_item(USUARIO, self.pai, novo["id"], feito=False)
        self.assertEqual(self.q.mostrar(novo["id"])["column"], "a_fazer")
        self.assertEqual(self.tipos(), [])
        self.q.mover(USUARIO, novo["id"], "feito")
        self.assertTrue(self.q.itens(self.pai)[2]["done"])
        self.q.mover(USUARIO, novo["id"], "a_fazer")
        self.esvaziar()
        dados = json.loads(self.destino.recebidos[0][1])["data"]
        self.assertEqual((dados["board_id"], dados["parent_card_id"]), (self.sub, self.pai))

    def test_progresso_e_principal_parado(self):
        self.q.ligar(USUARIO, self.pai, self.sub)
        a, b = (x["id"] for x in self.q.novos_itens(USUARIO, self.pai, ["a", "b"]))
        self.q.novos_itens(USUARIO, a, [f"Certificado {n}" for n in range(100)])
        self.q.mudar_item(USUARIO, a, 1, feito=True)
        self.q.mover(AGENTE, a, "aguardando")
        card = self.q.listar()[0]
        self.assertEqual((card["items_done"], card["items_total"], card["items_waiting"]), (0, 2, 1))
        sub = {x["id"]: x for x in self.q.listar(board=self.sub)}
        self.assertEqual((sub[a]["items_done"], sub[a]["items_total"]), (1, 100))
        self.q.mover(AGENTE, a, "feito")
        self.q.mover(AGENTE, b, "feito")
        card = self.q.listar()[0]
        self.assertEqual((card["items_done"], card["column"]), (2, "ideias"))

    def test_varios_principais_no_mesmo_quadro(self):
        outro = self.q.criar(USUARIO, {"title": "Lattes do Beltrano"})["id"]
        for p in (self.pai, outro):
            self.q.ligar(USUARIO, p, self.sub)
            self.q.novos_itens(USUARIO, p, ["Artigos"])
        self.assertEqual(len(self.q.listar(board=self.sub)), 2)
        self.assertEqual([x["parent_card_id"] for x in self.q.listar(board=self.sub, pai=outro)], [outro])
        self.assertEqual(len(self.q.ligados(self.sub)), 2)

    def test_um_nivel_so(self):
        self.q.ligar(USUARIO, self.pai, self.sub)
        filho = self.q.novos_itens(USUARIO, self.pai, ["a"])[0]["id"]
        teses = self.q.criar_quadro("Teses")["id"]
        for acao in (lambda: self.q.ligar(USUARIO, filho, teses),
                     lambda: self.q.ligar(USUARIO, self.pai, teses),
                     lambda: self.q.ligar(USUARIO, self.pai, 1),
                     lambda: self.q.criar(USUARIO, {"title": "x", "board_id": teses, "parent_card_id": filho}),
                     lambda: self.q.criar(USUARIO, {"title": "x", "board_id": 1, "parent_card_id": self.pai}),
                     lambda: self.q.criar(USUARIO, {"title": "x", "board_id": teses, "parent_card_id": self.pai})):
            self.assertRaises(qa.Erro, acao)

    def test_quadros(self):
        self.assertRaises(qa.Erro, self.q.criar_quadro, "LATTES")
        self.assertRaises(qa.Erro, self.q.criar_quadro, "principal")
        self.assertRaises(qa.Erro, self.q.editar_quadro, 1, {"archived": True})
        self.q.editar_quadro(self.sub, {"name": "Currículos", "archived": True})
        self.assertRaises(qa.Erro, self.q.criar, USUARIO, {"title": "x", "board_id": self.sub})
        self.q.editar_quadro(self.sub, {"archived": False})
        self.q.criar(USUARIO, {"title": "x", "board_id": self.sub})


class Importacao(Base):
    BOM = {"boards": ["Lattes"], "cards": [
        {"title": "Lattes da Fulana", "linked_board": "Lattes", "items": [
            "Artigos", {"title": "Cursos", "done": True},
            {"title": "Pedir certificados antigos", "due": "2030-01-31", "column": "aguardando",
             "items": ["Certificado 1", {"title": "Certificado 2", "done": True}]}]},
        {"title": "Compras", "items": ["Papel", {"title": "Tinta", "done": True}]},
        {"title": "Avulso", "board": "Lattes"}]}

    def test_importa_tudo_sem_avisar(self):
        self.conectar()
        self.assertEqual(self.q.importar(USUARIO, self.BOM), {"boards": 1, "cards": 6, "items": 4})
        pai, compras = self.q.listar()
        self.assertEqual((pai["items_done"], pai["items_total"], pai["items_waiting"]), (1, 3, 1))
        self.assertEqual((compras["items_done"], compras["items_total"]), (1, 2))
        self.assertEqual(self.q.entregas(), [])

    def test_tudo_ou_nada(self):
        for ruim, onde in (({"title": "b", "due": "ontem"}, "cards[3]"), ({"titulo": "b"}, "campo desconhecido"),
                           ({"title": "b", "linked_board": "Não há"}, "Não existe quadro"),
                           ({"title": "b", "linked_board": "Lattes", "items": ["a", {"title": ""}]}, "items[1]"), (7, "objeto")):
            with self.assertRaises(qa.Erro) as e:
                self.q.importar(AGENTE, {**self.BOM, "cards": self.BOM["cards"] + [ruim]})
            self.assertIn(onde, str(e.exception))
        self.assertRaises(qa.Ensaio, self.q.importar, AGENTE, self.BOM, True)
        self.assertEqual((self.q.listar(), len(self.q.quadros())), ([], 1))


class Web(Base):
    def setUp(self):
        super().setUp()
        self.codigo = self.q.novo_codigo()
        self.srv = qa.Servidor(("127.0.0.1", 0), self.q)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.cab = {}

    def pedir(self, metodo, caminho, dados=None, **cab):
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=10)
        cab = {k.replace("_", "-"): v for k, v in cab.items()}
        corpo = dados if isinstance(dados, bytes) else json.dumps(dados) if dados is not None else None
        c.request(metodo, caminho, corpo, {"Content-Type": "application/json", **self.cab, **cab})
        r = c.getresponse()
        bruto = r.read()
        c.close()
        self.resposta = r
        return r.status, json.loads(bruto) if "json" in r.headers["Content-Type"] else bruto.decode()

    def instalar(self):
        s, d = self.pedir("POST", "/api/setup", {"code": self.codigo.lower(), "password": SENHA, "name": "Pessoa Teste"})
        self.assertEqual(s, 200, d)
        self.cookie = self.resposta.headers["Set-Cookie"]
        self.cab = {"Cookie": self.cookie.split(";")[0], "X-CSRF-Token": d["csrf"]}

    def test_primeiro_acesso_exige_codigo_e_so_vale_uma_vez(self):
        self.assertEqual(self.pedir("POST", "/api/setup", {"code": "ERRADO", "password": SENHA})[0], 403)
        self.assertEqual(self.pedir("POST", "/api/setup", {"code": self.codigo, "password": "curta"})[0], 400)
        self.instalar()
        for parte in ("HttpOnly", "SameSite=Strict"):
            self.assertIn(parte, self.cookie)
        self.assertEqual(self.pedir("POST", "/api/setup", {"code": self.codigo, "password": SENHA})[0], 409)
        self.assertTrue(self.q.cfg("password").startswith("scrypt$"))
        self.assertNotIn(SENHA, self.q.cfg("password"))

    def test_login_limite_e_saida(self):
        self.instalar()
        self.assertEqual(self.pedir("POST", "/api/logout")[0], 200)
        self.assertEqual(self.pedir("GET", "/api/board")[0], 401)
        self.cab = {}
        self.assertEqual(self.pedir("POST", "/api/login", {"password": SENHA})[0], 200)
        for _ in range(qa.LOGIN_FALHAS):
            self.assertEqual(self.pedir("POST", "/api/login", {"password": "errada-errada"})[0], 403)
        self.assertEqual(self.pedir("POST", "/api/login", {"password": SENHA})[0], 429)
        self.assertTrue(self.resposta.headers["Retry-After"])

    def test_csrf_e_origem(self):
        self.instalar()
        self.assertEqual(self.pedir("POST", "/api/cards", {"title": "x"})[0], 201)
        self.assertEqual(self.pedir("POST", "/api/cards", {"title": "x"}, Origin="http://outro.example")[0], 403)
        self.assertEqual(self.pedir("POST", "/api/cards", b'{"title":"x"}', Content_Type="text/plain")[0], 415)
        self.cab.pop("X-CSRF-Token")
        self.assertEqual(self.pedir("POST", "/api/cards", {"title": "x"})[0], 403)
        self.assertEqual(self.pedir("GET", "/api/board")[0], 200)
        self.assertEqual(len(self.q.listar()), 1)

    def test_tudo_exige_acesso(self):
        self.instalar()
        self.cab = {}
        for metodo, padrao, acesso, _ in qa.ROTAS:
            if acesso != "livre":
                caminho = re.sub(r"\(.*?\)", "1", padrao)
                self.assertEqual(self.pedir(metodo, caminho)[0], 401, caminho)

    def test_token_de_agente(self):
        self.instalar()
        token = self.pedir("POST", "/api/tokens", {"name": "Robô"})[1]["token"]
        self.cab = {"Authorization": "Bearer " + token}
        s, card = self.pedir("POST", "/api/cards", {"title": "x", "column": "a_fazer"})
        self.assertEqual((s, card["author"], card["author_kind"]), (201, "Robô", "agent"))
        i = card["id"]
        self.pedir("POST", f"/api/cards/{i}/move", {"column": "fazendo"})
        self.pedir("POST", f"/api/cards/{i}/move", {"column": "a_fazer"})
        s, card = self.pedir("POST", f"/api/cards/{i}/comments", {"text": "oi", "as": "Outro"})
        self.assertEqual((card["comments"][0]["author"], card["comments"][0]["kind"]), ("Outro", "agent"))
        s, itens = self.pedir("POST", f"/api/cards/{i}/items", {"titles": ["a", "b"]})
        self.assertEqual(len(itens["items"]), 2)
        self.assertTrue(self.pedir("PATCH", f"/api/cards/{i}/items/{itens['items'][0]['id']}", {"done": True})[1]["done"])
        self.assertEqual(self.q.entregas(), [])
        for metodo, caminho in (("GET", "/api/settings"), ("POST", f"/api/cards/{i}/send"), ("GET", "/api/tokens")):
            self.assertEqual(self.pedir(metodo, caminho)[0], 403)
        self.q.revogar_token(1)
        self.assertEqual(self.pedir("GET", "/api/cards")[0], 401)

    def test_segredo_nao_volta_e_limites(self):
        self.instalar()
        s, d = self.pedir("PUT", "/api/settings", {"webhook_url": "https://destino.example/x", "webhook_secret": SEGREDO})
        self.assertEqual(s, 200)
        self.assertNotIn(SEGREDO, json.dumps([d, self.pedir("GET", "/api/settings"), self.pedir("GET", "/api/board")]))
        self.pedir("PUT", "/api/settings", {"webhook_secret": ""})
        self.assertEqual(self.q.cfg("webhook_secret"), SEGREDO)
        for url in ("javascript:alert(1)", "file:///etc/passwd", "https://", "http://a:b@c/"):
            self.assertEqual(self.pedir("PUT", "/api/settings", {"webhook_url": url})[0], 400, url)
        self.assertEqual(self.pedir("POST", "/api/cards", {"title": "x" * qa.MAX_CORPO})[0], 413)
        for ruim in (b"{", b"[]", b'{"title":"\\ud800"}', b'{"title":5}', b'{"title":"a","board_id":[]}'):
            self.assertIn(self.pedir("POST", "/api/cards", ruim)[0], (201, 400), ruim)
        self.assertEqual(self.pedir("GET", "/api/cards?board=x")[0], 400)

    def test_tela_sem_html_de_cards(self):
        s, pagina = self.pedir("GET", "/")
        self.assertEqual(s, 200)
        self.assertIn("script-src 'self'", self.resposta.headers["Content-Security-Policy"])
        self.assertNotRegex(pagina, r"<script(?! src=)|\son\w+=|https?://(?!\")")
        with open(os.path.join(RAIZ, "web", "app.js"), encoding="utf-8") as f:
            self.assertNotRegex(f.read(), r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|\beval\(")
        self.assertEqual(self.pedir("GET", "/../quadro.py")[0], 404)
        self.assertEqual(self.pedir("GET", "/data/quadro.db")[0], 404)


class LinhaDeComando(Base):
    def rodar(self, *args, entrada=None, ok=True):
        r = subprocess.run([sys.executable, os.path.join(RAIZ, "quadro.py"), *map(str, args)], input=entrada or "",
                           capture_output=True, text=True, encoding="utf-8",
                           env={**os.environ, "QUADRO_DATA": self.q.pasta})
        self.assertEqual(r.returncode == 0, ok, r.stdout + r.stderr)
        if not ok:
            self.assertTrue(r.stderr.strip())
            self.assertNotIn("Traceback", r.stderr)
        return r.stdout

    def test_comandos_da_rotina(self):
        self.conectar()
        self.rodar("card", "create", "--title", "Tarefa", "--description", "d", "--column", "a_fazer")
        rev = self.q.rev()
        self.rodar("card", "move", 1, "fazendo", "--as", "Robô")
        self.rodar("card", "comment", 1, "--as", "Robô", "--text", "Comecei")
        self.rodar("card", "comment", 1, "--as", "Robô", entrada="linha 1\nlinha 2 ✓\n")
        self.rodar("card", "assign", 1, "Robô")
        self.assertGreater(self.q.rev(), rev, "a tela aberta precisa perceber a mudança")
        card = json.loads(self.rodar("card", "show", 1, "--json"))
        self.assertEqual([m["text"] for m in card["comments"]], ["Comecei", "linha 1\nlinha 2 ✓"])
        self.assertEqual((card["column"], card["assignee"]), ("fazendo", "Robô"))
        self.assertIn("linha 2 ✓", self.rodar("card", "show", 1))
        self.assertEqual(len(json.loads(self.rodar("card", "list", "--column", "fazendo", "--json"))), 1)
        self.assertEqual(self.q.entregas(), [])

    def test_erros(self):
        self.rodar("card", "show", 99, ok=False)
        self.rodar("card", "create", "--title", " ", ok=False)
        self.rodar("card", "create", "--title", "x")
        self.rodar("card", "move", 1, "Feito!", ok=False)
        self.rodar("card", "comment", 1, "--as", "Robô", ok=False)
        self.rodar("card", "move", 10 ** 30, "feito", ok=False)
        self.rodar("card", "list", "--board", "Nada", ok=False)
        self.rodar("import", "/nao/existe.json", ok=False)

    def test_quadros_itens_e_importacao(self):
        self.rodar("board", "create", "--name", "Lattes")
        self.rodar("card", "create", "--title", "Lattes da Fulana")
        self.rodar("item", "add", 1, "--title", "Artigos")
        self.rodar("card", "link", 1, "--board", "lattes")
        self.rodar("card", "create", "--board", "Lattes", "--parent", 1, "--title", "Cursos")
        self.rodar("item", "done", 1, 3)
        self.assertIn("1/2", self.rodar("card", "show", 1))
        self.assertIn("Lattes da Fulana", self.rodar("card", "show", 3))
        self.assertEqual([x["done"] for x in json.loads(self.rodar("item", "list", 1, "--json"))], [False, True])
        self.assertEqual(len(json.loads(self.rodar("card", "list", "--board", "Lattes", "--json"))), 2)
        self.assertEqual(len(json.loads(self.rodar("card", "list", "--json"))), 1)
        texto = json.dumps(Importacao.BOM)
        self.rodar("import", "-", "--dry-run", entrada=texto)
        self.assertEqual(len(self.q.listar()), 1)
        self.rodar("import", "-", entrada=texto)
        self.assertEqual(len(self.q.listar()), 3)

    def test_permissoes_copia_e_nova_senha(self):
        self.assertEqual(stat.S_IMODE(os.stat(self.q.caminho).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.q.pasta).st_mode), 0o700)
        copia = os.path.join(self.tmp.name, "copia.db")
        self.rodar("backup", copia)
        self.assertEqual(stat.S_IMODE(os.stat(copia).st_mode), 0o600)
        self.rodar("backup", copia, ok=False)
        self.assertIn("código de instalação", self.rodar("reset-password"))
        self.assertFalse(self.q.configurado())


if __name__ == "__main__":
    unittest.main()
