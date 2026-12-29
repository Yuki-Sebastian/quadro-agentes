#!/usr/bin/env python3
"""Quadro de Agentes: servidor web, fila de avisos e linha de comando.

Usa somente a biblioteca padrão do Python (3.10+).
Regra central: só uma ação do USUÁRIO gera aviso (webhook). O que um agente faz,
pela linha de comando ou pela API com token, nunca gera aviso, para não criar laço.
"""
import argparse
import base64
import contextlib
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import secrets
import signal
import socket
import sqlite3
import ssl
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import namedtuple
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

RAIZ = os.path.dirname(os.path.abspath(__file__))
COLUNAS = {
    "ideias": "Ideias",
    "a_fazer": "A fazer",
    "fazendo": "Fazendo",
    "revisao": "Revisão",
    "aguardando": "Aguardando você",
    "feito": "Feito",
}
PRINCIPAL = 1  # número do quadro principal
MAX_ITENS = 500
MAX_IMPORTACAO = 20 * 2 ** 20
PRIORIDADES = ("baixa", "media", "alta", "urgente")
MAX_CORPO = 256 * 1024
MAX_TITULO, MAX_TEXTO, MAX_NOME = 200, 20000, 60
SENHA_MIN, SENHA_MAX = 10, 200
SESSAO_SEGUNDOS = 30 * 86400
LOGIN_FALHAS, LOGIN_JANELA = 5, 300
# Espera antes de cada nova tentativa. Acabou a lista, a entrega vira falha.
ESPERAS = (5, 15, 60, 300, 900, 3600, 10800)
TEMPO_LIMITE = 15
COOKIE = "quadro_sessao"
# Campo do card -> nome da edição no histórico.
EDICOES = {"title": "titulo", "description": "descricao", "due": "prazo", "priority": "prioridade", "labels": "etiquetas"}

# tipo: "user" ou "agent"
Ator = namedtuple("Ator", "tipo nome")


class Erro(Exception):
    """Erro com mensagem pronta para mostrar a quem usa."""

    def __init__(self, mensagem, http=400, extra=None):
        super().__init__(mensagem)
        self.http = http
        self.extra = extra or {}


class Ensaio(Exception):
    """Desfaz a transação de uma importação de ensaio, com as contagens."""


@contextlib.contextmanager
def _local(onde):
    """Diz em que ponto do arquivo importado está o erro (o mais interno ganha)."""
    try:
        yield
    except Erro as e:
        if "local" in e.extra:
            raise
        raise Erro(f"{onde}: {e}", e.http, {"local": onde}) from None


def _id(valor, campo):
    if type(valor) is not int or not 0 < valor < 10 ** 15:
        raise Erro(f"O campo {campo} precisa ser um número válido.")
    return valor


def agora_iso():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def sha(texto):
    return hashlib.sha256(texto.encode()).hexdigest()


# ---------------------------------------------------------------- validação

# Controles, marcas de direção e caracteres sem largura: servem para disfarçar um texto de outro.
_INVISIVEIS = re.compile("[\x00-\x08\x0e-\x1b\x7f-\x84\x86-\x9f\u00ad\u061c\u200b-\u200f\u202a-\u202e\u2060"
                         "\u2066-\u2069\ufeff]")


def limpar(valor, campo, maximo, obrigatorio=False, linhas=False):
    if valor is None:
        valor = ""
    if not isinstance(valor, str):
        raise Erro(f"O campo {campo} precisa ser texto.")
    valor = valor.encode("utf-8", "replace").decode("utf-8")
    valor = re.sub("\r\n|[\r\v\f\x1c-\x1e\x85\u2028\u2029]", "\n", valor)  # uma só quebra de linha
    # Sem caracteres de controle: eles poderiam enganar o terminal de quem lê.
    valor = "".join(c for c in valor if c in "\n\t" or (ord(c) >= 32 and not 127 <= ord(c) < 160))
    if not linhas:
        valor = " ".join(_INVISIVEIS.sub("", valor).split())
    valor = valor.strip()
    if obrigatorio and not valor:
        raise Erro(f"Preencha o campo {campo}.")
    if len(valor) > maximo:
        raise Erro(f"O campo {campo} passa do limite de {maximo} caracteres.")
    return valor


def aspas(texto):
    """Texto entre aspas, com as aspas e barras de dentro escapadas, para não parecer parte da frase."""
    return json.dumps(texto, ensure_ascii=False)


def validar_coluna(coluna):
    if not isinstance(coluna, str) or coluna not in COLUNAS:
        raise Erro(f"Coluna desconhecida: {str(coluna)[:40]!r}. Use uma destas: {', '.join(COLUNAS)}.")
    return coluna


def validar_campos(dados):
    """Valida só os campos presentes e devolve os valores prontos para o banco."""
    saida = {}
    if "title" in dados:
        saida["title"] = limpar(dados["title"], "título", MAX_TITULO, obrigatorio=True)
    if "description" in dados:
        saida["description"] = limpar(dados["description"], "descrição", MAX_TEXTO, linhas=True)
    if "assignee" in dados:
        saida["assignee"] = limpar(dados["assignee"], "responsável", MAX_NOME)
    if "priority" in dados:
        if dados["priority"] not in PRIORIDADES:
            raise Erro(f"Prioridade inválida. Use uma destas: {', '.join(PRIORIDADES)}.")
        saida["priority"] = dados["priority"]
    if "due" in dados:
        prazo = dados["due"] or ""
        if prazo:
            try:
                if not isinstance(prazo, str) or not re.fullmatch(r"\d{4}-\d\d-\d\d", prazo, re.ASCII):
                    raise ValueError
                dt.date.fromisoformat(prazo)
            except ValueError:
                raise Erro("Prazo inválido. Use o formato AAAA-MM-DD.") from None
        saida["due"] = prazo
    if "labels" in dados:
        etiquetas = dados["labels"] or []
        if not isinstance(etiquetas, list) or len(etiquetas) > 10:
            raise Erro("As etiquetas precisam ser uma lista com no máximo 10 itens.")
        limpas = [limpar(e, "etiqueta", 30) for e in etiquetas]
        saida["labels"] = json.dumps(list(dict.fromkeys(e for e in limpas if e)), ensure_ascii=False)
    return saida


# ---------------------------------------------------------------- senha

_scrypt_vagas = threading.BoundedSemaphore(2)  # cada cálculo usa 32 MB


def _scrypt(senha, sal):
    with _scrypt_vagas:
        return hashlib.scrypt(senha.encode("utf-8", "replace"), salt=sal, n=2 ** 15, r=8, p=1,
                              maxmem=64 * 1024 * 1024, dklen=32)


def hash_senha(senha):
    if not isinstance(senha, str) or not SENHA_MIN <= len(senha) <= SENHA_MAX:
        raise Erro(f"A senha precisa ter de {SENHA_MIN} a {SENHA_MAX} caracteres.")
    sal = secrets.token_bytes(16)
    return "scrypt$" + sal.hex() + "$" + _scrypt(senha, sal).hex()


def conferir_senha(senha, guardado):
    if not isinstance(senha, str) or len(senha) > SENHA_MAX or not guardado:
        return False
    _, sal, esperado = guardado.split("$")
    return hmac.compare_digest(_scrypt(senha, bytes.fromhex(sal)).hex(), esperado)


# ---------------------------------------------------------------- banco

ESQUEMA = """
CREATE TABLE config(chave TEXT PRIMARY KEY, valor TEXT NOT NULL);
INSERT INTO config VALUES('rev', '1');
CREATE TABLE boards(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, archived INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL);
INSERT INTO boards(id,name,created_at) VALUES(1,'Principal',strftime('%Y-%m-%dT%H:%M:%fZ','now'));
CREATE TABLE cards(
  id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
  col TEXT NOT NULL, pos INTEGER NOT NULL DEFAULT 0, priority TEXT NOT NULL DEFAULT 'media',
  due TEXT NOT NULL DEFAULT '', labels TEXT NOT NULL DEFAULT '[]', assignee TEXT NOT NULL DEFAULT '',
  board_id INTEGER NOT NULL REFERENCES boards(id), parent_id INTEGER REFERENCES cards(id),
  linked_board_id INTEGER REFERENCES boards(id),
  author TEXT NOT NULL, author_kind TEXT NOT NULL, archived INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX cards_col ON cards(board_id, archived, col, pos);
CREATE INDEX cards_pai ON cards(parent_id);
CREATE INDEX cards_ligado ON cards(linked_board_id);
CREATE TABLE items(
  id INTEGER PRIMARY KEY AUTOINCREMENT, card_id INTEGER NOT NULL REFERENCES cards(id),
  text TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0);
CREATE INDEX items_card ON items(card_id);
CREATE TABLE comments(
  id INTEGER PRIMARY KEY AUTOINCREMENT, card_id INTEGER NOT NULL REFERENCES cards(id),
  author TEXT NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE INDEX comments_card ON comments(card_id);
CREATE TABLE history(
  id INTEGER PRIMARY KEY AUTOINCREMENT, card_id INTEGER NOT NULL REFERENCES cards(id),
  action TEXT NOT NULL, from_col TEXT, to_col TEXT, detail TEXT NOT NULL DEFAULT '',
  author TEXT NOT NULL, kind TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE INDEX history_card ON history(card_id);
CREATE TABLE deliveries(
  id INTEGER PRIMARY KEY AUTOINCREMENT, delivery_id TEXT NOT NULL UNIQUE, type TEXT NOT NULL,
  card_id INTEGER, body BLOB NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
  next_at REAL NOT NULL DEFAULT 0, http_status INTEGER, error TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX deliveries_fila ON deliveries(status, next_at);
CREATE TABLE sessions(token_hash TEXT PRIMARY KEY, csrf TEXT NOT NULL, expires REAL NOT NULL);
CREATE TABLE tokens(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE,
  created_at TEXT NOT NULL, last_used REAL NOT NULL DEFAULT 0);
"""


