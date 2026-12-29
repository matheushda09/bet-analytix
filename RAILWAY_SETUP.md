# Deploy no Railway

Este projeto está pronto para rodar no Railway com múltiplas instâncias simultâneas, cada uma com seu próprio ENV e banco SQLite.

## Arquivos novos

- `railway.json` — configura build (Dockerfile) e deploy (`python run_railway.py`).
- `run_railway.py` — runner que sobe N instâncias do bot em subprocessos, separando bancos e configs por padrão.
- `RAILWAY_ENVIRONMENT_EXAMPLE.txt` — exemplo completo das variáveis.

## Como funciona

`run_railway.py` lê a variável `RAILWAY_INSTANCES` e sobe uma instância para cada nome, por exemplo:

```env
RAILWAY_INSTANCES=MAIN,RENAN,TARIK
```

Cada instância roda como um processo independente. Você pode isolar configs usando prefixos:

```env
RENAN_DISCORD_USER_TOKEN=...
RENAN_COPYTRADE_BANKROLL_ID=...
TARIK_DISCORD_USER_TOKEN=...
TARIK_COPYTRADE_BANKROLL_ID=...
```

Ou criar um service separado no Railway para cada instância e usar variáveis sem prefixo.

O runner também separa automaticamente os bancos SQLite:

- `MAIN` → `data/main_notified_bets.sqlite3`
- `RENAN` → `data/renan_discord_signals.sqlite3`
- `TARIK` → `data/tarik_discord_signals.sqlite3`

## Passo a passo no Railway

1. Crie um projeto no Railway.
2. Faça deploy a partir deste repositório.
3. No dashboard do service, vá em **Variables**.
4. Cole o conteúdo de `RAILWAY_ENVIRONMENT_EXAMPLE.txt` (ajustando com seus dados reais).
5. Adicione um **Volume** montado em `/app/data`.
6. O `railway.json` já define o start command como `python run_railway.py`.
7. Deploy.

## Agenda esportiva compartilhada

As instancias Discord podem compartilhar o cache de eventos:

```env
SPORTS_EVENT_MATCHING_MODE=shadow
SPORTS_EVENT_CACHE_PATH=data/sports_schedule.sqlite3
```

Mantenha essas variaveis sem prefixo (`MATHEUS_`, `RENAN_`, etc.) quando todas
as instancias rodam no mesmo container. Assim, os subprocessos usam o mesmo
SQLite/WAL, lock e controle de cotas; uma consulta feita por uma instancia
atende as demais. O arquivo precisa ficar no volume persistente montado em
`/app/data`.

Comece em `shadow`, valide os logs `sports_event_match` e a tabela
`sports_event_matches` de cada banco Discord. Depois troque para `enabled`.
O guia completo esta em `SPORTS_EVENT_MATCHING.md`.

## Userbot

O userbot precisa de uma sessão MTProto (`*.session`). Gere localmente:

```bash
python userbot_login.py
```

Depois faça upload do arquivo gerado em `data/telegram_userbot.session` para o volume do Railway.

## Múltiplos services vs um service só

- **Um service só**: coloque todas as instâncias em `RAILWAY_INSTANCES` e use prefixos. Mais barato no Hobby.
- **Um service por instância**: crie services separados no Railway, cada um com suas próprias Variables, e use `RAILWAY_INSTANCES=RENAN` (etc). Melhor isolamento, mas consome mais recursos.

## Custo

O plano Hobby do Railway inclui USD 5 de crédito por mês. Rodar várias instâncias 24/7 pode extrapolar esse crédito dependendo do consumo de CPU/RAM. Acompanhe o billing no dashboard.

## Atenção

- Nunca commite tokens, senhas ou arquivos `.env` no repositório.
- A `.dockerignore` já impede que `.env`, `data/` e logs entrem na imagem.
- Self-bots do Discord violam os Termos de Serviço. Use por conta e risco.

## Canal de sinais SelentyAPP

Todas as instancias Discord (Matheus, Renan, Tarik) tambem escutam o canal de
sinais EV+ publicado pelo webhook SelentyAPP (canal `1535375051170513049`,
webhook `1577301804142563369`). O 👍 (ou ❤️ para multipla) do admin funciona
igual ao canal do PeixeEsperto: planilha no Bet-Analytix, manda a DM de
confirmacao, aceita ajuste de stake pela resposta e o ❌ para desplanilhar.

- As apostas entram no tipster **Selenty** do Bet-Analytix
  (`DISCORD_SELENTY_TIPSTER_NAME` para mudar).
- Vale para qualquer sinal do canal, inclusive `FORA DOS FILTROS`, `ENCERRADA`,
  `RETIRADA` e sem referencia; a DM avisa o status, EV negativo, jogo iniciado etc.
