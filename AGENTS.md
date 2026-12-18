# HarpyBot — Infraestrutura (`harpy-iac`)

Proxy serverless na AWS para o bot do Telegram `@HarpyBot`. A Lambda intercepta as
mensagens via webhook, valida usuários permitidos de forma **dinâmica** (SSM Parameter
Store), liga o PC de casa sob demanda via **Tuya Cloud API (Smart Life)** caso esteja
desligado e enfileira a mensagem no **Amazon SQS** para o agente local (Windows)
consumir.

## Arquitetura

```
Telegram (@HarpyBot)
   │  POST + header X-Telegram-Bot-Api-Secret-Token
   ▼
Lambda Function URL (authorization_type = NONE — sem API Gateway)
   │
   ▼
Lambda harpy-bot-webhook (python3.13, 128 MB, fora de VPC)
   ├─ SSM Parameter Store (Standard)
   │    ├─ /harpy-bot/telegram-webhook-secret  (SecureString) → valida o header (403 se inválido)
   │    └─ /harpy-bot/allowed-users            (String, JSON) → allowlist dinâmica, cache de 60s
   ├─ Tuya Cloud API (Western America, HMAC-SHA256)
   │    └─ switch_1 == false → liga o PC + avisa no Telegram (~30s)
   ├─ Telegram Bot API (sendMessage) — somente quando o PC estava desligado
   └─ SQS harpy-bot-queue (Standard) — payload versionado v=1
                                        │
                                        ▼
                      Agente local (Windows) — consumidor SQS
```

### Estrutura do repositório

```
README.md                         # visão geral e guia rápido
AGENTS.md                         # este documento (arquitetura, convenções e operação)
pytest.ini                        # configuração do pytest
requirements-dev.txt              # dependências apenas de teste (pytest, boto3)
infra/
  main.tf                         # terraform + provider AWS + default_tags
  variables.tf                    # variáveis de entrada (com validações)
  sqs.tf                          # fila harpy-bot-queue
  ssm.tf                          # parâmetros SSM (allowlist + webhook secret)
  iam.tf                          # role e policy de permissões mínimas da Lambda
  lambda.tf                       # Lambda, log group (7 dias), Function URL e permissions
  outputs.tf                      # Function URL, queue URL, nomes dos parâmetros etc.
  .terraform.lock.hcl             # lock dos providers (versionado)
src/webhook/
  handler.py                      # entrypoint handler.lambda_handler
  users_store.py                  # cache TTL de parâmetros SSM + allowlist dinâmica
  tuya_client.py                  # cliente Tuya (HMAC-SHA256, token, switch_1)
  tests/                          # testes unitários (pytest) com fakes, sem rede/AWS
.github/workflows/terraform.yml   # CI: fmt, validate, pytest e plan em PRs para main
```

## Restrições obrigatórias de custo (US$ 0,00 — AWS Always Free)

Estas restrições **não podem ser quebradas** sem revisão explícita de custo:

- **Nunca usar API Gateway** — o endpoint é uma Lambda Function URL com
  `authorization_type = "NONE"`.
- **Nunca usar AWS Secrets Manager** — configuração/secrets ficam no SSM Parameter Store
  tier **Standard** (`String` / `SecureString`).
- **Sem VPC e sem NAT Gateway** — a Lambda roda fora de VPC.
- **SQS Standard** `harpy-bot-queue` (sem FIFO; long polling de 20s no consumidor).
- **CloudWatch Log Group com retenção máxima de 7 dias** (`log_retention_days` é validado
  para `1..7`).
- **Lambda Python 3.13** usando apenas biblioteca padrão (`urllib`, `hmac`, `hashlib`,
  `json`, etc.) + `boto3` (nativo do runtime). Não adicionar layers/dependências externas
  ao runtime.
- **Sem recursos pagos extras**: nada de X-Ray, Provisioned Concurrency, WAF, KMS CMK,
  backend remoto em S3 (o estado do Terraform é local; não versionar `*.tfstate`).