class Quadro:
    """Todas as regras do quadro. O servidor e a linha de comando usam esta classe."""

    def __init__(self, pasta=None):
        self.pasta = os.path.abspath(pasta or os.environ.get("QUADRO_DATA") or os.path.join(RAIZ, "data"))
        self.caminho = os.path.join(self.pasta, "quadro.db")
        self.acordar = threading.Event()
        try:
            if not os.path.isdir(self.pasta):
                os.makedirs(self.pasta, mode=0o700)
            os.close(os.open(self.caminho, os.O_RDWR | os.O_CREAT, 0o600))
            os.chmod(self.caminho, 0o600)
        except OSError as e:
            raise Erro(f"Sem acesso à pasta de dados {self.pasta}: {e.strerror}. "
                       "Rode com o mesmo usuário do sistema que roda o servidor.") from None
        with self.ler() as c:
            c.execute("PRAGMA journal_mode=WAL")
        with self.gravar(rev=False) as c:
            if c.execute("PRAGMA user_version").fetchone()[0] == 0:
                for comando in ESQUEMA.split(";\n"):
                    if comando.strip():
                        c.execute(comando)
                c.execute("PRAGMA user_version=1")

    @contextlib.contextmanager
    def ler(self):
        c = sqlite3.connect(self.caminho, timeout=15, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        try:
            yield c
        finally:
            c.close()

    @contextlib.contextmanager
    def gravar(self, rev=True):
        """Transação de escrita. `rev` sobe o contador que avisa as telas abertas."""
        with self.ler() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                yield c
                if rev:
                    c.execute("UPDATE config SET valor=CAST(valor AS INTEGER)+1 WHERE chave='rev'")
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK")
                raise

    # ---- configuração
    @staticmethod
    def _cfg(c, chave, padrao=""):
        linha = c.execute("SELECT valor FROM config WHERE chave=?", (chave,)).fetchone()
        return linha[0] if linha else padrao

    @staticmethod
    def _set(c, chave, valor):
        c.execute("INSERT INTO config VALUES(?,?) ON CONFLICT(chave) DO UPDATE SET valor=excluded.valor",
                  (chave, valor))

    def cfg(self, chave, padrao=""):
        with self.ler() as c:
            return self._cfg(c, chave, padrao)

    def rev(self):
        return int(self.cfg("rev", "1"))

    # ---- quadros
    @staticmethod
    def _board(c, board_id, ativo=True):
        linha = c.execute("SELECT * FROM boards WHERE id=?", (_id(board_id, "quadro"),)).fetchone()
        if not linha:
            raise Erro(f"Não existe quadro com o número {board_id}.", 404)
        if ativo and linha["archived"]:
            raise Erro(f"O quadro {linha['name']} está arquivado. Restaure o quadro antes.", 409)
        return linha

    @staticmethod
    def _board_por_nome(c, nome):
        chave = uma_linha(str(nome)).casefold()
        if chave == "principal":
            return PRINCIPAL
        linhas = c.execute("SELECT id,name FROM boards").fetchall()
        for x in linhas:
            if uma_linha(x["name"]).casefold() == chave:
                return x["id"]
        for x in linhas:
            if str(x["id"]) == chave:
                return x["id"]
        raise Erro(f"Não existe quadro chamado {str(nome)[:60]!r}. Quadros: {', '.join(x['name'] for x in linhas)}.",
                   404)

    def achar_quadro(self, nome):
        """Aceita o nome (sem diferenciar maiúsculas) ou o número."""
        with self.ler() as c:
            return self._board_por_nome(c, nome)

    def quadros(self):
        with self.ler() as c:
            return [{**dict(x), "archived": bool(x["archived"])} for x in c.execute(
                "SELECT b.id, b.name, b.archived, b.created_at, COUNT(k.id) AS card_count, "
                "COALESCE(SUM(k.col='aguardando'),0) AS waiting_count FROM boards b "
                "LEFT JOIN cards k ON k.board_id=b.id AND k.archived=0 GROUP BY b.id ORDER BY b.id")]

    @staticmethod
    def _nome_livre(c, nome, menos=None):
        nome = limpar(nome, "nome do quadro", MAX_NOME, obrigatorio=True)
        for x in c.execute("SELECT id,name,archived FROM boards"):
            if x["id"] != menos and x["name"].casefold() == nome.casefold():
                raise Erro(f"Já existe um quadro chamado {x['name']}" + (" (arquivado)." if x["archived"] else "."), 409)
        return nome

    def _criar_quadro(self, c, nome):
        return c.execute("INSERT INTO boards(name,created_at) VALUES(?,?)",
                         (self._nome_livre(c, nome), agora_iso())).lastrowid

    def criar_quadro(self, nome):
        with self.gravar() as c:
            novo = self._criar_quadro(c, nome)
        return next(x for x in self.quadros() if x["id"] == novo)

    def editar_quadro(self, board_id, dados):
        with self.gravar() as c:
            self._board(c, board_id, ativo=False)
            if board_id == PRINCIPAL:
                raise Erro("O quadro principal não pode ser renomeado nem arquivado.", 409)
            if "name" in dados:
                c.execute("UPDATE boards SET name=? WHERE id=?",
                          (self._nome_livre(c, dados["name"], board_id), board_id))
            if "archived" in dados:
                c.execute("UPDATE boards SET archived=? WHERE id=?", (int(bool(dados["archived"])), board_id))
        return next(x for x in self.quadros() if x["id"] == board_id)

    # ---- cards
    # Itens de um card ligado são cards do sub-quadro (parent_id). Os de um card comum ficam em items.
    SELECT = """SELECT k.*, b.name AS board_name, l.name AS linked_board_name, p.title AS parent_title,
      (SELECT COUNT(*) FROM comments WHERE card_id=k.id) AS comment_count,
      CASE WHEN k.linked_board_id IS NULL THEN (SELECT COUNT(*) FROM items WHERE card_id=k.id)
        ELSE (SELECT COUNT(*) FROM cards f WHERE f.parent_id=k.id AND f.archived=0) END AS items_total,
      CASE WHEN k.linked_board_id IS NULL THEN (SELECT COUNT(*) FROM items WHERE card_id=k.id AND done=1)
        ELSE (SELECT COUNT(*) FROM cards f WHERE f.parent_id=k.id AND f.archived=0 AND f.col='feito') END AS items_done,
      (SELECT COUNT(*) FROM cards f WHERE f.parent_id=k.id AND f.archived=0 AND f.col='aguardando') AS items_waiting
      FROM cards k JOIN boards b ON b.id=k.board_id LEFT JOIN boards l ON l.id=k.linked_board_id
      LEFT JOIN cards p ON p.id=k.parent_id """

    @staticmethod
    def _dict(linha):
        d = dict(linha)
        d["column"] = d.pop("col")
        d["parent_card_id"] = d.pop("parent_id")
        d["labels"] = json.loads(d["labels"])
        d["archived"] = bool(d["archived"])
        d.pop("pos")
        return d

    def _card(self, c, card_id, ativo=False):
        linha = c.execute(self.SELECT + "WHERE k.id=?", (card_id,)).fetchone()
        if not linha:
            raise Erro(f"Não existe card com o número {card_id}.", 404)
        if ativo:
            if linha["archived"]:
                raise Erro(f"O card {card_id} está arquivado. Restaure o card na tela antes de mudar.", 409)
            self._board(c, linha["board_id"])
        return linha

    @staticmethod
    def _com_entrega(card, entrega):
        """Junta à resposta o aviso que a ação criou, se criou, para a tela acompanhar a entrega."""
        return {**card, "delivery": entrega} if entrega else card

    def _registrar_edicoes(self, c, ator, antes, campos):
        """Uma linha no histórico por campo mudado, com o valor de antes e o de agora."""
        for campo, acao in EDICOES.items():
            if campo in campos and campos[campo] != antes[campo]:
                de, para = antes[campo], campos[campo]
                valores = [json.loads(x) if campo == "labels" else [x] if x else [] for x in (de, para)]
                detalhe = " → ".join(", ".join(map(aspas, v)) or "(vazio)" for v in valores)
                self._historico(c, antes["id"], acao, ator, detalhe="" if campo == "description" else detalhe)

    @staticmethod
    def _historico(c, card_id, acao, ator, de=None, para=None, detalhe=""):
        c.execute("INSERT INTO history(card_id,action,from_col,to_col,detail,author,kind,created_at) "
                  "VALUES(?,?,?,?,?,?,?,?)",
                  (card_id, acao, de, para, detalhe, ator.nome, ator.tipo, agora_iso()))

    def listar(self, coluna=None, arquivados=False, board=PRINCIPAL, pai=None):
        sql, args = self.SELECT + "WHERE k.archived=? AND k.board_id=?", [int(arquivados), board]
        if coluna is not None:
            sql += " AND k.col=?"
            args.append(validar_coluna(coluna))
        if pai is not None:
            sql += " AND k.parent_id=?"
            args.append(pai)
        with self.ler() as c:
            self._board(c, board, ativo=False)
            cards = [self._dict(x) for x in c.execute(sql + " ORDER BY k.pos, k.id", args)]
        ordem = list(COLUNAS)
        return sorted(cards, key=lambda x: ordem.index(x["column"]))

    def ligados(self, board):
        """Cards principais que usam este sub-quadro."""
        with self.ler() as c:
            return [dict(x) for x in c.execute(
                "SELECT id,title FROM cards WHERE linked_board_id=? AND archived=0 ORDER BY title,id", (board,))]

    @staticmethod
    def _itens(c, card):
        if card["linked_board_id"] is None:
            return [{"id": x["id"], "title": x["text"], "done": bool(x["done"]), "card_id": None}
                    for x in c.execute("SELECT * FROM items WHERE card_id=? ORDER BY id", (card["id"],))]
        return [{"id": x["id"], "title": x["title"], "done": x["col"] == "feito", "card_id": x["id"],
                 "column": x["col"], "assignee": x["assignee"], "due": x["due"]}
                for x in c.execute("SELECT * FROM cards WHERE parent_id=? AND archived=0 ORDER BY id", (card["id"],))]

    def itens(self, card_id):
        with self.ler() as c:
            return self._itens(c, self._card(c, card_id))

    def mostrar(self, card_id):
        with self.ler() as c:
            linha = self._card(c, card_id)
            card = self._dict(linha)
            card["items"] = self._itens(c, linha)
            card["comments"] = [dict(x) for x in c.execute(
                "SELECT id,author,kind,text,created_at FROM comments WHERE card_id=? ORDER BY id", (card_id,))]
            card["history"] = [dict(x) for x in c.execute(
                "SELECT action,from_col,to_col,detail,author,kind,created_at FROM history "
                "WHERE card_id=? ORDER BY id", (card_id,))]
            edicao = next((x for x in reversed(card["history"]) if x["action"] == EDICOES["description"]), None)
            card["description_by"] = {
                "author": edicao["author"] if edicao else card["author"],
                "kind": edicao["kind"] if edicao else card["author_kind"],
                "created_at": edicao["created_at"] if edicao else card["created_at"],
                "edited": bool(edicao)}
        return card

    def _conferir_pai(self, c, ator, pai_id, board):
        """O pai é um card do principal ligado a este quadro. Se ainda não tem ligação, ganha agora."""
        pai = self._card(c, _id(pai_id, "card principal"), ativo=True)
        if pai["board_id"] != PRINCIPAL or board == PRINCIPAL:
            raise Erro("Só um card do quadro principal pode ter itens em um sub-quadro.")
        if pai["linked_board_id"] is None:
            self._ligar(c, ator, pai, board)
        elif pai["linked_board_id"] != board:
            raise Erro(f"O card {pai['id']} está ligado ao quadro {pai['linked_board_name']}, não a este.", 409)
        return pai["id"]

    def _criar(self, c, ator, dados):
        """Criar nunca avisa os agentes, mesmo quando o card nasce em a_fazer."""
        campos = validar_campos({"title": None, **dados})
        pai = dados.get("parent_card_id")
        board = dados.get("board_id")
        if board is None:
            board = PRINCIPAL if pai is None else self._card(c, _id(pai, "card principal"))["linked_board_id"]
            if board is None:
                raise Erro(f"O card {pai} não está ligado a um sub-quadro. Diga em qual quadro criar.")
        self._board(c, board)
        if pai is not None:
            campos["parent_id"] = self._conferir_pai(c, ator, pai, board)
        coluna = validar_coluna(dados.get("column") or ("ideias" if pai is None else "a_fazer"))
        t = agora_iso()
        pos = c.execute("SELECT COALESCE(MAX(pos),0)+1 FROM cards WHERE board_id=? AND col=?",
                        (board, coluna)).fetchone()[0]
        campos.update(board_id=board, col=coluna, pos=pos, author=ator.nome, author_kind=ator.tipo,
                      created_at=t, updated_at=t)
        card_id = c.execute(f"INSERT INTO cards({','.join(campos)}) VALUES({','.join('?' * len(campos))})",
                            tuple(campos.values())).lastrowid
        self._historico(c, card_id, "criado", ator, para=coluna)
        return card_id

    def criar(self, ator, dados):
        with self.gravar() as c:
            card_id = self._criar(c, ator, dados)
        return self.mostrar(card_id)

    def editar(self, ator, card_id, dados):
        campos = validar_campos(dados)
        if not campos and "parent_card_id" not in dados:
            raise Erro("Nenhum campo para mudar.")
        with self.gravar() as c:
            antes = self._card(c, card_id, ativo=True)
            if "parent_card_id" in dados:
                pai = dados["parent_card_id"]
                campos["parent_id"] = None if pai is None else self._conferir_pai(c, ator, pai, antes["board_id"])
            c.execute(f"UPDATE cards SET {','.join(k + '=?' for k in campos)}, updated_at=? WHERE id=?",
                      (*campos.values(), agora_iso(), card_id))
            if campos.get("assignee", antes["assignee"]) != antes["assignee"]:
                self._historico(c, card_id, "responsavel", ator, detalhe=campos["assignee"])
            self._registrar_edicoes(c, ator, antes, campos)
        return self.mostrar(card_id)

    def _mover(self, c, ator, card, coluna, antes_de=None):
        """Devolve True quando o card trocou de coluna. Não avisa ninguém: quem chama decide."""
        mudou = card["col"] != coluna
        if mudou or antes_de is not None:
            ids = [x[0] for x in c.execute(
                "SELECT id FROM cards WHERE board_id=? AND col=? AND archived=0 AND id<>? ORDER BY pos,id",
                (card["board_id"], coluna, card["id"]))]
            ids.insert(ids.index(antes_de) if antes_de in ids else len(ids), card["id"])
            c.executemany("UPDATE cards SET pos=? WHERE id=?", [(n, i) for n, i in enumerate(ids, 1)])
        if mudou:
            c.execute("UPDATE cards SET col=?, updated_at=? WHERE id=?", (coluna, agora_iso(), card["id"]))
            self._historico(c, card["id"], "movido", ator, card["col"], coluna)
        return mudou

    def mover(self, ator, card_id, coluna, antes_de=None):
        """Move o card. `antes_de` é o card que fica logo abaixo; sem ele, vai para o fim."""
        validar_coluna(coluna)
        entrega = None
        with self.gravar() as c:
            card = self._card(c, card_id, ativo=True)
            if self._mover(c, ator, card, coluna, antes_de) and coluna == "a_fazer":
                entrega = self._avisar(c, "card.ready", ator, card)
        self.acordar.set()
        return self._com_entrega(self.mostrar(card_id), entrega)

    def mandar(self, ator, card_id):
        """Botão "Mandar para os agentes": avisa mesmo se o card já está em A fazer."""
        with self.gravar() as c:
            card = self._card(c, card_id, ativo=True)
            if not self._mover(c, ator, card, "a_fazer"):
                self._historico(c, card_id, "enviado", ator)
            entrega = self._avisar(c, "card.ready", ator, card)
        self.acordar.set()
        return self._com_entrega(self.mostrar(card_id), entrega)

    def comentar(self, ator, card_id, texto):
        texto = limpar(texto, "comentário", MAX_TEXTO, obrigatorio=True, linhas=True)
        with self.gravar() as c:
            card = self._card(c, card_id, ativo=True)
            c.execute("INSERT INTO comments(card_id,author,kind,text,created_at) VALUES(?,?,?,?,?)",
                      (card_id, ator.nome, ator.tipo, texto, agora_iso()))
            c.execute("UPDATE cards SET updated_at=? WHERE id=?", (agora_iso(), card_id))
            entrega = self._avisar(c, "comment.created", ator, card)
        self.acordar.set()
        return self._com_entrega(self.mostrar(card_id), entrega)

    def arquivar(self, ator, card_id, arquivado):
        with self.gravar() as c:
            card = self._card(c, card_id)
            self._board(c, card["board_id"])
            if bool(card["archived"]) != arquivado:
                c.execute("UPDATE cards SET archived=?, updated_at=? WHERE id=?",
                          (int(arquivado), agora_iso(), card_id))
                self._historico(c, card_id, "arquivado" if arquivado else "restaurado", ator)
        return self.mostrar(card_id)

    # ---- lista do que falta. Nada aqui avisa os agentes.
    def _ligar(self, c, ator, card, board):
        if card["board_id"] != PRINCIPAL:
            raise Erro("Só um card do quadro principal pode ser ligado a um sub-quadro.")
        if board == card["linked_board_id"]:
            return
        if c.execute("SELECT 1 FROM cards WHERE parent_id=? LIMIT 1", (card["id"],)).fetchone():
            raise Erro(f"Este card já tem itens no quadro {card['linked_board_name']} (talvez arquivados). "
                       "Tire a ligação deles com este card antes de trocar de quadro.", 409)
        nome = ""
        if board is not None:
            if board == PRINCIPAL:
                raise Erro("Escolha um sub-quadro: o principal não pode ser ligado a ele mesmo.")
            nome = self._board(c, board)["name"]
        simples = c.execute("SELECT * FROM items WHERE card_id=? ORDER BY id", (card["id"],)).fetchall()
        c.execute("UPDATE cards SET linked_board_id=?, updated_at=? WHERE id=?", (board, agora_iso(), card["id"]))
        self._historico(c, card["id"], "ligado", ator, detalhe=nome)
        c.execute("DELETE FROM items WHERE card_id=?", (card["id"],))
        for x in simples:
            self._criar(c, ator, {"title": x["text"], "board_id": board, "parent_card_id": card["id"],
                                  "column": "feito" if x["done"] else "a_fazer"})

    def ligar(self, ator, card_id, board):
        with self.gravar() as c:
            self._ligar(c, ator, self._card(c, card_id, ativo=True), None if board is None else _id(board, "quadro"))
        return self.mostrar(card_id)

    def _novo_item(self, c, ator, card, titulo, feito=False):
        if card["linked_board_id"] is not None:
            return self._criar(c, ator, {"title": titulo, "board_id": card["linked_board_id"],
                                         "parent_card_id": card["id"], "column": "feito" if feito else "a_fazer"})
        if c.execute("SELECT COUNT(*) FROM items WHERE card_id=?", (card["id"],)).fetchone()[0] >= MAX_ITENS:
            raise Erro(f"A lista de um card tem limite de {MAX_ITENS} itens.")
        return c.execute("INSERT INTO items(card_id,text,done) VALUES(?,?,?)",
                         (card["id"], limpar(titulo, "item", MAX_TITULO, obrigatorio=True), int(feito))).lastrowid

    def novos_itens(self, ator, card_id, titulos):
        if not isinstance(titulos, list) or not 1 <= len(titulos) <= MAX_ITENS:
            raise Erro(f"Mande de 1 a {MAX_ITENS} itens por vez.")
        with self.gravar() as c:
            card = self._card(c, card_id, ativo=True)
            novos = [self._novo_item(c, ator, card, t) for t in titulos]
        return [x for x in self.itens(card_id) if x["id"] in novos]

    def _item(self, c, card, item_id):
        for x in self._itens(c, card):
            if x["id"] == item_id:
                return x
        raise Erro(f"O card {card['id']} não tem o item {item_id}.", 404)

    def mudar_item(self, ator, card_id, item_id, feito=None, titulo=None):
        with self.gravar() as c:
            card = self._card(c, card_id, ativo=True)
            item = self._item(c, card, item_id)
            if titulo is not None:
                titulo = limpar(titulo, "item", MAX_TITULO, obrigatorio=True)
                if item["card_id"]:
                    antes = self._card(c, item_id, ativo=True)
                    c.execute("UPDATE cards SET title=?, updated_at=? WHERE id=?", (titulo, agora_iso(), item_id))
                    self._registrar_edicoes(c, ator, antes, {"title": titulo})
                else:
                    c.execute("UPDATE items SET text=? WHERE id=?", (titulo, item_id))
            if feito is not None and not isinstance(feito, bool):
                raise Erro("O campo done precisa ser true ou false.")
            if feito is not None and feito != item["done"]:
                if item["card_id"]:
                    self._mover(c, ator, self._card(c, item_id, ativo=True), "feito" if feito else "a_fazer")
                else:
                    c.execute("UPDATE items SET done=? WHERE id=?", (int(feito), item_id))
        with self.ler() as c:
            return self._item(c, self._card(c, card_id), item_id)

    def apagar_item(self, card_id, item_id):
        with self.gravar() as c:
            item = self._item(c, self._card(c, card_id, ativo=True), item_id)
            if item["card_id"]:
                raise Erro("Este item é um card. Abra o card e use Arquivar.", 409)
            c.execute("DELETE FROM items WHERE id=?", (item_id,))

    # ---- importação
    def importar(self, ator, dados, ensaio=False):
        """Cria tudo em uma transação só: ou entra tudo, ou nada. Não avisa os agentes."""
        conta = {"boards": 0, "cards": 0, "items": 0}
        comuns = {"title", "description", "column", "priority", "due", "labels", "assignee", "items"}

        def conferir(onde, x, chaves):
            if not isinstance(x, dict):
                raise Erro("precisa ser um objeto.")
            sobra = sorted(set(x) - chaves)
            if sobra:
                raise Erro(f"campo desconhecido: {', '.join(map(str, sobra))}.")

        def lista(x, nome):
            valor = x.get(nome, [])
            if not isinstance(valor, list):
                raise Erro(f"{nome} precisa ser uma lista.")
            return valor

        def simples(c, card_id, onde, itens):
            card = self._card(c, card_id)
            for n, item in enumerate(itens):
                with _local(f"{onde}.items[{n}]"):
                    item = {"title": item} if isinstance(item, str) else item
                    conferir(onde, item, {"title", "done"})
                    if not isinstance(item.get("done", False), bool):
                        raise Erro("done precisa ser true ou false.")
                    self._novo_item(c, ator, card, item.get("title"), item.get("done", False))
                    conta["items"] += 1

        conferir("", dados, {"boards", "cards"})
        with self.gravar() as c:
            for n, nome in enumerate(lista(dados, "boards")):
                with _local(f"boards[{n}]"):
                    nome = limpar(nome, "nome do quadro", MAX_NOME, obrigatorio=True)
                    if not any(x[0].casefold() == nome.casefold() for x in c.execute("SELECT name FROM boards")):
                        self._criar_quadro(c, nome)
                        conta["boards"] += 1
            for n, x in enumerate(lista(dados, "cards")):
                onde = f"cards[{n}]"
                with _local(onde):
                    conferir(onde, x, comuns | {"board", "linked_board"})
                    itens = lista(x, "items")
                    novo = self._criar(c, ator, {**x, "board_id": self._board_por_nome(c, x.get("board", "principal"))})
                    conta["cards"] += 1
                    if x.get("linked_board") is None:
                        simples(c, novo, onde, itens)
                        continue
                    sub = self._board_por_nome(c, x["linked_board"])
                    self._ligar(c, ator, self._card(c, novo), sub)
                    for m, item in enumerate(itens):
                        with _local(f"{onde}.items[{m}]"):
                            item = {"title": item} if isinstance(item, str) else item
                            conferir(onde, item, comuns | {"done"})
                            if not isinstance(item.get("done", False), bool):
                                raise Erro("done precisa ser true ou false.")
                            if "done" in item and "column" in item:
                                raise Erro("use done ou column, não os dois.")
                            coluna = item.get("column") or ("feito" if item.get("done") else "a_fazer")
                            filho = self._criar(c, ator, {**item, "column": coluna, "board_id": sub,
                                                          "parent_card_id": novo})
                            conta["cards"] += 1
                            simples(c, filho, f"{onde}.items[{m}]", lista(item, "items"))
            if ensaio:
                raise Ensaio(conta)
        return conta

    # ---- avisos (webhook)
    def _avisar(self, c, tipo, ator, card=None):
        """Põe o aviso na fila. Devolve {id, status}, ou None quando a ação não avisa."""
        if ator.tipo != "user":
            return  # ação de agente nunca avisa: é isto que impede o laço
        corpo = json.dumps({"type": tipo, "occurredAt": agora_iso(),
                            "data": {"card_id": card["id"] if card else None,
                                     "board_id": card["board_id"] if card else None,
                                     "parent_card_id": card["parent_id"] if card else None,
                                     "title": card["title"] if card else "Teste de conexão",
                                     "author": ator.nome}},
                           ensure_ascii=False, separators=(",", ":")).encode()
        pronto = self._cfg(c, "webhook_url") and self._cfg(c, "webhook_secret")
        t = agora_iso()
        novo = c.execute(
                  "INSERT INTO deliveries(delivery_id,type,card_id,body,status,error,next_at,created_at,updated_at) "
                  "VALUES(?,?,?,?,?,?,?,?,?)",
                  ("evt-" + uuid.uuid4().hex, tipo, card["id"] if card else None, corpo, "pending" if pronto else "failed",
                   "" if pronto else "A conexão com os agentes não está configurada. "
                                     "Preencha a URL e o segredo e clique em Reenviar.", time.time(), t, t)).lastrowid
        # Guarda as 1000 entregas mais novas; as que ainda esperam ficam sempre.
        c.execute("DELETE FROM deliveries WHERE status<>'pending' AND id<=(SELECT MAX(id) FROM deliveries)-1000")
        return {"id": novo, "status": "pending" if pronto else "failed"}

    def testar_webhook(self, ator):
        with self.gravar() as c:
            if not (self._cfg(c, "webhook_url") and self._cfg(c, "webhook_secret")):
                raise Erro("Salve a URL e o segredo antes de testar.")
            nova = self._avisar(c, "test.ping", ator)["id"]
        self.acordar.set()
        return nova

    def reenviar(self, entrega):
        """Repete o mesmo evento, com o mesmo delivery id: quem já recebeu responde "duplicado"."""
        with self.gravar() as c:
            linha = c.execute("SELECT status FROM deliveries WHERE id=?", (entrega,)).fetchone()
            if not linha:
                raise Erro("Esta entrega não existe mais.", 404)
            if linha["status"] != "failed":
                raise Erro("Só dá para reenviar uma entrega que falhou.", 409)
            if not (self._cfg(c, "webhook_url") and self._cfg(c, "webhook_secret")):
                raise Erro("Salve a URL e o segredo antes de reenviar.")
            c.execute("UPDATE deliveries SET status='pending', attempts=0, next_at=?, error='', updated_at=? "
                      "WHERE id=?", (time.time(), agora_iso(), entrega))
        self.acordar.set()

    def entregas(self, limite=50):
        with self.ler() as c:
            return [dict(x) for x in c.execute(
                "SELECT id,delivery_id,type,card_id,status,attempts,next_at,http_status,error,created_at,updated_at "
                "FROM deliveries ORDER BY id DESC LIMIT ?", (limite,))]

    def problema_de_entrega(self):
        """Há aviso tentando de novo depois de um erro, ou o último que terminou falhou."""
        with self.ler() as c:
            if c.execute("SELECT 1 FROM deliveries WHERE status='pending' AND error<>'' LIMIT 1").fetchone():
                return True
            linha = c.execute("SELECT status FROM deliveries WHERE status<>'pending' "
                              "ORDER BY updated_at DESC, id DESC LIMIT 1").fetchone()
        return bool(linha) and linha[0] == "failed"

    def entregar_proxima(self):
        """Envia uma entrega vencida. Devolve False quando a fila não tem nada para agora."""
        inicio = time.time()
        with self.ler() as c:  # consulta barata: evita travar o banco a cada segundo
            if not c.execute("SELECT 1 FROM deliveries WHERE status='pending' AND next_at<=? LIMIT 1",
                             (inicio,)).fetchone():
                return False
        with self.gravar(rev=False) as c:
            e = c.execute("SELECT * FROM deliveries WHERE status='pending' AND next_at<=? "
                          "ORDER BY next_at, id LIMIT 1", (inicio,)).fetchone()
            if not e:
                return False
            # Reserva: se o processo cair no meio do envio, a entrega volta para a fila sozinha.
            c.execute("UPDATE deliveries SET next_at=? WHERE id=?", (inicio + TEMPO_LIMITE * 4, e["id"]))
            url, segredo = self._cfg(c, "webhook_url"), self._cfg(c, "webhook_secret")
        if url and segredo:
            codigo, erro, repetir = enviar_webhook(url, segredo, e["delivery_id"], bytes(e["body"]))
        else:
            codigo, erro, repetir = None, "A conexão com os agentes foi removida antes do envio.", False
        feitas = e["attempts"] + 1
        if erro is None:
            estado, quando = "delivered", 0
        elif repetir and feitas <= len(ESPERAS):
            estado, quando = "pending", time.time() + ESPERAS[feitas - 1]
        else:
            estado, quando = "failed", 0
            if repetir:
                erro += f" Desisti depois de {feitas} tentativas."
        with self.gravar() as c:
            c.execute("UPDATE deliveries SET status=?,attempts=?,next_at=?,http_status=?,error=?,updated_at=? "
                      "WHERE id=?", (estado, feitas, quando, codigo, erro or "", agora_iso(), e["id"]))
        return True

    def trabalhar(self, parar):
        while not parar.is_set():
            self.acordar.clear()
            try:
                while not parar.is_set() and self.entregar_proxima():
                    pass
            except Exception:
                traceback.print_exc()
                parar.wait(5)
            self.acordar.wait(1)

    def salvar_ajustes(self, dados):
        novos = {}
        if "webhook_url" in dados:
            novos["webhook_url"] = validar_url(dados["webhook_url"])
        if dados.get("webhook_secret"):  # vazio quer dizer "mantenha o atual"
            novos["webhook_secret"] = limpar(dados["webhook_secret"], "segredo", 500, obrigatorio=True)
        if "user_name" in dados:
            novos["user_name"] = limpar(dados["user_name"], "seu nome", MAX_NOME, obrigatorio=True)
        with self.gravar() as c:
            for chave, valor in novos.items():
                self._set(c, chave, valor)

    def ajustes(self):
        with self.ler() as c:
            return {"webhook_url": self._cfg(c, "webhook_url"),
                    "webhook_secret_saved": bool(self._cfg(c, "webhook_secret")),
                    "user_name": self._cfg(c, "user_name", "Usuário")}

    # ---- acesso
    def configurado(self):
        return bool(self.cfg("password"))

    def novo_codigo(self):
        codigo = base64.b32encode(secrets.token_bytes(10)).decode()
        with self.gravar(rev=False) as c:
            self._set(c, "setup_code", sha(codigo))
        return "-".join(codigo[i:i + 4] for i in range(0, 16, 4))

    def primeiro_acesso(self, codigo, senha, nome):
        guardado = self.cfg("setup_code")
        codigo = re.sub(r"[\s-]", "", codigo if isinstance(codigo, str) else "").upper()
        if self.configurado():
            raise Erro("Este quadro já tem senha. Entre com ela.", 409)
        if not guardado or not hmac.compare_digest(sha(codigo.encode("utf-8", "replace").decode()), guardado):
            raise Erro("Código de instalação incorreto. Use o código mais recente mostrado no terminal.", 403)
        nome = limpar(nome, "seu nome", MAX_NOME) or "Usuário"
        cifrada = hash_senha(senha)
        with self.gravar(rev=False) as c:
            if self._cfg(c, "password"):
                raise Erro("Este quadro já tem senha. Entre com ela.", 409)
            self._set(c, "password", cifrada)
            self._set(c, "user_name", nome)
            c.execute("DELETE FROM config WHERE chave='setup_code'")

    def entrar(self, senha):
        if not conferir_senha(senha, self.cfg("password")):
            raise Erro("Senha incorreta.", 403)
        return self.nova_sessao()

    def nova_sessao(self):
        token = secrets.token_urlsafe(32)
        with self.gravar(rev=False) as c:
            c.execute("DELETE FROM sessions WHERE expires<?", (time.time(),))
            c.execute("INSERT INTO sessions VALUES(?,?,?)",
                      (sha(token), secrets.token_urlsafe(32), time.time() + SESSAO_SEGUNDOS))
        return token

    def sessao(self, token):
        if not token:
            return None
        with self.ler() as c:
            return c.execute("SELECT * FROM sessions WHERE token_hash=? AND expires>?",
                             (sha(token), time.time())).fetchone()

    def sair(self, token):
        with self.gravar(rev=False) as c:
            c.execute("DELETE FROM sessions WHERE token_hash=?", (sha(token),))

    def trocar_senha(self, atual, nova, revogar_tokens=False):
        if not isinstance(revogar_tokens, bool):
            raise Erro("O campo revoke_tokens precisa ser true ou false.")
        if not conferir_senha(atual, self.cfg("password")):
            raise Erro("A senha atual está incorreta.", 403)
        cifrada = hash_senha(nova)
        with self.gravar(rev=False) as c:
            self._set(c, "password", cifrada)
            c.execute("DELETE FROM sessions")  # derruba todos os outros aparelhos
            if revogar_tokens:
                c.execute("DELETE FROM tokens")

    def esquecer_senha(self):
        """Apaga a senha, as sessões e os tokens. Devolve (código novo, quantos tokens caíram)."""
        with self.gravar(rev=False) as c:
            c.execute("DELETE FROM config WHERE chave='password'")
            c.execute("DELETE FROM sessions")
            revogados = c.execute("DELETE FROM tokens").rowcount
        return self.novo_codigo(), revogados

    def criar_token(self, nome):
        nome = limpar(nome, "nome do agente", MAX_NOME, obrigatorio=True)
        token = "qa_" + secrets.token_urlsafe(32)
        with self.gravar(rev=False) as c:
            c.execute("INSERT INTO tokens(name,token_hash,created_at) VALUES(?,?,?)", (nome, sha(token), agora_iso()))
        return token

    def tokens(self):
        with self.ler() as c:
            return [dict(x) for x in c.execute("SELECT id,name,created_at,last_used FROM tokens ORDER BY id")]

    def revogar_token(self, token_id):
        with self.gravar(rev=False) as c:
            if not c.execute("DELETE FROM tokens WHERE id=?", (token_id,)).rowcount:
                raise Erro("Este token não existe.", 404)

    def agente_do_token(self, token):
        with self.ler() as c:
            linha = c.execute("SELECT * FROM tokens WHERE token_hash=?", (sha(token),)).fetchone()
        if not linha:
            raise Erro("Token inválido ou revogado.", 401)
        if time.time() - linha["last_used"] > 60:
            with self.gravar(rev=False) as c:
                c.execute("UPDATE tokens SET last_used=? WHERE id=?", (time.time(), linha["id"]))
        return linha["name"]

    def copiar(self, destino):
        try:
            os.close(os.open(destino, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        except FileExistsError:
            raise Erro(f"O arquivo {destino} já existe. Escolha outro nome.") from None
        except OSError as e:
            raise Erro(f"Não consegui criar {destino}: {e.strerror}.") from None
        with self.ler() as origem, contextlib.closing(sqlite3.connect(destino)) as copia:
            origem.backup(copia)


# ---------------------------------------------------------------- envio do webhook

def validar_url(url):
    url = limpar(url, "URL do webhook", 2000)
    if not url:
        return ""
    try:
        p = urllib.parse.urlsplit(url)
        p.port  # levanta ValueError quando a porta é inválida
        valida = p.scheme in ("http", "https") and p.hostname and not p.username and " " not in url and url.isascii()
    except ValueError:
        valida = False
    if not valida:
        raise Erro("URL inválida. Ela precisa começar com https:// (ou http:// na rede local).")
    return url


def assinar(segredo, momento, entrega, corpo):
    mensagem = f"{momento}.{entrega}.".encode() + corpo
    return "sha256=" + hmac.new(segredo.encode(), mensagem, hashlib.sha256).hexdigest()


class _SemRedirecionar(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


_abridor = urllib.request.build_opener(_SemRedirecionar)

ERROS_HTTP = {
    400: "O destino recusou o formato do aviso (400).",
    401: "O destino recusou a assinatura (401). Confira se o segredo é o mesmo nos dois lados "
         "e se o relógio deste computador está certo.",
    404: "O destino não encontrou esta URL (404). Confira o endereço e se a rotina está ativa.",
    413: "O destino achou o aviso grande demais (413).",
    503: "O destino está indisponível agora (503).",
    504: "O destino demorou demais para responder (504).",
}


def enviar_webhook(url, segredo, entrega, corpo):
    """Devolve (código http, erro ou None, se vale repetir)."""
    momento = str(int(time.time()))
    pedido = urllib.request.Request(url, data=corpo, method="POST", headers={
        "Content-Type": "application/json",
        "User-Agent": "quadro-agentes",
        "x-openbot-timestamp": momento,
        "x-openbot-delivery-id": entrega,
        "x-openbot-signature": assinar(segredo, momento, entrega, corpo),
    })
    try:
        with _abridor.open(pedido, timeout=TEMPO_LIMITE) as r:
            return r.status, None, False
    except urllib.error.HTTPError as e:
        e.close()
        if 300 <= e.code < 400:
            return e.code, f"O destino mandou para outro endereço ({e.code}). Use a URL final.", False
        repetir = e.code >= 500 or e.code in (408, 429)
        return e.code, ERROS_HTTP.get(e.code, f"O destino respondeu com erro {e.code}."), repetir
    except (OSError, ValueError) as e:
        return None, _erro_rede(getattr(e, "reason", None) or e), True
    except Exception:  # resposta que não é HTTP
        return None, "O destino não respondeu como um servidor web.", True


def _erro_rede(motivo):
    if isinstance(motivo, TimeoutError):
        return f"O destino não respondeu em {TEMPO_LIMITE} segundos."
    if isinstance(motivo, ssl.SSLCertVerificationError):
        return "O certificado de segurança do destino não é válido."
    if isinstance(motivo, ssl.SSLError):
        return "Não consegui abrir uma conexão segura com o destino."
    if isinstance(motivo, socket.gaierror):
        return "Não encontrei o endereço do destino. Confira a URL e a internet."
    if isinstance(motivo, ConnectionRefusedError):
        return "O destino recusou a conexão. Confira se ele está ligado."
    return "Não consegui falar com o destino. Confira a rede."


# ---------------------------------------------------------------- servidor web

ARQUIVOS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/tema.js": ("tema.js", "text/javascript; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/icone.svg": ("icone.svg", "image/svg+xml"),
}
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; "
       "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


class Limite:
    """Limite de tentativas por endereço. Conta antes de conferir, então pedidos paralelos não escapam."""

    def __init__(self):
        self.trava = threading.Lock()
        self.vezes = {}

    def tentar(self, quem):
        t = time.monotonic()
        with self.trava:
            self.vezes = {k: v for k, v in self.vezes.items() if v[-1] > t - LOGIN_JANELA}
            recentes = [x for x in self.vezes.get(quem, []) if x > t - LOGIN_JANELA]
            if len(recentes) >= LOGIN_FALHAS:
                espera = int(recentes[0] + LOGIN_JANELA - t) + 1
                raise Erro(f"Muitas tentativas. Espere {espera // 60 + 1} min e tente de novo.", 429,
                           {"retry_after": espera})
            self.vezes[quem] = recentes + [t]

    def liberar(self, quem):
        with self.trava:
            self.vezes.pop(quem, None)


class Servidor(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, endereco, quadro, https=False):
        if ":" in endereco[0]:
            self.address_family = socket.AF_INET6
        self.quadro, self.https, self.limite = quadro, https, Limite()
        super().__init__(endereco, Pedido)

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], OSError):  # navegador que fechou a aba não é erro
            super().handle_error(request, client_address)


class Pedido(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version, sys_version = "quadro", ""
    timeout = 30

    def log_message(self, *a):
        pass

    def responder(self, codigo, corpo, tipo="application/json; charset=utf-8", cabecalhos=()):
        if not isinstance(corpo, bytes):
            corpo = json.dumps(corpo, ensure_ascii=False).encode()
        self.send_response(codigo)
        for k, v in (("Content-Type", tipo), ("Content-Length", str(len(corpo))), ("Cache-Control", "no-store"),
                     ("Content-Security-Policy", CSP), ("X-Content-Type-Options", "nosniff"),
                     ("X-Frame-Options", "DENY"), ("Referrer-Policy", "no-referrer"), *cabecalhos):
            self.send_header(k, v)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(corpo)

    def tratar(self):
        self.corpo_lido = False
        try:
            self.tamanho = self.conferir_corpo()
            self.corpo_lido = self.tamanho == 0
            caminho, _, consulta = self.path.partition("?")
            if self.command == "GET" and caminho in ARQUIVOS:
                nome, tipo = ARQUIVOS[caminho]
                with open(os.path.join(RAIZ, "web", nome), "rb") as f:
                    return self.responder(200, f.read(), tipo)
            self.consulta = dict(urllib.parse.parse_qsl(consulta))
            for metodo, padrao, acesso, funcao in ROTAS:
                m = re.fullmatch(padrao, caminho, re.ASCII)
                if m and metodo == self.command:
                    self.autorizar(acesso)
                    dados = self.ler_corpo() if metodo != "GET" else {}
                    codigo, corpo, *cab = funcao(self, dados, *map(int, m.groups()))
                    return self.responder(codigo, corpo, cabecalhos=cab)
            raise Erro("Endereço não encontrado.", 404)
        except Erro as e:
            self.falhar(e.http, {"error": str(e)},
                        [("Retry-After", str(e.extra["retry_after"]))] if "retry_after" in e.extra else [])
        except OSError:
            raise
        except Exception:
            traceback.print_exc()
            self.falhar(500, {"error": "Erro interno do quadro. Veja o terminal do servidor."})

    do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = tratar

    def falhar(self, codigo, corpo, cabecalhos=()):
        if not self.corpo_lido:
            self.close_connection = True  # sobrou corpo na conexão: não dá para reaproveitar
        self.responder(codigo, corpo, cabecalhos=cabecalhos)

    def conferir_corpo(self):
        """Tamanho do corpo. Na dúvida, recusa e fecha: bytes que sobram na conexão virariam outro pedido."""
        if self.headers.defects or self.headers.get_payload():  # uma linha torta esconde os cabeçalhos seguintes
            raise Erro("Cabeçalhos inválidos.")
        if self.headers.get_all("Transfer-Encoding"):
            raise Erro("Envie o cabeçalho Content-Length.", 411)
        tamanhos = self.headers.get_all("Content-Length") or ["0"]
        if len(tamanhos) > 1 or not re.fullmatch(r"\d{1,12}", tamanhos[0], re.ASCII):
            raise Erro("Content-Length inválido.")
        tamanho = int(tamanhos[0])
        if tamanho and self.command == "GET":
            raise Erro("Um pedido GET não pode ter corpo.")
        return tamanho

    def ler_corpo(self):
        if self.tamanho > MAX_CORPO:
            raise Erro(f"O pedido passa do limite de {MAX_CORPO // 1024} KB.", 413)
        bruto = self.rfile.read(self.tamanho)
        self.corpo_lido = True
        if not bruto:
            return {}
        if self.headers.get_content_type() != "application/json":
            raise Erro("Envie os dados como application/json.", 415)
        try:
            dados = json.loads(bruto)
        except (ValueError, RecursionError):
            raise Erro("O corpo não é um JSON válido.") from None
        if not isinstance(dados, dict):
            raise Erro("O corpo precisa ser um objeto JSON.")
        return dados

    def cookie(self):
        for parte in self.headers.get("Cookie", "").split(";"):
            nome, _, valor = parte.strip().partition("=")
            if nome == COOKIE:
                return valor
        return ""

    def cabecalho_cookie(self, valor, idade):
        return ("Set-Cookie", f"{COOKIE}={valor}; Path=/; HttpOnly; SameSite=Strict; Max-Age={idade}"
                + ("; Secure" if self.server.https else ""))

    def autorizar(self, acesso):
        """acesso: "livre", "todos" (usuário ou agente) ou "usuario"."""
        q = self.server.quadro
        self.agente = None
        autorizacao = self.headers.get("Authorization", "")
        if autorizacao:
            tipo, _, token = autorizacao.partition(" ")
            if tipo.lower() != "bearer":
                raise Erro("Use Authorization: Bearer <token>.", 401)
            self.agente = q.agente_do_token(token.strip())
            if acesso == "usuario":
                raise Erro("Só o usuário, pela tela, pode fazer isto.", 403)
            return
        if self.command != "GET":
            origem = self.headers.get("Origin")
            if origem is not None and urllib.parse.urlsplit(origem).netloc != self.headers.get("Host"):
                raise Erro("Pedido vindo de outro site foi recusado.", 403)
        if acesso == "livre":
            return
        sessao = q.sessao(self.cookie())
        if not sessao:
            raise Erro("Entre com a sua senha para continuar.", 401)
        if self.command != "GET" and not hmac.compare_digest(
                self.headers.get("X-CSRF-Token", "").encode(), sessao["csrf"].encode()):
            raise Erro("A página ficou velha. Recarregue e tente de novo.", 403)

    def ator(self, dados):
        if self.agente:
            return Ator("agent", limpar(dados.get("as"), "as", MAX_NOME) or self.agente)
        return Ator("user", self.server.quadro.cfg("user_name", "Usuário"))

    # ---- acesso
    def r_status(self, _):
        q = self.server.quadro
        sessao = q.sessao(self.cookie())
        return 200, {"configured": q.configurado(), "logged_in": bool(sessao),
                     "csrf": sessao["csrf"] if sessao else None}

    def _com_limite(self, acao):
        quem = self.client_address[0]
        self.server.limite.tentar(quem)
        resultado = acao()
        self.server.limite.liberar(quem)
        return resultado

    def _logado(self, token):
        return (200, {"csrf": self.server.quadro.sessao(token)["csrf"]},
                self.cabecalho_cookie(token, SESSAO_SEGUNDOS))

    def r_setup(self, d):
        q = self.server.quadro
        self._com_limite(lambda: q.primeiro_acesso(d.get("code"), d.get("password"), d.get("name")))
        return self._logado(q.nova_sessao())

    def r_login(self, d):
        return self._logado(self._com_limite(lambda: self.server.quadro.entrar(d.get("password"))))

    def r_logout(self, _):
        self.server.quadro.sair(self.cookie())
        return 200, {}, self.cabecalho_cookie("", 0)

    def r_senha(self, d):
        q = self.server.quadro
        self._com_limite(lambda: q.trocar_senha(d.get("current"), d.get("new"), d.get("revoke_tokens", False)))
        return self._logado(q.nova_sessao())

    # ---- quadro
    def r_board(self, _):
        q, board = self.server.quadro, self.numero("board", PRINCIPAL)
        rev = q.rev()  # lido antes dos cards: na dúvida a tela busca de novo
        if self.consulta.get("rev") == str(rev):
            return 200, {"rev": rev, "changed": False}
        ajustes = q.ajustes()
        return 200, {"rev": rev, "changed": True, "board_id": board, "cards": q.listar(board=board),
                     "boards": q.quadros(), "parents": q.ligados(board),
                     "columns": [{"id": k, "name": v} for k, v in COLUNAS.items()],
                     "connected": bool(ajustes["webhook_url"] and ajustes["webhook_secret_saved"]),
                     "delivery_problem": q.problema_de_entrega(), "user_name": ajustes["user_name"]}

    def numero(self, nome, padrao=None):
        valor = self.consulta.get(nome)
        if valor is None:
            return padrao
        if not re.fullmatch(r"\d{1,15}", valor, re.ASCII):
            raise Erro(f"O parâmetro {nome} precisa ser um número.")
        return int(valor)

    def r_listar(self, _):
        return 200, {"cards": self.server.quadro.listar(
            self.consulta.get("column"), self.consulta.get("archived") == "1",
            self.numero("board", PRINCIPAL), self.numero("parent"))}

    def r_quadros(self, _):
        return 200, {"boards": self.server.quadro.quadros()}

    def r_criar_quadro(self, d):
        return 201, self.server.quadro.criar_quadro(d.get("name"))

    def r_editar_quadro(self, d, i):
        return 200, self.server.quadro.editar_quadro(i, d)

    def r_ligar(self, d, i):
        if "board_id" not in d:
            raise Erro("Falta o campo board_id (use null para tirar a ligação).")
        return 200, self.server.quadro.ligar(self.ator(d), i, d["board_id"])

    def r_itens(self, _, i):
        return 200, {"items": self.server.quadro.itens(i)}

    def r_novos_itens(self, d, i):
        titulos = d["titles"] if "titles" in d else [d.get("title")]
        return 201, {"items": self.server.quadro.novos_itens(self.ator(d), i, titulos)}

    def r_mudar_item(self, d, i, item):
        return 200, self.server.quadro.mudar_item(self.ator(d), i, item, d.get("done"), d.get("title"))

    def r_apagar_item(self, _, i, item):
        self.server.quadro.apagar_item(i, item)
        return 200, {}

    def r_criar(self, d):
        return 201, self.server.quadro.criar(self.ator(d), d)

    def r_mostrar(self, _, i):
        return 200, self.server.quadro.mostrar(i)

    def r_editar(self, d, i):
        return 200, self.server.quadro.editar(self.ator(d), i, d)

    def r_mover(self, d, i):
        return 200, self.server.quadro.mover(self.ator(d), i, d.get("column"), d.get("before_id"))

    def r_comentar(self, d, i):
        return 201, self.server.quadro.comentar(self.ator(d), i, d.get("text"))

    def r_mandar(self, d, i):
        return 200, self.server.quadro.mandar(self.ator(d), i)

    def r_arquivar(self, d, i):
        return 200, self.server.quadro.arquivar(self.ator(d), i, True)

    def r_restaurar(self, d, i):
        return 200, self.server.quadro.arquivar(self.ator(d), i, False)

    # ---- configurações
    def r_ajustes(self, _):
        return 200, self.server.quadro.ajustes()

    def r_salvar_ajustes(self, d):
        self.server.quadro.salvar_ajustes(d)
        return self.r_ajustes(d)

    def r_testar(self, d):
        return 202, {"id": self.server.quadro.testar_webhook(self.ator(d))}

    def r_entregas(self, _):
        return 200, {"deliveries": self.server.quadro.entregas()}

    def r_reenviar(self, _, i):
        self.server.quadro.reenviar(i)
        return 202, {}

    def r_tokens(self, _):
        return 200, {"tokens": self.server.quadro.tokens()}

    def r_criar_token(self, d):
        return 201, {"token": self.server.quadro.criar_token(d.get("name"))}

    def r_revogar(self, _, i):
        self.server.quadro.revogar_token(i)
        return 200, {}


ID = r"(\d{1,15})"
ROTAS = [
    ("GET", "/api/status", "livre", Pedido.r_status),
    ("POST", "/api/setup", "livre", Pedido.r_setup),
    ("POST", "/api/login", "livre", Pedido.r_login),
    ("POST", "/api/logout", "usuario", Pedido.r_logout),
    ("POST", "/api/password", "usuario", Pedido.r_senha),
    ("GET", "/api/board", "todos", Pedido.r_board),
    ("GET", "/api/boards", "todos", Pedido.r_quadros),
    ("POST", "/api/boards", "todos", Pedido.r_criar_quadro),
    ("PATCH", f"/api/boards/{ID}", "usuario", Pedido.r_editar_quadro),
    ("GET", "/api/cards", "todos", Pedido.r_listar),
    ("POST", "/api/cards", "todos", Pedido.r_criar),
    ("GET", f"/api/cards/{ID}", "todos", Pedido.r_mostrar),
    ("PATCH", f"/api/cards/{ID}", "todos", Pedido.r_editar),
    ("POST", f"/api/cards/{ID}/move", "todos", Pedido.r_mover),
    ("POST", f"/api/cards/{ID}/comments", "todos", Pedido.r_comentar),
    ("POST", f"/api/cards/{ID}/link", "todos", Pedido.r_ligar),
    ("GET", f"/api/cards/{ID}/items", "todos", Pedido.r_itens),
    ("POST", f"/api/cards/{ID}/items", "todos", Pedido.r_novos_itens),
    ("PATCH", f"/api/cards/{ID}/items/{ID}", "todos", Pedido.r_mudar_item),
    ("DELETE", f"/api/cards/{ID}/items/{ID}", "todos", Pedido.r_apagar_item),
    ("POST", f"/api/cards/{ID}/send", "usuario", Pedido.r_mandar),
    ("POST", f"/api/cards/{ID}/archive", "usuario", Pedido.r_arquivar),
    ("POST", f"/api/cards/{ID}/restore", "usuario", Pedido.r_restaurar),
    ("GET", "/api/settings", "usuario", Pedido.r_ajustes),
    ("PUT", "/api/settings", "usuario", Pedido.r_salvar_ajustes),
    ("POST", "/api/settings/test", "usuario", Pedido.r_testar),
    ("GET", "/api/deliveries", "usuario", Pedido.r_entregas),
    ("POST", f"/api/deliveries/{ID}/resend", "usuario", Pedido.r_reenviar),
    ("GET", "/api/tokens", "usuario", Pedido.r_tokens),
    ("POST", "/api/tokens", "usuario", Pedido.r_criar_token),
    ("DELETE", f"/api/tokens/{ID}", "usuario", Pedido.r_revogar),
]


def servir(quadro, host, porta, https):
    try:
        servidor = Servidor((host, porta), quadro, https)
    except (OSError, OverflowError) as e:
        raise Erro(f"Não consegui abrir {host}:{porta}: {getattr(e, 'strerror', None) or e}. "
                   "Tente outra porta com --port.") from None
    parar = threading.Event()
    fila = threading.Thread(target=quadro.trabalhar, args=(parar,), daemon=True)
    fila.start()
    print(f"Quadro de Agentes em http://{f'[{host}]' if ':' in host else host}:{servidor.server_port}")
    if host not in ("127.0.0.1", "::1", "localhost") and not https:
        print("ATENÇÃO: o quadro está aberto para a rede e sem HTTPS. Leia a parte de segurança do README.")
    if not quadro.configurado():
        print(f"\nPrimeiro acesso. Código de instalação: {quadro.novo_codigo()}\n")
    print("Para parar: Ctrl+C", flush=True)

    def terminar(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, terminar)
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        parar.set()
        quadro.acordar.set()
        servidor.server_close()
        print("Quadro parado.")


# ---------------------------------------------------------------- linha de comando

# O que vem do quadro nunca pode parecer com a estrutura da saída: textos longos levam "| " em cada linha,
# e o resto sai em uma linha só. O tipo do autor vem sempre antes do nome, que qualquer agente escolhe.
def uma_linha(texto):
    return " ".join(_INVISIVEIS.sub("", texto).split())


def bloco(texto):
    def limpa(x):  # U+200D fica: ele junta as partes de um emoji composto
        return _INVISIVEIS.sub(lambda m: m[0] if m[0] == "\u200d" else "", x)
    return "\n".join(("| " + limpa(x)).rstrip() for x in texto.splitlines())


def autor(x, tipo="kind"):
    return f"{'USUÁRIO' if x[tipo] == 'user' else 'AGENTE'} | {uma_linha(x['author'])}"


def em_json(dados):
    """JSON legível em que nem os separadores de linha Unicode quebram a linha."""
    texto = json.dumps(dados, ensure_ascii=False, indent=2)
    return re.sub("[\x7f-\x9f\u2028\u2029]", lambda m: f"\\u{ord(m[0]):04x}", texto)


_TEXTO = r'"(?:[^"\\]|\\.)*"'
_VALOR = rf"(?:\(vazio\)|{_TEXTO}(?:, {_TEXTO})*)"
_MUDANCA = re.compile(f"{_VALOR} → {_VALOR}")


def descrever(x):
    """Frase de uma linha do histórico. Tudo o que alguém escreveu sai entre aspas."""
    de, para, d = (COLUNAS.get(x["from_col"]), COLUNAS.get(x["to_col"]), uma_linha(x["detail"]))
    if d and not (x["action"] in EDICOES.values() and _MUDANCA.fullmatch(d)):
        d = aspas(d)  # nomes, e mudanças gravadas antes de os valores terem aspas
    return {
        "criado": f"criou o card em {para}",
        "movido": f"moveu de {de} para {para}",
        "enviado": "mandou para os agentes de novo",
        "responsavel": f"definiu o responsável: {d}" if d else "tirou o responsável",
        "ligado": f"ligou ao quadro: {d}" if d else "desligou do sub-quadro",
        "arquivado": "arquivou o card",
        "restaurado": "restaurou o card",
        "titulo": f"mudou o título: {d}",
        "descricao": "mudou a descrição",
        "prazo": f"mudou o prazo: {d}",
        "prioridade": f"mudou a prioridade: {d}",
        "etiquetas": f"mudou as etiquetas: {d}",
    }[x["action"]]


def imprimir_itens(itens):
    for x in itens:
        extra = f"  [{x['column']}]" + (f"  ({uma_linha(x['assignee'])})" if x["assignee"] else "") if x["card_id"] else ""
        print(f"[{'x' if x['done'] else ' '}] {x['id']}  {uma_linha(x['title'])}{extra}")


def ler_importacao(caminho):
    try:
        if caminho == "-":
            bruto = sys.stdin.buffer.read(MAX_IMPORTACAO + 1)
        else:
            with open(caminho, "rb") as f:
                bruto = f.read(MAX_IMPORTACAO + 1)
    except OSError as e:
        raise Erro(f"Não consegui ler {caminho}: {e.strerror}.") from None
    if len(bruto) > MAX_IMPORTACAO:
        raise Erro(f"O arquivo passa do limite de {MAX_IMPORTACAO // 2 ** 20} MB.")
    try:
        return json.loads(bruto.decode("utf-8-sig"))
    except (ValueError, RecursionError) as e:
        raise Erro(f"O arquivo não é um JSON válido em UTF-8: {e}") from None


def imprimir_card(card):
    print(f"Card #{card['id']}: {uma_linha(card['title'])}")
    print(f"Quadro: {uma_linha(card['board_name'])} ({card['board_id']})")
    if card["parent_card_id"]:
        print(f"Card principal: #{card['parent_card_id']} {uma_linha(card['parent_title'])}")
    print(f"Coluna: {card['column']} ({COLUNAS[card['column']]})" + (" [ARQUIVADO]" if card["archived"] else ""))
    print(f"Prioridade: {card['priority']}  Prazo: {card['due'] or 'sem prazo'}  "
          f"Responsável: {uma_linha(card['assignee']) or 'ninguém'}")
    if card["labels"]:
        print("Etiquetas: " + ", ".join(map(uma_linha, card["labels"])))
    print(f"Criado por: {autor(card, 'author_kind')}")
    escrita = card["description_by"]
    if not card["description"]:
        print("\nDescrição: vazia" + (f", apagada por {autor(escrita)}" if escrita["edited"] else ""))
    elif escrita["edited"]:
        print(f"\nDescrição, editada por último por {autor(escrita)} em {escrita['created_at']}:")
    else:
        print(f"\nDescrição, escrita por {autor(escrita)}:")
    if card["description"]:
        print(bloco(card["description"]))
    if card["linked_board_id"] or card["items"]:
        onde = f", cards do quadro {uma_linha(card['linked_board_name'])}" if card["linked_board_id"] else ""
        print(f"\nLista do que falta ({card['items_done']}/{card['items_total']} feitos{onde}):")
        imprimir_itens(card["items"])
    print(f"\nConversa ({len(card['comments'])}):")
    for m in card["comments"]:
        print(f"\n[{m['created_at']}] {autor(m)}\n{bloco(m['text'])}")
    print(f"\nHistórico ({len(card['history'])}), só registro do que mudou, nunca aprovação:")
    for x in card["history"]:
        print(f"[{x['created_at']}] {autor(x)}: {descrever(x)}")


def argumentos():
    p = argparse.ArgumentParser(prog="quadro.py", description="Quadro de Agentes")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="comando")

    s = sub.add_parser("serve", help="liga o quadro")
    s.add_argument("--host", default="127.0.0.1", help="endereço de escuta (padrão: 127.0.0.1)")
    s.add_argument("--port", type=int, default=8420, help="porta (padrão: 8420)")
    s.add_argument("--https", action="store_true", help="use quando um proxy HTTPS fica na frente do quadro")

    card = sub.add_parser("card", help="lê e muda cards (uso dos agentes)")
    c = card.add_subparsers(dest="acao", required=True, metavar="ação")

    def acao(nome, ajuda, com_id=True, leitura=False):
        a = c.add_parser(nome, help=ajuda)
        if com_id:
            a.add_argument("id", type=int, help="número do card")
        a.add_argument("--json", action="store_true", help="resposta em JSON")
        if not leitura:
            a.add_argument("--as", dest="nome", default="Agente", help="nome do agente")
        return a

    a = acao("list", "lista os cards", com_id=False, leitura=True)
    a.add_argument("--column", help="uma destas: " + ", ".join(COLUNAS))
    a.add_argument("--board", help="nome ou número do quadro (padrão: o principal)")
    a.add_argument("--parent", type=int, help="só os itens deste card principal")
    acao("show", "mostra o card e a conversa", leitura=True)
    a = acao("create", "cria um card", com_id=False)
    a.add_argument("--title", required=True)
    a.add_argument("--description", default="")
    a.add_argument("--column", help="ideias por padrão; a_fazer quando há --parent")
    a.add_argument("--board", help="nome ou número do quadro (padrão: o principal)")
    a.add_argument("--parent", type=int, help="card principal de onde este item vem")
    a.add_argument("--priority", default="media", help="uma destas: " + ", ".join(PRIORIDADES))
    a.add_argument("--due", default="", help="prazo, AAAA-MM-DD")
    a.add_argument("--label", action="append", default=[], help="etiqueta; repita para várias")
    a.add_argument("--assignee", default="", help="responsável")
    a = acao("move", "move o card")
    a.add_argument("coluna", help="uma destas: " + ", ".join(COLUNAS))
    a = acao("comment", "comenta no card")
    a.add_argument("--text", help="texto; sem isto, lê da entrada padrão")
    a = acao("assign", "define o responsável")
    a.add_argument("responsavel", metavar="nome", help='responsável; use "" para tirar')

    a = acao("link", "liga o card a um sub-quadro; os itens da lista viram cards")
    a.add_argument("--board", required=True, help="nome ou número do sub-quadro")

    b = sub.add_parser("board", help="lista e cria quadros")
    b = b.add_subparsers(dest="acao", required=True, metavar="ação")
    b.add_parser("list", help="lista os quadros").add_argument("--json", action="store_true")
    a = b.add_parser("create", help="cria um sub-quadro")
    a.add_argument("--name", required=True)
    a.add_argument("--json", action="store_true")

    i = sub.add_parser("item", help="lista do que falta de um card")
    i = i.add_subparsers(dest="acao", required=True, metavar="ação")
    for nome, ajuda in (("list", "mostra a lista"), ("add", "acrescenta um item"),
                        ("done", "marca o item como feito"), ("undo", "desmarca o item")):
        a = i.add_parser(nome, help=ajuda)
        a.add_argument("id", type=int, metavar="card", help="número do card")
        a.add_argument("--json", action="store_true")
        if nome != "list":
            a.add_argument("--as", dest="nome", default="Agente", help="nome do agente")
        if nome == "add":
            a.add_argument("--title", required=True)
        if nome in ("done", "undo"):
            a.add_argument("item", type=int, help="número do item")

    a = sub.add_parser("import", help="cria cards, listas e quadros de um arquivo JSON, tudo ou nada")
    a.add_argument("arquivo", help="arquivo JSON, ou - para a entrada padrão")
    a.add_argument("--dry-run", action="store_true", help="só confere, sem gravar")
    a.add_argument("--as", dest="nome", default="Agente", help="nome de quem importa")

    t = sub.add_parser("token", help="tokens da API para agentes")
    t = t.add_subparsers(dest="acao", required=True, metavar="ação")
    t.add_parser("create", help="cria um token").add_argument("nome", help="nome do agente")
    t.add_parser("list", help="lista os tokens")
    t.add_parser("revoke", help="revoga um token").add_argument("id", type=int)

    sub.add_parser("reset-password", help="apaga a senha, as sessões e os tokens e mostra um novo código de instalação")
    sub.add_parser("backup", help="copia os dados com o quadro ligado").add_argument("arquivo")
    return p


def cli_card(q, a):
    ator = Ator("agent", limpar(getattr(a, "nome", None), "--as", MAX_NOME) or "Agente")
    if a.acao == "list":
        board = q.achar_quadro(a.board) if a.board is not None else PRINCIPAL
        if a.parent is not None and a.board is None:
            board = q.mostrar(a.parent)["linked_board_id"] or PRINCIPAL
        cards = q.listar(a.column, board=board, pai=a.parent)
        if a.json:
            print(em_json(cards))
        elif not cards:
            print("Nenhum card.")
        else:
            for x in cards:
                print(f"#{x['id']}  [{x['column']}]  {uma_linha(x['title'])}"
                      + (f"  {x['items_done']}/{x['items_total']}" if x["items_total"] else "")
                      + (f"  ({uma_linha(x['assignee'])})" if x["assignee"] else "")
                      + (f"  de #{x['parent_card_id']} {uma_linha(x['parent_title'])}" if x["parent_card_id"] else ""))
        return
    if a.acao == "show":
        card, frase = q.mostrar(a.id), None
    elif a.acao == "create":
        card = q.criar(ator, {"title": a.title, "description": a.description, "column": a.column,
                              "priority": a.priority, "due": a.due, "labels": a.label, "assignee": a.assignee,
                              "board_id": q.achar_quadro(a.board) if a.board is not None else None,
                              "parent_card_id": a.parent})
        frase = f"Card #{card['id']} criado em {card['column']}."
    elif a.acao == "move":
        card = q.mover(ator, a.id, a.coluna)
        frase = f"Card #{a.id} está em {a.coluna}."
    elif a.acao == "comment":
        texto = a.text
        if texto is None:
            if sys.stdin.isatty():
                raise Erro("Falta o texto. Use --text ou mande o texto pela entrada padrão.")
            texto = sys.stdin.buffer.read(MAX_CORPO).decode("utf-8", "replace")
        card = q.comentar(ator, a.id, texto)
        frase = f"Comentário de {ator.nome} no card #{a.id}."
    elif a.acao == "link":
        card = q.ligar(ator, a.id, q.achar_quadro(a.board))
        frase = f"Card #{a.id} ligado ao quadro {card['linked_board_name']}, com {card['items_total']} itens."
    else:
        card = q.editar(ator, a.id, {"assignee": a.responsavel})
        frase = f"Responsável do card #{a.id}: {card['assignee'] or 'ninguém'}."
    if a.json:
        print(em_json(card))
    elif frase:
        print(frase)
    else:
        imprimir_card(card)


def cli_board(q, a):
    if a.acao == "create":
        x = q.criar_quadro(a.name)
        print(em_json(x) if a.json else f"Quadro {x['id']} criado: {uma_linha(x['name'])}.")
        return
    quadros = q.quadros()
    if a.json:
        print(em_json(quadros))
        return
    for x in quadros:
        print(f"{x['id']}  {uma_linha(x['name'])}  {x['card_count']} cards" + ("  [ARQUIVADO]" if x["archived"] else ""))


def cli_item(q, a):
    ator = Ator("agent", limpar(getattr(a, "nome", None), "--as", MAX_NOME) or "Agente")
    if a.acao == "list":
        saida = q.itens(a.id)
        if not a.json:
            imprimir_itens(saida)
            if not saida:
                print("A lista está vazia.")
            return
    elif a.acao == "add":
        saida = q.novos_itens(ator, a.id, [a.title])[0]
    else:
        saida = q.mudar_item(ator, a.id, a.item, feito=a.acao == "done")
    if a.json:
        print(em_json(saida))
    else:
        imprimir_itens([saida])


def main(argv=None):
    os.umask(0o077)
    for saida in (sys.stdout, sys.stderr):
        if hasattr(saida, "reconfigure"):
            saida.reconfigure(encoding="utf-8", errors="replace")
    a = argumentos().parse_args(argv)
    try:
        q = Quadro()
        if a.cmd == "serve":
            servir(q, a.host, a.port, a.https)
        elif a.cmd in ("card", "item"):
            for campo in ("id", "parent"):
                if getattr(a, campo, None) is not None:
                    _id(getattr(a, campo), "número do card")
            (cli_card if a.cmd == "card" else cli_item)(q, a)
        elif a.cmd == "board":
            cli_board(q, a)
        elif a.cmd == "import":
            dados, ator = ler_importacao(a.arquivo), Ator("agent", limpar(a.nome, "--as", MAX_NOME) or "Agente")
            try:
                conta, frase = q.importar(ator, dados, a.dry_run), "Importado"
            except Ensaio as e:
                conta, frase = e.args[0], "Arquivo certo, nada foi gravado. Seriam criados"
            print(f"{frase}: {conta['boards']} quadros, {conta['cards']} cards e {conta['items']} itens simples.")
        elif a.cmd == "token":
            if a.acao == "create":
                print("Guarde este token agora; ele não aparece de novo:\n" + q.criar_token(a.nome))
            elif a.acao == "list":
                for t in q.tokens():
                    print(f"{t['id']}  {uma_linha(t['name'])}  criado em {t['created_at']}")
            else:
                q.revogar_token(a.id)
                print("Token revogado.")
        elif a.cmd == "reset-password":
            codigo, tokens = q.esquecer_senha()
            print("Senha apagada e todas as sessões encerradas.")
            print("Nenhum token de agente para revogar." if not tokens else
                  f"{tokens} {'token de agente revogado' if tokens == 1 else 'tokens de agentes revogados'}. "
                  "Quem usa a API precisa de um token novo.")
            print(f"Abra o quadro e use o código de instalação: {codigo}")
        else:
            q.copiar(a.arquivo)
            print(f"Cópia salva em {a.arquivo}. Ela contém o segredo do webhook: guarde bem.")
    except Erro as e:
        print(f"Erro: {e}", file=sys.stderr)
        return 1
    except sqlite3.Error as e:
        print(f"Erro no banco de dados: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