- Stake em % de uma banca fixa de R$10.000 (`DISCORD_STAKE_BANKROLL`; use
  `atual` para o capital do Bet-Analytix), exceto casas com banca propria em
  `DISCORD_STAKE_BANKROLL_BY_BOOKMAKER_JSON` (padrao: Bet25 = R$1.000): a
  "Stake sugerida (¼ Kelly)" do sinal (a "opção ½ Kelly" e ignorada); sem
  ela, ¼ Kelly calculado pelo bot com o "Edge calibrado" do sinal (ou o EV,
  se nao houver edge), teto de 1%; senao 0,5%.
- Teto de stake por casa/faixa de odd em `DISCORD_STAKE_LIMITS_JSON` (padrao:
  superodd 99play com odd de 1,5 a 1,8 = no maximo R$50).
- Casas com comissao (ex.: Bet25 Zero Margin) sao planilhadas com a odd liquida.
- Observacao da aposta: odd justa, EV, stake sugerida e o bloco inteiro de
  "Odd justa por referencia" (alem de grau, status e avisos do sinal).
- A conta Discord de cada perfil precisa participar do servidor desse canal; se
  nao tiver acesso, o bot avisa por DM ao iniciar.
- Variaveis opcionais `DISCORD_SELENTY_*` em `RAILWAY_ENVIRONMENT_EXAMPLE.txt`.

## Adicionando um perfil novo

1. Acrescente o nome em `RAILWAY_INSTANCES` (ex.: `...,NOVO`).
2. Crie as variaveis `NOVO_*` do modelo no fim de `RAILWAY_ENVIRONMENT_EXAMPLE.txt`.
   Obrigatorias: token do bot, canal PeixeEsperto, usuario que reage e o ID da
   banca (o numero da URL `https://app.bet-analytix.com/bankroll/<ID>`).
   `DISCORD_GUILD_ID` e `COPYTRADE_BANKROLL_INTERNAL_ID` sao opcionais: o bot
   descobre o `id_bankroll` pela API.
3. No Discord Developer Portal do bot: ligue **Message Content Intent** e
   convide o bot para o servidor com acesso de leitura (ver canal e historico)
   aos dois canais.
4. Ao ligar, se a banca nao abrir ou o canal SelentyAPP nao estiver visivel, o
   bot avisa o usuario por DM.

## Encaminhamento de outro chat do Telegram por webhook

O FORWARDER pode encaminhar chats extras para webhooks do Discord usando a
mesma conta do Telegram (uma segunda instancia com a mesma sessao derrubaria a
conexao). Variaveis `TF_WEBHOOK_SOURCE_CHAT_ID` e `TF_WEBHOOK_URL` (e
`TF_WEBHOOK_2_*` ... `TF_WEBHOOK_9_*` para mais chats); `TF_WEBHOOK_COMMENTS_CHAT_ID`
e opcional, para os comentarios do canal.

- Mesma logica do chat principal: texto, midia e albuns, edicoes e comentarios.
- Webhook nao faz "reply" nativo: a resposta leva uma linha com o link da
  mensagem respondida.
- Comentarios vao numa thread criada pelo bot do FORWARDER na mensagem do
  webhook; se o bot nao tiver acesso ao canal, o comentario vai para o canal
  com o link do sinal.
- A conta do Telegram do FORWARDER precisa participar do chat de origem.

## Canal de sinais do Lemos

Os perfis Discord tambem planilham, por 👍 (❤️ = multipla), os sinais do Lemos
que o FORWARDER encaminha por webhook (canal `1586881948532609054`), no tipster
**Lemos** (`DISCORD_LEMOS_*` para mudar).

- Card completo (🏠 casa / jogo / ⏰ Aberto até [DD/MM] às HH:MM / 👤 ou 👥 /
  selecao / 🎯 @odd | 💰 Nu / 🚧 Limite): planilha direto, com a hora do
  "Aberto até" e a primeira casa listada; MÚLTIPLA vira multipla.
- Sinal curto ("Harden +1.5 Cestas de 3 / 3u ou limite 50 / link"): a odd so
  esta na foto, entao o bot pede a odd na DM e planilha quando voce responder
  (ex.: `1.85`). Casa pelo dominio do link, esporte deduzido pelo texto.
- Stake: unidades x valor da unidade (padrao 1u = 1% da banca da stake),
  limitada pelo "Limite" do sinal (dolar convertido pela cotacao) e pelas
  regras de `DISCORD_STAKE_LIMITS_JSON`.
- 👍 numa resposta "Add +1u, totalizando 3u" ajusta a stake da aposta do sinal
  respondido (se voce ja planilhou o original).
- Conversa do canal e ignorada.