- **Região AWS configurável** via `aws_region` (padrão `sa-east-1`).

## Lambda webhook (`src/webhook/`)

Arquivos:

- `handler.py` — orquestra validação de origem, filtro de mensagem, allowlist, Tuya,
  aviso no Telegram e enfileiramento no SQS.
- `users_store.py` — `CachedParameter` (cache em memória com TTL para um parâmetro SSM) e
  `UsersStore` (allowlist dinâmica e resolução de perfil).
- `tuya_client.py` — `TuyaClient` com assinatura HMAC-SHA256 oficial, cache de token e
  leitura/comando do `switch_1`.

### Regras de negócio e segurança

1. **Validação de origem** — o header `X-Telegram-Bot-Api-Secret-Token` é comparado em
   tempo constante (`hmac.compare_digest`) com o valor de
   `/harpy-bot/telegram-webhook-secret` no SSM (cache de 60s).
   - Header ausente ou inválido → `403 Forbidden` com `{"ok": false}`, sem side-effects.
   - Falha ao ler o segredo no SSM → exceção capturada, logada (tipo + status) e `200 OK`
     sem side-effects.
2. **Allowlist dinâmica por `from.id`** — nunca fixar IDs em código. A lista é lida de
   `/harpy-bot/allowed-users` (JSON) com cache em memória de **60 segundos**.
   - `from.id` (inteiro) fora do JSON → ignorar silenciosamente e retornar `200 OK`.
   - `chat.type` `group` ou `supergroup` (com `from.id` na allowlist) → perfil `casa`.
   - `chat.type` `private` → perfil igual ao valor associado ao ID no JSON (ex.: `admin`,
     `guest`). Um valor `"casa"` no JSON também é permitido.
3. **Filtro de mensagem** — processar apenas updates com `message.text` (string). Foto,
   sticker, documento, legenda, `edited_message`, `callback_query`, `channel_post`, etc.
   → `200 OK` imediato, sem side-effects. Mensagens malformadas (sem `from.id` inteiro,
   `chat.id`, `chat.type` ou `message_id`) também são ignoradas com `200 OK`.
4. **Privacidade nos logs** — nunca logar texto de mensagem, `chat_id`, IDs de usuário,
   tokens ou secrets. Em erros, logar apenas `action`, tipo da exceção e `status_code`
   (HTTP ou código de negócio da Tuya). Não logar `str(exc)` nem tracebacks.
5. **Tuya Cloud API (`tuya_client.py`)** — região Western America
   (`https://openapi.tuyaus.com`, configurável por `TUYA_BASE_URL`).
   - Assinatura oficial HMAC-SHA256:
     `stringToSign = METHOD + "\n" + sha256(body) + "\n\n" + path(+query ordenada)`;
     `sign = HMAC-SHA256(client_id + access_token + t + stringToSign, secret)` em hex
     maiúsculo. Token em `GET /v1.0/token?grant_type=1` (cache em memória; renovado 60s
     antes de expirar e em `code == 1010`).
   - Status: `GET /v1.0/devices/{device_id}/status` → procura `switch_1`.
   - Se `switch_1 == false`: `POST /v1.0/devices/{device_id}/commands` com
     `{"commands": [{"code": "switch_1", "value": true}]}` e envia mensagem no Telegram
     avisando que o PC está ligando (~30s). Se `switch_1 == true`: **não** avisa.
6. **Enfileiramento** — sempre enviar para o SQS o payload versionado abaixo (mesmo que
   Tuya ou o aviso no Telegram falhem).
7. **Comportamento de erro** — qualquer exceção (SSM, Tuya, Telegram, SQS, env vars) é
   capturada e logada com tipo + status code; a Lambda **sempre responde `200 OK`** ao
   Telegram, exceto segredo inválido/ausente (`403 Forbidden`). Requisições não-POST
   (ex.: health check) retornam `200 OK` sem side-effects.

### Payload SQS (versionado)

