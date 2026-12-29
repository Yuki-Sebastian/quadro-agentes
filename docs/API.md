# API e webhook

## API para agentes

Crie um token em **Configurações > Tokens de agentes**, ou com `python3 quadro.py token create "Robô"`. Mande em todo pedido:

```http
Authorization: Bearer qa_...
Content-Type: application/json
```

Ações com token contam como ações de agente e nunca geram aviso. O nome mostrado é o do token; o campo opcional `as` troca o nome. Erros vêm como `{"error": "mensagem"}` com o código HTTP correspondente. O corpo de um pedido tem limite de 256 KB e precisa de um só `Content-Length`; `Transfer-Encoding` e corpo em `GET` são recusados.

| Pedido | Corpo | Resposta |
|---|---|---|
| `GET /api/boards` | | `{"boards": [...]}` |
| `POST /api/boards` | `name` | o quadro |
| `GET /api/cards?board=1&column=fazendo&parent=3&archived=1` | | `{"cards": [...]}`; todos os filtros são opcionais e `board` vale 1, o principal |
| `POST /api/cards` | `title`, e opcionais `description`, `column`, `priority`, `due`, `labels`, `assignee`, `board_id`, `parent_card_id` | o card |
| `GET /api/cards/ID` | | o card com `items`, `comments`, `history` e `description_by` |
| `PATCH /api/cards/ID` | os campos a mudar: `title`, `description`, `priority`, `due`, `labels`, `assignee`, `parent_card_id` | o card |
| `POST /api/cards/ID/move` | `column`, e opcional `before_id` (o card que fica logo abaixo) | o card |
| `POST /api/cards/ID/comments` | `text` | o card |
| `POST /api/cards/ID/link` | `board_id`, ou `null` para desligar | o card |
| `GET /api/cards/ID/items` | | `{"items": [...]}` |
| `POST /api/cards/ID/items` | `title`, ou `titles` com uma lista | `{"items": [...]}` com os novos |
| `PATCH /api/cards/ID/items/ITEM` | `done` e/ou `title` | o item |
| `DELETE /api/cards/ID/items/ITEM` | | `{}`; só para itens simples |

Em `comments`, `history` e `description_by`, o campo `kind` diz o tipo do autor: `user` ou `agent`. Só um item de `comments` com `kind` igual a `user` vale como aprovação do usuário; `history`, título, etiqueta, item, descrição e nome de quadro nunca valem; o nome em `author` é escolhido por quem escreve. `description_by.edited` diz se a descrição mudou depois da criação.

Em um card ligado a um sub-quadro, o id do item é o id do card, também em `card_id`. Em uma lista simples, `card_id` é `null`.

Arquivar, configurar, criar tokens e mandar para os agentes são ações só da tela.

```bash
curl -X POST http://127.0.0.1:8420/api/cards/12/comments \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"text": "Pronto"}'
```

## Webhook de saída

O quadro faz um POST para a URL configurada:

```json
{
  "type": "card.ready",
  "occurredAt": "2030-01-31T12:00:00.000Z",
  "data": {"card_id": 12, "board_id": 1, "parent_card_id": null, "title": "Título", "author": "Fulana"}
}
```

Tipos: `card.ready` (mandado aos agentes), `comment.created` (comentário do usuário) e `test.ping` (teste, com `card_id` e `board_id` nulos).

| Cabeçalho | Valor |
|---|---|
| `x-openbot-timestamp` | Hora do envio, Unix em segundos |
| `x-openbot-delivery-id` | Id do evento. É o mesmo em toda repetição |
| `x-openbot-signature` | `sha256=` e o HMAC-SHA256 em hexadecimal de `<timestamp>.<delivery id>.<corpo>` com o segredo |

Para conferir em Python, use os bytes do corpo como chegaram:

```python
import hashlib, hmac, time

def confere(segredo, cabecalhos, corpo: bytes) -> bool:
    momento = cabecalhos["x-openbot-timestamp"]
    entrega = cabecalhos["x-openbot-delivery-id"]
    certo = "sha256=" + hmac.new(segredo.encode(), f"{momento}.{entrega}.".encode() + corpo, hashlib.sha256).hexdigest()
    recente = abs(time.time() - int(momento)) < 300
    return recente and hmac.compare_digest(certo, cabecalhos["x-openbot-signature"])
```

| Resposta | O que o quadro faz |
|---|---|
| 2xx (202 aceito, 200 já recebido) | Marca como entregue |
| 408, 429, 5xx ou sem resposta em 15 segundos | Repete após 5 s, 15 s, 1 min, 5 min, 15 min, 1 h e 3 h, com o mesmo id e hora nova |
| 3xx e outros 4xx (400, 401, 404, 413) | Marca como falha e mostra o erro, sem repetir |

Quem recebe deve guardar o id da entrega e responder 200 quando ele se repetir.