```json
{
  "v": 1,
  "profile": "casa",
  "chat_id": 123,
  "chat_type": "private",
  "from_id": 456,
  "message_id": 789,
  "text": "...",
  "raw_update": {}
}
```

| Campo | Descrição |
|---|---|
| `v` | Versão do schema do payload (atualmente `1`, constante `PAYLOAD_VERSION`). |
| `profile` | Perfil resolvido (`casa` para grupo/supergroup; valor do JSON para privado). |
| `chat_id` | `message.chat.id` (destino da resposta do agente). |
| `chat_type` | `message.chat.type` (`private`, `group`, `supergroup`). |
| `from_id` | `message.from.id` (remetente validado na allowlist). |
| `message_id` | `message.message_id`. |
| `text` | `message.text` (único tipo de mensagem processado). |
| `raw_update` | Objeto completo do update do Telegram. |

## Allowlist dinâmica no SSM

- **Parâmetro:** `/harpy-bot/allowed-users` (`String`, tier `Standard`).
- **Formato:** objeto JSON `{"<from.id>": "<perfil>"}`, com chaves numéricas em string e
  valores string não vazios. Exemplo:

```json
{
  "12345678": "admin",
  "87654321": "guest"
}
```

- **Perfis:** em chats privados o perfil é o valor do JSON; em `group`/`supergroup` o
  perfil é sempre `casa`.
- **JSON inválido** (não-objeto, valor vazio/não-string) → exceção capturada, logada pelo
  tipo, update ignorado com `200 OK`.
- **Cache:** 60s em memória na Lambda; atualizações no SSM propagam em até 60s, sem
  deploy nem `terraform apply` (o parâmetro tem `lifecycle { ignore_changes = [value] }`).

Atualizar usuários:

```bash
aws ssm put-parameter \
  --name /harpy-bot/allowed-users \
  --type String \
  --value '{"12345678":"admin","87654321":"guest"}' \
  --overwrite \
  --region sa-east-1
```

Conferir o valor atual:

```bash
aws ssm get-parameter \
  --name /harpy-bot/allowed-users \
  --query 'Parameter.Value' \
  --output text \
  --region sa-east-1
```

## SSM, variáveis de ambiente e IAM

| Recurso | Onde fica | Conteúdo |
|---|---|---|
| `/harpy-bot/allowed-users` | SSM `String` Standard | Allowlist JSON (atualizada fora do Terraform). |
| `/harpy-bot/telegram-webhook-secret` | SSM `SecureString` Standard | `secret_token` do `setWebhook`; validado no header. |
| `TELEGRAM_BOT_TOKEN` | env var da Lambda (sensível) | Token do BotFather. |
| `TUYA_CLIENT_ID`, `TUYA_CLIENT_SECRET`, `TUYA_DEVICE_ID` | env var da Lambda | Credenciais/projeto Tuya (`CLIENT_SECRET` sensível). |
| `TUYA_BASE_URL` | env var da Lambda (via var Terraform) | `https://openapi.tuyaus.com` (Western America). |
| `ALLOWED_USERS_PARAM`, `WEBHOOK_SECRET_PARAM`, `SQS_QUEUE_URL`, `TELEGRAM_API_BASE`, `LOG_LEVEL` | env var da Lambda | Preenchidas pelo Terraform. |

**IAM da Lambda (permissões mínimas):**

- `ssm:GetParameter` apenas em `/harpy-bot/allowed-users` e
  `/harpy-bot/telegram-webhook-secret`;
- `sqs:SendMessage` apenas na fila `harpy-bot-queue`;
- `logs:CreateLogStream` e `logs:PutLogEvents` apenas no log group da própria Lambda.

Nada de `ssm:*`, `ssm:GetParametersByPath`, `sqs:*`, `kms:*` ou políticas gerenciadas
amplas.

## Terraform (`infra/`)

- Provider AWS `~> 6.0`, provider `archive` `~> 2.4`, Terraform `>= 1.9.0`.
- Estado local (sem backend remoto para manter custo zero). `*.tfstate*` e `*.tfvars`
  estão no `.gitignore` — **nunca commitar**.
- Variáveis definidas em `variables.tf`: `aws_region` (default `sa-east-1`),
  `project_name` (default `harpy-bot`), `telegram_bot_token`, `telegram_webhook_secret`,
  `tuya_base_url` (default `https://openapi.tuyaus.com`), `tuya_client_id`,
  `tuya_client_secret`, `tuya_device_id`, `allowed_users_json`, `log_retention_days`
  (default 7, máximo 7).
- Outputs em `outputs.tf`: `lambda_function_url` (obrigatório), `lambda_function_name`,
  `sqs_queue_url`, `sqs_queue_arn`, `allowed_users_parameter_name`,
  `webhook_secret_parameter_name`, `aws_region`.

Comandos:

```bash
terraform -chdir=infra fmt -recursive
terraform -chdir=infra fmt -check -recursive
terraform -chdir=infra init
terraform -chdir=infra validate
terraform -chdir=infra plan
terraform -chdir=infra apply
terraform -chdir=infra output -raw lambda_function_url
```

Para `plan`/`apply` local, exporte as variáveis sensíveis via `TF_VAR_*` (ou um
`terraform.tfvars` local não versionado):

```bash
export TF_VAR_telegram_bot_token=...
export TF_VAR_telegram_webhook_secret=...
export TF_VAR_tuya_client_id=...
export TF_VAR_tuya_client_secret=...
export TF_VAR_tuya_device_id=...
export TF_VAR_allowed_users_json='{"12345678":"admin"}'
```

## Testes (`pytest`)

- Testes em `src/webhook/tests/` (`test_handler.py`, `test_users_store.py`,
  `test_tuya_client.py`); fakes e builders em `src/webhook/tests/helpers.py`.
- Os testes não acessam rede, AWS nem Telegram: usam fakes injetados em
  `handler.set_dependencies(...)`, `FakeSsmClient`, `FakeSqsClient`, `FakeTuya` e
  `FakeUrlOpen`.
- Cobertura: validação de segredo (403/200), header case-insensitive, método HTTP,
  body JSON/base64, filtro `message.text`, allowlist/perfis, cache TTL 60s, assinatura
  HMAC-SHA256 da Tuya (token/status/commands), token cache/refresh/1010, `switch_1`
  on/off, aviso no Telegram só quando desligado, payload SQS versionado, falhas de
  SSM/Tuya/Telegram/SQS sempre retornando 200, logs sem texto/tokens/secrets e wiring de
  env vars.

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements-dev.txt   # Windows
.venv/Scripts/python -m pytest
# Linux/macOS: .venv/bin/python -m pytest
```

Qualquer comportamento novo deve vir acompanhado de teste. Não introduza dependências de
runtime além da stdlib + `boto3`.

## CI/CD e configuração do GitHub

`.github/workflows/terraform.yml` roda em **PRs para `main`**:

1. **Pytest** — Python 3.13, instala `requirements-dev.txt` e roda `python -m pytest`.
2. **Terraform** — `terraform fmt -check -recursive`, `terraform init`,
   `terraform validate` e `terraform plan` em `infra/`, com as variáveis vindas de
   Variables/Secrets do repositório (`TF_VAR_*`).

### Variables e Secrets do repositório (`leomachadop/harpy-iac`)

| Tipo | Nome | Uso |
|---|---|---|
| Variable | `AWS_REGION` | Região AWS (`sa-east-1`) → `TF_VAR_aws_region` e `AWS_REGION`. |
| Variable | `TUYA_BASE_URL` | Endpoint Tuya (`https://openapi.tuyaus.com`) → `TF_VAR_tuya_base_url`. |
| Secret | `AWS_ACCESS_KEY_ID` | Credencial AWS para o `terraform plan`. |
| Secret | `AWS_SECRET_ACCESS_KEY` | Credencial AWS para o `terraform plan`. |
| Secret | `TELEGRAM_BOT_TOKEN` | Token do bot → `TF_VAR_telegram_bot_token`. |
| Secret | `TELEGRAM_WEBHOOK_SECRET` | `secret_token` do webhook → `TF_VAR_telegram_webhook_secret`. |
| Secret | `TUYA_CLIENT_ID` | Access ID Tuya → `TF_VAR_tuya_client_id`. |
| Secret | `TUYA_CLIENT_SECRET` | Access Secret Tuya → `TF_VAR_tuya_client_secret`. |
| Secret | `TUYA_DEVICE_ID` | ID do dispositivo Tuya → `TF_VAR_tuya_device_id`. |
| Secret | `ALLOWED_USERS_JSON` | Allowlist inicial → `TF_VAR_allowed_users_json`. |

```bash
gh variable set AWS_REGION --body "sa-east-1" -R leomachadop/harpy-iac
gh variable set TUYA_BASE_URL --body "https://openapi.tuyaus.com" -R leomachadop/harpy-iac
gh secret set TELEGRAM_BOT_TOKEN -R leomachadop/harpy-iac
```

> Enquanto os Secrets estiverem com placeholders, o job `Terraform` falhará no passo
> `terraform plan` (credenciais AWS inválidas); `fmt`, `validate` e `Pytest` passam.

## Operação — próximos passos

1. **Preencher os Secrets reais** (`gh secret set ...`) e aplicar a infraestrutura
   (`terraform -chdir=infra apply` com credenciais AWS de um usuário IAM com permissão
   para criar Lambda, Function URL, SQS, SSM, IAM e CloudWatch Logs).
2. **Registrar o webhook no Telegram** usando a Function URL:

   ```bash
   FUNCTION_URL=$(terraform -chdir=infra output -raw lambda_function_url)

   curl -sS -X POST "https://api.telegram.org/bot<TELEGRAM_BOT_TOKEN>/setWebhook" \
     -H "Content-Type: application/json" \
     -d "{\"url\":\"${FUNCTION_URL}\",\"secret_token\":\"<TELEGRAM_WEBHOOK_SECRET>\",\"allowed_updates\":[\"message\"]}"

   curl -sS "https://api.telegram.org/bot<TELEGRAM_BOT_TOKEN>/getWebhookInfo"
   ```

3. **Atualizar usuários permitidos** via `aws ssm put-parameter --overwrite` (seção
   "Allowlist dinâmica no SSM"); a Lambda propaga em até 60s.
4. **Validar o fluxo**: enviar mensagem de um usuário permitido, conferir o aviso de PC
   ligando (~30s) quando o `switch_1` estava desligado e inspecionar a fila:

   ```bash
   aws sqs receive-message \
     --queue-url "$(terraform -chdir=infra output -raw sqs_queue_url)" \
     --wait-time-seconds 10 \
     --max-number-of-messages 1 \
     --region sa-east-1
   ```

5. **Agente local (Windows)**: consumir `harpy-bot-queue` com long polling
   (`receive_wait_time_seconds = 20`) e tratar o payload `v=1`.

## Convenções

- **Branches/PRs:** criar branches a partir de `main` (ex.: `feat/...`, `fix/...`) e abrir
  PR para `main`; o CI valida o PR.
- **Commits:** Conventional Commits (`feat`, `fix`, `test`, `ci`, `docs`, `chore`).
- **Python:** stdlib + `boto3` apenas no runtime; type hints e `from __future__ import
  annotations`; docstrings/comentários em português; manter funções puras/injetáveis
  para facilitar os testes; nunca logar dados sensíveis.
- **Terraform:** sempre rodar `terraform fmt -recursive` antes de commitar; manter o
  lock file versionado; nomes de recursos com prefixo `var.project_name`; tags via
  `default_tags`; qualquer recurso novo deve respeitar as restrições de custo zero.
- **Segurança:** nunca commitar `.venv/`, `build/`, `*.zip`, `*.tfstate*`,
  `*.tfvars`/`*.tfvars.json` nem secrets reais.
